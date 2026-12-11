"""integrity.py: broken references between the show's stores."""
import json

import integrity
import pytest

FIXTURES = [
    {"id": 1, "name": "Dimmer", "universe": 0, "address": 0, "channels": 1},
    {"id": 2, "name": "RGB", "universe": 0, "address": 1, "channels": 3},
]
FUNCTIONS = [
    {"id": "0", "name": "Warm", "type": "Scene"},
    {"id": "5", "name": "Pulse", "type": "Chaser"},
]


def _scan(stores=None, fixtures=FIXTURES, functions=FUNCTIONS, **kw):
    texts = {name: json.dumps(data) for name, data in (stores or {}).items()}
    return integrity.scan(texts, fixtures, functions, **kw)


def _msgs(report, severity=None):
    return [f["message"] for f in report["findings"] if severity is None or f["severity"] == severity]


def test_clean_show_is_ok():
    report = _scan({
        "cue_lists.json": {"cue_lists": [{"id": 1, "name": "Song", "cues": [
            {"at_ms": 0, "action": "activate_scene", "parameters": {"scene": "warm"}},
            {"at_ms": 500, "action": "start_chase", "parameters": {"chase": "5"}},
            {"at_ms": 900, "action": "apply_palette", "parameters": {"palette": "Blue"}},
            {"at_ms": 1200, "action": "start_effect", "parameters": {"effect": "front-wave"}},
            {"at_ms": 1500, "action": "stop_effect", "parameters": {}},
            {"at_ms": 2000, "action": "blackout", "parameters": {}, "groups": ["front"]}]}]},
        "cue_stacks.json": {"stacks": [{"id": 1, "name": "Act 1", "cues": [
            {"number": 1, "look": {"scene_id": "0"}},
            {"number": 2, "look": {"palettes": ["3"]}, "effects_start": ["Front wave"], "effects_stop": "all"},
            {"number": 3, "look": {"values": {"2": 255}}},
            {"number": 4, "look": {"cue_list": "1"}}]}]},
        "palettes.json": {"palettes": [{"id": 3, "name": "Blue", "values": {"4": 255},
                                        "scope": {"groups": ["front"], "fixtures": [2]}}]},
        "effects.json": {"effects": [{"id": 1, "name": "Front wave", "groups": ["front"], "fixtures": []}]},
        "fixture_groups.json": {"groups": {"front": {"fixtures": [1, 2]}}},
        "stage_layout.json": {"room": {}, "positions": {"1": {}, "2": {}}},
    })
    assert report["status"] == "ok", report["findings"]
    assert report["counts"]["timelines"] == 1 and report["counts"]["cue_stacks"] == 1
    assert report["summary"].startswith("Everything resolves")


def test_missing_references_fail():
    report = _scan({
        "cue_lists.json": {"cue_lists": [{"id": 1, "name": "Song", "cues": [
            {"at_ms": 61500, "action": "activate_scene", "parameters": {"scene": "Gone"}},
            {"at_ms": 0, "action": "start_effect", "parameters": {"effect": "Nope"}}]}]},
        "cue_stacks.json": {"stacks": [{"id": 1, "name": "Act 1", "cues": [
            {"number": 1, "label": "Open", "look": {"scene_id": "99"}},
            {"number": 2, "look": {"palettes": ["x", "y"]}}]}]},
    })
    fails = _msgs(report, "fail")
    assert report["status"] == "fail" and report["fails"] == 4
    assert any("1:01.5 uses scene 'Gone'" in m for m in fails)
    assert any("effect 'Nope'" in m for m in fails)
    assert any("Cue 1 (Open): scene '99'" in m for m in fails)
    assert any("none of its palettes exist" in m for m in fails)


def test_partial_and_soft_problems_warn():
    report = _scan({
        "cue_stacks.json": {"stacks": [{"id": 1, "name": "S", "cues": [
            {"number": 1, "look": {"palettes": ["Blue", "Gone"]}, "effects_start": ["Missing fx"]},
            {"number": 2, "look": {"values": {"2": 1, "300": 4}}}]}]},
        "palettes.json": {"palettes": [{"id": 3, "name": "Blue", "values": {"4": 255, "200": 1},
                                        "scope": {"groups": ["nope"], "fixtures": [9]}}]},
        "effects.json": {"effects": [{"id": 1, "name": "E", "groups": [], "fixtures": [7], "palettes": [42]}]},
        "fixture_groups.json": {"front": {"fixtures": [1, 8]}},
    })
    assert report["status"] == "warn" and report["fails"] == 0
    warns = " | ".join(_msgs(report, "warn"))
    for text in ("palette 'Gone'", "effect 'Missing fx'", "1 channel no fixture uses", "group 'nope'",
                 "fixture 9", "1 of its channels", "fixture 7", "palette '42'", "Lists fixture 8"):
        assert text in warns, text


def test_duplicate_cue_numbers_fail():
    report = _scan({"cue_stacks.json": {"stacks": [{"id": 1, "name": "S", "cues": [
        {"number": 1, "look": {"scene_id": "0"}}, {"number": 1, "look": {"scene_id": "0"}}]}]}})
    assert any("used more than once" in m for m in _msgs(report, "fail"))


def test_palette_with_no_patched_channel_fails():
    report = _scan({"palettes.json": {"palettes": [{"id": 1, "name": "Old", "values": {"400": 9}}]}})
    assert any("does nothing" in m for m in _msgs(report, "fail"))


def test_unreadable_and_quarantined_files():
    report = integrity.scan({"cue_stacks.json": "{not json", "palettes.json": None}, FIXTURES, FUNCTIONS,
                            quarantined=["effects.json.corrupt-20261120-193045"])
    fails, warns = _msgs(report, "fail"), _msgs(report, "warn")
    assert any("Can't be read" in m for m in fails)
    assert any("on 2026-11-20 19:30" in m and "moved aside" in m for m in warns)


def test_workspace_overlap_and_overrun():
    fixtures = FIXTURES + [{"id": 3, "name": "Late", "universe": 0, "address": 2, "channels": 2},
                           {"id": 4, "name": "Edge", "universe": 0, "address": 510, "channels": 7}]
    report = _scan(fixtures=fixtures)
    fails = _msgs(report, "fail")
    assert any("Share DMX channels 3-4" in m for m in fails)
    assert any("Runs past channel 512" in m for m in fails)
    # Fixtures in different universes never overlap.
    other = [dict(FIXTURES[1], id=5, universe=1)]
    assert _scan(fixtures=FIXTURES + other)["status"] == "ok"


def test_song_only_waveform_warns():
    stores = {"cue_lists.json": {"cue_lists": [{"id": 4, "name": "Song", "audio_file": "a.mp3", "cues": []}]}}
    assert _scan(stores, audio_saved={4: False})["status"] == "warn"
    assert _scan(stores, audio_saved={4: True})["status"] == "ok"


def test_stage_plan_is_info_only():
    report = _scan({"stage_layout.json": {"positions": {"1": {}, "77": {}}}})
    assert report["status"] == "ok"
    infos = _msgs(report, "info")
    assert any("Not placed" in m and "'RGB'" in m for m in infos)
    assert any("no longer in the workspace" in m for m in infos)


def test_workspace_error_fails():
    report = integrity.scan({}, [], [], workspace_error="The workspace file is missing.")
    assert report["status"] == "fail"


def test_patched_channels():
    assert integrity.patched_channels(FIXTURES) == {1, 2, 3, 4}
    assert 513 in integrity.patched_channels([{"universe": 1, "address": 0, "channels": 1}])


def test_audio_react_cues_on_missing_groups_warn():
    report = _scan({
        "cue_stacks.json": {"stacks": [{"id": 1, "name": "S", "cues": [
            {"number": 1, "look": {"values": {"1": 255}},
             "audio_react": {"effect": "flash", "groups": ["front", "gone"]}},
            {"number": 2, "look": {"values": {"1": 0}},
             "audio_react": {"effect": "spectrum", "bands": {"low": ["back"], "high": [2, "1"]}}}]}]},
        "cue_lists.json": {"cue_lists": [{"id": 1, "name": "T", "cues": [
            {"at_ms": 0, "action": "audio_react", "parameters": {"effect": "flash", "groups": ["front"]}},
            {"at_ms": 1000, "action": "audio_react", "parameters": {"effect": "amplitude", "groups": ["x"]}},
            {"at_ms": 2000, "action": "audio_react_stop", "parameters": {}}]}]},
        "fixture_groups.json": {"front": {"fixtures": [1]}},
    })
    warns = _msgs(report, "warn")
    assert any("Cue 1" in w and "'gone'" in w and "'front'" not in w for w in warns)
    assert any("Cue 2" in w and "'back'" in w for w in warns)
    assert any("0:01" in w and "'x'" in w for w in warns)
    assert report["fails"] == 0 and len(warns) == 3


def test_cue_stack_timeline_looks():
    lists = {"cue_lists": [
        {"id": 3, "name": "Bedroom", "cues": [
            {"at_ms": 0, "action": "activate_scene", "parameters": {"scene": "warm"}}]},
        {"id": 4, "name": "Empty", "cues": []}]}
    report = _scan({
        "cue_lists.json": lists,
        "cue_stacks.json": {"stacks": [{"id": 1, "name": "Show", "cues": [
            {"number": 1, "look": {"cue_list": "3"}},
            {"number": 2, "look": {"cue_list": "bedroom"}},
            {"number": 3, "look": {"cue_list": "4"}},
            {"number": 4, "look": {"cue_list": "99"}},
            {"number": 5, "look": {}}]}]},
    })
    fails, warns = _msgs(report, "fail"), _msgs(report, "warn")
    assert not any("Cue 1" in m or "Cue 2" in m for m in fails + warns)
    assert any("Cue 3" in m and "'Empty' has no cues" in m for m in warns)
    assert any("Cue 4" in m and "timeline '99' doesn't exist" in m for m in fails)
    assert any("Cue 5 has no look" in m for m in fails)


def test_timeline_looks_without_timelines_store_fail():
    report = _scan({"cue_stacks.json": {"stacks": [{"id": 1, "name": "Show", "cues": [
        {"number": 1, "look": {"cue_list": "3"}}]}]}})
    assert any("timeline '3' doesn't exist" in m for m in _msgs(report, "fail"))


# ---------------------------------------------------------------------------
# Stores that parse but are shaped wrong: reported, never a crash, never
# "Everything resolves".
# ---------------------------------------------------------------------------

WRONG_SHAPES = {
    "palette scope is a list": {"palettes.json": {"palettes": [
        {"name": "P", "scope": ["front"], "values": {"1": 5}}]}},
    "palette scope groups is text": {"palettes.json": {"palettes": [
        {"name": "P", "scope": {"groups": "front"}, "values": {"1": 5}}]}},
    "palette values is a list": {"palettes.json": {"palettes": [{"name": "P", "values": [1, 2]}]}},
    "timeline cues is a number": {"cue_lists.json": {"cue_lists": [{"id": 1, "name": "T", "cues": 5}]}},
    "cue_lists is a number": {"cue_lists.json": {"cue_lists": 5}},
    "cue groups is text": {"cue_lists.json": {"cue_lists": [{"id": 1, "name": "T", "cues": [
        {"at_ms": 0, "action": "blackout", "groups": "front"}]}]}},
    "stack cues is a number": {"cue_stacks.json": {"stacks": [{"id": 1, "name": "S", "cues": 3}]}},
    "stacks is a number": {"cue_stacks.json": {"stacks": 3}},
    "look palettes is a number": {"cue_stacks.json": {"stacks": [{"id": 1, "name": "S", "cues": [
        {"number": 1, "look": {"palettes": 5}}]}]}},
    "look values is a list": {"cue_stacks.json": {"stacks": [{"id": 1, "name": "S", "cues": [
        {"number": 1, "look": {"values": [1, 2]}}]}]}},
    "palettes is a number": {"palettes.json": {"palettes": 7}},
    "effects is an object": {"effects.json": {"effects": {"a": 1}}},
    "effect palettes is a number": {"effects.json": {"effects": [{"name": "E", "palettes": 2}]}},
    "group fixtures is a number": {"fixture_groups.json": {"groups": {"front": {"fixtures": 3}}}},
    "groups file is a list": {"fixture_groups.json": ["front"]},
    "timelines file is a list": {"cue_lists.json": []},
    "cue stacks file is a number": {"cue_stacks.json": 4},
}


@pytest.mark.parametrize("case", sorted(WRONG_SHAPES))
def test_wrong_shapes_are_reported_not_raised(case):
    report = _scan(WRONG_SHAPES[case])
    assert report["status"] == "fail", report
    assert not report["summary"].startswith("Everything resolves")
    assert any("should be" in m or "Holds" in m for m in _msgs(report, "fail")), _msgs(report)


def test_audio_react_bands_as_numbers_are_ignored():
    report = _scan({"cue_stacks.json": {"stacks": [{"id": 1, "name": "S", "cues": [
        {"number": 1, "look": {"values": {"1": 9}}, "audio_react": {"bands": {"low": 3}, "groups": 4}}]}]}})
    assert report["fails"] == 0


def test_stage_positions_as_a_list_warns():
    report = _scan({"stage_layout.json": {"positions": [1, 2]}})
    assert any("positions should be an object" in m for m in _msgs(report, "warn"))


def test_a_check_that_raises_becomes_a_failure(monkeypatch):
    def boom(*_args):
        raise KeyError("id")
    monkeypatch.setattr(integrity, "check_effects", boom)
    report = _scan({"effects.json": {"effects": []}})
    fails = [f for f in report["findings"] if f["severity"] == "fail"]
    assert report["status"] == "fail"
    assert fails[0]["area"] == "Effects" and "Couldn't be checked (KeyError" in fails[0]["message"]


def test_shapes_leave_good_stores_alone():
    assert integrity.check_shapes({"cue_lists.json": {"next_id": 1}, "palettes.json": {"palettes": []},
                                   "fixture_groups.json": {"front": {"fixtures": [1]}}}) == []


@pytest.mark.parametrize("ms, text", [(1e999, "?"), (float("nan"), "?"), ("x", "?"), (None, "?"), (61500, "1:01.5")])
def test_fmt_ms_never_raises(ms, text):
    assert integrity._fmt_ms(ms) == text


@pytest.mark.parametrize("data", [
    {"cue_lists": 5},
    {"cue_lists": [{"id": 1, "cues": [{"at_ms": 1e999, "action": "audio_react", "groups": 3,
                                        "parameters": 7}]}]},
    {"cue_lists": [{"id": 1, "cues": [{"at_ms": 0, "groups": {"a": 1}}]}]},
])
def test_misshapen_cue_lists_are_findings_not_crashes(data):
    report = integrity.scan({"cue_lists.json": json.dumps(data)}, [], [])
    assert report["status"] == "fail"
    assert not any("Couldn't be checked" in f["message"] for f in report["findings"])
