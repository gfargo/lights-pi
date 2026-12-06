"""cue_edit: the pure half of Ask AI to change a timeline cue."""
import json

import cue_edit

SCENE = {"at_ms": 32000, "action": "activate_scene",
         "parameters": {"scene": "SW Water Up", "fade_ms": 3000}, "groups": None}


def cues():
    return [
        {"at_ms": 0, "action": "blackout", "parameters": {}, "groups": None},
        {"at_ms": 10000, "action": "apply_palette", "parameters": {"palette": "Ice"}, "groups": ["front"]},
        dict(SCENE),
        {"at_ms": 40000, "action": "start_effect", "parameters": {"effect": "Drift"}, "groups": None},
        {"at_ms": 50000, "action": "stop_effect", "parameters": {}, "groups": None},
        {"at_ms": 60000, "action": "blackout", "parameters": {}, "groups": None},
    ]


class TestPrompt:
    def test_trims(self):
        assert cue_edit.clean_prompt("  colder  ") == ("colder", None)

    def test_empty_and_wrong_type(self):
        assert cue_edit.clean_prompt("   ")[1]
        assert cue_edit.clean_prompt(None)[1]

    def test_too_long(self):
        assert cue_edit.clean_prompt("x" * (cue_edit.PROMPT_MAX_CHARS + 1))[1]


class TestDescribe:
    def test_scene_with_fade(self):
        assert cue_edit.describe_cue(SCENE) == "scene SW Water Up, fade 3s"

    def test_palette_on_groups(self):
        assert cue_edit.describe_cue(cues()[1]) == "palette Ice on front"

    def test_stop_all_effects(self):
        assert cue_edit.describe_cue(cues()[4]) == "stop effect (all)"

    def test_other_action(self):
        assert cue_edit.describe_cue({"action": "strobe", "parameters": {"rate": 8}}) == "strobe rate=8"


class TestSong:
    def test_keeps_known_fields_and_caps_moments(self):
        song = {"tempo_bpm": 128.04, "section": "build into a drop", "junk": 1,
                "moments": [{"kind": "drop", "at_ms": 30000 + i, "what": "bass comes in", "db": 9.26}
                            for i in range(30)]}
        out = cue_edit.clean_song(song)
        assert out["tempo_bpm"] == 128.0
        assert out["section"] == "build into a drop"
        assert "junk" not in out
        assert len(out["moments"]) == cue_edit.MAX_MOMENTS
        assert out["moments"][0] == {"kind": "drop", "at": "0:30.000", "at_ms": 30000,
                                     "what": "bass comes in", "db": 9.3}

    def test_drops_bad_values(self):
        out = cue_edit.clean_song({"tempo_bpm": float("nan"), "moments": [{"kind": "drop"}, "x",
                                                                          {"kind": "build", "at_ms": 5, "end_ms": 9}]})
        assert out == {"moments": [{"kind": "build", "at": "0:00.005", "at_ms": 5, "until": "0:00.009"}]}

    def test_nothing_useful_is_none(self):
        assert cue_edit.clean_song({"tempo_bpm": 9999}) is None
        assert cue_edit.clean_song("loud") is None


class TestContext:
    def test_cue_neighbours_and_hold(self):
        ctx = cue_edit.build_context("Shadow World", cues(), 2, song={"tempo_bpm": 77.0})
        assert ctx["cue"]["number"] == 3 and ctx["cue"]["of"] == 6
        assert ctx["cue"]["holds_for"] == "0:08.000"
        assert [c["at_ms"] for c in ctx["before"]] == [0, 10000]
        assert [c["at_ms"] for c in ctx["after"]] == [40000, 50000]
        assert ctx["song"] == {"tempo_bpm": 77.0}
        assert "rig" not in ctx

    def test_last_cue_holds_to_the_end(self):
        ctx = cue_edit.build_context("x", cues(), 5)
        assert ctx["cue"]["holds_for"] == "until the end"
        assert ctx["after"] == []

    def test_user_message_carries_context_and_request(self):
        ctx = cue_edit.build_context("x", cues(), 2)
        msg = cue_edit.user_message(ctx, "make it colder")
        assert msg.endswith("Change cue 3 (0:32.000): make it colder")
        assert json.loads(msg.split("\n", 1)[1].split("\n\n")[0])["cue"]["at_ms"] == 32000

    def test_rig_summary(self):
        rig = cue_edit.summarize_rig(
            fixtures=[{"id": 1, "name": "Par", "manufacturer": "Chauvet", "model": "SlimPAR", "channels": 7}],
            groups=[{"name": "front", "fixtures": [1, 2]}],
            scenes=[{"name": "A"}, {"name": ""}],
            palettes=[{"name": "Ice", "kind": "color"}],
            effects=[{"name": "Drift", "type": "color_cycle"}],
            chases=[{"name": "Run"}],
        )
        assert rig == {
            "fixtures": [{"id": 1, "name": "Par", "model": "Chauvet SlimPAR", "channels": 7}],
            "groups": [{"name": "front", "fixtures": 2}],
            "scenes": ["A"],
            "palettes": [{"name": "Ice", "kind": "color"}],
            "effects": [{"name": "Drift", "type": "color_cycle"}],
            "chases": ["Run"],
        }

    def test_rig_caps_long_lists(self):
        rig = cue_edit.summarize_rig(scenes=[{"name": f"S{i}"} for i in range(500)])
        assert len(rig["scenes"]) == cue_edit.MAX_NAMES


class TestProposal:
    def test_only_named_fields_change(self):
        cue, err = cue_edit.proposal_to_cue(SCENE, {"scene": "SW Water Ice", "summary": "colder"})
        assert err is None
        assert cue == {"at_ms": 32000, "action": "activate_scene",
                       "parameters": {"scene": "SW Water Ice", "fade_ms": 3000}, "groups": None}

    def test_switch_to_palette_keeps_fade_only_if_given(self):
        cue, _ = cue_edit.proposal_to_cue(SCENE, {"action": "apply_palette", "palette": "Ice", "fade_s": 0.5})
        assert cue["parameters"] == {"palette": "Ice", "fade_ms": 500}
        cue, _ = cue_edit.proposal_to_cue(SCENE, {"action": "apply_palette", "palette": "Ice"})
        assert cue["parameters"] == {"palette": "Ice"}

    def test_fade_null_clears_and_bad_fade_errors(self):
        cue, _ = cue_edit.proposal_to_cue(SCENE, {"fade_s": None})
        assert "fade_ms" not in cue["parameters"]
        assert cue_edit.proposal_to_cue(SCENE, {"fade_s": -1})[1]
        assert cue_edit.proposal_to_cue(SCENE, {"fade_s": 4000})[1]

    def test_effect_drops_fade(self):
        cue, err = cue_edit.proposal_to_cue(SCENE, {"action": "start_effect", "effect": "Drift", "fade_s": 2})
        assert err is None
        assert cue["parameters"] == {"effect": "Drift"}

    def test_needs_a_target(self):
        assert "needs a palette" in cue_edit.proposal_to_cue(SCENE, {"action": "apply_palette"})[1]

    def test_wrong_target_for_action(self):
        assert cue_edit.proposal_to_cue(SCENE, {"palette": "Ice"})[1]

    def test_stop_effect_without_one_stops_all(self):
        cue, err = cue_edit.proposal_to_cue(SCENE, {"action": "stop_effect"})
        assert err is None and cue["parameters"] == {}

    def test_unknown_action(self):
        assert cue_edit.proposal_to_cue(SCENE, {"action": "set_channel"})[1]

    def test_parameters_for_audio_react(self):
        cue, err = cue_edit.proposal_to_cue(SCENE, {"action": "audio_react",
                                                    "parameters": {"effect": "flash", "react_to": "kick"}})
        assert err is None
        assert cue["parameters"] == {"effect": "flash", "react_to": "kick"}
        assert cue_edit.proposal_to_cue(SCENE, {"parameters": "loud"})[1]

    def test_time_and_groups(self):
        cue, err = cue_edit.proposal_to_cue(SCENE, {"at_ms": 31500, "groups": ["Front"]}, known_groups=["front"])
        assert err is None and cue["at_ms"] == 31500 and cue["groups"] == ["Front"]
        assert cue_edit.proposal_to_cue(SCENE, {"at_ms": -5})[1]
        assert "Unknown group" in cue_edit.proposal_to_cue(SCENE, {"groups": ["back"]}, known_groups=["front"])[1]
        cue, _ = cue_edit.proposal_to_cue(cues()[1], {"groups": []})
        assert cue["groups"] is None

    def test_not_an_object(self):
        assert cue_edit.proposal_to_cue(SCENE, "colder")[1]


class TestDiff:
    def test_lists_only_changes_in_order(self):
        after = {"at_ms": 31000, "action": "apply_palette",
                 "parameters": {"palette": "Ice", "fade_ms": 0}, "groups": ["front"]}
        assert cue_edit.diff_cues(SCENE, after) == [
            {"field": "time", "label": "Time", "before": "0:32.000", "after": "0:31.000"},
            {"field": "action", "label": "Type", "before": "activate_scene", "after": "apply_palette"},
            {"field": "target", "label": "Uses", "before": "SW Water Up", "after": "Ice"},
            {"field": "fade", "label": "Fade", "before": "3s", "after": "0s"},
            {"field": "groups", "label": "Groups", "before": "all", "after": "front"},
        ]

    def test_settings_and_no_change(self):
        a = {"at_ms": 0, "action": "strobe", "parameters": {"rate": 8}, "groups": None}
        b = {**a, "parameters": {"rate": 12}}
        assert cue_edit.diff_cues(a, b) == [{"field": "settings", "label": "Settings",
                                             "before": "rate=8", "after": "rate=12"}]
        assert cue_edit.diff_cues(a, a) == []


class TestCreated:
    def test_palettes_and_effects_that_saved(self):
        calls = [
            {"name": "generate_scene", "input": {"description": "ice"}, "output": {"success": True}},
            {"name": "create_palettes", "input": {"palettes": [{"name": "Ice storm"}, {"name": "Ice 2"}]},
             "output": {"success": True}},
            {"name": "create_effect", "input": {"name": "Shiver"}, "output": {"success": True}},
            {"name": "create_effect", "input": {"name": "Broken"}, "output": {"success": False, "error": "x"}},
        ]
        assert cue_edit.created_items(calls) == [
            {"kind": "palette", "name": "Ice storm"},
            {"kind": "palette", "name": "Ice 2"},
            {"kind": "effect", "name": "Shiver"},
        ]
