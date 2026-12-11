"""A brightness fade lets go of channels something else writes, and a newer
fade (or a blackout) ends it. Slow cues don't run on the hub drainer."""
import asyncio
import threading

import app as app_module
from app import _fade_brightness_frame


class TestFadeFrame:
    def test_interpolates_and_clamps(self):
        assert _fade_brightness_frame([(1, 200), (2, 0)], 0, 0.5, set()) == [(1, 100), (2, 0)]
        assert _fade_brightness_frame([(1, 200)], 999, 1.0, set()) == [(1, 255)]

    def test_skips_overridden_channels(self):
        assert _fade_brightness_frame([(1, 200), (2, 200)], 0, 1.0, {2}) == [(1, 0)]


def run_fade(monkeypatch, state, channels, during=None, steps=4):
    """Run the fade coroutine with sends captured; *during(step)* runs after
    each send (standing in for a hub write between frames)."""
    sent = []

    async def send(commands):
        sent.append(list(commands))
        if during is not None:
            during(len(sent))

    monkeypatch.setattr(app_module, "_qlc_send_commands", send)
    monkeypatch.setattr(app_module, "_bright_fade", state)
    done = asyncio.run(app_module._fade_brightness_async(channels, 0, 0, steps, state))
    return done, sent


class TestFadeRun:
    def test_runs_to_the_target(self, monkeypatch):
        state = {"overridden": set(), "fading": True}
        done, sent = run_fade(monkeypatch, state, [(1, 200)])
        assert done is True
        assert sent[-1] == ["CH|1|0"]
        assert state["fading"] is False

    def test_a_written_channel_is_left_alone(self, monkeypatch):
        state = {"overridden": set(), "fading": True}

        def scene_recalled(step):
            if step == 1:
                app_module._note_brightness_fade_external_write([(2, 255)])

        done, sent = run_fade(monkeypatch, state, [(1, 200), (2, 200)], during=scene_recalled)
        assert done is True
        assert sent[0] == ["CH|1|150", "CH|2|150"]
        assert all(cmds == [c for c in cmds if c.startswith("CH|1|")] for cmds in sent[1:])

    def test_a_newer_fade_ends_it(self, monkeypatch):
        state = {"overridden": set(), "fading": True}

        def newer(step):
            if step == 2:
                app_module._bright_fade = {"overridden": set(), "fading": True}

        done, sent = run_fade(monkeypatch, state, [(1, 200)], during=newer)
        assert done is False
        assert len(sent) == 2

    def test_writes_are_ignored_when_no_fade_runs(self, monkeypatch):
        state = {"overridden": set(), "fading": False}
        monkeypatch.setattr(app_module, "_bright_fade", state)
        app_module._note_brightness_fade_external_write([(1, 0)])
        assert state["overridden"] == set()


class TestSlowCueDispatch:
    def fire(self, monkeypatch, action):
        ran = threading.Event()
        where = {}

        def now(*args):
            where["thread"] = threading.current_thread()
            ran.set()

        monkeypatch.setattr(app_module, "_fire_cue_now", now)
        app_module._fire_cue(1, 0, action, {"action": action, "parameters": {}}, None)
        assert ran.wait(2)
        return where["thread"]

    def test_generate_scene_gets_its_own_thread(self, monkeypatch):
        assert self.fire(monkeypatch, "generate_scene") is not threading.current_thread()

    def test_other_cues_run_inline_in_order(self, monkeypatch):
        assert self.fire(monkeypatch, "activate_scene") is threading.current_thread()
