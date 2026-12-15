"""cue_stack.py: cue numbers, validation, navigation and fade maths."""
import cue_stack as cs
import pytest


def _ms(value):
    """Stand-in for app._parse_time_ms: numbers are ms, "<n>s" is seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    text = str(value).strip()
    if text.endswith("s"):
        try:
            return int(float(text[:-1]) * 1000)
        except ValueError:
            return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _cue(number, **kw):
    return {"number": number, "look": {"values": {"1": 255}}, **kw}


class TestNumbers:
    @pytest.mark.parametrize("raw,expected", [
        (1, 1), ("2", 2), (2.5, 2.5), ("10.25", 10.25), (3.0, 3), (1.23456, 1.235),
    ])
    def test_valid(self, raw, expected):
        assert cs.parse_cue_number(raw) == expected

    @pytest.mark.parametrize("raw", [0, -1, "x", None, True, "", float("nan"), 1e9])
    def test_invalid(self, raw):
        assert cs.parse_cue_number(raw) is None

    def test_format(self):
        assert cs.format_cue_number(2.0) == "2"
        assert cs.format_cue_number(2.5) == "2.5"


class TestNormalize:
    def test_scene_shorthand_and_times(self):
        cue, err = cs.normalize_cue({"number": "3", "scene": "Sunset", "fade": "2.5s", "follow": "4s",
                                     "label": " Wash ", "note": "on the bow"}, _ms)
        assert err is None
        assert cue["number"] == 3 and cue["look"] == {"scene_id": "Sunset"}
        assert (cue["fade_ms"], cue["fade_out_ms"], cue["delay_ms"], cue["follow_ms"]) == (2500, None, 0, 4000)
        assert cue["label"] == "Wash" and cue["note"] == "on the bow" and len(cue["id"]) == 8

    def test_recorded_values_are_clamped_and_keyed_by_channel(self):
        cue, err = cs.normalize_cue({"number": 1, "look": {"values": {1: 300, "4": -5}}}, _ms)
        assert err is None and cue["look"] == {"values": {"1": 255, "4": 0}}

    @pytest.mark.parametrize("raw,fragment", [
        ({"look": {"scene_id": "1"}}, "number"),
        ({"number": 1}, "look"),
        ({"number": 1, "look": {"values": {}}}, "values"),
        ({"number": 1, "look": {"values": {"0": 10}}}, "out of range"),
        ({"number": 1, "look": {"values": {"x": 10}}}, "numbers"),
        ({"number": 1, "scene": "A", "fade": -1}, "fade_ms"),
        ({"number": 1, "scene": "A", "follow": "nope"}, "follow_ms"),
        ({"number": 1, "scene": "A", "delay_ms": 2 * 60 * 60 * 1000}, "delay_ms"),
        ("cue", "object"),
    ])
    def test_rejections(self, raw, fragment):
        cue, err = cs.normalize_cue(raw, _ms)
        assert cue is None and fragment in err

    def test_whole_stack_sorts_and_reports_duplicates_by_index(self):
        cues, errors = cs.normalize_cues([_cue(3), _cue(1), _cue(2.5), _cue(1)], _ms)
        assert [c["number"] for c in cues] == [1, 2.5, 3]
        assert errors == [{"index": 3, "error": "cue 1 is used twice"}]

    def test_keeps_ids_and_replaces_a_repeated_one(self):
        cues, _ = cs.normalize_cues([_cue(1, id="aaa"), _cue(2, id="aaa")], _ms)
        assert cues[0]["id"] == "aaa" and cues[1]["id"] != "aaa"

    def test_not_a_list(self):
        assert cs.normalize_cues({"number": 1}, _ms)[1][0]["index"] is None


class TestNavigation:
    CUES = [{"id": "a", "number": 1}, {"id": "b", "number": 2.5}, {"id": "c", "number": 3}]

    def test_find_by_id_or_number(self):
        assert cs.find_cue_index(self.CUES, "b") == 1
        assert cs.find_cue_index(self.CUES, "2.5") == 1
        assert cs.find_cue_index(self.CUES, 3) == 2
        assert cs.find_cue_index(self.CUES, 4) is None
        assert cs.find_cue_index(self.CUES, None) is None

    def test_step(self):
        assert cs.step_index(3, None, "next") == 0
        assert cs.step_index(3, 0, "next") == 1
        assert cs.step_index(3, 2, "next") is None       # past the end
        assert cs.step_index(3, 1, "back") == 0
        assert cs.step_index(3, 0, "back") is None       # before the first
        assert cs.step_index(3, None, "back") is None
        assert cs.step_index(0, None, "next") is None

    def test_next_number(self):
        assert cs.next_number([]) == 1
        assert cs.next_number([{"number": 4.5}, {"number": 2}]) == 5


class TestFades:
    def test_linear_fade_up_and_down_share_the_time(self):
        start, target = {1: 0, 2: 200}, {1: 100, 2: 0}
        assert cs.fade_frame(start, target, 1000, None, 0) == {1: 0, 2: 200}
        assert cs.fade_frame(start, target, 1000, None, 500) == {1: 50, 2: 100}
        assert cs.fade_frame(start, target, 1000, None, 1000) == {1: 100, 2: 0}
        assert cs.fade_frame(start, target, 1000, None, 5000) == {1: 100, 2: 0}
        assert cs.fade_length_ms(start, target, 1000, None) == 1000

    def test_separate_fade_out_time(self):
        start, target = {1: 0, 2: 200}, {1: 100, 2: 0}
        mid = cs.fade_frame(start, target, 1000, 4000, 1000)
        assert mid == {1: 100, 2: 150}                  # up done, down a quarter of the way
        assert cs.fade_length_ms(start, target, 1000, 4000) == 4000

    def test_zero_time_snaps_and_unchanged_channels_cost_nothing(self):
        assert cs.fade_frame({1: 10}, {1: 90}, 0, None, 0) == {1: 90}
        assert cs.fade_length_ms({1: 50}, {1: 50}, 3000, None) == 0

    def test_missing_start_counts_as_zero(self):
        assert cs.fade_frame({}, {7: 200}, 100, None, 50) == {7: 100}

    def test_public_cue_adds_display_number(self):
        assert cs.public_cue({"number": 2.0})["number_text"] == "2"
        assert cs.public_cue(None) is None


class TestFromCueList:
    @staticmethod
    def _fmt(ms):
        return f"{ms // 60000}:{ms // 1000 % 60:02d}"

    def test_scenes_become_numbered_cues_in_time_order(self):
        cues = [
            {"at_ms": 16000, "action": "activate_scene", "parameters": {"scene": "Lavender"}},
            {"at_ms": 0, "action": "activate_scene", "parameters": {"scene": "Ocean Blue", "fade_ms": 2000}},
        ]
        out, notes = cs.from_cue_list(cues, self._fmt)
        assert [c["number"] for c in out] == [1, 2]
        assert [c["look"] for c in out] == [{"scene_id": "Ocean Blue"}, {"scene_id": "Lavender"}]
        assert out[0]["fade_ms"] == 2000 and out[0]["note"] == "was at 0:00"
        assert out[1]["label"] == "Lavender" and out[1]["note"] == "was at 0:16"
        assert notes == []
        normalized, errors = cs.normalize_cues(out, _ms)
        assert errors == [] and len(normalized) == 2

    def test_cue_note_comes_before_the_time(self):
        cues = [{"at_ms": 16000, "action": "activate_scene", "parameters": {"scene": "Red"}, "note": "guitar solo"}]
        out, _ = cs.from_cue_list(cues, self._fmt)
        assert out[0]["note"] == "guitar solo · was at 0:16"
        long = [{**cues[0], "note": "x" * 200}]
        out, _ = cs.from_cue_list(long, self._fmt)
        assert len(out[0]["note"]) == cs.MAX_TEXT

    def test_scene_without_fade_uses_the_scenes_own(self):
        cues = [{"at_ms": 0, "action": "activate_scene", "parameters": {"scene": "Red"}}]
        out, _ = cs.from_cue_list(cues, self._fmt, scene_fade=lambda ref: 1500)
        assert out[0]["fade_ms"] == 1500
        out, _ = cs.from_cue_list(cues, self._fmt)
        assert out[0]["fade_ms"] == 0

    def test_palette_cue(self):
        cues = [{"at_ms": 0, "action": "apply_palette", "parameters": {"palette": "Warm wash", "fade_ms": 500}}]
        out, _ = cs.from_cue_list(cues, self._fmt)
        assert out[0]["look"] == {"palettes": ["Warm wash"]} and out[0]["fade_ms"] == 500

    def test_effects_at_the_same_moment_ride_on_the_cue(self):
        cues = [
            {"at_ms": 0, "action": "activate_scene", "parameters": {"scene": "Blue"}},
            {"at_ms": 0, "action": "start_effect", "parameters": {"effect": "Front wave"}},
            {"at_ms": 0, "action": "stop_effect", "parameters": {}},
            {"at_ms": 9000, "action": "start_effect", "parameters": {"effect": "Rainbow"}},
        ]
        out, notes = cs.from_cue_list(cues, self._fmt)
        assert out[0]["effects_start"] == ["Front wave"]
        assert out[0]["effects_stop"] == "all"
        assert len(notes) == 1 and notes[0].startswith("0:09: start effect (a stack cue")

    def test_chases_and_groups_are_reported(self):
        cues = [
            {"at_ms": 0, "action": "start_chase", "parameters": {"chase": "Strobe"}},
            {"at_ms": 1000, "action": "activate_scene", "parameters": {"scene": "Red"}, "groups": ["front"]},
        ]
        out, notes = cs.from_cue_list(cues, self._fmt)
        assert len(out) == 1 and out[0]["number"] == 1
        assert notes[0].startswith("0:00: start chase (a stack cue")
        assert "every fixture" in notes[1]

    def test_empty(self):
        assert cs.from_cue_list([], self._fmt) == ([], [])


class TestAudioReact:
    def test_start_and_stop_fields(self):
        cue, err = cs.normalize_cue(_cue(1, audio_react={"effect": "flash", "react_to": "kick", "decay_ms": 150,
                                                          "groups": ["Pars"]}, audio_react_stop=True), _ms)
        assert err is None
        assert cue["audio_react"] == {"effect": "flash", "react_to": "kick", "decay_ms": 150, "groups": ["Pars"]}
        assert cue["audio_react_stop"] is True
        cue, _ = cs.normalize_cue(_cue(1, audio_react={"react_to": "snare"}), _ms)
        assert cue["audio_react"]["effect"] == "flash" and cue["audio_react"]["decay_ms"] == 250
        cue, _ = cs.normalize_cue(_cue(1, audio_react=None, audio_react_stop=False), _ms)
        assert "audio_react" not in cue and "audio_react_stop" not in cue

    @pytest.mark.parametrize("raw, fragment", [
        ({"audio_react": {"effect": "strobe"}}, "audio_react: effect must be one of"),
        ({"audio_react": {"effect": None}}, "audio_react: effect must be one of"),
        ({"audio_react": "flash"}, "audio_react: audio react settings must be an object"),
        ({"audio_react": {"effect": "flash", "react_to": "hat"}}, "react_to must be one of"),
        ({"audio_react_stop": "yes"}, "audio_react_stop must be true or false"),
    ])
    def test_rejections(self, raw, fragment):
        _cue_out, err = cs.normalize_cue(_cue(1, **raw), _ms)
        assert err and fragment in err, err

    def test_timeline_audio_react_rides_on_the_cue(self):
        cues = [
            {"at_ms": 0, "action": "activate_scene", "parameters": {"scene": "Blue"}},
            {"at_ms": 0, "action": "audio_react", "parameters": {"effect": "flash", "react_to": "kick"},
             "groups": ["Pars"]},
            {"at_ms": 5000, "action": "activate_scene", "parameters": {"scene": "Red"}},
            {"at_ms": 5000, "action": "audio_react_stop", "parameters": {}},
            {"at_ms": 9000, "action": "audio_react", "parameters": {"effect": "amplitude"}},
        ]
        out, notes = cs.from_cue_list(cues, lambda ms: f"0:{ms // 1000:02d}")
        assert out[0]["audio_react"] == {"effect": "flash", "react_to": "kick", "decay_ms": 250, "groups": ["Pars"]}
        assert out[1]["audio_react_stop"] is True
        assert len(notes) == 1 and "audio react" in notes[0]
        stack, errors = cs.normalize_cues(out, _ms)
        assert not errors and stack[0]["audio_react"]["react_to"] == "kick"


class TestTimelineCues:
    def test_shorthand_and_look_forms(self):
        for raw in ({"number": 1, "cue_list": "SW Review 1"}, {"number": 1, "timeline": "SW Review 1"},
                    {"number": 1, "look": {"cue_list": "SW Review 1"}}, {"number": 1, "look": {"timeline": "SW Review 1"}}):
            cue, err = cs.normalize_cue(raw, _ms)
            assert err is None and cue["look"] == {"cue_list": "SW Review 1"}
        cue, _ = cs.normalize_cue({"number": 1, "cue_list": 12}, _ms)
        assert cue["look"] == {"cue_list": "12"}

    def test_timeline_wins_over_scene_shorthand(self):
        cue, _ = cs.normalize_cue({"number": 1, "cue_list": "Song", "scene": "Warm"}, _ms)
        assert cue["look"] == {"cue_list": "Song"}

    def test_the_timeline_brings_its_own_fades(self):
        cue, err = cs.normalize_cue({"number": 1, "cue_list": "Song", "fade": "3s", "fade_out": "2s",
                                     "delay": "1s", "follow": "4s"}, _ms)
        assert err is None
        assert (cue["fade_ms"], cue["fade_out_ms"], cue["delay_ms"], cue["follow_ms"]) == (0, None, 0, 4000)

    @pytest.mark.parametrize("ref", [True, {}, [], ""])
    def test_a_bad_reference(self, ref):
        _, err = cs.normalize_cue({"number": 1, "look": {"cue_list": ref}}, _ms)
        assert err

    def test_timeline_ref(self):
        assert cs.timeline_ref({"look": {"cue_list": "4"}}) == "4"
        assert cs.timeline_ref({"look": {"scene_id": "4"}}) is None
        assert cs.timeline_ref(None) is None

    @pytest.mark.parametrize("duration,song,expected", [
        (180000, None, 180000), (180000, 200500, 200500), (200000, 150000, 200000),
        (0, None, 0), (None, 90000, 90000), (True, -5, 0),
    ])
    def test_length(self, duration, song, expected):
        assert cs.timeline_length_ms(duration, song) == expected

    def test_effects_it_starts(self):
        cues = [
            {"action": "start_effect", "parameters": {"effect": "Wave"}},
            {"action": "stop_effect", "parameters": {"effect": "Wave"}},
            {"action": "start_effect", "parameters": {"name": "wave"}},
            {"action": "start_effect", "parameters": {"id": 7}},
            {"action": "activate_scene", "parameters": {"scene": "Warm"}},
        ]
        assert cs.timeline_effects(cues) == ["wave", "7"]
        assert cs.timeline_uses_audio_react(cues) is False
        assert cs.timeline_uses_audio_react([{"action": "audio_react"}]) is True

    def test_progress(self):
        p = cs.timeline_progress(1500, 3000, paused=False, stopped=False)
        assert p == {"elapsed_ms": 1500, "duration_ms": 3000, "paused": False, "ended": False,
                     "stopped": False, "running": True}
        p = cs.timeline_progress(4000, 3000, paused=True, stopped=True)
        assert p["ended"] and p["elapsed_ms"] == 3000 and not p["paused"] and not p["stopped"] and not p["running"]
        p = cs.timeline_progress(1000, 3000, paused=True, stopped=False)
        assert p["paused"] and p["running"]
        p = cs.timeline_progress(1000, 3000, paused=False, stopped=True)
        assert p["stopped"] and not p["running"]


# ---------------------------------------------------------------------------
# A cue's "ext": installed extensions' own data
# ---------------------------------------------------------------------------

def _nest(levels):
    """A value *levels* objects deep."""
    value = "leaf"
    for _ in range(levels):
        value = {"k": value}
    return value


class TestExt:
    def test_kept_exactly_as_sent(self):
        ext = {"obs": {"scene": "Wide ✓", "n": 3, "on": False, "list": [1.5, None]}, "other-thing": "x"}
        cue, err = cs.normalize_cue(_cue(1, ext=ext), _ms)
        assert err is None and cue["ext"] == ext

    @pytest.mark.parametrize("empty", [None, {}])
    def test_none_leaves_the_cue_as_before(self, empty):
        cue, err = cs.normalize_cue(_cue(1, ext=empty), _ms)
        assert err is None and "ext" not in cue
        assert "ext" not in cs.normalize_cue(_cue(1), _ms)[0]

    @pytest.mark.parametrize("ext,words", [
        ([], "keyed by extension name"),
        ("obs", "keyed by extension name"),
        ({"OBS": 1}, "isn't an extension name"),
        ({"__proto__": 1}, "isn't an extension name"),
        ({"obs": float("nan")}, "finite"),
        ({"obs": [float("inf")]}, "finite"),
        ({"obs": "\ud800"}, "valid text"),
        ({"obs": "x" * cs.MAX_EXT_BYTES}, "larger than"),
        ({"obs": _nest(cs.MAX_EXT_DEPTH)}, "nested"),
    ])
    def test_bad_input_is_refused_with_the_reason(self, ext, words):
        cue, err = cs.normalize_cue(_cue(1, ext=ext), _ms)
        assert cue is None and words in err

    def test_the_limits_are_inclusive(self):
        assert cs.parse_ext({"obs": _nest(cs.MAX_EXT_DEPTH - 1)})[1] is None
        fits = {"obs": "x" * (cs.MAX_EXT_BYTES - len('{"obs":""}'))}
        assert cs.parse_ext(fits)[1] is None

    def test_very_deep_input_is_refused_without_recursing_into_it(self):
        assert "nested" in cs.parse_ext({"obs": _nest(5000)})[1]


class TestKeepExt:
    STORED = [
        {"id": "a", "number": 1, "label": "One", "look": {"scene_id": "1"}, "ext": {"obs": "Wide"}},
        {"id": "b", "number": 2, "label": "Two", "look": {"scene_id": "2"}},
    ]

    def _save(self, raw):
        cues, errors = cs.normalize_cues(raw, _ms)
        assert not errors
        cs.keep_ext(cues, raw, self.STORED)
        return {c["number"]: c.get("ext") for c in cues}

    def test_a_cue_sent_without_ext_keeps_it_by_id(self):
        raw = [{"id": "a", "number": 5, "label": "Renamed", "scene": "9"}]
        assert self._save(raw) == {5: {"obs": "Wide"}}

    def test_sending_ext_replaces_it(self):
        for said in ({}, None):
            assert self._save([{"id": "a", "number": 1, "scene": "1", "ext": said}]) == {1: None}
        assert self._save([{"id": "a", "number": 1, "scene": "1", "ext": {"qlab": "4"}}]) == {1: {"qlab": "4"}}

    def test_without_an_id_only_the_same_cue_takes_it(self):
        same = {"number": 1, "label": "One", "look": {"scene_id": "1"}}
        assert self._save([same]) == {1: {"obs": "Wide"}}
        for changed in ({"number": 3}, {"label": "Else"}, {"look": {"scene_id": "7"}}):
            assert list(self._save([{**same, **changed}]).values()) == [None]

    def test_without_an_id_it_never_takes_data_a_listed_cue_owns(self):
        raw = [{"id": "a", "number": 4, "label": "One", "scene": "1"},
               {"number": 1, "label": "One", "scene": "1"}]
        assert self._save(raw) == {1: None, 4: {"obs": "Wide"}}
