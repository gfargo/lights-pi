"""Tests for the cue-list preview-at-time and waveform peaks endpoints
(OSS-1145):

    POST /api/cue_lists/<id>/preview   — apply the cue active at a given
                                          instant without touching playback
    GET  /api/cue_lists/<id>/waveform  — fixed-resolution amplitude peaks
                                          for a cue list's associated audio
"""
import importlib
import math
import os
import struct
import time
import wave as wave_module
from unittest.mock import MagicMock

import pytest
from app import _audio_file_path, _cue_active_at, _wav_peaks

# ---------------------------------------------------------------------------
# Pure helper tests
# ---------------------------------------------------------------------------

def _cues():
    return [
        {"at_ms": 500, "action": "blackout", "parameters": {}, "groups": None},
        {"at_ms": 1500, "action": "strobe", "parameters": {"rate": 8}, "groups": None},
        {"at_ms": 2500, "action": "fade", "parameters": {}, "groups": None},
    ]


class TestCueActiveAt:
    def test_exact_match(self):
        assert _cue_active_at(_cues(), 1500)["action"] == "strobe"

    def test_between_cues_picks_most_recent(self):
        assert _cue_active_at(_cues(), 2000)["action"] == "strobe"

    def test_before_first_cue_returns_none(self):
        assert _cue_active_at(_cues(), 0) is None

    def test_after_last_cue_picks_last(self):
        assert _cue_active_at(_cues(), 999_999)["action"] == "fade"

    def test_empty_cues_returns_none(self):
        assert _cue_active_at([], 500) is None


class TestAudioFilePath:
    def test_none_when_no_audio_file(self):
        assert _audio_file_path({}) is None
        assert _audio_file_path({"audio_file": None}) is None

    def test_none_for_absolute_path(self):
        assert _audio_file_path({"audio_file": "/etc/passwd"}) is None

    def test_none_for_traversal(self):
        assert _audio_file_path({"audio_file": "../../etc/passwd"}) is None

    def test_resolves_within_dir(self, monkeypatch, tmp_path):
        import app as app_module
        monkeypatch.setattr(app_module, "CUE_AUDIO_DIR", tmp_path)
        result = app_module._audio_file_path({"audio_file": "song.wav"})
        assert result == (tmp_path / "song.wav").resolve()


def _write_wav(path, framerate=8000, duration_s=1.0, amplitude=1.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(framerate * duration_s)
    max_val = 32767
    frames = bytearray()
    for i in range(n_frames):
        t = i / framerate
        sample = int(amplitude * max_val * math.sin(2 * math.pi * 440 * t))
        frames += struct.pack("<h", sample)
    with wave_module.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(framerate)
        wf.writeframes(bytes(frames))


def _write_square_wav(path, framerate=8000, duration_s=1.0):
    """Full-scale square wave — peak and RMS both ≈ 1.0, useful as a known
    reference value."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(framerate * duration_s)
    max_val = 32767
    frames = bytearray()
    for i in range(n_frames):
        sample = max_val if i % 2 == 0 else -max_val
        frames += struct.pack("<h", sample)
    with wave_module.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(framerate)
        wf.writeframes(bytes(frames))


class TestWavPeaks:
    def test_full_scale_square_wave_peak_near_one(self, tmp_path):
        path = tmp_path / "square.wav"
        _write_square_wav(path, framerate=8000, duration_s=1.0)
        peaks = _wav_peaks(path, resolution_ms=50)
        assert len(peaks) == 20
        assert all(p["peak"] > 0.99 for p in peaks)
        assert all(p["rms"] > 0.99 for p in peaks)

    def test_silence_yields_zero(self, tmp_path):
        path = tmp_path / "silence.wav"
        _write_wav(path, amplitude=0.0, framerate=8000, duration_s=0.5)
        peaks = _wav_peaks(path, resolution_ms=50)
        assert len(peaks) == 10
        assert all(p["peak"] == 0.0 for p in peaks)
        assert all(p["rms"] == 0.0 for p in peaks)

    def test_bucket_count_matches_duration(self, tmp_path):
        path = tmp_path / "tone.wav"
        _write_wav(path, framerate=8000, duration_s=0.33)
        peaks = _wav_peaks(path, resolution_ms=50)
        # ceil(330ms / 50ms) = 7
        assert len(peaks) == 7


# ---------------------------------------------------------------------------
# Flask route tests
# ---------------------------------------------------------------------------

@pytest.fixture
def app_module(tmp_path, monkeypatch):
    """Flask app reloaded with MOCK_DMX=1 and cue-list/audio storage
    redirected into tmp_path so tests never touch ~/.qlcplus."""
    os.environ["MOCK_DMX"] = "1"
    import app as _app_module

    importlib.reload(_app_module)
    _app_module.app.config["TESTING"] = True

    monkeypatch.setattr(_app_module, "CUE_LISTS_FILE", tmp_path / "cue_lists.json")
    monkeypatch.setattr(_app_module, "CUE_AUDIO_DIR", tmp_path / "audio")

    yield _app_module

    os.environ.pop("MOCK_DMX", None)
    importlib.reload(_app_module)


@pytest.fixture
def client(app_module):
    with app_module.app.test_client() as c:
        yield c


def _make_cue_list(client, cues, audio_file=None, name="Test List"):
    body = {"name": name, "cues": cues}
    if audio_file:
        body["audio_file"] = audio_file
    r = client.post("/api/cue_lists", json=body)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["cue_list"]["id"]


class TestPreviewRoute:
    def test_replays_from_the_last_base_cue(self, app_module, client, monkeypatch):
        # Preview shows what a run would have done by now, like a jump: the
        # blackout and the strobe after it, not just the strobe.
        calls = []
        monkeypatch.setattr(
            app_module,
            "execute_lighting_action",
            lambda action_data, target_groups=None: calls.append(
                (action_data, target_groups)
            ),
        )
        cl_id = _make_cue_list(client, [
            {"at_ms": 0, "action": "blackout"},
            {"at_ms": 1000, "action": "strobe", "parameters": {"rate": 8}},
            {"at_ms": 2000, "action": "fade"},
        ])

        r = client.post(f"/api/cue_lists/{cl_id}/preview", json={"at_ms": 1500})

        assert r.status_code == 200
        data = r.get_json()
        assert data["success"] is True
        assert data["applied"]["action"] == "strobe"
        assert [c[0] for c in calls] == [
            {"action": "blackout", "parameters": {}},
            {"action": "strobe", "parameters": {"rate": 8}},
        ]

    def test_boundary_at_exact_cue_timestamp(self, app_module, client, monkeypatch):
        monkeypatch.setattr(app_module, "execute_lighting_action", lambda *a, **k: None)
        cl_id = _make_cue_list(client, [
            {"at_ms": 0, "action": "blackout"},
            {"at_ms": 1000, "action": "strobe"},
        ])
        r = client.post(f"/api/cue_lists/{cl_id}/preview", json={"at_ms": 0})
        assert r.get_json()["applied"]["action"] == "blackout"

    def test_before_first_cue_applies_nothing(self, app_module, client, monkeypatch):
        calls = []
        monkeypatch.setattr(
            app_module, "execute_lighting_action",
            lambda *a, **k: calls.append(1),
        )
        cl_id = _make_cue_list(client, [{"at_ms": 1000, "action": "blackout"}])

        r = client.post(f"/api/cue_lists/{cl_id}/preview", json={"at_ms": 500})

        assert r.status_code == 200
        data = r.get_json()
        assert data["applied"] is None
        assert calls == []

    def test_does_not_start_playback(self, app_module, client, monkeypatch):
        monkeypatch.setattr(app_module, "execute_lighting_action", lambda *a, **k: None)
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}])

        client.post(f"/api/cue_lists/{cl_id}/preview", json={"at_ms": 0})

        r = client.get("/api/cue_lists/active")
        assert r.get_json()["active"] == []

    def test_does_not_cancel_running_cue_list(self, app_module, client, monkeypatch):
        monkeypatch.setattr(app_module, "execute_lighting_action", lambda *a, **k: None)
        cl_id = _make_cue_list(client, [
            {"at_ms": 0, "action": "blackout"},
            {"at_ms": 1000, "action": "strobe"},
        ])
        fake_task = MagicMock()
        app_module._active_cue_lists[cl_id] = {
            "started_at": time.time(),
            "cues_fired": [],
            "task": fake_task,
        }
        try:
            r = client.post(f"/api/cue_lists/{cl_id}/preview", json={"at_ms": 500})
            assert r.status_code == 200
            assert cl_id in app_module._active_cue_lists
            fake_task.cancel.assert_not_called()
        finally:
            app_module._active_cue_lists.pop(cl_id, None)

    def test_unknown_cue_list_404(self, client):
        r = client.post("/api/cue_lists/999999/preview", json={"at_ms": 0})
        assert r.status_code == 404

    def test_missing_body_400(self, app_module, client):
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}])
        r = client.post(f"/api/cue_lists/{cl_id}/preview")
        assert r.status_code == 400

    def test_invalid_at_ms_400(self, app_module, client):
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}])
        r = client.post(f"/api/cue_lists/{cl_id}/preview", json={"at_ms": "not-a-time"})
        assert r.status_code == 400


class TestWaveformRoute:
    def test_returns_peaks_for_valid_audio(self, app_module, client):
        _write_square_wav(app_module.CUE_AUDIO_DIR / "test.wav")
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}], audio_file="test.wav")

        r = client.get(f"/api/cue_lists/{cl_id}/waveform")

        assert r.status_code == 200
        data = r.get_json()
        assert data["success"] is True
        assert data["audio_file"] == "test.wav"
        assert len(data["peaks"]) > 0
        assert data["peaks"][0]["peak"] > 0.9

    def test_no_audio_file_returns_empty(self, app_module, client):
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}])

        r = client.get(f"/api/cue_lists/{cl_id}/waveform")

        assert r.status_code == 200
        data = r.get_json()
        assert data["success"] is True
        assert data["audio_file"] is None
        assert data["peaks"] == []

    def test_missing_file_returns_empty(self, app_module, client):
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}], audio_file="nope.wav")

        r = client.get(f"/api/cue_lists/{cl_id}/waveform")

        assert r.status_code == 200
        assert r.get_json()["peaks"] == []

    def test_path_traversal_returns_empty(self, app_module, client):
        cl_id = _make_cue_list(
            client, [{"at_ms": 0, "action": "blackout"}], audio_file="../../etc/passwd"
        )

        r = client.get(f"/api/cue_lists/{cl_id}/waveform")

        assert r.status_code == 200
        assert r.get_json()["peaks"] == []

    def test_unknown_cue_list_404(self, client):
        r = client.get("/api/cue_lists/999999/waveform")
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# Song length from the waveform: read once per file version
# ---------------------------------------------------------------------------

def test_waveform_duration_is_read_once_per_file_version(app_module, monkeypatch):
    import json as _json

    audio = app_module.CUE_AUDIO_DIR
    audio.mkdir(parents=True, exist_ok=True)
    path = app_module._waveform_sidecar_path(7)

    def write(duration_ms, n_peaks):
        path.write_text(_json.dumps({"audio_file": "song.mp3", "resolution_ms": 50,
                                     "audio_duration_ms": duration_ms,
                                     "peaks": [[0.5, 0.2]] * n_peaks}))

    reads = []
    real = app_module._read_waveform_sidecar
    monkeypatch.setattr(app_module, "_read_waveform_sidecar",
                        lambda cl_id: reads.append(cl_id) or real(cl_id))

    assert app_module._waveform_duration_ms(7) is None      # no file yet
    write(180_000, 10)
    assert app_module._waveform_duration_ms(7) == 180_000
    assert app_module._waveform_duration_ms(7) == 180_000
    assert reads == [7]                                      # parsed once

    write(240_000, 12)                                       # a new waveform (new size)
    assert app_module._waveform_duration_ms(7) == 240_000
    assert reads == [7, 7]

    path.unlink()
    assert app_module._waveform_duration_ms(7) is None


def test_warm_up_reads_every_timeline_song_length(app_module, monkeypatch):
    import json as _json

    app_module.CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    app_module.CUE_LISTS_FILE.write_text(_json.dumps({"next_id": 4, "cue_lists": [
        {"id": 1, "name": "A", "audio_file": "a.mp3", "cues": []},
        {"id": 2, "name": "B", "cues": []},                     # no song
        {"id": 3, "name": "C", "audio_file": "c.mp3", "cues": []},
    ]}))
    for cl_id, ms in ((1, 60_000), (3, 90_000)):
        app_module._waveform_sidecar_path(cl_id).write_text(_json.dumps(
            {"audio_file": "x.mp3", "resolution_ms": 50, "audio_duration_ms": ms, "peaks": [[0.1, 0.1]]}))
    app_module._waveform_meta_cache.clear()

    assert app_module._warm_waveform_durations(pause_s=0) == 2
    assert {k: v[1]["audio_duration_ms"] for k, v in app_module._waveform_meta_cache.items()} == {1: 60_000, 3: 90_000}


# ---------------------------------------------------------------------------
# Stored waveforms: checked once per file version, served without re-encoding
# ---------------------------------------------------------------------------

def _stored_waveform(client, cl_id, peaks, offset_ms=None):
    """Store a waveform through the route (validated, written as the server writes it)."""
    r = client.put(f"/api/cue_lists/{cl_id}/waveform", json={
        "audio_file": "song.mp3", "resolution_ms": 50, "audio_duration_ms": 50 * len(peaks), "peaks": peaks})
    assert r.status_code == 200, r.get_json()
    if offset_ms is not None:
        assert client.patch(f"/api/cue_lists/{cl_id}", json={"audio_offset_ms": offset_ms}).status_code == 200


class TestStoredWaveformCache:
    def _counting(self, app_module, monkeypatch):
        reads = []
        real = app_module._read_waveform_sidecar
        monkeypatch.setattr(app_module, "_read_waveform_sidecar",
                            lambda cl_id: reads.append(cl_id) or real(cl_id))
        validations = []
        real_validate = app_module._validate_waveform
        monkeypatch.setattr(app_module, "_validate_waveform",
                            lambda body: validations.append(1) or real_validate(body))
        return reads, validations

    def test_the_timed_list_poll_checks_the_waveform_once(self, app_module, client, monkeypatch):
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}])
        _stored_waveform(client, cl_id, [[0.5, 0.2], [1.0, 0.7]])
        reads, validations = self._counting(app_module, monkeypatch)

        for _ in range(5):
            audio = client.get(f"/api/cue_lists/{cl_id}").get_json()["cue_list"]["audio"]
            assert audio["waveform_on_pi"] is True
            assert audio["waveform_buckets"] == 2
            assert audio["resolution_ms"] == 50
            assert audio["duration_ms"] == 100
        assert len(validations) == 1                    # once, not once per poll

    def test_a_replaced_waveform_is_checked_again(self, app_module, client, monkeypatch):
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}])
        _stored_waveform(client, cl_id, [[0.5, 0.2]])
        reads, validations = self._counting(app_module, monkeypatch)
        assert client.get(f"/api/cue_lists/{cl_id}").get_json()["cue_list"]["audio"]["waveform_buckets"] == 1

        _stored_waveform(client, cl_id, [[0.5, 0.2], [0.4, 0.1], [0.3, 0.1]])
        assert client.get(f"/api/cue_lists/{cl_id}").get_json()["cue_list"]["audio"]["waveform_buckets"] == 3

        app_module._waveform_sidecar_path(cl_id).unlink()
        audio = client.get(f"/api/cue_lists/{cl_id}").get_json()["cue_list"]["audio"]
        assert audio["waveform_on_pi"] is False and "waveform_buckets" not in audio
        assert cl_id not in app_module._waveform_meta_cache

    def test_a_stored_waveform_is_served_as_stored_with_its_details(self, app_module, client, monkeypatch):
        import json as _json
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}])
        _stored_waveform(client, cl_id, [[0.5, 0.2], [1.0, 0.7]], offset_ms=2000)
        reads, validations = self._counting(app_module, monkeypatch)

        first = client.get(f"/api/cue_lists/{cl_id}/waveform")
        second = client.get(f"/api/cue_lists/{cl_id}/waveform")
        assert first.mimetype == "application/json"
        data = _json.loads(first.get_data())          # strict: no duplicate or broken keys
        assert data == {
            "success": True, "duration_ms": 0, "audio_file": "song.mp3", "resolution_ms": 50,
            "audio_duration_ms": 100, "peaks": [{"peak": 0.5, "rms": 0.2}, {"peak": 1.0, "rms": 0.7}],
            "audio_version": None, "audio_offset_ms": 2000,
        }
        assert second.get_data() == first.get_data()
        assert len(validations) == 1                    # the second fetch only reads the file

    def test_a_hand_written_waveform_is_served_normalised(self, app_module, client):
        import json as _json
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}])
        app_module.CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        app_module._waveform_sidecar_path(cl_id).write_text(_json.dumps(
            {"audio_file": "song.mp3", "resolution_ms": 50, "peaks": [[1.5, 0.25]]}, indent=1))

        data = client.get(f"/api/cue_lists/{cl_id}/waveform").get_json()
        assert data["peaks"] == [{"peak": 1.0, "rms": 0.25}]
        assert data["audio_duration_ms"] == 50
        assert app_module._waveform_meta_cache[cl_id][1]["canonical"] is False

    def test_a_broken_waveform_counts_as_none(self, app_module, client):
        cl_id = _make_cue_list(client, [{"at_ms": 0, "action": "blackout"}])
        app_module.CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        app_module._waveform_sidecar_path(cl_id).write_text('{"audio_file": "song.mp3", "peaks": [')

        assert client.get(f"/api/cue_lists/{cl_id}").get_json()["cue_list"]["audio"]["waveform_on_pi"] is False
        assert client.get(f"/api/cue_lists/{cl_id}/waveform").get_json()["peaks"] == []
