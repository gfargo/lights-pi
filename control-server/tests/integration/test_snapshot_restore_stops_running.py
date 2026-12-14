"""Restoring a snapshot stops what the old show had running, and a restore
that fails part-way names the copy saved just before it (#476)."""
# The fixture is borrowed from the effect tools' tests.
# ruff: noqa: F811
import pytest

from tests.integration.test_mcp_effects import mcp  # noqa: F401


@pytest.fixture
def show(mcp, monkeypatch):
    m, app_module = mcp
    monkeypatch.setattr(app_module, "_audio_react", None)
    monkeypatch.setattr(app_module, "_audio_react_task", None)
    monkeypatch.setattr(app_module, "_tap_runners", {})
    monkeypatch.setattr(app_module, "_active_audio_chases", {})
    saved = m.save_show_snapshot("before the effect")
    assert saved["success"], saved
    return m, app_module, saved["snapshot"]["file"]


def test_a_running_effect_is_stopped(show):
    m, app_module, file = show
    made = m.create_effect("Audit wave", type="color_cycle", fixtures=[2], colors=["#00f", "#0f0"])
    assert made["success"], made
    assert m.start_effect("Audit wave")["success"] and len(app_module._fx_running) == 1

    restored = m.restore_show_snapshot(file, confirm=True)
    assert restored["success"], restored
    assert restored["stopped"]["effects"] == ["Audit wave"]
    listing = m.list_effects()
    assert listing["effects"] == [] and listing["running"] == []
    assert app_module._fx_running == {} and app_module._fx_base == {}


def test_audio_react_and_tempo_chases_are_stopped(show):
    m, app_module, file = show

    class _Task:
        cancelled = False

        def cancel(self):
            self.cancelled = True

    react, tap, chase = _Task(), _Task(), _Task()
    app_module._audio_react = {"base": {1: 200}}
    app_module._audio_react_task = react
    app_module._tap_runners["7"] = {"running": True, "task": tap}
    app_module._active_audio_chases["9"] = {"task": chase}
    sent = []
    app_module.set_channel_values, real = (lambda values: sent.append(values)), app_module.set_channel_values
    try:
        restored = m.restore_show_snapshot(file, confirm=True)
    finally:
        app_module.set_channel_values = real
    assert restored["success"], restored
    assert restored["stopped"] == {"cue_lists": 0, "effects": [], "audio_react": True, "tempo_chases": 2}
    assert react.cancelled and tap.cancelled and chase.cancelled
    assert app_module._audio_react is None and app_module._tap_runners == {}
    assert sent == []                     # the old show's levels are not written back


def test_with_nothing_running_the_reply_says_so(show):
    m, _app, file = show
    assert m.restore_show_snapshot(file, confirm=True)["stopped"] == {
        "cue_lists": 0, "effects": [], "audio_react": False, "tempo_chases": 0}


def test_a_restore_that_fails_part_way_names_the_saved_copy(show, monkeypatch):
    m, app_module, file = show
    real, calls = app_module._write_file_atomic, []

    def failing(path, data):
        calls.append(path)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(app_module, "_write_file_atomic", failing)
    failed = m.restore_show_snapshot(file, confirm=True)
    assert failed["success"] is False and failed["status_code"] == 500
    assert failed["before"]["name"].startswith("Before restoring")
    assert failed["before"]["name"] in failed["error"] and "part-way" in failed["error"]
