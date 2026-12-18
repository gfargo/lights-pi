"""fixture_profiles.py: user profile files, the patch, and the channel test."""
from pathlib import Path

import fixture_definitions
import fixture_profiles
import pytest
import qxf


def _profile(model="Par", channels=2) -> dict:
    names = [f"Ch {n}" for n in range(1, channels + 1)]
    return qxf.normalize({
        "manufacturer": "Acme", "model": model, "type": "Dimmer",
        "channels": [{"name": name, "group": "Intensity"} for name in names],
        "modes": [{"name": "m", "channels": names}],
    })


def _fixture(fixture_id, address, channels, *, name=None, universe=0, model="Par", mode="m") -> dict:
    return {"id": fixture_id, "name": name or f"F{fixture_id}", "universe": universe, "address": address,
            "channels": channels, "manufacturer": "Acme", "model": model, "mode": mode}


def test_write_list_and_find(tmp_path):
    base = tmp_path / "fixtures"
    assert fixture_profiles.listing(base) == ([], [])
    profile_id = fixture_profiles.write(base, _profile())
    assert profile_id == "Acme-Par.qxf"
    profiles, broken = fixture_profiles.listing(base)
    assert broken == []
    assert profiles == [{"id": profile_id, "manufacturer": "Acme", "model": "Par", "type": "Dimmer",
                         "modes": [{"name": "m", "channels": 2}]}]
    assert fixture_profiles.find(base, "Acme", "Par") == profile_id
    # QLC+ matches exactly, so a different case or spacing is another fixture
    assert fixture_profiles.find(base, "acme", " PAR ") is None
    assert fixture_profiles.find(base, "ACME", "Par") is None
    assert fixture_profiles.find(base, "Acme", "Par", exclude=profile_id) is None


def test_writing_over_a_profile_keeps_the_old_one(tmp_path):
    profile_id = fixture_profiles.write(tmp_path, _profile())
    before = (tmp_path / profile_id).read_bytes()
    assert fixture_profiles.write(tmp_path, _profile(channels=3), profile_id) == profile_id
    assert (tmp_path / f"{profile_id}.bak").read_bytes() == before
    assert len(fixture_profiles.listing(tmp_path)[0]) == 1


def test_a_new_profile_never_overwrites_a_file(tmp_path):
    (tmp_path / "acme-par.qxf").write_text("someone's work in progress")
    assert fixture_profiles.write(tmp_path, _profile()) == "Acme-Par-2.qxf"
    assert (tmp_path / "acme-par.qxf").read_text() == "someone's work in progress"
    profiles, broken = fixture_profiles.listing(tmp_path)
    assert [p["id"] for p in profiles] == ["Acme-Par-2.qxf"]
    assert broken[0]["id"] == "acme-par.qxf"


def test_remove_keeps_a_backup_qlc_ignores(tmp_path):
    profile_id = fixture_profiles.write(tmp_path, _profile())
    assert fixture_profiles.remove(tmp_path / profile_id) == "Acme-Par.qxf.bak"
    assert fixture_profiles.files(tmp_path) == {}


def test_patch_warnings():
    fixtures = [_fixture(1, 0, 2), _fixture(2, 2, 3), _fixture(3, 5, 2, mode="old"), _fixture(4, 9, 7, model="Other")]
    warnings = fixture_profiles.patch_warnings(_profile(), fixtures)
    assert len(warnings) == 2
    assert "patched with 3 channels" in warnings[0] and "mode \"old\"" in warnings[1]


RIG = [_fixture(1, 0, 3, name="Left"), _fixture(2, 6, 3, name="Right"),
       _fixture(3, 510, 2, name="Last"), _fixture(4, 3, 3, name="Elsewhere", universe=1)]


@pytest.mark.parametrize("fixture_id,offset,channel", [
    (1, 0, 1), (1, 2, 3), (2, 0, 7), (4, 0, 516),
    (1, 3, 4),      # past the footprint, but nothing is patched there
])
def test_channel_test_target(fixture_id, offset, channel):
    assert fixture_profiles.channel_test_target(RIG, fixture_id, offset) == (channel, None)


@pytest.mark.parametrize("fixture_id,offset,expected", [
    (9, 0, "Pick a patched fixture"),
    (1, -1, "whole number"),
    (1, "0", "whole number"),
    (1, True, "whole number"),
    (1, 6, "\"Right\"'s addresses"),
    (3, 2, "past the end"),
])
def test_channel_test_target_refusals(fixture_id, offset, expected):
    channel, error = fixture_profiles.channel_test_target(RIG, fixture_id, offset)
    assert channel is None and expected in error


@pytest.mark.parametrize("held,previous,current,expected", [
    (200, 10, 200, 10),     # untouched: back to where it was
    (200, 10, None, 10),    # couldn't read it: still put it back
    (200, 10, 0, None),     # something else set it since: leave that alone
])
def test_release_level(held, previous, current, expected):
    assert fixture_profiles.release_level(held, previous, current) == expected


def test_search_matches_every_word():
    definitions = [fixture_definitions.FixtureDefinition("Chauvet", model, "Color Changer", {}, {}, Path("x"))
                   for model in ("SlimPAR 56", "SlimPAR Pro H USB", "Intimidator")]
    assert [r["model"] for r in fixture_profiles.search(definitions, "chauvet slim")] == [
        "SlimPAR 56", "SlimPAR Pro H USB"]
    assert fixture_profiles.search(definitions, "slim", limit=1)[0]["model"] == "SlimPAR 56"
    assert fixture_profiles.search(definitions, "nothing") == []


@pytest.mark.parametrize("env,platform,expected", [
    ({}, "linux", "/home/u/.qlcplus/fixtures"),
    ({}, "darwin", "/home/u/Library/Application Support/QLC+/Fixtures"),
    ({}, "win32", "/home/u/QLC+/Fixtures"),
    ({"QLC_USER_FIXTURE_DIR": "/elsewhere"}, "linux", "/elsewhere"),
])
def test_user_fixture_dir(env, platform, expected):
    assert fixture_definitions.user_fixture_dir(env, platform, Path("/home/u")) == Path(expected)


@pytest.mark.parametrize("env,platform,expected", [
    ({}, "linux", "/usr/share/qlcplus/fixtures"),
    ({}, "darwin", "/Applications/QLC+.app/Contents/Resources/Fixtures"),
    ({"QLC_BIN": "/Apps/Q.app/Contents/MacOS/qlcplus"}, "darwin", "/Apps/Q.app/Contents/Resources/Fixtures"),
    ({"QLC_SYSTEM_FIXTURE_DIR": "/lib"}, "darwin", "/lib"),
])
def test_system_fixture_dir(env, platform, expected):
    assert fixture_definitions.system_fixture_dir(env, platform) == Path(expected)


@pytest.mark.parametrize("fixtures,gobos", [
    ("/usr/share/qlcplus/fixtures", "/usr/share/qlcplus/gobos"),
    ("/Applications/QLC+.app/Contents/Resources/Fixtures", "/Applications/QLC+.app/Contents/Resources/Gobos"),
])
def test_gobo_folder_is_beside_the_fixture_library(fixtures, gobos):
    assert fixture_profiles.gobo_folder(Path(fixtures)) == Path(gobos)


def test_gobos_are_named_as_res1_names_them(tmp_path):
    for name in ("Others/open.svg", "Others/rainbow.png", "Robe/gobo00045.SVG", "Others/readme.txt"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("x")
    assert fixture_profiles.gobos(tmp_path) == ["Others/open.svg", "Others/rainbow.png", "Robe/gobo00045.SVG"]
    assert fixture_profiles.gobos(tmp_path / "missing") == []


def test_gobos_are_read_once_per_folder(tmp_path):
    (tmp_path / "a.svg").write_text("x")
    assert fixture_profiles.gobos(tmp_path) == ["a.svg"]
    (tmp_path / "b.svg").write_text("x")
    assert fixture_profiles.gobos(tmp_path) == ["a.svg"]


def test_gobo_path_finds_images_in_the_folder_only(tmp_path):
    folder = tmp_path / "gobos"
    (folder / "Others").mkdir(parents=True)
    (folder / "Others" / "open.svg").write_text("x")
    (folder / "Others" / "readme.txt").write_text("x")
    (tmp_path / "secret.svg").write_text("x")
    (folder / "Others" / "link.svg").symlink_to(tmp_path / "secret.svg")
    assert fixture_profiles.gobo_path(folder, "Others/open.svg") == (folder / "Others" / "open.svg").resolve()
    for name in ("Others/missing.svg", "Others/readme.txt", "../secret.svg", "Others/../../secret.svg",
                 str(tmp_path / "secret.svg"), "Others/link.svg", "Others", "a\x00.svg"):
        assert fixture_profiles.gobo_path(folder, name) is None, name
