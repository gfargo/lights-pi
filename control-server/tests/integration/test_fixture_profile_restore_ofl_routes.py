"""The fixture editor's restore and Open Fixture Library routes. The OFL
request is replaced with recorded replies; nothing here goes to the network."""
import shutil
from pathlib import Path

import fixture_definitions
import pytest
import requests

SAMPLES = Path(__file__).parent.parent / "fixtures" / "qxf"


def _body(model="Par", channels=("Red", "Green")) -> dict:
    return {"profile": {
        "manufacturer": "Acme", "model": model, "type": "Color Changer",
        "channels": [{"name": name, "group": "Intensity"} for name in channels],
        "modes": [{"name": "m", "channels": list(channels)}],
    }}


@pytest.fixture
def editor(flask_client, monkeypatch):
    """The client, with the sample definitions as QLC+'s library and no network."""
    monkeypatch.setattr(fixture_definitions, "SYSTEM_FIXTURE_DIR", SAMPLES)
    for name, empty in (("_index_built", False), ("_definition_cache", {}), ("_system_cache", {})):
        monkeypatch.setattr(fixture_definitions, name, empty)

    def offline(*args, **kwargs):
        raise AssertionError("a test tried to reach the network")

    monkeypatch.setattr(requests, "request", offline)
    return flask_client[0]


def _restore(client, profile_id):
    return client.post("/api/fixture_profiles/restore", json={"id": profile_id})


# ── Restore (#345) ──

def test_restore_a_saved_over_profile_and_undo_it(editor):
    profile_id = editor.post("/api/fixture_profiles", json=_body()).json["id"]
    assert editor.put(f"/api/fixture_profiles/files/{profile_id}",
                      json=_body(channels=("Red", "Green", "Blue"))).status_code == 200
    listed = editor.get("/api/fixture_profiles").json
    assert listed["profiles"][0]["restorable"] is True and listed["deleted"] == []

    restored = _restore(editor, profile_id)
    assert restored.status_code == 200, restored.json
    assert restored.json["backup"] is True and len(restored.json["profile"]["channels"]) == 2
    # The console's labels see it at once
    assert fixture_definitions.get_mode("Acme", "Par", "m").channel_count() == 2

    assert _restore(editor, profile_id).json["profile"]["channels"][-1]["name"] == "Blue"
    assert fixture_definitions.get_mode("Acme", "Par", "m").channel_count() == 3


def test_restore_a_deleted_profile(editor):
    profile_id = editor.post("/api/fixture_profiles", json=_body()).json["id"]
    assert editor.get("/api/fixture_profiles").json["profiles"][0]["restorable"] is False
    assert editor.delete(f"/api/fixture_profiles/files/{profile_id}").status_code == 200

    listed = editor.get("/api/fixture_profiles").json
    assert listed["profiles"] == []
    assert [(d["id"], d["model"]) for d in listed["deleted"]] == [(profile_id, "Par")]
    assert fixture_definitions.get_definition("Acme", "Par") is None

    restored = _restore(editor, profile_id)
    assert restored.status_code == 200 and restored.json["backup"] is False
    listed = editor.get("/api/fixture_profiles").json
    assert [p["id"] for p in listed["profiles"]] == [profile_id] and listed["deleted"] == []
    assert fixture_definitions.get_definition("Acme", "Par") is not None
    assert _restore(editor, profile_id).status_code == 404


def test_restore_refuses_a_second_profile_of_the_same_name(editor):
    profile_id = editor.post("/api/fixture_profiles", json=_body()).json["id"]
    editor.delete(f"/api/fixture_profiles/files/{profile_id}")
    # A new "Acme Par" made since, under another file name
    (fixture_definitions.USER_FIXTURE_DIR / profile_id).with_suffix(".qxf.bak").rename(
        fixture_definitions.USER_FIXTURE_DIR / "old.qxf.bak")
    assert editor.post("/api/fixture_profiles", json=_body()).status_code == 200
    refused = _restore(editor, "old.qxf")
    assert refused.status_code == 409 and "another profile" in refused.json["error"]
    assert (fixture_definitions.USER_FIXTURE_DIR / "old.qxf.bak").exists()


def test_restore_refuses_an_unreadable_backup(editor):
    base = fixture_definitions.USER_FIXTURE_DIR
    base.mkdir(parents=True, exist_ok=True)
    (base / "junk.qxf.bak").write_text("not a fixture")
    assert editor.get("/api/fixture_profiles").json["deleted"][0]["error"]
    assert _restore(editor, "junk.qxf").status_code == 422
    assert (base / "junk.qxf.bak").exists() and not (base / "junk.qxf").exists()


@pytest.mark.parametrize("body", [{}, {"id": None}, {"id": 3}, {"id": "nope.qxf"}, {"id": "../default.qxw"},
                                  {"id": "../../app.py"}])
def test_restore_names_only_backups_in_the_user_folder(editor, body):
    assert editor.post("/api/fixture_profiles/restore", json=body).status_code == 404


def test_a_library_definition_cannot_be_restored(editor, tmp_path, monkeypatch):
    # Only the user folder's .bak files are listed; QLC+'s own folder never is
    library = tmp_path / "library"
    shutil.copytree(SAMPLES, library)
    (library / "Chauvet-SlimPAR-56.qxf.bak").write_bytes((library / "Chauvet-SlimPAR-56.qxf").read_bytes())
    monkeypatch.setattr(fixture_definitions, "SYSTEM_FIXTURE_DIR", library)
    assert _restore(editor, "Chauvet-SlimPAR-56.qxf").status_code == 404
    assert editor.get("/api/fixture_profiles").json["deleted"] == []
