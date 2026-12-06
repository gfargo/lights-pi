"""Strobe on lights with no strobe channel: they flash their dimmer (or
colour channels) between the look and 0 at the rate, so a strobe cue hits
every targeted light, not only the ones with a strobe channel."""
import asyncio

import app
import pytest

# The studio rig as the Pi reports it (.qxf roles): Pro H 7ch has no strobe
# channel (dimmer, R, G, B, amber, white, UV); the Pro W does (offset 5).
PRO_H = {"id": 0, "name": "Pro H", "universe": 0, "address": 0, "channels": 7}
PRO_W = {"id": 1, "name": "Pro W", "universe": 0, "address": 20, "channels": 9}
PAR_56 = {"id": 3, "name": "56", "universe": 0, "address": 7, "channels": 3}
ROLES = {
    0: {"dimmer": 0, "red": 1, "green": 2, "blue": 3, "amber": 4, "white": 5, "uv": 6, "brightness": [0]},
    1: {"dimmer": 0, "warm": 1, "cool": 2, "amber": 3, "macro": 4, "strobe": 5, "brightness": [0]},
    3: {"red": 0, "green": 1, "blue": 2, "brightness": [0, 1, 2]},
}
RIG = [PRO_H, PRO_W, PAR_56]


@pytest.fixture(autouse=True)
def roles(monkeypatch):
    monkeypatch.setattr(app, "_fixture_roles", lambda f: ROLES.get(f["id"], {}))
    monkeypatch.setattr(app, "_flash_strobe", {"gen": 0, "hz": 0.0, "levels": {}})


class TestPureHelpers:
    def test_flash_offsets_prefer_the_dimmer(self):
        assert app._strobe_flash_offsets(ROLES[0]) == [0]
        assert app._strobe_flash_offsets(ROLES[3]) == [0, 1, 2]
        assert app._strobe_flash_offsets({}) == []

    @pytest.mark.parametrize("rate,hz", [("off", 0.0), (0, 0.0), (None, 0.0), (12, 12.0), ("8Hz", 8.0),
                                         (20, 15.0), (0.1, 0.5)])
    def test_flash_hz(self, rate, hz):
        assert app._strobe_flash_hz(rate) == pytest.approx(hz, abs=0.1)

    def test_levels_skip_fixtures_with_a_strobe_channel(self):
        current = {1: 200, 2: 255, 8: 10, 9: 20, 10: 30, 21: 255}
        assert app._strobe_flash_levels(RIG, current) == {1: 200, 8: 10, 9: 20, 10: 30}

    def test_levels_with_intensity_and_keep(self):
        assert app._strobe_flash_levels([PRO_H], {1: 0}, "50%") == {1: 128}
        # Mid-flash the channel reads 0: a strobe taking over keeps the level.
        assert app._strobe_flash_levels([PRO_H], {1: 0}, keep={1: 180}) == {1: 180}

    def test_lit_phase_starts_dark(self):
        hz = 10  # half-period 50 ms
        assert [app._strobe_flash_lit(t, hz) for t in (0, 0.049, 0.05, 0.099, 0.1)] == [
            False, False, True, True, False]
        assert app._strobe_flash_lit(1.0, 0) is True

    def test_next_edge(self):
        assert app._strobe_flash_next_s(0, 10) == pytest.approx(0.05)
        assert app._strobe_flash_next_s(0.07, 10) == pytest.approx(0.03)
        assert app._strobe_flash_next_s(0.1, 10) == pytest.approx(0.05)

    def test_updates_report_flash_instead_of_skipping(self):
        dmx, updates, per = app._strobe_updates(12, None, RIG)
        assert updates == [(app._absolute_channel(PRO_W, 5), dmx)]
        assert [p["status"] for p in per] == ["flash", "applied", "flash"]
        _, _, per = app._strobe_updates(12, None, [{"id": 9, "name": "x", "universe": 0, "address": 0,
                                                     "channels": 1}])
        assert per[0]["status"] == "skipped"


class TestLiveAction:
    @pytest.fixture
    def rig(self, monkeypatch):
        writes, submitted = [], []
        monkeypatch.setattr(app, "_target_fixtures", lambda groups=None: list(RIG))
        monkeypatch.setattr(app, "set_channel_values", lambda updates: writes.append(list(updates)) or True)
        monkeypatch.setattr(app, "get_current_channel_values", lambda max_ch=None: {1: 255, 8: 255, 9: 0, 10: 64})
        monkeypatch.setattr(app, "_clear_blackout_flag", lambda: None)

        def submit(coro):
            submitted.append(coro)
            coro.close()
        monkeypatch.setattr(app, "_qlc_submit", submit)
        return writes, submitted

    def test_strobe_hits_every_light(self, rig):
        writes, submitted = rig
        out = app.apply_strobe_live(12)
        assert out["success"]
        assert "on 3 fixture(s) (2 by flashing the dimmer), 0 skipped" in out["output"]
        assert writes == [[(app._absolute_channel(PRO_W, 5), app._strobe_dmx_value(12))]]
        assert len(submitted) == 1
        assert app._flash_strobe["levels"] == {1: 255, 8: 255, 9: 0, 10: 64}
        assert app._flash_strobe["hz"] == pytest.approx(12, abs=0.1)

    def test_off_restores_the_look(self, rig):
        writes, _ = rig
        app.apply_strobe_live(12)
        gen = app._flash_strobe["gen"]
        writes.clear()
        out = app.apply_strobe_live("off")
        assert out["success"] and "stopped" in out["output"]
        assert app._flash_strobe["gen"] > gen and app._flash_strobe["levels"] == {}
        assert writes[0] == [(app._absolute_channel(PRO_W, 5), 0)]
        assert writes[1] == [(1, 255), (8, 255), (9, 0), (10, 64)]

    def test_a_new_strobe_takes_over_and_frees_untargeted_channels(self, rig, monkeypatch):
        writes, submitted = rig
        app.apply_strobe_live(12)
        writes.clear()
        monkeypatch.setattr(app, "_target_fixtures", lambda groups=None: [PRO_H])
        app.apply_strobe_live(6, target_groups=["Pro H only"])
        assert app._flash_strobe["levels"] == {1: 255}
        assert writes == [[(8, 255), (9, 0), (10, 64)]]   # the 56 back to its look
        assert len(submitted) == 2

    def test_writes_during_the_flash_change_its_look(self, rig):
        app.apply_strobe_live(12)
        app._note_flash_strobe_base([(1, 90), (99, 5), ("x", 1)])
        assert app._flash_strobe["levels"][1] == 90
        assert 99 not in app._flash_strobe["levels"]

    def test_blackout_stops_without_restoring(self, rig):
        writes, _ = rig
        app.apply_strobe_live(12)
        writes.clear()
        assert app._flash_strobe_stop(restore=False) == 4
        assert writes == [] and app._flash_strobe["levels"] == {}


def test_runner_flashes_until_stopped(monkeypatch):
    frames = []

    async def send(commands, gen):
        if app._flash_strobe["gen"] != gen:
            return False
        frames.append(commands)
        return True
    monkeypatch.setattr(app, "_send_if_flash_current", send)
    app._flash_strobe = {"gen": 1, "hz": 15.0, "levels": {1: 200, 8: 50}}

    async def main():
        task = asyncio.ensure_future(app._run_flash_strobe_async(1))
        await asyncio.sleep(0.15)
        app._flash_strobe = {"gen": 2, "hz": 0.0, "levels": {}}
        await asyncio.wait_for(task, 1)
    asyncio.run(main())
    assert frames[0] == ["CH|1|0", "CH|8|0"]           # dark first: the hit shows at once
    assert frames[1] == ["CH|1|200", "CH|8|50"]
    assert 3 <= len(frames) <= 7                        # ~4.5 edges in 150 ms at 15 Hz
