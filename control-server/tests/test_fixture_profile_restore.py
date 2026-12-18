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


# ---- one walk, the mtime cache, pruning, leftovers, file names ----

def test_scan_finds_profiles_backups_and_leftovers_in_one_walk(tmp_path):
    (tmp_path / "sub").mkdir()
    for name in ("a.qxf", "a.qxf.bak", "b.qxf.bak", "sub/c.qxf", "sub/c.qxf.restoring", "notes.txt"):
        (tmp_path / name).write_bytes(b"x")
    found = fixture_profiles.scan(tmp_path)
    assert sorted(found.profiles) == ["a.qxf", "sub/c.qxf"]
    assert sorted(found.backups) == ["a.qxf", "b.qxf"]
    assert sorted(found.leftovers) == ["sub/c.qxf"]


def test_a_profile_is_parsed_again_only_when_it_changes(tmp_path, monkeypatch):
    profile_id = fixture_profiles.write(tmp_path, _profile(channels=2))
    calls = []
    real = fixture_profiles.read
    monkeypatch.setattr(fixture_profiles, "read", lambda path: calls.append(path) or real(path))
    fixture_profiles.listing(tmp_path)
    fixture_profiles.listing(tmp_path)
    assert len(calls) == 1
    fixture_profiles.write(tmp_path, _profile(channels=3), profile_id)
    profiles, _ = fixture_profiles.listing(tmp_path)
    assert len(calls) == 2 and profiles[0]["modes"][0]["channels"] == 3


def test_prune_deleted_removes_only_deleted_profiles_backups(tmp_path):
    kept = fixture_profiles.write(tmp_path, _profile("Kept"))
    fixture_profiles.write(tmp_path, _profile("Kept", channels=3), kept)       # a previous version
    gone = fixture_profiles.write(tmp_path, _profile("Gone"))
    fixture_profiles.remove(tmp_path / gone)
    assert fixture_profiles.prune_deleted(tmp_path, ["nope.qxf"]) == []
    assert fixture_profiles.prune_deleted(tmp_path) == [gone]
    assert fixture_profiles.deleted_listing(tmp_path) == []
    assert kept in fixture_profiles.backups(tmp_path)


def test_prune_deleted_by_age_counts_from_the_deletion(tmp_path):
    import os
    import time

    old = fixture_profiles.write(tmp_path, _profile("Old"))
    os.utime(tmp_path / old, (1, 1))                       # last saved long ago
    fixture_profiles.remove(tmp_path / old)
    assert fixture_profiles.prune_deleted(tmp_path, older_than_days=90) == []   # deleted just now
    later = time.time() + 91 * 86400
    assert fixture_profiles.prune_deleted(tmp_path, older_than_days=90, now=later) == [old]


def test_a_crashed_restore_is_listed_and_put_back(tmp_path):
    profile_id = fixture_profiles.write(tmp_path, _profile(channels=2))
    fixture_profiles.write(tmp_path, _profile(channels=3), profile_id)
    path = tmp_path / profile_id
    # Crash after the .bak went over the profile, before the .restoring became the .bak:
    # the profile holds the old version, the 3-channel one is in .restoring, no .bak.
    path.with_name(f"{path.name}.restoring").write_bytes(path.read_bytes())
    path.write_bytes(qxf.serialize(_profile(channels=2)))
    path.with_name(f"{path.name}.bak").unlink()

    [entry] = fixture_profiles.leftover_listing(tmp_path)
    assert entry["id"] == profile_id and entry["profile_exists"] is True and entry["modes"][0]["channels"] == 3
    fixture_profiles.put_back(tmp_path, profile_id)
    assert _channels(path) == 3 and _channels(f"{path}.bak") == 2       # what was there is kept
    assert fixture_profiles.leftover_listing(tmp_path) == []
    with pytest.raises(KeyError):
        fixture_profiles.put_back(tmp_path, profile_id)


def test_fixtures_whose_names_share_a_file_name_get_their_own_files(tmp_path):
    assert qxf.file_name("A-B", "C") == qxf.file_name("A", "B-C")
    first = fixture_profiles.write(tmp_path, qxf.normalize({**_profile(), "manufacturer": "A-B", "model": "C"}))
    second = fixture_profiles.write(tmp_path, qxf.normalize({**_profile(), "manufacturer": "A", "model": "B-C"}))
    assert first != second
    assert fixture_profiles.find(tmp_path, "A-B", "C") == first
    assert fixture_profiles.find(tmp_path, "A", "B-C") == second


# ---- review fixes: put back keeps the live file; the prune trusts a record, not mtimes ----

def test_put_back_keeps_a_profile_saved_since_the_crash(tmp_path):
    """restore() crashed after linking .restoring; the user then saved NEW, which
    moved CUR into the .bak. Put back must not lose NEW."""
    path = tmp_path / "x.qxf"
    path.write_bytes(b"NEW")
    (tmp_path / "x.qxf.bak").write_bytes(b"CUR")
    (tmp_path / "x.qxf.restoring").write_bytes(b"CUR")
    fixture_profiles.put_back(tmp_path, "x.qxf")
    assert path.read_bytes() == b"CUR" and (tmp_path / "x.qxf.bak").read_bytes() == b"NEW"
    assert not (tmp_path / "x.qxf.restoring").exists()


def test_put_back_refuses_rather_than_overwrite_a_different_backup(tmp_path):
    path = tmp_path / "x.qxf"
    path.write_bytes(b"NEW")
    (tmp_path / "x.qxf.bak").write_bytes(b"OLDER")
    (tmp_path / "x.qxf.restoring").write_bytes(b"CUR")
    with pytest.raises(FileExistsError):
        fixture_profiles.put_back(tmp_path, "x.qxf")
    assert (path.read_bytes(), (tmp_path / "x.qxf.bak").read_bytes()) == (b"NEW", b"OLDER")
    assert (tmp_path / "x.qxf.restoring").read_bytes() == b"CUR"


def _orphan_bak(tmp_path, name="old.qxf"):
    """A deleted profile as the code before the deletion record left it."""
    import os
    (tmp_path / f"{name}.bak").write_bytes(qxf.serialize(_profile()))
    os.utime(tmp_path / f"{name}.bak", (1_700_000_000, 1_700_000_000))     # last saved long ago
    return name


def test_a_delete_from_before_the_record_is_not_pruned_on_its_old_mtime(tmp_path):
    import time
    old = _orphan_bak(tmp_path)
    now = time.time()
    assert fixture_profiles.prune_deleted(tmp_path, older_than_days=90, now=now) == []
    assert old in fixture_profiles.backups(tmp_path)
    # It has been deleted from the first time anyone looked: 90 days after that
    assert fixture_profiles.prune_deleted(tmp_path, older_than_days=90, now=now + 89 * 86400) == []
    assert fixture_profiles.prune_deleted(tmp_path, older_than_days=90, now=now + 91 * 86400) == [old]


def test_no_age_prune_while_the_clock_is_unsynced_or_a_record_is_in_the_future(tmp_path):
    import time
    gone = fixture_profiles.write(tmp_path, _profile("Gone"))
    fixture_profiles.remove(tmp_path / gone)
    assert fixture_profiles.prune_deleted(tmp_path, older_than_days=90, now=1_000_000) == []   # 1970: no NTP yet
    # A deletion recorded in the future (clock was ahead) is never "old"
    fixture_profiles._write_deleted_at(tmp_path, {gone: time.time() + 10 * 86400})
    assert fixture_profiles.prune_deleted(tmp_path, older_than_days=90, now=time.time()) == []
