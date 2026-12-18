"""Checks a request against the flash limits of where it came from.

flash_limits.py holds the decisions. This reads the show for it: what a
request would start or change, as the simulator's ops. *core* is the app
module, looked up at each call. Everything here runs on the hub except the
simulation itself, which goes to the thread pool with nothing in it but plain
data.

A request from an origin with limits goes through ``before`` first. It either
returns why the request is stopped (nothing has run then, apart from any
blackout it asked for), or None. Levels the route then writes itself come
past ``live_write``, which knows what was written in the last second. It
only refuses requests that do nothing but write levels (``Plan.live``): one
that starts something has been checked whole, and a refusal half-way would
leave it running.

Going dark always wins: see ``before``.
"""
from __future__ import annotations

import collections
import itertools
import threading
from dataclasses import dataclass, field

import audio_react
import cue_stack
import cue_transport
import effects
import fixture_definitions
import flash_limits
import grand_master
from flash_limits import hz_text, parse_rate

COLOUR_ROLES = frozenset({"red", "green", "blue", "white", "warm", "cool", "amber", "uv", "cyan", "magenta",
                          "yellow", "lime", "indigo"})
# Actions that can only take light away or stop something.
STOPPING_ACTIONS = frozenset({"blackout", "stop_chase", "stop_effect", "audio_react_stop"})
# Actions that leave something running.
STARTING_ACTIONS = frozenset({"start_chase", "start_effect", "strobe", "audio_react"})
STARTS_A_SECOND = 3           # how often one thing may be started again within a second
BATCH_STEP_MS = 40            # a batch's steps run back to back; the check spaces them like this
CACHE_SIZE = 64
PAUSE_EVERY = 20              # cues resolved between pauses for the rest of the server


@dataclass
class Plan:
    """What a request would do to the light."""
    why: str | None = None                        # already known to be too fast
    jobs: list = field(default_factory=list)      # to simulate (flash_limits.simulate)
    subject: object = None                        # what exactly was asked, resolved: an approval is for this
    key: object = None                            # the one thing it starts, for "started again and again"
    raises: bool = True                           # can bring light up
    blackouts: list = field(default_factory=list)  # target groups of each blackout in it (None: everything)
    master: bool = False                          # moves the grand master
    live: bool = False                            # only writes levels: live_write may still refuse it
    writes: list = field(default_factory=list)    # levels it puts up later, past live_write: checked here instead


class Guard:
    def __init__(self, core):
        self.core = core
        self.swings: dict = {}
        self.rig: dict = {}
        self.starts = flash_limits.RateWindow(flash_limits.WINDOW_S)
        self.masters: dict = {}
        self.checked: collections.OrderedDict = collections.OrderedDict()
        self.cycle_limits: collections.OrderedDict = collections.OrderedDict()
        self.approvals = flash_limits.Approvals()
        # One simulation at a time. Hub side only: the pool never sees it.
        self.lock = threading.Lock()

    # ── the decision ───────────────────────────────────────────────────
    def before(self, origin: str, method: str, endpoint: str, args: dict, body) -> tuple[Plan | None, str | None]:
        """(plan, why it's stopped or None) for a request about to run.

        A blackout is never stopped. A batch that passes runs as it was
        written, so the blackouts it opens with run before the check and any
        later one in its turn. When the rest is stopped they run at once.
        What a run of blackouts limits is the light coming back in between."""
        limits = flash_limits.limits_for(origin)
        planner = PLANS.get((method, endpoint))
        if limits is None or planner is None:
            return None, None
        core = self.core
        body = body if isinstance(body, dict) else {}
        steps = _batch_steps(body) if endpoint == "batch_action" else []
        first = list(itertools.takewhile(lambda s: s["action"] == "blackout", steps))
        for step in first:
            core._do_blackout(step["groups"])
        seen = core._blackout_seq
        try:
            plan = planner(self, dict(args or {}), body, limits)
        except Exception as e:        # noqa: BLE001 - what can't be read can't be checked, so it doesn't run
            core.log.warning("flash_check_failed", endpoint=endpoint, error=f"{type(e).__name__}: {e}")
            plan = Plan(why="it couldn't be checked",
                        blackouts=[s["groups"] for s in steps if s["action"] == "blackout"])
        if plan is None:              # nothing to check, or the route will say what's wrong
            return None, None
        now = self._now()
        masters = self.masters.setdefault(origin, flash_limits.RateWindow(limits.master_window_s))
        moved = masters.count("master", now)
        for _groups in plan.blackouts:
            masters.add("master", now)
        why = plan.why
        if why is None and plan.raises and moved >= limits.master_changes:
            why = (f"the lights have already gone dark or the grand master moved {moved} times "
                   "in the last minute")
        key = (origin, plan.key)
        if why is None and plan.key is not None and self.starts.count(key, now) >= STARTS_A_SECOND:
            why = f"that was already started {STARTS_A_SECOND} times in the last second"
        if why is None and plan.jobs:
            why = self._simulate(plan.jobs, limits)
            if why is None and core._blackout_seq != seen:
                why = "a blackout came in while this was being checked"
        writes = self._swinging(plan.writes) if plan.writes else []
        if why is None and writes:
            why = self._swings_why(origin, limits, writes, now)
        if why is not None:
            if steps:
                self.go_dark(plan.blackouts[len(first):])
        else:
            if writes:
                self._wrote(origin, limits, writes, now)
            if plan.key is not None:
                self.starts.add(key, now)
            if plan.master:
                masters.add("master", now)
        return plan, why

    def subject_digest(self, method: str, endpoint: str, args: dict, body, origin: str) -> str | None:
        """What the request would do now, to compare with what was stopped.
        None when that can't be read, as it was when it was stopped."""
        planner = PLANS.get((method, endpoint))
        limits = flash_limits.limits_for(origin)
        if planner is None or limits is None:
            return None
        try:
            plan = planner(self, dict(args or {}), body if isinstance(body, dict) else {}, limits)
        except Exception:             # noqa: BLE001
            return None
        return flash_limits.digest(plan.subject) if plan and plan.subject is not None else None

    def go_dark(self, blackouts: list) -> None:
        """Run the blackouts of a batch whose other steps were stopped."""
        for groups in blackouts:
            self.core._do_blackout(groups)

    def _swings_why(self, origin: str, limits, pairs: list, now: float) -> str | None:
        """Why putting *pairs* up now would be one swing too many."""
        tracker = self.swings.setdefault(origin, flash_limits.SwingTracker(limits.max_hz))
        if tracker.check(pairs, now) is not None:
            return f"the same light already went up {limits.max_hz:g} times in the last second"
        rig = self.rig.setdefault(origin, flash_limits.RigSwings(limits.max_hz))
        if rig.check(pairs, self.lights(), now):
            return f"the lights, going in turn, already lit the room {limits.max_hz:g} times in the last second"
        return None

    def _wrote(self, origin: str, limits, pairs: list, now: float) -> None:
        self.swings.setdefault(origin, flash_limits.SwingTracker(limits.max_hz)).add(pairs, now)
        self.rig.setdefault(origin, flash_limits.RigSwings(limits.max_hz)).add(pairs, now)

    def _swinging(self, pairs) -> list:
        """The (channel, level)s of *pairs* that can swing: not a pan, a
        strobe or any other channel of a fixture that gives no light."""
        other = set()
        for f, light in zip(self._fixtures(), self.lights(), strict=True):
            first = self.core._absolute_channel(f, 0)
            other.update(set(range(first, first + int(f.get("channels") or 0)))
                         - set(light.dimmers) - set(light.colours))
        pairs = pairs.items() if isinstance(pairs, dict) else pairs
        return [(int(ch), int(v)) for ch, v in pairs if int(ch) not in other]

    def live_write(self, origin: str, pairs, plan: Plan | None) -> tuple[list, str | None, bool]:
        """(pairs to write, why not or None, whether a strobe was held back)
        for levels a limited request is about to put on the rig. Only a
        request that does nothing but write levels is ever refused."""
        limits = flash_limits.limits_for(origin)
        levels = {}
        for ch, value in pairs:
            try:
                levels[int(ch)] = max(0, min(255, int(value)))
            except (TypeError, ValueError):
                continue
        held = False
        for light in self.lights():
            level = levels.get(light.strobe)
            if level is None or not any(levels.get(ch, 1) for ch in (*light.dimmers, *light.colours)):
                continue                    # not written, or the light goes dark with it
            levels[light.strobe] = flash_limits.clamp_strobe(level, limits.max_hz, light.steady, light.fast_first)
            held = held or levels[light.strobe] != level
        now, swings = self._now(), self._swinging(levels)
        if plan is None or (plan.live and plan.raises):
            why = self._swings_why(origin, limits, swings, now)
            if why:
                return [], why, held
        if plan is None or not plan.writes:
            self._wrote(origin, limits, swings, now)
        return list(levels.items()), None, held

    def _now(self) -> float:
        return self.core.time.monotonic()

    def _simulate(self, jobs: list, limits) -> str | None:
        lights = self.lights()
        key = flash_limits.digest([[subject(j) for j in jobs], [vars_of(x) for x in lights], limits.max_hz])
        if key in self.checked:
            self.checked.move_to_end(key)
            return self.checked[key]
        with self.lock:
            why = self.core._run_blocking(flash_limits.simulate, jobs, lights, limits.max_hz,
                                          pause=self.core._native_time_module().sleep)
        if why != flash_limits.TOO_MUCH_TO_CHECK:
            self.checked[key] = why
            while len(self.checked) > CACHE_SIZE:
                self.checked.popitem(last=False)
        return why

    def cycles_limit(self, origin: str, effect: dict, plan: list) -> float | None:
        """How fast an effect this origin starts may run on a tempo that can
        change under it, in cycles a second; None without limits."""
        limits = flash_limits.limits_for(origin)
        if limits is None:
            return None
        try:
            lights = self.lights()
            key = flash_limits.digest([subject(effect), subject(plan), [vars_of(x) for x in lights], limits.max_hz])
            if key not in self.cycle_limits:
                with self.lock:
                    self.cycle_limits[key] = self.core._run_blocking(
                        flash_limits.cycles_limit, effect, plan, lights, limits.max_hz,
                        pause=self.core._native_time_module().sleep)
                while len(self.cycle_limits) > CACHE_SIZE:
                    self.cycle_limits.popitem(last=False)
            return self.cycle_limits[key]
        except Exception as e:        # noqa: BLE001 - what can't be worked out runs slowly
            self.core.log.warning("flash_cycle_limit_failed", effect=effect.get("name"),
                                  error=f"{type(e).__name__}: {e}")
            steps = max((len(fx.get("cycle") or []) for fx in plan), default=1)
            return limits.max_hz / max(1, len(plan) * steps)

    # ── the rig ────────────────────────────────────────────────────────
    def _fixtures(self) -> list:
        return self.core.get_workspace_fixtures()

    def lights(self) -> list:
        out = []
        for f in self._fixtures():
            chans = [(self.core._absolute_channel(f, ci["offset"]), ci.get("role"), ci)
                     for ci in self.core._fixture_channels_info(f)]
            dimmers = tuple(ch for ch, role, _ci in chans if role == "dimmer")
            colours = tuple(ch for ch, role, _ci in chans if role in COLOUR_ROLES)
            if not dimmers and not colours:
                dimmers = tuple(self.core._absolute_channel(f, o)
                                for o in self.core._fixture_roles(f).get("brightness") or [])
            strobe = next(((ch, ci) for ch, role, ci in chans if role == "strobe"), None)
            mode = fixture_definitions.get_mode(f.get("manufacturer") or "", f.get("model") or "", f.get("mode") or "")
            steady = next((c.steady for c in (mode.channels if mode else ())
                           if strobe and c.offset == strobe[1]["offset"]), ())
            out.append(flash_limits.Light(
                name=f.get("name") or f"Fixture {f.get('id')}", dimmers=dimmers, colours=colours,
                strobe=strobe[0] if strobe else None, steady=steady,
                fast_first="fastslow" in str(strobe[1].get("preset") or "").lower() if strobe else False))
        return out

    # ── resolving to ops ───────────────────────────────────────────────
    def resolver(self, multiplier: float | None = None):
        """resolve(cue, levels) -> ops, as the preview's, with effects at the
        speed they would run at now and tap chases on their own clock."""
        core = self.core
        resolve = core._preview_resolver(self._fixtures())

        def ops(cue, levels):
            out = []
            for op in resolve(cue, levels):
                if op[0] == "effect":
                    op = (op[0], self.at_speed(op[1], multiplier), *op[2:])
                elif op[0] == "chase":
                    chase = core._find_function_element(op[1], function_type="Chaser")
                    if chase is not None and chase.get("TempoSource", "fixed") == "tap":
                        op = (op[0], op[1], tap_steps(chase, op[2], core), op[3])
                out.append(op)
            return out
        return ops

    def at_speed(self, effect: dict, multiplier: float | None = None, tap_bpm: float | None = None) -> dict:
        """*effect* with the tempo it follows and the speed multiplier
        (¼× to 4×) worked into its own speed."""
        core = self.core
        mult = core._fx_speed["multiplier"] if multiplier is None else multiplier
        speed = effect["speed"]
        out = {**effect, "beats": effect["beats"] / mult}
        if speed["mode"] == "time":
            out["speed"] = {**speed, "seconds": speed.get("seconds", 10.0) / mult}
        else:
            tap, audio = core._fx_tempos()
            if tap_bpm and core._tempo.following() is not None:
                tap = audio = max(tap_bpm, tap or 0)      # one clock: the tap may come to drive it
            elif tap_bpm:
                tap = tap_bpm
            out["speed"] = {"mode": "bpm", "bpm": effects.bpm_for(effect, tap, audio)}
        return out

    def running_ops(self, plan: list, effect_id) -> list:
        """The effects running now on any of *plan*'s fixtures: two slow ones
        on the same lights can add up to a fast one."""
        ids = {fx["id"] for fx in plan}
        return [("effect", self.at_speed(run["effect"]), run["plan"], 0)
                for key, run in list(self.core._fx_running.items())
                if key != effect_id and ids & {fx["id"] for fx in run["plan"]}]

    def look_why(self, pairs, what: str, limits) -> str | None:
        """A saved look with a strobe channel up too fast."""
        levels = {int(ch): v for ch, v in (pairs.items() if isinstance(pairs, dict) else pairs)}
        for light in self.lights():
            if light.strobe in levels:
                hz = flash_limits.strobe_level_hz(levels[light.strobe], light.steady, light.fast_first)
                if hz > limits.max_hz + 0.04:
                    return f"{what} strobes {light.name} at {hz_text(hz)}"
        return None

    def action_why(self, action: str, params: dict, ops: list, limits, stored: bool = False) -> str | None:
        """Why an action is too fast whatever happens around it. *stored*: a
        cue that the timeline plays later, as the show's own."""
        if action == "strobe":
            hz = min(flash_limits.STROBE_MAX_HZ, parse_rate(params.get("rate")))
            return f"it strobes at {hz_text(hz)}" if hz > limits.max_hz else None
        if action == "audio_react":
            return audio_why(params, stored)
        if action in ("activate_scene", "apply_palette"):
            for op in ops:
                if op[0] == "look":
                    ref = params.get("scene") or params.get("palette") or params.get("name") or params.get("id")
                    return self.look_why(op[1], str(ref), limits)
        return None

    def timeline(self, cues: list, start_ms: float, limits) -> Plan:
        """A timeline: each effect and chase in it on its own, the ten
        seconds from where it starts, and its busiest ten seconds."""
        resolve, lights = self.resolver(), self.lights()
        cues = sorted(cues, key=lambda c: c["at_ms"])
        levels = flash_limits.full_look(lights)
        resolved, alone, why = [], {}, None
        for i, cue in enumerate(cues):
            if i % PAUSE_EVERY == PAUSE_EVERY - 1:
                self.core._cooperative_pause()
            ops = resolve(cue, levels)
            why = why or self.action_why(cue["action"], cue.get("parameters") or {}, ops, limits, stored=True)
            for op in ops:
                if op[0] in ("set", "look", "fade", "blackout"):
                    levels.update(dict(op[1]))
                elif op[0] in ("effect", "chase"):
                    alone.setdefault(flash_limits.digest(subject(op)), (cue, ops))
            resolved.append((cue, ops))

        def entry(at, cue, ops):
            # A chase's step order is used up as it plays: each job needs its own.
            return {"at_ms": at, "ops": resolve(cue, {}) if any(op[0] == "chase" for op in ops) else ops}

        windows = {float(start_ms)}
        busiest = flash_limits.busiest_window([c["at_ms"] for c in cues])
        if busiest is not None:
            windows.add(float(busiest))
        jobs = [{"cues": [entry(0, *pair)]} for pair in alone.values()]
        for at in sorted(windows):
            replay = set(cue_transport.replay_indexes(cues, at))
            played = [entry(max(at, c["at_ms"]), c, ops) for i, (c, ops) in enumerate(resolved)
                      if i in replay or at <= c["at_ms"] < at + flash_limits.SIM_MS]
            if len(played) > 1:
                jobs.append({"cues": played, "start_ms": at})
        return Plan(why=why, jobs=jobs, subject=[start_ms, [[c, subject(ops)] for c, ops in resolved]])

    def stack_chain(self, cues: list, index: int, limits, stored: bool = False) -> Plan:
        """GO to a stack cue: its look, its effects, and the cues that follow
        it by themselves. *stored*: nobody GOes now, the cues are being saved."""
        chain = [cues[index]]
        while chain[-1].get("follow_ms") is not None and index + len(chain) < len(cues) and len(chain) < 60:
            chain.append(cues[index + len(chain)])
        resolve = self.resolver()
        stack = [self.core._preview_stack_cue(c, resolve) for c in chain]
        why = next((w for c in stack if (w := self.look_why(c["pairs"], "its look", limits))), None)
        for i, cue in enumerate(chain):
            if cue.get("audio_react"):
                why = why or audio_why(cue["audio_react"], stored or i > 0)
            if cue_stack.timeline_ref(cue) is not None:
                # The timeline is checked by itself. The simulator passes over
                # a cue with no look, and its effects and what follows with it.
                stack[i]["pairs"] = flash_limits.full_look(self.lights())
        moving = len(stack) > 1 or any(op[0] == "effect" for c in stack for op in c["fx_ops"])
        jobs = [{"cues": [{"at_ms": 0, "stack_go": 0}], "stack": stack}] if moving else []
        # The look is faded in by the QLC+ loop, which no request is part of.
        writes = [] if cue_stack.timeline_ref(chain[0]) is not None else sorted(stack[0]["pairs"].items())
        return Plan(why=why, jobs=jobs, subject=[subject(stack), [c.get("audio_react") for c in chain]],
                    writes=writes)


def vars_of(light) -> list:
    return [light.name, light.dimmers, light.colours, light.strobe, light.steady, light.fast_first]


def subject(value):
    """Ops and jobs as plain data: a chase's step order becomes the first
    steps it would play, without using up the one that will."""
    if isinstance(value, dict):
        return {str(k): subject(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        if len(value) == 4 and value[0] == "chase":
            return ["chase", value[1], subject(value[2])]
        return [subject(v) for v in value]
    return value


def tap_steps(chase, steps: list, core, step_ms: float | None = None) -> list:
    """A tap chase's steps: it snaps from one to the next at the tap speed."""
    if step_ms is None:
        speed = next(iter(core._find_children(chase, "Speed")), None)
        step_ms = float(speed.get("Duration", "500")) if speed is not None else 500.0
    return [{**s, "fade_ms": 0, "hold_ms": step_ms} for s in steps]


def chase_op(key, steps: list, order) -> tuple:
    return ("chase", str(key), steps, order)


def audio_why(params: dict, stored: bool = False) -> str | None:
    """A plain flash is held to the limit while it runs (its hits are at
    least a third of a second apart), and the other effects follow loudness
    smoothly. Vibrate flickers faster than that by design. A *stored* cue's
    flash runs as the show's own, with nothing holding it."""
    settings, err = audio_react.parse_settings(params)
    if err:
        return None
    if settings.get("decay_style") != "vibrate":
        return ("it flashes on the music's beat, which nobody can count beforehand"
                if stored and settings["effect"] == "flash" else None)
    return f"a vibrating flash flickers at {hz_text(settings['vibrate_hz'])}"


# ---------------------------------------------------------------------------
# One planner per route: (guard, url values, body, limits) -> Plan or None
# ---------------------------------------------------------------------------

def _stopping(_g, _args, _body, _limits) -> Plan:
    return Plan(raises=False)


def _channel(g, _args, body, _limits) -> Plan:
    """Raw levels: live_write does the checking."""
    parsed, err = g.core.channel_request(body)
    return Plan(raises=bool(err) or int(parsed[2]) > 0, live=True)


def _channels(g, _args, body, _limits) -> Plan:
    values, err = g.core._blind_values(body.get("values"))
    return Plan(raises=bool(err) or any(values.values()), live=True)


def _steps(g: Guard, steps: list, limits) -> Plan:
    """Structured actions in order: one for /api/action, several for a batch."""
    resolve, levels = g.resolver(), flash_limits.full_look(g.lights())
    plan, cues, at, moving = Plan(raises=False, live=True), [], 0.0, False
    for step in steps:
        action, params, groups = step["action"], step["parameters"], step["groups"]
        ops = resolve(step, levels)
        plan.why = plan.why or g.action_why(action, params, ops, limits)
        if action == "blackout":
            plan.blackouts.append(groups)
        strobe_off = action == "strobe" and parse_rate(params.get("rate")) == 0
        plan.raises = plan.raises or not (action in STOPPING_ACTIONS or strobe_off or _to_dark(action, params))
        plan.live = plan.live and (strobe_off or action not in STARTING_ACTIONS)
        for op in ops:
            if op[0] in ("set", "look", "fade", "blackout"):
                levels.update(dict(op[1]))
            moving = moving or op[0] in ("effect", "chase")
        cues.append({"at_ms": at, "ops": ops})
        at += BATCH_STEP_MS + sum(op[2] for op in ops if op[0] == "fade")
    plan.subject = [[s["action"], s["parameters"], s["groups"], subject(c["ops"])]
                    for s, c in zip(steps, cues, strict=True)]
    if plan.raises and (moving or len(cues) > 1):
        running = [op for c in cues for op in c["ops"] if op[0] == "effect"
                   for op in g.running_ops(op[2], op[1]["id"])]
        plan.jobs = [{"cues": [*([{"at_ms": 0, "ops": running}] if running else []), *cues]}]
    if len(steps) == 1 and plan.raises:
        first = steps[0]
        plan.key = first["action"] if first["action"] in ("strobe", "audio_react") else None
        for op in cues[0]["ops"]:
            if op[0] in ("effect", "chase"):
                plan.key = (op[0], op[1]["id"] if op[0] == "effect" else op[1])
    elif plan.raises and not plan.live:
        plan.key = "batch"
    return plan


def _to_dark(action: str, params: dict) -> bool:
    level = {"adjust_brightness": params.get("value"), "fade": params.get("target", "0")}.get(action)
    return level is not None and str(level).strip() in ("0", "0%", "0.0")


def _action(g, _args, body, limits):
    action, params = str(body.get("action") or "").strip(), body.get("parameters")
    groups = g.core._command_targets(body)
    if action in STOPPING_ACTIONS:
        return Plan(raises=False, blackouts=[groups] if action == "blackout" else [])
    return _steps(g, [{"action": action, "parameters": params if isinstance(params, dict) else {},
                       "groups": groups}], limits)


def _batch_steps(body) -> list:
    """A batch's steps; none when the route is about to refuse it."""
    actions = body.get("actions")
    if not isinstance(actions, list) or len(actions) > 20:
        return []
    return [{"action": s.get("action"), "parameters": s["parameters"] if isinstance(s.get("parameters"), dict) else {},
             "groups": s.get("groups") or None} for s in actions if isinstance(s, dict)]


def _batch(g, _args, body, limits):
    steps = _batch_steps(body)
    return _steps(g, steps, limits) if steps else None


def _named_action(action: str, key: str, arg: str):
    def plan(g, args, body, limits):
        fade = body.get("fade_ms", body.get("fade"))
        params = {key: args[arg], **({"fade_ms": fade} if fade not in (None, "") else {})}
        return _steps(g, [{"action": action, "parameters": params, "groups": None}], limits)
    return plan


def _blackout(_g, _args, body, _limits):
    return Plan(raises=False, blackouts=[body.get("groups") or None])


def _grand_master(g, _args, body, _limits):
    level, err = grand_master.level_from_body(body)
    if err:
        return None
    return Plan(raises=level > g.core._grand_master_level, master=True)


# Effects

def _effect_jobs(g, effect: dict, *, multiplier=None, tap_bpm=None) -> list:
    plan, _channels = g.core._fx_plan(effect)
    if not plan:
        return []
    ops = [("effect", g.at_speed(effect, multiplier, tap_bpm), plan, 0)]
    running = g.running_ops(plan, effect["id"])
    return [{"cues": [{"at_ms": 0, "ops": played}]} for played in ([ops, running + ops] if running else [ops])]


def _checked_effect(g, body: dict, existing: dict | None):
    body, err = g.core._fx_body_fades(dict(body))
    effect, err = (None, err) if err else effects.normalize(body, existing=existing)
    if err:
        return None
    if effect["type"] == "color_cycle" and not effect.get("seed"):
        effect["seed"] = 1            # any order will do: the route draws its own
    if g.core._fx_link_palettes(effect):
        return None
    return {"id": 0, **effect}


def _create_effect(g, _args, body, _limits):
    effect = _checked_effect(g, body, None)
    if effect is None:
        return None
    jobs = _effect_jobs(g, effect)
    return Plan(jobs=jobs, subject=subject(jobs), raises=bool(body.get("start")))


def _update_effect(g, args, body, _limits):
    existing = effects.find(g.core._load_effects()["effects"], args["ref"])
    effect = _checked_effect(g, body, existing) if existing else None
    if effect is None:
        return None
    same = {**effect, "name": existing["name"]} == existing
    jobs = [] if same else _effect_jobs(g, effect)
    running = existing["id"] in g.core._fx_running
    return Plan(jobs=jobs, subject=subject(jobs), raises=running, key=("effect", existing["id"]) if running else None)


def _start_effect(g, args, _body, _limits):
    effect = effects.find(g.core._load_effects()["effects"], args["ref"])
    if effect is None:
        return None
    jobs = _effect_jobs(g, effect)
    return Plan(jobs=jobs, subject=subject(jobs), key=("effect", effect["id"]))


def _running_effects(g) -> list:
    return [run["effect"] for run in g.core._fx_running.values()]


def _effects_speed(g, _args, body, _limits):
    """Faster is checked on everything that runs; slower never needs it."""
    mult = effects.speed_multiplier(body.get("multiplier"))
    if mult is None or mult <= g.core._fx_speed["multiplier"]:
        return None
    jobs = [job for e in _running_effects(g) for job in _effect_jobs(g, e, multiplier=mult)]
    return Plan(jobs=jobs, subject=subject(jobs))


def _tempo(g, bpm) -> Plan | None:
    if not bpm or (g.core._fx_tap_bpm and bpm <= g.core._fx_tap_bpm):
        return None
    followers = ("tap", "audio") if g.core._tempo.following() is not None else ("tap",)
    jobs = [job for e in _running_effects(g) if e["speed"]["mode"] in followers
            for job in _effect_jobs(g, e, tap_bpm=bpm)]
    return Plan(jobs=jobs)


def _effects_tap(g, _args, _body, _limits):
    return _tempo(g, effects.tap_tempo(g.core._fx_taps, g.core._fx_clock())[1])


def _effects_tempo(g, _args, body, _limits):
    return _tempo(g, effects.parse_tempo(body)[0])


# Chases

def _create_chase(g, _args, body, limits):
    core = g.core
    raw_steps = body.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        return None

    def ms(raw, key, default):
        value = raw.get(key)
        return max(0, int(default if value is None else value))
    try:
        fade, hold = ms(body, "fade_in_ms", 500), ms(body, "hold_ms", 2000)
        steps = []
        for raw in raw_steps:
            raw = raw if isinstance(raw, dict) else {"scene": raw}
            scene_id = core._resolve_scene_id(raw.get("scene") or raw.get("scene_id") or raw.get("id"))
            scene = core._find_scene_element(scene_id) if scene_id is not None else None
            if scene is None:
                return None
            steps.append({"pairs": core.scene_to_channel_values(scene),
                          "fade_ms": ms(raw, "fade_in_ms", fade), "hold_ms": ms(raw, "hold_ms", hold)})
    except (TypeError, ValueError):
        return None
    order = core._normalize_run_order(body.get("run_order"))
    if core._normalize_tempo_source(body.get("tempo_source")) == "tap":
        steps = [{**s, "fade_ms": 0, "hold_ms": hold} for s in steps]
    return _chase_plan(g, "new", steps, order, limits, raises=False)


def _chase_plan(g, chase_id, steps, order, limits, **extra) -> Plan:
    why = next((w for s in steps if (w := g.look_why(s["pairs"], "one of its steps", limits))), None)
    ops = [chase_op(chase_id, steps, g.core._chase_index_sequence(len(steps), order, rng=g.core.random.Random(0)))]
    jobs = [{"cues": [{"at_ms": 0, "ops": ops}]}]
    return Plan(why=why, jobs=jobs, subject=[order, subject(steps)], **extra)


def _stored_chase(g, ref):
    chase = g.core._find_function_element(ref, function_type="Chaser")
    if chase is None:
        return None, [], ""
    steps, order = g.core._preview_chase_steps(chase)
    return chase, steps, order


def _start_chase(g, args, _body, limits):
    chase, steps, order = _stored_chase(g, args["chase_id"])
    if chase is None:
        return None
    if chase.get("TempoSource", "fixed") == "tap":
        steps = tap_steps(chase, steps, g.core)
    return _chase_plan(g, chase.get("ID"), steps, order, limits, key=("chase", chase.get("ID")))


def _chase_tempo(g, args, body, limits):
    chase, steps, order = _stored_chase(g, args["chase_id"])
    try:
        step_ms = g.core._bpm_to_step_ms(float(body.get("bpm")))
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    if chase is None:
        return None
    if chase.get("TempoSource", "fixed") == "tap":
        steps = tap_steps(chase, steps, g.core, step_ms)
    return _chase_plan(g, chase.get("ID"), [{**s, "hold_ms": step_ms} for s in steps], order, limits)


# Timelines

def _cue_list_body(g, _args, body, limits):
    """Created or changed cues. A rename or a new description has none."""
    if not isinstance(body.get("cues"), list):
        return None
    cues, errors = g.core._normalize_cues(body["cues"])
    if errors:
        return None
    plan = g.timeline(cues, 0, limits)
    plan.raises = False
    return plan


def _cue_list_at(g, args, limits, at_ms) -> Plan | None:
    _, cl = g.core._find_cue_list(args["cl_id_or_name"])
    if cl is None or not cl.get("cues"):
        return None
    plan = g.timeline(cl["cues"], at_ms(cl), limits)
    plan.key = ("cue_list", cl["id"])
    return plan


def _body_ms(g, body) -> float:
    return float(g.core._parse_time_ms(body.get("at_ms", body.get("at"))) or 0)


def _go_cue_list(g, args, body, limits):
    return _cue_list_at(g, args, limits, lambda _cl: _body_ms(g, body))


def _resume_cue_list(g, args, _body, limits):
    return _cue_list_at(g, args, limits, lambda cl: _position(g, cl["id"]))


def _position(g, cl_id) -> float:
    return float(g.core._cue_list_runtime(g.core._active_cue_lists.get(cl_id)).get("elapsed_ms") or 0)


# Cue stacks

def _cue_stack_body(g, _args, body, limits):
    """Created or changed cues: every effect they start, and every run of
    cues that follow each other by themselves."""
    if not isinstance(body.get("cues"), list):
        return None
    cues, err = g.core._cue_stack_body_cues(body)
    if err:
        return None
    why, jobs, seen = None, [], set()
    for i in range(len(cues)):
        if i > 0 and cues[i - 1].get("follow_ms") is not None:
            continue                    # part of the run before it
        plan = g.stack_chain(cues, i, limits, stored=True)
        why = why or plan.why
        for job in plan.jobs:
            same = flash_limits.digest(subject([[c["pairs"], c["fx_ops"], c["follow_ms"]] for c in job["stack"]]))
            if same not in seen:
                seen.add(same)
                jobs.append(job)
    return Plan(why=why, jobs=jobs, subject=subject(jobs), raises=False)


def _stack_move(direction: str):
    def plan(g, args, body, limits):
        core = g.core
        _, stack = core._find_cue_stack(args["stack_ref"])
        cues = (stack or {}).get("cues") or []
        rt = core._stack_rt
        current = cue_stack.find_cue_index(cues, rt["cue_id"]) if (
            stack and rt["stack_id"] == stack["id"] and rt["cue_id"] is not None) else None
        ref = body.get("cue") if direction == "next" else None
        index = (cue_stack.find_cue_index(cues, ref) if ref not in (None, "")
                 else cue_stack.step_index(len(cues), current, direction))
        if not cues or index is None:
            return None
        timeline = cue_stack.timeline_ref(cues[index])
        if timeline is None:
            found = g.stack_chain(cues, index, limits)
        else:
            _, cl = core._find_cue_list(timeline)
            if cl is None or not cl.get("cues"):
                return None
            found = g.timeline(cl["cues"], _position(g, cl["id"]) if index == current else 0, limits)
            own = g.stack_chain([{**cues[index], "follow_ms": None}], 0, limits)     # its own effects and audio
            found.why, found.jobs = found.why or own.why, [*own.jobs, *found.jobs]
            found.subject = [own.subject, found.subject]
        found.key = ("cue_stack", stack["id"])
        found.subject = [cues[index]["id"], found.subject]
        return found
    return plan


def _show_resume(g, _args, body, limits):
    """Brings effects back running, and timelines paused."""
    saved = g.core._show_resume["plan"]
    if body.get("dismiss") or not saved:
        return None
    stored = g.core._load_effects()["effects"]
    found = [e for s in saved["effects"] if (e := effects.find(stored, s["id"]))]
    jobs = [job for e in found for job in _effect_jobs(g, e)]
    return Plan(jobs=jobs, subject=subject(jobs), key="show_resume")


# Everything else that moves light

def _flash(g, _args, body, limits):
    levels, _ltp, err = g.core._flash_plan(body)
    if err:
        return None
    return Plan(why=g.look_why(levels, "it", limits), subject=sorted(levels.items()), key="flash")


def _identify(_g, _args, body, limits):
    """Blinks by itself: the same reading of the body as the route's."""
    try:
        duration = max(0.5, min(10.0, float(body.get("duration", 2.0))))
        pulses = max(1, min(10, int(body.get("pulses", 4))))
    except (TypeError, ValueError):
        return Plan()
    hz = pulses / duration
    return Plan(why=f"it blinks {hz:.1f} times a second" if hz > limits.max_hz else None, key="identify")


def _audio(_g, _args, body, _limits):
    starts = bool(body.get("effect") or body.get("react_to"))
    return Plan(why=audio_why(body), raises=starts, key="audio_react" if starts else None)


PLANS = {
    ("POST", "handle_action"): _action,
    ("POST", "batch_action"): _batch,
    ("POST", "blackout"): _blackout,
    ("POST", "set_grand_master"): _grand_master,
    ("POST", "activate_scene"): _named_action("activate_scene", "scene", "scene_id"),
    ("POST", "apply_palette"): _named_action("apply_palette", "palette", "ref"),
    ("POST", "set_channel"): _channel,
    ("POST", "put_channel_values"): _channels,
    ("POST", "create_effect"): _create_effect,
    ("PATCH", "update_effect"): _update_effect,
    ("POST", "start_effect"): _start_effect,
    ("POST", "stop_effect"): _stopping,
    ("POST", "stop_all_effects"): _stopping,
    ("DELETE", "delete_effect"): _stopping,
    ("POST", "effects_speed"): _effects_speed,
    ("POST", "tap_effect_tempo"): _effects_tap,
    ("POST", "effects_tempo"): _effects_tempo,
    ("POST", "create_chase"): _create_chase,
    ("POST", "start_chase"): _start_chase,
    ("POST", "stop_chase"): _stopping,
    ("DELETE", "delete_chase"): _stopping,
    ("POST", "set_chase_tempo"): _chase_tempo,
    ("POST", "create_cue_list"): _cue_list_body,
    ("PATCH", "update_cue_list"): _cue_list_body,
    ("POST", "go_cue_list"): _go_cue_list,
    ("POST", "seek_cue_list"): _go_cue_list,
    ("POST", "resume_cue_list"): _resume_cue_list,
    ("POST", "pause_cue_list"): _stopping,
    ("POST", "stop_cue_list"): _stopping,
    ("POST", "create_cue_stack"): _cue_stack_body,
    ("PATCH", "update_cue_stack"): _cue_stack_body,
    ("POST", "cue_stack_go"): _stack_move("next"),
    ("POST", "cue_stack_back"): _stack_move("back"),
    ("POST", "cue_stack_release"): _stopping,
    ("POST", "show_resume"): _show_resume,
    ("POST", "flash_press"): _flash,
    ("POST", "flash_release"): _stopping,
    ("POST", "flash_release_some"): _stopping,
    ("POST", "identify_fixture"): _identify,
    ("POST", "enable_audio"): _audio,
    ("POST", "disable_audio"): _stopping,
}

# Routes a Chat tool may change something through that can't make light flash
# by themselves: they store things, or (diagnostics_test_dmx) sweep the
# colours once. A test checks that every route a tool calls is in one of
# these two lists.
HARMLESS = frozenset({
    ("DELETE", "delete_cue_list"), ("DELETE", "delete_cue_list_audio"), ("DELETE", "delete_cue_list_waveform"),
    ("DELETE", "delete_cue_stack"), ("DELETE", "delete_group"), ("DELETE", "delete_palette"),
    ("DELETE", "delete_scene"), ("DELETE", "delete_workspace"), ("DELETE", "remove_fixtures_from_group"),
    ("PATCH", "rename_scene"), ("PATCH", "update_group"), ("PATCH", "update_palette"),
    ("POST", "add_fixtures_to_group"), ("POST", "attach_cue_list_audio"), ("POST", "create_group"),
    ("POST", "prune_songs"), ("POST", "use_stored_song"),
    ("POST", "create_palette"), ("POST", "create_palettes"), ("POST", "create_workspace"),
    ("POST", "diagnostics_rf_scan"), ("POST", "diagnostics_test_dmx"), ("POST", "duplicate_scene"),
    ("POST", "load_workspace"), ("POST", "preshow_walk"), ("POST", "record_cue"), ("POST", "record_palette"),
    ("POST", "record_scene"), ("POST", "restore_snapshot"), ("POST", "save_scene"), ("POST", "save_snapshot"),
    ("POST", "set_audio_sensitivity"), ("POST", "snapshot_scene"), ("POST", "suggest_cue_edit"),
})
