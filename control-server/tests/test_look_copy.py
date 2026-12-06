"""look_copy: copying one scene's or palette's levels into another (#258)."""
from look_copy import clean_ref, fixture_pairs, fixture_val_text, same_look

FIXTURES = [
    {"id": 1, "universe": 0, "address": 0, "channels": 1},   # channel 1
    {"id": 2, "universe": 0, "address": 1, "channels": 3},   # channels 2-4
    {"id": 7, "universe": 1, "address": 9, "channels": 2},   # channels 522-523
]


class TestCleanRef:
    def test_valid(self):
        assert clean_ref({"kind": "scene", "name": " SW Finale "}, "target") == (
            {"kind": "scene", "name": "SW Finale"}, None)

    def test_errors(self):
        assert clean_ref("SW", "target")[1] == "target must be an object with kind and name"
        assert clean_ref({"kind": "chase", "name": "x"}, "source")[1] == "source.kind must be scene or palette"
        assert clean_ref({"kind": "palette", "name": "  "}, "source")[1] == "source.name is required"


def test_same_look_ignores_case_but_not_kind():
    assert same_look({"kind": "scene", "name": "Warm"}, {"kind": "scene", "name": "warm"})
    assert not same_look({"kind": "scene", "name": "Warm"}, {"kind": "palette", "name": "Warm"})


class TestFixturePairs:
    def test_groups_by_fixture_with_sorted_offsets(self):
        assert fixture_pairs(FIXTURES, {"4": 30, "1": 200, "2": 10, "523": 5}) == {
            "1": [(0, 200)], "2": [(0, 10), (2, 30)], "7": [(1, 5)]}

    def test_drops_uncovered_channels_and_clamps(self):
        assert fixture_pairs(FIXTURES, {"5": 99, "3": 300, "x": 1}) == {"2": [(1, 255)]}

    def test_empty(self):
        assert fixture_pairs(FIXTURES, {}) == {}
        assert fixture_pairs(FIXTURES, None) == {}


def test_fixture_val_text():
    assert fixture_val_text([(0, 10), (2, 30)]) == "0,10,2,30"
