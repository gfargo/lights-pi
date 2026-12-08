"""qlc_process.py: restarting, giving up, stopping and cleaning up, with a
fake process and a fake clock."""
import json
import os
import signal

import pytest
import qlc_process
from qlc_process import FAILED, RUNNING, STOPPED, WAITING, QlcSupervisor, restart_delay


class FakeProc:
    def __init__(self, pid, stubborn=False):
        self.pid = pid
        self.code = None
        self.stubborn = stubborn
        self.signals = []

    def poll(self):
        return self.code

    def terminate(self):
        self.signals.append("term")
        if not self.stubborn:
            self.code = -15

    def kill(self):
        self.signals.append("kill")
        self.code = -9


class Rig:
    """A supervisor over fake processes and a clock that only sleep() moves."""

    def __init__(self, folder, **kwargs):
        self.now = 0.0
        self.procs = []
        self.events = []
        self.stubborn = False
        self.pid_file = folder / "qlc.pid"
        self.supervisor = QlcSupervisor(
            lambda: ["/app/qlcplus", "--web-auth-file", "/data/passwd"],
            pid_file=self.pid_file, log_file=folder / "logs" / "qlcplus.log",
            identity=("/app/qlcplus", "/data/passwd"), on_event=self.events.append,
            popen=self.popen, clock=lambda: self.now, sleep=self.sleep, **kwargs)

    def popen(self, argv, **kwargs):
        self.procs.append(FakeProc(100 + len(self.procs), self.stubborn))
        return self.procs[-1]

    def sleep(self, seconds):
        self.now += seconds

    def crash(self):
        self.procs[-1].code = 1
        self.supervisor.step()

    def wait(self, seconds):
        self.now += seconds
        self.supervisor.step()


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_restart_delays_then_gives_up():
    assert [restart_delay(n) for n in range(6)] == [1.0, 2.0, 5.0, 10.0, 10.0, None]


def test_start_records_the_pid(rig):
    assert rig.supervisor.start() is True
    assert rig.supervisor.state == RUNNING and rig.supervisor.alive()
    assert json.loads(rig.pid_file.read_text()) == {"pid": 100}


def test_an_exit_is_restarted_after_a_delay(rig):
    rig.supervisor.start()
    rig.crash()
    assert rig.supervisor.state == WAITING and not rig.pid_file.exists()
    rig.wait(0.5)
    assert len(rig.procs) == 1
    rig.wait(0.5)
    assert rig.supervisor.state == RUNNING and len(rig.procs) == 2
    assert rig.events == ["exited", "restarted"]
    assert (rig.supervisor.starts, rig.supervisor.crashes) == (2, 1)


def test_five_restarts_in_five_minutes_then_no_more(rig):
    rig.supervisor.start()
    for delay in (1, 2, 5, 10, 10):
        rig.crash()
        rig.wait(delay)
    rig.crash()
    assert rig.supervisor.state == FAILED and rig.events[-1] == "gave_up"
    assert "exited with code 1" in rig.supervisor.error
    rig.wait(3600)
    assert len(rig.procs) == 6


def test_exits_far_apart_are_never_given_up_on(rig):
    rig.supervisor.start()
    for _ in range(20):
        rig.wait(qlc_process.WINDOW_S)
        rig.crash()
        rig.wait(1)      # always the first delay again
        assert rig.supervisor.state == RUNNING


def test_restart_kills_and_starts_now_and_revives_a_failed_one(rig):
    rig.supervisor.start()
    assert rig.supervisor.restart() is True
    assert rig.procs[0].signals == ["term"] and rig.supervisor.pid == 101
    for delay in (1, 2, 5, 10, 10):
        rig.crash()
        rig.wait(delay)
    rig.crash()
    assert rig.supervisor.restart() is True and rig.supervisor.state == RUNNING
    rig.crash()          # the count started again
    assert rig.supervisor.state == WAITING


def test_stop_terminates_and_stays_stopped(rig):
    rig.supervisor.start()
    rig.supervisor.stop()
    rig.supervisor.stop()
    assert rig.procs[0].signals == ["term"]
    assert rig.supervisor.state == STOPPED and not rig.pid_file.exists()
    rig.wait(60)
    assert len(rig.procs) == 1 and rig.supervisor.restart() is False


def test_stop_kills_a_process_that_ignores_term_after_three_seconds(rig):
    rig.stubborn = True
    rig.supervisor.start()
    rig.supervisor.stop()
    assert rig.procs[0].signals == ["term", "kill"]
    assert 2.9 <= rig.now <= 3.2


def test_stop_while_starting_leaves_nothing_behind(tmp_path):
    rig = Rig(tmp_path)
    real = rig.popen

    def popen(argv, **kwargs):
        proc = real(argv, **kwargs)
        rig.supervisor.stop()        # a signal arrives mid-start
        return proc

    rig.supervisor._popen = popen
    assert rig.supervisor.start() is False
    assert rig.procs[0].code is not None and not rig.pid_file.exists()


def test_a_binary_that_cannot_start(tmp_path):
    rig = Rig(tmp_path)

    def popen(argv, **kwargs):
        raise FileNotFoundError("no such file: qlcplus")

    rig.supervisor._popen = popen
    assert rig.supervisor.start() is False
    assert rig.supervisor.state == FAILED and "qlcplus" in rig.supervisor.error
    assert rig.events == ["start_failed"]


@pytest.mark.parametrize("stubborn,expected", [
    (False, [signal.SIGTERM]),
    (True, [signal.SIGTERM, signal.SIGKILL]),
])
def test_stale_qlc_of_ours_is_stopped_first(tmp_path, stubborn, expected):
    alive = {555: "/app/qlcplus --web --web-auth-file /data/passwd"}
    sent = []

    def kill(pid, sig):
        sent.append(sig)
        if not stubborn or sig == signal.SIGKILL:
            alive.pop(pid, None)

    rig = Rig(tmp_path, kill=kill, command_of=alive.get)
    rig.pid_file.write_text(json.dumps({"pid": 555}))
    rig.supervisor.start()
    assert sent == expected
    assert rig.events == ["stale_stopped"] and rig.supervisor.state == RUNNING


@pytest.mark.parametrize("command", [
    None,                                                     # gone
    "/usr/bin/some-other-program",                            # the pid was reused
    "/app/qlcplus --web --web-auth-file /elsewhere/passwd",   # another install's
    "/Applications/QLC+.app/Contents/MacOS/qlcplus",          # the user's own
])
def test_other_processes_are_left_alone(tmp_path, command):
    sent = []
    rig = Rig(tmp_path, kill=lambda *a: sent.append(a), command_of=lambda pid: command)
    rig.pid_file.write_text(json.dumps({"pid": 555}))
    assert rig.supervisor.stop_stale() is False
    assert sent == [] and not rig.pid_file.exists()


@pytest.mark.parametrize("content", ["", "{", "[]", '{"pid": "x"}', '{"pid": 1}', '{"pid": -1}'])
def test_a_bad_pid_file_signals_nothing(tmp_path, content):
    sent = []
    rig = Rig(tmp_path, kill=lambda *a: sent.append(a),
              command_of=lambda pid: "/app/qlcplus /data/passwd")
    rig.pid_file.write_text(content)
    assert rig.supervisor.stop_stale() is False and sent == []


def test_process_command_reads_a_live_process():
    assert "python" in qlc_process.process_command(os.getpid()).lower()
    assert qlc_process.process_command(2 ** 22 + 12345) is None


def test_a_big_log_is_set_aside(tmp_path):
    log = tmp_path / "qlcplus.log"
    log.write_bytes(b"x" * 20)
    qlc_process.rotate_log(log, limit=100)
    assert log.exists()
    qlc_process.rotate_log(log, limit=10)
    assert not log.exists() and (tmp_path / "qlcplus.log.1").read_bytes() == b"x" * 20
    qlc_process.rotate_log(tmp_path / "missing.log")
