"""A workspace whose fixture definitions QLC+ can't find.

Headless QLC+ 4.14 opens a modal load-error dialog for a missing definition
or mode and never starts its web server (seen on the Pi). These cover the
pure check and the routes that refuse to start QLC+ on such a workspace.
"""
from types import SimpleNamespace

import fixture_definitions as fd
import pytest
import show_snapshot


def _ws(*fixtures) -> bytes:
    body = "".join(
        f"<Fixture><Manufacturer>{m}</Manufacturer><Model>{mo}</Model><Mode>{mode}</Mode>"
        f"<ID>{i}</ID><Name>{name}</Name><Universe>0</Universe><Address>{i}</Address>"
        f"<Channels>3</Channels></Fixture>"
        for i, (m, mo, mode, name) in enumerate(fixtures))
    return (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<Workspace xmlns="http://www.qlcplus.org/Workspace"><Engine>{body}</Engine>'
            f'</Workspace>').encode()


def _lookup(defs):
    """A lookup like fd.get_definition: case-insensitive, as the real cache is."""
    table = {(m.lower(), mo.lower()): SimpleNamespace(manufacturer=m, model=mo, modes=dict.fromkeys(modes))
             for m, mo, modes in defs}
    return lambda m, mo: table.get((m.lower(), mo.lower()))


LOOKUP = _lookup([("Chauvet", "SlimPAR 56", ["3 Channel", "7 Channel"])])


class TestMissingDefinitions:
    def test_known_fixture_and_mode_pass(self):
        assert fd.missing_definitions(_ws(("Chauvet", "SlimPAR 56", "3 Channel", "Left")), LOOKUP) == []

    def test_unknown_definition_lists_every_fixture_using_it(self):
        ws = _ws(("Acme", "Beam 1", "8ch", "A"), ("Acme", "Beam 1", "8ch", "B"),
                 ("Chauvet", "SlimPAR 56", "3 Channel", "C"))
        assert fd.missing_definitions(ws, LOOKUP) == [{
            "manufacturer": "Acme", "model": "Beam 1", "mode": "", "problem": "definition",
            "fixtures": ["A", "B"]}]

    def test_unknown_mode(self):
        missing = fd.missing_definitions(_ws(("Chauvet", "SlimPAR 56", "12 Channel", "L")), LOOKUP)
        assert [(m["problem"], m["mode"]) for m in missing] == [("mode", "12 Channel")]

    def test_matching_is_exact_like_qlc(self):
        # QLC+ compares manufacturer, model and mode names exactly.
        assert fd.missing_definitions(_ws(("chauvet", "SlimPAR 56", "3 Channel", "L")), LOOKUP)
        assert fd.missing_definitions(_ws(("Chauvet", "SlimPAR 56", "3 channel", "L")), LOOKUP)

    @pytest.mark.parametrize("model", ["Generic", "RGBPanel"])
    def test_built_in_models_need_no_definition(self, model):
        assert fd.missing_definitions(_ws(("Generic", model, "", "Dimmers")), LOOKUP) == []

    def test_also_present_covers_definitions_installed_first(self):
        ws = _ws(("Acme", "Beam 1", "8ch", "A"))
        assert fd.missing_definitions(ws, LOOKUP, also_present={("Acme", "Beam 1")}) == []

    def test_also_present_is_exact_case_too(self):
        ws = _ws(("Acme", "Beam 1", "8ch", "A"))
        assert fd.missing_definitions(ws, LOOKUP, also_present={("acme", "beam 1")}) != []

    def test_unparseable_workspace_is_not_judged(self):
        assert fd.missing_definitions(b"<not xml", LOOKUP) == []

    def test_describe(self):
        missing = fd.missing_definitions(
            _ws(("Acme", "Beam 1", "8ch", "A"), ("Chauvet", "SlimPAR 56", "12 Channel", "B")), LOOKUP)
        assert fd.describe_missing(missing) == (
            "QLC+ has no fixture definition for Acme Beam 1; and no mode 12 Channel for Chauvet SlimPAR 56")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

QXF = b"""<?xml version="1.0" encoding="UTF-8"?>
<FixtureDefinition xmlns="http://www.qlcplus.org/FixtureDefinition">
 <Manufacturer>Chauvet</Manufacturer><Model>SlimPAR 56</Model><Type>Color Changer</Type>
 <Channel Name="Red" Preset="IntensityRed"/>
 <Mode Name="3 Channel"><Channel Number="0">Red</Channel></Mode>
</FixtureDefinition>"""

ACME_QXF = QXF.replace(b"Chauvet", b"Acme").replace(b"SlimPAR 56", b"Beam 1").replace(b"3 Channel", b"8ch")

GOOD = _ws(("Chauvet", "SlimPAR 56", "3 Channel", "Left"))
BAD = _ws(("Acme", "Beam 1", "8ch", "Spot"))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """A Pi-like layout: QLC+'s library in a system dir, an empty user dir."""
    import app as app_mod
    system, user, ws = tmp_path / "system", tmp_path / "user", tmp_path / "ws"
    for d in (system, user, ws):
        d.mkdir()
    (system / "Chauvet-SlimPAR-56.qxf").write_bytes(QXF)
    monkeypatch.setattr(fd, "SYSTEM_FIXTURE_DIR", system)
    monkeypatch.setattr(fd, "USER_FIXTURE_DIR", user)
    monkeypatch.setattr(fd, "_definition_cache", {})
    monkeypatch.setattr(fd, "_index_built", False)
    monkeypatch.setattr(app_mod, "WORKSPACE_DIR", ws)
    monkeypatch.setattr(app_mod, "WORKSPACE_PATH", ws / "default.qxw")
    monkeypatch.setattr(app_mod, "_WORKSPACE_POINTER", ws / "current_workspace")
    monkeypatch.setattr(app_mod, "GROUPS_FILE", ws / "fixture_groups.json")
    monkeypatch.setattr(app_mod, "IS_LOCAL", True)
    monkeypatch.setattr(app_mod, "_restart_qlc", lambda: {"success": True})
    monkeypatch.setattr(app_mod, "_bust_scene_swatch_cache", lambda: None)
    (ws / "default.qxw").write_bytes(GOOD)
    app_mod.app.config["TESTING"] = True
    with app_mod.app.test_client() as c:
        yield SimpleNamespace(client=c, system=system, user=user, ws=ws, app=app_mod,
                              tmp=tmp_path, monkeypatch=monkeypatch)


class TestSwitchWorkspace:
    def test_refuses_a_workspace_with_a_missing_definition(self, env):
        (env.ws / "venue.qxw").write_bytes(BAD)
        r = env.client.post("/api/workspaces/venue.qxw/load")
        assert r.status_code == 409
        data = r.get_json()
        assert data["missing_fixtures"][0]["model"] == "Beam 1"
        assert "Acme Beam 1" in data["error"]
        assert (env.ws / "default.qxw").read_bytes() == GOOD      # nothing switched

    def test_force_switches_anyway(self, env):
        (env.ws / "venue.qxw").write_bytes(BAD)
        r = env.client.post("/api/workspaces/venue.qxw/load", json={"force": True})
        assert r.status_code == 200
        # The same workspace, with the DOCTYPE QLC+ needs to load it (#434).
        import workspace_file
        assert (env.ws / "default.qxw").read_bytes() == workspace_file.with_doctype(BAD)

    def test_a_definition_added_since_the_index_was_built_counts(self, env):
        (env.ws / "venue.qxw").write_bytes(BAD)
        assert env.client.post("/api/workspaces/venue.qxw/load").status_code == 409
        (env.user / "Acme-Beam-1.qxf").write_bytes(ACME_QXF)
        assert env.client.post("/api/workspaces/venue.qxw/load").status_code == 200

    def test_a_definition_beside_the_workspace_counts(self, env):
        # QLC+ falls back to <workspace dir>/<Manufacturer>-<Model>.qxf.
        (env.ws / "venue.qxw").write_bytes(BAD)
        (env.ws / "Acme-Beam-1.qxf").write_bytes(ACME_QXF)
        assert env.client.post("/api/workspaces/venue.qxw/load").status_code == 200

    def test_not_judged_without_qlc_fixture_library(self, env):
        env.monkeypatch.setattr(fd, "SYSTEM_FIXTURE_DIR", env.tmp / "absent")
        (env.ws / "venue.qxw").write_bytes(BAD)
        assert env.client.post("/api/workspaces/venue.qxw/load").status_code == 200

    def test_good_workspace_switches(self, env):
        (env.ws / "venue.qxw").write_bytes(GOOD)
        assert env.client.post("/api/workspaces/venue.qxw/load").status_code == 200


class TestImportWorkspace:
    def test_import_keeps_the_file_and_reports_what_is_missing(self, env):
        import io
        r = env.client.post("/api/workspaces/import", content_type="multipart/form-data",
                            data={"workspace": (io.BytesIO(BAD), "venue.qxw")})
        assert r.status_code == 201
        data = r.get_json()
        assert [m["model"] for m in data["missing_fixtures"]] == ["Beam 1"]
        assert (env.ws / "venue.qxw").exists()


class TestRestoreSnapshot:
    @pytest.fixture()
    def snap(self, env):
        snaps = env.tmp / "snapshots"
        snaps.mkdir()
        env.monkeypatch.setattr(env.app, "SNAPSHOT_DIR", snaps)
        env.monkeypatch.setattr(env.app, "_snapshot_restore", lambda *a, **k: {"restored": "X"})

        def write(files):
            name = show_snapshot.file_name("X", 1_700_000_000)
            (snaps / name).write_bytes(show_snapshot.pack("X", files, created=1_700_000_000, workspace_name="default"))
            return name
        return write

    def _restore(self, env, file, **body):
        return env.client.post(f"/api/snapshots/{file}/restore", json={"confirm": True, **body})

    def test_refuses_a_snapshot_whose_definitions_are_missing(self, env, snap):
        r = self._restore(env, snap({"workspace.qxw": BAD}))
        assert r.status_code == 409
        assert r.get_json()["missing_fixtures"][0]["model"] == "Beam 1"

    def test_definitions_in_the_snapshot_count(self, env, snap):
        file = snap({"workspace.qxw": BAD, f"{show_snapshot.FIXTURE_PREFIX}Acme-Beam-1.qxf": ACME_QXF})
        assert self._restore(env, file).status_code == 200

    def test_force_restores_anyway(self, env, snap):
        assert self._restore(env, snap({"workspace.qxw": BAD}), force=True).status_code == 200
