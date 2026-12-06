"""Grand master: QLC+'s own output master, driven over its WebSocket.

QLC+ 4.14 takes ``GM_VALUE|<0-255>`` from any web client and broadcasts
``GM_VALUE|<value>|<display>`` back to every client when it changes. In its
default "Intensity" channel mode the master scales every channel in the
Intensity group, which covers dimmers *and* red/green/blue/amber/white
channels. So a fixture with only RGB dims through its colour channels, and
one with a dimmer and RGB has both scaled. Stored scene, palette and cue
values never change; the master is applied on output.

Left alone, that scales a fixture with a dimmer twice (dimmer x colour, so
50% on the fader is 25% light) and a colour-only fixture once. To make every
fixture drop by the same amount, the colour channels of fixtures that have a
dimmer are forced to LTP in the workspace (<ForcedLTP> on the <Fixture>):
QLC+ only applies the master to Intensity channels it treats as HTP, so
those fixtures dim through their dimmer alone, and colour-only fixtures dim
through their colour. QLC+ reads the list when it loads the workspace.

Pure helpers only (no I/O) so they can be unit tested.
"""

FULL = 255


def clamp(value) -> int:
    """0-255 int from anything number-like; raises ValueError otherwise."""
    if isinstance(value, bool):
        raise ValueError("not a number")
    n = float(value)
    if n != n:  # NaN
        raise ValueError("not a number")
    return max(0, min(FULL, int(round(n))))


def level_from_body(body) -> tuple[int | None, str | None]:
    """The 0-255 level a POST asks for: {"value": 0-255} or {"percent": 0-100}.
    Returns (level, None) or (None, error)."""
    if not isinstance(body, dict):
        return None, "send a JSON object with value (0-255) or percent (0-100)"
    try:
        if body.get("value") is not None:
            return clamp(body["value"]), None
        if body.get("percent") is not None:
            pct = float(body["percent"])
            if pct != pct:
                raise ValueError
            return clamp(max(0.0, min(100.0, pct)) * FULL / 100.0), None
    except (TypeError, ValueError):
        return None, "value must be 0-255 and percent 0-100"
    return None, "send value (0-255) or percent (0-100)"


def percent(level: int) -> int:
    """Whole percent for display."""
    return int(round(clamp(level) * 100 / FULL))


def command(level: int) -> str:
    """The QLC+ WebSocket command that sets the master."""
    return f"GM_VALUE|{clamp(level)}"


def parse_push(msg) -> int | None:
    """The level from a QLC+ ``GM_VALUE|<value>|<display>`` broadcast, else None."""
    if not isinstance(msg, str) or not msg.startswith("GM_VALUE|"):
        return None
    parts = msg.split("|")
    try:
        return clamp(int(parts[1]))
    except (IndexError, ValueError):
        return None


def stored_level(data) -> int:
    """Level from the persisted JSON ({"value": n}); full when missing or bad."""
    if isinstance(data, dict):
        try:
            return clamp(data.get("value", FULL))
        except (TypeError, ValueError):
            pass
    return FULL


# Channel roles the master reaches on a fixture with no dimmer.
COLOUR_ROLES = ("red", "green", "blue", "white", "warm", "cool", "amber", "uv")


def even_ltp_offsets(channel_info) -> list[int]:
    """Channel offsets to force LTP so the master scales this fixture once:
    its colour channels when it has a dimmer, else none."""
    info = list(channel_info or [])
    if not any(ci.get("role") == "dimmer" for ci in info):
        return []
    return sorted({int(ci["offset"]) for ci in info if ci.get("role") in COLOUR_ROLES})


def merged_forced_ltp(existing: str | None, offsets) -> str | None:
    """The <ForcedLTP> text with *offsets* added to what's there, or None
    when nothing needs adding. Keeps the user's own entries."""
    have = set()
    for part in (existing or "").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            have.add(int(part))
    want = have | {int(o) for o in offsets}
    if want == have:
        return None
    return ",".join(str(o) for o in sorted(want))
