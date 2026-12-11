"""More fixes from the review: short channel-value replies, stores reloaded
after a live capture, and an old capture thread outliving a restart."""
import json

import app as app_module
import pytest
from audio_engine import AudioEngine


class TestChannelsReplyCovers:
    @pytest.mark.parametrize("have, wanted, ok", [
        (50, 50, True),       # the whole rig
        (1, 50, False),       # the one-channel probe's late answer
        (12, 50, False),      # a read-back of channel 12
        (25, 50, True),       # half: room for off-by-one edges
        (1, 1, True),         # the probe itself
        (512, 2000, True),    # one universe's worth of a multi-universe read
        (0, 50, False),
    ])
    def test_cases(self, have, wanted, ok):
        values = {ch: 0 for ch in range(1, have + 1)}
        assert app_module._channels_reply_covers(values, wanted) is ok

    def test_a_short_reply_is_a_failed_read(self, monkeypatch):
        import asyncio

        async def reply(*a, **k):
            return "QLC+API|getChannelsValues|1|255|"     # channel 1 only

        monkeypatch.setattr(app_module, "_qlc_request_reply", reply)
        assert asyncio.run(app_module._fetch_channel_values(50)) == {}
        assert asyncio.run(app_module._fetch_channel_values(1)) == {1: 255}


@pytest.fixture
def palettes_file(monkeypatch, tmp_path):
    path = tmp_path / "palettes.json"
    monkeypatch.setattr(app_module, "PALETTES_FILE", path)
    return path


class TestStoresReloadAfterCapture:
    def test_a_palette_saved_during_a_capture_survives(self, palettes_file, monkeypatch):
        client = app_module.app.test_client()

        def capture(scope, kind):
            # Another request lands while this one waits on QLC+.
            data = app_module._load_palettes()
            data["palettes"].append({"id": data["next_id"], "name": "Meanwhile", "kind": "look",
                                     "scope": {"groups": [], "fixtures": []}, "note": "", "values": {"1": 1}})
            data["next_id"] += 1
            app_module._save_palettes(data)
            return {"1": 255}, None

        monkeypatch.setattr(app_module, "_palette_capture", capture)
        r = client.post("/api/palettes", json={"name": "Captured", "kind": "look"})
        assert r.status_code == 200, r.get_json()
        saved = json.loads(palettes_file.read_text())["palettes"]
        assert sorted(p["name"] for p in saved) == ["Captured", "Meanwhile"]
        assert len({p["id"] for p in saved}) == 2


class TestCaptureRuns:
    def test_an_old_run_ending_leaves_the_new_run_alone(self):
        eng = AudioEngine()
        eng._run, eng._running, eng._level = 2, True, 0.7
        eng._capture_ended("stream closed", streamed=True, run=1)
        state = eng.get_state()
        assert (state["enabled"], state["error"], state["level"]) == (True, None, 0.7)

    def test_the_current_run_ending_clears_it(self):
        eng = AudioEngine()
        eng._run, eng._running, eng._level = 2, True, 0.7
        eng._capture_ended(None, streamed=True, run=2)
        assert eng.get_state()["enabled"] is False
