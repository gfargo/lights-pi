"""Tests for workspace-management helpers added in OSS-33.

Covers pure helpers (_safe_workspace_name, _list_workspace_files,
_active_workspace_name, _validate_qxw, _groups_file) plus the
route-level happy-paths and guards using a tmpdir QLC workspace dir.
"""
import textwrap

import pytest
from app import (
    _active_workspace_name,
    _bust_scene_swatch_cache,
    _groups_file,
    _list_workspace_files,
    _safe_workspace_name,
    _set_active_workspace_name,
    _validate_qxw,
)

# ---------------------------------------------------------------------------
# _safe_workspace_name
# ---------------------------------------------------------------------------

class TestSafeWorkspaceName:
    def test_valid_simple(self):
        assert _safe_workspace_name("gig.qxw") == "gig.qxw"

    def test_valid_with_dash_dot(self):
        assert _safe_workspace_name("venue-a_2024.qxw") == "venue-a_2024.qxw"

    def test_valid_mixed_case(self):
        assert _safe_workspace_name("Studio.qxw") == "Studio.qxw"

    def test_rejects_default(self):
        assert _safe_workspace_name("default.qxw") is None

    def test_rejects_autostart(self):
        assert _safe_workspace_name("autostart.qxw") is None

    def test_rejects_no_extension(self):
        assert _safe_workspace_name("myvenue") is None

    def test_rejects_wrong_extension(self):
        assert _safe_workspace_name("myvenue.xml") is None

    def test_rejects_space_in_name(self):
        assert _safe_workspace_name("my venue.qxw") is None

    def test_rejects_traversal(self):
        assert _safe_workspace_name("../etc/passwd.qxw") is None

    def test_rejects_slash(self):
        assert _safe_workspace_name("foo/bar.qxw") is None

    def test_rejects_non_string(self):
        assert _safe_workspace_name(None) is None
        assert _safe_workspace_name(123) is None

    def test_strips_whitespace(self):
        assert _safe_workspace_name("  gig.qxw  ") == "gig.qxw"


# ---------------------------------------------------------------------------
# _validate_qxw
# ---------------------------------------------------------------------------

_VALID_QXW = textwrap.dedent("""\
    <?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE Workspace>
    <Workspace xmlns="http://www.qlcplus.org/Workspace" CurrentWindow="VirtualConsole">
      <Engine></Engine>
    </Workspace>
""")

_WRONG_NS_QXW = textwrap.dedent("""\
    <?xml version="1.0"?>
    <Root xmlns="http://example.com/Other">
      <Child/>
    </Root>
""")


class TestValidateQxw:
    def test_valid_workspace(self, tmp_path):
        p = tmp_path / "studio.qxw"
        p.write_text(_VALID_QXW)
        assert _validate_qxw(p) is True

    def test_wrong_namespace(self, tmp_path):
        p = tmp_path / "wrong.qxw"
        p.write_text(_WRONG_NS_QXW)
        assert _validate_qxw(p) is False

    def test_not_xml(self, tmp_path):
        p = tmp_path / "bad.qxw"
        p.write_text("this is not xml!!")
        assert _validate_qxw(p) is False

    def test_missing_file(self, tmp_path):
        assert _validate_qxw(tmp_path / "missing.qxw") is False


# ---------------------------------------------------------------------------
# _active_workspace_name / _set_active_workspace_name (monkeypatched pointer)
# ---------------------------------------------------------------------------

class TestActiveWorkspaceName:
    def test_defaults_to_default_when_no_pointer(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app._WORKSPACE_POINTER", tmp_path / "current_workspace")
        assert _active_workspace_name() == "default"

    def test_reads_pointer_file(self, tmp_path, monkeypatch):
        pointer = tmp_path / "current_workspace"
        pointer.write_text("venue-a")
        monkeypatch.setattr("app._WORKSPACE_POINTER", pointer)
        assert _active_workspace_name() == "venue-a"

    def test_set_and_read_roundtrip(self, tmp_path, monkeypatch):
        pointer = tmp_path / "current_workspace"
        monkeypatch.setattr("app._WORKSPACE_POINTER", pointer)
        _set_active_workspace_name("my-gig")
        assert _active_workspace_name() == "my-gig"

    def test_empty_pointer_falls_back(self, tmp_path, monkeypatch):
        pointer = tmp_path / "current_workspace"
        pointer.write_text("   ")
        monkeypatch.setattr("app._WORKSPACE_POINTER", pointer)
        assert _active_workspace_name() == "default"


# ---------------------------------------------------------------------------
# _list_workspace_files
# ---------------------------------------------------------------------------

class TestListWorkspaceFiles:
    def _setup_dir(self, tmp_path, monkeypatch, names):
        monkeypatch.setattr("app.WORKSPACE_DIR", tmp_path)
        monkeypatch.setattr("app._WORKSPACE_POINTER", tmp_path / "current_workspace")
        for n in names:
            (tmp_path / n).write_text(_VALID_QXW)

    def test_excludes_reserved(self, tmp_path, monkeypatch):
        # A named workspace is active, so default/autostart are just its copies: hidden.
        self._setup_dir(tmp_path, monkeypatch, ["default.qxw", "autostart.qxw", "venue.qxw"])
        (tmp_path / "current_workspace").write_text("venue")
        result = _list_workspace_files()
        names = [w["filename"] for w in result]
        assert "default.qxw" not in names
        assert "autostart.qxw" not in names
        assert "venue.qxw" in names

    def test_active_flag(self, tmp_path, monkeypatch):
        self._setup_dir(tmp_path, monkeypatch, ["studio.qxw", "venue.qxw"])
        pointer = tmp_path / "current_workspace"
        pointer.write_text("studio")
        result = _list_workspace_files()
        by_name = {w["filename"]: w for w in result}
        assert by_name["studio.qxw"]["active"] is True
        assert by_name["venue.qxw"]["active"] is False

    def test_live_default_is_listed_when_no_named_workspace_backs_it(self, tmp_path, monkeypatch):
        """The Pi had only default.qxw/autostart.qxw: the list was empty and the live workspace hidden."""
        self._setup_dir(tmp_path, monkeypatch, ["default.qxw", "autostart.qxw"])
        result = _list_workspace_files()
        assert [(w["filename"], w["active"], w.get("live")) for w in result] == [("default.qxw", True, True)]

    def test_live_default_is_listed_alongside_named_workspaces_when_none_is_active(self, tmp_path, monkeypatch):
        self._setup_dir(tmp_path, monkeypatch, ["default.qxw", "autostart.qxw", "venue.qxw"])
        by_name = {w["filename"]: w for w in _list_workspace_files()}
        assert by_name["default.qxw"]["active"] is True and by_name["venue.qxw"]["active"] is False

    def test_stale_pointer_to_a_missing_workspace_still_shows_the_live_default(self, tmp_path, monkeypatch):
        self._setup_dir(tmp_path, monkeypatch, ["default.qxw"])
        (tmp_path / "current_workspace").write_text("deleted-one")
        assert [w["filename"] for w in _list_workspace_files()] == ["default.qxw"]

    def test_empty_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.WORKSPACE_DIR", tmp_path)
        monkeypatch.setattr("app._WORKSPACE_POINTER", tmp_path / "current_workspace")
        assert _list_workspace_files() == []


# ---------------------------------------------------------------------------
# _groups_file — per-workspace fallback
# ---------------------------------------------------------------------------

class TestGroupsFile:
    def test_returns_per_workspace_path_when_exists(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.WORKSPACE_DIR", tmp_path)
        monkeypatch.setattr("app._WORKSPACE_POINTER", tmp_path / "current_workspace")
        pointer = tmp_path / "current_workspace"
        pointer.write_text("venue-a")
        per_ws = tmp_path / "fixture_groups.venue-a.json"
        per_ws.write_text("{}")
        result = _groups_file()
        assert result == per_ws

    def test_falls_back_to_global_when_per_workspace_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.WORKSPACE_DIR", tmp_path)
        monkeypatch.setattr("app._WORKSPACE_POINTER", tmp_path / "current_workspace")
        monkeypatch.setattr("app.GROUPS_FILE", tmp_path / "fixture_groups.json")
        pointer = tmp_path / "current_workspace"
        pointer.write_text("venue-a")
        # No per-workspace file; should return the global fallback
        result = _groups_file()
        assert result == tmp_path / "fixture_groups.json"


# ---------------------------------------------------------------------------
# _bust_scene_swatch_cache
# ---------------------------------------------------------------------------

class TestBustSceneSwatchCache:
    def test_clears_cache_and_resets_mtime(self, monkeypatch):
        import app as app_mod
        app_mod._scene_swatch_cache = {1: "data:image/svg+xml,..."}
        app_mod._scene_swatch_cache_mtime = 12345.0
        _bust_scene_swatch_cache()
        assert app_mod._scene_swatch_cache == {}
        assert app_mod._scene_swatch_cache_mtime == 0.0


# ---------------------------------------------------------------------------
# Route-level tests via Flask test client
# ---------------------------------------------------------------------------

@pytest.fixture()
def ws_dir(tmp_path, monkeypatch):
    """Patch WORKSPACE_DIR and related paths to a temp dir."""
    monkeypatch.setattr("app.WORKSPACE_DIR", tmp_path)
    monkeypatch.setattr("app._WORKSPACE_POINTER", tmp_path / "current_workspace")
    monkeypatch.setattr("app.GROUPS_FILE", tmp_path / "fixture_groups.json")
    monkeypatch.setattr("app.IS_LOCAL", True)
    # Write the canonical "active" workspace so default.qxw exists
    (tmp_path / "default.qxw").write_text(_VALID_QXW)
    (tmp_path / "autostart.qxw").write_text(_VALID_QXW)
    return tmp_path


@pytest.fixture()
def client(ws_dir):
    import app as app_mod
    app_mod.app.config["TESTING"] = True
    with app_mod.app.test_client() as c:
        yield c


class TestListWorkspacesRoute:
    def test_only_the_live_default_is_listed_as_active(self, client):
        # default.qxw/autostart.qxw and nothing else (the Pi's real state): the live workspace
        # is shown, not "No workspaces found".
        r = client.get("/api/workspaces")
        assert r.status_code == 200
        data = r.get_json()
        assert data["success"] is True
        assert [(w["filename"], w["active"]) for w in data["workspaces"]] == [("default.qxw", True)]

    def test_empty_returns_success(self, client, ws_dir):
        (ws_dir / "default.qxw").unlink()
        (ws_dir / "autostart.qxw").unlink()
        r = client.get("/api/workspaces")
        assert r.status_code == 200
        assert r.get_json()["workspaces"] == []

    def test_lists_qxw_files(self, client, ws_dir):
        (ws_dir / "venue-a.qxw").write_text(_VALID_QXW)
        r = client.get("/api/workspaces")
        data = r.get_json()
        names = [w["filename"] for w in data["workspaces"]]
        assert "venue-a.qxw" in names
        assert "autostart.qxw" not in names          # the alias itself stays hidden
        assert next(w for w in data["workspaces"] if w["filename"] == "default.qxw")["live"] is True


class TestGetCurrentWorkspaceRoute:
    def test_returns_default_initially(self, client):
        r = client.get("/api/workspaces/current")
        data = r.get_json()
        assert data["success"] is True
        assert data["name"] == "default"


class TestCreateWorkspaceRoute:
    def test_creates_new_workspace(self, client, ws_dir):
        r = client.post("/api/workspaces", json={"name": "venue-a"})
        assert r.status_code == 201
        data = r.get_json()
        assert data["success"] is True
        assert (ws_dir / "venue-a.qxw").exists()

    def test_creates_with_qxw_suffix_in_body(self, client, ws_dir):
        r = client.post("/api/workspaces", json={"name": "venue-b.qxw"})
        assert r.status_code == 201
        assert (ws_dir / "venue-b.qxw").exists()

    def test_conflict_409(self, client, ws_dir):
        (ws_dir / "existing.qxw").write_text(_VALID_QXW)
        r = client.post("/api/workspaces", json={"name": "existing"})
        assert r.status_code == 409

    def test_invalid_name_400(self, client):
        r = client.post("/api/workspaces", json={"name": "a b c"})
        assert r.status_code == 400

    def test_reserved_name_rejected(self, client):
        r = client.post("/api/workspaces", json={"name": "default"})
        assert r.status_code == 400

    def test_copy_from(self, client, ws_dir):
        (ws_dir / "source.qxw").write_text(_VALID_QXW)
        r = client.post("/api/workspaces", json={"name": "copy", "copy_from": "source"})
        assert r.status_code == 201
        assert (ws_dir / "copy.qxw").read_text() == _VALID_QXW

    def test_copy_from_missing_source_404(self, client):
        r = client.post("/api/workspaces", json={"name": "copy", "copy_from": "nonexistent"})
        assert r.status_code == 404


class TestDeleteWorkspaceRoute:
    def test_deletes_non_active(self, client, ws_dir):
        (ws_dir / "old-venue.qxw").write_text(_VALID_QXW)
        r = client.delete("/api/workspaces/old-venue.qxw")
        assert r.status_code == 200
        assert not (ws_dir / "old-venue.qxw").exists()

    def test_refuses_active_workspace(self, client, ws_dir):
        pointer = ws_dir / "current_workspace"
        pointer.write_text("active-ws")
        (ws_dir / "active-ws.qxw").write_text(_VALID_QXW)
        r = client.delete("/api/workspaces/active-ws.qxw")
        assert r.status_code == 409

    def test_not_found_404(self, client):
        r = client.delete("/api/workspaces/missing.qxw")
        assert r.status_code == 404


class TestLoadWorkspaceRoute:
    def test_load_switches_workspace(self, client, ws_dir, monkeypatch):
        (ws_dir / "venue-a.qxw").write_text(_VALID_QXW)
        # Stub out restart so no real systemctl runs
        monkeypatch.setattr("app._restart_qlc", lambda: {"success": True, "output": "", "error": ""})
        r = client.post("/api/workspaces/venue-a.qxw/load")
        assert r.status_code == 200
        data = r.get_json()
        assert data["success"] is True
        assert data["name"] == "venue-a"
        # Pointer file updated
        assert (ws_dir / "current_workspace").read_text() == "venue-a"

    def test_load_replaces_files_whole(self, client, ws_dir, monkeypatch):
        """A switch must never leave a half-written default/autostart: a copy
        that dies part-way leaves the old file as it was, and no temp file."""
        import app as app_module
        (ws_dir / "venue-a.qxw").write_text(_VALID_QXW)
        (ws_dir / "default.qxw").write_text(_VALID_QXW + "<!-- old -->")
        monkeypatch.setattr("app._restart_qlc", lambda: {"success": True, "output": "", "error": ""})

        def power_cut(*a, **k):
            raise OSError("power cut")
        monkeypatch.setattr(app_module.os, "replace", power_cut)
        try:
            client.post("/api/workspaces/venue-a.qxw/load")
        except OSError:
            pass
        assert (ws_dir / "default.qxw").read_text() == _VALID_QXW + "<!-- old -->"
        assert not list(ws_dir.glob(".*.tmp"))

    def test_atomic_copy(self, tmp_path):
        from app import _atomic_copy
        (tmp_path / "a").write_text("new")
        (tmp_path / "b").write_text("old")
        _atomic_copy(tmp_path / "a", tmp_path / "b")
        assert (tmp_path / "b").read_text() == "new"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["a", "b"]

    def test_load_already_active_noop(self, client, ws_dir):
        pointer = ws_dir / "current_workspace"
        pointer.write_text("venue-a")
        (ws_dir / "venue-a.qxw").write_text(_VALID_QXW)
        r = client.post("/api/workspaces/venue-a.qxw/load")
        assert r.status_code == 200
        data = r.get_json()
        assert data["message"] == "already active"

    def test_load_missing_404(self, client):
        r = client.post("/api/workspaces/missing.qxw/load")
        assert r.status_code == 404

    def test_load_reserved_name_400(self, client, ws_dir):
        # With a named workspace active, default.qxw is just its copy: reserved, rejected.
        (ws_dir / "venue.qxw").write_text(_VALID_QXW)
        (ws_dir / "current_workspace").write_text("venue")
        r = client.post("/api/workspaces/default.qxw/load")
        assert r.status_code == 400


# ---------------------------------------------------------------------------
# Routes: the live default can be seen, copied and is never lost on a switch
# ---------------------------------------------------------------------------

class TestLiveDefaultRoutes:
    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "WORKSPACE_DIR", tmp_path)
        monkeypatch.setattr(app_module, "_WORKSPACE_POINTER", tmp_path / "current_workspace")
        monkeypatch.setattr(app_module, "IS_LOCAL", True)
        monkeypatch.setattr(app_module, "_restart_qlc", lambda: {"success": True})
        monkeypatch.setattr(app_module, "_bust_scene_swatch_cache", lambda: None)
        (tmp_path / "default.qxw").write_text(_VALID_QXW + "<!--live-->")
        (tmp_path / "autostart.qxw").write_text(_VALID_QXW + "<!--live-->")
        return app_module.app.test_client(), tmp_path

    def test_list_shows_the_live_default(self, client):
        c, _ = client
        ws = c.get("/api/workspaces").get_json()["workspaces"]
        assert [w["name"] for w in ws] == ["default"] and ws[0]["active"] and ws[0]["live"]

    def test_switching_to_the_live_default_is_a_noop(self, client):
        c, d = client
        r = c.post("/api/workspaces/default.qxw/load")
        assert r.status_code == 200 and r.get_json()["message"] == "already active"
        assert "<!--live-->" in (d / "default.qxw").read_text()

    def test_the_live_default_can_be_copied_to_a_named_workspace(self, client):
        c, d = client
        r = c.post("/api/workspaces", json={"name": "studio", "copy_from": "default.qxw"})
        assert r.status_code == 201
        assert "<!--live-->" in (d / "studio.qxw").read_text()

    def test_switching_away_from_an_unnamed_live_default_saves_it_first(self, client):
        c, d = client
        (d / "venue.qxw").write_text(_VALID_QXW + "<!--venue-->")
        r = c.post("/api/workspaces/venue.qxw/load").get_json()
        assert r["success"] and r["backup"] == "studio-default.qxw"
        assert "<!--live-->" in (d / r["backup"]).read_text()          # the rig's workspace survived
        assert "<!--venue-->" in (d / "default.qxw").read_text()       # and the switch happened

    def test_no_backup_when_a_named_file_already_holds_the_active_workspace(self, client):
        c, d = client
        (d / "studio.qxw").write_text(_VALID_QXW + "<!--live-->")
        (d / "venue.qxw").write_text(_VALID_QXW + "<!--venue-->")
        (d / "current_workspace").write_text("studio")
        assert c.post("/api/workspaces/venue.qxw/load").get_json()["backup"] is None


class TestCreateAndSwitchBetweenWorkspaces:
    """New workspaces start with the current fixtures, and you can move between them and back."""

    _FULL = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE Workspace>\n'
        '<Workspace xmlns="http://www.qlcplus.org/Workspace" CurrentWindow="VirtualConsole">\n'
        ' <Engine>\n'
        '  <Fixture><Manufacturer>m</Manufacturer><Model>m</Model><Mode>3-Ch</Mode><ID>0</ID><Name>a</Name>'
        '<Universe>0</Universe><Address>0</Address><Channels>3</Channels></Fixture>\n'
        '  <Function ID="1" Type="Scene" Name="Warm"><FixtureVal ID="0">0,255</FixtureVal></Function>\n'
        ' </Engine>\n'
        ' <VirtualConsole><Frame><Button Caption="Warm" ID="1"><Function ID="1"/></Button></Frame></VirtualConsole>\n'
        '</Workspace>\n'
    )

    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "WORKSPACE_DIR", tmp_path)
        monkeypatch.setattr(app_module, "_WORKSPACE_POINTER", tmp_path / "current_workspace")
        monkeypatch.setattr(app_module, "GROUPS_FILE", tmp_path / "fixture_groups.json")
        monkeypatch.setattr(app_module, "IS_LOCAL", True)
        monkeypatch.setattr(app_module, "_restart_qlc", lambda: {"success": True})
        monkeypatch.setattr(app_module, "_bust_scene_swatch_cache", lambda: None)
        (tmp_path / "default.qxw").write_text(self._FULL)
        (tmp_path / "autostart.qxw").write_text(self._FULL)
        (tmp_path / "fixture_groups.json").write_text('{"groups": {"Left": {"fixtures": [0]}}}')
        return app_module.app.test_client(), tmp_path

    def test_copy_has_fixtures_scenes_console_and_its_own_groups(self, env):
        c, d = env
        assert c.post("/api/workspaces", json={"name": "a", "copy_from": "default.qxw"}).status_code == 201
        text = (d / "a.qxw").read_text()
        assert "<Fixture>" in text and 'Type="Scene"' in text and "Caption=\"Warm\"" in text
        assert "Left" in (d / "fixture_groups.a.json").read_text()

    def test_fixtures_only_drops_scenes_and_console_but_keeps_fixtures_and_groups(self, env):
        c, d = env
        r = c.post("/api/workspaces", json={"name": "b", "copy_from": "default.qxw", "fixtures_only": True})
        assert r.status_code == 201
        text = (d / "b.qxw").read_text()
        assert "Fixture" in text and "<Name>a</Name>" in text
        assert "Scene" not in text and "Warm" not in text
        import app as app_module
        assert app_module._validate_qxw(d / "b.qxw")
        assert "Left" in (d / "fixture_groups.b.json").read_text()

    def test_empty_workspace_gets_empty_groups_not_the_global_ones(self, env):
        c, d = env
        c.post("/api/workspaces", json={"name": "blank"})
        assert (d / "fixture_groups.blank.json").read_text() == '{"groups": {}}'

    def test_switch_to_a_new_workspace_and_back_to_the_saved_default(self, env):
        c, d = env
        c.post("/api/workspaces", json={"name": "venue", "copy_from": "default.qxw", "fixtures_only": True})
        r = c.post("/api/workspaces/venue.qxw/load").get_json()
        saved = r["backup"]
        assert saved == "studio-default.qxw" and 'Type="Scene"' not in (d / "default.qxw").read_text()
        names = [w["filename"] for w in c.get("/api/workspaces").get_json()["workspaces"]]
        assert saved in names and "venue.qxw" in names                 # both are switchable
        back = c.post(f"/api/workspaces/{saved}/load").get_json()
        assert back["success"] and back["backup"] is None
        assert 'Type="Scene"' in (d / "default.qxw").read_text()       # the original default is live again

    def test_edits_to_the_active_workspace_are_saved_back_before_switching(self, env):
        c, d = env
        (d / "venue.qxw").write_text(self._FULL)
        (d / "studio.qxw").write_text(self._FULL)
        (d / "current_workspace").write_text("studio")
        (d / "default.qxw").write_text(self._FULL.replace('Name="Warm"', 'Name="Added while studio was live"'))
        c.post("/api/workspaces/venue.qxw/load")
        assert "Added while studio was live" in (d / "studio.qxw").read_text()


class TestMainWorkspaceName:
    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "WORKSPACE_DIR", tmp_path)
        monkeypatch.setattr(app_module, "_WORKSPACE_POINTER", tmp_path / "current_workspace")
        monkeypatch.setattr(app_module, "GROUPS_FILE", tmp_path / "fixture_groups.json")
        monkeypatch.setattr(app_module, "IS_LOCAL", True)
        monkeypatch.setattr(app_module, "_restart_qlc", lambda: {"success": True})
        monkeypatch.setattr(app_module, "_bust_scene_swatch_cache", lambda: None)
        (tmp_path / "default.qxw").write_text(_VALID_QXW + "<!--main-->")
        (tmp_path / "venue.qxw").write_text(_VALID_QXW + "<!--venue-->")
        return app_module.app.test_client(), tmp_path

    def test_the_main_workspace_is_kept_under_a_stable_name(self, env):
        c, d = env
        assert c.post("/api/workspaces/venue.qxw/load").get_json()["backup"] == "studio-default.qxw"
        assert "<!--main-->" in (d / "studio-default.qxw").read_text()

    def test_an_identical_named_copy_needs_no_backup(self, env):
        c, d = env
        c.post("/api/workspaces", json={"name": "studio-default", "copy_from": "default.qxw"})
        assert c.post("/api/workspaces/venue.qxw/load").get_json()["backup"] is None

    def test_a_different_file_with_that_name_is_never_overwritten(self, env):
        c, d = env
        (d / "studio-default.qxw").write_text(_VALID_QXW + "<!--something else-->")
        backup = c.post("/api/workspaces/venue.qxw/load").get_json()["backup"]
        assert backup.startswith("studio-default-") and backup != "studio-default.qxw"
        assert "<!--something else-->" in (d / "studio-default.qxw").read_text()
        assert "<!--main-->" in (d / backup).read_text()
