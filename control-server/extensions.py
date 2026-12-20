"""Extensions: optional packages that plug into the control server.

An extension is an installed Python package that declares an entry point in
the ``lightspi.extensions`` group. The entry point resolves to a
``register(ctx)`` function (or a module that has one). ``register`` receives
an :class:`ExtensionContext` and declares what it adds:

- Flask blueprints, mounted under ``/api/ext/<name>``;
- full pages, served at ``/ext/<name>/<page>`` behind the same login as the
  main page (a busking surface, a kiosk view);
- UI panels (a tab, a card in Settings or a header badge, whose content an
  ES module mounts);
- fields in the cue editor, whose values are kept in the cue's "ext";
- settings, stored by the core and edited in Settings → Extensions;
- feature flags the UI can read from ``GET /api/extensions``;
- callbacks for the server's events (:meth:`ExtensionContext.on_event`),
  for a snapshot restore (:meth:`ExtensionContext.on_restore`) and for
  Socket.IO messages (:meth:`ExtensionContext.add_socket_handler`);
- lines in the pre-show check, shown as warnings at most;
- connections, triggers and actions, listed on the Connections page
  (:mod:`connections`);
- tempo sources, for the order on the Audio tab;
- AI providers the core can send its AI requests to;
- background services, started after the core runtime is up.

MCP tools live in the MCP server process, through a second entry-point group
(``lightspi.mcp``) loaded by ``mcp-server/server.py``.

The design, and the rules an extension must follow (eventlet, the QLC+ loop
thread, failure handling, licence checks), are in docs/EXTENSIONS.md.

Everything here except :func:`load_all`'s blueprint commit is plain Python
(and :mod:`ai_providers`, :mod:`connections` and :mod:`event_bus`, also pure)
with no Flask, eventlet or app.py import, so it is tested with fake entry points
(tests/test_extensions.py). A broken extension never raises out of this
module: it is recorded as ``failed`` and skipped.
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import inspect
import json
import math
import os
import re
import tempfile
import time
import types
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import ai_providers
import connections
import event_bus
import redact
import show_snapshot

# The contract version. An extension may declare ``LIGHTS_API = <int>`` in
# its module (or on its register function); one that asks for another major
# version is refused instead of being half-loaded. Additions that keep old
# extensions working do not change it.
API_VERSION = 1

ENTRY_POINT_GROUP = "lightspi.extensions"
MCP_ENTRY_POINT_GROUP = "lightspi.mcp"
URL_PREFIX = "/api/ext"
PAGE_PREFIX = "/ext"

# register() runs at import time, before the first request, so it must only
# declare things. Slower than this and the load is logged as a warning.
SLOW_REGISTER_S = 1.0

STATUS_LOADED = "loaded"
STATUS_FAILED = "failed"
STATUS_DISABLED = "disabled"

# Where a panel can go: its own tab, a card in Settings, or a badge in the
# page header.
PLACEMENTS = ("tab", "settings", "header")
# A "secret" is text the browser can set and clear but never read back.
SETTING_TYPES = ("string", "bool", "number", "secret")
CUE_FIELD_TYPES = ("text", "choice")
# What a pre-show check may answer. "fail" is shown as "warn": an extension
# can't make the core's check say the show isn't ready.
PRESHOW_STATUSES = ("ok", "warn", "fail", "skip")
MAX_PRESHOW_DETAIL = 200
# How long the pre-show check waits for an extension's lines, all together.
PRESHOW_CHECK_TIMEOUT_S = 1.0
# How long a snapshot restore waits for each extension's restore hook. One
# that hangs mustn't keep QLC+ from restarting on the restored show.
RESTORE_HOOK_TIMEOUT_S = 10.0
# How long one press of a connection's Pair button may take.
PAIR_TIMEOUT_S = 30.0
ACTION_TIMEOUT_S = 10.0       # a bound action's run(), before it is given up on

try:
    from greenlet import GreenletExit as _GreenletExit
except ImportError:     # pragma: no cover - greenlet comes with eventlet
    class _GreenletExit(BaseException):
        pass


def _must_propagate(exc: BaseException) -> bool:
    """What a guard around extension code lets through: Ctrl-C and a
    greenlet being killed, which stop the process or the request on purpose.
    Anything else an extension raises (SystemExit, an eventlet.Timeout it
    started itself) is that extension's failure, and the core carries on."""
    return isinstance(exc, (KeyboardInterrupt, _GreenletExit))


def _call_all_direct(fns: list, timeout: float) -> list:
    """Core.call_all where nothing can run alongside: one after another,
    with no time limit. [("ok", value) or ("error", exception)]."""
    out = []
    for fn in fns:
        try:
            out.append(("ok", fn()))
        except BaseException as e:
            if _must_propagate(e):
                raise
            out.append(("error", e))
    return out
SOCKET_PREFIX = "ext"
MAX_STRING_SETTING = 500

_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_OFF_VALUES = frozenset({"0", "off", "false", "no", "none"})


class ExtensionError(ValueError):
    """An extension asked the context for something it can't have."""


# ---------------------------------------------------------------------------
# Configuration and discovery
# ---------------------------------------------------------------------------

def parse_env(env: Mapping[str, str]) -> tuple[bool, frozenset[str]]:
    """(enabled, disabled names) from the environment.

    ``LIGHTS_EXTENSIONS=off`` (or 0/false/no/none) loads nothing: the safe
    mode to fall back to when an extension misbehaves.
    ``LIGHTS_EXTENSIONS_DISABLED=a,b`` skips the named extensions only.
    """
    raw = (env.get("LIGHTS_EXTENSIONS") or "").strip().lower()
    enabled = raw not in _OFF_VALUES
    names = (env.get("LIGHTS_EXTENSIONS_DISABLED") or "").split(",")
    return enabled, frozenset(n.strip().lower() for n in names if n.strip())


def valid_name(name: str) -> bool:
    """Extension and panel names: lower-case, URL- and DOM-id-safe."""
    return bool(_NAME_RE.match(name or ""))


def discover(group: str = ENTRY_POINT_GROUP, entry_points_fn: Callable[..., Iterable[Any]] | None = None) -> list[Any]:
    """Installed entry points in *group*, sorted by name. Never raises."""
    fn = entry_points_fn or importlib.metadata.entry_points
    try:
        found = list(fn(group=group))
    except Exception:
        return []
    return sorted(found, key=lambda ep: str(getattr(ep, "name", "")))


def api_compatible(required: Any) -> bool:
    """True when an extension built for contract *required* can run here."""
    return isinstance(required, int) and not isinstance(required, bool) and required == API_VERSION


def _required_api(obj: Any) -> Any:
    """LIGHTS_API from the register function, else from its module, else 1."""
    if hasattr(obj, "LIGHTS_API"):
        return obj.LIGHTS_API
    module = obj if isinstance(obj, types.ModuleType) else inspect.getmodule(obj)
    return getattr(module, "LIGHTS_API", 1)


def _resolve_register(obj: Any) -> Callable[[Any], Any] | None:
    """The register callable an entry point names: the object itself, or
    ``register`` on a module."""
    if isinstance(obj, types.ModuleType):
        obj = getattr(obj, "register", None)
    return obj if callable(obj) else None


def _dist_info(ep: Any) -> tuple[str | None, str | None]:
    dist = getattr(ep, "dist", None)
    try:
        return (dist.name, dist.version) if dist is not None else (None, None)
    except Exception:
        return None, None


def _describe(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


# ---------------------------------------------------------------------------
# Settings (pure)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    type: str = "string"
    default: Any = None
    help: str = ""

    def to_json(self) -> dict[str, Any]:
        return {"key": self.key, "label": self.label, "type": self.type,
                "default": self.default, "help": self.help}


def public_values(schema: Iterable[Setting], values: Mapping[str, Any]) -> dict[str, Any]:
    """*values* as the browser may see them: a secret reads None."""
    secret = {s.key for s in schema if s.type == "secret"}
    return {k: None if k in secret else v for k, v in values.items()}


def coerce_setting(setting: Setting, value: Any) -> Any:
    """*value* checked against *setting*'s type. Raises ValueError."""
    if setting.type == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{setting.key} must be true or false")
        return value
    if setting.type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{setting.key} must be a number")
        try:
            finite = math.isfinite(value)
        except OverflowError:       # an int too large for a float (10**400)
            finite = False
        if not finite:
            raise ValueError(f"{setting.key} must be a number")
        return value
    if not isinstance(value, str):
        raise ValueError(f"{setting.key} must be text")
    if len(value) > MAX_STRING_SETTING:
        raise ValueError(f"{setting.key} is longer than {MAX_STRING_SETTING} characters")
    return value


def merge_settings(schema: Iterable[Setting], stored: Any) -> dict[str, Any]:
    """Defaults overlaid with the stored values that still fit the schema.
    Unknown keys and values of the wrong type are dropped, so a schema change
    in a new version of an extension never breaks it."""
    values: dict[str, Any] = {}
    stored = stored if isinstance(stored, dict) else {}
    for s in schema:
        values[s.key] = s.default
        if s.key in stored:
            try:
                values[s.key] = coerce_setting(s, stored[s.key])
            except ValueError:
                pass
    return values


def apply_settings_update(schema: Iterable[Setting], current: dict[str, Any],
                          update: Any) -> tuple[dict[str, Any], list[str]]:
    """(new values, errors). On any error nothing changes."""
    if not isinstance(update, dict):
        return dict(current), ["expected a JSON object of setting values"]
    by_key = {s.key: s for s in schema}
    new, errors = dict(current), []
    for key, value in update.items():
        setting = by_key.get(key)
        if setting is None:
            errors.append(f"unknown setting: {key}")
            continue
        try:
            new[key] = coerce_setting(setting, value)
        except ValueError as e:
            errors.append(str(e))
    return (dict(current), errors) if errors else (new, [])


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())        # on disk before it replaces the old file
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# ---------------------------------------------------------------------------
# What the core gives an extension
# ---------------------------------------------------------------------------

def _direct(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    return fn(*args, **kwargs)


def _no_ai(purpose: str, **kwargs: Any) -> dict:
    return {"success": False, "error": "AI isn't available here.", "status": None, "attempts": []}


@dataclass
class Core:
    """The core's side of the contract, filled in by app.py.

    ``call_core(method, path, body)`` is the only way an extension changes
    the lights: an in-process request to the core's own API, so QLC+ keeps
    one writer. It answers with the response's JSON plus ``status_code``.
    ``call_on_hub`` and ``run_blocking`` are the eventlet bridge
    (docs/EXTENSIONS.md#threads-eventlet-and-the-qlc-loop). ``events`` is the
    bus the server publishes on, for ``on_event``. ``paths`` returns where
    the show's files live now; ``snapshot(name, note, keep)`` packs one;
    ``clock_status`` is the clock check's verdict; ``socket_on(event, fn)``
    adds a Socket.IO handler; ``call_all`` runs the pre-show checks with a
    time limit; ``midi_timecode(port, sink)`` sends one MIDI port's timecode
    to *sink*.
    """
    data_dir: Path
    call_core: Callable[[str, str, dict | None], dict] = lambda method, path, body=None: {}
    call_on_hub: Callable[..., None] = _direct
    run_blocking: Callable[..., Any] = _direct
    log: Any = None
    events: event_bus.EventBus = field(default_factory=event_bus.EventBus)
    ai_messages: Callable[..., dict] = _no_ai
    # Where the core hears of fired triggers (ctx.fire_trigger).
    triggers: connections.TriggerHook = field(default_factory=connections.TriggerHook)
    # The hooks below are None where the core doesn't offer them (tests, a
    # server without a show); the context then raises ExtensionError.
    paths: Callable[[], Mapping[str, Any]] | None = None
    snapshot: Callable[[str, str, bool], bytes] | None = None
    clock_status: Callable[[], dict] | None = None
    socket_on: Callable[[str, Callable[..., Any]], None] | None = None
    midi_timecode: Callable[[str | None, Any], None] | None = None
    # audio(): the mic's readings now, a plain dict (see ctx.audio_snapshot).
    audio: Callable[[], dict] | None = None
    # call_all(fns, timeout): run them side by side and wait *timeout* s in
    # all; one ("ok", value), ("error", exc) or ("timeout", None) per fn.
    call_all: Callable[[list, float], list] = _call_all_direct


@dataclass(frozen=True)
class Panel:
    id: str          # DOM/tab id: ext-<extension>-<panel>
    extension: str
    title: str
    script: str      # same-origin URL of the ES module that mounts it
    hint: str = ""
    placement: str = "tab"

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "extension": self.extension, "title": self.title,
                "script": self.script, "hint": self.hint, "placement": self.placement,
                "api": f"{URL_PREFIX}/{self.extension}"}


@dataclass(frozen=True)
class CueField:
    """A field an extension adds to the cue editor. Its value lives in the
    cue as ``ext[<extension>][<field>]``."""
    field: str
    extension: str
    label: str
    type: str                    # one of CUE_FIELD_TYPES
    short: str                   # the tag beside the value in the cue list
    options: str | None = None   # same-origin URL a choice reads its options from
    help: str = ""
    visible: Callable[[], Any] | None = field(default=None, repr=False, compare=False)

    def to_json(self) -> dict[str, Any]:
        return {"field": self.field, "extension": self.extension, "label": self.label, "type": self.type,
                "short": self.short, "options": self.options, "help": self.help}


@dataclass(frozen=True)
class Page:
    id: str          # the last part of the URL: /ext/<extension>/<id>
    extension: str
    title: str
    view: Callable[..., Any] = field(repr=False, compare=False)
    hint: str = ""

    @property
    def path(self) -> str:
        return f"{PAGE_PREFIX}/{self.extension}/{self.id}"

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "extension": self.extension, "title": self.title,
                "path": self.path, "hint": self.hint, "api": f"{URL_PREFIX}/{self.extension}"}


@dataclass
class Service:
    name: str
    target: Callable[[], Any]
    native: bool = False
    status: str = "pending"   # pending → running → stopped | failed
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "native": self.native, "status": self.status, "error": self.error}


@dataclass(frozen=True)
class Paths:
    """Where the show's files live, read when asked (they can move at run
    time). Read-only: write through the core's API, never into these."""
    data_root: Path          # ~/.qlcplus, or LIGHTS_DATA_DIR
    snapshot_dir: Path       # saved show snapshots (*.zip)
    audio_dir: Path          # cue list audio
    chat_db: Path            # chat history (SQLite)
    user_fixtures_dir: Path  # the user's own .qxf definitions

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> Paths:
        return cls(**{f: Path(values[f]) for f in cls.__dataclass_fields__})


@dataclass(frozen=True)
class PreshowCheck:
    id: str          # ext-<extension>-<n>
    extension: str
    label: str
    fn: Callable[[], Any] = field(repr=False, compare=False)


@dataclass(frozen=True)
class ClockSource:
    id: str          # <extension>.<source>
    extension: str
    label: str
    snapshot: Callable[[], Any] = field(repr=False, compare=False)

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "extension": self.extension, "label": self.label}


@dataclass(frozen=True)
class AudioEffect:
    """An audio-reactive effect an extension adds (ctx.add_audio_effect)."""
    id: str          # <extension>.<effect>: the "effect" value that picks it
    extension: str
    label: str
    hint: str
    start: Callable[[dict, dict], Any] = field(repr=False, compare=False)
    frame: Callable[[Any, dict, float], Any] = field(repr=False, compare=False)
    parse: Callable[[dict], Any] | None = field(default=None, repr=False, compare=False)

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "extension": self.extension, "label": self.label, "hint": self.hint}

    def parse_options(self, options: Any) -> tuple[dict | None, str | None]:
        """(options, error): the effect's own ``parse`` if it has one. A
        parse that raises is an error, not a crash."""
        if options in (None, ""):
            options = {}
        if not isinstance(options, dict):
            return None, "options must be an object"
        if self.parse is None:
            return dict(options), None
        try:
            result = self.parse(dict(options))
        except Exception as e:     # an extension's bug: refuse the settings
            return None, f"{self.label}: {_describe(e)}"
        if isinstance(result, tuple) and len(result) == 2:
            opts, err = result
            if err:
                return None, str(err)
        else:
            opts = result
        if not isinstance(opts, dict):
            return None, f"{self.label}: its options didn't check out"
        return opts, None


def preshow_line(check: PreshowCheck, result: Any) -> dict:
    """A pre-show check line from what *check*'s function returned:
    ``(status, message)`` or ``{"status": ..., "message"|"detail": ...}``.
    Pure. "fail" becomes "warn", and anything unreadable is a warning that
    says so."""
    status = detail = None
    if isinstance(result, (tuple, list)) and len(result) == 2:
        status, detail = result
    elif isinstance(result, Mapping):
        status = result.get("status")
        detail = result.get("message", result.get("detail"))
    if status not in PRESHOW_STATUSES:
        status, detail = "warn", f"The check gave no status ({check.extension})"
    if status == "fail":
        status = "warn"
    detail = " ".join(str(detail if detail is not None else "").split())[:MAX_PRESHOW_DETAIL]
    return {"id": check.id, "label": check.label, "status": status, "detail": detail,
            "extension": check.extension}


def socket_event_name(extension: str, event: str) -> str:
    """The Socket.IO event an extension's handler answers: ext.<name>.<event>."""
    return f"{SOCKET_PREFIX}.{extension}.{event}"


@dataclass(eq=False)
class _Subscription:
    types: frozenset[str]
    callback: Callable[[str, dict], Any]
    listener: event_bus.Listener | None = None   # set once the extension has loaded
    running: bool = False


class ExtensionContext:
    """Handed to ``register(ctx)``. Collects what the extension adds; the
    loader applies it only if ``register`` returns without raising."""

    def __init__(self, name: str, core: Core):
        self.name = name
        self.url_prefix = f"{URL_PREFIX}/{name}"
        self.api_version = API_VERSION
        self.placements = PLACEMENTS
        self.setting_types = SETTING_TYPES
        self.event_types = event_bus.EVENT_TYPES
        self._core = core
        self._subscriptions: list[_Subscription] = []
        self._mounted = False
        self._unloaded = False
        self._spawn: Callable[[Callable[[], None], str], Any] | None = None
        self.blueprints: list[Any] = []
        self.panels: list[Panel] = []
        self.cue_fields: list[CueField] = []
        self.pages: list[Page] = []
        self.settings_schema: list[Setting] = []
        self.flags: dict[str, Any] = {}
        self.services: list[Service] = []
        self.ai_providers: list[ai_providers.Provider] = []
        self.accent: Callable[[], Any] | None = None
        self.restore_hooks: list[Callable[[Mapping[str, bytes], dict], Any]] = []
        self.preshow_checks: list[PreshowCheck] = []
        self.clock_sources: list[ClockSource] = []
        self.audio_effects: list[AudioEffect] = []
        self.socket_handlers: dict[str, Callable[[Any], Any]] = {}
        self.connections: list[connections.Connection] = []
        self.triggers: dict[str, connections.Trigger] = {}      # by the extension's own id
        self.actions: list[connections.Action] = []
        self._secrets_seen: set[str] = set()

    # -- declarations -------------------------------------------------------

    def add_blueprint(self, blueprint: Any) -> None:
        """Mount a Flask blueprint under ``/api/ext/<name>``. Give it no
        url_prefix of its own (or a relative one)."""
        if not (hasattr(blueprint, "register") and hasattr(blueprint, "name")):
            raise ExtensionError("add_blueprint() needs a flask.Blueprint")
        self.blueprints.append(blueprint)

    def add_panel(self, panel_id: str, title: str, script: str, *, hint: str = "",
                  placement: str = "tab") -> None:
        """A piece of the UI. *script* is an ES module served by this
        extension (a path relative to ``/api/ext/<name>/``, or that absolute
        path) exporting ``mount(element, api)``. *placement* is one of
        :data:`PLACEMENTS`."""
        if placement not in PLACEMENTS:
            raise ExtensionError(f"panel placement must be one of {', '.join(PLACEMENTS)}")
        if not valid_name(panel_id):
            raise ExtensionError(f"bad panel id {panel_id!r}: use a-z, 0-9, - and _")
        tab_id = f"ext-{self.name}-{panel_id}"
        if any(p.id == tab_id for p in self.panels):
            raise ExtensionError(f"panel {panel_id!r} declared twice")
        title = " ".join(str(title or "").split())[:40]
        if not title:
            raise ExtensionError("a panel needs a title")
        self.panels.append(Panel(tab_id, self.name, title, self._own_url(script),
                                 " ".join(str(hint).split())[:80], placement))

    def add_cue_field(self, field_id: str, label: str, *, type: str = "text", options: str | None = None,
                      short: str = "", help: str = "", visible: Callable[[], Any] | None = None) -> None:
        """A field in the cue editor. What the user puts in it is stored in
        the cue as ``ext["<extension>"]["<field_id>"]``, a string; the core
        keeps it with the cue and never reads it. *type* is "text" or
        "choice". A choice reads its options from *options*, a route of this
        extension answering ``{"options": [...]}`` (strings, or
        ``{"value", "label"}``). *short* is the tag shown beside the value in
        the cue list. *visible*, when given, is asked each time the page
        reads the manifest: false leaves the field out (stored values stay)."""
        if not valid_name(field_id):
            raise ExtensionError(f"bad cue field id {field_id!r}: use a-z, 0-9, - and _")
        if any(f.field == field_id for f in self.cue_fields):
            raise ExtensionError(f"cue field {field_id!r} declared twice")
        if type not in CUE_FIELD_TYPES:
            raise ExtensionError(f"cue field type must be one of {', '.join(CUE_FIELD_TYPES)}")
        if type == "choice" and not options:
            raise ExtensionError("a choice cue field needs options=, a route of the extension")
        if type != "choice" and options:
            raise ExtensionError("options= is for a choice cue field")
        if visible is not None and not callable(visible):
            raise ExtensionError("visible= needs a callable")
        label = " ".join(str(label or "").split())[:40]
        if not label:
            raise ExtensionError("a cue field needs a label")
        short = " ".join(str(short or "").split())[:12] or label[:12]
        url = self._own_url(options, "cue field options route") if options else None
        self.cue_fields.append(CueField(field_id, self.name, label, type, short, url,
                                        " ".join(str(help or "").split())[:160], visible))

    def add_page(self, page_id: str, title: str, view: Callable[..., Any], *, hint: str = "") -> None:
        """A page of its own, outside the main UI: *view* is a Flask view
        function (no arguments) answering ``GET /ext/<name>/<page_id>``,
        usually with a full HTML document. The page sits behind the same
        login as the main page. Its scripts call the core's API and this
        extension's routes under ``/api/ext/<name>``."""
        if not valid_name(page_id):
            raise ExtensionError(f"bad page id {page_id!r}: use a-z, 0-9, - and _")
        if not callable(view):
            raise ExtensionError("a page needs a callable view")
        endpoint = page_id.replace("-", "_")
        if any(p.id.replace("-", "_") == endpoint for p in self.pages):
            raise ExtensionError(f"page {page_id!r} declared twice")
        title = " ".join(str(title or "").split())[:40]
        if not title:
            raise ExtensionError("a page needs a title")
        self.pages.append(Page(page_id, self.name, title, view, " ".join(str(hint).split())[:80]))

    def add_setting(self, key: str, *, label: str, type: str = "string", default: Any = None,
                    help: str = "") -> None:
        if not valid_name(key):
            raise ExtensionError(f"bad setting key {key!r}")
        if type not in SETTING_TYPES:
            raise ExtensionError(f"setting type must be one of {', '.join(SETTING_TYPES)}")
        if any(s.key == key for s in self.settings_schema):
            raise ExtensionError(f"setting {key!r} declared twice")
        if type == "secret" and default is not None:
            raise ExtensionError("a secret setting can't have a default: the page shows defaults")
        setting = Setting(key, str(label or key), type, default, str(help or ""))
        if default is not None:
            try:
                coerce_setting(setting, default)
            except ValueError as e:
                raise ExtensionError(f"default for {key!r}: {e}") from e
        self.settings_schema.append(setting)

    def add_flag(self, flag: str, value: bool | Callable[[], bool]) -> None:
        """A feature flag the UI reads as ``flags["<name>.<flag>"]``. A
        callable is evaluated on every ``GET /api/extensions``; if it raises,
        the flag reads false."""
        if not valid_name(flag):
            raise ExtensionError(f"bad flag name {flag!r}")
        self.flags[flag] = value

    def add_service(self, name: str, target: Callable[[], Any], *, native: bool = False) -> None:
        """A background loop started after the core runtime is up.

        ``native=False`` (the default) runs it as a green thread under
        eventlet: it must block only on things eventlet patches (sleep,
        sockets) or go through :meth:`run_blocking`. ``native=True`` runs it
        on a real OS thread: it must not touch green primitives (locks,
        queues, logging) and hands work back with :meth:`call_on_hub`.
        """
        if not valid_name(name):
            raise ExtensionError(f"bad service name {name!r}")
        if not callable(target):
            raise ExtensionError("a service needs a callable target")
        self.services.append(Service(name, target, native))

    # -- events -------------------------------------------------------------

    def on_event(self, types: str | Iterable[str],
                 callback: Callable[[str, dict], Any]) -> Callable[[], None]:
        """Call ``callback(event_type, data)`` once for every event of *types*
        (one name or several of :data:`event_bus.EVENT_TYPES`) the server
        publishes. Returns a function that ends the subscription.

        Calls come one at a time, in publish order, on a green thread of this
        subscription's own (docs/EXTENSIONS.md#events). Usable in
        ``register`` and later; hub side only. Delivery starts with the
        background services.
        """
        names = frozenset([types] if isinstance(types, str) else types)
        unknown = names - set(self.event_types)
        if unknown:
            raise ExtensionError(f"unknown event type: {', '.join(sorted(map(str, unknown)))}")
        if not names:
            raise ExtensionError("on_event() needs at least one event type")
        if not callable(callback):
            raise ExtensionError("on_event() needs a callable")
        if self._unloaded:
            raise ExtensionError(f"extension {self.name} is unloaded")
        sub = _Subscription(names, callback)
        self._subscriptions.append(sub)
        if self._mounted:
            self._listen(sub)

        def unsubscribe() -> None:
            if sub in self._subscriptions:
                self._subscriptions.remove(sub)
            if sub.listener is not None:
                sub.listener.close()
        return unsubscribe

    # The loader's side. Nothing is subscribed until the extension has loaded,
    # so a register() that raises leaves no callback behind.

    def _open_events(self) -> None:
        self._mounted = True
        for sub in self._subscriptions:
            self._listen(sub)

    def _start_events(self, spawn: Callable[[Callable[[], None], str], Any]) -> None:
        self._spawn = spawn
        for sub in list(self._subscriptions):
            self._run_listener(sub)

    def _close_events(self) -> None:
        self._unloaded = True
        subs, self._subscriptions = self._subscriptions, []
        for sub in subs:
            if sub.listener is not None:
                sub.listener.close()

    def _listen(self, sub: _Subscription) -> None:
        sub.listener = event_bus.Listener(self._core.events, sub.types, sub.callback, self._report_event)
        self._run_listener(sub)

    def _run_listener(self, sub: _Subscription) -> None:
        if self._spawn is None or sub.listener is None or sub.running:
            return
        sub.running = True
        try:
            self._spawn(sub.listener.run, f"ext-{self.name}-events")
        except Exception as e:
            sub.listener.close()
            _log(self._core, "error", "extension_events_start_failed", extension=self.name, error=_describe(e))

    def _report_event(self, problem: str, **fields: Any) -> None:
        level = "error" if problem == "failed" else "warning"
        _log(self._core, level, f"extension_event_{problem}", extension=self.name, **fields)

    # -- AI providers -------------------------------------------------------

    def add_ai_provider(self, name: str, *, label: str, wire: str,
                        endpoint: Callable[[], str],
                        headers: Callable[[str], Mapping[str, str]],
                        available: Callable[[], bool],
                        tools: bool = True,
                        model: str | Callable[[str], str] | None = None,
                        meta: Callable[[list], dict] | None = None) -> None:
        """A place the core can send its AI requests, shown as
        ``<extension>.<name>``. By default it goes ahead of the user's own
        key in the chain; docs/EXTENSIONS.md#ai-providers has the rules.

        *wire* is a format the core speaks: ``anthropic-messages`` or
        ``openai-chat``. *endpoint* returns the URL and *headers* (given the
        purpose) the request headers. *available* says whether to try it at
        all and must not use the network. *model* is the model to ask for;
        None means the user's configured one. *meta* gets the reply headers
        (one mapping per request) and returns what the UI may show, with a
        line of text under ``"text"``.
        """
        if not valid_name(name):
            raise ExtensionError(f"bad provider name {name!r}: use a-z, 0-9, - and _")
        if wire not in ai_providers.EXTENSION_WIRES:
            raise ExtensionError(f"wire must be one of {', '.join(ai_providers.EXTENSION_WIRES)}")
        for arg, value in (("endpoint", endpoint), ("headers", headers), ("available", available)):
            if not callable(value):
                raise ExtensionError(f"{arg} must be a function")
        if not (model is None or isinstance(model, str) or callable(model)):
            raise ExtensionError("model must be a model ID, a function of the purpose, or None")
        if meta is not None and not callable(meta):
            raise ExtensionError("meta must be a function")
        label = " ".join(str(label or "").split())[:40]
        if not label:
            raise ExtensionError("a provider needs a label")
        provider_id = f"{self.name}.{name}"
        if any(p.id == provider_id for p in self.ai_providers):
            raise ExtensionError(f"provider {name!r} declared twice")
        self.ai_providers.append(ai_providers.Provider(
            provider_id, label, wire, endpoint, headers, available, tools=bool(tools), model=model, meta=meta))

    def add_accent(self, provider: Callable[[], Any]) -> None:
        """The install's accent colour, decided while the server runs.
        *provider* is called each time the server renders a page and returns
        ``"#rrggbb"`` (or ``"#rgb"``), or None to leave ``BRAND_ACCENT`` in
        charge. It runs on the request's greenlet: keep it to memory, no
        network and no disk. One per extension."""
        if not callable(provider):
            raise ExtensionError("add_accent() needs a function")
        if self.accent is not None:
            raise ExtensionError("accent declared twice")
        self.accent = provider

    def on_restore(self, fn: Callable[[Mapping[str, bytes], dict], Any]) -> None:
        """Call ``fn(members, manifest)`` during every snapshot restore, after
        the core has written the snapshot's files and before QLC+ restarts.
        *members* maps member name → bytes (read-only), as validated;
        *manifest* is the snapshot's manifest. Use it to put back files of
        your own that the snapshot doesn't carry. It runs on the hub, in the
        restore request: keep it short or use :meth:`run_blocking`. Raising
        is logged and reported in the restore's answer; the restore carries
        on."""
        if not callable(fn):
            raise ExtensionError("on_restore() needs a function")
        self.restore_hooks.append(fn)

    def add_preshow_check(self, fn: Callable[[], Any], *, label: str | None = None) -> None:
        """A line in the pre-show check. ``fn()`` returns ``(status,
        message)``, status one of ok, warn, fail or skip. It is shown as a
        warning at most: "fail" counts as "warn", so an extension never makes
        the check say the show isn't ready. It runs on the hub each time the
        check runs, beside the other extensions' checks: answer from memory
        or quickly. One that hasn't answered within a second shows as a
        warning ("Didn't answer within 1 s"), and so does raising."""
        if not callable(fn):
            raise ExtensionError("add_preshow_check() needs a function")
        label = " ".join(str(label or self.name).split())[:40] or self.name
        check_id = f"ext-{self.name}-{len(self.preshow_checks) + 1}"
        self.preshow_checks.append(PreshowCheck(check_id, self.name, label, fn))

    def add_clock_source(self, source_id: str, label: str, *, snapshot: Callable[[], Any]) -> str:
        """A tempo source, listed on the Audio tab beside MIDI clock, the mic,
        tap tempo and a fixed BPM. ``snapshot()`` returns what it hears now,
        ``{"bpm": 128.0, "beat_at": t, "confidence": 0.9}``: *beat_at* is when
        a recent beat fell, on ``time.monotonic()``; *confidence* is 0 to 1.
        None, or a confidence of 0, means it isn't there, and the next source
        in the user's order takes over. It runs on the hub about four times a
        second: answer from memory. Returns the source's full id,
        ``<extension>.<id>``."""
        if not valid_name(source_id):
            raise ExtensionError(f"bad clock source id {source_id!r}: use a-z, 0-9, - and _")
        if not callable(snapshot):
            raise ExtensionError("add_clock_source() needs snapshot=, a function")
        label = " ".join(str(label or "").split())[:40]
        if not label:
            raise ExtensionError("a clock source needs a label")
        full = f"{self.name}.{source_id}"
        if any(s.id == full for s in self.clock_sources):
            raise ExtensionError(f"clock source {source_id!r} declared twice")
        self.clock_sources.append(ClockSource(full, self.name, label, snapshot))
        return full

    def add_audio_effect(self, effect_id: str, label: str, *, start: Callable[[dict, dict], Any],
                         frame: Callable[[Any, dict, float], Any],
                         parse: Callable[[dict], Any] | None = None, hint: str = "") -> str:
        """An audio-reactive effect, picked on the Audio tab, in cues and
        through ``/api/audio/enable`` as ``{"effect": "<extension>.<id>",
        "options": {...}}``. Returns that full id.

        ``parse(options)`` checks the options and returns ``(options,
        error)`` (or just the options); without it any object is taken.
        ``start(options, rig)`` runs once when the effect starts, on the hub:
        *rig* is ``{"fixtures": [...], "groups": {name: [fixture ids]},
        "base": {channel: value}}``, each fixture ``{"id", "name", "groups",
        "rgb": (r, g, b) channels or None, "dimmer", "brightness": [...],
        "strobe"}`` (absolute DMX channels), only the fixtures the effect
        targets. Whatever it returns is the effect's state. Raising refuses
        the start with the error.

        ``frame(state, audio, now_ms)`` runs about 33 times a second **on the
        QLC+ loop thread**: return ``[(channel, value), ...]`` for the
        channels to set this frame. *audio* is :meth:`audio_snapshot`'s dict;
        *now_ms* the effect clock in ms. Keep it quick and pure: no locks,
        queues, logging, sleeping or ``call_core`` (see threads). Channels
        outside the targeted fixtures are ignored; a channel left out keeps
        the value sent last. An effect whose frame keeps raising is stopped.
        The core still applies the "when the music stops" look on top, and
        puts the look underneath back when the effect stops."""
        full = self._own_id("audio effect", effect_id, (e.id for e in self.audio_effects))
        label = self._label("an audio effect needs a label", label)
        for arg, fn in (("start", start), ("frame", frame)):
            if not callable(fn):
                raise ExtensionError(f"add_audio_effect() needs {arg}=, a function")
        if parse is not None and not callable(parse):
            raise ExtensionError("parse= needs a function")
        hint = " ".join(str(hint or "").split())[:300]
        self.audio_effects.append(AudioEffect(full, self.name, label, hint, start, frame, parse))
        return full

    def audio_snapshot(self) -> dict:
        """The mic's readings now, as a plain dict. Safe from any thread and
        cheap (it reads values the capture thread keeps current):

        ``on`` (capture running), ``sound`` (the latest audio got past the
        noise gate), ``level`` (0–1 loudness, auto-gained), ``rms`` (raw
        RMS, not gained: for loudness over minutes), ``bands``
        (``{"low", "mid", "high"}`` 0–1), ``tone`` (0 bass-heavy to 1
        bright, smoothed over seconds), ``onset`` (the last hit: ``{"at_ms",
        "kind", "strength"}``, ``at_ms`` a time of day: a new value is a new
        hit), ``treble_hit_ms`` (the last sharp rise in the treble: hi-hats,
        shakers; a time of day like ``at_ms``), ``beat`` (``{"position",
        "bpm", "confidence"}``: *position*
        counts beats on the beat clock, already the beat offset ahead of the
        sound; None without a beat), ``bar`` (``{"offset", "source"}``: which
        beat of the bar is the one), and ``time`` (the effect clock, s)."""
        if self._core.audio is None:
            raise ExtensionError("this server doesn't offer audio readings")
        return self._core.audio()

    def add_socket_handler(self, event: str, fn: Callable[[Any], Any]) -> str:
        """Answer a Socket.IO message. The event is ``ext.<name>.<event>``
        (returned); ``fn(data)`` runs on the hub and its return value (JSON)
        is the acknowledgement. The connection is already signed in, as for
        every Socket.IO event. Raising answers ``{"success": false,
        "error": ...}`` and is logged."""
        if not valid_name(event):
            raise ExtensionError(f"bad socket event {event!r}: use a-z, 0-9, - and _")
        if not callable(fn):
            raise ExtensionError("add_socket_handler() needs a function")
        full = socket_event_name(self.name, event)
        if full in self.socket_handlers:
            raise ExtensionError(f"socket event {event!r} declared twice")
        self.socket_handlers[full] = fn
        return full

    def _socket_handler(self, event: str, fn: Callable[[Any], Any]) -> Callable[..., Any]:
        def handle(*args: Any) -> Any:
            if self._unloaded:
                return {"success": False, "error": f"extension {self.name} is unloaded"}
            try:
                return fn(args[0] if args else None)
            except BaseException as e:
                if _must_propagate(e):
                    raise
                _log(self._core, "error", "extension_socket_failed", extension=self.name,
                     socket_event=event, error=_describe(e))
                return {"success": False, "error": _describe(e)}
        return handle

    # -- connections, triggers and actions ----------------------------------

    def add_connection(self, connection_id: str, title: str, *, status: Callable[[], Any] | None = None,
                       settings: Iterable[str] = (),
                       pair: Callable[[], Any] | None = None) -> connections.ConnectionHandle:
        """A card on the Connections page, for an app or a device.

        *status* returns the state (one of :data:`connections.STATES`), or
        ``(state, detail)``. It runs on the hub whenever the page refreshes:
        answer from memory. *settings* names settings of this extension,
        declared before with :meth:`add_setting`, to edit on the card. *pair*
        is called when the user presses Pair and returns ``(ok, message)``.

        Returns a handle whose ``received()`` and ``sent()`` note the
        messages that went over the connection, for the card to show."""
        full = self._own_id("connection", connection_id, (c.id for c in self.connections))
        title = self._label("a connection needs a title", title)
        for arg, fn in (("status", status), ("pair", pair)):
            if fn is not None and not callable(fn):
                raise ExtensionError(f"{arg}= needs a callable")
        keys = tuple([settings] if isinstance(settings, str) else settings)
        for key in keys:
            if not any(s.key == key for s in self.settings_schema):
                raise ExtensionError(f"connection {connection_id!r} names the setting {key!r}: "
                                     "declare it with add_setting() first")
        connection = connections.Connection(full, self.name or None, title, status, keys, pair)
        self.connections.append(connection)
        return connections.ConnectionHandle(connection, self._core.call_on_hub)

    def add_trigger(self, trigger_id: str, label: str, *, params: Iterable[Mapping[str, Any]] | None = None,
                    connection: str | None = None) -> None:
        """Something that can happen ("Scene changed"), which
        :meth:`fire_trigger` then reports. *params* lists the values it
        carries: ``{"id", "label", "type"}``, type one of
        :data:`connections.PARAM_TYPES`. *connection* is the id of the
        connection of this extension it belongs to."""
        full = self._own_id("trigger", trigger_id, (t.id for t in self.triggers.values()))
        self.triggers[trigger_id] = connections.Trigger(
            full, self.name or None, self._label("a trigger needs a label", label),
            self._params(params), self._own_connection(connection))

    def fire_trigger(self, trigger_id: str, /, **values: Any) -> None:
        """Say that a declared trigger happened, with its values. One that is
        left out, or None, wasn't known. Safe from any thread. Raises
        ExtensionError for an undeclared trigger or value, or a value of the
        wrong type; nothing a listener does reaches the caller."""
        trigger = self.triggers.get(trigger_id)
        if trigger is None:
            raise ExtensionError(f"unknown trigger {trigger_id!r}: declare it with add_trigger()")
        if not self._mounted:
            raise ExtensionError("fire_trigger() is for after register(), once the extension has loaded")
        try:
            values = connections.clean_values(trigger.params, values)
        except ValueError as e:
            raise ExtensionError(f"trigger {trigger_id!r}: {e}") from e
        if not self._unloaded:
            self._core.call_on_hub(self._fired, trigger, values, time.time())

    def _fired(self, trigger: connections.Trigger, values: dict, at: float) -> None:
        self._core.triggers.publish(trigger.record(values, at), lambda e: _log(
            self._core, "error", "trigger_listener_failed", trigger=trigger.id, error=_describe(e)))

    def add_action(self, action_id: str, label: str, *, run: Callable[[dict], Any],
                   params: Iterable[Mapping[str, Any]] | None = None, connection: str | None = None) -> None:
        """Something that can be done ("Switch scene"). ``run(values)`` does
        it, given a dict of its *params* (as in :meth:`add_trigger`), when a
        trigger bound to it fires or the trigger editor's Test is pressed:
        on the hub, in a worker of its own, with ``ACTION_TIMEOUT_S`` to
        finish. Return ``(ok, message)`` to say how it went; anything else
        that doesn't raise counts as done."""
        full = self._own_id("action", action_id, (a.id for a in self.actions))
        label = self._label("an action needs a label", label)
        if not callable(run):
            raise ExtensionError("add_action() needs run=, a function")
        self.actions.append(connections.Action(full, self.name or None, label, run, self._params(params),
                                               self._own_connection(connection)))

    def _own_id(self, kind: str, own_id: str, taken: Iterable[str]) -> str:
        if not isinstance(own_id, str) or not valid_name(own_id):
            raise ExtensionError(f"bad {kind} id {own_id!r}: use a-z, 0-9, - and _")
        full = connections.full_id(self.name, own_id)
        if full in taken:
            raise ExtensionError(f"{kind} {own_id!r} declared twice")
        return full

    def _own_connection(self, own_id: str | None) -> str | None:
        if own_id is None:
            return None
        full = connections.full_id(self.name, str(own_id))
        if not any(c.id == full for c in self.connections):
            raise ExtensionError(f"no connection {own_id!r}: declare it with add_connection() first")
        return full

    @staticmethod
    def _label(problem: str, text: Any) -> str:
        label = " ".join(str(text or "").split())[:40]
        if not label:
            raise ExtensionError(problem)
        return label

    @staticmethod
    def _params(params: Iterable[Mapping[str, Any]] | None) -> tuple[connections.Param, ...]:
        try:
            return connections.parse_params(params)
        except (TypeError, ValueError) as e:
            raise ExtensionError(str(e)) from e

    def _strike(self) -> Callable[[str], str]:
        """Takes the extension's secrets out of a text: every value its
        secret settings have had since the server started, since a message
        kept from before a change may hold the old one."""
        keys = [s.key for s in self.settings_schema if s.type == "secret"]
        if not keys:
            return str
        values = self.settings()
        self._secrets_seen.update(v for k in keys if (v := values[k]))
        return redact.Redactor(redact.secret_values(*({"secret": v} for v in self._secrets_seen))).known

    # -- facilities ---------------------------------------------------------

    @property
    def data_dir(self) -> Path:
        """This extension's own folder for its files (created on first use)."""
        path = self._core.data_dir / self.name
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def paths(self) -> Paths:
        """Where the show's files are: :class:`Paths`. Read them, never write
        them; the core's API is the way to change the show."""
        if self._core.paths is None:
            raise ExtensionError("paths aren't available on this server")
        return Paths.from_mapping(self._core.paths())

    def snapshot_bytes(self, file: str) -> bytes:
        """The bytes of a saved snapshot, by its file name (as the
        ``snapshot_saved`` event and ``GET /api/snapshots`` give it). Raises
        ExtensionError for a name that isn't a snapshot's, FileNotFoundError
        when it isn't there."""
        if not isinstance(file, str) or not show_snapshot.safe_file(file):
            raise ExtensionError(f"not a snapshot file name: {file!r}")
        return (self.paths.snapshot_dir / file).read_bytes()

    def snapshot(self, name: str, note: str = "", keep: bool = False) -> bytes:
        """Snapshot the show as it is now and return the zip's bytes, the
        same file ``POST /api/snapshots`` saves. With ``keep=False`` (the
        default) nothing is written, so it doesn't show in the user's list;
        ``keep=True`` saves it there too (and publishes ``snapshot_saved``).
        Hub side only. Raises ExtensionError for a bad name or note, and
        FileNotFoundError when there is no workspace yet."""
        if self._core.snapshot is None:
            raise ExtensionError("snapshots aren't available on this server")
        err = show_snapshot.text_error(name, note)
        name = show_snapshot.clean_name(name)
        if err or not name:
            raise ExtensionError(err or "a snapshot needs a name")
        return self._core.snapshot(name, show_snapshot.clean_note(note), bool(keep))

    def clock_status(self) -> dict:
        """The clock check from the pre-show check and Diagnostics: ``status``
        (ok, warn, fail or skip), ``detail``, and ``info`` (what timedatectl
        said: whether NTP is synchronised, the time zone), or None where it
        can't be read. It may run a short command: hub side, not per frame."""
        if self._core.clock_status is None:
            raise ExtensionError("the clock check isn't available on this server")
        return self._core.clock_status()

    def listen_midi_timecode(self, port: str | None, sink: Any = None) -> None:
        """Hear MIDI timecode on the MIDI input called *port* (a name from
        ``GET /api/midi/devices``; the number ALSA adds may change): its
        quarter-frames (``0xF1 nn``) and SysEx messages, a full-frame locate
        among them, reach ``sink.message(data, t)`` with *t* on
        ``time.monotonic()``. That runs on the MIDI library's own thread up to
        120 times a second, so store and return: no hub calls, no locks the
        hub holds, no logging. ``sink.reset()`` is called when the port goes
        or another is chosen. One port and one sink for the whole server: the
        last call wins. None stops it."""
        if self._core.midi_timecode is None:
            raise ExtensionError("MIDI timecode isn't available on this server")
        if sink is not None and not (callable(getattr(sink, "message", None))
                                     and callable(getattr(sink, "reset", None))):
            raise ExtensionError("listen_midi_timecode() needs a sink with message(data, t) and reset()")
        self._core.midi_timecode(port if sink is not None else None, sink)

    @property
    def log(self) -> Any:
        log = self._core.log
        return log.bind(extension=self.name) if hasattr(log, "bind") else log

    def settings(self) -> dict[str, Any]:
        """Current setting values (defaults for anything not saved)."""
        return merge_settings(self.settings_schema, read_json(settings_path(self._core.data_dir, self.name)))

    def call_core(self, method: str, path: str, body: dict | None = None) -> dict:
        """Call the core's own API in-process, e.g.
        ``ctx.call_core("POST", "/api/blackout", {})``. GET, POST, PUT, PATCH
        and DELETE. The result is the response's JSON object with the HTTP
        status added as ``status_code``; a route that answers with a JSON
        list returns the list. Hub side only."""
        return self._core.call_core(method, path, body)

    def ai_messages(self, purpose: str, *, messages: list, system: str | None = None,
                    tools: list | None = None, max_tokens: int = 4096, tool_choice: str | None = None,
                    stream: bool = False, timeout: float = 120, schema: dict | None = None) -> dict:
        """One AI request through the core's provider chain. Hub side only;
        never raises. *messages* and *tools* are in the Anthropic shape
        whichever provider answers, and tools are not run for you.

        *schema* (``{"name": ..., "schema": {...}}``) asks for a reply that is
        a JSON document of that shape, through the provider's own structured
        output parameter; the result then also has ``parsed``, the JSON
        object (None when the text isn't one). Providers without such a
        parameter are skipped, never asked for JSON in the prompt.

        Returns ``{"success": True, "content", "stop_reason", "usage",
        "model", "provider", "provider_meta", "attempts"}``, or
        ``{"success": False, "error", "status", "attempts"}``.
        """
        extra = {"schema": schema} if schema is not None else {}
        return self._core.ai_messages(purpose, messages=messages, system=system, tools=tools,
                                      max_tokens=max_tokens, tool_choice=tool_choice, stream=stream,
                                      timeout=timeout, **extra)

    def call_on_hub(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        self._core.call_on_hub(fn, *args, **kwargs)

    def run_blocking(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a blocking call (C library, CPU work, non-patched I/O) off
        the hub and wait for it without freezing the other greenlets."""
        return self._core.run_blocking(fn, *args, **kwargs)

    def _own_url(self, script: str, what: str = "panel script") -> str:
        script = str(script or "").strip()
        if not script or ".." in script or "//" in script or ":" in script or "\\" in script:
            raise ExtensionError(f"bad {what} {script!r}: use a path under {self.url_prefix}/")
        if script.startswith("/"):
            if not script.startswith(self.url_prefix + "/"):
                raise ExtensionError(f"{what} must be served under {self.url_prefix}/")
            return script
        return f"{self.url_prefix}/{script}"


def settings_path(data_dir: Path, name: str) -> Path:
    return data_dir / f"{name}.settings.json"


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

@dataclass
class ExtensionRecord:
    name: str
    status: str
    package: str | None = None
    version: str | None = None
    error: str | None = None
    load_ms: int | None = None
    context: ExtensionContext | None = field(default=None, repr=False)

    def to_json(self) -> dict[str, Any]:
        ctx = self.context
        return {
            "name": self.name, "package": self.package, "version": self.version,
            "status": self.status, "error": self.error, "load_ms": self.load_ms,
            "panels": [p.id for p in ctx.panels] if ctx else [],
            "pages": [p.path for p in ctx.pages] if ctx else [],
            "settings": [s.to_json() for s in ctx.settings_schema] if ctx else [],
            "services": [s.to_json() for s in ctx.services] if ctx else [],
            "ai_providers": [p.id for p in ctx.ai_providers] if ctx else [],
            "accent": bool(ctx and ctx.accent),
            "restore_hooks": len(ctx.restore_hooks) if ctx else 0,
            "preshow_checks": [c.id for c in ctx.preshow_checks] if ctx else [],
            "clock_sources": [s.id for s in ctx.clock_sources] if ctx else [],
            "audio_effects": [e.id for e in ctx.audio_effects] if ctx else [],
            "socket_events": sorted(ctx.socket_handlers) if ctx else [],
            "connections": [c.id for c in ctx.connections] if ctx else [],
            "triggers": [t.id for t in ctx.triggers.values()] if ctx else [],
            "actions": [a.id for a in ctx.actions] if ctx else [],
        }


def _log(core: Core, level: str, event: str, **kw: Any) -> None:
    fn = getattr(core.log, level, None)
    if fn is None:
        return
    try:
        fn(event, **kw)
    except Exception:
        pass


def load_one(ep: Any, core: Core, disabled: frozenset[str], seen: set[str],
             mount: Callable[[ExtensionContext], None]) -> ExtensionRecord:
    """Load, register and mount one entry point. Never raises (except
    KeyboardInterrupt)."""
    name = str(getattr(ep, "name", "") or "").strip().lower()
    package, version = _dist_info(ep)
    rec = ExtensionRecord(name or "?", STATUS_FAILED, package, version)
    if not valid_name(name):
        rec.error = "invalid extension name (use a-z, 0-9, - and _, at most 32 characters)"
        return rec
    if name in seen:
        rec.error = "another installed extension already uses this name"
        return rec
    seen.add(name)
    if name in disabled:
        rec.status = STATUS_DISABLED
        return rec

    try:
        obj = ep.load()
    except KeyboardInterrupt:
        raise
    except BaseException as e:  # ImportError, SyntaxError, SystemExit, ...
        rec.error = f"import failed: {_describe(e)}"
        _log(core, "error", "extension_import_failed", extension=name, error=rec.error)
        return rec

    register = _resolve_register(obj)
    if register is None:
        rec.error = "entry point is neither a register(ctx) function nor a module with one"
        return rec
    required = _required_api(obj)
    if not api_compatible(required):
        rec.error = f"built for extension API {required!r}; this server provides {API_VERSION}"
        return rec

    ctx = ExtensionContext(name, core)
    started = time.monotonic()
    try:
        register(ctx)
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        rec.error = f"register() failed: {_describe(e)}"
        _log(core, "error", "extension_register_failed", extension=name, error=rec.error)
        return rec
    elapsed = time.monotonic() - started
    rec.load_ms = round(elapsed * 1000)
    if elapsed > SLOW_REGISTER_S:
        _log(core, "warning", "extension_register_slow", extension=name, ms=rec.load_ms)

    if ctx.socket_handlers and core.socket_on is None:
        rec.error = "this server can't add Socket.IO handlers"
        return rec
    try:
        mount(ctx)
    except Exception as e:
        rec.error = f"could not mount routes: {_describe(e)}"
        _log(core, "error", "extension_mount_failed", extension=name, error=rec.error)
        return rec
    for event, fn in ctx.socket_handlers.items():
        core.socket_on(event, ctx._socket_handler(event, fn))

    ctx._open_events()
    rec.status, rec.context = STATUS_LOADED, ctx
    _log(core, "info", "extension_loaded", extension=name, version=version, ms=rec.load_ms)
    return rec


def flask_mount(app: Any) -> Callable[[ExtensionContext], None]:
    """Mount an extension's blueprints on *app* in one step: they are nested
    in a single parent blueprint at ``/api/ext/<name>``, so a clash fails
    the whole extension before any of its routes exist. Its pages go in a
    second blueprint at ``/ext/<name>``, checked in the same step."""
    def mount(ctx: ExtensionContext) -> None:
        if not ctx.blueprints and not ctx.pages:
            return
        from flask import Blueprint

        # Flask registers nested blueprints one at a time, so a clash found
        # halfway would leave some routes behind. Check names first.
        base = ctx.name.replace('-', '_')
        parent_name, pages_name = f"ext_{base}", f"extpage_{base}"
        for taken in (parent_name, pages_name):
            if taken in app.blueprints:
                raise ExtensionError(f"blueprint {taken!r} is already registered")
        names = [bp.name for bp in ctx.blueprints]
        if len(set(names)) != len(names):
            raise ExtensionError(f"two blueprints share a name: {', '.join(sorted(names))}")
        parent = None
        if ctx.blueprints:
            parent = Blueprint(parent_name, __name__, url_prefix=ctx.url_prefix)
            for bp in ctx.blueprints:
                parent.register_blueprint(bp)
        pages = None
        if ctx.pages:
            pages = Blueprint(pages_name, __name__, url_prefix=f"{PAGE_PREFIX}/{ctx.name}")
            for page in ctx.pages:
                pages.add_url_rule(f"/{page.id}", endpoint=page.id.replace("-", "_"),
                                   view_func=page.view, methods=["GET"])
        if parent is not None:
            app.register_blueprint(parent)
        if pages is not None:
            app.register_blueprint(pages)
    return mount


class Registry:
    """What was loaded, for the API and for init_runtime."""

    def __init__(self, records: list[ExtensionRecord], core: Core, enabled: bool = True):
        self.records = records
        self.core = core
        self.enabled = enabled
        self._services_started = False
        self._accent_failed: set[str] = set()
        self._builtin = ExtensionContext("", core)
        self._builtin._open_events()

    @property
    def builtin(self) -> ExtensionContext:
        """The context the core declares its own connections and triggers
        on, with the calls extensions use. Only those calls apply: nothing
        else declared on it is mounted."""
        return self._builtin

    @property
    def loaded(self) -> list[ExtensionRecord]:
        return [r for r in self.records if r.status == STATUS_LOADED]

    def get(self, name: str) -> ExtensionRecord | None:
        return next((r for r in self.records if r.name == name), None)

    def ai_providers(self) -> list[ai_providers.Provider]:
        return [p for r in self.loaded for p in r.context.ai_providers]

    def clock_sources(self) -> list[ClockSource]:
        return [s for r in self.loaded for s in r.context.clock_sources]

    def audio_effects(self) -> list[AudioEffect]:
        return [e for r in self.loaded for e in r.context.audio_effects]

    def accent(self, normalise: Callable[[Any], str | None]) -> str | None:
        """The accent an extension sets, normalised by *normalise* (which
        returns None for anything it won't use), or None. The first loaded
        extension whose provider gives a usable colour wins; one that raises
        is skipped, and logged the first time."""
        for rec in self.loaded:
            provider = rec.context.accent
            if provider is None:
                continue
            try:
                colour = normalise(provider())
            except BaseException as e:
                if _must_propagate(e):
                    raise
                if rec.name not in self._accent_failed:
                    self._accent_failed.add(rec.name)
                    _log(self.core, "warning", "extension_accent_failed",
                         extension=rec.name, error=_describe(e))
                continue
            if colour:
                return colour
        return None

    def cue_fields(self) -> list[dict]:
        """The cue editor's extension fields, in load order. A field whose
        *visible* is false, or raises, is left out."""
        out: list[dict] = []
        for rec in self.loaded:
            for cue_field in rec.context.cue_fields:
                if cue_field.visible is not None:
                    try:
                        if not cue_field.visible():
                            continue
                    except BaseException as e:
                        if _must_propagate(e):
                            raise
                        continue
                out.append(cue_field.to_json())
        return out

    def flags(self) -> dict[str, bool]:
        out: dict[str, bool] = {}
        for rec in self.loaded:
            for flag, value in rec.context.flags.items():
                try:
                    out[f"{rec.name}.{flag}"] = bool(value() if callable(value) else value)
                except BaseException as e:
                    if _must_propagate(e):
                        raise
                    out[f"{rec.name}.{flag}"] = False
        return out

    def manifest(self) -> dict[str, Any]:
        """``GET /api/extensions``: everything the page needs. With nothing
        installed: no extensions, no panels, no flags."""
        return {
            "api_version": API_VERSION,
            "enabled": self.enabled,
            "extensions": [r.to_json() for r in self.records],
            "panels": [p.to_json() for r in self.loaded for p in r.context.panels],
            "pages": [p.to_json() for r in self.loaded for p in r.context.pages],
            "cue_fields": self.cue_fields(),
            "flags": self.flags(),
        }

    def run_restore_hooks(self, members: Mapping[str, bytes], manifest: Mapping[str, Any],
                          timeout: float = RESTORE_HOOK_TIMEOUT_S) -> list[dict]:
        """Call every loaded extension's restore hooks, in load order. Each
        gets a read-only view of *members* and its own copy of *manifest*,
        and *timeout* seconds (Core.call_all: on the Pi one that hasn't
        answered is stopped). Returns one ``{"extension", "ok", "error"}``
        per hook; never raises."""
        view = types.MappingProxyType(dict(members))
        out = []
        for rec in self.loaded:
            for fn in rec.context.restore_hooks:
                copy = json.loads(json.dumps(manifest, default=str))
                result = list(self.core.call_all([lambda fn=fn, copy=copy: fn(view, copy)], timeout))
                outcome, value = (result or [("timeout", None)])[0]
                if outcome == "ok":
                    out.append({"extension": rec.name, "ok": True, "error": None})
                    continue
                error = (f"Didn't finish within {timeout:g} s" if outcome == "timeout"
                         else _describe(value))
                out.append({"extension": rec.name, "ok": False, "error": error})
                _log(self.core, "error", "extension_restore_hook_failed",
                     extension=rec.name, error=error)
        return out

    def preshow_lines(self, timeout: float = PRESHOW_CHECK_TIMEOUT_S) -> list[dict]:
        """The pre-show check's lines from loaded extensions; never raises.
        The checks run side by side (Core.call_all), and one that hasn't
        answered within *timeout* seconds is a warning that says so."""
        checks = [check for rec in self.loaded for check in rec.context.preshow_checks]
        if not checks:
            return []
        results = list(self.core.call_all([check.fn for check in checks], timeout))
        results = (results + [("timeout", None)] * len(checks))[:len(checks)]   # a short answer: no reply
        lines = []
        for check, (outcome, value) in zip(checks, results, strict=True):
            if outcome == "ok":
                try:
                    lines.append(preshow_line(check, value))
                    continue
                except Exception as e:   # noqa: BLE001 - str() of what it returned raised
                    outcome, value = "error", e
            detail = (f"Didn't answer within {timeout:g} s" if outcome == "timeout"
                      else f"The check failed: {_describe(value)}")
            lines.append({"id": check.id, "label": check.label, "status": "warn",
                          "detail": detail[:MAX_PRESHOW_DETAIL], "extension": check.extension})
        return lines

    def _connection_contexts(self) -> list[ExtensionContext]:
        return [self._builtin] + [r.context for r in self.loaded if not r.context._unloaded]

    def find_triggers(self) -> dict[str, connections.Trigger]:
        """Every declared trigger by its full id, built-in ones first."""
        return {t.id: t for ctx in self._connection_contexts() for t in ctx.triggers.values()}

    def strike(self, extension: str | None) -> Callable[[str], str]:
        """What takes *extension*'s secrets out of a text (None: the core's
        own, which has none). Never raises: unknown is left as it is."""
        ctx = next((c for c in self._connection_contexts() if (c.name or None) == extension), None)
        try:
            return ctx._strike() if ctx is not None else str
        except Exception:   # noqa: BLE001 - its settings can't be read: hide what could be one
            return lambda text: "(hidden: the extension's settings couldn't be read)" if text else text

    def find_actions(self) -> dict[str, connections.Action]:
        """Every declared action by its full id, built-in ones first."""
        return {a.id: a for ctx in self._connection_contexts() for a in ctx.actions}

    def connections_view(self, timeout: float = connections.STATUS_TIMEOUT_S) -> dict[str, list]:
        """``GET /api/connections``: every connection with its state and last
        messages, every trigger with when it last fired, and every action;
        built-in ones first. Never raises. The statuses run side by side
        (Core.call_all). One that hasn't answered within *timeout* seconds
        shows as an error and is left alone for a while."""
        contexts = self._connection_contexts()
        now = time.monotonic()
        asked = [c for ctx in contexts for c in ctx.connections if c.asks_at(now)]
        results = list(self.core.call_all([c.status for c in asked], timeout)) if asked else []
        results = (results + [("timeout", None)] * len(asked))[:len(asked)]
        answers: dict[str, tuple[str, str]] = {}
        for conn, (outcome, value) in zip(asked, results, strict=True):
            conn.answered(time.monotonic(), outcome == "timeout")
            if outcome == "ok":
                try:
                    answers[conn.id] = connections.read_status(value)
                    continue
                except Exception as e:   # noqa: BLE001 - whatever it returned, a mapping of its own say
                    outcome, value = "error", e
            if outcome == "error":
                answers[conn.id] = ("error", f"The status failed: {_describe(value)}")
        silent = ("error", f"Didn't answer within {timeout:g} s")
        none = (connections.UNKNOWN_STATE, "")
        out: dict[str, list] = {"connections": [], "triggers": [], "actions": []}
        for ctx in contexts:
            strike = ctx._strike()
            out["connections"] += [c.to_json(*answers.get(c.id, silent if c.status else none), strike)
                                   for c in ctx.connections]
            out["triggers"] += [t.to_json(strike) for t in ctx.triggers.values()]
            out["actions"] += [a.to_json() for a in ctx.actions]
        return out

    def pair_connection(self, connection_id: str, timeout: float = PAIR_TIMEOUT_S) -> tuple[int, dict]:
        """Run a connection's pairing once. (HTTP status, answer); never
        raises. One at a time per connection."""
        ctx, conn = next(((ctx, c) for ctx in self._connection_contexts() for c in ctx.connections
                          if c.id == connection_id), (None, None))
        if conn is None or conn.pair is None:
            return 404, {"success": False, "error": f"No connection to pair named {connection_id}"}
        if conn.pairing:
            return 409, {"success": False, "error": "Already pairing"}
        conn.pairing = True
        try:
            results = list(self.core.call_all([conn.pair], timeout))
            outcome, value = results[0] if results else ("timeout", None)
            if outcome == "ok":
                ok, message = connections.read_pair_result(value)
            else:
                ok, message = False, (f"Didn't finish within {timeout:g} s" if outcome == "timeout"
                                      else f"The pairing failed: {_describe(value)}")
        except Exception as e:   # noqa: BLE001 - what it returned couldn't be read
            ok, message = False, f"The pairing failed: {_describe(e)}"
        finally:
            conn.pairing = False
        message = connections.one_line(ctx._strike()(message))
        return 200, {"success": True, "message": message} if ok else {"success": False, "error": message}

    def settings(self, name: str) -> tuple[list[Setting], dict[str, Any]] | None:
        """An extension's declared settings and their values, for the page:
        a secret's value is None (:meth:`secrets_set` says which are set)."""
        rec = self.get(name)
        if rec is None or rec.context is None:
            return None
        schema = rec.context.settings_schema
        return schema, public_values(schema, rec.context.settings())

    def secrets_set(self, name: str) -> list[str]:
        """The keys of the secret settings that have a value."""
        rec = self.get(name)
        if rec is None or rec.context is None:
            return []
        values = rec.context.settings()
        return [s.key for s in rec.context.settings_schema if s.type == "secret" and values[s.key]]

    def update_settings(self, name: str, update: Any) -> tuple[dict[str, Any], list[str]] | None:
        """Save some settings. (values as :meth:`settings` shows them,
        errors). A secret that is left out keeps its value; "" clears it."""
        rec = self.get(name)
        if rec is None or rec.context is None:
            return None
        schema = rec.context.settings_schema
        rec.context._strike()       # remembers the secrets about to be replaced
        new, errors = apply_settings_update(schema, rec.context.settings(), update)
        if not errors:
            write_json_atomic(settings_path(self.core.data_dir, name), new)
        return public_values(schema, new), errors

    def start_services(self, spawn: Callable[[Callable[[], None], str], Any],
                       spawn_native: Callable[[Callable[[], None], str], Any]) -> int:
        """Start every loaded extension's event delivery and services once.
        Returns how many services started. A service that raises is marked
        failed; nothing restarts it."""
        if self._services_started:
            return 0
        self._services_started = True
        started = 0
        for rec in self.loaded:
            rec.context._start_events(spawn)
            for svc in rec.context.services:
                runner = _guarded(svc, rec.name, self.core)
                try:
                    (spawn_native if svc.native else spawn)(runner, f"ext-{rec.name}-{svc.name}")
                    started += 1
                except Exception as e:
                    svc.status, svc.error = "failed", f"could not start: {_describe(e)}"
                    _log(self.core, "error", "extension_service_start_failed",
                         extension=rec.name, service=svc.name, error=svc.error)
        return started

    def unload(self, name: str) -> bool:
        """End an extension's event subscriptions, for good. Its routes and
        services stay until the process restarts. False if it isn't loaded."""
        rec = self.get(name)
        if rec is None or rec.context is None:
            return False
        rec.context._close_events()
        return True


def _guarded(svc: Service, extension: str, core: Core) -> Callable[[], None]:
    """The service's target, with its failure recorded instead of raised.
    Logging goes through call_on_hub, since a native service runs on an OS
    thread that must not touch the (green) logger itself."""
    def run() -> None:
        svc.status = "running"
        try:
            svc.target()
        except BaseException as e:
            svc.status, svc.error = "failed", _describe(e)
            core.call_on_hub(_log, core, "error", "extension_service_failed",
                             extension=extension, service=svc.name, error=svc.error)
            return
        svc.status = "stopped"
    return run


def load_all(app: Any, core: Core, env: Mapping[str, str],
             entry_points: Iterable[Any] | None = None) -> Registry:
    """Find, register and mount every installed extension.

    Called once at import time of app.py, after the core's own routes exist
    and before the first request. *entry_points* replaces discovery in tests.
    """
    enabled, disabled = parse_env(env)
    if not enabled:
        _log(core, "info", "extensions_off")
        return Registry([], core, enabled=False)
    eps = discover() if entry_points is None else sorted(entry_points, key=lambda ep: str(ep.name))
    mount = flask_mount(app)
    seen: set[str] = set()
    return Registry([load_one(ep, core, disabled, seen, mount) for ep in eps], core)
