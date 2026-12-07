"""Deleting a group says what still uses it: timeline cues, effects,
palettes and cue stack cues. The delete is refused (409) while anything
does, unless ?force=1."""
import json

import app as app_module
import pytest
from app import _group_used_by


def tl(id, name, cues):
    return {"id": id, "name": name, "cues": cues}


class TestUsedBy:
    def test_nothing_uses_it(self):
        assert _group_used_by("Pars", [], [], [], []) == []

    def test_timeline_cues_are_counted(self):
        lists = [tl(1, "SW 1", [{"groups": ["Pars"]}, {"groups": ["Pars", "56s"]}, {"groups": ["56s"]}]),
                 tl(2, "Other", [{"groups": ["56s"]}])]
        assert _group_used_by("Pars", lists, [], [], []) == [
            {"kind": "timeline", "id": 1, "name": "SW 1", "cues": 2}]

    def test_an_audio_react_cue_names_it_in_its_parameters(self):
        lists = [tl(3, "Beat", [{"action": "enable_audio_react", "parameters": {"groups": ["Pars"]}}])]
        assert _group_used_by("Pars", lists, [], [], [])[0]["cues"] == 1

    def test_effects_palettes_and_stacks(self):
        effects = [{"id": "e1", "name": "Wave", "groups": ["Pars"]}, {"id": "e2", "name": "All", "groups": []}]
        palettes = [{"id": 4, "name": "Blue", "scope": {"groups": ["Pars"], "fixtures": []}},
                    {"id": 5, "name": "Red", "scope": {"groups": [], "fixtures": [1]}}]
        stacks = [{"id": 7, "name": "Act 1", "cues": [{"audio_react": {"groups": ["Pars"]}}, {"look": {}}]}]
        assert [(u["kind"], u["name"]) for u in _group_used_by("Pars", [], effects, palettes, stacks)] == [
            ("effect", "Wave"), ("palette", "Blue"), ("stack", "Act 1")]

    def test_the_name_must_match_exactly(self):
        lists = [tl(1, "SW 1", [{"groups": ["Pars Only"]}, {"groups": "Pars"}])]
        assert _group_used_by("Pars", lists, [], [], []) == []


@pytest.fixture
def client(monkeypatch, tmp_path):
    gf = tmp_path / "fixture_groups.json"
    gf.write_text(json.dumps({"groups": {"Pars": {"fixtures": [1]}, "Spare": {"fixtures": [2]}}}))
    monkeypatch.setattr(app_module, "_groups_file", lambda: gf)
    monkeypatch.setattr(app_module, "_emit", lambda *a, **k: None)
    users = {"Pars": [{"kind": "timeline", "id": 1, "name": "SW 1", "cues": 2}]}
    monkeypatch.setattr(app_module, "_group_users", lambda name: users.get(name, []))
    return app_module.app.test_client(), gf


def saved(gf):
    return set(json.loads(gf.read_text())["groups"])


class TestRoutes:
    def test_usage(self, client):
        c, _ = client
        assert c.get("/api/groups/Pars/usage").get_json()["used_by"][0]["name"] == "SW 1"
        assert c.get("/api/groups/Spare/usage").get_json()["used_by"] == []
        assert c.get("/api/groups/Nope/usage").status_code == 404

    def test_an_unused_group_is_deleted(self, client):
        c, gf = client
        r = c.delete("/api/groups/Spare")
        assert r.status_code == 200 and saved(gf) == {"Pars"}

    def test_a_used_group_is_refused(self, client):
        c, gf = client
        r = c.delete("/api/groups/Pars")
        assert r.status_code == 409 and r.get_json()["used_by"][0]["cues"] == 2
        assert saved(gf) == {"Pars", "Spare"}

    def test_force_deletes_it_anyway(self, client):
        c, gf = client
        r = c.delete("/api/groups/Pars?force=1")
        assert r.status_code == 200 and saved(gf) == {"Spare"}

    def test_missing(self, client):
        c, _ = client
        assert c.delete("/api/groups/Nope").status_code == 404
