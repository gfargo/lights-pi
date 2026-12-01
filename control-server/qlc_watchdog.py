"""Watch for QLC+'s web server wedging (see docs/CONTROL_SERVER_ARCHITECTURE.md).

QLC+ can stop accepting new connections on its web port while DMX output
and an already-open WebSocket carry on. Nothing looks wrong until the
control server reconnects (a deploy or a crash), and then it can't. Only a
QLC+ restart clears it, and that blinks the lights while the last look is
put back.

QLC+ seems to break after a few dozen connections, so the watchdog never
opens any while the control server's own link is up: an HTTP probe every
30 s wedged it within ~15 minutes (#187). Every PROBE_INTERVAL_S app.py
checks its link and, only when the link is down, tries to reconnect it.
Repeated failures with the service running count as a wedge, and QLC+ is
restarted automatically (the lights can't be controlled anyway, so a restart
can only help).

Pure: app.py does the checking and the restarting.
"""

PROBE_INTERVAL_S = 30
FAILS_BEFORE_WEDGED = 3          # about a minute and a half without a link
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
