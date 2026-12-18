"""The fixture editor's restore and Open Fixture Library routes. The OFL
request is replaced with recorded replies; nothing here goes to the network."""
import shutil
from pathlib import Path

import fixture_definitions
import ofl
import pytest
import requests

SAMPLES = Path(__file__).parent.parent / "fixtures" / "qxf"
RECORDED = Path(__file__).parent.parent / "fixtures" / "ofl"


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


# ── Open Fixture Library (#346) ──

def test_ofl_search(editor, monkeypatch):
    sent = []

    def send(method, url, limit, **kwargs):
        sent.append(kwargs["json"]["searchQuery"])
        return 200, (RECORDED / "search-slimpar-pro.json").read_bytes()

    monkeypatch.setattr(ofl, "_send", send)
    found = editor.get("/api/fixture_profiles/ofl?q=slimpar+pro")
    assert found.status_code == 200
    assert found.json["fixtures"][0]["key"] == "chauvet-dj/slimpar-pro-h-usb" and sent == ["slimpar pro"]
    # Too short: refused before any request
    assert editor.get("/api/fixture_profiles/ofl?q=s").status_code == 400 and len(sent) == 1


def test_ofl_search_offline(editor, monkeypatch):
    def send(method, url, limit, **kwargs):
        raise ofl.failure_message(requests.ConnectionError("Name or service not known"))

    monkeypatch.setattr(ofl, "_send", send)
    failed = editor.get("/api/fixture_profiles/ofl?q=slimpar")
    assert failed.status_code == 502 and "internet connection" in failed.json["error"]


def test_ofl_import_goes_through_the_import_rules(editor, monkeypatch):
    urls = []

    def send(method, url, limit, **kwargs):
        urls.append(url)
        return 200, (RECORDED / "chauvet-dj-slimpar-pro-w.qxf").read_bytes()

    monkeypatch.setattr(ofl, "_send", send)
    imported = editor.post("/api/fixture_profiles/ofl/import", json={"key": "chauvet-dj/slimpar-pro-w"})
    assert imported.status_code == 200, imported.json
    assert imported.json["id"] == "Chauvet-DJ-SlimPAR-Pro-W.qxf"
    assert urls == ["https://open-fixture-library.org/chauvet-dj/slimpar-pro-w.qlcplus_4.12.2"]
    assert fixture_definitions.get_definition("Chauvet DJ", "SlimPAR Pro W") is not None
    # Same name again: refused unless replacing, which keeps a .bak
    again = editor.post("/api/fixture_profiles/ofl/import", json={"key": "chauvet-dj/slimpar-pro-w"})
    assert again.status_code == 409
    replaced = editor.post("/api/fixture_profiles/ofl/import",
                           json={"key": "chauvet-dj/slimpar-pro-w", "replace": True})
    assert replaced.status_code == 200
    assert editor.get("/api/fixture_profiles").json["profiles"][0]["restorable"] is True


def test_ofl_import_of_something_that_isnt_a_definition(editor, monkeypatch):
    monkeypatch.setattr(ofl, "_send", lambda method, url, limit, **kwargs: (200, b"<html>maintenance</html>"))
    refused = editor.post("/api/fixture_profiles/ofl/import", json={"key": "a/b"})
    assert refused.status_code == 400 and "isn't a fixture definition" in refused.json["error"]
    assert editor.get("/api/fixture_profiles").json["profiles"] == []


@pytest.mark.parametrize("body", [{}, {"key": "../x"}, {"key": "https://evil.example/a.qxf"}, {"key": ["a/b"]}])
def test_ofl_import_refuses_a_bad_key_without_a_request(editor, body):
    assert editor.post("/api/fixture_profiles/ofl/import", json=body).status_code == 400


def test_ofl_import_of_a_missing_fixture(editor, monkeypatch):
    monkeypatch.setattr(ofl, "_send", lambda method, url, limit, **kwargs: (404, b"<html/>"))
    missing = editor.post("/api/fixture_profiles/ofl/import", json={"key": "a/b"})
    assert missing.status_code == 404 and "no fixture a/b" in missing.json["error"]


def test_restore_wont_take_a_definition_from_patched_fixtures(editor, monkeypatch):
    """As delete does: the previous version is for another fixture (renamed
    since), and patched fixtures have only this one."""
    import app as app_module

    profile_id = editor.post("/api/fixture_profiles", json=_body(model="Old")).json["id"]
    # Saved over under a new name: the .bak is "Old", the file is "New"
    assert editor.put(f"/api/fixture_profiles/files/{profile_id}", json=_body(model="New")).status_code == 200
    monkeypatch.setattr(app_module, "get_workspace_fixtures", lambda: [
        {"id": 1, "name": "Front", "manufacturer": "Acme", "model": "New", "mode": "m", "channels": 2}])

    refused = _restore(editor, profile_id)
    assert refused.status_code == 409 and refused.json["patched"] == ["Front"]
    forced = editor.post("/api/fixture_profiles/restore", json={"id": profile_id, "force": True})
    assert forced.status_code == 200 and forced.json["profile"]["model"] == "Old"


def test_restore_asks_first_when_a_patched_mode_is_missing(editor, monkeypatch):
    """Same fixture, but the mode patched fixtures use was renamed since: the
    previous version would leave QLC+ at its load-error dialog."""
    import app as app_module

    old = _body(model="Par")
    old["profile"]["modes"][0]["name"] = "7 Channel"
    profile_id = editor.post("/api/fixture_profiles", json=old).json["id"]
    new = _body(model="Par")
    new["profile"]["modes"][0]["name"] = "7ch"
    assert editor.put(f"/api/fixture_profiles/files/{profile_id}", json=new).status_code == 200
    monkeypatch.setattr(app_module, "get_workspace_fixtures", lambda: [
        {"id": 1, "name": "Front", "manufacturer": "Acme", "model": "Par", "mode": "7ch", "channels": 2}])

    refused = _restore(editor, profile_id)
    assert refused.status_code == 409
    assert refused.json["missing_modes"] == ['"Front" uses mode "7ch"']
    assert editor.get("/api/fixture_profiles").status_code == 200
    forced = editor.post("/api/fixture_profiles/restore", json={"id": profile_id, "force": True})
    assert forced.status_code == 200 and forced.json["profile"]["modes"][0]["name"] == "7 Channel"


def test_a_new_profile_doesnt_take_a_deleted_ones_file_name(editor):
    """The deleted profile's .bak would otherwise attach to the new one, and
    the new one's first save would overwrite it."""
    first = editor.post("/api/fixture_profiles", json=_body(model="Par")).json["id"]
    assert editor.delete(f"/api/fixture_profiles/files/{first}").status_code == 200
    second = editor.post("/api/fixture_profiles", json=_body(model="Par")).json["id"]
    assert second != first and second.endswith("-2.qxf")
    listing = editor.get("/api/fixture_profiles").json
    assert not next(p for p in listing["profiles"] if p["id"] == second)["restorable"]


def test_empty_deleted_removes_the_kept_copies_for_good(editor):
    gone = editor.post("/api/fixture_profiles", json=_body("Gone")).json["id"]
    kept = editor.post("/api/fixture_profiles", json=_body("Kept")).json["id"]
    editor.put(f"/api/fixture_profiles/files/{kept}", json=_body("Kept", channels=("Red",)))
    editor.delete(f"/api/fixture_profiles/files/{gone}")
    assert [d["id"] for d in editor.get("/api/fixture_profiles").json["deleted"]] == [gone]

    assert editor.post("/api/fixture_profiles/empty_deleted", json={"ids": "all"}).status_code == 400
    done = editor.post("/api/fixture_profiles/empty_deleted", json={})
    assert done.status_code == 200 and done.json["removed"] == [gone]
    listed = editor.get("/api/fixture_profiles").json
    assert listed["deleted"] == [] and listed["profiles"][0]["restorable"] is True   # a previous version stays


def test_a_crashed_restore_is_shown_and_put_back(editor):
    base = fixture_definitions.USER_FIXTURE_DIR
    profile_id = editor.post("/api/fixture_profiles", json=_body()).json["id"]
    leftover = base / f"{profile_id}.restoring"
    shutil.copy(base / profile_id, leftover)
    editor.put(f"/api/fixture_profiles/files/{profile_id}", json=_body(channels=("Red",)))

    listed = editor.get("/api/fixture_profiles").json
    assert [(u["id"], u["model"]) for u in listed["unfinished"]] == [(profile_id, "Par")]
    assert editor.post("/api/fixture_profiles/put_back", json={"id": "nope.qxf"}).status_code == 404

    done = editor.post("/api/fixture_profiles/put_back", json={"id": profile_id})
    assert done.status_code == 200 and len(done.json["profile"]["channels"]) == 2
    assert not leftover.exists()
    assert editor.get("/api/fixture_profiles").json["unfinished"] == []
