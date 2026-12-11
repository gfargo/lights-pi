"""A desktop computer (macOS or Linux): the server runs QLC+ itself.

``LIGHTS_HOST=desktop`` picks :class:`DesktopHost`. It starts QLC+ as a child
(qlc_process.py), on a free port with a password only this server knows, stops
it with the server, and keeps a Mac awake while it runs.

``restart_qlc()`` doesn't restart anything when QLC+ is healthy: it loads the
workspace through QLC+'s ``/loadProject``, which is what a restart is for.
One load runs at a time, and QLC+ is started again if it stops listening
afterwards. ``recover_qlc()`` (the wedge watchdog) does kill and start it.

QLC+ gets a home folder of its own (``home/`` in the run directory), so it
never reads or changes the user's own QLC+ folders. Before each start the
server's custom fixture definitions are copied into it, where QLC+ looks for
the user's fixtures; a restart that finds them changed starts QLC+ again,
since it only reads them on start. (On macOS its settings still live in the
shared ``org.qlcplus`` preferences domain, which ``HOME`` doesn't move.)

QLC+ carries on without a web server when its port is taken, so the host
checks the port: before a start, that nobody answers on it, and once QLC+ is
up, that the process listening is ours. If not, it picks another port and
reports ``port_moved``.

Settings, all optional:

- ``QLC_BIN``: the QLC+ executable (default: the macOS app, or ``qlcplus``).
- ``QLC_PORT``: its web port (default: any free one, never 9999). Moved
  when something else holds it.
- ``QLC_WEB_USER`` / ``QLC_WEB_PASSWORD``: its web login (default: made up).
- ``LIGHTS_QLC_RUN_DIR``: pid and password files (default: next to the
  workspace, in ``qlc/``).
- ``LIGHTS_LOG_DIR``: QLC+'s log (default: ``logs/`` in the run directory).
- ``LIGHTS_SERVER_LOG``: the server's own log file, if its launcher keeps one.

QLC+ listens on every interface unless built with ``--web-bind``; stock
builds ignore that option, so the password is what keeps others out.
"""
import contextlib
import glob
import hashlib
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import threading
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from pathlib import Path

import requests
from fixture_definitions import user_fixture_dir
from host import Host
from output_patch import preview_copy
from qlc_process import FAILED, RUNNING, WAITING, QlcSupervisor

MAC_QLC_BIN = "/Applications/QLC+.app/Contents/MacOS/qlcplus"
DEFAULT_QLC_PORT = 9999          # left to a QLC+ the user runs themselves
WEB_USER = "lights"
STEP_INTERVAL_S = 0.5
LOG_TAIL_BYTES = 256 * 1024
LOAD_TIMEOUT_S = 10
LISTEN_AFTER_LOAD_S = 3.0        # QLC+ should answer again within this


def find_qlc_binary(env: Mapping, platform: str, which=shutil.which, exists=os.path.exists) -> str | None:
    configured = (env.get("QLC_BIN") or "").strip()
    if configured:
        return configured
    if platform == "darwin" and exists(MAC_QLC_BIN):
        return MAC_QLC_BIN
    return which("qlcplus")


def free_port() -> int:
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port != DEFAULT_QLC_PORT:
            return port


def port_answers(port: int, timeout: float = 0.5) -> bool:
    """Something accepts connections on 127.0.0.1:*port*."""
    with socket.socket() as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def listens_on(pid: int, port: int, run=subprocess.run) -> bool | None:
    """Whether process *pid* is the one listening on TCP *port*. None when
    there's no way to tell (no psutil and no lsof)."""
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            proc = psutil.Process(pid)
            connections = getattr(proc, "net_connections", None) or proc.connections
            return any(c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port
                       for c in connections(kind="tcp"))
        except Exception:
            pass        # fall back to lsof
    try:
        out = run(["lsof", "-nP", "-a", "-p", str(int(pid)), f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-t"],
                  capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.stdout.strip():
        return True
    return False if out.returncode == 1 else None     # 1: lsof found nothing


def sync_fixtures(source: Path, target: Path) -> bool:
    """Make *target* hold the same ``.qxf`` files as *source*, subfolders
    included. True when anything was copied or removed."""
    wanted = {}
    if source.is_dir():
        wanted = {path.relative_to(source): path for path in source.rglob("*.qxf") if path.is_file()}
    changed = False
    if target.is_dir():
        for path in list(target.rglob("*.qxf")):
            if path.relative_to(target) not in wanted:
                with contextlib.suppress(OSError):
                    path.unlink()
                    changed = True
    for relative, path in wanted.items():
        copy = target / relative
        try:
            data = path.read_bytes()
            if copy.is_file() and copy.read_bytes() == data:
                continue
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(data)
            changed = True
        except OSError as e:
            print(f"qlc: fixture {path.name} not copied: {e}")
    return changed


def password_file_line(user: str, password: str, salt: str) -> str:
    """One account in QLC+'s ``--web-auth-file`` format, as an administrator
    (level 100; with no administrator QLC+ turns authentication off)."""
    digest = hashlib.sha1((password + salt).encode()).hexdigest()
    return f"{user}:{digest}:100:sha1:{salt}\n"


def tail_lines(path: Path, lines: int, max_bytes: int = LOG_TAIL_BYTES) -> str:
    with open(path, "rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        fh.seek(max(0, size - max_bytes))
        chunk = fh.read().decode("utf-8", errors="replace").splitlines()
    if size > max_bytes:
        chunk = chunk[1:]        # the first line is cut off
    return "\n".join(chunk[-lines:]) if lines > 0 else ""


class DesktopHost(Host):
    """QLC+ is our child process. See the module docstring.

    *workspace* is the file the server edits and QLC+ loads; with *preview*,
    QLC+ loads a copy of it with no outputs patched. *fixture_dir* holds the
    custom fixture definitions QLC+ is given (default: where the server keeps
    them, fixture_definitions.user_fixture_dir). *stop_sleep*
    waits while stopping, and must work in a signal handler (the real
    ``time.sleep`` under eventlet). *on_event* hears what the supervisor does.
    """

    name = "desktop"

    def __init__(self, *, workspace: Path, run_dir: Path, env: Mapping = os.environ, preview: bool = False,
                 platform: str = sys.platform, on_event: Callable[[str], None] = lambda kind: None,
                 fixture_dir: Path | None = None, popen=subprocess.Popen, post=requests.post,
                 clock=time.monotonic, sleep=time.sleep, stop_sleep=None, answers=port_answers,
                 listens=listens_on):
        self.workspace = Path(workspace)
        self.opens_preview_copy = preview
        self.run_dir = Path(env.get("LIGHTS_QLC_RUN_DIR") or run_dir)
        log_dir = Path(env.get("LIGHTS_LOG_DIR") or self.run_dir / "logs")
        self.passwd_file = self.run_dir / "passwd"
        self.qlc_home = self.run_dir / "home"
        self.fixture_dir = Path(fixture_dir) if fixture_dir is not None else user_fixture_dir(env, platform)
        self.qlc_fixture_dir = user_fixture_dir({}, platform, home=self.qlc_home)
        self.qlc_log = log_dir / "qlcplus.log"
        self.binary = find_qlc_binary(env, platform)
        self.qlc_port = int(env.get("QLC_PORT") or free_port())
        self.qlc_auth = (env.get("QLC_WEB_USER") or WEB_USER,
                         env.get("QLC_WEB_PASSWORD") or secrets.token_urlsafe(24))
        self.log_sources = {"qlcplus-web": str(self.qlc_log)}
        if env.get("LIGHTS_SERVER_LOG"):
            self.log_sources["lighting-control"] = env["LIGHTS_SERVER_LOG"]
        self._platform = platform
        self._popen = popen
        self._post = post
        self._clock = clock
        self._sleep = sleep
        self._answers = answers
        self._listens = listens
        self._on_event = on_event
        self._reload_lock = threading.Lock()
        self._port_checked = 0   # the start whose port was found to be ours
        self._born = clock()
        self._awake = None
        self.reloads = 0         # workspaces loaded into a running QLC+
        self.recoveries = 0      # wedged QLC+ killed and started again
        self.supervisor = QlcSupervisor(
            self._argv, pid_file=self.run_dir / "qlc.pid", log_file=self.qlc_log,
            identity=(self.binary or "qlcplus", str(self.passwd_file)), on_event=on_event,
            env=self._child_env, popen=popen, clock=clock, sleep=sleep, stop_sleep=stop_sleep)

    def capabilities(self) -> dict:
        return {**super().capabilities(), "qlc_restart": True, "logs": True}

    # ── Running QLC+ ──

    def start(self, spawn: Callable[[Callable[[], None]], object]) -> None:
        """Start QLC+ and the loop that watches it; *spawn* runs that loop
        in the background."""
        self._born = self._clock()
        self.supervisor.start()
        spawn(self._watch)
        self.keep_awake()

    def stop(self) -> None:
        self.supervisor.stop()
        awake, self._awake = self._awake, None
        if awake is not None:
            with contextlib.suppress(OSError):
                awake.terminate()

    def keep_awake(self) -> bool:
        """Hold off idle sleep until this process exits (macOS only)."""
        if self._platform != "darwin":
            return False
        if self._awake is not None and self._awake.poll() is None:
            return True
        try:
            self._awake = self._popen(["caffeinate", "-i", "-w", str(os.getpid())],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
        except OSError:
            return False
        return True

    def _watch(self) -> None:
        while not self.supervisor.stopping:
            try:
                self.supervisor.step()
                self.check_port()
            except Exception as e:  # a bad step must not end supervision
                print(f"qlc-supervisor error: {type(e).__name__}: {e}")
            self._sleep(STEP_INTERVAL_S)

    def check_port(self) -> None:
        """Once per start, when the port answers: make sure our QLC+ is the
        one answering. If another process is, move to a free port and start
        QLC+ again there."""
        if not self._reload_lock.acquire(blocking=False):
            return              # a load is running; look next time
        try:
            starts, pid = self.supervisor.starts, self.supervisor.pid
            if pid is None or self._port_checked == starts or not self._answers(self.qlc_port):
                return
            # Still answering after "not ours": not just our QLC+ going away.
            if self._listens(pid, self.qlc_port) is False and self._answers(self.qlc_port):
                print(f"qlc: another process answers on port {self.qlc_port}; moving QLC+")
                self._move_port()
                self.supervisor.restart()
                return
            self._port_checked = starts
        finally:
            self._reload_lock.release()

    def _move_port(self) -> None:
        self.qlc_port = free_port()
        self._on_event("port_moved")

    def _child_env(self) -> dict:
        return {**os.environ, "HOME": str(self.qlc_home)}

    def _argv(self) -> list:
        if not self.binary:
            raise FileNotFoundError("QLC+ not found; set QLC_BIN to its executable")
        if self._answers(self.qlc_port):        # QLC+ would start with no web server
            print(f"qlc: port {self.qlc_port} is taken; using another")
            self._move_port()
        self._write_password_file()
        self.qlc_home.mkdir(parents=True, exist_ok=True)
        sync_fixtures(self.fixture_dir, self.qlc_fixture_dir)
        argv = [self.binary, "--nogui", "--nowm", "--web", "--web-bind", "127.0.0.1",
                "--web-port", str(self.qlc_port), "--web-auth", "--web-auth-file", str(self.passwd_file)]
        if self.opens_preview_copy:
            argv += ["--open", str(self._write_preview_copy())]
        elif self.workspace.exists():
            argv += ["--open", str(self.workspace)]
        return argv

    def _write_preview_copy(self) -> Path:
        try:
            data = self.workspace.read_bytes()
        except OSError:
            data = None     # still open a copy, or QLC+ keeps its last patch
        path = self.run_dir / "preview.qxw"
        path.write_bytes(preview_copy(data))
        return path

    def _write_password_file(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.passwd_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            os.chmod(self.passwd_file, 0o600)   # an existing file keeps its old mode
            fh.write(password_file_line(*self.qlc_auth, secrets.token_hex(8)))

    # ── Host interface ──

    def restart_qlc(self) -> dict:
        """Load the workspace into the running QLC+; start it again if that
        isn't possible, if it stops listening after the load, or if the custom
        fixtures changed (QLC+ reads them only on start). A "reloaded" result
        means the process stayed up. One call runs at a time."""
        with self._reload_lock:
            if sync_fixtures(self.fixture_dir, self.qlc_fixture_dir):
                print("qlc: custom fixtures changed; restarting QLC+ to load them")
                return self._respawn()
            if self.supervisor.alive():
                try:
                    self._load_project()
                except Exception as e:
                    print(f"qlc: loading the workspace failed ({type(e).__name__}: {e}); restarting QLC+")
                else:
                    if self._answers_within(LISTEN_AFTER_LOAD_S):
                        self.reloads += 1
                        return {"success": True, "output": "workspace reloaded", "error": "", "reloaded": True}
                    print("qlc: QLC+ stopped listening after the load; restarting it")
            return self._respawn()

    def _answers_within(self, seconds: float) -> bool:
        end = self._clock() + seconds
        while True:
            if self._answers(self.qlc_port):
                return True
            if self._clock() >= end:
                return False
            self._sleep(0.1)

    def recover_qlc(self) -> dict:
        self.recoveries += 1
        return self._respawn()

    def respawn_qlc(self) -> dict:
        return self._respawn()

    def _respawn(self) -> dict:
        if self.supervisor.restart():
            return {"success": True, "output": "QLC+ restarted", "error": ""}
        return {"success": False, "output": "", "error": self.supervisor.error or "the server is stopping"}

    def _load_project(self) -> None:
        data = self.workspace.read_bytes()
        ET.fromstring(data)      # QLC+ would drop its project for a broken one
        if self.opens_preview_copy:
            data = preview_copy(data)
        if not data.endswith(b"\n"):
            data += b"\n"        # QLC+ cuts the upload at the last blank line
        response = self._post(f"http://127.0.0.1:{self.qlc_port}/loadProject",
                              files={"file": (self.workspace.name, data, "application/xml")},
                              auth=self.qlc_auth, timeout=LOAD_TIMEOUT_S)
        response.raise_for_status()

    def qlc_status(self) -> tuple[bool, str]:
        state = self.supervisor.state
        if state == RUNNING:
            return True, "running"
        if state == WAITING:
            return False, "restarting"
        if state == FAILED:
            return False, "QLC+ keeps stopping" if self.supervisor.crashes else (self.supervisor.error or "failed")
        return False, "stopped"

    def qlc_active(self) -> bool:
        return self.supervisor.alive()

    def qlc_started_at(self) -> str:
        # A reload resets the output like a restart does, so it counts too.
        return f"{self.supervisor.starts}.{self.reloads}" if self.supervisor.starts else ""

    def qlc_process(self) -> dict:
        return {"state": self.supervisor.state, "error": self.supervisor.error,
                "restarts": self.supervisor.crashes + self.recoveries}

    def read_log(self, source: str, lines: int) -> dict:
        try:
            return {"success": True, "output": tail_lines(Path(self.log_sources[source]), lines), "error": ""}
        except OSError as e:
            return {"success": False, "output": "", "error": f"cannot read the log: {e.strerror or e}"}

    def boot_age_s(self) -> float:
        # QLC+ starts (dark) with the server, so server start is our "boot".
        return self._clock() - self._born

    def dmx_tty_devices(self) -> list:
        return [path for pattern in ("/dev/cu.usbserial-*", "/dev/ttyUSB*", "/dev/ttyACM*")
                for path in glob.glob(pattern)]
