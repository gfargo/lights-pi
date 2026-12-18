"""Regression tests for the QLC+ loop bridge under a REAL eventlet monkey-patch.

test_eventlet_bridge.py deliberately never monkey-patches (it can't be undone
in-process), which is how a cross-thread green-lock bug slipped through and
froze production for three days (Nov 2026): the loop thread logged while a
request handler logged, eventlet tried to switch to a greenlet on another OS
thread, and the loop thread stayed parked on structlog's lock forever.

Each test runs tests/_eventlet_stress.py in a fresh subprocess that patches
exactly like gunicorn's eventlet worker, imports the real app (MOCK_DMX=1),
and stresses one cross-thread path.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("eventlet")

_TESTS_DIR = Path(__file__).resolve().parent
_CONTROL_SERVER_DIR = _TESTS_DIR.parent
_SCRIPT = _TESTS_DIR / "_eventlet_stress.py"


def _run(scenario: str, seconds: float = 3.0) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONWARNINGS="ignore", MOCK_DMX="1")
    return subprocess.run(
        [sys.executable, str(_SCRIPT), str(_CONTROL_SERVER_DIR), scenario, str(seconds)],
        capture_output=True, text=True, timeout=90, env=env, cwd=str(_CONTROL_SERVER_DIR),
    )


def _result_line(proc: subprocess.CompletedProcess) -> str:
    lines = [ln for ln in proc.stderr.splitlines() if ln.startswith("RESULT")]
    return lines[-1] if lines else f"(no RESULT line)\n{proc.stderr[-2000:]}"


def test_fixture_index_builds_off_the_hub():
    """The fixture library index is scanned in the thread pool, never on the hub (#438)."""
    proc = _run("fixtures")
    assert proc.returncode == 0, _result_line(proc)


@pytest.mark.parametrize("scenario", ["log", "emit", "calls", "stack", "fx", "strobe", "osc", "decode",
                                      "desktop", "events", "preview", "preshow"])
def test_loop_thread_never_wedges(scenario):
    proc = _run(scenario)
    assert proc.returncode == 0, _result_line(proc)


def test_diagnostics_summary_gathers_off_the_hub():
    """The summary's commands run in the thread pool with the unpatched
    subprocess, and the hub keeps answering while they're slow."""
    proc = _run("summary")
    assert proc.returncode == 0, _result_line(proc)


def test_support_bundle_is_built_off_the_hub():
    """Reading logs, redacting and zipping never hold the hub, and only one
    bundle is built at a time."""
    proc = _run("bundle")
    assert proc.returncode == 0, _result_line(proc)


def test_flash_limit_checks_never_hold_the_hub():
    """Simulating what a Chat tool starts runs in the thread pool, beside a
    person's writes and blackouts."""
    proc = _run("flashlimit")
    assert proc.returncode == 0, _result_line(proc)


def test_connection_messages_from_native_threads_reach_the_hub():
    """What a device's own thread reports is recorded on the hub, in order,
    while the Connections page is read and one status hangs."""
    proc = _run("connections")
    assert proc.returncode == 0, _result_line(proc)


def test_trigger_bindings_run_on_the_hub_and_keep_up():
    """Bindings set off by MIDI from rtmidi's thread run on the hub, a fader
    ends where it stopped, and a slow action can't pile up runs."""
    proc = _run("bindings")
    assert proc.returncode == 0, _result_line(proc)


def test_midi_clock_never_waits_for_the_hub():
    """Clock ticks from rtmidi's thread, while effects follow them and the
    tempo's order is changed over HTTP."""
    proc = _run("clock")
    assert proc.returncode == 0, _result_line(proc)


def test_slow_qlc_holds_nothing_else_up():
    """A cue waiting on a slow QLC+ holds up neither MIDI, OSC nor other lists (#412)."""
    proc = _run("slowqlc")
    assert proc.returncode == 0, _result_line(proc)


def test_watchdog_replaces_a_wedged_loop():
    proc = _run("wedge", seconds=1.0)
    assert proc.returncode == 0, _result_line(proc)


def test_saves_never_starve_the_hub():
    """Workspace saves fsync in the thread pool, never on the hub (#413)."""
    proc = _run("saves")
    assert proc.returncode == 0, _result_line(proc)
