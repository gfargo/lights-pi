"""Static scripts served gzipped and pinned by version, the QLC+ service
check shared between status polls, MIDI mappings read once per file version,
and OSC fader packets coalesced."""
import gzip
import json
import re
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import app as app_module
import osc_backend
import pytest

CONTROL_SERVER = Path(__file__).resolve().parent.parent


class TestStaticJs:
    def test_templates_link_scripts_by_version(self):
        html = app_module.app.test_client().get("/").get_data(as_text=True)
        version = app_module._static_js_version(app_module.STATIC_JS_DIR / "audio_cues.js")
        assert f'<script src="/static/js/audio_cues.js?v={version}"></script>' in html
        assert not re.findall(r'<script src="/static/js/[a-z_]+\.js"', html)      # none left unversioned
        show = app_module.app.test_client().get("/show").get_data(as_text=True)
        assert "/static/js/show_upcoming.js?v=" in show

    def test_a_versioned_script_is_gzipped_and_kept_for_good(self):
        client = app_module.app.test_client()
        url = app_module.static_js("audio_cues.js")
        r = client.get(url, headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200 and r.headers["Content-Encoding"] == "gzip"
        assert "immutable" in r.headers["Cache-Control"]
        assert gzip.decompress(r.data) == (app_module.STATIC_JS_DIR / "audio_cues.js").read_bytes()
        assert len(r.data) < len(gzip.decompress(r.data)) / 2

    def test_unversioned_or_stale_addresses_revalidate(self):
        client = app_module.app.test_client()
        for url in ("/static/js/audio_cues.js", "/static/js/audio_cues.js?v=old"):
            r = client.get(url)
            assert r.headers["Cache-Control"] == "no-cache" and "Content-Encoding" not in r.headers
            again = client.get(url, headers={"If-None-Match": r.headers["ETag"]})
            assert (again.status_code, again.data) == (304, b"")

    def test_compressed_once(self, monkeypatch):
        client = app_module.app.test_client()
        url = app_module.static_js("section_info.js")
        client.get(url, headers={"Accept-Encoding": "gzip"})
        calls = []
        real = gzip.compress
        monkeypatch.setattr(app_module.gzip, "compress", lambda *a, **k: calls.append(1) or real(*a, **k))
        client.get(url, headers={"Accept-Encoding": "gzip"})
        assert calls == []

    @pytest.mark.parametrize("name", ["missing.js", "..%2fapp.py", ".hidden.js", "audio_cues.js.map", "x.css"])
    def test_only_scripts_in_the_folder(self, name):
        assert app_module.app.test_client().get(f"/static/js/{name}").status_code == 404

    def test_a_changed_file_gets_a_new_address(self, monkeypatch, tmp_path):
        monkeypatch.setattr(app_module, "STATIC_JS_DIR", tmp_path)
        (tmp_path / "a.js").write_text("1")
        first = app_module.static_js("a.js")
        (tmp_path / "a.js").write_text("22")
        assert app_module.static_js("a.js") != first
        assert app_module.static_js("nope.js") == "/static/js/nope.js"


class TestServiceStatusCache:
    def test_polls_share_one_check_until_it_ages_or_qlc_restarts(self, monkeypatch):
        calls = []
        host = type("H", (), {"qlc_status": lambda self: calls.append(1) or (True, "active"),
                              "can": lambda self, what: False})()
        monkeypatch.setattr(app_module, "HOST", host)
        monkeypatch.setattr(app_module, "_qlc_service_status_cache", None)
        clock = [100.0]
        monkeypatch.setattr(app_module.time, "monotonic", lambda: clock[0])
        assert app_module._qlc_service_status() == (True, "active")
        clock[0] += 5
        app_module._qlc_service_status()
        assert len(calls) == 1
        clock[0] += 5                                   # older than the 8 s it is kept
        app_module._qlc_service_status()
        assert len(calls) == 2


    def test_a_poll_during_a_restart_is_not_kept_after_it(self, monkeypatch):
        """A poll while QLC+ restarts caches "activating"; the restart drops
        it again once QLC+ is back, so the next poll asks afresh."""
        state = {"now": (False, "activating")}

        class Host:
            def can(self, what):
                return True

            def qlc_status(self):
                return state["now"]

            def restart_qlc(self):
                app_module._qlc_service_status()       # a page polls mid-restart
                state["now"] = (True, "active")
                return {"success": False, "error": "stop here"}

        monkeypatch.setattr(app_module, "HOST", Host())
        monkeypatch.setattr(app_module, "_qlc_service_status_cache", None)
        monkeypatch.setattr(app_module, "_ensure_even_master", lambda: None)
        app_module._restart_qlc()
        assert app_module._qlc_service_status() == (True, "active")

class TestMidiMappingsCache:
    def test_read_once_per_version_of_the_file(self, monkeypatch, tmp_path):
        path = tmp_path / "midi.json"
        monkeypatch.setattr(app_module, "MIDI_MAPPINGS_FILE", path)
        monkeypatch.setattr(app_module, "_midi_mappings_cache", None)
        assert app_module._midi_mappings_for_dispatch() == []          # no file yet
        app_module._save_midi_mappings([{"id": 1}])
        reads = []
        real = app_module._load_midi_mappings
        monkeypatch.setattr(app_module, "_load_midi_mappings", lambda: reads.append(1) or real())
        assert app_module._midi_mappings_for_dispatch() == [{"id": 1}]
        assert app_module._midi_mappings_for_dispatch() == [{"id": 1}]
        assert len(reads) == 1
        app_module._save_midi_mappings([{"id": 1}, {"id": 2}])        # a save replaces the file
        assert len(app_module._midi_mappings_for_dispatch()) == 2
        assert len(reads) == 2
        assert json.loads(path.read_text())["mappings"] == [{"id": 1}, {"id": 2}]


def osc(address: str, tail: bytes = b",f\0\0\0\0\0\0") -> bytes:
    raw = address.encode() + b"\0"
    return raw + b"\0" * (-len(raw) % 4) + tail


class TestOscCoalesce:
    A, B = ("10.0.0.2", 9000), ("10.0.0.3", 9000)

    def test_packet_address(self):
        assert osc_backend.packet_address(osc("/fixture/1/2")) == b"/fixture/1/2"
        assert osc_backend.packet_address(b"#bundle\0rest") is None
        assert osc_backend.packet_address(b"") is None

    def test_only_the_newest_level_per_address_is_kept(self):
        f1 = [osc("/fixture/1/1", bytes([i])) for i in range(3)]
        batch = [(f1[0], self.A), (osc("/master"), self.A), (f1[1], self.A), (osc("/blackout"), self.A), (f1[2], self.A)]
        assert osc_backend.coalesce_packets(batch) == [(osc("/master"), self.A), (osc("/blackout"), self.A), (f1[2], self.A)]

    def test_presses_bundles_and_other_senders_are_untouched(self):
        go, bundle, fader = osc("/scene/warm"), b"#bundle\0x", osc("/fixture/1/1")
        batch = [(go, self.A), (go, self.A), (bundle, self.A), (bundle, self.A), (fader, self.A), (fader, self.B),
                 (osc("/flash/front"), self.A), (osc("/flash/front"), self.A)]
        assert osc_backend.coalesce_packets(batch) == batch

    def test_drain_reads_what_is_waiting_and_returns(self):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            rx.bind(("127.0.0.1", 0))
            assert osc_backend.drain_packets(rx, 4096) == []          # nothing waiting: no wait
            for i in range(5):
                tx.sendto(bytes([i]), rx.getsockname())
            got = []
            for _ in range(50):
                got += osc_backend.drain_packets(rx, 4096, limit=3)
                if len(got) == 5:
                    break
            assert [d for d, _ in got] == [bytes([i]) for i in range(5)]
        finally:
            rx.close()
            tx.close()

    def test_drain_does_not_block_under_eventlet(self):
        """The listener runs on the hub under gunicorn's eventlet worker,
        where a call that isn't green (or that waits) starves every request."""
        pytest.importorskip("eventlet")
        script = textwrap.dedent(f"""
            import eventlet
            eventlet.monkey_patch()
            import socket, sys, time
            sys.path.insert(0, {str(CONTROL_SERVER)!r})
            import osc_backend
            rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); rx.bind(("127.0.0.1", 0))
            tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            ticks = []
            def ticker():
                while True:
                    ticks.append(1); eventlet.sleep(0.01)
            eventlet.spawn(ticker)
            t0 = time.monotonic()
            empty = osc_backend.drain_packets(rx, 4096)
            for i in range(4):
                tx.sendto(bytes([i]), rx.getsockname())
            eventlet.sleep(0.05)
            got = osc_backend.drain_packets(rx, 4096)
            print("RESULT", len(empty), len(got), time.monotonic() - t0 < 2, len(ticks) > 1)
        """)
        out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
        assert "RESULT 0 4 True True" in out.stdout, out.stdout + out.stderr
