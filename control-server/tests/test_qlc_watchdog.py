"""qlc_watchdog.py: when a silent QLC+ web port counts as wedged, and when
it's restarted automatically."""
import qlc_watchdog as w


def _steps(n, state=None, **kw):
    state = state or w.new_state()
    action = None
    actions = []
    for i in range(n):
        args = {"probe_ok": False, "service_active": True, "link_ok": True, "now": 100.0 + i * 30}
        args.update(kw)
        state, action = w.step(state, **args)
        actions.append(action)
    return state, actions


def test_answering_is_fine():
    state, actions = _steps(5, probe_ok=True)
    assert not state["wedged"] and state["fails"] == 0 and actions == [None] * 5


def test_wedged_after_three_misses_but_not_restarted_while_the_link_works():
    state, actions = _steps(2)
    assert not state["wedged"]
    state, actions = _steps(1, state)
    assert state["wedged"] and state["since"] is not None
    state, actions = _steps(5, state)
    assert actions == [None] * 5 and state["restarts"] == 0


def test_since_is_kept_while_wedged():
    state, _ = _steps(3)
    since = state["since"]
    state, _ = _steps(2, state, now=500.0)
    assert state["since"] == since


def test_restarts_when_the_link_is_down_too():
    state, actions = _steps(3, link_ok=False)
    assert actions == [None, None, "restart"]
    assert state["restarts"] == 1 and state["fails"] == 0


def test_cooldown_between_restarts():
    state, _ = _steps(3, link_ok=False)
    state, actions = _steps(3, state, link_ok=False, now=state["last_restart"] + 60)
    assert "restart" not in actions
    state, actions = _steps(3, state, link_ok=False, now=state["last_restart"] + w.RESTART_COOLDOWN_S)
    assert actions.count("restart") == 1 and state["restarts"] == 2


def test_auto_restart_off():
    state, actions = _steps(4, link_ok=False, auto_restart=False)
    assert state["wedged"] and "restart" not in actions


def test_stopped_service_is_not_a_wedge():
    state, actions = _steps(5, service_active=False, link_ok=False)
    assert not state["wedged"] and "restart" not in actions


def test_recovery_clears_it():
    state, _ = _steps(3)
    state, _ = w.step(state, probe_ok=True, service_active=True, link_ok=True, now=1000)
    assert not state["wedged"] and state["since"] is None
