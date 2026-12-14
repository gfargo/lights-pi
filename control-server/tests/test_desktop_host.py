"""desktop_host.py against a fake QLC+ (fake_qlc.py) run as a real child."""
import hashlib
import json
import os
import stat
import threading
import time
from pathlib import Path

import desktop_host
import pytest
from desktop_host import (
    DesktopHost,
    find_qlc_binary,
    listens_on,
    password_file_line,
    sync_fixtures,
    tail_lines,
)
from host import CAPABILITIES, choose_host

from tests import fake_qlc

WORKSPACE = b'<?xml version="1.0" encoding="UTF-8"?>\n<Workspace>\r\n\r\n<Engine/>\n</Workspace>'
PATCHED = (b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE Workspace>\n'
           b'<Workspace xmlns="http://www.qlcplus.org/Workspace"><Engine><InputOutputMap>'
           b'<Universe Name="Universe 1" ID="0"><Output Plugin="DMX USB" Line="0"/></Universe>'
           b'</InputOutputMap></Engine></Workspace>\n')


def wait_for(condition, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def spawn(loop):
    threading.Thread(target=loop, daemon=True).start()


class Fake:
    """A folder with a fake qlcplus and a workspace, and hosts that use them."""

    def __init__(self, folder):
        self.folder = folder
        self.binary = fake_qlc.install(folder / "bin")
        self.workspace = folder / "workspace.qxw"
        self.workspace.write_bytes(WORKSPACE)
        self.fixtures = folder / "fixtures"
        self.events = []
        self.hosts = []
        self.preview = False

    def host(self, *, listens=listens_on, post=None, **env):
        host = DesktopHost(workspace=self.workspace, run_dir=self.folder / "qlc",
                           env={"QLC_BIN": str(self.binary), **env}, platform="linux", preview=self.preview,
                           on_event=self.events.append, fixture_dir=self.fixtures, listens=listens,
                           **({"post": post} if post else {}))
        self.hosts.append(host)
        return host

    def started(self, *, listens=listens_on, post=None, **env):
        host = self.host(listens=listens, post=post, **env)
        host.start(spawn)
        self.wait_until_listening(host)
        return host

    def wait_until_listening(self, host):
        import socket

        def listening():
            with socket.socket() as sock:
                return sock.connect_ex(("127.0.0.1", host.qlc_port)) == 0

        wait_for(listening)

    def argv(self):
        return json.loads((self.binary.parent / "argv.json").read_text())

    def mark(self, name):
        (self.binary.parent / name).write_text("")


@pytest.fixture
def fake(tmp_path):
    fake = Fake(tmp_path)
    yield fake
    for host in fake.hosts:
        host.stop()


# ── Starting ──

def test_choose_desktop():
    assert choose_host({"LIGHTS_HOST": "desktop"}, False) == "desktop"


def test_it_can_restart_and_read_logs_only(fake):
    assert fake.host().capabilities() == {**dict.fromkeys(CAPABILITIES, False),
                                          "qlc_restart": True, "logs": True}


def test_qlc_is_started_locked_down(fake):
    host = fake.started()
    passwd = fake.folder / "qlc" / "passwd"
    assert fake.argv() == ["--nogui", "--nowm", "--web", "--web-bind", "127.0.0.1", "--web-port", str(host.qlc_port),
                           "--web-auth", "--web-auth-file", str(passwd), "--open", str(fake.workspace)]
    assert stat.S_IMODE(passwd.stat().st_mode) == 0o600
    user, password = host.qlc_auth
    assert password not in passwd.read_text() and passwd.read_text().startswith(f"{user}:")
    assert host.qlc_port != 9999
    assert host.qlc_status() == (True, "running") and host.qlc_active()
    assert host.qlc_process() == {"state": "running", "error": None, "restarts": 0}


def test_the_port_and_login_can_be_set(fake):
    host = fake.host(QLC_PORT="12345", QLC_WEB_USER="me", QLC_WEB_PASSWORD="secret")
    assert host.qlc_port == 12345 and host.qlc_auth == ("me", "secret")
    assert fake.host().qlc_auth[1] != fake.host().qlc_auth[1]


def test_no_workspace_yet_opens_nothing(fake):
    fake.workspace.unlink()
    fake.started()
    assert "--open" not in fake.argv()


@pytest.mark.parametrize("workspace", [PATCHED, None, b"<half"])
def test_preview_opens_a_copy_with_no_outputs(fake, workspace):
    if workspace is None:
        fake.workspace.unlink()     # still a copy, or QLC+ keeps its last patch
    else:
        fake.workspace.write_bytes(workspace)
    fake.preview = True
    fake.started()
    opened = Path(fake.argv()[fake.argv().index("--open") + 1])
    assert opened == fake.folder / "qlc" / "preview.qxw"
    assert b"<InputOutputMap" in opened.read_bytes() and b"<Output" not in opened.read_bytes()
    if workspace is not None:
        assert fake.workspace.read_bytes() == workspace     # the show keeps its patch


def test_preview_reloads_the_copy(fake):
    fake.workspace.write_bytes(PATCHED)
    fake.preview = True
    host = fake.started()
    assert host.restart_qlc()["reloaded"] is True
    loaded = (fake.binary.parent / "loaded.qxw").read_bytes()
    assert b"<Output" not in loaded and b'Name="Universe 1"' in loaded


def test_qlc_not_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_host, "find_qlc_binary", lambda env, platform: None)
    host = DesktopHost(workspace=tmp_path / "w.qxw", run_dir=tmp_path, env={}, platform="linux")
    host.start(spawn)
    running, detail = host.qlc_status()
    assert running is False and "QLC_BIN" in detail
    assert host.restart_qlc()["success"] is False
    assert host.qlc_started_at() == ""
    host.stop()


def test_a_qlc_that_exits_at_once_is_retried(fake):
    fake.mark("exit")
    host = fake.host()
    host.start(spawn)
    wait_for(lambda: host.supervisor.crashes >= 2)
    assert "exited with code 3" in host.qlc_process()["error"]
    assert "fake qlcplus starting" in host.read_log("qlcplus-web", 10)["output"]


# ── Restarting ──

def test_restart_loads_the_workspace_without_restarting(fake):
    host = fake.started()
    pid, stamp = host.supervisor.pid, host.qlc_started_at()
    result = host.restart_qlc()
    assert result["success"] is True and result["reloaded"] is True
    assert host.supervisor.pid == pid and host.qlc_started_at() != stamp
    assert (fake.binary.parent / "loaded.qxw").read_bytes() == WORKSPACE + b"\n"
    assert host.qlc_process()["restarts"] == 0


@pytest.mark.parametrize("spoil", [
    lambda fake: fake.mark("refuse"),
    lambda fake: fake.workspace.write_text("<Workspace>"),     # not XML: never uploaded
])
def test_restart_starts_again_when_the_load_fails(fake, spoil):
    host = fake.started()
    pid = host.supervisor.pid
    spoil(fake)
    result = host.restart_qlc()
    assert result["success"] is True and "reloaded" not in result
    assert host.supervisor.pid != pid
    assert not (fake.binary.parent / "loaded.qxw").exists()


def test_recover_kills_even_a_stubborn_qlc(fake):
    fake.mark("stubborn")
    host = fake.started()
    old = host.supervisor._proc
    assert host.recover_qlc()["success"] is True
    assert old.poll() is not None and host.supervisor.pid != old.pid
    assert host.qlc_process()["restarts"] == 1


def test_a_crash_is_noticed_and_qlc_started_again(fake):
    host = fake.started()
    pid, stamp = host.supervisor.pid, host.qlc_started_at()
    host.supervisor._proc.kill()
    wait_for(lambda: host.supervisor.pid not in (None, pid))
    assert host.qlc_started_at() != stamp and host.qlc_process()["restarts"] == 1
    assert fake.events == ["exited", "restarted"]


# ── Stopping ──

def test_stop_takes_qlc_with_it(fake):
    host = fake.started()
    proc = host.supervisor._proc
    host.stop()
    assert proc.poll() is not None
    assert host.qlc_status() == (False, "stopped") and not (fake.folder / "qlc" / "qlc.pid").exists()


def test_a_qlc_left_by_a_crashed_server_is_stopped(fake):
    crashed = fake.started()
    left_behind = crashed.supervisor._proc
    crashed.supervisor.stopping = True       # that server is gone; its QLC+ isn't
    fake.started()
    wait_for(lambda: left_behind.poll() is not None)
    assert "stale_stopped" in fake.events


# ── The rest of the host ──

def test_logs(fake, tmp_path):
    server_log = tmp_path / "server.log"
    server_log.write_text("one\ntwo\nthree\n")
    host = fake.host(LIGHTS_SERVER_LOG=str(server_log), LIGHTS_LOG_DIR=str(tmp_path / "logs"))
    assert host.log_sources == {"qlcplus-web": str(tmp_path / "logs" / "qlcplus.log"),
                                "lighting-control": str(server_log)}
    assert host.read_log("lighting-control", 2) == {"success": True, "output": "two\nthree", "error": ""}
    assert host.read_log("qlcplus-web", 5)["success"] is False      # nothing written yet


def test_tail_skips_the_cut_line(tmp_path):
    path = tmp_path / "big.log"
    path.write_text("".join(f"line {i}\n" for i in range(100)))
    assert tail_lines(path, 100, max_bytes=20) == "line 98\nline 99"


@pytest.mark.parametrize("env,platform,installed,on_path,expected", [
    ({"QLC_BIN": "/x/qlcplus"}, "darwin", True, "/usr/bin/qlcplus", "/x/qlcplus"),
    ({}, "darwin", True, "/usr/bin/qlcplus", desktop_host.MAC_QLC_BIN),
    ({}, "darwin", False, None, None),
    ({}, "linux", True, "/usr/bin/qlcplus", "/usr/bin/qlcplus"),
])
def test_find_qlc(env, platform, installed, on_path, expected):
    found = find_qlc_binary(env, platform, which=lambda name: on_path, exists=lambda path: installed)
    assert found == expected


def test_password_file_line():
    digest = hashlib.sha1(b"secretsalt").hexdigest()
    assert password_file_line("lights", "secret", "salt") == f"lights:{digest}:100:sha1:salt\n"


def test_keep_awake_on_a_mac(tmp_path):
    commands = []

    class Proc:
        def poll(self):
            return None

        def terminate(self):
            commands.append("terminated")

    def popen(command, **kwargs):
        commands.append(command)
        return Proc()

    mac = DesktopHost(workspace=tmp_path / "w.qxw", run_dir=tmp_path, env={}, platform="darwin", popen=popen)
    assert mac.keep_awake() is True and mac.keep_awake() is True
    assert commands == [["caffeinate", "-i", "-w", str(os.getpid())]]
    mac.stop()
    assert commands[-1] == "terminated"


def test_keep_awake_elsewhere(fake):
    assert fake.host().keep_awake() is False


def test_boot_age_counts_from_server_start(tmp_path):
    now = [100.0]
    host = DesktopHost(workspace=tmp_path / "w.qxw", run_dir=tmp_path, env={}, clock=lambda: now[0])
    now[0] = 130.0
    assert host.boot_age_s() == 30.0 and host.uptime_s() is None


# ── QLC+'s own home, and the custom fixtures ──

def write_fixture(folder, name, body=b"<FixtureDefinition/>"):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def test_qlc_gets_its_own_home_with_the_custom_fixtures(fake):
    write_fixture(fake.fixtures, "Chauvet/SlimPAR.qxf")
    host = fake.started()
    home = fake.folder / "qlc" / "home"
    assert (fake.binary.parent / "home.txt").read_text() == str(home) == str(host.qlc_home)
    assert (home / ".qlcplus" / "fixtures" / "Chauvet" / "SlimPAR.qxf").read_bytes() == b"<FixtureDefinition/>"


def test_qlc_home_on_a_mac(tmp_path):
    host = DesktopHost(workspace=tmp_path / "w.qxw", run_dir=tmp_path, env={}, platform="darwin",
                       fixture_dir=tmp_path / "fixtures")
    assert host.qlc_fixture_dir == tmp_path / "home" / "Library" / "Application Support" / "QLC+" / "Fixtures"


def test_sync_fixtures(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    write_fixture(source, "a.qxf", b"one")
    write_fixture(source, "brand/b.qxf", b"two")
    write_fixture(source, "notes.txt", b"not a fixture")
    write_fixture(target, "gone.qxf", b"old")
    assert sync_fixtures(source, target) is True
    assert sorted(p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()) == \
        ["a.qxf", "brand/b.qxf"]
    assert sync_fixtures(source, target) is False            # nothing to do
    write_fixture(source, "a.qxf", b"changed")
    assert sync_fixtures(source, target) is True and (target / "a.qxf").read_bytes() == b"changed"
    assert sync_fixtures(tmp_path / "missing", target) is True and not list(target.rglob("*.qxf"))


def test_restart_with_new_fixtures_starts_qlc_again(fake):
    host = fake.started()
    pid = host.supervisor.pid
    write_fixture(fake.fixtures, "new.qxf")
    result = host.restart_qlc()
    assert result["success"] is True and "reloaded" not in result
    assert host.supervisor.pid != pid
    assert (host.qlc_fixture_dir / "new.qxf").exists()
    fake.wait_until_listening(host)
    assert host.restart_qlc()["reloaded"] is True              # unchanged: a load again


# ── The web port ──

def test_a_taken_port_is_moved_before_start(fake):
    import socket
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        taken = other.getsockname()[1]
        host = fake.started(QLC_PORT=str(taken))
        assert host.qlc_port != taken
        assert fake.argv()[fake.argv().index("--web-port") + 1] == str(host.qlc_port)
        assert "port_moved" in fake.events


def test_another_process_on_the_port_after_start_moves_it(fake):
    answers = iter([False])     # not ours the first time, ours after that
    fake.mark("taken")
    host = fake.host(listens=lambda pid, port: next(answers, True))
    first_port = host.qlc_port      # read before the watcher runs: it can move the port at once
    host.start(spawn)
    wait_for(lambda: host.qlc_port != first_port and host.supervisor.starts >= 2
             and host.supervisor.pid is not None)
    fake.wait_until_listening(host)
    assert fake.events.count("port_moved") == 1
    assert fake.argv()[fake.argv().index("--web-port") + 1] == str(host.qlc_port)


def test_listens_on_names_the_listening_process(fake):
    host = fake.started()
    if listens_on(host.supervisor.pid, host.qlc_port) is None:
        pytest.skip("neither psutil nor lsof here")
    assert listens_on(host.supervisor.pid, host.qlc_port) is True
    assert listens_on(os.getpid(), host.qlc_port) is False


def test_listens_on_without_lsof(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def no_psutil(name, *args, **kwargs):
        if name == "psutil":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_psutil)

    def missing(*args, **kwargs):
        raise FileNotFoundError("lsof")

    assert listens_on(1, 2, run=missing) is None


# ── Loads, one at a time ──

def test_qlc_that_stops_listening_after_a_load_is_started_again(fake):
    fake.mark("drop")
    host = fake.started()
    pid = host.supervisor.pid
    result = host.restart_qlc()
    assert result["success"] is True and "reloaded" not in result
    assert host.supervisor.pid != pid
    (fake.binary.parent / "drop").unlink()
    fake.wait_until_listening(host)


def test_loads_run_one_at_a_time(fake):
    import requests
    busy, overlaps = [0], []

    def slow_post(*args, **kwargs):
        busy[0] += 1
        overlaps.append(busy[0])
        time.sleep(0.2)
        try:
            return requests.post(*args, **kwargs)
        finally:
            busy[0] -= 1

    host = fake.started(post=slow_post)
    results = []
    threads = [threading.Thread(target=lambda: results.append(host.restart_qlc())) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert max(overlaps) == 1 and len(overlaps) == 3
    assert all(result.get("reloaded") for result in results)
