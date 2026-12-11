"""Run QLC+ as a child process, where there's no systemd to do it.

:class:`QlcSupervisor` starts the process, restarts it when it exits (with a
growing delay, giving up after too many in a row), stops it with the server,
and on start stops a QLC+ left behind by a server that crashed (pid file plus
a check that the process really is ours). Wedge detection stays in
qlc_watchdog.py, which calls :meth:`QlcSupervisor.restart`.

Something has to call :meth:`QlcSupervisor.step` a couple of times a second.
Everything runs on the web server's side (green threads under eventlet),
never on the QLC+ asyncio thread. :meth:`QlcSupervisor.stop` takes no lock,
so a signal handler may call it.

No Flask, eventlet or app.py import; the process functions are injectable.
"""
import contextlib
import json
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

BACKOFF_S = (1.0, 2.0, 5.0, 10.0)   # delay before the 1st, 2nd, … restart
MAX_RESTARTS = 5                    # within WINDOW_S, then give up
WINDOW_S = 300.0
STOP_GRACE_S = 3.0                  # SIGTERM, then SIGKILL
LOG_ROTATE_BYTES = 5 * 1024 * 1024

STOPPED, RUNNING, WAITING, FAILED = "stopped", "running", "waiting", "failed"


def restart_delay(recent_restarts: int) -> float | None:
    """Seconds to wait before restarting, given the restarts already made in
    the window. None means stop trying."""
    if recent_restarts >= MAX_RESTARTS:
        return None
    return BACKOFF_S[min(recent_restarts, len(BACKOFF_S) - 1)]


def process_command(pid: int) -> str | None:
    """The command line of a running process; None when there is none."""
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            return " ".join(psutil.Process(pid).cmdline())
        except Exception:
            return None
    try:
        out = subprocess.run(["ps", "-ww", "-p", str(int(pid)), "-o", "command="],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def rotate_log(path: Path, limit: int = LOG_ROTATE_BYTES) -> None:
    """Keep one old copy of a log that has grown past *limit*."""
    with contextlib.suppress(OSError):
        if path.stat().st_size > limit:
            os.replace(path, path.with_name(path.name + ".1"))


class QlcSupervisor:
    """Owns one QLC+ child.

    *argv* builds the command line afresh for every start, and *env*, when
    given, its environment. *identity* lists strings that all appear in the
    command line of a QLC+ we started (the binary and something only this
    install passes), so stale cleanup never stops someone else's.
    """

    def __init__(self, argv: Callable[[], list], *, pid_file: Path, log_file: Path,
                 identity: Sequence[str], on_event: Callable[[str], None] = lambda kind: None,
                 env: Callable[[], Mapping] | None = None, popen=subprocess.Popen, clock=time.monotonic, sleep=time.sleep,
                 stop_sleep=None, kill=os.kill, command_of=process_command):
        self._argv = argv
        self._env = env
        self._pid_file = Path(pid_file)
        self.log_file = Path(log_file)
        self._identity = tuple(identity)
        self._on_event = on_event
        self._popen = popen
        self._clock = clock
        self._sleep = sleep
        self._stop_sleep = stop_sleep or sleep
        self._kill = kill
        self._command_of = command_of
        self._lock = threading.Lock()
        self._proc = None
        self._restart_at = 0.0
        self._recent: list = []     # times of automatic restarts
        self.state = STOPPED
        self.stopping = False
        self.starts = 0             # processes started
        self.crashes = 0            # exits we didn't ask for
        self.error: str | None = None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self.state == RUNNING and self._proc else None

    def alive(self) -> bool:
        return self.state == RUNNING and self._proc is not None and self._proc.poll() is None

    # ── Lifecycle ──

    def start(self) -> bool:
        with self._lock:
            self.stopping = False
            self.stop_stale()
            return self._spawn()

    def step(self) -> None:
        """Notice an exit, and start the next one when its delay is over."""
        with self._lock:
            if self.stopping:
                return
            if self.state == RUNNING and self._proc.poll() is not None:
                self._exited()
            elif self.state == WAITING and self._clock() >= self._restart_at:
                if self._spawn():
                    self._on_event("restarted")

    def restart(self) -> bool:
        """Kill and start again now: asked for, or because QLC+ is wedged.
        Also the way back after giving up."""
        with self._lock:
            if self.stopping:
                return False
            self._terminate(self._proc, self._sleep)
            self._recent.clear()
            return self._spawn()

    def stop(self) -> None:
        """Stop QLC+ for good. Safe to call twice, and from a signal handler."""
        self.stopping = True
        self._terminate(self._proc, self._stop_sleep)
        self.state = STOPPED
        self._remove_pid_file()

    def stop_stale(self) -> bool:
        """Stop a QLC+ that an earlier run left behind. True if one was."""
        try:
            pid = int(json.loads(self._pid_file.read_text())["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            return False
        stopped = False
        if pid > 1 and self._is_ours(pid):
            with contextlib.suppress(OSError):
                self._kill(pid, signal.SIGTERM)
            if not self._gone(pid, STOP_GRACE_S):
                with contextlib.suppress(OSError):
                    self._kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
                self._gone(pid, STOP_GRACE_S)
            stopped = True
            self._on_event("stale_stopped")
        self._remove_pid_file()
        return stopped

    # ── Internals ──

    def _is_ours(self, pid: int) -> bool:
        command = self._command_of(pid)
        return bool(command) and all(part in command for part in self._identity)

    def _gone(self, pid: int, timeout: float) -> bool:
        # An exited process has no command line (a zombie reads as "<defunct>").
        for _ in range(int(timeout / 0.1)):
            if not self._is_ours(pid):
                return True
            self._sleep(0.1)
        return not self._is_ours(pid)

    def _spawn(self) -> bool:
        try:
            argv = self._argv()
            extra = {"env": dict(self._env())} if self._env is not None else {}
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            rotate_log(self.log_file)
            with open(self.log_file, "ab") as out:
                proc = self._popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **extra)
        except (OSError, ValueError) as e:
            self._proc = None
            self.state = FAILED
            self.error = str(e)
            self._on_event("start_failed")
            return False
        self._proc = proc
        if self.stopping:                    # stop() ran while we were starting
            self._terminate(proc, self._stop_sleep)
            return False
        self.starts += 1
        self.state = RUNNING
        self.error = None
        try:
            self._pid_file.parent.mkdir(parents=True, exist_ok=True)
            self._pid_file.write_text(json.dumps({"pid": proc.pid}))
        except OSError as e:
            self.error = f"pid file not written: {e}"
        return True

    def _exited(self) -> None:
        code = self._proc.poll()
        now = self._clock()
        self.crashes += 1
        self._remove_pid_file()
        self._recent = [t for t in self._recent if now - t < WINDOW_S]
        delay = restart_delay(len(self._recent))
        self.error = f"QLC+ exited with code {code}"
        if delay is None:
            self.state = FAILED
            self._on_event("gave_up")
            return
        self._recent.append(now)
        self._restart_at = now + delay
        self.state = WAITING
        self._on_event("exited")

    def _terminate(self, proc, sleep) -> None:
        if proc is None or proc.poll() is not None:
            return
        for signal_it in (proc.terminate, proc.kill):
            with contextlib.suppress(OSError):
                signal_it()
            for _ in range(int(STOP_GRACE_S / 0.1)):
                if proc.poll() is not None:
                    return
                sleep(0.1)

    def _remove_pid_file(self) -> None:
        with contextlib.suppress(OSError):
            self._pid_file.unlink()
