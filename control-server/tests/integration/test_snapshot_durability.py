"""Snapshot saves reach the disk whole: the zip is fsynced before it is
renamed into place, and a save that fails leaves nothing half written."""
import os
import stat

import pytest


@pytest.fixture
def app_module(patched_app):
    import app
    return app


def test_a_saved_snapshot_is_flushed_before_it_appears(flask_client, app_module, monkeypatch):
    client, _ = flask_client
    flushed = []
    real = os.fsync

    def recording(fd):
        st = os.fstat(fd)
        flushed.append(("dir" if stat.S_ISDIR(st.st_mode) else "file", st.st_ino))
        return real(fd)

    monkeypatch.setattr(os, "fsync", recording)
    r = client.post("/api/snapshots", json={"name": "Opening night"})
    assert r.status_code == 200, r.get_data(as_text=True)
    path = app_module.SNAPSHOT_DIR / r.get_json()["snapshot"]["file"]
    assert ("file", path.stat().st_ino) in flushed
    assert ("dir", app_module.SNAPSHOT_DIR.stat().st_ino) in flushed


def test_a_snapshot_save_that_fails_leaves_no_partial_file(app_module, monkeypatch):
    def fail(fd):
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError):
        app_module._snapshot_save("Opening night")
    left = list(app_module.SNAPSHOT_DIR.iterdir()) if app_module.SNAPSHOT_DIR.exists() else []
    assert left == []
