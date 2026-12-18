"""Attaching a song to a cue list over MCP (#224), end to end.

POST /api/cue_lists/<id>/audio/attach fetches the song (a path on the Pi, a
URL or base64), decodes a waveform on the Pi and stores both; describe
reports what the Pi holds; detach removes it. Storage lands in the
``patched_app`` tmp directory. Songs are generated WAVs, decoded with the
stdlib (ffmpeg is switched off) so the tests run the same everywhere.
"""
import base64
import collections

import pytest

from tests.test_waveform import write_wav


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


def _make(client, name="Song timeline"):
    cues = [{"at_ms": 0, "action": "blackout"}, {"at_ms": 4000, "action": "blackout"}]
    return _ok(client.post("/api/cue_lists", json={"name": name, "cues": cues}))["cue_list"]["id"]


@pytest.fixture
def songs(tmp_path, monkeypatch):
    """A folder the attach route may read from, and no ffmpeg."""
    import app as app_module

    folder = tmp_path / "incoming"
    folder.mkdir()
    monkeypatch.setattr(app_module, "CUE_AUDIO_IMPORT_ROOTS", (folder,))
    monkeypatch.setattr(app_module, "_ffmpeg_path", lambda: None)
    return folder


def _stored(app_module, cl_id):
    """The stored song file a cue list names."""
    return app_module.CUE_AUDIO_DIR / app_module._find_cue_list(cl_id)[1]["audio_stored"]


def _songs(app_module):
    folder = app_module.CUE_AUDIO_DIR
    return sorted(p.name for p in folder.iterdir() if p.name.startswith("song_")) if folder.is_dir() else []


def _attach(client, cl_id, status=200, **body):
    return _ok(client.post(f"/api/cue_lists/{cl_id}/audio/attach", json=body), status=status)


class TestAttach:
    def test_the_decode_runs_off_the_hub(self, flask_client, songs, monkeypatch):
        """Reading and bucketing the song, and checking the waveform, go
        through _run_blocking (eventlet's thread pool in production), so the
        hub keeps serving other requests."""
        client, _ = flask_client
        import app as app_module

        offloaded = []
        real = app_module._run_blocking

        def recording(fn, *args, **kwargs):
            offloaded.append(fn.__name__)
            return real(fn, *args, **kwargs)

        monkeypatch.setattr(app_module, "_run_blocking", recording)
        cl_id = _make(client)
        _attach(client, cl_id, path=str(write_wav(songs / "song.wav", seconds=3)))
        assert "_wav_chunk" in offloaded and "_finish" in offloaded
        assert "_validate_waveform" in offloaded

    def test_path_stores_song_and_waveform(self, flask_client, songs):
        client, recorded = flask_client
        import app as app_module

        cl_id = _make(client)
        song = write_wav(songs / "Intro Theme.wav", seconds=3)
        recorded.clear()
        r = _attach(client, cl_id, path=str(song))
        assert r["success"]
        audio = r["audio"]
        assert audio["name"] == "Intro Theme.wav"
        assert audio["duration_ms"] == 3000
        assert audio["on_pi"] == "song_and_waveform"
        assert audio["format"] == "wav"
        assert audio["waveform_buckets"] == 60 and audio["resolution_ms"] == 50
        assert not recorded                                   # nothing sent to the rig

        stored = _stored(app_module, cl_id)
        assert stored.name.startswith("song_") and stored.suffix == ".wav"
        assert stored.read_bytes() == song.read_bytes()
        wave = _ok(client.get(f"/api/cue_lists/{cl_id}/waveform"))
        assert wave["audio_file"] == "Intro Theme.wav"
        assert len(wave["peaks"]) == 60
        assert client.get(f"/api/cue_lists/{cl_id}/audio").status_code == 200
        assert not list(app_module.CUE_AUDIO_DIR.glob(".attach-*"))   # no temp file left

    def test_by_name_and_custom_display_name(self, flask_client, songs):
        client, _ = flask_client
        _make(client, "Finale")
        r = _attach(client, "finale", path=str(write_wav(songs / "f.wav")), name="Finale (live)")
        assert r["audio"]["name"] == "Finale (live)"

    def test_base64(self, flask_client, songs):
        client, _ = flask_client
        cl_id = _make(client)
        raw = write_wav(songs / "clip.wav", seconds=1).read_bytes()
        r = _attach(client, cl_id, data_base64=base64.b64encode(raw).decode())
        assert r["audio"]["name"] == "song.wav"
        assert r["audio"]["bytes"] == len(raw)

    def test_url(self, flask_client, songs, monkeypatch):
        client, _ = flask_client
        import requests

        raw = write_wav(songs / "u.wav", seconds=2).read_bytes()

        class Resp:
            status_code = 200
            headers = {"Content-Length": str(len(raw))}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def iter_content(self, size):
                for i in range(0, len(raw), size):
                    yield raw[i:i + size]

        seen = []
        monkeypatch.setattr(requests, "get", lambda url, **kw: seen.append(url) or Resp())
        cl_id = _make(client)
        r = _attach(client, cl_id, url="https://example.test/music/Track%205.wav")
        assert seen == ["https://example.test/music/Track%205.wav"]
        assert r["audio"]["name"] == "Track 5.wav"
        assert r["audio"]["duration_ms"] == 2000

    def test_an_upload_keeps_an_edit_saved_while_it_was_stored(self, flask_client, songs, monkeypatch):
        """Storing a song takes seconds on the Pi and other requests run
        meanwhile: the upload must not save its older copy of the cue lists."""
        client, _ = flask_client
        import app as app_module

        cl_id = _make(client)
        other = _make(client, "Other")
        disk_io = app_module._disk_io
        edits = []

        def disk_io_while_another_request_saves(fn, *args):
            if not edits:
                data, found = app_module._find_cue_list(other)
                found["name"] = "Renamed meanwhile"
                app_module._save_cue_lists(data)
                edits.append(1)
            return disk_io(fn, *args)

        monkeypatch.setattr(app_module, "_disk_io", disk_io_while_another_request_saves)
        _ok(client.put(f"/api/cue_lists/{cl_id}/audio", data=b"ID3" + b"\x00" * 100,
                       headers={"Content-Type": "application/octet-stream"}))
        assert edits
        assert _ok(client.get(f"/api/cue_lists/{other}"))["cue_list"]["name"] == "Renamed meanwhile"
        assert _stored(app_module, cl_id).suffix == ".mp3"

    def test_an_upload_for_a_list_deleted_meanwhile_leaves_no_file(self, flask_client, songs, monkeypatch):
        client, _ = flask_client
        import app as app_module

        cl_id = _make(client)
        disk_io = app_module._disk_io

        def disk_io_while_the_list_is_deleted(fn, *args):
            data = app_module._load_cue_lists()
            data["cue_lists"] = [c for c in data["cue_lists"] if c["id"] != cl_id]
            app_module._save_cue_lists(data)
            return disk_io(fn, *args)

        monkeypatch.setattr(app_module, "_disk_io", disk_io_while_the_list_is_deleted)
        _ok(client.put(f"/api/cue_lists/{cl_id}/audio", data=b"ID3" + b"\x00" * 100,
                       headers={"Content-Type": "application/octet-stream"}), status=404)
        assert not _songs(app_module)

    def test_replacing_a_song_drops_the_old_file(self, flask_client, songs):
        client, _ = flask_client
        import app as app_module

        cl_id = _make(client)
        (app_module.CUE_AUDIO_DIR).mkdir(parents=True, exist_ok=True)
        _ok(client.put(f"/api/cue_lists/{cl_id}/audio", data=b"ID3" + b"\x00" * 100,
                       headers={"Content-Type": "application/octet-stream"}))
        old = _stored(app_module, cl_id)
        assert old.suffix == ".mp3"
        _attach(client, cl_id, path=str(write_wav(songs / "new.wav")))
        assert not old.exists()
        assert _songs(app_module) == [_stored(app_module, cl_id).name]
        assert _stored(app_module, cl_id).suffix == ".wav"

    def test_edits_made_during_the_decode_are_kept(self, flask_client, songs, monkeypatch):
        client, _ = flask_client
        import app as app_module

        cl_id = _make(client)
        real = app_module._decode_waveform

        def slow(path, ext):
            data, cl = app_module._find_cue_list(cl_id)     # another request edits the store
            cl["description"] = "edited meanwhile"
            app_module._save_cue_lists(data)
            return real(path, ext)

        monkeypatch.setattr(app_module, "_decode_waveform", slow)
        _attach(client, cl_id, path=str(write_wav(songs / "s.wav")))
        cl = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]
        assert cl["description"] == "edited meanwhile"
        assert cl["audio"]["on_pi"] == "song_and_waveform"


class TestAttachRefusals:
    def _nothing_stored(self, app_module, cl_id):
        assert not app_module._waveform_sidecar_path(cl_id).exists()
        assert not _songs(app_module)
        assert not list(app_module.CUE_AUDIO_DIR.glob(".attach-*"))

    def test_bad_requests(self, flask_client, songs):
        client, _ = flask_client
        import app as app_module

        cl_id = _make(client)
        song = str(write_wav(songs / "s.wav"))
        cases = [
            ({}, 400, "exactly one"),
            ({"path": song, "url": "https://x.test/a.wav"}, 400, "exactly one"),
            ({"path": "relative/song.wav"}, 400, "absolute"),
            ({"path": str(songs / "missing.wav")}, 404, "No such file"),
            ({"path": "/etc/hosts"}, 403, "must be under"),
            ({"path": str(songs)}, 400, "Not a file"),
            ({"url": "ftp://x.test/a.wav"}, 400, "http"),
            ({"data_base64": "not base64!!"}, 400, "base64"),
            ({"path": 5}, 400, "string"),
        ]
        for body, status, fragment in cases:
            r = _attach(client, cl_id, status=status, **body)
            assert fragment in r["error"], (body, r)
        self._nothing_stored(app_module, cl_id)

    def test_path_escape_through_a_symlink(self, flask_client, songs, tmp_path):
        client, _ = flask_client
        outside = write_wav(tmp_path / "outside.wav")
        (songs / "link.wav").symlink_to(outside)
        cl_id = _make(client)
        assert "must be under" in _attach(client, cl_id, status=403, path=str(songs / "link.wav"))["error"]

    def test_not_audio(self, flask_client, songs):
        client, _ = flask_client
        import app as app_module

        cl_id = _make(client)
        (songs / "notes.txt").write_text("just some text, not a song")
        r = _attach(client, cl_id, status=415, path=str(songs / "notes.txt"))
        assert "doesn't look like" in r["error"]
        self._nothing_stored(app_module, cl_id)

    def test_too_large(self, flask_client, songs, monkeypatch):
        client, _ = flask_client
        import app as app_module

        monkeypatch.setattr(app_module, "CUE_AUDIO_MAX_BYTES", 1000)
        cl_id = _make(client)
        r = _attach(client, cl_id, status=413, path=str(write_wav(songs / "s.wav")))
        assert "CUE_AUDIO_MAX_MB" in r["error"]
        self._nothing_stored(app_module, cl_id)

    def test_base64_limit(self, flask_client, songs, monkeypatch):
        client, _ = flask_client
        import app as app_module

        monkeypatch.setattr(app_module, "CUE_AUDIO_BASE64_MAX_BYTES", 1000)
        cl_id = _make(client)
        raw = write_wav(songs / "s.wav").read_bytes()
        r = _attach(client, cl_id, status=413, data_base64=base64.b64encode(raw).decode())
        assert "use path or url" in r["error"]

    def test_keeps_256mb_free(self, flask_client, songs, monkeypatch):
        client, _ = flask_client
        import app as app_module

        usage = collections.namedtuple("usage", "total used free")
        monkeypatch.setattr(app_module.shutil, "disk_usage", lambda p: usage(1, 1, 200 * 1024 * 1024))
        cl_id = _make(client)
        r = _attach(client, cl_id, status=507, path=str(write_wav(songs / "s.wav")))
        assert "Not enough space" in r["error"]
        self._nothing_stored(app_module, cl_id)

    def test_mp3_without_ffmpeg(self, flask_client, songs):
        client, _ = flask_client
        import app as app_module

        (songs / "s.mp3").write_bytes(b"ID3" + b"\x00" * 200)
        cl_id = _make(client)
        r = _attach(client, cl_id, status=501, path=str(songs / "s.mp3"))
        assert "ffmpeg" in r["error"]
        self._nothing_stored(app_module, cl_id)

    def test_undecodable_song(self, flask_client, songs):
        client, _ = flask_client
        import app as app_module

        (songs / "s.wav").write_bytes(b"RIFF\x00\x00\x00\x00WAVEjunkjunk")
        cl_id = _make(client)
        _attach(client, cl_id, status=422, path=str(songs / "s.wav"))
        self._nothing_stored(app_module, cl_id)

    def test_one_decode_at_a_time(self, flask_client, songs):
        client, _ = flask_client
        import app as app_module

        cl_id = _make(client)
        assert app_module._cue_audio_decode_lock.acquire(blocking=False)
        try:
            _attach(client, cl_id, status=409, path=str(write_wav(songs / "s.wav")))
        finally:
            app_module._cue_audio_decode_lock.release()
        _attach(client, cl_id, path=str(write_wav(songs / "s.wav")))   # free again

    def test_unknown_cue_list(self, flask_client, songs):
        client, _ = flask_client
        _attach(client, 999, status=404, path=str(write_wav(songs / "s.wav")))


class TestDescribe:
    def test_states(self, flask_client, songs):
        client, _ = flask_client
        import app as app_module

        cl_id = _make(client)
        audio = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["audio"]
        assert audio == {"attached": False, "name": None, "duration_ms": None, "duration": None,
                         "on_pi": "none", "song_on_pi": False, "waveform_on_pi": False,
                         "offset_ms": 0, "starts_at": "0:00.000"}

        wave = {"audio_file": "show.mp3", "resolution_ms": 100, "audio_duration_ms": 65_000,
                "peaks": [[0.2, 0.1]] * 650}
        _ok(client.put(f"/api/cue_lists/{cl_id}/waveform", json=wave))
        audio = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["audio"]
        assert audio["on_pi"] == "waveform_only" and audio["attached"]
        assert audio["name"] == "show.mp3" and audio["duration"] == "1:05.000"

        _attach(client, cl_id, path=str(write_wav(songs / "s.wav", seconds=2)))
        audio = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["audio"]
        assert audio["on_pi"] == "song_and_waveform"

        app_module._waveform_sidecar_path(cl_id).unlink()
        audio = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["audio"]
        assert audio["on_pi"] == "song_only" and audio["duration_ms"] is None

    def test_list_stays_light(self, flask_client):
        client, _ = flask_client
        _make(client)
        listed = _ok(client.get("/api/cue_lists"))["cue_lists"]
        assert all("audio" not in cl for cl in listed)


class TestMcpTools:
    def test_attach_describe_detach(self, mcp_flask_client, songs):
        mcp, _, recorded = mcp_flask_client
        made = mcp.create_cue_list("MCP song", [{"at_ms": 0, "action": "blackout"}])
        cl_id = made["cue_list"]["id"]
        recorded.clear()

        r = mcp.attach_cue_list_audio("MCP song", file=str(write_wav(songs / "Track 1.wav", seconds=2)))
        assert r["success"] and r["audio"]["name"] == "Track 1.wav"
        audio = mcp.describe_cue_list(str(cl_id))["cue_list"]["audio"]
        assert audio["on_pi"] == "song_and_waveform" and audio["duration_ms"] == 2000

        assert mcp.detach_cue_list_audio("MCP song", keep_waveform=True)["success"]
        audio = mcp.describe_cue_list("MCP song")["cue_list"]["audio"]
        assert audio["on_pi"] == "waveform_only" and audio["name"] == "Track 1.wav"

        assert mcp.detach_cue_list_audio("MCP song")["success"]
        audio = mcp.describe_cue_list("MCP song")["cue_list"]["audio"]
        assert audio["on_pi"] == "none" and not audio["attached"]
        assert not recorded

    def test_url_goes_to_url_and_base64(self, mcp_flask_client, songs, monkeypatch):
        mcp, _, _ = mcp_flask_client
        mcp.create_cue_list("B64", [{"at_ms": 0, "action": "blackout"}])
        raw = write_wav(songs / "c.wav").read_bytes()
        r = mcp.attach_cue_list_audio("B64", data_base64=base64.b64encode(raw).decode(), name="Clip")
        assert r["success"] and r["audio"]["name"] == "Clip"

        sent = []
        import server

        monkeypatch.setattr(server, "_post", lambda path, payload=None, timeout=None: sent.append(
            (path, payload, timeout)) or {"success": True})
        server.attach_cue_list_audio("B64", file="HTTPS://example.test/a.mp3")
        assert sent[-1][1] == {"url": "HTTPS://example.test/a.mp3"}
        assert sent[-1][2] >= 600

    def test_errors_surface(self, mcp_flask_client, songs):
        mcp, _, _ = mcp_flask_client
        mcp.create_cue_list("Err", [{"at_ms": 0, "action": "blackout"}])
        r = mcp.attach_cue_list_audio("Err")
        assert r["success"] is False and r["status_code"] == 400
