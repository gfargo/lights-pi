"""Extra fixture folders must survive lazy indexing and explicit reloads."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "fixture_definitions.py"


@pytest.fixture
def definitions(monkeypatch, tmp_path):
    # Load an isolated module so cached definitions cannot leak into other tests.
    monkeypatch.delenv("QLC_FIXTURE_DIR", raising=False)
    spec = importlib.util.spec_from_file_location("fixture_search_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.USER_FIXTURE_DIR = tmp_path / "user"
    module.SYSTEM_FIXTURE_DIR = tmp_path / "system"
    return module


def write_fixture(folder, model="Lamp", role="Red"):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{model}.qxf"
    path.write_text(
        f'<FixtureDefinition><Manufacturer>Example</Manufacturer><Model>{model}</Model>'
        f'<Channel Name="{role}" Preset="Intensity{role}"/>'
        f'<Mode Name="1 Channel"><Channel Number="0">{role}</Channel></Mode>'
        '</FixtureDefinition>', encoding="utf-8",
    )
    return path


def test_extra_folder_survives_first_lookup(definitions, tmp_path):
    path = write_fixture(tmp_path / "extra" / "nested")
    definitions.add_search_path(path.parent.parent)
    assert definitions.get_definition("Example", "Lamp").source_path == path
    assert definitions.index_size() == 1


def test_extra_folder_is_rescanned_on_reload(definitions, tmp_path):
    path = write_fixture(tmp_path / "extra")
    definitions.reload_definitions()
    definitions.add_search_path(path.parent)
    assert definitions.get_mode("Example", "Lamp", "1 Channel").role_offsets()["red"] == 0
    write_fixture(path.parent, role="Blue")
    assert definitions.reload_definitions() == 1
    assert definitions.get_mode("Example", "Lamp", "1 Channel").role_offsets()["blue"] == 0
    path.unlink()
    assert definitions.reload_definitions() == 0
    assert definitions.get_definition("Example", "Lamp") is None


def test_custom_priority_survives_rebuilds(definitions, tmp_path):
    write_fixture(definitions.SYSTEM_FIXTURE_DIR)
    user = write_fixture(definitions.USER_FIXTURE_DIR)
    assert definitions.get_definition("Example", "Lamp").source_path == user
    first = write_fixture(tmp_path / "first")
    second = write_fixture(tmp_path / "second")
    definitions.add_search_path(first.parent)
    definitions.add_search_path(second.parent)
    assert definitions.get_definition("Example", "Lamp").source_path == second
    definitions.add_search_path(second.parent)
    assert definitions.reload_definitions() == 1
    assert definitions.get_definition("Example", "Lamp").source_path == second
    second.unlink()
    definitions.reload_definitions()
    assert definitions.get_definition("Example", "Lamp").source_path == first
    first.unlink()
    definitions.reload_definitions()
    assert definitions.get_definition("Example", "Lamp").source_path == user


def test_missing_and_default_folders_keep_existing_behavior(definitions, tmp_path):
    write_fixture(definitions.SYSTEM_FIXTURE_DIR)
    user = write_fixture(definitions.USER_FIXTURE_DIR)
    definitions.add_search_path(tmp_path / "missing")
    definitions.add_search_path(definitions.SYSTEM_FIXTURE_DIR)
    definitions.add_search_path(definitions.USER_FIXTURE_DIR)
    assert definitions.get_definition("Example", "Lamp").source_path == user


def test_environment_folder_survives_import_and_reload(tmp_path):
    path = write_fixture(tmp_path / "extra")
    env = {**os.environ, "QLC_FIXTURE_DIR": str(path.parent)}
    # A fresh interpreter exercises registration at the actual import boundary.
    code = """
import fixture_definitions as definitions
from pathlib import Path
import sys
definitions.USER_FIXTURE_DIR = Path(sys.argv[1]) / 'user'
definitions.SYSTEM_FIXTURE_DIR = Path(sys.argv[1]) / 'system'
assert definitions.get_definition('Example', 'Lamp') is not None
assert definitions.reload_definitions() == 1
assert definitions.get_mode('Example', 'Lamp', '1 Channel').role_offsets()['red'] == 0
"""
    subprocess.run([sys.executable, "-c", code, str(tmp_path)],
                   cwd=MODULE_PATH.parent, env=env, check=True, timeout=10)


def test_reloading_the_users_definitions_keeps_extra_folders_on_top(definitions, tmp_path):
    write_fixture(definitions.USER_FIXTURE_DIR)
    extra = write_fixture(tmp_path / "extra")
    definitions.add_search_path(extra.parent)
    assert definitions.get_definition("Example", "Lamp").source_path == extra
    definitions.reload_user_definitions()
    assert definitions.get_definition("Example", "Lamp").source_path == extra


def test_qlc_is_not_credited_with_the_extra_folders(definitions, tmp_path):
    extra = write_fixture(tmp_path / "extra")
    definitions.add_search_path(extra.parent)
    assert definitions.get_definition("Example", "Lamp") is not None
    assert definitions.get_qlc_definition("Example", "Lamp") is None
    workspace = (f'<Workspace xmlns="{definitions.WORKSPACE_NS}"><Engine><Fixture>'
                 '<Manufacturer>Example</Manufacturer><Model>Lamp</Model><Mode>1 Channel</Mode>'
                 '<Name>One</Name></Fixture></Engine></Workspace>').encode()
    assert [m["model"] for m in definitions.missing_definitions(workspace)] == ["Lamp"]


def test_builds_reloads_and_new_folders_go_through_the_runner(definitions, tmp_path):
    """app.py runs every scan (and every wait for the lock one holds) in the
    thread pool through the runner (#438)."""
    ran = []

    def runner(fn, *args):
        ran.append(fn.__name__)
        return fn(*args)

    definitions.set_build_runner(runner)
    write_fixture(definitions.SYSTEM_FIXTURE_DIR)
    assert definitions.get_definition("Example", "Lamp") is not None
    definitions.get_definition("Example", "Lamp")           # built: no runner call
    definitions.reload_user_definitions()
    assert definitions.reload_definitions() == 1
    definitions.add_search_path(write_fixture(tmp_path / "extra", model="Bulb").parent)
    assert definitions.index_size() == 2
    assert ran == ["_build_index_now", "_reload_user_now", "_build_index_now",
                   "_add_search_path_now", "_build_index_now"]


def test_use_threading_swaps_the_cache_lock(definitions):
    import threading

    class Module:
        made = []

        @staticmethod
        def Lock():
            lock = threading.Lock()
            Module.made.append(lock)
            return lock

    definitions.use_threading(Module)
    assert definitions._cache_lock is Module.made[0]
    assert definitions.index_size() == 0


def test_a_reload_during_the_first_build_still_reads_the_user_folder(definitions, monkeypatch):
    """A profile saved while the startup warm-up is scanning: the warm-up may
    have read the user's folder already, so the reload reads it again once
    the build is done instead of taking the build's word for it."""
    calls = []
    monkeypatch.setattr(definitions, "_index_built", False)
    monkeypatch.setattr(definitions, "_build_index", lambda force=False: calls.append("build"))
    monkeypatch.setattr(definitions, "_reload_user_now", lambda: calls.append("reload"))
    definitions.reload_user_definitions()
    assert calls == ["build", "reload"]


def test_names_match_exactly_like_qlcplus(definitions, tmp_path):
    write_fixture(definitions.SYSTEM_FIXTURE_DIR, model="Lamp")
    write_fixture(definitions.USER_FIXTURE_DIR / "x", model="LAMP")
    # A user copy named "LAMP" does not override QLC+'s "Lamp"
    assert definitions.get_qlc_definition("Example", "Lamp").source_path.parent == definitions.SYSTEM_FIXTURE_DIR
    assert definitions.library_definition("Example", "LAMP") is None
    assert definitions.get_definition("Example", "lamp") is None
    assert definitions.get_definition("Example", "LAMP") is not None


def test_same_name_in_two_folders_picks_the_first_path(definitions, tmp_path):
    first = write_fixture(definitions.USER_FIXTURE_DIR / "a")
    write_fixture(definitions.USER_FIXTURE_DIR / "b")
    for _ in range(3):
        definitions.reload_definitions()
        assert definitions.get_definition("Example", "Lamp").source_path == first
