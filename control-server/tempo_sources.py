"""Which clock sets the tempo: an ordered list of sources with fallback.

Effects on tap or audio tempo, and audio-tempo chases, used to have one clock
each. With an order set they all follow one shared beat clock instead, and
that clock follows the first source in the order that is there now. When it
drops out the next one takes over; when it comes back it takes over again.
Without an order (the default) nothing here runs, and each effect follows the
clock its own speed setting names.

A source is a ``ClockSource``: an id, a label and ``snapshot()``, which
answers what it hears now:

    {"bpm": 128.0, "beat_at": 5123.25, "confidence": 0.9}

*beat_at* is when a recent beat fell, on ``time.monotonic()``. *confidence*
is 0 to 1; at 0, or with None for an answer, the source isn't there. The
built-in sources (MIDI clock, the mic, tap tempo, a fixed BPM) and the ones
extensions add (``ctx.add_clock_source``) are the same thing to this module.

``SharedTempo.tick`` runs on the hub a few times a second. The QLC+ loop
thread only reads ``following()``, and the snapshot of the clock it returns.

Pure: no Flask, no files, no threads. Tests in tests/test_tempo_sources.py.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import effects
from beat_clock import BeatClock

# The order the page offers first: what is most likely to be right, down to
# the one that is always there.
DEFAULT_ORDER = ("midi_clock", "audio", "tap", "fixed")
DEFAULT_FIXED_BPM = 120.0
MAX_ORDER = 32

MIN_CONFIDENCE = 0.05   # the mic's own idea of "locked" (beat_clock.BeatTracker)
LOST_AFTER_S = 1.5      # how long the driving source may be away before the next takes over
BACK_AFTER_S = 2.0      # how long a better one must be there before it takes over again
MAX_BEAT_AGE_S = 60.0   # a beat_at further from now than this is on some other clock


@dataclass(frozen=True)
class ClockSource:
    id: str
    label: str
    snapshot: Callable[[], Any] = field(repr=False, compare=False)
    extension: str | None = None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def read(raw: Any, now: float) -> tuple[dict | None, str | None]:
    """(reading, problem) from what a source's snapshot() answered. No
    reading and no problem: the source isn't there now."""
    if raw is None:
        return None, None
    if not isinstance(raw, Mapping):
        return None, "snapshot() must return a dict or None"
    bpm, beat_at, sure = (_number(raw.get(k)) for k in ("bpm", "beat_at", "confidence"))
    if sure is not None and sure <= 0:
        return None, None
    if bpm is None or beat_at is None or sure is None:
        return None, "snapshot() needs numbers for bpm, beat_at and confidence"
    if not effects.MIN_BPM <= bpm <= effects.MAX_BPM:
        return None, f"{bpm:.4g} BPM is outside {effects.MIN_BPM:g}-{effects.MAX_BPM:g}"
    if abs(now - beat_at) > MAX_BEAT_AGE_S:
        return None, "beat_at isn't a recent time.monotonic() time"
    return {"bpm": bpm, "beat_at": beat_at, "confidence": min(1.0, sure)}, None


def parse_settings(raw: Any) -> dict:
    """Saved settings, checked: {"order", "midi_port", "fixed_bpm"}. Anything
    missing or malformed is the default: no order, no port, 120 BPM."""
    raw = raw if isinstance(raw, dict) else {}
    order, _err = parse_order(raw.get("order"))
    port = raw.get("midi_port")
    bpm = _number(raw.get("fixed_bpm"))
    return {"order": order, "midi_port": port if isinstance(port, str) and port.strip() else None,
            "fixed_bpm": bpm if bpm and effects.MIN_BPM <= bpm <= effects.MAX_BPM else DEFAULT_FIXED_BPM}


def parse_order(raw: Any, known: Iterable[str] | None = None) -> tuple[list | None, str | None]:
    """(order, error). None is no order: each effect follows its own clock.
    With *known*, an id that isn't one of them is an error."""
    if raw is None:
        return None, None
    if not isinstance(raw, list) or not raw or len(raw) > MAX_ORDER or not all(isinstance(s, str) for s in raw):
        return None, "order must be a list of source ids, or null"
    if len(set(raw)) != len(raw):
        return None, "order lists a source twice"
    unknown = [s for s in raw if known is not None and s not in set(known)]
    if unknown:
        return None, f"No tempo source called {unknown[0]}"
    return list(raw), None


def update_settings(settings: dict, body: Any, known: Iterable[str]) -> tuple[dict | None, str | None]:
    """(settings with *body*'s changes, error). A source already in the order
    may stay when its extension is gone."""
    if not isinstance(body, dict) or not {"order", "midi_port", "fixed_bpm"} & body.keys():
        return None, "send order, midi_port or fixed_bpm"
    out = dict(settings)
    if "order" in body:
        out["order"], err = parse_order(body["order"], {*known, *(settings["order"] or ())})
        if err:
            return None, err
    if "midi_port" in body:
        port = body["midi_port"]
        if port is not None and (not isinstance(port, str) or not port.strip() or len(port) > 200):
            return None, "midi_port must be a port's name, or null"
        out["midi_port"] = port
    if "fixed_bpm" in body:
        bpm = _number(body["fixed_bpm"])
        if bpm is None or not effects.MIN_BPM <= bpm <= effects.MAX_BPM:
            return None, f"fixed_bpm must be a number from {effects.MIN_BPM:g} to {effects.MAX_BPM:g}"
        out["fixed_bpm"] = bpm
    return out, None


class Selector:
    """Picks the source that drives, with some patience both ways: a source
    that misses a moment isn't dropped, and one that comes and goes doesn't
    pull the tempo back and forth."""

    def __init__(self):
        self.driving: str | None = None
        self._seen: dict[str, float] = {}     # id -> when it was last there
        self._since: dict[str, float] = {}    # id -> there without a break since
        self._drove: set[str | None] = set()

    def update(self, order: list, present: Iterable[str], now: float, *, settle: bool = False) -> dict | None:
        """The change this moment makes, {"from", "to", "reason"}, or None.

        reason: "dropped" (the one driving went; *to* may be None), "back" (one
        higher up that drove before is there again), "found" (one higher up
        is there for the first time), "first" (there was none) or "order" (the
        order changed: *settle* picks the best one at once)."""
        present = set(present)
        for sid in order:
            if sid in present:
                self._seen[sid] = now
                self._since.setdefault(sid, now)
            else:
                self._since.pop(sid, None)
        for sid in [s for s in self._seen if s not in order]:
            self._seen.pop(sid)
            self._since.pop(sid, None)
        was = self.driving
        there = [sid for sid in order if sid in present]
        holds = was in self._seen and now - self._seen[was] <= LOST_AFTER_S
        if settle:
            to, reason = (there[0] if there else was if holds else None), "order"
        elif not holds:
            to, reason = (there[0] if there else None), "dropped" if was else "first"
        else:
            better = [sid for sid in there if order.index(sid) < order.index(was)
                      and now - self._since[sid] >= BACK_AFTER_S]
            to = better[0] if better else was
            reason = "back" if to in self._drove else "found"
        if to == was:
            return None
        self.driving = to
        self._drove.add(to)
        return {"from": was, "to": to, "reason": reason}


class SharedTempo:
    """The shared beat clock and the order of what drives it."""

    def __init__(self, sources: Callable[[], Iterable[ClockSource]]):
        self._sources = sources
        self.order: list | None = None
        self.selector = Selector()
        self.clock = self._new_clock()
        self._following: BeatClock | None = None

    @staticmethod
    def _new_clock() -> BeatClock:
        return BeatClock(min_bpm=effects.MIN_BPM, max_bpm=effects.MAX_BPM)

    def following(self) -> BeatClock | None:
        """The clock everything on a tempo follows, or None with no order.
        Safe from any thread."""
        return self._following

    def configure(self, order: list | None, now: float) -> dict | None:
        """Set the order. Returns the change of source it makes, if any."""
        if order is None:
            self.order, self._following = None, None
            self.selector = Selector()
            return None
        if self.order is None:
            self.clock = self._new_clock()     # no tempo left over from last time
        self.order = list(order)
        change = self.tick(now, settle=True)
        self._following = self.clock
        return change

    def read_all(self, now: float, ids: Iterable[str] | None = None) -> dict[str, tuple[dict | None, str | None]]:
        """{id: (reading, problem)} of each source (of *ids*, when given)."""
        out = {}
        wanted = None if ids is None else set(ids)
        for source in self._sources():
            if wanted is not None and source.id not in wanted:
                continue
            try:
                out[source.id] = read(source.snapshot(), now)
            except Exception as e:  # noqa: BLE001 - one broken source mustn't stop the others
                out[source.id] = (None, f"{type(e).__name__}: {e}"[:200])
        return out

    def tick(self, now: float, *, settle: bool = False) -> dict | None:
        """Read the sources, pick one and steer the clock by it. With none
        there the clock carries on at the tempo it has."""
        if self.order is None:
            return None
        there = {sid: reading for sid, (reading, _problem) in self.read_all(now, self.order).items()
                 if reading and reading["confidence"] >= MIN_CONFIDENCE}
        change = self.selector.update(self.order, there, now, settle=settle)
        reading = there.get(self.selector.driving)
        if reading:
            self.clock.align(reading["beat_at"], reading["bpm"], now)
        return change

    def labels(self) -> dict[str, str]:
        return {s.id: s.label for s in self._sources()}

    def describe(self, now: float) -> list[dict]:
        """Every source for the page: those in the order first, then the rest
        in the order they would be offered. One whose extension is gone has
        ``installed`` False."""
        sources = {s.id: s for s in self._sources()}
        order = self.order or []
        offered = [sid for sid in DEFAULT_ORDER if sid in sources]
        rest = [sid for sid in [*offered, *(s for s in sources if s not in offered)] if sid not in order]
        readings = self.read_all(now)
        out = []
        for sid in [*order, *rest]:
            source = sources.get(sid)
            reading, problem = readings.get(sid, (None, None))
            out.append({
                "id": sid, "label": source.label if source else sid, "installed": source is not None,
                "extension": source.extension if source else None, "in_order": sid in order,
                "driving": sid == self.selector.driving, "problem": problem,
                "present": bool(reading) and reading["confidence"] >= MIN_CONFIDENCE,
                "bpm": round(reading["bpm"], 2) if reading else None,
                "confidence": round(reading["confidence"], 2) if reading else 0.0,
            })
        return out
