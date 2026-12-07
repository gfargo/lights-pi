"""_WriteFailures: a frame loop's failed QLC+ writes are logged once per
outage (plus a reminder every WRITE_FAIL_REMIND_S), not once a frame."""
from app import WRITE_FAIL_REMIND_S, _WriteFailures

DOWN = OSError("Connect call failed ('127.0.0.1', 9999)")


def test_first_failure_is_logged_in_full(capsys):
    log = _WriteFailures("effects")
    msg = log.failed(DOWN, now=100.0)
    assert msg.startswith("[effects] write failed: OSError: Connect call failed")
    assert capsys.readouterr().out.strip() == msg


def test_repeats_are_muted_until_the_reminder(capsys):
    log = _WriteFailures("effects")
    log.failed(DOWN, now=100.0)
    capsys.readouterr()
    for i in range(1, 175):   # ~7 s of frames at 25 fps
        assert log.failed(DOWN, now=100.0 + i * 0.04) is None
    assert capsys.readouterr().out == ""
    msg = log.failed(DOWN, now=100.0 + WRITE_FAIL_REMIND_S)
    assert msg == "[effects] writes still failing (176 so far): OSError"


def test_recovery_is_logged_once_and_resets(capsys):
    log = _WriteFailures("audio-react")
    assert log.ok() is None   # nothing failed: no line
    log.failed(DOWN, now=0.0)
    log.failed(DOWN, now=0.1)
    assert log.ok() == "[audio-react] writes working again after 2 failed"
    assert log.ok() is None
    # The next outage is logged in full again.
    assert log.failed(DOWN, now=1.0).startswith("[audio-react] write failed")
    assert len(capsys.readouterr().out.strip().splitlines()) == 3
