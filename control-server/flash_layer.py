"""Momentary flash: hold channels at a level until released, on top of
whatever else is running.

A flash button (a busking pad, a MIDI pad, a TouchOSC button) holds a group
at full while the finger is down. Everything else keeps running underneath:
scenes, palettes, cue stack fades, effects, the flash strobe. When the
button is let go, each channel goes back to the level the rest of the
server last wanted for it, including any change made while the flash was
held.

How it stays on top: every ``CH|<channel>|<value>`` command on its way to
QLC+ passes through :meth:`FlashLayer.filter_commands`. The layer records
the value as the level *underneath*, and sends the held level instead while
a flash holds that channel. Releasing a hold sends the underneath level
back. Nothing else in the server needs to know a flash is on.

Two ways a hold can combine with what's underneath, per channel:

- **HTP** (highest takes precedence), for intensity: the channel shows the
  higher of the underneath level and every HTP hold on it. Flashing a group
  at full never dims anything.
- **LTP** (latest takes precedence), for colour and for "solo" (other
  fixtures held at 0): the most recently pressed LTP hold on the channel
  replaces the underneath level. HTP holds still go on top of that.

Pure: no I/O, no locks, no logging. app.py owns one instance and touches it
only from the QLC+ loop thread (the writes pass through it there, and
press and release run there too), so it needs no lock.
"""
from __future__ import annotations

HTP = "htp"
LTP = "ltp"

MAX_HOLDS = 64           # more buttons than anyone has fingers; past this the oldest goes
MAX_KEY_LEN = 80


def _level(value) -> int | None:
    try:
        return max(0, min(255, int(value)))
    except (TypeError, ValueError):
        return None


def parse_channel_command(command) -> tuple[int, int] | None:
    """``"CH|12|255"`` → ``(12, 255)``; anything else → None."""
    if not isinstance(command, str) or not command.startswith("CH|"):
        return None
    parts = command.split("|")
    if len(parts) != 3:
        return None
    try:
        ch, val = int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if ch <= 0:
        return None
    return ch, max(0, min(255, val))


def owner_count(holds) -> int:
    """How many different owners (connections, the API, OSC) hold the flashes
    in *holds* (a :meth:`FlashLayer.holds` list). Events carry this count
    rather than who they are."""
    return len({h.get("owner") for h in holds or ()})


class FlashLayer:
    """The holds, and the level underneath each channel they touch."""

    def __init__(self):
        # hold id -> {"id", "levels": {ch: level}, "ltp": {ch, ...}, "owner", "key", "order"}
        self._holds: dict[int, dict] = {}
        # ch -> the level the rest of the server last wrote. Kept for every
        # channel written, not only held ones, so a flash knows what to go
        # back to without asking QLC+.
        self._under: dict[int, int] = {}
        self._next_id = 1
        self._order = 0

    # -- state -----------------------------------------------------------

    @property
    def active(self) -> bool:
        return bool(self._holds)

    def holds(self) -> list[dict]:
        """The holds, oldest first, for the API."""
        return [{"id": h["id"], "owner": h["owner"], "key": h["key"],
                 "channels": len(h["levels"]), "ltp_channels": len(h["ltp"])}
                for h in sorted(self._holds.values(), key=lambda h: h["order"])]

    def held_channels(self) -> set[int]:
        out: set[int] = set()
        for h in self._holds.values():
            out.update(h["levels"])
        return out

    def known(self, ch: int) -> bool:
        """Whether the level underneath *ch* is known (it was written, or
        seeded at a press)."""
        return ch in self._under

    def under(self, ch: int) -> int:
        return self._under.get(ch, 0)

    def effective(self, ch: int) -> int:
        """What *ch* should show now: the underneath level, replaced by the
        latest LTP hold on it, then raised by any HTP hold."""
        value = self._under.get(ch, 0)
        latest = None
        htp = None
        for h in self._holds.values():
            if ch not in h["levels"]:
                continue
            level = h["levels"][ch]
            if ch in h["ltp"]:
                if latest is None or h["order"] > latest[0]:
                    latest = (h["order"], level)
            else:
                htp = level if htp is None else max(htp, level)
        if latest is not None:
            value = latest[1]
        if htp is not None:
            value = max(value, htp)
        return value

    # -- writes from the rest of the server -------------------------------

    def filter_pairs(self, pairs) -> list[tuple[int, int]]:
        """Record each (channel, value) as the level underneath and return
        what to send: the value itself, or the held level for a held
        channel. Invalid pairs are dropped."""
        out = []
        holding = bool(self._holds)
        for ch, val in pairs:
            try:
                ch = int(ch)
            except (TypeError, ValueError):
                continue
            val = _level(val)
            if val is None or ch <= 0:
                continue
            self._under[ch] = val
            out.append((ch, self.effective(ch) if holding else val))
        return out

    def filter_commands(self, commands) -> list:
        """The same for raw QLC+ commands: ``CH|…`` commands are recorded
        and rewritten while held; every other command passes unchanged."""
        holding = bool(self._holds)
        out = []
        for cmd in commands:
            parsed = parse_channel_command(cmd)
            if parsed is None:
                out.append(cmd)
                continue
            ch, val = parsed
            self._under[ch] = val
            if holding:
                cmd = f"CH|{ch}|{self.effective(ch)}"
            out.append(cmd)
        return out

    # -- press and release -------------------------------------------------

    def press(self, levels, *, ltp=(), owner=None, key=None, current=None) -> tuple[int, dict]:
        """Start a hold. *levels* is ``{channel: level}``; channels in *ltp*
        replace what's underneath, the rest are HTP. *owner* (a connection,
        "osc", "midi") and *key* (which button) identify the hold: pressing
        the same owner and key again replaces the old hold rather than
        stacking. *current* gives the level now for channels this layer has
        never seen written, so a release knows what to go back to.

        Returns ``(hold id, {channel: level to send now})``."""
        clean: dict[int, int] = {}
        for ch, val in (levels or {}).items():
            try:
                ch = int(ch)
            except (TypeError, ValueError):
                continue
            val = _level(val)
            if ch > 0 and val is not None:
                clean[ch] = val
        ltp_set = {int(ch) for ch in ltp if int(ch) in clean}
        key = None if key is None else str(key)[:MAX_KEY_LEN]
        for ch in clean:
            if ch not in self._under:
                seeded = _level((current or {}).get(ch, 0))
                self._under[ch] = 0 if seeded is None else seeded

        touched: set[int] = set(clean)
        if key is not None:
            for old in [h for h in self._holds.values() if h["owner"] == owner and h["key"] == key]:
                touched.update(old["levels"])
                del self._holds[old["id"]]
        while len(self._holds) >= MAX_HOLDS:
            oldest = min(self._holds.values(), key=lambda h: h["order"])
            touched.update(oldest["levels"])
            del self._holds[oldest["id"]]

        hold_id = self._next_id
        self._next_id += 1
        self._order += 1
        self._holds[hold_id] = {"id": hold_id, "levels": clean, "ltp": ltp_set,
                                "owner": owner, "key": key, "order": self._order}
        return hold_id, {ch: self.effective(ch) for ch in sorted(touched)}

    def _remove(self, holds) -> dict:
        touched: set[int] = set()
        for h in holds:
            if self._holds.pop(h["id"], None) is not None:
                touched.update(h["levels"])
        return {ch: self.effective(ch) for ch in sorted(touched)}

    def release(self, hold_id) -> dict:
        """End one hold. Returns ``{channel: level to send now}`` for the
        channels it held: the underneath level, or what other holds still
        on them want. Unknown ids return {}."""
        try:
            h = self._holds.get(int(hold_id))
        except (TypeError, ValueError):
            return {}
        return self._remove([h] if h else [])

    def release_where(self, *, owner=None, key=None) -> dict:
        """End every hold with this owner (and this key, when given)."""
        key = None if key is None else str(key)[:MAX_KEY_LEN]
        return self._remove([h for h in list(self._holds.values())
                             if h["owner"] == owner and (key is None or h["key"] == key)])

    def release_all(self) -> dict:
        return self._remove(list(self._holds.values()))

    def drop_all(self) -> int:
        """End every hold without restoring anything (a blackout writes the
        levels itself). Returns how many there were."""
        n = len(self._holds)
        self._holds.clear()
        return n
