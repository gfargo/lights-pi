"""Pre-show and extension hooks, the after-the-show round: slow work off the
hub, one read-back at a time that always puts its channel back, a walk that
re-scores the last check, a restore that always reaches the QLC+ restart,
show_changed only for real changes, and the tempo event.
"""
import asyncio
import json
import threading
import time

import app as _app
import pytest

_REAL_SEND = _app._qlc_send_commands


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


@pytest.fixture
def client(flask_client, monkeypatch):
    client, _recorded = flask_client
    import app as app_module
    import mock_dmx

    mock_dmx.reset()

    async def send(commands):
        mock_dmx.apply_commands(commands)

    monkeypatch.setattr(app_module, "MOCK_DMX", True)
    monkeypatch.setattr(app_module, "_mock_dmx", mock_dmx, raising=False)
    monkeypatch.setattr(app_module, "_qlc_send_commands", send)
    monkeypatch.setattr(app_module, "_preshow_system_facts",
                        lambda: {"power": None, "temp_c": None, "disk": None, "services": None, "wifi": None})
    monkeypatch.setattr(app_module, "_restart_qlc", lambda *a, **k: {"success": True})
    monkeypatch.setattr(app_module, "_clock_check", lambda: {"status": "ok", "detail": "stubbed"})
    monkeypatch.setattr(app_module, "_local_ipv4_addresses", lambda: [])
    monkeypatch.setattr(app_module, "_preshow_walk", {"results": {}, "workspace": None})
    monkeypatch.setattr(app_module, "_preshow_last", {"facts": None, "workspace": None, "checked_at": None})
    monkeypatch.setattr(app_module, "_readback_current", [None])
    monkeypatch.setattr(app_module, "_healthz_status", lambda: ({
        "dmx_device": "usb:0403:6001", "qlc_ws": True, "qlc_bridge_ok": True,
        "workspace_loaded": True, "last_dmx_write_age_s": 1.0}, True))
    yield client
    mock_dmx.reset()


def _events(monkeypatch):
    import app as app_module
    seen = []
    monkeypatch.setattr(app_module, "_emit", lambda kind, data: seen.append((kind, data)))
    return seen


class TestOffTheHub:
    def test_snapshot_and_storage_checks_use_the_thread_pool(self, client, monkeypatch):
        import app as app_module
        used = []

        def run_blocking(fn, *a, **k):
            used.append(getattr(fn, "__name__", repr(fn)))
            return fn(*a, **k)

        monkeypatch.setattr(app_module, "_run_blocking", run_blocking)
        _ok(client.get("/api/preshow"))
        assert {"_snapshot_check", "_storage_write_test"} <= set(used)
        used.clear()
        _ok(client.get("/api/diagnostics/system_checks"))
        assert {"_snapshot_check", "_storage_write_test"} <= set(used)

    def test_extension_snapshot_packs_in_the_pool(self, client, monkeypatch):
        import app as app_module
        import show_snapshot
        used = []
        monkeypatch.setattr(app_module, "_run_blocking", lambda fn, *a, **k: used.append(fn) or fn(*a, **k))
        data = app_module._extension_snapshot("Backup", "", False)
        assert used and show_snapshot.read_manifest(data)["name"] == "Backup"
        assert not list(app_module.SNAPSHOT_DIR.glob("*.zip")) if app_module.SNAPSHOT_DIR.exists() else True

    def test_run_blocking_runs_directly_off_the_hub(self, monkeypatch):
        """From the QLC+ loop or a native thread there's no pool to wait on."""
        import app as app_module
        monkeypatch.setattr(app_module, "_eventlet_active", lambda: True)
        monkeypatch.setattr(app_module, "_must_defer_to_hub", lambda: True)
        assert app_module._run_blocking(lambda x: x + 1, 1) == 2


class TestOneReport:
    def test_report_carries_the_scan_and_system_checks(self, client):
        d = _ok(client.get("/api/preshow"))
        assert d["integrity"]["status"] == "ok" and isinstance(d["integrity"]["findings"], list)
        assert set(d["system"]) == {"clock", "storage", "snapshot"}
        assert d["system"]["storage"]["status"] in ("ok", "warn", "fail")

    def test_walk_rescores_the_last_check(self, client, monkeypatch):
        import app as app_module
        _ok(client.get("/api/preshow"))
        runs = []
        real = app_module._preshow_facts
        monkeypatch.setattr(app_module, "_preshow_facts", lambda: runs.append(1) or real())
        first = app_module._preshow_last["facts"]["fixtures"][0]["id"]
        d = _ok(client.post("/api/preshow/walk", json={"fixture_id": first, "result": "fail"}))
        report = d["report"]
        assert not runs                                  # nothing ran again
        assert not report["ready"] and report["problems"][0].startswith("Fixture walk")
        assert next(f for f in report["fixtures"] if f["id"] == first)["walk"] == "fail"
        d = _ok(client.post("/api/preshow/walk", json={"reset": True}))
        assert all(f["walk"] is None for f in d["report"]["fixtures"]) and not runs

    def test_no_report_to_rescore_after_a_switch(self, client):
        import app as app_module
        _ok(client.get("/api/preshow"))
        app_module._preshow_forget()
        d = _ok(client.post("/api/preshow/walk", json={"reset": True}))
        assert d["report"] is None                       # the page runs the whole check


class TestReadback:
    def test_one_run_at_a_time(self, client, monkeypatch):
        """A second caller waits for the run in progress and gets its answer."""
        import app as app_module
        started, release, runs = threading.Event(), threading.Event(), []

        def slow_run(finished):
            runs.append(1)
            started.set()
            release.wait(5)
            finished.set()
            return {"status": "ok", "channel": 512, "detail": "fine"}

        monkeypatch.setattr(app_module, "_dmx_readback_run", slow_run)
        answers = []
        first = threading.Thread(target=lambda: answers.append(app_module._dmx_readback()))
        first.start()
        assert started.wait(5)
        second = threading.Thread(target=lambda: answers.append(app_module._dmx_readback()))
        second.start()
        time.sleep(0.1)
        release.set()
        first.join(5)
        second.join(5)
        assert len(runs) == 1 and [a["status"] for a in answers] == ["ok", "ok"]
        assert app_module._readback_current == [None]

    def test_cut_short_puts_the_level_back(self, client, monkeypatch):
        import app as app_module
        import mock_dmx
        mock_dmx.apply_commands(["CH|512|7"])

        async def send(commands):
            if any(c.endswith(f"|{0xA5}") for c in commands):
                await asyncio.sleep(30)                  # QLC+ stops answering mid-test
            mock_dmx.apply_commands(commands)

        monkeypatch.setattr(app_module, "_qlc_send_commands", send)

        async def run():
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(app_module._dmx_readback_async(512), 0.6)
            await asyncio.sleep(0.05)

        asyncio.run(run())
        assert mock_dmx.snapshot()["0/511"] == 7         # not left at 0x5A

    def test_slow_qlc_ends_within_its_budget(self, client, monkeypatch):
        """Reads that never show the test level stop at READBACK_STEP_S per
        level, and the channel goes back."""
        import app as app_module
        import mock_dmx
        monkeypatch.setattr(app_module, "READBACK_STEP_S", 0.3)
        mock_dmx.apply_commands(["CH|512|7"])

        async def stale(command, response_marker, timeout=2.0):
            await asyncio.sleep(min(timeout, 0.1))
            return "QLC+API|getChannelsValues|512|7|#000000"   # always the old level

        monkeypatch.setattr(app_module, "_qlc_request_reply", stale)
        t0 = time.monotonic()
        result = asyncio.run(app_module._dmx_readback_async(512))
        assert time.monotonic() - t0 < 3
        assert [s["read"] for s in result["steps"]] == [7, 7] and result["restored"] is True
        assert mock_dmx.snapshot()["0/511"] == 7


class TestRestoreFinishes:
    def test_qlc_restarts_even_when_a_hook_escapes(self, client, monkeypatch):
        import app as app_module
        snap = _ok(client.post("/api/snapshots", json={"name": "Keep"}))["snapshot"]
        restarted, emitted = [], []
        monkeypatch.setattr(app_module, "_emit_cue_stack_state", lambda: emitted.append(1))
        monkeypatch.setattr(app_module.HOST, "can", lambda what: True)
        monkeypatch.setattr(app_module, "MOCK_DMX", False)
        monkeypatch.setattr(app_module, "_restart_qlc", lambda *a, **k: restarted.append(1) or {"success": True})

        def escape(files, manifest):
            raise KeyboardInterrupt

        monkeypatch.setattr(app_module.EXTENSIONS, "run_restore_hooks", escape)
        manifest, files, _err = app_module.show_snapshot.unpack((app_module.SNAPSHOT_DIR / snap["file"]).read_bytes())
        with pytest.raises(KeyboardInterrupt):
            app_module._snapshot_restore(manifest, files)
        assert restarted == [1] and emitted            # the restart and the closing events still ran


class TestShowChanged:
    def test_same_bytes_send_nothing(self, client, monkeypatch):
        import app as app_module
        seen = _events(monkeypatch)
        text = json.dumps({"palettes": [], "next_id": 1})
        app_module._atomic_write_text(app_module.PALETTES_FILE, text)
        app_module._atomic_write_text(app_module.PALETTES_FILE, text)
        app_module._atomic_write_text(app_module.PALETTES_FILE, text + " ")
        assert [d["members"] for k, d in seen if k == "show_changed"] == [["palettes.json"], ["palettes.json"]]

    def test_write_file_atomic_and_workspace_too(self, client, monkeypatch):
        import xml.etree.ElementTree as ET

        import app as app_module
        seen = _events(monkeypatch)
        app_module._write_file_atomic(app_module.EFFECTS_FILE, b'{"effects": []}')
        app_module._write_file_atomic(app_module.EFFECTS_FILE, b'{"effects": []}')
        with app_module._WORKSPACE_LOCK:
            tree = ET.parse(app_module.WORKSPACE_PATH)
            app_module._atomic_write_tree(tree)        # whatever it was, now it's this
            app_module._atomic_write_tree(ET.parse(app_module.WORKSPACE_PATH))
        changed = [d["members"] for k, d in seen if k == "show_changed"]
        assert changed.count(["effects.json"]) == 1
        assert changed.count(["workspace.qxw"]) <= 1   # the second save is the same bytes


class TestTempoEvent:
    def test_set_and_tap_publish(self, client, monkeypatch):
        seen = _events(monkeypatch)
        _ok(client.post("/api/effects/tempo", json={"bpm": 128}))
        tempo = [d for k, d in seen if k == "effects_tempo"]
        assert tempo and tempo[-1]["tap_bpm"] == 128
        assert set(tempo[-1]) == {"tap_bpm", "audio_bpm", "speed_multiplier"}
        seen.clear()
        _ok(client.get("/api/effects/tempo"))
        assert not [k for k, _d in seen if k == "effects_tempo"]   # reading isn't a change
        for _ in range(4):
            _ok(client.post("/api/effects/tap"))
            time.sleep(0.05)
        assert [k for k, _d in seen if k == "effects_tempo"]

    def test_event_is_known(self):
        import event_bus
        assert "effects_tempo" in event_bus.EVENT_TYPES
        assert "effects_tempo" in event_bus.parse_filter("effects")


class TestCallAllTimed:
    def test_answers_timeouts_and_errors(self):
        import app as app_module
        t0 = time.monotonic()
        out = app_module._call_all_timed([lambda: 1, lambda: time.sleep(2), lambda: 1 / 0], 0.3)
        assert time.monotonic() - t0 < 1.5
        assert out[0] == ("ok", 1) and out[1] == ("timeout", None)
        assert out[2][0] == "error" and isinstance(out[2][1], ZeroDivisionError)


class TestMcpAnswersStaySmall:
    def test_preshow_tools_leave_out_the_page_only_parts(self, client, mcp_flask_client):
        mcp_module, _http, _recorded = mcp_flask_client
        report = mcp_module.preshow_check()
        assert "checks" in report and "integrity" not in report and "system" not in report
        fixture = report["fixtures"][0]["id"]
        answer = mcp_module.record_fixture_walk(fixture, "pass")
        assert answer["success"] and "report" not in answer


class TestSecondReview:
    def test_two_storage_checks_at_once_use_their_own_files(self, client, monkeypatch, tmp_path):
        import app as app_module
        monkeypatch.setattr(app_module, "WORKSPACE_DIR", tmp_path)
        start = threading.Barrier(2)
        real_open = open
        names = []

        def slow_open(path, mode="r", *a, **k):
            if str(path).endswith(".tmp") and "w" in mode:
                names.append(str(path))
                start.wait(timeout=5)        # both have written before either reads back
            return real_open(path, mode, *a, **k)

        monkeypatch.setattr("builtins.open", slow_open)
        results = []
        threads = [threading.Thread(target=lambda: results.append(app_module._storage_write_test()))
                   for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert [r["ok"] for r in results] == [True, True], results
        assert len(set(names)) == 2 and not list(tmp_path.glob(".selftest-*"))

    def test_a_switch_during_a_check_keeps_its_facts_out_of_the_new_workspace(self, client, monkeypatch):
        import app as app_module
        real = app_module._preshow_facts

        def facts_then_switch():
            facts = real()
            app_module._preshow_forget()      # a workspace load or restore while it ran
            return facts

        monkeypatch.setattr(app_module, "_preshow_facts", facts_then_switch)
        report = app_module._preshow_report()
        assert report["checked_at"]               # the caller still gets its answer
        assert app_module._preshow_last["facts"] is None
        assert app_module._preshow_rescored() is None

    def test_a_snapshot_member_removed_mid_read_is_just_missing(self, client, monkeypatch, tmp_path):
        import app as app_module
        gone = tmp_path / "gone.json"
        here = tmp_path / "here.json"
        here.write_bytes(b"{}")
        monkeypatch.setattr(app_module, "_snapshot_paths",
                            lambda: {"gone.json": gone, "here.json": here})
        monkeypatch.setattr(app_module, "_stage_background_file", lambda: tmp_path / "bg.png")
        assert app_module._snapshot_collect() == {"here.json": b"{}"}
