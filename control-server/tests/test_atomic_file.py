"""atomic_file.py, and the snapshot and fixture profile saves that use it:
a power cut or a failed write leaves the old file or the whole new one."""
import os
import stat

import atomic_file
import fixture_profiles
import pytest
import qxf


@pytest.fixture
def fsyncs(monkeypatch):
    """Record what each os.fsync() flushed: ("dir" | "file", inode)."""
    seen = []
    real = os.fsync

    def recording(fd):
        st = os.fstat(fd)
        seen.append(("dir" if stat.S_ISDIR(st.st_mode) else "file", st.st_ino))
        return real(fd)

    monkeypatch.setattr(os, "fsync", recording)
    return seen


def _failing_fsync(monkeypatch):
    def fail(fd):
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(os, "fsync", fail)


def test_write_bytes_flushes_the_file_and_its_directory(tmp_path, fsyncs):
    target = tmp_path / "show.zip"
    target.write_bytes(b"old")
    atomic_file.write_bytes(target, b"new")
    assert target.read_bytes() == b"new"
    assert ("file", target.stat().st_ino) in fsyncs       # the data, before the rename
    assert ("dir", tmp_path.stat().st_ino) in fsyncs      # the rename itself
    assert fsyncs.index(("file", target.stat().st_ino)) < fsyncs.index(("dir", tmp_path.stat().st_ino))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["show.zip"]


def test_a_failed_write_keeps_the_old_file_and_leaves_no_temp_file(tmp_path, monkeypatch):
    target = tmp_path / "show.zip"
    target.write_bytes(b"old")
    _failing_fsync(monkeypatch)
    with pytest.raises(OSError):
        atomic_file.write_bytes(target, b"new")
    assert target.read_bytes() == b"old"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["show.zip"]


def test_each_write_has_a_temp_file_of_its_own(tmp_path, monkeypatch):
    """Two writes to one file must not share a temp name: the second would
    truncate the first's temp file while it is being written."""
    names = []
    real_open = os.open

    def recording(path, flags, mode=0o777, **kw):
        names.append(os.path.basename(path))
        return real_open(path, flags, mode, **kw)

    monkeypatch.setattr(os, "open", recording)
    atomic_file.write_bytes(tmp_path / "a.json", b"1")
    atomic_file.write_bytes(tmp_path / "a.json", b"2")
    temps = [n for n in names if n.endswith(".tmp")]
    assert len(temps) == 2 and temps[0] != temps[1]


def test_new_files_get_the_umask_mode(tmp_path):
    old = os.umask(0o022)
    try:
        atomic_file.write_bytes(tmp_path / "a.qxf", b"x")
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "a.qxf").stat().st_mode) == 0o644


def _profile():
    names = ["Dimmer"]
    return qxf.normalize({
        "manufacturer": "Acme", "model": "Par", "type": "Dimmer",
        "channels": [{"name": n, "group": "Intensity"} for n in names],
        "modes": [{"name": "m", "channels": names}],
    })


def test_fixture_profile_saves_are_flushed_to_disk(tmp_path, fsyncs):
    profile_id = fixture_profiles.write(tmp_path, _profile())
    assert ("file", (tmp_path / profile_id).stat().st_ino) in fsyncs
    assert ("dir", tmp_path.stat().st_ino) in fsyncs


def test_a_failed_fixture_profile_save_keeps_the_old_profile(tmp_path, monkeypatch):
    profile_id = fixture_profiles.write(tmp_path, _profile())
    before = (tmp_path / profile_id).read_bytes()
    _failing_fsync(monkeypatch)
    with pytest.raises(OSError):
        fixture_profiles.write(tmp_path, _profile(), profile_id)
    assert (tmp_path / profile_id).read_bytes() == before
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
