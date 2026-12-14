"""show_snapshot.py: packing, and refusing anything that isn't a clean snapshot."""
import io
import json
import zipfile

import pytest
import show_snapshot as ss

WS = b'<?xml version="1.0"?><Workspace xmlns="http://www.qlcplus.org/Workspace"></Workspace>'


def _files(**extra):
    return {"workspace.qxw": WS, "cue_stacks.json": b'{"stacks": []}', **extra}


def _zip(members: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _manifest(**over):
    return json.dumps({"format": ss.FORMAT, "version": 1, "name": "X", "created": 1.0, **over})


def test_round_trip():
    data = ss.pack("Opening night", _files(**{"stage_background.png": b"\x89PNG"}),
                   created=1_700_000_000, workspace_name="studio", note="before tech")
    manifest, files, err = ss.unpack(data)
    assert err is None
    assert manifest["name"] == "Opening night" and manifest["workspace_name"] == "studio"
    assert files == _files(**{"stage_background.png": b"\x89PNG"})
    desc = ss.describe(manifest, "f.zip", len(data))
    assert "Cue stacks" in desc["contents"] and "Floor-plan image" in desc["contents"]


def test_pack_refuses_unknown_members():
    with pytest.raises(ValueError):
        ss.pack("x", {"../evil": b""}, created=1, workspace_name="d")


def test_unknown_and_path_like_members_are_ignored():
    data = _zip({ss.MANIFEST: _manifest(), "workspace.qxw": WS, "../../etc/passwd": b"x",
                 "/abs/osc.json": b"{}", "notes.txt": b"hi"})
    _, files, err = ss.unpack(data)
    assert err is None and set(files) == {"workspace.qxw"}


@pytest.mark.parametrize("data,fragment", [
    (b"not a zip", "not a zip"),
    (_zip({"workspace.qxw": WS}), "no manifest"),
    (_zip({ss.MANIFEST: "{nope", "workspace.qxw": WS}), "unreadable"),
    (_zip({ss.MANIFEST: json.dumps({"format": "other"}), "workspace.qxw": WS}), "Not a lights-pi"),
    (_zip({ss.MANIFEST: _manifest(version=99), "workspace.qxw": WS}), "newer"),
    (_zip({ss.MANIFEST: _manifest()}), "no workspace"),
    (_zip({ss.MANIFEST: _manifest(), "workspace.qxw": b"<html/>"}), "isn't a QLC+"),
    (_zip({ss.MANIFEST: _manifest(), "workspace.qxw": WS, "cue_lists.json": b"{bad"}), "damaged"),
])
def test_rejections(data, fragment):
    manifest, files, err = ss.unpack(data)
    assert manifest is None and fragment in err


def test_names_and_files():
    assert ss.clean_name("  Act\n1 \x00 ") == "Act 1"
    name = ss.file_name("Opening Night!", 1_700_000_000)
    assert ss.safe_file(name) and name.endswith("-opening-night.zip")
    assert ss.file_name("!!!", 1_700_000_000).endswith("-snapshot.zip")
    for bad in ("../x.zip", "x.zip", "20240101-000000-a.zip/../b", ""):
        assert not ss.safe_file(bad)


def test_note_keeps_lines_and_long_text_is_refused():
    assert ss.clean_note(" Act 1\n\x00 cue  104 \n") == "Act 1\ncue 104"
    assert ss.text_error("Show", "x" * 1000) is None
    assert "1000" in ss.text_error("Show", "x" * 1001)
    assert "60" in ss.text_error("n" * 61, "")
    assert ss.clean_name("n" * 70) == "n" * 60          # uploads from elsewhere are still cut


# ── Custom fixture definitions ──

def _qxf(manufacturer="Acme", model="Wash 9", note=""):
    return (f'<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE FixtureDefinition>'
            f'<FixtureDefinition xmlns="http://www.qlcplus.org/FixtureDefinition"><Manufacturer>{manufacturer}</Manufacturer>'
            f'<Model>{model}</Model><Type>Color Changer</Type>{note}</FixtureDefinition>').encode()


def _workspace(io_map="", models=(("Acme", "Wash 9"),), doctype=True):
    fixtures = "".join(f"<Fixture><Manufacturer>{m}</Manufacturer><Model>{n}</Model></Fixture>" for m, n in models)
    head = "<!DOCTYPE Workspace>" if doctype else ""
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n{head}\n<Workspace xmlns="{ss.WORKSPACE_NS}">'
            f'<Engine>{io_map}{fixtures}</Engine></Workspace>').encode()


def test_fixture_members_round_trip():
    files = _files(**{"fixtures/Acme-Wash 9.qxf": _qxf(), "fixtures/Acme-Spot.qxf": _qxf(model="Spot")})
    data = ss.pack("x", files, created=1, workspace_name="d")
    manifest, unpacked, err = ss.unpack(data)
    assert err is None and unpacked == files
    assert ss.describe(manifest, "f.zip", len(data))["contents"].count(ss.FIXTURE_LABEL) == 1


@pytest.mark.parametrize("name", [
    "fixtures/../app.qxf", "fixtures/a/b.qxf", "fixtures/..\\b.qxf", "fixtures/.hidden.qxf",
    "fixtures/a.txt", "fixtures/.qxf", "fixtures/a\n.qxf", "../fixtures/a.qxf",
    "fixtures/" + "n" * 151 + ".qxf",
])
def test_path_like_fixture_members_are_ignored(name):
    assert not ss.allowed_member(name)
    _, files, err = ss.unpack(_zip({ss.MANIFEST: _manifest(), "workspace.qxw": WS, name: _qxf()}))
    assert err is None and set(files) == {"workspace.qxw"}


@pytest.mark.parametrize("content", [
    b"not xml", WS, _qxf(model=""),
    b'<!DOCTYPE x [<!ENTITY a "b">]>' + _qxf().split(b"?>", 1)[1],
])
def test_a_fixture_member_must_be_a_definition(content):
    data = _zip({ss.MANIFEST: _manifest(), "workspace.qxw": WS, "fixtures/a.qxf": content})
    manifest, _, err = ss.unpack(data)
    assert manifest is None and "isn't a fixture definition" in err


def test_only_definitions_the_workspace_uses_are_collected():
    definitions = {"Acme-Wash.qxf": _qxf(), "unused.qxf": _qxf(model="Spot"),
                   "old/Acme-Wash.qxf": _qxf(note="<!-- older -->"), "junk.qxf": b"nope"}
    assert ss.fixture_members(_workspace(), definitions) == {"fixtures/Acme-Wash.qxf": _qxf()}
    # Same file name for two models in two folders: both are kept.
    definitions = {"a/x.qxf": _qxf(), "b/x.qxf": _qxf(model="Spot")}
    ws = _workspace(models=(("acme", "wash 9"), ("Acme", "Spot")))
    assert set(ss.fixture_members(ws, definitions)) == {"fixtures/x.qxf", "fixtures/x-2.qxf"}


def test_a_definition_without_a_namespace_still_counts():
    bare = _qxf().replace(b' xmlns="http://www.qlcplus.org/FixtureDefinition"', b"")
    assert ss.fixture_identity(bare) == ("acme", "wash 9")


def test_install_plan():
    new = {"fixtures/Acme-Wash.qxf": _qxf(note="<!-- v2 -->")}
    assert ss.plan_fixture_install(new, {}) == [("Acme-Wash.qxf", _qxf(note="<!-- v2 -->"), False)]
    # The same model is replaced where it already is, and left alone if identical.
    assert ss.plan_fixture_install(new, {"sub/mine.qxf": _qxf()}) == [("sub/mine.qxf", new["fixtures/Acme-Wash.qxf"], True)]
    assert ss.plan_fixture_install(new, {"mine.qxf": new["fixtures/Acme-Wash.qxf"]}) == []
    # Another model under the same file name is never overwritten.
    plan = ss.plan_fixture_install(new, {"Acme-Wash.qxf": _qxf(model="Spot")})
    assert plan == [("Acme-Wash-2.qxf", new["fixtures/Acme-Wash.qxf"], False)]


# ── The device's output setup ──

def _io(*universes):
    return f"<InputOutputMap>{''.join(universes)}</InputOutputMap>"


ENTTEC = '<Universe Name="Universe 1" ID="0"><Output Plugin="DMX USB" Line="0"/></Universe>'
ARTNET = '<Universe Name="Universe 1" ID="0"><Output Plugin="ArtNet" Line="1"/></Universe>'
SECOND = '<Universe Name="Stage right" ID="1"><Output Plugin="ArtNet" Line="2"/></Universe>'


def test_the_local_output_patch_wins():
    result, kept = ss.keep_output_patch(_workspace(_io(ARTNET, SECOND)), _workspace(_io(ENTTEC), models=()))
    assert kept and b"DMX USB" in result and b"ArtNet" not in result
    assert b'Name="Stage right" ID="1" />' in result          # the show's extra universe, unpatched
    assert b"<!DOCTYPE Workspace>" in result and b"<Model>Wash 9</Model>" in result
    assert b"ns0:" not in result


def test_an_identical_patch_leaves_the_workspace_untouched():
    snapshot = _workspace(_io(ENTTEC))
    local = _workspace(_io("\n   " + ENTTEC + "\n  "), models=())
    assert ss.keep_output_patch(snapshot, local) == (snapshot, True)


def test_a_device_without_a_map_gets_no_outputs():
    result, kept = ss.keep_output_patch(_workspace(_io(ARTNET)), _workspace())
    assert kept and b"<Output" not in result and b'ID="0"' in result
    added, kept = ss.keep_output_patch(_workspace(), _workspace(_io(ENTTEC)))
    assert kept and b"DMX USB" in added


def test_an_unreadable_workspace_is_restored_as_it_is():
    snapshot = _workspace(_io(ARTNET))
    assert ss.keep_output_patch(snapshot, b"<broken") == (snapshot, False)
    assert ss.keep_output_patch(WS, snapshot) == (WS, False)          # no Engine


def test_comparable_ignores_what_a_restore_changes_on_purpose():
    saved = {"workspace.qxw": _workspace(_io(ARTNET)), "fixtures/a.qxf": _qxf()}
    current = {"workspace.qxw": _workspace(_io(ENTTEC)), "fixtures/b.qxf": _qxf()}
    ours, theirs = ss.comparable(current, saved)
    assert ours == theirs
    ours, theirs = ss.comparable({**current, "workspace.qxw": _workspace(_io(ENTTEC), models=())}, saved)
    assert ours["workspace.qxw"] != theirs["workspace.qxw"]


def test_auto_flag_in_the_manifest():
    files = {"workspace.qxw": b'<Workspace xmlns="http://www.qlcplus.org/Workspace"/>'}
    auto = ss.read_manifest(ss.pack("Before restoring A", files, created=1.0, workspace_name="d",
                                    note="auto", auto=True))
    mine = ss.read_manifest(ss.pack("Mine", files, created=1.0, workspace_name="d", note="auto"))
    assert ss.is_auto(auto) and ss.describe(auto, "f.zip", 1)["auto"] is True
    assert not ss.is_auto(mine) and ss.describe(mine, "f.zip", 1)["auto"] is False


@pytest.mark.parametrize("manifest, auto", [
    ({"note": "auto", "name": "Before restoring Act 1"}, True),     # written before the flag
    ({"note": "auto", "name": "Mine"}, False),                      # a user's note, before the flag
    ({"note": "", "name": "Before restoring Act 1"}, False),
    ({"note": "auto", "name": "Before restoring x", "auto": False}, False),
    ({"note": "x", "name": "y", "auto": True}, True),
    ({"note": "auto", "name": "Before restoring x", "auto": "yes"}, False),
])
def test_is_auto(manifest, auto):
    assert ss.is_auto(manifest) is auto


# -- rehearsal marks, waveforms and songs (#475) ----------------------------------

WAVE = "audio/cue_list_3.peaks.json"


def test_marks_and_waveforms_round_trip_and_songs_are_recorded():
    song = {"file": "cue_list_3.song.mp3", "bytes": 10, "sha256": "aa"}
    files = _files(**{"rehearsal_marks.json": b'{"next_id": 1, "by_list": {}}', WAVE: b'{"peaks": [1]}'})
    data = ss.pack("x", files, created=1, workspace_name="d", songs={3: song})
    manifest, unpacked, err = ss.unpack(data)
    assert err is None and unpacked == files
    assert ss.recorded_songs(manifest) == {"3": song}
    assert ss.covers(manifest) == frozenset([*ss.MEMBERS, ss.WAVEFORM_PREFIX])
    contents = ss.describe(manifest, "f.zip", len(data))["contents"]
    assert "Rehearsal marks" in contents and contents.count(ss.WAVEFORM_LABEL) == 1


@pytest.mark.parametrize("name", [
    "audio/cue_list_3.song.mp3", "audio/../cue_lists.json", "audio/cue_list_x.peaks.json",
    "audio/sub/cue_list_3.peaks.json", "cue_list_3.peaks.json"])
def test_only_waveforms_are_taken_from_the_audio_folder(name):
    assert not ss.allowed_member(name)
    with pytest.raises(ValueError):
        ss.pack("x", _files(**{name: b"{}"}), created=1, workspace_name="d")


def test_a_damaged_waveform_is_refused():
    data = _zip({ss.MANIFEST: _manifest(), "workspace.qxw": WS, WAVE: b"\xff not json"})
    assert ss.unpack(data)[2] == f"{WAVE} in the snapshot is damaged"


def test_an_older_snapshot_does_not_cover_the_new_kinds():
    legacy = json.loads(_manifest())
    assert "rehearsal_marks.json" not in ss.covers(legacy) and ss.WAVEFORM_PREFIX not in ss.covers(legacy)
    assert "cue_lists.json" in ss.covers(legacy)
    assert ss.recorded_songs(legacy) is None


def test_comparable_leaves_out_what_the_snapshot_could_not_hold_and_the_marks():
    saved = _files()
    current = _files(**{"rehearsal_marks.json": b'{"a": 1}', WAVE: b"[1]"})
    assert ss.comparable(current, saved, ss.LEGACY_COVERS)[0] == ss.comparable(current, saved, ss.LEGACY_COVERS)[1]
    # A snapshot that covers waveforms: a new one is a change, a mark isn't.
    full = frozenset([*ss.MEMBERS, ss.WAVEFORM_PREFIX])
    ours, theirs = ss.comparable(current, saved, full)
    assert set(ours) - set(theirs) == {ss.WAVEFORM_PREFIX}
    ours, theirs = ss.comparable({**saved, "rehearsal_marks.json": b"{}"}, saved, full)
    assert ours == theirs
    # The same waveform under another list's name is a change.
    a, b = ss.comparable({**saved, WAVE: b"[1]"}, {**saved, "audio/cue_list_4.peaks.json": b"[1]"}, full)
    assert a != b


class TestSongProblems:
    LISTS = [{"id": 1, "name": "Opening", "audio_stored": "cue_list_1.song.mp3", "audio_file": "a.mp3"},
             {"id": 2, "name": "Water", "audio_stored": "cue_list_2.song.wav"},
             {"id": 3, "name": "No song"}]

    @staticmethod
    def song(digest):
        return {"file": "f", "bytes": 1, "sha256": digest}

    def test_every_song_as_saved(self):
        songs = {"1": self.song("a"), "2": self.song("b")}
        assert ss.song_problems(self.LISTS, songs, dict(songs)) == []
        assert ss.song_problem_text([]) == ""

    def test_a_different_and_a_missing_song(self):
        recorded = {"1": self.song("a"), "2": self.song("b")}
        problems = ss.song_problems(self.LISTS, recorded, {"1": self.song("zz")})
        assert problems == [
            {"id": 1, "name": "Opening", "problem": "different", "song": "a.mp3"},
            {"id": 2, "name": "Water", "problem": "missing", "song": "cue_list_2.song.wav"}]
        text = ss.song_problem_text(problems)
        assert "“Opening” now has a different song" in text and "the song for “Water” isn't on this device" in text

    def test_a_snapshot_with_no_record_can_only_tell_missing(self):
        problems = ss.song_problems(self.LISTS, None, {"1": self.song("zz")})
        assert [(p["id"], p["problem"]) for p in problems] == [(2, "missing")]

    def test_odd_input_is_no_problem(self):
        assert ss.song_problems(None, None, {}) == []
        assert ss.song_problems(["x", {"name": "n"}], {}, {}) == []
