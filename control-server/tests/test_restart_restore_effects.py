"""The QLC+ restart restore with effects or audio react running:
_restart_restore_values ignores the channels they own, and
_restore_after_qlc_restart writes the look for the rest and asks their
runners to resend."""
import app as app_module
from app import _restart_restore_values

# SW Angel Glow, roughly: a color_cycle owns the RGB of two fixtures (4-6,
# 11-13); the dimmers (1, 8) and the Pro W (20) sit outside it.
SAVED = {1: 255, 4: 200, 5: 40, 6: 90, 8: 180, 11: 200, 12: 40, 13: 90, 20: 120}
OWNED = {4, 5, 6, 11, 12, 13}
AFTER_RESTART = {ch: 0 for ch in range(1, 25)} | {4: 210, 5: 35, 6: 95, 11: 210, 12: 35, 13: 95}


def test_effect_channels_dont_count_as_lit_output():
    values = _restart_restore_values(AFTER_RESTART, SAVED, OWNED)
    assert values == [(1, 255), (8, 180), (20, 120)]


def test_effect_channels_are_not_written():
    values = _restart_restore_values(AFTER_RESTART, SAVED, OWNED)
    assert not {ch for ch, _ in values} & OWNED


def test_lit_channel_outside_the_effects_leaves_it_alone():
    current = AFTER_RESTART | {8: 180}
    assert _restart_restore_values(current, SAVED, OWNED) is None


def test_no_effects_behaves_like_before():
    dark = {ch: 0 for ch in range(1, 25)}
    assert _restart_restore_values(dark, SAVED, set()) == sorted(SAVED.items())
    assert _restart_restore_values(AFTER_RESTART, SAVED, set()) is None


def test_empty_fetch_and_dark_saved_look_restore_nothing():
    assert _restart_restore_values({}, SAVED, OWNED) is None
    assert _restart_restore_values(AFTER_RESTART, {1: 0, 8: 0}, OWNED) is None


def test_restore_writes_the_look_around_running_effects(monkeypatch):
    applied = []
    monkeypatch.setattr(app_module, "_load_last_look", lambda: dict(SAVED))
    monkeypatch.setattr(app_module, "_show_blacked_out", lambda boot: False)
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda *a: dict(AFTER_RESTART))
    monkeypatch.setattr(app_module, "set_channel_values", lambda v: applied.append(list(v)) or True)
    monkeypatch.setattr(app_module, "_fx_base", {ch: SAVED[ch] for ch in OWNED})
    monkeypatch.setattr(app_module, "_audio_react", None)
    gen = app_module._output_resend_gen
    app_module._restore_after_qlc_restart()
    assert applied == [[(1, 255), (8, 180), (20, 120)]]
    assert app_module._output_resend_gen == gen + 1   # the runners repaint their channels


def test_restore_leaves_audio_react_channels_to_it(monkeypatch):
    # Audio react flashes the Pro W (20) and drives fixture 1's dimmer; a hit
    # just after the restart lit channel 1, which mustn't read as "already on".
    applied = []
    current = {ch: 0 for ch in range(1, 25)} | {1: 255}
    monkeypatch.setattr(app_module, "_load_last_look", lambda: dict(SAVED))
    monkeypatch.setattr(app_module, "_show_blacked_out", lambda boot: False)
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda *a: dict(current))
    monkeypatch.setattr(app_module, "set_channel_values", lambda v: applied.append(list(v)) or True)
    monkeypatch.setattr(app_module, "_fx_base", {ch: SAVED[ch] for ch in OWNED})
    monkeypatch.setattr(app_module, "_audio_react", {"base": {1: 255, 20: 120}})
    gen = app_module._output_resend_gen
    app_module._restore_after_qlc_restart()
    assert applied == [[(8, 180)]]
    assert app_module._output_resend_gen == gen + 1


def test_effect_base_look_covers_effects_and_audio_react(monkeypatch):
    monkeypatch.setattr(app_module, "_fx_base", {4: 200, 5: 40})
    monkeypatch.setattr(app_module, "_audio_react", {"base": {20: 120}})
    assert app_module._effect_base_look() == {4: 200, 5: 40, 20: 120}
    assert app_module._effect_owned_channels() == {4, 5, 20}
    monkeypatch.setattr(app_module, "_audio_react", None)
    monkeypatch.setattr(app_module, "_fx_base", {})
    assert app_module._effect_base_look() == {}
