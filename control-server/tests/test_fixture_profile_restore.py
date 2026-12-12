"""fixture_profiles.py: previous versions (<name>.qxf.bak) and restoring them."""
from pathlib import Path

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


def _channels(path) -> int:
    return len(fixture_profiles.read(Path(path))["channels"])


def test_restore_swaps_the_previous_version_in_and_back(tmp_path):
    profile_id = fixture_profiles.write(tmp_path, _profile(channels=2))
    fixture_profiles.write(tmp_path, _profile(channels=3), profile_id)
    path = tmp_path / profile_id
    assert fixture_profiles.backups(tmp_path) == {profile_id: tmp_path / f"{profile_id}.bak"}

    assert fixture_profiles.restore(tmp_path, profile_id) is True
    assert _channels(path) == 2 and _channels(f"{path}.bak") == 3
    # A restore can itself be undone
    assert fixture_profiles.restore(tmp_path, profile_id) is True
    assert _channels(path) == 3 and _channels(f"{path}.bak") == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == [profile_id, f"{profile_id}.bak"]


def test_a_deleted_profile_is_listed_and_comes_back(tmp_path):
    profile_id = fixture_profiles.write(tmp_path, _profile())
    fixture_profiles.remove(tmp_path / profile_id)
    assert fixture_profiles.listing(tmp_path) == ([], [])
    assert fixture_profiles.deleted_listing(tmp_path) == [
        {"id": profile_id, "manufacturer": "Acme", "model": "Par", "type": "Dimmer",
         "modes": [{"name": "m", "channels": 2}]}]

    assert fixture_profiles.restore(tmp_path, profile_id) is False
    assert [p["id"] for p in fixture_profiles.listing(tmp_path)[0]] == [profile_id]
    assert fixture_profiles.backups(tmp_path) == {}
    assert fixture_profiles.deleted_listing(tmp_path) == []


def test_a_saved_over_profile_is_not_listed_as_deleted(tmp_path):
    profile_id = fixture_profiles.write(tmp_path, _profile())
    fixture_profiles.write(tmp_path, _profile(channels=3), profile_id)
    assert fixture_profiles.deleted_listing(tmp_path) == []


def test_an_unreadable_backup_is_listed_with_its_error(tmp_path):
    (tmp_path / "junk.qxf.bak").write_text("not xml")
    deleted = fixture_profiles.deleted_listing(tmp_path)
    assert [d["id"] for d in deleted] == ["junk.qxf"] and deleted[0]["error"]


def test_backups_in_subfolders_and_only_bak_files(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.qxf.bak").write_text("x")
    (tmp_path / "b.qxf.old").write_text("x")
    (tmp_path / "c.bak").write_text("x")
    assert list(fixture_profiles.backups(tmp_path)) == ["sub/a.qxf"]
    assert fixture_profiles.backups(tmp_path / "missing") == {}


@pytest.mark.parametrize("profile_id", ["nope.qxf", "../x.qxf", "x.qxf.bak"])
def test_restore_names_only_listed_backups(tmp_path, profile_id):
    (tmp_path / "x.qxf.bak").write_text("x")
    with pytest.raises(KeyError):
        fixture_profiles.restore(tmp_path, profile_id)


def test_a_failed_swap_leaves_both_files(tmp_path, monkeypatch):
    profile_id = fixture_profiles.write(tmp_path, _profile(channels=2))
    fixture_profiles.write(tmp_path, _profile(channels=3), profile_id)
    path = tmp_path / profile_id
    real_replace = fixture_profiles.os.replace
    calls = []

    def flaky(src, dst):
        calls.append((src, dst))
        if len(calls) == 2:
            raise OSError("disk says no")
        real_replace(src, dst)

    monkeypatch.setattr(fixture_profiles.os, "replace", flaky)
    with pytest.raises(OSError):
        fixture_profiles.restore(tmp_path, profile_id)
    monkeypatch.undo()
    assert _channels(path) == 3 and _channels(f"{path}.bak") == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == [profile_id, f"{profile_id}.bak"]


# ── Review follow-ups: crash safety, leftovers, a failing last step ──

def _pair(tmp_path, now=b"<now/>", before=b"<before/>"):
    path = tmp_path / "Acme-Par.qxf"
    path.write_bytes(now)
    (tmp_path / "Acme-Par.qxf.bak").write_bytes(before)
    return path


def test_the_profile_file_exists_at_every_step(tmp_path, monkeypatch):
    import os as _os
    path = _pair(tmp_path)
    seen = []
    real = _os.replace

    def watch(src, dst):
        seen.append(path.exists())
        real(src, dst)
        seen.append(path.exists())

    monkeypatch.setattr(fixture_profiles.os, "replace", watch)
    assert fixture_profiles.restore(tmp_path, "Acme-Par.qxf") is True
    assert all(seen)
    assert path.read_bytes() == b"<before/>"
    assert (tmp_path / "Acme-Par.qxf.bak").read_bytes() == b"<now/>"
    assert not (tmp_path / "Acme-Par.qxf.restoring").exists()


def test_a_leftover_restoring_file_stops_a_restore(tmp_path):
    path = _pair(tmp_path)
    (tmp_path / "Acme-Par.qxf.restoring").write_bytes(b"<older/>")
    with pytest.raises(FileExistsError):
        fixture_profiles.restore(tmp_path, "Acme-Par.qxf")
    assert path.read_bytes() == b"<now/>"
    assert (tmp_path / "Acme-Par.qxf.restoring").read_bytes() == b"<older/>"
    assert "Acme-Par.qxf.restoring" not in fixture_profiles.files(tmp_path)


def test_a_failing_last_step_puts_both_back(tmp_path, monkeypatch):
    path = _pair(tmp_path)
    real = fixture_profiles.os.replace
    calls = []

    def flaky(src, dst):
        calls.append((str(src), str(dst)))
        if str(src).endswith(".restoring") and str(dst).endswith(".bak") and len(calls) == 2:
            raise OSError("disk full")
        real(src, dst)

    monkeypatch.setattr(fixture_profiles.os, "replace", flaky)
    with pytest.raises(OSError):
        fixture_profiles.restore(tmp_path, "Acme-Par.qxf")
    assert path.read_bytes() == b"<now/>"
    assert (tmp_path / "Acme-Par.qxf.bak").read_bytes() == b"<before/>"
    assert not (tmp_path / "Acme-Par.qxf.restoring").exists()
