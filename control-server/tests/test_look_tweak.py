"""look_tweak: the context the model sees, merging its proposed levels into
the look, and the per-fixture change list."""
import json

import look_tweak


def rgb_fixture(fid, address, label, dimmer=False):
    """A fixture with [dimmer,] red, green, blue at *address* (0-based)."""
    names = (["Dimmer"] if dimmer else []) + ["Red", "Green", "Blue"]
    roles = {n.lower(): i for i, n in enumerate(names)}
    roles["brightness"] = [roles["dimmer"]] if dimmer else [roles["red"], roles["green"], roles["blue"]]
    return {
        "id": fid, "name": f"Par {fid}", "stage_label": label, "universe": 0, "address": address,
        "channels": len(names), "roles": roles,
        "channel_info": [{"offset": i, "name": n, "role": n.lower()} for i, n in enumerate(names)],
    }


# L1: ch 1-3 (no dimmer); L2: ch 11-14 (dimmer 11); L3: ch 21-23, not in the look
FIXTURES = [rgb_fixture(7, 0, "L1"), rgb_fixture(5, 10, "L2", dimmer=True), rgb_fixture(4, 20, "L3")]
LOOK = {"1": 255, "2": 0, "3": 40, "11": 200, "12": 0, "13": 0, "14": 255}


class TestCovered:
    def test_a_full_look_covers_every_channel(self):
        assert look_tweak.covered_channels(FIXTURES, "look") == {
            7: [1, 2, 3], 5: [11, 12, 13, 14], 4: [21, 22, 23]}

    def test_a_colour_palette_covers_only_colour(self):
        assert look_tweak.covered_channels(FIXTURES, "color")[5] == [12, 13, 14]

    def test_an_intensity_palette_covers_the_dimmer_or_the_colour(self):
        cov = look_tweak.covered_channels(FIXTURES, "intensity")
        assert cov[5] == [11] and cov[7] == [1, 2, 3]


class TestContext:
    def ctx(self, **kw):
        return look_tweak.build_context({"kind": "palette", "name": "Storm"}, LOOK, FIXTURES, "look",
                                        groups=[{"name": "Center", "fixtures": [5, 99]}], **kw)

    def test_fixtures_in_stage_order_with_levels(self):
        rows = self.ctx()["fixtures"]
        assert [r["label"] for r in rows] == ["L1", "L2", "L3"]
        assert rows[0]["channels"][0] == {"ch": 1, "name": "Red", "role": "red", "level": 255}
        assert rows[0]["color"] == "#ff0028" and rows[0]["no_dimmer"] is True
        assert "no_dimmer" not in rows[1]

    def test_a_fixture_outside_the_look_has_no_levels(self):
        l3 = self.ctx()["fixtures"][2]
        assert l3["in_look"] is False and "color" not in l3
        assert all("level" not in c for c in l3["channels"])

    def test_groups_by_stage_label(self):
        assert self.ctx()["groups"] == [{"name": "Center", "fixtures": ["L2"]}]

    def test_the_message_carries_the_request(self):
        msg = look_tweak.user_message(self.ctx(cue={"at": "10:06.000"}), "more purple")
        assert msg.endswith("Change Storm: more purple")
        assert json.loads(msg.split("\n", 1)[1].split("\n\n")[0])["cue"] == {"at": "10:06.000"}


class TestApply:
    covered = look_tweak.covered_channels(FIXTURES, "look")

    def test_changes_merge_over_the_look(self):
        values, err = look_tweak.apply_changes(LOOK, [{"ch": 3, "level": 200}, {"ch": 11, "level": 120}], self.covered)
        assert err is None
        assert values == {**LOOK, "3": 200, "11": 120}

    def test_a_new_fixture_comes_in_whole(self):
        values, err = look_tweak.apply_changes(LOOK, [{"ch": 21, "level": 255}], self.covered)
        assert err is None and values["21"] == 255 and values["22"] == 0 and values["23"] == 0

    def test_an_unknown_channel_is_refused(self):
        _, err = look_tweak.apply_changes(LOOK, [{"ch": 400, "level": 9}], self.covered)
        assert "Channel 400" in err

    def test_a_channel_the_kind_does_not_cover_is_refused(self):
        colour = look_tweak.covered_channels(FIXTURES, "color")
        _, err = look_tweak.apply_changes(LOOK, [{"ch": 11, "level": 9}], colour)
        assert "Channel 11" in err

    def test_out_of_range_and_junk(self):
        assert "out of range" in look_tweak.apply_changes(LOOK, [{"ch": 1, "level": 300}], self.covered)[1]
        assert look_tweak.apply_changes(LOOK, [{"ch": True, "level": 3}], self.covered)[1]
        assert look_tweak.apply_changes(LOOK, [], self.covered)[1]
        assert look_tweak.apply_changes(LOOK, "x", self.covered)[1]

    def test_no_change_is_an_error(self):
        _, err = look_tweak.apply_changes(LOOK, [{"ch": 1, "level": 255}], self.covered)
        assert "already has" in err


def test_level_changes_by_fixture():
    after = {**LOOK, "3": 200, "21": 255, "22": 0, "23": 0}
    out = look_tweak.level_changes(LOOK, after, FIXTURES)
    assert out == [
        {"fixture_id": 7, "fixture": "L1", "channels": [{"ch": 3, "name": "Blue", "before": 40, "after": 200}]},
        {"fixture_id": 4, "fixture": "L3", "channels": [
            {"ch": 21, "name": "Red", "before": None, "after": 255},
            {"ch": 22, "name": "Green", "before": None, "after": 0},
            {"ch": 23, "name": "Blue", "before": None, "after": 0}]},
    ]
