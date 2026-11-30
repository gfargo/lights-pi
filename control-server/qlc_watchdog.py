"""Watch for QLC+'s web server wedging (see docs/CONTROL_SERVER_ARCHITECTURE.md).

After days of uptime QLC+ can stop accepting new connections on its web
port while DMX output and an already-open WebSocket carry on. Nothing looks
wrong until the control server reconnects (a deploy or a crash), and then
it can't. Only a QLC+ restart clears it, and that blinks the lights while
the last look is put back.

So: probe the port every PROBE_INTERVAL_S. A wedge is reported (pre-show
check, an event) as soon as it's seen. QLC+ is restarted automatically only
when the control server has lost its own link too, because then the lights
can't be controlled anyway and a restart can only help. While the link
still works, a restart is the operator's call.

Pure: app.py does the probing and the restarting.
"""

PROBE_INTERVAL_S = 30
FAILS_BEFORE_WEDGED = 3          # about a minute and a half of no answer
RESTART_COOLDOWN_S = 600         # never restart QLC+ more than once in ten minutes


def new_state() -> dict:
    return {"fails": 0, "wedged": False, "since": None, "last_restart": None, "restarts": 0}


def step(state: dict, *, probe_ok: bool, service_active: bool, link_ok: bool, now: float,
         auto_restart: bool = True) -> tuple[dict, str | None]:
    """Fold one probe into *state*. Returns (new state, "restart" or None)."""
    if probe_ok or not service_active:
        # Answering, or not running at all (systemd restarts a crashed QLC+;
        # that isn't a wedge).
        return {**state, "fails": 0, "wedged": False, "since": None}, None
    fails = state["fails"] + 1
    wedged = fails >= FAILS_BEFORE_WEDGED
    out = {**state, "fails": fails, "wedged": wedged,
           "since": state["since"] if state["wedged"] else (now if wedged else None)}
    cooled = out["last_restart"] is None or now - out["last_restart"] >= RESTART_COOLDOWN_S
    if wedged and not link_ok and auto_restart and cooled:
        out.update(fails=0, last_restart=now, restarts=out["restarts"] + 1)
        return out, "restart"
    return out, None
