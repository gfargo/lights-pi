"""stage_names: the Stage plan's left-to-right order and per-fixture labels."""
import stage_names

FIXTURES = [{"id": i, "name": f"SlimPAR [{i}]"} for i in range(4)]


def test_clean_labels_trims_collapses_and_drops_blanks():
    raw = {"0": "  L1 ", 1: "Stage   left\twash", "2": "", "3": "   ", "4": 7, "5": None,
           "6": "x" * 40}
    assert stage_names.clean_labels(raw) == {
        "0": "L1", "1": "Stage left wash", "6": "x" * stage_names.LABEL_MAX}


def test_clean_labels_ignores_non_dicts():
    assert stage_names.clean_labels(None) == {}
    assert stage_names.clean_labels(["L1"]) == {}


def test_stage_ordered_follows_plan_and_adds_labels():
    layout = {"positions": {"3": {"x": 1, "y": 0}, "0": {"x": 5, "y": 0}, "2": {"x": 3, "y": 0}},
              "labels": {"3": "L1", "2": " L2 "}}
    out = stage_names.stage_ordered(FIXTURES, layout)
    # Placed left to right, then the unplaced one (id 1).
    assert [f["id"] for f in out] == [3, 2, 0, 1]
    assert [f["stage_label"] for f in out] == ["L1", "L2", "", ""]
    # QLC+ ids and names are untouched, and the input isn't changed.
    assert [f["name"] for f in out] == ["SlimPAR [3]", "SlimPAR [2]", "SlimPAR [0]", "SlimPAR [1]"]
    assert "stage_label" not in FIXTURES[0]


def test_stage_ordered_without_layout_keeps_given_order():
    out = stage_names.stage_ordered(FIXTURES, None)
    assert [f["id"] for f in out] == [0, 1, 2, 3]
    assert all(f["stage_label"] == "" for f in out)


def test_with_labels_keeps_order():
    out = stage_names.with_labels(FIXTURES, {"labels": {"1": "Wash"}, "positions": {"3": {"x": 0, "y": 0}}})
    assert [f["id"] for f in out] == [0, 1, 2, 3]
    assert out[1]["stage_label"] == "Wash"
