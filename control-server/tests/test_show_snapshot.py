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
