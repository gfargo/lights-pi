#!/usr/bin/env python3
"""
Natural Language Lighting Control Server
Interprets natural language commands and adjusts QLC+ workspace in real-time
Also provides direct fixture/group controls with QLC+ WebSocket integration
"""

import asyncio
import atexit
import base64
import collections
import concurrent.futures
import contextlib
import contextvars
import copy
import filecmp
import functools
import gzip
import hashlib
import hmac
import html
import importlib.metadata
import inspect
import io
import ipaddress
import json
import logging
import math
import os
import platform
import queue
import random
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import wave
import xml.etree.ElementTree as ET
import zipfile
from datetime import timedelta
from pathlib import Path

import structlog
import websockets
from flask import (
    Flask,
    Response,
    abort,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    stream_with_context,
)
from flask_cors import CORS
from flask_socketio import SocketIO
from werkzeug.utils import secure_filename

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

# Local QLC+ fixture definition parser (.qxf)
sys.path.insert(0, str(Path(__file__).parent))
import ai_models
import ai_providers
import atomic_file
import audio_react
import beat_clock
import chat_store
import chat_tools
import connections
import cue_edit
import cue_stack
import cue_transport
import diag_summary
import dmx_discovery
import effects
import extensions
import fixture_definitions
import fixture_profiles
import flash_guard
import flash_layer
import flash_limits
import grand_master
import integrity
import look_copy
import look_tweak
import mcp_tools
import midi_clock
import midi_engine
import ofl
import output_patch
import palettes
import pi_model
import preshow
import preview_sim
import probes
import qlc_watchdog
import qxf
import redact
import rehearsal_marks
import scene_gen
import scene_templates
import show_snapshot
import show_state
import song_library
import stage_names
import support_bundle
import system_checks
import tempo_sources
import waveform
import workspace_file
from audio_engine import _engine as _audio_engine
from audio_engine import bpm_to_interval_ms, device_label, input_device_present, parse_audio_settings
from data_paths import data_dir, data_path
from desktop_host import DesktopHost
from event_bus import EventBus, format_sse, parse_filter
from host import USB_SYSFS_ROOT, Host, MockHost, PiHost, basic_auth_headers, choose_host
from host import parse_systemd_load_state as _parse_systemd_load_state  # noqa: F401  (tests)
from host import parse_systemd_property as _parse_systemd_show_property  # noqa: F401  (tests)
from host import systemd_unit_state as _systemd_unit_state  # noqa: F401  (tests)
from osc_backend import (
    FEEDBACK_MODES,
    OscConfig,
    OscFeedbackClient,
    OscMonitor,
    OscStateEmitter,
    drain_event_bus,
    osc_slug,
    start_listener,
)

# ---------------------------------------------------------------------------
# Structured logging
# LOG_FORMAT=json (default) → JSON lines for journald/prod
# LOG_FORMAT=console        → human-readable for local dev
# LOG_LEVEL=DEBUG|INFO|WARNING|ERROR (default INFO)
# ---------------------------------------------------------------------------
_LOG_LEVEL_STR = os.getenv("LOG_LEVEL", "INFO").upper()
_LOG_FORMAT = os.getenv("LOG_FORMAT", "json").lower()
_LOG_LEVEL_INT = getattr(logging, _LOG_LEVEL_STR, logging.INFO)

logging.basicConfig(format="%(message)s", stream=sys.stdout, level=_LOG_LEVEL_INT)

structlog.configure(
    processors=[
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.dev.ConsoleRenderer()
        if _LOG_FORMAT == "console"
        else structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(_LOG_LEVEL_INT),
    logger_factory=structlog.PrintLoggerFactory(),
    cache_logger_on_first_use=True,
)

log = structlog.get_logger("lights")

app = Flask(__name__)

# ---------------------------------------------------------------------------
# SSE event bus — module-level singleton
# ---------------------------------------------------------------------------
EVENT_BUS = EventBus()
START_TIME = time.time()


def _emit(event_type: str, data: dict) -> None:
    """Convenience wrapper: publish *data* as *event_type* to all SSE clients.

    Safe from any thread: EVENT_BUS uses (monkey-patched, green) locks and
    queues, so calls from the QLC+ loop thread are handed to the hub via
    _call_on_hub() instead of touching them directly. See the eventlet
    bridge note above _start_qlc_loop.
    """
    _call_on_hub(EVENT_BUS.publish, event_type, data)

# ---------------------------------------------------------------------------
# Security hardening (quick wins from security audit)
# ---------------------------------------------------------------------------

# 1. Restrict CORS to known origins (audit item #3)
_ALLOWED_ORIGINS = [
    "http://lights.local",
    "http://lights.local:5000",
    "https://lights.local",
    f"http://localhost:{os.getenv('CONTROL_PORT', '5000')}",
    "http://localhost:5000",
    "http://127.0.0.1:5000",
]
# Allow the Pi's Tailscale name when the install sets TAILSCALE_HOST. No
# default: a default here would make every install trust one tailnet's name.
_ts_host = os.getenv("TAILSCALE_HOST", "").strip()
if _ts_host:
    _ALLOWED_ORIGINS.append(f"http://{_ts_host}")
    _ALLOWED_ORIGINS.append(f"http://{_ts_host}:5000")
    _ALLOWED_ORIGINS.append(f"https://{_ts_host}")
    # Trusted HTTPS endpoint from `lightsctl tailscale-https` (tailscale serve -> :5000)
    _ALLOWED_ORIGINS.append(f"https://{_ts_host}:{os.getenv('CONTROL_TLS_PORT', '5443')}")
# Allow PI_HOST if set (covers direct-IP access)
_pi_host = os.getenv("PI_HOST", "")
if _pi_host and _pi_host not in ("lights.local", _ts_host):
    _ALLOWED_ORIGINS.append(f"http://{_pi_host}")
    _ALLOWED_ORIGINS.append(f"http://{_pi_host}:5000")
# Further origins the UI is served on (serve.py: a chosen port, a LAN address).
_ALLOWED_ORIGINS += [o.strip() for o in os.getenv("LIGHTS_ALLOWED_ORIGINS", "").split(",") if o.strip()]

CORS(app, origins=_ALLOWED_ORIGINS)
# async_mode pinned explicitly (issue #47): engineio would auto-select
# "eventlet" anyway once the package is importable, but pinning it protects
# against a future dependency (e.g. gevent) silently changing the pick.
#
# Socket.IO checks the Origin of its handshake itself. A page served by this
# server under a name that isn't in _ALLOWED_ORIGINS (a LAN address, a second
# hostname) is still same-origin, so the same rule as for HTTP writes
# applies: an Origin naming the Host the request came to is accepted, as long
# as that Host passes the DNS-rebinding check. See _socket_origin_allowed.
socketio = SocketIO(app, cors_allowed_origins=lambda origin, environ=None: _socket_origin_allowed(origin, environ),
                    async_mode="eventlet")


@socketio.on("connect")
def _on_socket_connect():
    """Reject the handshake if it arrives under a Host name this server doesn't
    answer to, or if a password is configured and the session isn't
    authenticated; otherwise send current audio engine state to the browser."""
    if not _host_allowed(request.host, _EXTRA_ALLOWED_HOSTS):
        return False
    if LIGHTS_PASSWORD is not None and not _session_authed(session, _PASSWORD_TAG):
        return False
    socketio.emit("audio_state", _audio_engine.get_state())


# 2. Set SECRET_KEY for session signing (audit item #21)
app.config["SECRET_KEY"] = os.getenv(
    "FLASK_SECRET_KEY",
    os.urandom(32).hex(),  # random per restart if not configured
)

# 3. Limit request body size to 1MB (audit item #8). Routes that take files
# raise it for their own request only (see upload_stage_background).
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024  # 1MB

# 4. Shared-password auth (issue #25). Unset LIGHTS_PASSWORD == open mode,
# preserving backwards compat for existing rigs that don't opt in.
LIGHTS_PASSWORD = os.getenv("LIGHTS_PASSWORD", "").strip() or None
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_LOCKOUT_S = 60
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}

_AUTH_EXEMPT_PATHS = {"/login", "/healthz", "/manifest.json", "/icon.svg", "/show-icon.svg", "/sw.js", "/logo",
                      "/theme.css"}

# 5. Per-install branding. BRAND_NAME names the install in the header, the
# tab title and the installed app; BRAND_ACCENT sets the one action colour.
# A logo dropped in static/ still wins over the built-in swatch mark, and
# static/theme.css (when present) loads after the built-in styles. An
# installed extension may set the accent at run time (ctx.add_accent); when it
# does, its colour wins over BRAND_ACCENT, which stays the default.
DEFAULT_BRAND_NAME = "Lights Pi"
DEFAULT_BRAND_ACCENT = "#ff6a1f"
_HEX_COLOUR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _normalise_accent(value) -> str | None:
    """A #rgb or #rrggbb colour as lowercase #rrggbb, or None for anything
    else (so the template, which appends alpha, always gets six digits)."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not _HEX_COLOUR_RE.match(value):
        return None
    if len(value) == 4:
        value = "#" + "".join(c * 2 for c in value[1:])
    return value.lower()


def _brand_config(env) -> dict:
    """Branding from an env mapping. Pure: bad or missing values fall back
    to the defaults rather than raising, so a typo never takes the UI down."""
    name = " ".join((env.get("BRAND_NAME") or "").split())[:40] or DEFAULT_BRAND_NAME
    short = " ".join((env.get("BRAND_SHORT_NAME") or "").split())[:12]
    if not short:
        short = name if len(name) <= 12 else name.split(" ")[0][:12]
    accent = _normalise_accent(env.get("BRAND_ACCENT")) or DEFAULT_BRAND_ACCENT
    return {"name": name, "short_name": short, "accent": accent,
            "on_accent": _text_on(accent)}


def _brand_with_accent(base: dict, accent) -> dict:
    """*base* (from _brand_config) with *accent* in place of its accent, and
    the text colour that goes on it. A missing or unusable accent leaves
    *base* as it is. Pure."""
    accent = _normalise_accent(accent)
    if accent is None or accent == base["accent"]:
        return base
    return {**base, "accent": accent, "on_accent": _text_on(accent)}


def _text_on(hex_colour: str) -> str:
    """Ink or paper, whichever reads better on the given #rrggbb background
    (WCAG relative luminance; the crossover sits near 0.18)."""
    def channel(v: int) -> float:
        c = v / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    lum = 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
    return "#0a0a0a" if lum > 0.18 else "#f1f1ee"


BRAND = _brand_config(os.environ)
_THEME_CSS = Path(__file__).parent / "static" / "theme.css"


def _extension_accent() -> str | None:
    """The accent an installed extension sets (docs/EXTENSIONS.md), if any.
    It wins over BRAND_ACCENT, which stays the default."""
    registry = globals().get("EXTENSIONS")   # loaded further down this module
    return registry.accent(_normalise_accent) if registry is not None else None


def _current_brand() -> dict:
    """BRAND with any extension's accent applied, worked out per request so a
    change shows on the next page load without a restart."""
    return _brand_with_accent(BRAND, _extension_accent())


@app.context_processor
def _inject_brand():
    return {"brand": _current_brand(), "has_theme_css": _THEME_CSS.exists()}


def _verify_password(supplied: str, expected: str | None) -> bool:
    """Constant-time password compare. False if no password is configured."""
    if not expected:
        return False
    return hmac.compare_digest(supplied, expected)


def _login_rate_check(state: dict, ip: str, now: float) -> tuple[bool, int]:
    """Pure rate limiter: 5 failed attempts per IP within 60s locks it out.

    *state* is a dict mapping ip -> list of failure timestamps; the caller
    appends a new timestamp on each failed attempt. Returns
    (allowed, retry_after_s).
    """
    attempts = [t for t in state.get(ip, []) if now - t < _LOGIN_LOCKOUT_S]
    if len(attempts) >= _LOGIN_MAX_ATTEMPTS:
        retry_after = int(_LOGIN_LOCKOUT_S - (now - attempts[0]))
        return False, max(retry_after, 1)
    return True, 0


# Local tools that say who they are (X-Lights-Client) get a lockout bucket of
# their own, so wrong passwords typed into one can't lock the others out.
_LOCAL_CLIENT_BUCKETS = frozenset({"lightsctl"})


def _rate_limit_key(remote_addr: str | None, forwarded_for: str | None, client: str | None = None) -> str:
    """Whose failed attempts a request counts against.

    `tailscale serve` (HTTPS on :5443) proxies to 127.0.0.1:5000, so every
    HTTPS visitor arrives from loopback, the same address as the MCP server.
    Keyed by remote_addr alone, five wrong passwords typed in a browser over
    HTTPS would lock the MCP server out too. So a loopback request that came
    through the proxy is keyed by the address the proxy added (the last
    X-Forwarded-For entry; earlier entries are client-supplied), and a
    loopback request with no X-Forwarded-For is a local process such as the
    MCP server. X-Forwarded-For from a non-loopback peer is ignored: only
    the local proxy is trusted to set it.

    lightsctl.sh also calls from the Pi's own loopback, with a password the
    operator typed on the workstation: five wrong ones locked the MCP server
    out for a minute (#453). It names itself in *client* (X-Lights-Client)
    and is counted apart. Only for a direct loopback caller and a known
    name, so the header buys a remote visitor nothing."""
    addr = (remote_addr or "").strip()
    try:
        loopback = ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return addr or "unknown"
    if not loopback:
        return addr
    hops = [h.strip() for h in (forwarded_for or "").split(",") if h.strip()]
    if hops:
        return f"fwd:{hops[-1]}"
    name = (client or "").strip().lower()
    return f"local:{name}" if name in _LOCAL_CLIENT_BUCKETS else "local"


def _is_auth_exempt(path: str) -> bool:
    """Routes reachable without a session — login itself, static assets, and
    /healthz so the systemd watchdog keeps working."""
    return path in _AUTH_EXEMPT_PATHS or path.startswith("/static/")


# 6. Host names the server answers to (DNS rebinding). A hostile web page can
# point its own domain at the Pi's LAN address and then talk to the Pi as if
# it were same-origin, so a request whose Host isn't a local-network name is
# refused. Names that can't be registered in public DNS are always fine: IP
# literals, single-label names ("lights"), and the private-use suffixes below
# (Tailscale's ts.net names only resolve inside a tailnet). Anything else
# (a public domain pointed at the Pi) goes in LIGHTS_ALLOWED_HOSTS; "*" turns
# the check off.
_LOCAL_HOST_SUFFIXES = (
    ".local", ".localhost", ".lan", ".home", ".home.arpa", ".internal",
    ".localdomain", ".intranet", ".corp", ".ts.net",
)


def _split_host(host: str | None) -> tuple[str, str]:
    """'name:port' / '[v6]:port' / 'name' -> (lowercase name, port or '')."""
    host = (host or "").strip().lower()
    if host.startswith("["):
        name, _, rest = host[1:].partition("]")
        return name, rest[1:] if rest.startswith(":") else ""
    if host.count(":") > 1:  # bare IPv6 without brackets
        return host, ""
    name, _, port = host.partition(":")
    return name, port


def _parse_allowed_hosts(*values: str | None) -> frozenset:
    """Comma- or space-separated host names from env values, without ports."""
    out = set()
    for value in values:
        for item in re.split(r"[,\s]+", value or ""):
            if item.strip():
                out.add(item.strip() if item.strip() == "*" else _split_host(item)[0].rstrip("."))
    return frozenset(out)


def _host_allowed(host_header: str | None, extra: frozenset = frozenset()) -> bool:
    """Whether a request's Host header names this server on the local network.
    Pure: *extra* holds names the install added (LIGHTS_ALLOWED_HOSTS, PI_HOST,
    TAILSCALE_HOST, PI_HOSTNAME); "*" in it allows everything."""
    if "*" in extra:
        return True
    name = _split_host(host_header)[0].rstrip(".")
    if not name:
        return False
    if name in extra or name == "localhost" or "." not in name:
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return name.endswith(_LOCAL_HOST_SUFFIXES)


_EXTRA_ALLOWED_HOSTS = _parse_allowed_hosts(
    os.getenv("LIGHTS_ALLOWED_HOSTS"), os.getenv("PI_HOST"), os.getenv("TAILSCALE_HOST"),
    os.getenv("PI_HOSTNAME"),
)

# 7. Cross-site writes (CSRF). In open mode there's no cookie to protect, so
# any web page opened on the venue's network could POST to the Pi: a plain
# form post to /api/blackout carries no JSON, and handlers that read
# get_json(silent=True) treat it as an empty body. CORS only stops the page
# reading the answer. Browsers send Origin on cross-origin writes, so a write
# whose Origin is neither this server nor a configured origin is refused.
# Programs (the MCP server, curl, scripts) send no Origin and are unaffected.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _origin_netloc(origin: str) -> str | None:
    """'https://name:5443' -> 'name:5443'; None for "null" or anything unparseable."""
    try:
        parts = urllib.parse.urlsplit(origin.strip().lower())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return parts.netloc


def _same_netloc(a: str | None, b: str | None) -> bool:
    """Compare two host[:port] values, ignoring case and default ports."""
    if not a or not b:
        return False
    def norm(v):
        name, port = _split_host(v)
        name = name.rstrip(".")
        host = f"[{name}]" if ":" in name else name
        return host if port in ("", "80", "443") else f"{host}:{port}"
    return norm(a) == norm(b)


def _write_origin_allowed(method: str, origin: str | None, sec_fetch_site: str | None,
                          host: str | None, forwarded_host: str | None,
                          from_loopback: bool, allowed_origins) -> bool:
    """Whether a request may change state. Pure.

    Reads (GET/HEAD/OPTIONS) always may. A write is refused when the browser
    says it's cross-site (Sec-Fetch-Site), or when it carries an Origin that
    is neither in *allowed_origins* nor the host the request was sent to. A
    local reverse proxy (tailscale serve, nginx) may rewrite Host, so for
    loopback peers the last X-Forwarded-Host counts as the host too."""
    if (method or "").upper() in _SAFE_METHODS:
        return True
    if (sec_fetch_site or "").strip().lower() == "cross-site":
        return False
    if origin is None:
        return True
    if origin.strip() in allowed_origins:
        return True
    netloc = _origin_netloc(origin)
    if netloc is None:  # "null" (sandboxed frames, file://) or garbage
        return False
    if _same_netloc(netloc, host):
        return True
    if from_loopback and forwarded_host:
        return _same_netloc(netloc, forwarded_host.split(",")[-1].strip())
    return False


def _is_loopback(addr: str | None) -> bool:
    try:
        return ipaddress.ip_address((addr or "").strip()).is_loopback
    except ValueError:
        return False


def _socket_origin_ok(origin: str | None, host: str | None, forwarded_host: str | None,
                      from_loopback: bool, sec_fetch_site: str | None, allowed_origins,
                      extra_hosts: frozenset = frozenset()) -> bool:
    """Whether a Socket.IO handshake from *origin* may connect. Pure.

    The rule HTTP writes follow (_write_origin_allowed): a configured origin,
    or the very host the request was sent to. Only a Host this server answers
    to counts (_host_allowed), so a rebound DNS name can't vouch for itself."""
    if origin is None:
        return True
    if origin.strip() in allowed_origins:
        return True
    if not _host_allowed(host, extra_hosts):
        return False
    return _write_origin_allowed("POST", origin, sec_fetch_site, host, forwarded_host,
                                 from_loopback, allowed_origins)


_socket_refused_origins: set = set()


def _socket_origin_allowed(origin: str | None, environ: dict | None) -> bool:
    """engineio's origin check (cors_allowed_origins). A refused origin is
    logged by name, once, with what to do about it."""
    env = environ or {}
    ok = _socket_origin_ok(origin, env.get("HTTP_HOST"), env.get("HTTP_X_FORWARDED_HOST"),
                           _is_loopback(env.get("REMOTE_ADDR")), env.get("HTTP_SEC_FETCH_SITE"),
                           _ALLOWED_ORIGINS, _EXTRA_ALLOWED_HOSTS)
    if not ok and origin and origin not in _socket_refused_origins and len(_socket_refused_origins) < 50:
        _socket_refused_origins.add(origin)
        log.warning("socket_origin_refused", origin=origin, host=env.get("HTTP_HOST"),
                    hint="add the origin to LIGHTS_ALLOWED_ORIGINS in the server's .env")
    return ok


@app.before_request
def _guard_host_and_origin():
    """Runs before auth, in open mode too: refuse unknown Host names (DNS
    rebinding) and cross-site writes (CSRF)."""
    if not _host_allowed(request.host, _EXTRA_ALLOWED_HOSTS):
        log.warning("host_refused", host=request.host, path=request.path)
        return (f"This Lights server doesn't answer to '{request.host}'. If that name is "
                "yours, add it to LIGHTS_ALLOWED_HOSTS in the server's .env.\n",
                421, {"Content-Type": "text/plain; charset=utf-8"})
    if not _write_origin_allowed(
        request.method, request.headers.get("Origin"), request.headers.get("Sec-Fetch-Site"),
        request.host, request.headers.get("X-Forwarded-Host"),
        _is_loopback(request.remote_addr), _ALLOWED_ORIGINS,
    ):
        log.warning("cross_site_write_refused", origin=request.headers.get("Origin"),
                    path=request.path)
        return jsonify({"error": "cross-site request refused"}), 403
    return None


# 8. Sessions end when the password changes. The cookie is signed, not
# encrypted, so it holds a keyed tag of the password rather than a plain hash:
# someone holding a cookie but not FLASK_SECRET_KEY can't guess the password
# from it offline.
def _password_tag(password: str | None, secret: str | bytes) -> str | None:
    """Pure. None in open mode."""
    if not password:
        return None
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    return hmac.new(key, b"lights-pi-session:" + password.encode("utf-8"),
                    "sha256").hexdigest()[:32]


def _session_authed(sess, tag: str | None) -> bool:
    """Whether *sess* was signed in under the current password. Pure."""
    if not sess.get("authed") or not tag:
        return False
    return hmac.compare_digest(str(sess.get("pw") or ""), tag)


_PASSWORD_TAG = _password_tag(LIGHTS_PASSWORD, app.config["SECRET_KEY"])


# WSGI environ key set only by _call_self's test client. An HTTP request can't
# put a key into the environ (headers arrive as HTTP_*), so outside callers
# can't claim it.
_INTERNAL_CALL_ENVIRON_KEY = "lights_pi.internal_call"
# Where a command came from (flash_limits.LOCAL, .AI), set the same way, so a
# browser or an MCP client can neither claim an origin nor shed one. A request
# without the key is local. _STOPPED holds a list the flash limits add what
# they stopped to: only the caller inside this process sees it. _FLASH is what
# the limits found for this one request (not flask.g: an in-process call
# shares that with the request it's made in).
_ORIGIN_ENVIRON_KEY = "lights_pi.origin"
_STOPPED_ENVIRON_KEY = "lights_pi.stopped"
_FLASH_ENVIRON_KEY = "lights_pi.flash"


def _request_origin() -> str:
    """The origin of the command being handled; local outside a request."""
    return request.environ.get(_ORIGIN_ENVIRON_KEY, flash_limits.LOCAL) if has_request_context() \
        else flash_limits.LOCAL


# Who set off what is being played now: a timeline Chat started fires its cues
# long after the request, as "local" ones. Only the effects they start ask
# (_effect_origin); no write is limited by it.
_play_origin: contextvars.ContextVar = contextvars.ContextVar("play_origin", default=flash_limits.LOCAL)


def _effect_origin() -> str:
    """The origin of an effect or a timeline being started now."""
    origin = _request_origin()
    return origin if origin != flash_limits.LOCAL else _play_origin.get()


@contextlib.contextmanager
def _played_for(origin: str):
    token = _play_origin.set(origin)
    try:
        yield
    finally:
        _play_origin.reset(token)


def _bearer_matches(header: str | None, expected: str | None) -> bool:
    """Constant-time check of an `Authorization: Bearer <token>` header
    against the shared password. False when no password is configured, so
    open mode never treats a header as meaningful."""
    if not expected or not header:
        return False
    scheme, _, token = header.strip().partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(token.strip().encode("utf-8"), expected.encode("utf-8"))


@app.before_request
def _require_auth():
    """Gate every non-exempt route behind the session cookie when a shared
    password is configured. No-op entirely in open mode (LIGHTS_PASSWORD unset).

    Programmatic callers (the MCP server, and the chat agent's _call_self)
    send `Authorization: Bearer <LIGHTS_PASSWORD>` instead of a cookie (#171).
    Wrong bearer tokens count toward the login form's per-IP lockout."""
    if LIGHTS_PASSWORD is None:
        return None
    if _is_auth_exempt(request.path) or _session_authed(session, _PASSWORD_TAG):
        return None
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.strip().lower().startswith("bearer"):
        if request.environ.get(_INTERNAL_CALL_ENVIRON_KEY):
            # _call_self: in-process, never counted or locked out.
            if _bearer_matches(auth_header, LIGHTS_PASSWORD):
                return None
        else:
            # Same per-IP lockout as the login form. Checked before the
            # compare, so a locked-out IP can't keep guessing.
            ip = _rate_limit_key(request.remote_addr, request.headers.get("X-Forwarded-For"),
                                 request.headers.get("X-Lights-Client"))
            now = time.time()
            allowed, retry_after = _login_rate_check(_LOGIN_ATTEMPTS, ip, now)
            if not allowed:
                resp = jsonify({"error": "too many failed attempts", "retry_after": retry_after})
                resp.headers["Retry-After"] = str(retry_after)
                return resp, 429
            if _bearer_matches(auth_header, LIGHTS_PASSWORD):
                _LOGIN_ATTEMPTS.pop(ip, None)
                return None
            _LOGIN_ATTEMPTS.setdefault(ip, []).append(now)
    if request.path.startswith("/api/"):
        return jsonify({"error": "unauthorized"}), 401
    if request.path not in ("/", ""):
        return redirect(f"/login?next={urllib.parse.quote(request.path)}")
    return redirect("/login")


# 9. A JSON body that isn't an object. Handlers read fields with body.get(),
# so invalid JSON, an array or a bare string used to end in a 500 (or, with
# get_json(silent=True), in an empty body that still acted). Every core
# /api/ route takes an object, so anything else is refused here with a 400.
# Extension routes (/api/ext/...) parse their own bodies. A body over the
# app-wide limit is left alone: the routes that take one raise their own
# limit before reading it.
_JSON_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _json_body_error(raw: bytes) -> str | None:
    """Why *raw* can't be a JSON request body, or None. Empty is allowed. Pure."""
    if not raw or not raw.strip():
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return "The request body is not valid JSON"
    if not isinstance(value, dict):
        return "The request body must be a JSON object"
    return None


@app.before_request
def _require_json_object():
    if (request.method not in _JSON_BODY_METHODS or not request.is_json
            or not request.path.startswith("/api/")
            or request.path.startswith(extensions.URL_PREFIX + "/")):
        return None
    length = request.content_length
    if not length or length > app.config["MAX_CONTENT_LENGTH"]:
        return None
    err = _json_body_error(request.get_data(cache=True))
    if err:
        return jsonify({"success": False, "error": err}), 400
    return None


@app.before_request
def _limit_flashing():
    """Hold a command to the flash limits of its origin (flash_limits.py).
    Local ones have none and go straight through."""
    origin = _request_origin()
    if flash_limits.limits_for(origin) is None:
        return None
    found = request.environ[_FLASH_ENVIRON_KEY] = {"why": None, "held": False, "plan": None, "dark": 0}
    found["plan"], found["why"] = _flash_guard.before(
        origin, request.method, request.endpoint, request.view_args, request.get_json(silent=True))
    found["dark"], found["wrote"] = 0, False                # what the route itself gets done from here
    return (jsonify({}), 403) if found["why"] else None     # _say_flash_limit writes the answer


@app.after_request
def _say_flash_limit(response):
    """The answer to a command the flash limits stopped, or held a strobe
    channel back in. What was stopped goes to the in-process caller, never
    into the answer: the model reads that."""
    found = request.environ.get(_FLASH_ENVIRON_KEY)
    if not found or not (found["why"] or found["held"]) or not response.is_json:
        return response
    limits = flash_limits.limits_for(_request_origin())
    if found["why"]:
        plan = found["plan"]
        reason = f"{found['why'][:1].upper()}{found['why'][1:]}."
        stopped = request.environ.get(_STOPPED_ENVIRON_KEY)
        if stopped is not None:
            stopped.append({
                "reason": reason, "method": request.method, "path": request.full_path.rstrip("?"),
                "body": request.get_json(silent=True), "endpoint": request.endpoint,
                "view_args": dict(request.view_args or {}), "origin": _request_origin(),
                "digest": flash_limits.digest(plan.subject) if plan and plan.subject is not None else None,
            })
        part_way = found.get("part_way", False)
        if part_way and plan:
            _flash_guard.go_dark(plan.blackouts[found["dark"]:])     # the batch broke off before these
        response.set_data(json.dumps({
            "success": False, "stopped": True, **({"part_way": True} if part_way else {}),
            "error": flash_limits.refusal(reason, limits, went_dark=bool(plan and plan.blackouts), part_way=part_way)}))
        response.status_code = 403
    else:
        answer = response.get_json(silent=True)
        if isinstance(answer, dict):
            answer["held"] = f"A strobe channel was set to {limits.max_hz:g} Hz, the fastest Chat may use"
            response.set_data(json.dumps(answer))
    return response


class _FieldError(ValueError):
    """A body field of the wrong type; answered with a 400 (see below)."""


def _text_field(body: dict, key: str, default: str = "") -> str:
    """body[key] stripped, *default* when it's missing or null. Anything but
    a string raises _FieldError, which the handler below answers with a 400."""
    value = body.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise _FieldError(f"{key} must be a string")
    return value.strip()


@app.errorhandler(_FieldError)
def _bad_field(err):
    return jsonify({"success": False, "error": str(err)}), 400


@app.errorhandler(sqlite3.Error)
def _chat_history_unavailable(err):
    """Only the chat history is in SQLite: say so instead of a bare 500."""
    log.error("chat_db_error", error=str(err), path=request.path)
    return jsonify({"success": False, "error": f"Chat history is unavailable: {err}"}), 503


@app.errorhandler(404)
@app.errorhandler(405)
def _api_error_as_json(err):
    """An unknown or wrong-method /api/ path answers in JSON, so a script or an
    MCP tool reads an error instead of Werkzeug's HTML page (#469)."""
    if request.path.startswith("/api/"):
        message = "No such API path" if err.code == 404 else "Method not allowed for this API path"
        return jsonify({"success": False, "error": f"{message}: {request.method} {request.path}"}), err.code
    return err


@app.errorhandler(413)
def _request_too_large(_err):
    """Say what the limit is instead of Werkzeug's HTML page, for API callers."""
    limit = request.max_content_length or app.config["MAX_CONTENT_LENGTH"]
    message = f"Request is larger than {limit // (1024 * 1024)} MB"
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "error": message}), 413
    return message, 413


@app.after_request
def _security_headers(response):
    """Strip version info and add basic security headers (audit items #29, #13)."""
    response.headers.pop("Server", None)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


# Compress text responses. The control page is ~250KB of inline HTML/CSS/JS;
# over Tailscale from a phone that was ~1.5s on first load, about 5x smaller
# gzipped. Streams (SSE), files sent from disk and binary types are left alone.
GZIP_MIN_BYTES = 1024
GZIP_MIMETYPES = frozenset({
    "text/html", "text/css", "text/plain", "text/javascript",
    "application/javascript", "application/json", "application/manifest+json",
    "image/svg+xml",
})


def _accepts_gzip(accept_encoding: str | None) -> bool:
    """True when an Accept-Encoding header allows gzip (and doesn't set q=0)."""
    for part in (accept_encoding or "").split(","):
        token, _, params = part.strip().partition(";")
        if token.strip().lower() in ("gzip", "*"):
            q = params.strip().lower()
            return not (q.startswith("q=") and q[2:].strip() in ("0", "0.0", "0.00", "0.000"))
    return False


def _should_gzip(status: int, mimetype: str | None, content_encoding: str | None,
                 streamed: bool, size: int | None) -> bool:
    """Pure decision for the gzip hook, kept separate so it can be unit tested."""
    return (
        status == 200
        and not streamed
        and not content_encoding
        and (mimetype or "") in GZIP_MIMETYPES
        and size is not None and size >= GZIP_MIN_BYTES
    )


# The control page is ~1 MB: gzipping it takes the Pi 3's one worker a few
# hundred ms, so the compressed copy is kept and a browser that already has
# this version gets a 304. The ETag is a hash of the rendered page, so any
# change (a deploy, the brand settings) makes a new one; "no-cache" has the
# browser ask each time, which also means a deploy shows up without a hard
# refresh. Pages are still rendered for every request (brand, Show mode's
# settings), so only the compressed copy of the same bytes is ever reused;
# _warm_pages makes the control page's at startup.
_page_gz_cache: dict = {}


def _page_etag(raw: bytes, gzipped: bool) -> str:
    digest = hashlib.blake2b(raw, digest_size=8).hexdigest()
    return f'"{digest}-gz"' if gzipped else f'"{digest}"'


def _page_response(html: str):
    raw = html.encode("utf-8")
    gzipped = _accepts_gzip(request.headers.get("Accept-Encoding"))
    etag = _page_etag(raw, gzipped)
    headers = {"Cache-Control": "no-cache", "ETag": etag, "Vary": "Accept-Encoding"}
    if request.headers.get("If-None-Match") == etag:
        return "", 304, headers
    body = raw
    if gzipped:
        body = _page_gz_cache.get(etag)
        if body is None:
            body = gzip.compress(raw, compresslevel=6)
            if len(_page_gz_cache) > 8:          # older versions of the pages
                _page_gz_cache.clear()
            _page_gz_cache[etag] = body
        headers["Content-Encoding"] = "gzip"
    response = app.response_class(body, mimetype="text/html")
    response.headers.update(headers)
    return response


PAGE_TEMPLATES = ("index.html", "show.html", "login.html")


def _warm_pages() -> None:
    """Compile the page templates and compress the control page once, at
    startup, before the worker takes requests. Compiling index.html takes
    Jinja ~150 ms on x86 (several times that on a Pi) and gzipping it tens
    more; done by the first visitor after a restart, that stalled every
    other client. The page doesn't depend on the request, so the copy made
    here is the one the first visitor gets."""
    for name in PAGE_TEMPLATES:
        app.jinja_env.get_template(name)
    with app.test_request_context("/", headers={"Accept-Encoding": "gzip"}):
        _page_response(render_template("index.html"))


# Vendored libraries (three.js for the virtual rig, ~2 MB) are sent from disk,
# which the hook below leaves alone, so they get their own route: gzipped once
# per process and kept in memory (about 430 KB), since compressing 2 MB on
# every request would cost a Pi 3 half a second each time.
VENDOR_DIR = Path(__file__).parent / "static" / "vendor"
_vendor_gz_cache: dict = {}


def _vendor_file(name: str) -> Path | None:
    """A file under static/vendor, or None (missing, or outside the folder)."""
    try:
        path = (VENDOR_DIR / name).resolve()
        root = VENDOR_DIR.resolve()
    except (OSError, ValueError):
        return None
    if root not in path.parents or not path.is_file():
        return None
    return path


@app.route("/static/vendor/<path:name>")
def vendor_static(name):
    """Vendored files, gzipped when the browser takes it."""
    path = _vendor_file(name)
    if path is None:
        return jsonify({"error": "Not found"}), 404
    if path.suffix not in (".js", ".css") or not _accepts_gzip(request.headers.get("Accept-Encoding")):
        return send_from_directory(VENDOR_DIR, name, max_age=86400)
    stat = path.stat()
    etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}-gz"'
    headers = {"Cache-Control": "public, max-age=86400", "ETag": etag, "Vary": "Accept-Encoding"}
    if request.headers.get("If-None-Match") == etag:
        return "", 304, headers
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    body = _vendor_gz_cache.get(key)
    if body is None:
        body = gzip.compress(path.read_bytes(), compresslevel=6)
        if len(_vendor_gz_cache) > 16:          # an old version after an update
            _vendor_gz_cache.clear()
        _vendor_gz_cache[key] = body
    response = app.response_class(body, mimetype="text/javascript" if path.suffix == ".js" else "text/css")
    response.headers.update(headers)
    response.headers["Content-Encoding"] = "gzip"
    return response


# The page's own scripts (static/js, ~200 KB over 17 files). Flask's static
# handler sends them from disk: uncompressed, and asked for again on every
# page load. Here they are gzipped once and kept, and the templates link them
# as /static/js/<name>?v=<version> (static_js() below): a versioned address
# never changes, so the browser keeps it for a year and asks for nothing; a
# deploy changes the version. Without ?v= (the section-info worker's
# importScripts) the browser revalidates and gets a 304.
STATIC_JS_DIR = Path(__file__).parent / "static" / "js"
_static_js_gz_cache: dict = {}


def _static_js_file(name: str) -> Path | None:
    """A .js file directly under static/js, or None."""
    if not name.endswith(".js") or "/" in name or "\\" in name or name.startswith("."):
        return None
    path = STATIC_JS_DIR / name
    return path if path.is_file() else None


def _static_js_version(path: Path) -> str:
    stat = path.stat()
    return f"{stat.st_mtime_ns:x}-{stat.st_size:x}"


def static_js(name: str) -> str:
    """The address a template links a static/js script by."""
    path = _static_js_file(name)
    if path is None:
        return f"/static/js/{name}"
    return f"/static/js/{name}?v={_static_js_version(path)}"


app.jinja_env.globals["static_js"] = static_js


@app.route("/static/js/<name>")
def static_js_file(name):
    path = _static_js_file(name)
    if path is None:
        return jsonify({"error": "Not found"}), 404
    version = _static_js_version(path)
    gzipped = _accepts_gzip(request.headers.get("Accept-Encoding"))
    etag = f'"{version}-gz"' if gzipped else f'"{version}"'
    pinned = request.args.get("v") == version
    headers = {
        "Cache-Control": "public, max-age=31536000, immutable" if pinned else "no-cache",
        "ETag": etag,
        "Vary": "Accept-Encoding",
    }
    if request.headers.get("If-None-Match") == etag:
        return "", 304, headers
    if gzipped:
        key = (name, version)
        body = _static_js_gz_cache.get(key)
        if body is None:
            body = gzip.compress(path.read_bytes(), compresslevel=6)
            if len(_static_js_gz_cache) > 64:       # old versions after deploys
                _static_js_gz_cache.clear()
            _static_js_gz_cache[key] = body
        headers["Content-Encoding"] = "gzip"
    else:
        body = path.read_bytes()
    response = app.response_class(body, mimetype="text/javascript")
    response.headers.update(headers)
    return response


@app.after_request
def _gzip_response(response):
    if not _accepts_gzip(request.headers.get("Accept-Encoding")):
        return response
    streamed = response.direct_passthrough or response.is_streamed
    size = None if streamed else response.content_length
    if size is None and not streamed:
        size = len(response.get_data())
    if not _should_gzip(response.status_code, response.mimetype,
                        response.headers.get("Content-Encoding"), streamed, size):
        return response
    response.set_data(gzip.compress(response.get_data(), compresslevel=6))
    response.headers["Content-Encoding"] = "gzip"
    response.headers["Content-Length"] = str(len(response.get_data()))
    response.vary.add("Accept-Encoding")
    if response.headers.get("ETag"):
        response.headers["ETag"] = response.headers["ETag"].rstrip('"') + '-gz"'
    return response

# Configuration
SCRIPT_DIR = Path(__file__).parent.parent
LIGHTSCTL = SCRIPT_DIR / "lightsctl.sh"

# ---------------------------------------------------------------------------
# Mock DMX mode — set MOCK_DMX=1 to run without QLC+/ENTTEC hardware
# ---------------------------------------------------------------------------
MOCK_DMX: bool = os.getenv("MOCK_DMX", "").strip().lower() in ("1", "true", "yes")

if MOCK_DMX:
    import mock_dmx as _mock_dmx
    print("⚠  MOCK_DMX mode enabled — no QLC+ WebSocket will be opened")

# LIGHTS_OUTPUT=preview runs with DMX output off (output_patch.py).
OUTPUT = output_patch.output_settings(os.environ)
OUTPUT_PREVIEW = OUTPUT["mode"] == output_patch.PREVIEW
if OUTPUT_PREVIEW:
    print("⚠  Preview mode — DMX output is off")

# Default to default.qxw in the data directory (LIGHTS_DATA_DIR, else
# ~/.qlcplus); QLC_WORKSPACE overrides it.
# In mock mode, fall back to a scratch copy of the bundled sample workspace when no
# real one exists — writes must never land on the git-tracked fixture (see #66).
_default_ws = data_path("default.qxw")
if MOCK_DMX and not _default_ws.exists() and not os.getenv("QLC_WORKSPACE"):
    _fixture_ws = Path(__file__).parent / "tests" / "fixtures" / "sample.qxw"
    # Namespaced by uid so concurrent MOCK_DMX sessions from different users on a
    # shared host don't clobber each other's scratch workspace (see #66 review).
    _scratch_dir = Path(tempfile.gettempdir()) / f"lights-pi-mock-{os.getuid()}"
    _scratch_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(_scratch_dir, mode=0o700)
    except FileExistsError as exc:
        # Refuse to reuse a pre-existing path unless it's a plain directory we
        # own — on a shared host an attacker who knows our uid could pre-plant
        # a symlink at this predictable location to redirect workspace writes
        # (see #66 review: mkdir(exist_ok=True) was symlink-attack prone).
        if _scratch_dir.is_symlink() or not _scratch_dir.is_dir() or _scratch_dir.stat().st_uid != os.getuid():
            raise RuntimeError(
                f"refusing to use MOCK_DMX scratch dir {_scratch_dir}: it exists but "
                "is not a plain directory owned by the current user"
            ) from exc
    _scratch_ws = _scratch_dir / "sample.qxw"
    _persist = os.getenv("MOCK_DMX_PERSIST", "").strip().lower() in ("1", "true", "yes")
    if not (_persist and _scratch_ws.exists()):
        shutil.copyfile(_fixture_ws, _scratch_ws)
    WORKSPACE_PATH = _scratch_ws
    print(f"⚠  MOCK_DMX fallback workspace → {WORKSPACE_PATH} (copied from bundled fixture)")
else:
    WORKSPACE_PATH = Path(os.getenv("QLC_WORKSPACE", str(_default_ws)))

WORKSPACE_DIR = WORKSPACE_PATH.parent  # the data directory, unless QLC_WORKSPACE says otherwise
_WORKSPACE_POINTER = WORKSPACE_DIR / "current_workspace"  # stores active workspace stem
GROUPS_FILE = WORKSPACE_DIR / "fixture_groups.json"
CUE_LISTS_FILE = WORKSPACE_DIR / "cue_lists.json"
REHEARSAL_MARKS_FILE = WORKSPACE_DIR / "rehearsal_marks.json"
AUDIO_CHASES_FILE = data_path("audio_chases.json")
AUDIO_SETTINGS_FILE = data_path("audio.json")
TEMPO_SETTINGS_FILE = data_path("tempo.json")
CUE_AUDIO_DIR = data_path("audio")
STAGE_LAYOUT_FILE = data_path("stage_layout.json")
GRAND_MASTER_FILE = data_path("grand_master.json")
SHOW_SETTINGS_FILE = data_path("show_settings.json")
MIDI_MAPPINGS_FILE = data_path("midi_mappings.json")

# Registry of audio-BPM-driven chases currently running.
# Shape: { chase_key: { 'task': concurrent.futures.Future, 'react_to': str } }
_active_audio_chases: dict[str, dict] = {}
_active_audio_chases_lock = threading.Lock()

RF_SETTINGS_FILE = data_path("rf_settings.json")
CHAT_DB_PATH = Path(os.getenv("CHAT_DB_PATH", str(data_path("chat_history.db"))))
CHAT_SUMMARIZE_EVERY = int(os.getenv("CHAT_SUMMARIZE_EVERY", "20"))

# Serializes every workspace read-modify-write cycle (scene/chase saves, tempo
# updates, id generation). RLock because route handlers hold it across id-gen
# + inject, and the inject helpers re-acquire it themselves.
_WORKSPACE_LOCK = threading.RLock()


def _disk_io(fn, *args):
    """Run file work that can stall on the SD card (an fsync can take hundreds
    of ms on the Pi) off the hub when called on it, so the hub keeps serving
    meanwhile; the caller waits for it either way. On any other thread (the
    QLC+ loop, a pool worker, a native thread, or before the hub is known)
    it runs inline: those must not hand work to eventlet's pool. *fn* must
    not touch green primitives (locks, queues, logging)."""
    if _hub_thread_ident is not None and _native_ident() == _hub_thread_ident and _eventlet_active():
        return _run_blocking(fn, *args)
    return fn(*args)


def _write_tree_file(tree: ET.ElementTree) -> bool:
    """The file half of _atomic_write_tree: plain file I/O only (see _disk_io).
    Returns whether the file already held these bytes."""
    d = WORKSPACE_PATH.parent
    fd, tmp = tempfile.mkstemp(prefix=".qlc-ws-", suffix=".qxw", dir=str(d))
    try:
        with os.fdopen(fd, "wb") as fh:
            # With the DOCTYPE: without it QLC+ loads nothing from the file (#434).
            fh.write(_saved_workspace_bytes(tree.getroot()))
            fh.flush()
            os.fsync(fh.fileno())       # on disk before it replaces the old one
        with contextlib.suppress(OSError):
            shutil.copymode(WORKSPACE_PATH, tmp)  # mkstemp defaults to 0600; keep the original mode
        try:
            same = filecmp.cmp(tmp, str(WORKSPACE_PATH), shallow=False)
        except OSError:
            same = False
        os.replace(tmp, str(WORKSPACE_PATH))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    atomic_file.fsync_dir(d)            # the rename itself, after a power cut
    return same


def _atomic_write_tree(tree: ET.ElementTree) -> None:
    """Write an ElementTree to WORKSPACE_PATH atomically (tmp file + os.replace).

    Callers must hold _WORKSPACE_LOCK. Writing to a temp file in the same
    directory and replacing it keeps concurrent readers from ever observing
    a torn/truncated .qxw. The write and its fsync run off the hub (_disk_io):
    tap tempo and scene saves land here, and an SD card fsync is slow.
    Saving the same bytes again sends no show_changed.
    """
    if not _disk_io(_write_tree_file, tree):
        _show_changed("workspace.qxw")


# show_changed: published whenever a file a show snapshot carries is written
# (extensions back the show up on it). The write helpers below call
# _note_show_write; writes that bypass them call _show_changed. A restore
# writes everything, so it holds them and publishes one event at the end.
_show_changed_hold = [0]


def _show_changed(*members) -> None:
    """Publish show_changed for snapshot members just written. Any thread."""
    names = sorted({m for m in members if m})
    if names and not _show_changed_hold[0]:
        _emit("show_changed", {"members": names})


_SHOW_FILE_SUFFIXES = (".json", ".qxw", *(f".{ext}" for ext in show_snapshot.IMAGE_TYPES))


def _show_file_holds(path, data: bytes) -> bool:
    """Does the show file *path* already hold exactly *data*? Saving the same
    bytes again isn't a change, so it sends no show_changed (a backup
    extension would otherwise upload the show again for nothing). Files no
    snapshot carries aren't read."""
    if Path(path).suffix not in _SHOW_FILE_SUFFIXES:
        return False
    try:
        if os.stat(path).st_size != len(data):
            return False
        with open(path, "rb") as f:
            return f.read() == data
    except OSError:
        return False


def _note_show_write(path) -> None:
    """After a file write: show_changed when the file is part of a snapshot."""
    if Path(path).suffix not in _SHOW_FILE_SUFFIXES:
        return
    try:
        member = show_snapshot.member_for_path(path, _snapshot_paths(), STAGE_LAYOUT_FILE.parent)
    except Exception:   # during import, before the paths exist
        return
    _show_changed(member)


# Scene swatch cache: {scene_id: swatch_data_uri}; cleared when workspace mtime changes.
_scene_swatch_cache: dict = {}
_scene_swatch_cache_mtime: float = 0.0

# Server-side tap-tempo chase runners: str(chase_id) -> {'step_ms': float, 'running': bool}
# Each entry corresponds to a background asyncio task on _qlc_loop stepping through scenes.
_tap_runners: dict = {}

# QLC+ WebSocket configuration
QLC_HOST = os.getenv("QLC_HOST", "localhost")
QLC_PORT = int(os.getenv("QLC_PORT", "9999"))
QLC_WS_URL = f"ws://{QLC_HOST}:{QLC_PORT}/qlcplusWS"

# AI Configuration from environment
AI_PROVIDER = os.getenv("AI_PROVIDER", "openai")
AI_API_KEY = os.getenv("AI_API_KEY", "")
AI_MODEL = os.getenv(
    "AI_MODEL",
    "gpt-4.1" if os.getenv("AI_PROVIDER", "openai") == "openai" else "claude-sonnet-4-6",
)

# Per-provider API keys — prefer explicit per-provider env vars; fall back to
# AI_API_KEY when it belongs to the primary provider.
_OPENAI_API_KEY = os.getenv("OPENAI_API_KEY") or (AI_API_KEY if AI_PROVIDER == "openai" else "")
_ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY") or (AI_API_KEY if AI_PROVIDER == "anthropic" else "")

# Per-provider model overrides. The secondary-provider fallbacks use fresh model IDs
# so the stale claude-3-5 name doesn't silently carry over when anthropic is added as
# a failover target to an openai-primary install.
_OPENAI_MODEL = os.getenv("OPENAI_MODEL") or (AI_MODEL if AI_PROVIDER == "openai" else "gpt-4.1")
_ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL") or (AI_MODEL if AI_PROVIDER == "anthropic" else "claude-sonnet-4-6")


def _parse_failover_chain(raw: str, default_provider: str) -> list:
    """Parse AI_PROVIDER_FAILOVER into an ordered, de-duped list of valid providers.

    Valid providers: 'anthropic', 'openai'. Unknowns (e.g. 'ollama') are dropped.
    An empty/missing value returns [default_provider] if it is valid, else [].
    """
    _VALID = {"anthropic", "openai"}
    if not raw or not raw.strip():
        return [default_provider] if default_provider in _VALID else []
    seen: list = []
    for part in raw.split(","):
        p = part.strip().lower()
        if p in _VALID and p not in seen:
            seen.append(p)
    return seen if seen else ([default_provider] if default_provider in _VALID else [])


AI_MODELS_FILE = data_path("ai_models.json")
# The order AI providers are tried in, when extensions add some (Settings → AI models).
AI_CHAIN_FILE = data_path("ai_chain.json")


def _load_ai_models() -> dict:
    """The saved per-feature models (Tools → AI models); {} when unset."""
    try:
        return ai_models.normalize(json.loads(AI_MODELS_FILE.read_text()))
    except (OSError, ValueError):
        return ai_models.normalize(None)


def _provider_config(provider: str, purpose: str = "chat") -> tuple:
    """Return (model, api_key) for the given provider and use ("chat" or
    "cue_edit"): the saved setting, then OPENAI_EDIT_MODEL /
    ANTHROPIC_EDIT_MODEL for cue edits, then the provider's model."""
    if provider == "anthropic":
        base, key = _ANTHROPIC_MODEL, _ANTHROPIC_API_KEY
    elif provider == "openai":
        base, key = _OPENAI_MODEL, _OPENAI_API_KEY
    else:
        return "", ""
    return ai_models.resolve(provider, purpose, _load_ai_models(), os.environ, base), key


# Ordered failover chain resolved once at startup.
AI_PROVIDER_FAILOVER = os.getenv("AI_PROVIDER_FAILOVER", "")
_AI_FAILOVER_CHAIN: list = _parse_failover_chain(AI_PROVIDER_FAILOVER, AI_PROVIDER)

# ----------------------------------------------------------------------------
# Circuit breaker — per-provider transient-failure back-off
# ----------------------------------------------------------------------------
_BREAKER_THRESHOLD = 3      # failures before opening
_BREAKER_COOLDOWN_S = 60    # seconds to back off after opening
_provider_breaker: dict = {}  # {provider: {"fails": int, "open_until": float}}
_breaker_lock = threading.Lock()


def _breaker_is_open(state: dict, provider: str, now: float) -> bool:
    info = state.get(provider)
    return info is not None and info.get("open_until", 0.0) > now


def _breaker_record_failure(state: dict, provider: str, now: float) -> None:
    info = state.setdefault(provider, {"fails": 0, "open_until": 0.0})
    info["fails"] += 1
    if info["fails"] >= _BREAKER_THRESHOLD:
        info["open_until"] = now + _BREAKER_COOLDOWN_S


def _breaker_record_success(state: dict, provider: str) -> None:
    state.pop(provider, None)


SERVICE_NAME = os.getenv("SERVICE", "qlcplus-web.service")

# A LIGHTS_DATA_DIR that doesn't exist yet is made here, before anything saves.
data_dir().mkdir(parents=True, exist_ok=True)

# Initialise the chat history database on startup (idempotent). Nothing a show
# needs is in it, so a damaged or unwritable file must not stop the server:
# a damaged one is moved aside and a new one started, anything else leaves
# chat history off and the rest running (#470).
CHAT_DB_STATUS = chat_store.open_or_recover(CHAT_DB_PATH)
if CHAT_DB_STATUS["moved_to"]:
    log.warning("chat_db_replaced", error=CHAT_DB_STATUS["error"], moved_to=CHAT_DB_STATUS["moved_to"])
elif not CHAT_DB_STATUS["ok"]:
    log.error("chat_db_unavailable", error=CHAT_DB_STATUS["error"], path=str(CHAT_DB_PATH))


def _is_local():
    """Detect whether we're running on the same host as QLC+.

    Returns True when QLC_HOST resolves to a loopback address or to one of
    this machine's own IPs, meaning we can use local systemctl / file
    operations instead of SSH.
    """
    if QLC_HOST in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        target_ip = socket.gethostbyname(QLC_HOST)
    except socket.gaierror:
        return False
    if target_ip.startswith("127."):
        return True
    # Check if the resolved IP belongs to one of our own interfaces
    try:
        local_ip = socket.gethostbyname(socket.gethostname())
        if target_ip == local_ip:
            return True
    except socket.gaierror:
        pass
    # Also compare against the hostname set in PI_HOSTNAME / HOSTNAME
    try:
        pi_hostname = os.getenv("PI_HOSTNAME", "")
        if pi_hostname and socket.gethostname().lower().startswith(pi_hostname.lower()):
            return True
    except Exception:
        pass
    return False


IS_LOCAL = _is_local()


def _make_host() -> Host:
    """The machine we're on: every machine-specific operation goes through
    this object (host.py)."""
    wanted = choose_host(os.environ, MOCK_DMX)
    if wanted == "mock":
        return MockHost()
    if wanted == "desktop":
        # Stopping has to wait in a signal handler, so with the real sleep.
        return DesktopHost(workspace=WORKSPACE_PATH, run_dir=WORKSPACE_DIR / "qlc", preview=OUTPUT_PREVIEW,
                           fixture_dir=fixture_definitions.USER_FIXTURE_DIR,
                           on_event=lambda kind: _qlc_process_event(kind),
                           stop_sleep=lambda seconds: _native_time_module().sleep(seconds))
    # Late-bound, so swapping IS_LOCAL or execute_command (tests) reaches it.
    return PiHost(lambda command: execute_command(command), is_local=lambda: IS_LOCAL,
                  lightsctl=LIGHTSCTL, service_name=SERVICE_NAME)


def _qlc_process_event(kind: str) -> None:
    """Something happened to the QLC+ a host runs itself (qlc_process.py)."""
    if kind == "port_moved":
        _follow_qlc_port(HOST.qlc_port)
    info = HOST.qlc_process() or {}
    log.warning("qlc_process", what=kind, **info)
    _emit("qlc_process", {"event": kind, **info})


def _follow_qlc_port(port: int) -> None:
    """The host moved QLC+ to *port* (its first one was taken): connect there
    from now on. The next WebSocket reconnect reads the new URL."""
    global QLC_PORT, QLC_WS_URL
    QLC_PORT = port
    QLC_WS_URL = f"ws://{QLC_HOST}:{QLC_PORT}/qlcplusWS"
    log.warning("qlc_port_moved", port=port)


HOST = _make_host()

if HOST.qlc_port:   # the host runs QLC+ itself, on a port it chose
    QLC_HOST, QLC_PORT = "127.0.0.1", HOST.qlc_port
    QLC_WS_URL = f"ws://{QLC_HOST}:{QLC_PORT}/qlcplusWS"
# The login for a QLC+ run with --web-auth: the host's own, or from the settings.
QLC_AUTH = HOST.qlc_auth or (
    (os.environ["QLC_WEB_USER"], os.environ["QLC_WEB_PASSWORD"])
    if os.getenv("QLC_WEB_USER") and os.getenv("QLC_WEB_PASSWORD") else None)

# ---------------------------------------------------------------------------
# QLC+ WebSocket — single persistent connection on a background event loop
# ---------------------------------------------------------------------------
# QLC+ 4.14.1 has a hard limit (~50) on concurrent WebSocket clients. Each
# call to websockets.connect() leaves the underlying TCP socket in CLOSE_WAIT
# when QLC+ closes its end (transport.abort() doesn't flush the FIN). Within
# minutes the limit is exhausted and new handshakes silently time out.
#
# The fix: maintain ONE long-lived WebSocket on a dedicated asyncio loop in a
# background thread. All Flask requests dispatch sends to that loop via a
# thread-safe call. The connection auto-reconnects if QLC+ drops it.
#
# Eventlet bridge (issue #47): under gunicorn's eventlet worker,
# eventlet.monkey_patch() replaces `threading` with green-thread-aware
# primitives tied to its cooperative hub. Two things break if this loop uses
# those patched primitives directly:
#   1. A monkey-patched threading.Event.set() called from a genuine OS thread
#      is never observed by a wait() on that same (patched) Event elsewhere —
#      verified directly: the waiter times out even though set() ran. Green
#      primitives only signal correctly within the hub's own scheduling.
#   2. concurrent.futures.Future (which asyncio.run_coroutine_threadsafe
#      returns) waits via threading.Condition internally; blocking on
#      future.result() either hangs the hub-side caller or corrupts the
#      handoff for the same reason as (1).
# The fix used below: run the loop's own thread and its startup handshake on
# eventlet's *original* (pre-patch) threading module — genuine OS-thread
# primitives on both ends of the handoff — and bridge the blocking wait for a
# coroutine's result through eventlet.tpool.execute() waiting on an original
# Event. This combination was verified against a real `websockets` server:
# WS I/O completes correctly and the eventlet hub stays responsive to other
# greenlets while a QLC+ call is in flight.
#
# The rule that keeps it working: the loop thread must NEVER touch a green
# primitive, and nothing may share one with it. A green Lock/Condition/Queue
# contended between the loop thread and the hub makes eventlet try to switch
# to a greenlet that lives on another OS thread ("greenlet.error: Cannot
# switch to a different thread"); the loop thread is then left parked on that
# lock forever, every QLC+ call times out, and the UI shows "Failed to apply
# scene ... via WebSocket". That froze production for three days in Nov 2026
# (structlog's print lock, EVENT_BUS, and concurrent.futures.Future's
# internal Condition are all green under the patch). So:
#   - _qlc_submit()/_LoopTask hand results back with call_soon_threadsafe and
#     an original Event — no concurrent.futures.Future on the hot path.
#   - _emit() and loop-thread logging go through _call_on_hub(), which defers
#     work from the loop thread to a hub greenlet via a lock-free deque.
#   - If the loop ever wedges anyway, _qlc_run() notices repeated timeouts,
#     probes the loop, and replaces it (see _note_qlc_timeout).

_qlc_loop: asyncio.AbstractEventLoop = None  # type: ignore
_qlc_loop_thread: threading.Thread = None  # type: ignore
_qlc_loop_thread_ident: int = None  # type: ignore  # OS thread id of the loop thread
_qlc_ws = None  # the actual websocket connection (lives on _qlc_loop)
_qlc_ws_connected_at = None  # time.monotonic() of the last connect; a plain float, safe from either thread
# Preview on a host that doesn't start QLC+ itself: sent on every new
# connection, ahead of anything else, to unpatch the outputs QLC+ loaded.
# Built on the hub (it reads the workspace), only read on the loop.
_preview_unpatch: list = []
_qlc_ws_lock: asyncio.Lock = None  # type: ignore
_qlc_pending_responses = {}  # reply marker -> deque of Futures, oldest first
_last_dmx_write_ts: float = None  # type: ignore  # set after each successful send
_ws_reconnect_count: int = 0  # monotonic count of successful (re)connections
# After a failed connect, callers get an error straight away until the next
# attempt is due: an effect at 25-33 fps would otherwise redial (and log) on
# every frame for as long as QLC+ takes to come back. Loop thread only.
QLC_CONNECT_BACKOFF_S = (0.5, 2.0)      # first wait, longest wait
QLC_CONNECT_LOG_EVERY_S = 10.0
_qlc_connect: dict = {"retry_at": 0.0, "wait": 0.0, "logged_at": None}


def _qlc_connect_failed(state: dict, now: float) -> bool:
    """Note a failed connect at *now* (monotonic): doubles the wait up to the
    longest. Returns whether to log this one (the first, then every 10 s)."""
    first, longest = QLC_CONNECT_BACKOFF_S
    state["wait"] = min(longest, state["wait"] * 2) if state["wait"] else first
    state["retry_at"] = now + state["wait"]
    log_it = state["logged_at"] is None or now - state["logged_at"] >= QLC_CONNECT_LOG_EVERY_S
    if log_it:
        state["logged_at"] = now
    return log_it
# Grand master level (0-255) as last set here or pushed by QLC+. A plain int:
# the loop thread reads and writes it without any (green) lock.
_grand_master_level: int = grand_master.FULL

# Loop-wedge watchdog state. Only touched from hub-side callers of _qlc_run.
QLC_WEDGE_TIMEOUTS = 3  # consecutive _qlc_run timeouts before probing the loop
_qlc_consecutive_timeouts: int = 0
_qlc_loop_restarts: int = 0
_qlc_restart_lock = threading.Lock()

# Work handed from the loop thread (or any other non-hub OS thread) to the hub.
# deque.append()/popleft() are atomic in CPython, so no lock is involved.
_hub_pending: "collections.deque" = collections.deque()
_hub_thread_ident: int = None  # type: ignore  # OS thread id of the eventlet hub
_hub_drainer_started = False


def _eventlet_active() -> bool:
    """True when running under gunicorn's eventlet worker (hub + monkey-patched threading)."""
    try:
        import eventlet.patcher
    except ImportError:
        return False
    return eventlet.patcher.is_monkey_patched("thread")


def _native_threading_module():
    """Return the real (pre-monkey-patch) threading module when under eventlet."""
    if _eventlet_active():
        import eventlet.patcher
        return eventlet.patcher.original("threading")
    return threading


def _native_time_module():
    """The real (pre-monkey-patch) time module when under eventlet."""
    if _eventlet_active():
        import eventlet.patcher
        return eventlet.patcher.original("time")
    return time


def _native_ident() -> int:
    """OS-level thread id (not a greenlet id, even under eventlet)."""
    return _native_threading_module().get_ident()


def _must_defer_to_hub() -> bool:
    """True when the caller is on a thread that must not touch green primitives:
    the QLC+ loop thread always, and under eventlet any OS thread other than
    the hub's (e.g. a tpool worker or a native audio callback thread)."""
    ident = _native_ident()
    if _qlc_loop_thread_ident is not None and ident == _qlc_loop_thread_ident:
        return True
    return (
        _hub_thread_ident is not None
        and ident != _hub_thread_ident
        and _eventlet_active()
    )


def _off_hub(fn, *args):
    """Run *fn* in eventlet's thread pool when called on the hub, and wait
    for it there; on any other thread (or without eventlet) run it inline.
    For slow, native-only work (file scans) that touches no green primitive."""
    if _eventlet_active() and not _must_defer_to_hub():
        import eventlet.tpool
        return eventlet.tpool.execute(fn, *args)
    return fn(*args)


# The fixture library index (every .qxf QLC+ ships, ~2 s to scan on the Pi 3)
# is built and reloaded in the thread pool, under a native lock (#438).
fixture_definitions.use_threading(_native_threading_module())
fixture_definitions.set_build_runner(_off_hub)


def _warm_fixture_index() -> None:
    """Build the fixture library index now, at startup, so the first cue or
    colour change after a restart doesn't wait for the scan."""
    t0 = time.monotonic()
    try:
        count = fixture_definitions.index_size()
    except Exception as e:      # noqa: BLE001 - the first lookup builds it instead
        print(f"⚠ Fixture library: couldn't index it at startup: {type(e).__name__}: {e}")
        return
    print(f"✓ Fixture library indexed: {count} definitions in {time.monotonic() - t0:.1f}s")


def _call_on_hub(fn, *args, **kwargs) -> None:
    """Run fn now if this thread may, otherwise queue it for the hub drainer.

    Deferred calls run in order, a few tens of milliseconds later, on a hub
    greenlet. Their return value is discarded, so use this only for
    fire-and-forget work (events, logging, cue dispatch).
    """
    if _must_defer_to_hub():
        _hub_pending.append((fn, args, kwargs))
    else:
        fn(*args, **kwargs)


def _drain_hub_pending(limit: int = 1000) -> int:
    """Run up to *limit* deferred hub calls. Returns how many ran."""
    ran = 0
    while ran < limit:
        try:
            fn, args, kwargs = _hub_pending.popleft()
        except IndexError:
            break
        ran += 1
        try:
            fn(*args, **kwargs)
        except Exception as e:
            print(f"deferred hub call {getattr(fn, '__name__', fn)} failed: "
                  f"{type(e).__name__}: {e}")
    return ran


# Ordered lanes (#412). Deferred work that waits on QLC+ (a cue's channel
# writes, a MIDI mapping, a cue stack follow) must not run on the drainer
# itself: the drainer is one greenlet, so a cue waiting 300 ms on a slow
# QLC+ held up every later MIDI message, event, log line and other list's
# cue behind it. Such work goes to a lane instead: one worker greenlet per
# source (a cue list, MIDI, the cue stack), so a source's calls run in order
# while the drainer and every other lane carry on. The QLC+ waits themselves
# already leave the hub (_qlc_run -> _native_wait -> tpool).
#
# Lanes live on the hub only: the drainer, lane workers and hub greenlets
# touch them; a non-hub thread (the loop, rtmidi) reaches one through
# _hub_pending like any other deferred call. So the lock below is only ever
# taken by hub greenlets (or, without eventlet, by plain threads).
# A lane never drops a call. Most are edges, not levels: a note-off that
# releases a flash, a stop or blackout cue, the token that lets a fader queue
# its next value. Losing one leaves a flash on or a fader dead for good,
# where a late one only arrives late. (The queue they came through,
# _hub_pending, has no limit either.) A deep lane is logged instead.
HUB_LANE_DEEP = 256  # queued calls on one lane worth a warning
_hub_lanes: dict = {}  # lane key -> {"queue": deque}
_hub_lanes_lock = threading.Lock()


def _call_on_hub_in_order(lane, fn, *args, **kwargs) -> None:
    """_call_on_hub() for work that may wait on QLC+: runs on *lane*'s worker,
    after every earlier call for the same lane, without holding up the
    drainer or other lanes. Fire-and-forget, like _call_on_hub()."""
    if _must_defer_to_hub():
        _hub_pending.append((_hub_lane_put, (lane, fn, args, kwargs, False), {}))
    else:
        _hub_lane_put(lane, fn, args, kwargs, True)


def _hub_lane_put(lane, fn, args, kwargs, inline: bool) -> None:
    """Queue a call on *lane* (hub side) and make sure a worker runs it. With
    *inline* and the lane idle, the caller becomes the worker and runs it
    now, as _call_on_hub() does off the loop thread."""
    with _hub_lanes_lock:
        state = _hub_lanes.get(lane)
        start = state is None
        if start:
            state = _hub_lanes[lane] = {"queue": collections.deque()}
        q = state["queue"]
        q.append((fn, args, kwargs))
        depth = len(q)
    if depth >= HUB_LANE_DEEP and depth % HUB_LANE_DEEP == 0:
        log.warning("hub_lane_deep", lane=str(lane), queued=depth)
    if not start:
        return
    if inline:
        _hub_lane_run(lane, state)
    else:
        threading.Thread(target=_hub_lane_run, args=(lane, state), daemon=True,
                         name=f"hub-lane-{lane}").start()


def _hub_lane_run(lane, state) -> None:
    """A lane's worker: run its calls in order until it is empty, then retire
    the lane (the next call starts a fresh worker)."""
    q = state["queue"]
    retired = False
    try:
        while True:
            with _hub_lanes_lock:
                if not q:
                    if _hub_lanes.get(lane) is state:
                        del _hub_lanes[lane]
                    retired = True
                    return
                fn, args, kwargs = q.popleft()
            try:
                fn(*args, **kwargs)
            except Exception as e:
                print(f"hub lane {lane} call {getattr(fn, '__name__', fn)} failed: "
                      f"{type(e).__name__}: {e}")
    finally:
        # Out through something no call should raise (a CancelledError, a
        # killed greenlet): a lane left registered with no worker would queue
        # every later call and run none. Retire it; what it still held goes
        # to a fresh worker.
        if not retired:
            with _hub_lanes_lock:
                left = list(q)
                q.clear()
                if _hub_lanes.get(lane) is state:
                    del _hub_lanes[lane]
            for fn, args, kwargs in left:
                _hub_lane_put(lane, fn, args, kwargs, False)


def _start_hub_drainer() -> None:
    """Start the greenlet (plain thread without eventlet) that runs deferred
    hub calls. Must be called from the hub thread; idempotent."""
    global _hub_drainer_started, _hub_thread_ident
    if _hub_drainer_started:
        return
    _hub_drainer_started = True
    _hub_thread_ident = _native_ident()

    def _run():
        while True:
            try:
                _drain_hub_pending()
            except Exception:
                pass
            time.sleep(0.05)

    threading.Thread(target=_run, daemon=True, name="hub-drainer").start()


def _start_qlc_loop():
    """Start the dedicated background event loop used for QLC+ comms."""
    _start_hub_drainer()
    if _qlc_loop is not None and _qlc_loop.is_running():
        return
    if _eventlet_active():
        import eventlet.tpool
        eventlet.tpool.execute(_start_qlc_loop_sync)
    else:
        _start_qlc_loop_sync()


def _start_qlc_loop_sync():
    """Blocking implementation of _start_qlc_loop — see eventlet bridge note above."""
    global _qlc_loop, _qlc_loop_thread, _qlc_ws_lock

    if _qlc_loop is not None and _qlc_loop.is_running():
        return

    native_threading = _native_threading_module()
    ready = native_threading.Event()

    def _run_loop():
        global _qlc_loop, _qlc_ws_lock, _qlc_loop_thread_ident
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _qlc_loop_thread_ident = _native_ident()
        _qlc_loop = loop
        _qlc_ws_lock = asyncio.Lock()
        ready.set()
        try:
            loop.run_forever()
        finally:
            loop.close()

    _qlc_loop_thread = native_threading.Thread(target=_run_loop, daemon=True, name="qlc-ws-loop")
    _qlc_loop_thread.start()
    ready.wait(timeout=5)


def _native_wait(event, timeout) -> bool:
    """Wait on an original (non-green) Event without blocking the eventlet hub."""
    if _eventlet_active():
        import eventlet.tpool
        return eventlet.tpool.execute(event.wait, timeout)
    return event.wait(timeout)


class _LoopTask:
    """Handle for a coroutine running on the QLC+ loop, usable from any thread.

    Replaces the concurrent.futures.Future from run_coroutine_threadsafe():
    that Future's internal Condition is green under eventlet, and the loop
    thread completing it while the hub cancels or waits on it is exactly the
    cross-thread contention that wedges the loop. Here the loop thread only
    writes plain attributes and sets an original Event; other threads only
    read those and post work back with call_soon_threadsafe().
    """

    def __init__(self, loop):
        self._loop = loop
        self._task = None
        self._cancel_requested = False
        self._done = _native_threading_module().Event()
        self._result = None
        self._exc = None

    # -- loop thread ---------------------------------------------------------

    def _start(self, coro) -> None:
        if self._cancel_requested:
            coro.close()
            self._exc = asyncio.CancelledError()
            self._done.set()
            return
        self._task = self._loop.create_task(coro)
        self._task.add_done_callback(self._finish)

    def _finish(self, task) -> None:
        if task.cancelled():
            self._exc = asyncio.CancelledError()
        else:
            self._exc = task.exception()
            if self._exc is None:
                self._result = task.result()
        self._done.set()

    def _cancel_on_loop(self) -> None:
        if self._task is not None:
            self._task.cancel()

    # -- any thread ----------------------------------------------------------

    def cancel(self) -> bool:
        self._cancel_requested = True
        try:
            self._loop.call_soon_threadsafe(self._cancel_on_loop)
        except RuntimeError:  # loop already closed
            pass
        return True

    def done(self) -> bool:
        # A task on a loop that _restart_qlc_loop() abandoned never finishes;
        # count it as done so callers start a fresh one (#166).
        return self._done.is_set() or self._loop is not _qlc_loop

    def wait(self, timeout) -> bool:
        return _native_wait(self._done, timeout)

    def result(self):
        if self._exc is not None:
            raise self._exc
        return self._result


def _qlc_submit(coro) -> _LoopTask:
    """Schedule *coro* on the QLC+ loop without waiting. Returns a _LoopTask."""
    if _qlc_loop is None or not _qlc_loop.is_running():
        _start_qlc_loop()
    loop = _qlc_loop
    handle = _LoopTask(loop)
    try:
        loop.call_soon_threadsafe(handle._start, coro)
    except RuntimeError as e:  # loop closed between the check and the submit
        coro.close()
        handle._exc = RuntimeError(f"QLC+ loop is not running: {e}")
        handle._done.set()
    return handle


def _qlc_run(coro, timeout=10):
    """Submit a coroutine to the QLC+ background loop and wait for the result."""
    if _qlc_loop_thread_ident is not None and _native_ident() == _qlc_loop_thread_ident:
        # Waiting here would block the very loop that has to run *coro*.
        coro.close()
        raise RuntimeError("_qlc_run() called on the QLC+ loop thread; await the coroutine instead")
    handle = _qlc_submit(coro)
    if not handle.wait(timeout):
        handle.cancel()
        _note_qlc_timeout()
        raise concurrent.futures.TimeoutError()
    _note_qlc_completed()
    return handle.result()


def _note_qlc_completed() -> None:
    global _qlc_consecutive_timeouts
    _qlc_consecutive_timeouts = 0


def _qlc_loop_responsive(timeout: float = 2.0) -> bool:
    """True if the QLC+ loop runs a trivial callback within *timeout* seconds."""
    loop = _qlc_loop
    if loop is None or not loop.is_running():
        return False
    ev = _native_threading_module().Event()
    try:
        loop.call_soon_threadsafe(ev.set)
    except RuntimeError:
        return False
    return _native_wait(ev, timeout)


def _note_qlc_timeout() -> None:
    """Count a _qlc_run timeout; replace the loop if it has stopped running.

    A slow or wedged QLC+ shows up as timeouts *inside* the coroutine (its own
    2-3 s waits), which still complete the task. An outer timeout means the
    loop itself never got to finish the task. After a few in a row, probe the
    loop; if it can't even run a no-op callback, it is wedged for good, so
    abandon it (and its WebSocket) and start a fresh one.
    """
    global _qlc_consecutive_timeouts
    _qlc_consecutive_timeouts += 1
    if _qlc_consecutive_timeouts < QLC_WEDGE_TIMEOUTS:
        return
    if not _qlc_restart_lock.acquire(blocking=False):
        return  # another caller is already probing/restarting
    try:
        if _qlc_consecutive_timeouts < QLC_WEDGE_TIMEOUTS:
            return  # a restart finished while we were waiting for the lock
        if _qlc_loop_responsive():
            log.warning("qlc_calls_timing_out_loop_alive",
                        consecutive_timeouts=_qlc_consecutive_timeouts)
            _qlc_consecutive_timeouts = 0
            return
        _restart_qlc_loop(f"{_qlc_consecutive_timeouts} consecutive timeouts; loop unresponsive")
    finally:
        _qlc_restart_lock.release()


def _restart_qlc_loop(reason: str) -> None:
    """Abandon a wedged QLC+ loop and start a new one.

    The old thread is stuck and can't be joined; it's a daemon, so it just
    lingers. Its WebSocket is dropped with it and the next call reconnects.
    Anything that was running on it (cue lists, audio chases) is lost.
    """
    global _qlc_loop, _qlc_loop_thread, _qlc_loop_thread_ident, _qlc_ws
    global _qlc_pending_responses, _qlc_loop_restarts, _qlc_consecutive_timeouts
    old_loop = _qlc_loop
    _qlc_loop = None
    _qlc_loop_thread = None
    _qlc_loop_thread_ident = None
    _qlc_ws = None
    _qlc_pending_responses = {}
    _qlc_consecutive_timeouts = 0
    _qlc_loop_restarts += 1
    if old_loop is not None:
        try:
            old_loop.call_soon_threadsafe(old_loop.stop)
        except RuntimeError:
            pass
    log.error("qlc_loop_restarted", reason=reason, restarts=_qlc_loop_restarts)
    _start_qlc_loop()
    _forget_loop_work()


def _forget_loop_work() -> None:
    """After a loop restart, drop the registries of work that ran on the old
    loop: those tasks will never finish, so their cleanup never runs (#166).
    Effects and audio-react restart on the new loop; cue lists and tap
    chases are reported as stopped."""
    global _audio_react_task
    with _active_cue_lists_lock:
        lost_lists = list(_active_cue_lists)
        _active_cue_lists.clear()
    lost_taps = list(_tap_runners)
    _tap_runners.clear()
    with _active_audio_chases_lock:
        lost_taps += list(_active_audio_chases)
        _active_audio_chases.clear()
    # Fades and the flash strobe ran on the old loop too. Their tasks are
    # gone, so clear the state that says they're running: a look fade left
    # "fading" kept an effect from restoring those channels, Show mode showed
    # a cue fade that never ended (and a follow that never fired), and a
    # strobe kept its channels with nothing flashing them.
    global _bright_fade
    _look_cancel()
    stack_was_busy = _stack_rt["fade"] is not None or _stack_rt["following"]
    _cue_stack_cancel()
    _bright_fade = {"overridden": set(), "fading": False}
    _flash_strobe_stop(restore=False)
    if stack_was_busy:
        _emit_cue_stack_state()
    if _fx_running:
        _fx_ensure_task()
    if _audio_react:
        _audio_react_task = _qlc_submit(_run_audio_react_async(_audio_react))
    if lost_lists or lost_taps:
        log.warning("qlc_loop_work_lost", cue_lists=lost_lists, tap_chases=lost_taps)


async def _ensure_qlc_ws():
    """Open the persistent WebSocket if needed. Lock-protected."""
    global _qlc_ws, _ws_reconnect_count, _qlc_ws_connected_at
    # In mock mode, return a MockQLCWebSocket immediately (no real connection).
    if MOCK_DMX:
        if _qlc_ws is None:
            _qlc_ws = _mock_dmx.MockQLCWebSocket()
        return _qlc_ws
    async with _qlc_ws_lock:
        # Treat both "missing" and "closed" cases as needing reconnect
        needs_connect = _qlc_ws is None
        if not needs_connect:
            try:
                # websockets >=10 exposes .closed; older uses .open
                if getattr(_qlc_ws, "closed", False):
                    needs_connect = True
            except Exception:
                needs_connect = True
        if needs_connect:
            # Make sure the previous connection (if any) is fully torn down
            # before opening a new one — otherwise the old TCP socket sits in
            # CLOSE_WAIT until garbage collection runs, eventually exhausting
            # QLC+'s connection slot pool.
            if time.monotonic() < _qlc_connect["retry_at"]:
                raise ConnectionError("QLC+ isn't answering; trying again shortly")
            old_ws = _qlc_ws
            _qlc_ws = None
            if old_ws is not None:
                try:
                    await asyncio.wait_for(old_ws.close(), timeout=1.0)
                except Exception:
                    pass
            try:
                _qlc_ws = await websockets.connect(
                    QLC_WS_URL,
                    open_timeout=3,
                    close_timeout=1,
                    ping_interval=20,
                    ping_timeout=10,
                    max_size=2 ** 20,
                    **({"additional_headers": basic_auth_headers(*QLC_AUTH)} if QLC_AUTH else {}),
                )
                # A new connection may be to a QLC+ that restarted, or loaded
                # another project, behind our back: read only universe 1 until
                # the hub has asked QLC+ again (within a second, from
                # _response_time_loop). Plain int/None stores, safe here.
                _qlc_universe_after_reconnect()
                _qlc_ws_connected_at = time.monotonic()
                # Start a background reader so QLC+ pushes don't fill the recv buffer
                asyncio.create_task(_qlc_reader(_qlc_ws))
                for command in _preview_unpatch:
                    await _qlc_ws.send(command)
                # QLC+ forgets the grand master when it restarts; put it back.
                if _grand_master_level != grand_master.FULL:
                    await _qlc_ws.send(grand_master.command(_grand_master_level))
                _ws_reconnect_count += 1
                _qlc_connect.update(retry_at=0.0, wait=0.0, logged_at=None)
                # Loop thread: structlog's print lock is green, so log via the hub.
                _call_on_hub(log.info, "qlc_ws_connected", url=QLC_WS_URL,
                             reconnect_count=_ws_reconnect_count)
                _emit("qlc_reconnect", {"url": QLC_WS_URL})
            except Exception as e:
                _qlc_ws = None
                if _qlc_connect_failed(_qlc_connect, time.monotonic()):
                    _call_on_hub(log.error, "qlc_ws_connect_failed",
                                 error_type=type(e).__name__, error=str(e))
                raise
        return _qlc_ws


async def _qlc_reader(ws):
    """Continuously drain incoming messages, dispatching API replies to waiters.

    Takes the websocket as an explicit argument so we don't race against
    reassignment of the global. When the connection drops, we explicitly close
    it to avoid leaking the underlying TCP socket into CLOSE_WAIT.
    """
    global _qlc_ws, _grand_master_level
    try:
        async for msg in ws:
            gm = grand_master.parse_push(msg)
            if gm is not None:
                # Moved here, in QLC+'s own web UI or by another client.
                if gm != _grand_master_level:
                    _grand_master_level = gm
                    _call_on_hub(_save_grand_master, gm)
                    _emit("grand_master", {"value": gm, "percent": grand_master.percent(gm)})
                continue
            _qlc_dispatch_reply(ws, msg)
    except Exception as e:
        print(f"QLC+ WebSocket reader exited: {type(e).__name__}: {e}")
    finally:
        # Drop the global reference so the next caller reconnects, and
        # explicitly close the underlying connection so the OS frees the FD
        # and QLC+ reclaims the slot — without this, sockets pile up in
        # CLOSE_WAIT for ~minutes until Python GC runs the destructor.
        try:
            await asyncio.wait_for(ws.close(), timeout=1.0)
        except Exception:
            pass
        if _qlc_ws is ws:
            _qlc_ws = None
            _emit("qlc_disconnect", {"url": QLC_WS_URL})


# Set inside the DMX read-back's own task: its test writes aren't the show's
# output, so they mustn't make the pre-show "DMX output" line read ok.
_dmx_probe_writes: contextvars.ContextVar = contextvars.ContextVar("dmx_probe_writes", default=False)


async def _qlc_send_commands(commands):
    """Send one or more raw QLC+ commands over the persistent WebSocket.
    Channel writes pass through the flash layer on the way (flash_layer.py),
    so a held flash stays on top of whatever wrote them."""
    await _qlc_send_raw(_flash.filter_commands(commands))


async def _qlc_send_raw(commands):
    """Send commands exactly as given: only for frames the flash layer
    already worked out (a press or a release)."""
    global _last_dmx_write_ts
    if MOCK_DMX:
        _mock_dmx.apply_commands(commands)
        if not _dmx_probe_writes.get():
            _last_dmx_write_ts = time.time()
        return
    ws = await _ensure_qlc_ws()
    async with _qlc_ws_lock:
        for command in commands:
            await ws.send(command)
    if not _dmx_probe_writes.get():
        _last_dmx_write_ts = time.time()


# QLC+ answers every API request, one reply each, in the order sent. A caller
# that stops waiting (timeout, cancel) leaves its entry behind as a
# placeholder, so the late reply is dropped instead of reaching the next
# caller for the same marker (#425). A placeholder whose reply never comes
# lapses after QLC_LATE_REPLY_S, and entries from an earlier connection are
# skipped: QLC+ answers only on the socket a request came in on.
QLC_LATE_REPLY_S = 10.0
# Only these get placeholders: QLC+ 4.14.4 answers every well-formed one
# (webaccess.cpp). getFunctionStatus is for the chase checks (#424).
# A reply that is lost all the same is eaten by its placeholder's place in
# line: the next caller's. That caller then times out with a reply having
# arrived meanwhile, and doesn't leave a placeholder of its own, so a lost
# reply costs one timeout instead of shifting every reply after it.
_QLC_ALWAYS_ANSWERS = frozenset({"getChannelsValues", "getFunctionStatus"})
# Replies eaten by a placeholder, per marker (QLC+ loop thread only).
_qlc_placeholder_eats: dict = {}


class _PendingReply:
    __slots__ = ("fut", "ws", "lapse_at")

    def __init__(self, fut, ws):
        self.fut, self.ws, self.lapse_at = fut, ws, None


def _qlc_prune_pending(waiters, ws, now: float) -> None:
    """Drop entries that can't get a reply any more: lapsed placeholders,
    and requests sent on a socket that is neither *ws* nor the live one."""
    for entry in [e for e in waiters
                  if (e.ws is not ws and e.ws is not _qlc_ws)
                  or (e.lapse_at is not None and now >= e.lapse_at)]:
        waiters.remove(entry)


def _qlc_dispatch_reply(ws, msg: str) -> bool:
    """Hand a QLC+API reply that arrived on *ws* to the oldest request sent
    on *ws* for it. Several callers can wait on the same marker (#164).
    Returns True if the reply matched a pending marker."""
    for key, waiters in list(_qlc_pending_responses.items()):
        if key not in msg:
            continue
        _qlc_prune_pending(waiters, ws, time.monotonic())
        entry = next((e for e in waiters if e.ws is ws), None)
        if entry is not None:
            waiters.remove(entry)
            if entry.lapse_at is None and not entry.fut.done():
                entry.fut.set_result(msg)
            elif entry.lapse_at is not None:
                # The late reply to a request nobody waits for: dropped.
                _qlc_placeholder_eats[key] = _qlc_placeholder_eats.get(key, 0) + 1
        if not waiters:
            _qlc_pending_responses.pop(key, None)
        return True
    return False


async def _qlc_request_reply(command, response_marker, timeout=2.0):
    """Send a command and wait for a response containing response_marker."""
    if MOCK_DMX:
        # Synthesize replies for the two QLC+API commands app.py uses.
        if response_marker == "getChannelsValues":
            # Parse max_ch from the command "QLC+API|getChannelsValues|1|1|<max>"
            try:
                max_ch = int(command.rsplit("|", 1)[-1])
            except (ValueError, IndexError):
                max_ch = 512
            return _mock_dmx.serialize_get_channels_values(max_ch)
        # Nothing else asks for a reply in mock mode: chases run on the
        # mock stepper (_send_function_status).
        return f"QLC+API|{response_marker}|OK"
    ws = await _ensure_qlc_ws()
    fut = asyncio.get_running_loop().create_future()
    entry = _PendingReply(fut, ws)
    waiters = _qlc_pending_responses.setdefault(response_marker, collections.deque())
    _qlc_prune_pending(waiters, ws, time.monotonic())
    waiters.append(entry)
    eats_before = _qlc_placeholder_eats.get(response_marker, 0)
    sent = timed_out = False
    try:
        async with _qlc_ws_lock:
            # Counts as sent from here: websockets writes the frame before it
            # waits on drain, so a caller cancelled inside send() still gets
            # a reply (#425). A dead socket's entries are pruned anyway.
            sent = True
            await ws.send(command)
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            timed_out = True
            raise
    finally:
        # Timed out though a placeholder ahead took a reply meanwhile: that
        # was most likely ours (the placeholder's own reply was lost), so no
        # placeholder here, or the next caller would lose its reply too.
        ours_eaten = timed_out and _qlc_placeholder_eats.get(response_marker, 0) != eats_before
        if (sent and response_marker in _QLC_ALWAYS_ANSWERS and not ours_eaten
                and not (fut.done() and not fut.cancelled())):
            # Gave up (timed out or cancelled) after sending: QLC+'s reply is
            # still on its way, so this entry stays as a placeholder that
            # drops it rather than handing it to the next caller (#425).
            entry.lapse_at = time.monotonic() + QLC_LATE_REPLY_S
        else:
            with contextlib.suppress(ValueError):
                waiters.remove(entry)
            if not waiters and _qlc_pending_responses.get(response_marker) is waiters:
                _qlc_pending_responses.pop(response_marker, None)


# ---------------------------------------------------------------------------
# Public API used by the rest of app.py
# ---------------------------------------------------------------------------

async def send_qlc_command(command):
    """Send a single command to QLC+ via the persistent WebSocket."""
    try:
        await _qlc_send_commands([command])
        return True
    except Exception as e:
        print(f"send_qlc_command error: {e}")
        return False


def set_channel_value(universe, address, value):
    """Set a single DMX channel via QLC+."""
    absolute_address = (universe * 512) + address
    return set_channel_values([(absolute_address, value)])


async def send_qlc_commands(commands):
    """Send one or more QLC+ commands. Uses the persistent connection."""
    try:
        await _qlc_send_commands(commands)
        return True
    except Exception as e:
        print(f"send_qlc_commands error: {e}")
        return False


def _channel_commands(channel_values) -> list:
    """Build QLC+ "CH|<abs>|<val>" commands, skipping invalid entries and
    clamping values to 0-255."""
    commands = []
    for channel, value in channel_values:
        try:
            ch = int(channel)
            val = max(0, min(255, int(value)))
        except (TypeError, ValueError):
            continue
        if ch > 0:
            commands.append(f"CH|{ch}|{val}")
    return commands


def _channel_change_payload(commands) -> dict:
    """Coalesced channel_change event payload for a batch of CH commands
    (one list event avoids flooding the stream when fades/strobe repeat)."""
    return {
        "channels": [{"channel": int(ch), "value": int(val)}
                     for cmd in commands
                     for ch, val in [cmd.split("|")[1:3]]]
    }


# ----------------------------------------------------------------------------
# Look fades: crossfade the rig to a set of levels (scene recalls, palettes)
# ----------------------------------------------------------------------------
#
# One fade at a time, run on the QLC+ loop like cue stack fades. The hub
# starts a fade by replacing _look_state (one assignment); the loop task
# stops as soon as _look_state isn't its own any more. Hub writes to a
# channel mid-fade (a Console fader, MIDI) add it to the state's
# "overridden" set, and the fade leaves that channel alone from then on.

LOOK_FADE_FRAME_S = 0.04
_look_state: dict = {"run": 0, "overridden": set(), "fading": False}
_look_task = None


def _look_cancel() -> None:
    global _look_state, _look_task
    task, _look_task = _look_task, None
    if task is not None:
        task.cancel()
    _look_state = {"run": _look_state["run"] + 1, "overridden": set(), "fading": False}


def _flash_limited(channel_values):
    """*channel_values* as the flash limits let this request write them, or
    None when they stop it. Anything but a limited request passes as it is."""
    origin = _request_origin()
    if flash_limits.limits_for(origin) is None:
        return channel_values
    found = request.environ[_FLASH_ENVIRON_KEY]
    channel_values = list(channel_values)
    if found["why"] and any(level for _ch, level in channel_values):
        return None                        # stopped already: only a blackout still gets through
    pairs, why, held = _flash_guard.live_write(origin, channel_values, found["plan"])
    found["held"] = found["held"] or held
    if why:
        found["why"], found["part_way"] = why, found["wrote"] or request.endpoint == "batch_action"
        return None
    found["wrote"] = True
    return pairs


def _look_fade(channel_values, fade_ms: int) -> bool:
    """Crossfade the given (channel, level) pairs from wherever they are now
    over *fade_ms*. Returns once the fade is started."""
    global _look_state, _look_task
    channel_values = _flash_limited(channel_values)
    if channel_values is None:
        return False
    target = {}
    for ch, val in channel_values:
        try:
            target[int(ch)] = max(0, min(255, int(val)))
        except (TypeError, ValueError):
            continue
    if not target:
        return True
    _look_cancel()
    # The look underneath other features moves to the new levels; a cue
    # stack fade still running lets go of these channels.
    pairs = sorted(target.items())
    _note_audio_react_base(pairs)
    _note_cue_stack_external_write(pairs)
    _note_brightness_fade_external_write(pairs)
    state = {"run": _look_state["run"], "overridden": set(), "fading": True, "target": set(target)}
    _look_state = state
    _look_task = _qlc_submit(_run_look_fade_async(state, target, int(fade_ms)))
    return True


async def _run_look_fade_async(state: dict, target: dict, fade_ms: int) -> None:
    loop = asyncio.get_running_loop()
    try:
        try:
            live = await _fetch_channel_values(max(target))
            start = {ch: int(live.get(ch, 0) or 0) for ch in target}
        except Exception as exc:
            # Can't read where the rig is: snap rather than leave it unchanged.
            print(f"[look-fade] couldn't read levels, snapping: {type(exc).__name__}: {exc}")
            start, fade_ms = dict(target), 0
        t0 = loop.time()
        sent: dict = {}
        beneath: set = set()   # channels whose level went under an effect, not out
        while _look_state is state:
            elapsed = (loop.time() - t0) * 1000
            base = _fx_base  # one snapshot: the hub swaps the dict, never pops (#169)
            # An effect stopped part-way through: its channels are ours again,
            # so write them out even if the level hasn't moved since.
            for ch in [ch for ch in beneath if ch not in base]:
                beneath.discard(ch)
                sent.pop(ch, None)
            frame = cue_stack.fade_frame(start, target, fade_ms, None, elapsed)
            changed = [(ch, v) for ch, v in sorted(frame.items())
                       if sent.get(ch) != v and ch not in state["overridden"]]
            if base:
                # Channels under a running effect: move the look beneath it.
                under = [(ch, v) for ch, v in changed if ch in base]
                for ch, v in under:
                    base[ch] = v
                sent.update(under)
                beneath.update(ch for ch, _ in under)
                changed = [(ch, v) for ch, v in changed if ch not in base]
            if changed:
                await _qlc_send_commands(_channel_commands(changed))
                sent.update(changed)
            if elapsed >= fade_ms:
                break
            await asyncio.sleep(LOOK_FADE_FRAME_S)
        if sent:
            _emit("channel_change", _channel_change_payload(_channel_commands(sorted(sent.items()))))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[look-fade] error: {type(exc).__name__}: {exc}")
    finally:
        if _look_state is state:
            state["fading"] = False


def _note_look_fade_external_write(channel_values) -> None:
    state = _look_state
    if not state.get("fading"):
        return
    for ch, _val in channel_values:
        try:
            state["overridden"].add(int(ch))
        except (TypeError, ValueError):
            continue


def set_channel_values(channel_values):
    """Set absolute QLC+ channel values via the persistent WebSocket.

    Args:
        channel_values: iterable of (absolute_channel, value), both 1-based / 0-255
    """
    channel_values = _flash_limited(channel_values)
    if channel_values is None:
        return False
    commands = _channel_commands(channel_values)
    if not commands:
        return True
    _note_audio_react_base(channel_values)
    _note_effect_base(channel_values)
    _note_flash_strobe_base(channel_values)
    _note_cue_stack_external_write(channel_values)
    _note_look_fade_external_write(channel_values)
    _note_brightness_fade_external_write(channel_values)
    try:
        _qlc_run(_qlc_send_commands(commands), timeout=5)
        _emit("channel_change", _channel_change_payload(commands))
        return True
    except Exception as e:
        print(f"set_channel_values error: {type(e).__name__}: {e}")
        return False


_workspace_root_cache: tuple | None = None   # (file identity, parsed root)


def _workspace_root():
    """The workspace's parsed root, for READING only: the tree is shared
    between calls, so code that edits the workspace parses its own copy
    (ET.parse(WORKSPACE_PATH)) and saves it with _atomic_write_tree.

    Parsed once per version of the file. Faders, MIDI, OSC and the Stage
    poll all come through here, and a parse per call is ~10 ms of the Pi's
    one worker each time. A save replaces the file (new inode and mtime), so
    the next call sees a different identity and parses again."""
    global _workspace_root_cache
    st = os.stat(WORKSPACE_PATH)
    key = (str(WORKSPACE_PATH), st.st_ino, st.st_mtime_ns, st.st_size)
    cached = _workspace_root_cache
    if cached is not None and cached[0] == key:
        return cached[1]
    root = ET.parse(WORKSPACE_PATH).getroot()
    _workspace_root_cache = (key, root)
    return root


def _fixture_elements(root):
    ns = {'qlc': 'http://www.qlcplus.org/Workspace'}
    return root.findall(".//qlc:Fixture", ns)


def _fixture_to_dict(fixture):
    ns = {'qlc': 'http://www.qlcplus.org/Workspace'}
    def text(tag, default=""):
        elem = fixture.find(f"qlc:{tag}", ns)
        return elem.text if elem is not None and elem.text is not None else default

    return {
        "id": int(text("ID", "0")),
        "name": text("Name"),
        "universe": int(text("Universe", "0")),
        "address": int(text("Address", "0")),
        "channels": int(text("Channels", "1")),
        "manufacturer": text("Manufacturer"),
        "model": text("Model"),
        "mode": text("Mode"),
    }


_workspace_fixtures_cache: tuple | None = None   # (parsed root, fixture dicts)


def get_workspace_fixtures(root=None):
    """Return fixture metadata from the configured workspace, as new dicts
    each call (callers add keys to them).

    Without *root* the dicts are built once per parse of the workspace
    (_workspace_root) and copied: MIDI faders, the Console and Stage polls
    call this many times a second, and building them is ~100x the copy."""
    global _workspace_fixtures_cache
    if root is not None:
        return [_fixture_to_dict(f) for f in _fixture_elements(root)]
    if not WORKSPACE_PATH.exists():
        return []
    root = _workspace_root()
    cached = _workspace_fixtures_cache
    if cached is None or cached[0] is not root:
        cached = (root, [_fixture_to_dict(f) for f in _fixture_elements(root)])
        _workspace_fixtures_cache = cached
    return [dict(f) for f in cached[1]]


def _engine_element(root):
    ns = {'qlc': 'http://www.qlcplus.org/Workspace'}
    engine = root.find("qlc:Engine", ns)
    if engine is not None:
        return engine
    return root.find("Engine")


def get_workspace_scenes(root=None):
    """Return real Engine scene functions, excluding Virtual Console references."""
    if root is None:
        if not WORKSPACE_PATH.exists():
            return []
        root = _workspace_root()
    engine = _engine_element(root)
    if engine is None:
        return []

    ns = "http://www.qlcplus.org/Workspace"
    scenes = []
    for func in engine.findall(f"{{{ns}}}Function") + engine.findall("Function"):
        if func.get("Type") != "Scene":
            continue
        fid = func.get("ID")
        if not fid or not fid.isdigit():
            continue
        scenes.append({
            "id": int(fid),
            "name": func.get("Name", f"Scene {fid}"),
            "path": func.get("Path", ""),
            "fixture_values": len(_find_children(func, "FixtureVal")),
        })
    return scenes


def _iter_scene_functions(engine):
    """Yield (id, element) for each real Engine scene function."""
    ns = "http://www.qlcplus.org/Workspace"
    for func in engine.findall(f"{{{ns}}}Function") + engine.findall("Function"):
        if func.get("Type") != "Scene":
            continue
        fid = func.get("ID")
        if not fid or not fid.isdigit():
            continue
        yield int(fid), func


def get_next_scene_id():
    """Return next available scene/function ID from Engine functions only."""
    scenes = get_workspace_scenes()
    if not scenes:
        return 0
    return max(scene["id"] for scene in scenes) + 1


# ---------------------------------------------------------------------------
# Workspace management helpers
# ---------------------------------------------------------------------------

_SAFE_NAME_RE = re.compile(r'^[A-Za-z0-9._-]+\.qxw$')
_RESERVED_WS = {"default.qxw", "autostart.qxw"}
# Name under which an unnamed live default.qxw is kept when you switch away from it.
MAIN_WORKSPACE_NAME = "studio-default"


def _safe_workspace_name(name: str) -> str | None:
    """Validate a workspace filename. Returns the name or None if invalid."""
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not _SAFE_NAME_RE.match(name):
        return None
    if name in _RESERVED_WS:
        return None
    if ".." in name or "/" in name or "\\" in name:
        return None
    return name


def _list_workspace_files() -> list[dict]:
    """Return .qxw files in WORKSPACE_DIR, excluding reserved aliases."""
    if not WORKSPACE_DIR.exists():
        return []
    active = _active_workspace_name()
    results = []
    for p in sorted(WORKSPACE_DIR.glob("*.qxw")):
        if p.name in _RESERVED_WS:
            continue
        results.append({
            "name": p.stem,
            "filename": p.name,
            "active": p.stem == active,
            "size_bytes": p.stat().st_size,
        })
    # default.qxw / autostart.qxw are aliases that switching copies INTO, so they are normally
    # hidden. But when no named workspace backs the active one (the rig was set up straight into
    # default.qxw, e.g. by an older `lightsctl set-default-workspace`), the live workspace IS default.qxw and
    # hiding it left the list empty ("No workspaces found") with the real workspace invisible.
    live = WORKSPACE_DIR / "default.qxw"
    if live.exists() and not any(w["active"] for w in results):
        results.insert(0, {
            "name": "default",
            "filename": "default.qxw",
            "active": True,
            "live": True,
            "size_bytes": live.stat().st_size,
        })
    return results


def _workspace_groups_path(stem: str) -> Path:
    return WORKSPACE_DIR / f"fixture_groups.{stem}.json"


def _copy_workspace_groups(src_stem: str, new_stem: str) -> None:
    """Give a new workspace its own copy of the source's fixture groups.

    Groups are lists of fixture IDs, and IDs differ between workspaces, so sharing one global file
    would point a new workspace's groups at fixtures it does not have. The source is its own
    per-workspace file if it has one, else the global file (what an unnamed live default uses).
    """
    src = _workspace_groups_path(src_stem)
    if not src.exists():
        src = GROUPS_FILE
    dest = _workspace_groups_path(new_stem)
    if src.exists():
        _atomic_copy(src, dest)
    else:
        _atomic_write_text(dest, '{"groups": {}}')


def _strip_workspace_to_fixtures(path: Path) -> None:
    """Keep a workspace's fixtures, output setup, groups and stage layout; drop scenes/chases/etc.

    Removes every <Function> and resets the Virtual Console to an empty frame (its buttons point
    at the functions just removed).
    """
    ns = "http://www.qlcplus.org/Workspace"
    ET.register_namespace("", ns)
    tree = ET.parse(path)
    root = tree.getroot()
    def local(e):
        return e.tag.split("}")[-1]
    for parent in list(root.iter()):
        for child in list(parent):
            if local(child) == "Function":
                parent.remove(child)
    for vc in [e for e in root.iter() if local(e) == "VirtualConsole"]:
        for child in list(vc):
            vc.remove(child)
        ET.SubElement(vc, f"{{{ns}}}Frame")
    path.write_bytes(_saved_workspace_bytes(root))


def _backup_unnamed_live_workspace() -> str | None:
    """Before a switch overwrites default.qxw: if no named workspace backs it, keep a copy.

    Otherwise the first switch would destroy the only copy of the rig's workspace. Returns the
    backup's filename, or None when nothing needed saving.
    """
    live = WORKSPACE_DIR / "default.qxw"
    if not live.exists():
        return None
    active = _active_workspace_name()
    if active != "default" and (WORKSPACE_DIR / f"{active}.qxw").exists():
        return None  # a named file already holds it
    # The rig's main workspace gets a stable, human name (not a timestamp). If that name is already
    # taken by an identical copy there is nothing to save; if by a DIFFERENT file, never overwrite it.
    backup = WORKSPACE_DIR / f"{MAIN_WORKSPACE_NAME}.qxw"
    if backup.exists():
        if backup.read_bytes() == live.read_bytes():
            return None
        backup = WORKSPACE_DIR / f"{MAIN_WORKSPACE_NAME}-{time.strftime('%Y%m%d-%H%M%S')}.qxw"
    shutil.copy2(live, backup)
    _copy_workspace_groups("default", backup.stem)  # its groups travel with it, so switching back is complete
    return backup.name


def _active_workspace_name() -> str:
    """Return the stem (no .qxw) of the currently active workspace.

    Reads ~/.qlcplus/current_workspace if present; falls back to 'default'.
    """
    if _WORKSPACE_POINTER.exists():
        try:
            val = _WORKSPACE_POINTER.read_text().strip()
            if val:
                return val
        except OSError:
            pass
    return "default"


def _set_active_workspace_name(stem: str) -> None:
    WORKSPACE_POINTER_PARENT = _WORKSPACE_POINTER.parent
    WORKSPACE_POINTER_PARENT.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(_WORKSPACE_POINTER, stem)


def _atomic_copy(src, dest) -> None:
    """Copy *src* over *dest* so a power cut leaves the old *dest* or the
    whole new one, never a truncated file: temp copy in the same directory,
    fsync, then rename over the original (as _atomic_write_text does)."""
    src, dest = Path(src), Path(dest)
    fixed = None
    if dest.suffix.lower() == ".qxw":
        raw = src.read_bytes()
        fixed = workspace_file.with_doctype(raw)    # QLC+ loads nothing without it (#434)
        if fixed == raw:
            fixed = None
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            if fixed is not None:
                out.write(fixed)
            else:
                shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        shutil.copystat(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _validate_qxw(path: Path) -> bool:
    """Return True only if path is parseable QLC+ XML with the right namespace."""
    try:
        tree = ET.parse(path)
        root = tree.getroot()
        return "qlcplus.org/Workspace" in (root.tag or "")
    except Exception:
        return False


def _workspace_missing_fixtures(workspace: bytes, also_present=(), reload: bool = True) -> list[dict]:
    """Fixtures in *workspace* that QLC+ has no definition (or mode) for.

    Headless QLC+ that hits one waits on a load-error dialog and never opens
    its web port (see fixture_definitions.missing_definitions). Checked only
    where QLC+'s fixture library is installed; elsewhere nothing can be told.
    A definition saved beside the workspace as Manufacturer-Model.qxf counts,
    as QLC+ looks there too.
    """
    if not fixture_definitions.SYSTEM_FIXTURE_DIR.is_dir():
        return []
    missing = fixture_definitions.missing_definitions(workspace, also_present=also_present)
    if missing and reload:
        # A definition added since the index was built (fixture editor, a copy).
        fixture_definitions.reload_definitions()
        missing = fixture_definitions.missing_definitions(workspace, also_present=also_present)

    def beside_workspace(m: dict) -> bool:
        name = f"{m['manufacturer'].replace(' ', '-')}-{m['model'].replace(' ', '-')}.qxf"
        return m["problem"] == "definition" and (WORKSPACE_DIR / name).is_file()

    return [m for m in missing if not beside_workspace(m)]


_doctype_held_back_for = None


def _saved_workspace_bytes(root) -> bytes:
    """A workspace tree as a routine save writes it: with the DOCTYPE QLC+
    needs to load it (#434), unless QLC+ has no definition for one of its
    fixtures. Stock headless QLC+ then stops at a load-error dialog and never
    opens its web port (#352), so the file is written as it has always been,
    without the DOCTYPE, and QLC+ starts with nothing rather than stuck. The
    startup fix leaves such files alone for the same reason. A missing
    definition that's added later gets the DOCTYPE on the next save."""
    global _doctype_held_back_for
    data = workspace_file.serialize(root, doctype=False)
    try:
        # No reindex here: a save mustn't rescan the library. A definition
        # added since the last index makes this hold back, the safe side.
        missing = _workspace_missing_fixtures(data, reload=False)
    except Exception:       # noqa: BLE001 - can't tell: the safe side
        missing = [{}]
    if missing:
        names = ", ".join(sorted(f"{m.get('manufacturer', '?')} {m.get('model', '?')}" for m in missing))
        if names != _doctype_held_back_for:
            _doctype_held_back_for = names
            print(f"workspace DOCTYPE: held back, so QLC+ won't stop at start-up; "
                  f"fixture definitions missing: {names}")
        return data
    _doctype_held_back_for = None
    return workspace_file.with_doctype(data)


def _missing_fixtures_response(missing: list[dict], action: str):
    """409 for a switch or restore that would leave QLC+ stuck at start-up.
    The API takes {"force": true} to go ahead anyway; the UI doesn't offer it."""
    return jsonify({
        "success": False,
        "error": (f"{fixture_definitions.describe_missing(missing)}. {action} would leave QLC+ "
                  "stuck at start-up. Add the definition (Fixture editor, or a .qxf in "
                  "~/.qlcplus/fixtures) and try again."),
        "missing_fixtures": missing,
    }), 409


def _groups_file() -> Path:
    """Return per-workspace fixture-groups path, falling back to global file."""
    active = _active_workspace_name()
    per_ws = WORKSPACE_DIR / f"fixture_groups.{active}.json"
    if per_ws.exists():
        return per_ws
    # Migrate: if global file exists but no per-workspace file, keep using global
    # until the user switches workspaces (migration happens lazily on first save
    # after a load).
    return GROUPS_FILE


def _bust_scene_swatch_cache() -> None:
    global _scene_swatch_cache, _scene_swatch_cache_mtime
    _scene_swatch_cache.clear()
    _scene_swatch_cache_mtime = 0.0


# Every open page asks /api/status every 15 s, and on the Pi the answer
# forks systemctl each time (a fork of this whole process on 1 GB of RAM).
# Kept for a few seconds so several pages share one check; a restart from
# here drops it so the next status shows the change.
QLC_SERVICE_STATUS_TTL_S = 8.0
_qlc_service_status_cache: tuple | None = None    # (monotonic time, (running, detail))


def _qlc_service_status() -> tuple:
    global _qlc_service_status_cache
    now = time.monotonic()
    cached = _qlc_service_status_cache
    if cached is not None and now - cached[0] < QLC_SERVICE_STATUS_TTL_S:
        return cached[1]
    status = HOST.qlc_status()
    _qlc_service_status_cache = (now, status)
    return status


_qlc_restarts_running = 0     # _last_look_saver_loop waits for these to finish


def _restart_qlc(recover: bool = False, fresh: bool = False) -> dict:
    """Restart QLC+, on a host that can. *recover*: it stopped answering.
    *fresh*: a new process, for what QLC+ only reads at start."""
    if not HOST.can("qlc_restart"):
        return {"success": False, "error": "not local — restart manually"}
    global _qlc_restarts_running
    _qlc_restarts_running += 1
    try:
        return _restart_qlc_now(recover, fresh)
    finally:
        _qlc_restarts_running -= 1


def _restart_qlc_now(recover: bool, fresh: bool) -> dict:
    global _qlc_service_status_cache
    _qlc_service_status_cache = None
    _qlc_started_chases.clear()     # a restarted QLC+ runs nothing until told to
    # QLC+ reads the even-master marks when it loads the workspace, so put
    # them in first (a switched or restored workspace may not have them).
    try:
        _ensure_even_master()
    except Exception as e:
        print(f"even-master marks skipped: {type(e).__name__}: {e}")
    if _preview_unpatch:
        _preview_refresh_unpatch()      # the next workspace may have more universes
    level = _grand_master_level
    _before_qlc_load()
    if recover:
        result = HOST.recover_qlc()
    else:
        result = HOST.respawn_qlc() if fresh else HOST.restart_qlc()
    if result.get("success"):
        _refresh_qlc_universe_limit()       # it opened the workspace again
    # A status poll during the restart may have kept "activating"; drop it
    # so the next poll sees the service as it is now.
    _qlc_service_status_cache = None
    if result.get("success"):
        _gm_file_update(even_pending_qlc_start=None)
        if result.get("reloaded"):
            _reset_simple_desk_after_load()
        if result.get("reloaded") and level != grand_master.FULL:
            _restore_grand_master(level)
    return result


def _simple_desk_universes() -> list:
    """QLC+ universe numbers (1-based) the loaded workspace has: the ones
    in its InputOutputMap, which the load rebuilt. Never more: QLC+ 4.14.4
    answers each reset with that universe's channel values, and for a
    universe it doesn't have, SimpleDesk::getAbsoluteChannelValue returns
    without releasing the universes lock, so the output and the web server
    stop for good (seen in a real QLC+)."""
    try:
        data = WORKSPACE_PATH.read_bytes()
    except OSError:
        return []
    if getattr(HOST, "opens_preview_copy", False):
        data = output_patch.preview_copy(data)     # what the host loaded (desktop_host._load_project)
    return sorted({int(u["universe"]) + 1 for u in output_patch.read_universes(data)})


def _reset_simple_desk_after_load() -> None:
    """After a project load in a running QLC+ (/loadProject), its simple desk
    still writes through faders of the universes the load deleted, so
    channel writes stop reaching the output (#420; QLC+ 4.14.4's
    SimpleDeskEngine keeps m_fadersMap across clearContents). Resetting
    each universe drops those faders. QLC+ answers each reset with a
    getChannelsValues message, so each goes out as a request for it. With
    no universes in the file nothing is reset (see _simple_desk_universes)."""
    async def reset_all():
        failed = []
        for n in _simple_desk_universes():
            try:
                await _qlc_request_reply(f"QLC+API|sdResetUniverse|{n}", "getChannelsValues", timeout=2.0)
            except Exception as e:      # noqa: BLE001 - reset the others anyway
                failed.append(f"{n} ({type(e).__name__})")
        return failed
    if MOCK_DMX:
        return
    try:
        failed = _qlc_run(reset_all(), timeout=30)
        if failed:
            print(f"simple desk reset after a workspace load: universe(s) {', '.join(failed)} failed")
    except Exception as e:
        print(f"simple desk reset after a workspace load failed: {type(e).__name__}: {e}")
    # A look written between the load and the resets was wiped by them.
    _request_output_resend()


def _restore_grand_master(level: int) -> None:
    """Loading a project into a running QLC+ resets the grand master, and the
    connection that would put it back stays open."""
    global _grand_master_level
    try:
        _qlc_run(_qlc_send_commands([grand_master.command(level)]), timeout=5)
    except Exception as e:
        print(f"grand master not restored: {type(e).__name__}: {e}")
        return
    _grand_master_level = level
    _save_grand_master(level)


def _find_children(element, tag):
    ns = "http://www.qlcplus.org/Workspace"
    return element.findall(f"{{{ns}}}{tag}") + element.findall(tag)


def _find_scene_element(scene_id_or_name):
    root = _workspace_root()
    engine = _engine_element(root)
    if engine is None:
        return None
    needle = str(scene_id_or_name).strip().lower()
    ns = "http://www.qlcplus.org/Workspace"
    for func in engine.findall(f"{{{ns}}}Function") + engine.findall("Function"):
        if func.get("Type") != "Scene":
            continue
        fid = func.get("ID", "")
        name = func.get("Name", "")
        if fid == str(scene_id_or_name) or name.lower() == needle:
            return func
    return None


def _scene_root_from_xml(scene_xml):
    scene_xml = scene_xml.strip()
    if not scene_xml:
        raise ValueError("Empty scene XML")
    return ET.fromstring(scene_xml)


def _decode_fixture_val_pairs(pairs, channel_count):
    """Decode raw FixtureVal (channel, value) pairs into 0-based offsets.

    QLC+ stores FixtureVal channels 0-based natively, but some historical
    hand-authored scenes in this project used 1-based channels. The base
    can't be reliably guessed per-scene from sparse data alone, so we anchor
    the decision in facts knowable from the fixture definition:

    - Any channel == 0 can only occur in 0-based data (1-based data never
      contains 0) -> 0-based.
    - Else, any channel == channel_count can only occur in 1-based data (a
      0-based offset's max is channel_count - 1) -> 1-based.
    - Otherwise the data is ambiguous; default to 0-based, matching QLC+'s
      native format and the scenes this heuristic most commonly sees.
    """
    if any(channel == 0 for channel, _ in pairs):
        one_based = False
    elif channel_count and any(channel == channel_count for channel, _ in pairs):
        one_based = True
    else:
        one_based = False

    shift = 1 if one_based else 0
    return [(channel - shift, value) for channel, value in pairs]


def scene_to_channel_values(scene_root):
    """Convert a QLC+ scene Function element to absolute channel/value pairs."""
    fixtures = {str(f["id"]): f for f in get_workspace_fixtures()}
    updates = []

    for fixture_val in _find_children(scene_root, "FixtureVal"):
        fixture_id = fixture_val.get("ID")
        fixture = fixtures.get(str(fixture_id))
        if not fixture or not fixture_val.text:
            continue

        raw_parts = [p.strip() for p in fixture_val.text.split(",") if p.strip() != ""]
        pairs = []
        for i in range(0, len(raw_parts) - 1, 2):
            try:
                pairs.append((int(raw_parts[i]), int(raw_parts[i + 1])))
            except ValueError:
                continue
        if not pairs:
            continue

        for offset, value in _decode_fixture_val_pairs(pairs, fixture["channels"]):
            if offset < 0 or offset >= fixture["channels"]:
                continue
            absolute_channel = fixture["universe"] * 512 + fixture["address"] + offset + 1
            updates.append((absolute_channel, value))

    return updates


def _generated_scene_result(result: dict, scene_xml: str) -> dict:
    """A generated scene that wasn't sent to the rig: its XML for save_scene
    and its levels as {"channel": level}, ready for a palette or a cue's
    recorded look."""
    try:
        updates = scene_to_channel_values(_scene_root_from_xml(scene_xml))
    except (ValueError, ET.ParseError) as e:
        return {**result, "success": False, "error": f"The generated scene didn't parse: {e}"}
    if not updates:
        return {**result, "success": False, "error": "Scene has no applicable FixtureVal channel values"}
    return {**result, "success": True, "applied": False, "scene_xml": scene_xml,
            "values": {str(ch): int(val) for ch, val in updates},
            "output": (result.get("output", "") + "\nGenerated, not applied to the rig.").strip(),
            "error": ""}


def apply_scene_xml_live(scene_xml):
    """Apply generated scene XML immediately via WebSocket channel updates."""
    scene_root = _scene_root_from_xml(scene_xml)
    updates = scene_to_channel_values(scene_root)
    if not updates:
        return {
            "success": False,
            "output": "",
            "error": "Scene has no applicable FixtureVal channel values",
        }
    success = set_channel_values(updates)
    return {
        "success": success,
        "output": f"Applied {len(updates)} channel values live via WebSocket",
        "error": "" if success else "Failed to apply channel values via WebSocket",
    }


def _scene_fade_in_ms(scene) -> int:
    """The scene's own fade-in from QLC+ (<Speed FadeIn="ms">), else 0."""
    for speed in _find_children(scene, "Speed"):
        try:
            return max(0, min(int(speed.get("FadeIn") or 0), cue_stack.MAX_TIME_MS))
        except (TypeError, ValueError):
            return 0
    return 0


def apply_existing_scene_live(scene_id_or_name, fade_ms=None):
    """Put a scene on the rig. *fade_ms* crossfades from the current look
    (None: the scene's own fade-in time; 0: snap)."""
    scene = _find_scene_element(scene_id_or_name)
    if scene is None:
        return {
            "success": False,
            "output": "",
            "error": f"Scene not found: {scene_id_or_name}",
        }
    updates = scene_to_channel_values(scene)
    if not updates:
        return {
            "success": False,
            "output": "",
            "error": f"Scene has no applicable channel values: {scene.get('Name', scene_id_or_name)}",
        }
    if fade_ms is None:
        fade_ms = _scene_fade_in_ms(scene)
    success = _look_fade(updates, fade_ms) if fade_ms and fade_ms > 0 else set_channel_values(updates)
    scene_name = scene.get("Name", str(scene_id_or_name))
    if success:
        _emit("scene_activated", {
            "scene_id": scene.get("ID"),
            "scene_name": scene_name,
        })
    return {
        "success": success,
        "output": (f"Fading to scene '{scene_name}' over {fade_ms / 1000:g} s ({len(updates)} channel values)"
                   if fade_ms and fade_ms > 0 else
                   f"Applied scene '{scene_name}' live via WebSocket ({len(updates)} channel values)"),
        "error": "" if success else f"Failed to apply scene '{scene_name}' via WebSocket",
    }


def _channels_values_stride(fields: list[str]) -> int:
    """Fields per channel in a getChannelsValues reply. Pure.

    QLC+ 4.14.1 sends <ch>|<value>|<type>; 4.14.2+ appends an override flag
    (<ch>|<value>|<type>|<override>). Channel numbers are consecutive, so the
    next channel number sits at index 3 or 4. The override flag is 0 or 1 and
    channels start at 1, so index 3 can't be mistaken for channel 2.
    """
    try:
        nxt = str(int(fields[0]) + 1)
    except (ValueError, IndexError):
        return 3
    if len(fields) > 3 and fields[3] == nxt:
        return 3
    if len(fields) > 4 and fields[4] == nxt:
        return 4
    # A single channel: QLC+ drops the trailing separator, so the old format
    # leaves 3 fields ("1|0|") and the new one 4 ("1|0||0").
    return 4 if len(fields) == 4 else 3


def _parse_channels_values(msg: str) -> dict[int, int]:
    """Parse a QLC+API|getChannelsValues|... reply into {abs channel: value}.
    Pure; accepts both the QLC+ 4.14.1 and the 4.14.2+ layouts."""
    fields = (msg or "").split("|")[2:]
    stride = _channels_values_stride(fields)
    values = {}
    for i in range(0, len(fields) - 1, stride):
        try:
            values[int(fields[i])] = int(fields[i + 1])
        except (ValueError, IndexError):
            continue
    return values


# Universes QLC+ has, so a read never asks past them: a read past them
# hangs QLC+ (output_patch.qlc_universe_count). Set on the hub from QLC+'s
# own /config page at startup, after each QLC+ (re)start and until QLC+ has
# answered once (output_patch.choose_universe_limit); only read on the QLC+
# loop thread. Until then, universe 1.
_qlc_universe_limit = 1
_qlc_universe_live = None       # what QLC+ itself last said, or None
_qlc_universe_stamp = None      # the QLC+ start stamp it was said for
_qlc_universe_cut_logged = None
_qlc_universe_ask_failed = False


def _qlc_universes_live() -> int | None:
    """How many universes the running QLC+ lists on its /config page, or None."""
    if MOCK_DMX:
        return None
    global _qlc_universe_ask_failed
    try:
        count = len(_qlc_output_lines()["universes"])
    except Exception as e:      # noqa: BLE001 - not answering yet: fall back
        if not _qlc_universe_ask_failed:
            print(f"QLC+ universe count: couldn't ask QLC+ ({type(e).__name__}); "
                  "reading universe 1 only until it answers")
        _qlc_universe_ask_failed = True
        return None
    _qlc_universe_ask_failed = False
    return count


def _workspace_universe_count() -> int:
    try:
        data = WORKSPACE_PATH.read_bytes()
    except OSError:
        data = None
    if data is not None and getattr(HOST, "opens_preview_copy", False):
        data = output_patch.preview_copy(data)      # what a desktop host loads
    return output_patch.qlc_universe_count(data)


def _refresh_qlc_universe_limit(stamp: str | None = None) -> int:
    """Set _qlc_universe_limit from QLC+ itself, or safely without it."""
    global _qlc_universe_limit, _qlc_universe_live, _qlc_universe_stamp
    try:
        live = _qlc_universes_live()
        if MOCK_DMX:
            _qlc_universe_limit = _workspace_universe_count()    # nothing to hang
        else:
            _qlc_universe_limit = output_patch.choose_universe_limit(
                live, _workspace_universe_count(), _qlc_universe_live)
        if live is not None:
            _qlc_universe_live = live
            _qlc_universe_stamp = stamp if stamp is not None else _qlc_service_started_at()
    except Exception as e:      # noqa: BLE001 - keep the last count rather than fail a restart
        print(f"QLC+ universe count not updated: {type(e).__name__}: {e}")
    return _qlc_universe_limit


def _before_qlc_load() -> None:
    """Before QLC+ loads a workspace that may have fewer universes: reads
    in flight during the load must fit both."""
    global _qlc_universe_limit
    try:
        _qlc_universe_limit = min(_qlc_universe_limit, _workspace_universe_count())
    except Exception as e:      # noqa: BLE001
        print(f"QLC+ universe count not lowered: {type(e).__name__}: {e}")


def _qlc_universe_after_reconnect() -> None:
    """On the QLC+ loop thread, at each new WebSocket connection."""
    global _qlc_universe_limit, _qlc_universe_live
    _qlc_universe_limit = min(_qlc_universe_limit, 1)
    _qlc_universe_live = None


def _check_qlc_universes() -> None:
    """From the probe loop: ask again after a QLC+ restart the server didn't
    make, and until QLC+ has answered for this run of it."""
    if _qlc_universe_live is None:
        _refresh_qlc_universe_limit()       # no systemctl call until QLC+ answers
        return
    stamp = _qlc_service_started_at()
    if stamp and stamp != _qlc_universe_stamp:
        _refresh_qlc_universe_limit(stamp)


def qlc_readable_channel(channel: int) -> bool:
    """Whether absolute *channel* (1-based) is in a universe QLC+ has."""
    return 1 <= channel <= _qlc_universe_limit * 512


async def _fetch_channel_values(max_ch):
    """Fetch live channel values via the persistent QLC+ WebSocket. Never
    past the universes QLC+ has: that read would hang it."""
    values = {}
    limit = _qlc_universe_limit * 512
    try:
        max_ch = int(max_ch)
    except (TypeError, ValueError):
        return values
    if max_ch > limit:
        global _qlc_universe_cut_logged
        if _qlc_universe_cut_logged != _qlc_universe_limit:
            _qlc_universe_cut_logged = _qlc_universe_limit
            print(f"channel_values: reads cut to {limit} channels; QLC+ has {_qlc_universe_limit} universe(s)")
        max_ch = limit
    if max_ch < 1:
        return values
    try:
        msg = await _qlc_request_reply(
            f"QLC+API|getChannelsValues|1|1|{max_ch}",
            response_marker="getChannelsValues",
            timeout=2.0,
        )
    except (TimeoutError, Exception) as e:
        print(f"channel_values fetch error: {type(e).__name__}: {e}")
        return values

    values = _parse_channels_values(msg)
    if not _channels_reply_covers(values, max_ch):
        # Replies are matched to requests by kind only, so the late answer to
        # an earlier, smaller read (the 15 s probe asks for one channel) can
        # land here. Treated as a failed read: saved as a look, or used as a
        # fade's starting levels, it would read as "everything else is 0".
        print(f"channel_values fetch error: reply covers {len(values)} of {max_ch} channels")
        return {}
    sink = _channel_flags_sink.get()
    if sink is not None:
        sink.update(_parse_channel_flags(msg))
    return values


def _channels_reply_covers(values: dict, max_ch) -> bool:
    """Whether a getChannelsValues reply plausibly answers a read of channels
    1..max_ch. Pure. QLC+ answers with every channel asked for, so a reply
    holding under half of them (of one universe's 512 at most) is the answer
    to some other read. Half, not all, to stay clear of off-by-one edges."""
    try:
        wanted = min(int(max_ch), 512)
    except (TypeError, ValueError):
        return True
    return wanted <= 1 or len(values) * 2 >= wanted


def _parse_channel_flags(msg: str) -> dict[int, tuple[str, bool]]:
    """{abs channel: (type, overridden)} from a getChannelsValues reply. Pure.

    *type* is QLC+'s channel group, "0.#RRGGBB" for an intensity channel and
    "" for a channel no fixture is patched on. *overridden* is the Simple
    Desk override flag: True for a level written with CH|<abs>|<value> and
    not reset since. QLC+ 4.14.1 doesn't send the flag, so its replies give
    {} (nothing is known to be overridden)."""
    fields = (msg or "").split("|")[2:]
    if _channels_values_stride(fields) != 4:
        return {}
    flags = {}
    for i in range(0, len(fields) - 3, 4):
        try:
            flags[int(fields[i])] = (fields[i + 2], fields[i + 3].strip() == "1")
        except ValueError:
            continue
    return flags


# Set to a dict by a task that also wants each channel's type and override
# flag from its own _fetch_channel_values() read (_parse_channel_flags). A
# context variable, so every read of levels and flags goes through that one
# function and whatever limits it puts on a read.
_channel_flags_sink: contextvars.ContextVar = contextvars.ContextVar("channel_flags_sink", default=None)


async def _fetch_channel_flags(max_ch) -> tuple[dict, dict]:
    """(levels, flags) for channels 1..max_ch from one read. Both are {} when
    the read failed."""
    flags: dict = {}
    token = _channel_flags_sink.set(flags)
    try:
        values = await _fetch_channel_values(max_ch)
    finally:
        _channel_flags_sink.reset(token)
    return values, flags


def get_current_channel_values(max_ch=None):
    if max_ch is None:
        max_ch = 32
        for fixture in get_workspace_fixtures():
            max_ch = max(max_ch, fixture["universe"] * 512 + fixture["address"] + fixture["channels"])
    try:
        return _qlc_run(_fetch_channel_values(max_ch), timeout=4)
    except Exception as e:
        print(f"channel_values fetch error: {type(e).__name__}: {e}")
        return {}


# ----------------------------------------------------------------------------
# Boot-time look restore (issue: unattended reboot = blackout)
#
# A fresh boot initializes every DMX channel to 0, so a self-reboot (watchdog
# reset, power blip) leaves the venue dark even though everything recovered.
# The server keeps a rolling snapshot of the last non-blackout look and, on a
# fresh boot where output is still all-zero, re-applies it.
#
# Deliberate behaviors:
#   - Blackouts are never saved: the file always holds the last *lit* look,
#     so a reboot right after an intentional blackout will bring lights back.
#   - Restore only runs within BOOT_RESTORE_MAX_UPTIME_S of kernel boot —
#     a plain service restart (deploy) never re-applies stale state.
#   - Restore requires positive evidence of blackout (a non-empty all-zero
#     read); a failed/empty QLC+ fetch is retried, never treated as dark.
# ----------------------------------------------------------------------------

LAST_LOOK_FILE = data_path("last_look.json")
BOOT_RESTORE_ENABLED = os.getenv("BOOT_RESTORE", "1").lower() not in ("0", "false", "no")
BOOT_RESTORE_MAX_UPTIME_S = 600
LAST_LOOK_SAVE_INTERVAL_S = 10


def _atomic_write_text(path, text: str) -> None:
    """Write *text* to *path* so a power cut leaves the old file or the new
    one, never half of one (#168): temp file in the same directory, fsync,
    then rename over the original."""
    path = Path(path)
    same = _show_file_holds(path, text.encode())
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    if not same:
        _note_show_write(path)


def _quarantine_corrupt(path) -> None:
    """Move an unreadable data file aside before the caller starts from an
    empty store, so the next save can't overwrite the only copy (#168)."""
    path = Path(path)
    dest = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        os.replace(path, dest)
        log.error("data_file_unreadable", path=str(path), moved_to=str(dest))
    except OSError as exc:
        log.error("data_file_unreadable", path=str(path), error=str(exc))
    _store_view_drop(path)


# Parsed JSON stores for READ-ONLY views: {path: (file identity, parsed store)}.
# Show mode polls the cue stack and the open timeline every half second or so
# and a large show's files take a few ms to parse each time; this keeps the
# parsed store until the file changes, as _workspace_root does for the XML.
# Callers of _store_view() share one object, so they must never change it:
# anything that edits a store parses its own copy (_load_cue_lists() etc.).
# None of these views is reachable from the QLC+ loop thread (only hub
# greenlets and tpool workers use them), so a plain dict with whole-tuple
# writes is enough: no lock.
_store_view_cache: dict = {}


def _store_identity(path) -> tuple:
    st = os.stat(path)
    return (str(path), st.st_ino, st.st_mtime_ns, st.st_size)


def _store_view(path, parse):
    """parse() of the store at *path*, parsed once per version of the file
    (inode, mtime and size: a save replaces the file, so it always shows).
    A missing file isn't cached, so parse() decides what an absent store is."""
    path = Path(path)
    try:
        key = _store_identity(path)
    except OSError:
        _store_view_cache.pop(str(path), None)
        return parse()
    hit = _store_view_cache.get(str(path))
    if hit is not None and hit[0] == key:
        return hit[1]
    data = parse()
    # Keep it only if the file is still the one we stat'ed: parse() may have
    # moved a corrupt file aside, or a save may have landed in between.
    try:
        if _store_identity(path) == key:
            _store_view_cache[str(path)] = (key, data)
    except OSError:
        pass
    return data


def _store_view_drop(path) -> None:
    """Forget the cached view of *path* (after a save, or a corrupt file moved aside)."""
    _store_view_cache.pop(str(Path(path)), None)


def _parse_last_look(text: str) -> dict[int, int]:
    """Parse a saved look file into {channel: value}. Invalid entries are
    dropped; anything unparseable yields {}."""
    try:
        data = json.loads(text)
        raw = data.get("values", {})
    except (ValueError, AttributeError):
        return {}
    values = {}
    for ch, val in raw.items() if isinstance(raw, dict) else []:
        try:
            c, v = int(ch), int(val)
        except (TypeError, ValueError):
            continue
        if c > 0:
            values[c] = max(0, min(255, v))
    return values


def _should_restore_look(uptime_s, current_values, saved_values) -> bool:
    """Pure decision: restore only on a fresh boot, with a lit saved look,
    when current output is confirmed all-zero."""
    if uptime_s is None or uptime_s > BOOT_RESTORE_MAX_UPTIME_S:
        return False
    if not saved_values or not any(saved_values.values()):
        return False
    if not current_values:  # empty dict = fetch failed, not evidence of dark
        return False
    return not any(current_values.values())


def _last_look_file() -> Path:
    """Return the per-workspace last-look snapshot path.

    Different workspaces can have entirely different fixture patches and
    channel counts, so a saved look must not leak across a workspace switch
    — unlike fixture groups (_groups_file), which are safe to share via a
    global fallback, replaying another venue's raw channel values onto a
    fresh patch is exactly the bug this scoping prevents (load_workspace
    restarts qlcplus-web, and the restart-triggered restore would otherwise
    blast the *previous* workspace's snapshot onto the newly loaded one).
    Falls back to the pre-workspace-switching global file only for the
    default workspace, so upgrading installs don't lose crash-recovery on
    their first restart.
    """
    active = _active_workspace_name()
    per_ws = WORKSPACE_DIR / f"last_look.{active}.json"
    if per_ws.exists():
        return per_ws
    if active == "default" and LAST_LOOK_FILE.exists():
        return LAST_LOOK_FILE
    return per_ws


def _load_last_look() -> dict[int, int]:
    try:
        return _parse_last_look(_last_look_file().read_text())
    except OSError:
        return {}


# Bumped when QLC+'s output was reset (a qlcplus-web restart): the effect and
# audio-react runners clear their "last sent" caches and send every channel
# again. A plain int, read on the QLC+ loop thread: no green primitives.
_output_resend_gen = 0


def _request_output_resend() -> None:
    """Have the effect and audio-react runners resend every channel."""
    global _output_resend_gen
    _output_resend_gen += 1


def _qlc_service_started_at() -> str:
    """Start stamp of QLC+ — changes iff it (re)started. Empty string when
    unavailable."""
    return HOST.qlc_started_at()


WRITE_FAIL_REMIND_S = 30


class _WriteFailures:
    """Log a frame loop's failed QLC+ writes once per outage, not once a frame.

    A frame loop that keeps running while QLC+ is down (a qlcplus-web restart)
    would otherwise print the same error 25-33 times a second. The first
    failure is logged in full, then a "still failing" line every
    WRITE_FAIL_REMIND_S, and one line when writes work again. One instance per
    loop, used only on that loop's thread: no locks, no green primitives."""

    def __init__(self, label: str):
        self.label = label
        self.count = 0
        self.reminded_at = 0.0

    def failed(self, exc, now: float | None = None) -> str | None:
        now = time.time() if now is None else now
        self.count += 1
        if self.count == 1:
            msg = (f"[{self.label}] write failed: {type(exc).__name__}: {exc} "
                   "(muting repeats until a write works)")
        elif now - self.reminded_at >= WRITE_FAIL_REMIND_S:
            msg = f"[{self.label}] writes still failing ({self.count} so far): {type(exc).__name__}"
        else:
            return None
        self.reminded_at = now
        print(msg)
        return msg

    def ok(self) -> str | None:
        if not self.count:
            return None
        msg = f"[{self.label}] writes working again after {self.count} failed"
        self.count = 0
        print(msg)
        return msg


def _restart_restore_values(current_values, saved_values, effect_channels):
    """Pure decision for the restart restore, with effects running.

    A restart zeroes QLC+'s output, but a running effect rewrites its own
    channels within a frame, so "output already non-zero" says nothing about
    the rest of the rig. Channels an effect owns are left out of both the
    check and the write (the effect runner repaints them from _fx_base).
    Returns the (channel, value) pairs to write, or None to leave it alone."""
    owned = set(effect_channels or ())
    rest = {ch: v for ch, v in (current_values or {}).items() if ch not in owned}
    if not _should_restore_look(0, rest, saved_values):
        return None
    return [(ch, v) for ch, v in sorted(saved_values.items()) if ch not in owned]


def _effect_base_look() -> dict:
    """{channel: level} beneath running effects and audio react. One snapshot
    of each dict: the hub swaps them, never pops (#169)."""
    audio_base = (_audio_react or {}).get("base") or {}
    return {**_fx_base, **audio_base}


def _effect_owned_channels() -> set:
    """Channels a running effect or audio react draws every frame."""
    return set(_effect_base_look())


def _restore_after_qlc_restart():
    """QLC+ just (re)started — it transmits all-zeros until something sets a
    look, so an unattended crash-restart blacks the venue out exactly like a
    reboot does. Re-apply the saved look once output is confirmed all-zero
    (ignoring channels running effects own)."""
    # The effect and audio-react runners only send channels whose level
    # changed, so after a restart they'd leave QLC+'s zeros on any they hold
    # steady (a flash between hits sits at its base).
    _request_output_resend()
    saved = _load_last_look()
    if not saved:
        return
    if _show_blacked_out(boot=False):
        print("qlc-restart-restore: the show is in blackout, leaving it dark")
        return
    deadline = time.time() + 120
    while time.time() < deadline:
        current = get_current_channel_values()
        if current:
            owned = _effect_owned_channels()
            values = _restart_restore_values(current, saved, owned)
            if values is not None:
                ok = set_channel_values(values) if values else True
                lit = sum(1 for _, v in values if v)
                under = f", {len(owned)} channels left to running effects/audio react" if owned else ""
                print(f"qlc-restart-restore: re-applied last look ({lit} lit channels{under}) ok={ok}")
            else:
                print("qlc-restart-restore: output already non-zero, leaving it alone")
            return
        time.sleep(5)
    print("qlc-restart-restore: QLC+ never returned channel data, giving up")


def _last_look_saver_loop():
    """Every LAST_LOOK_SAVE_INTERVAL_S: snapshot the current look to disk if
    it's lit and changed, and watch for QLC+ service restarts (which reset
    output to zeros) to trigger a restore."""
    last_written = None
    qlc_started_at = _qlc_service_started_at()
    while True:
        time.sleep(LAST_LOOK_SAVE_INTERVAL_S)
        try:
            if _qlc_restarts_running:
                # Mid-restart: after a reload the simple desk resets would
                # wipe a look restored now, and the new stamp would already
                # be taken. Look again next time.
                continue
            stamp = _qlc_service_started_at()
            if stamp and qlc_started_at and stamp != qlc_started_at:
                print("last-look saver: qlcplus-web restart detected — checking for blackout")
                _check_qlc_universes()
                _restore_after_qlc_restart()
            if stamp:
                qlc_started_at = stamp

            values = get_current_channel_values()
            if not values or not any(values.values()):
                continue  # never overwrite the saved look with a blackout
            # The look under running effects and audio react, not one frame of them.
            values = {**values, **_effect_base_look(), **_channel_test_look()}
            snap = {str(k): int(v) for k, v in sorted(values.items())}
            if snap == last_written:
                continue
            last_look_file = _last_look_file()
            last_look_file.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(last_look_file, json.dumps({
                "values": snap,
                "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }))
            last_written = snap
        except Exception as e:
            print(f"last-look saver error: {e}")


def _boot_restore_last_look():
    """On a fresh boot, re-apply the saved look once QLC+ confirms the
    output is all-zero. Gives up quietly after ~3 minutes."""
    saved = _load_last_look()
    if not saved:
        print("boot-restore: no saved look, skipping")
        return
    if _show_blacked_out(boot=True):
        print("boot-restore: the show was in blackout, leaving it dark")
        return
    deadline = time.time() + 180
    while time.time() < deadline:
        uptime_s = HOST.boot_age_s()
        if uptime_s is not None and uptime_s > BOOT_RESTORE_MAX_UPTIME_S:
            print(f"boot-restore: uptime {int(uptime_s)}s > {BOOT_RESTORE_MAX_UPTIME_S}s — "
                  "service restart, not a boot; skipping")
            return
        current = get_current_channel_values()
        if current:
            if _should_restore_look(uptime_s, current, saved):
                ok = set_channel_values(saved.items())
                lit = sum(1 for v in saved.values() if v)
                print(f"boot-restore: re-applied last look ({lit} lit channels) ok={ok}")
            else:
                print("boot-restore: output already non-zero, leaving it alone")
            return
        time.sleep(5)
    print("boot-restore: QLC+ never returned channel data, giving up")


def _fixture_channels_info(fixture):
    """Return resolved channel info for a fixture, sourced from .qxf when available.

    Returns a list of dicts with keys: offset, name, role, preset, group, colour.
    Falls back to a synthetic list (Ch 1, Ch 2, ...) when no definition is found.
    """
    manufacturer = fixture.get("manufacturer", "") or ""
    model = fixture.get("model", "") or ""
    mode_name = fixture.get("mode", "") or ""

    mode = fixture_definitions.get_mode(manufacturer, model, mode_name)
    if mode is None or not mode.channels:
        # Fall back: synthesize generic channel info from the heuristic roles
        roles = _fixture_roles_heuristic(fixture)
        offset_to_role: dict[int, str] = {}
        for role, val in roles.items():
            if role == "brightness":
                continue
            if isinstance(val, int):
                offset_to_role[val] = role
        info = []
        for offset in range(int(fixture.get("channels", 0))):
            role = offset_to_role.get(offset)
            info.append({
                "offset": offset,
                "name": role.title() if role else f"Ch {offset + 1}",
                "role": role,
                "preset": None,
                "group": None,
                "colour": None,
            })
        return info

    return [ch.to_dict() for ch in mode.channels]


def _fixture_roles(fixture):
    """Resolve role offsets for a fixture using its .qxf definition.

    Returns a dict like:
        {"dimmer": 0, "warm": 1, "cool": 2, "amber": 3, "brightness": [0]}

    If the .qxf is missing or doesn't cover this mode, falls back to the
    legacy heuristic that inspects fixture name + channel count.
    """
    manufacturer = fixture.get("manufacturer", "") or ""
    model = fixture.get("model", "") or ""
    mode_name = fixture.get("mode", "") or ""

    mode = fixture_definitions.get_mode(manufacturer, model, mode_name)
    if mode is not None and mode.channels:
        return mode.role_offsets()

    return _fixture_roles_heuristic(fixture)


def _fixture_roles_heuristic(fixture):
    """Legacy heuristic-based role inference. Used only when no .qxf is found.

    Channel offsets are 0-based within the fixture's DMX footprint.
    Returns a dict keyed by role name. "brightness" is a list of offsets
    that should track overall intensity (used by adjust_brightness/fade).
    """
    channels = fixture["channels"]
    name = f"{fixture.get('manufacturer', '')} {fixture.get('model', '')} {fixture.get('name', '')}".lower()

    # Generic 3-channel RGB par (e.g. SlimPAR 56 in 3-Ch mode)
    if channels == 3:
        return {"red": 0, "green": 1, "blue": 2, "brightness": [0, 1, 2]}

    # Chauvet SlimPAR Pro W (9-Channel mode): dimmer + WWA + macros/strobe/programs
    # CH1 Master Dimmer, CH2 Warm, CH3 Cool, CH4 Amber, CH5 Macro, CH6 Strobe,
    # CH7 Auto Programs, CH8 Auto Speed, CH9 Dimmer Speed Mode
    if "pro w" in name and channels >= 9:
        return {
            "dimmer": 0,
            "warm": 1,
            "cool": 2,
            "amber": 3,
            "macro": 4,
            "strobe": 5,
            "brightness": [0],
        }

    # Chauvet SlimPAR Pro H (7-Channel mode): dimmer + RGBA + macro + strobe
    if "pro h" in name and channels >= 7:
        return {
            "dimmer": 0,
            "red": 1,
            "green": 2,
            "blue": 3,
            "amber": 4,
            "macro": 5,
            "strobe": 6,
            "brightness": [0],
        }

    # Generic 7-channel RGBA par fallback
    if channels == 7:
        return {
            "dimmer": 0,
            "red": 1,
            "green": 2,
            "blue": 3,
            "amber": 4,
            "brightness": [0],
        }

    # Generic 8+ channel RGBW par fallback (only used when Pro W/Pro H didn't match)
    if channels >= 7:
        return {
            "dimmer": 0,
            "red": 1,
            "green": 2,
            "blue": 3,
            "white": 4,
            "brightness": [0],
        }

    return {"dimmer": 0, "brightness": [0]}


def _absolute_channel(fixture, offset):
    return fixture["universe"] * 512 + fixture["address"] + offset + 1


def _fixture_offset_error(fixture: dict, offset) -> str | None:
    """Why *offset* (0-based) isn't one of *fixture*'s channels, or None.
    Past the last channel a write lands on the next fixture, or the next
    universe; a negative one on the fixture before."""
    if isinstance(offset, bool) or not isinstance(offset, int):
        return "channel must be a whole number (a 0-based offset within the fixture)"
    count = max(0, int(fixture.get("channels") or 0))
    if not 0 <= offset < count:
        name = fixture.get("name") or f"Fixture {fixture.get('id')}"
        return (f"channel {offset} is outside {name}, which has {count} channel{'s' if count != 1 else ''} "
                f"(0 to {count - 1})")
    return None


def _parse_level(value, current=None, default=200):
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    if text.endswith("%"):
        try:
            return round(max(0, min(100, float(text[:-1]))) * 255 / 100)
        except ValueError:
            return default
    try:
        if text[0] in "+-" and current is not None:
            return max(0, min(255, int(current) + int(float(text))))
        return max(0, min(255, int(float(text))))
    except ValueError:
        return default


def _split_targets(targets):
    """Split a target list into (group names, fixture id strings).

    Targets are group names (strings) and, since the Stage tab can pick
    fixtures directly, bare fixture IDs (ints). A group name is always a
    string, so the two never collide. Anything else is ignored.
    """
    names, ids = [], []
    for t in targets or []:
        if isinstance(t, bool):
            continue
        if isinstance(t, int):
            ids.append(str(t))
        elif isinstance(t, str):
            names.append(t)
    return names, ids


def _group_fixture_ids(target_groups):
    if not target_groups:
        return None
    names, ids = _split_targets(target_groups)
    fixture_ids = set(ids)
    if not names:
        return fixture_ids
    # The active workspace's groups (_groups_file), as everything else reads them.
    groups_dict = _load_groups()
    for group_name in names:
        group = groups_dict.get(group_name)
        if group:
            fixture_ids.update(str(fid) for fid in group.get("fixtures", []))
    return fixture_ids


def _filter_scene_xml_fixtures(scene_xml: str, keep_ids) -> str:
    """Drop every FixtureVal whose fixture isn't in *keep_ids*.

    Used to aim a whole-rig generated scene at a hand-picked set of fixtures
    (the Stage selection), which the group-based generators can't express.
    """
    root = _scene_root_from_xml(scene_xml)
    keep = {str(i) for i in keep_ids}
    for parent in list(root.iter()):
        for child in list(parent):
            if str(child.tag).rsplit("}", 1)[-1] == "FixtureVal" and str(child.get("ID")) not in keep:
                parent.remove(child)
    return ET.tostring(root, encoding="unicode")


def _command_targets(data: dict):
    """Targets for /api/command and /api/action: group names plus fixture IDs.

    ``groups`` is a list of group names; ``fixtures`` (optional) is a list of
    fixture IDs picked on the Stage tab. Returns None for the whole rig.
    """
    targets = [g for g in (data.get("groups") or []) if isinstance(g, str)]
    for fid in data.get("fixtures") or []:
        try:
            targets.append(int(fid))
        except (TypeError, ValueError):
            continue
    return targets or None


def _target_fixtures(target_groups=None):
    fixtures = get_workspace_fixtures()
    fixture_ids = _group_fixture_ids(target_groups)
    if fixture_ids is None:
        return fixtures
    return [fixture for fixture in fixtures if str(fixture["id"]) in fixture_ids]


def _brightness_updates(value, fixtures, current) -> list:
    """(channel, level) pairs for adjust_brightness. Pure: *current* is the
    level of each channel now (absolute or relative "+50" values use it)."""
    updates = []
    for fixture in fixtures:
        roles = _fixture_roles(fixture)
        for offset in roles.get("brightness", []):
            absolute = _absolute_channel(fixture, offset)
            updates.append((absolute, _parse_level(value, current.get(absolute), default=200)))
    return updates


def apply_brightness_live(value, target_groups=None):
    fixtures = _target_fixtures(target_groups)
    current = get_current_channel_values()
    updates = _brightness_updates(value, fixtures, current)
    success = set_channel_values(updates)
    if success and target_groups is None and updates:
        # Un-grouped brightness change = "master" — notify OSC/SSE clients
        # so live feedback works regardless of which source drove the change.
        _emit("master_changed", {"value": updates[0][1]})
    return {
        "success": success,
        "output": f"Applied brightness to {len(updates)} channels live via WebSocket",
        "error": "" if success else "Failed to apply brightness via WebSocket",
    }


COLOR_PRESETS = {
    "red":     {"red": 255, "green": 0,   "blue": 0,   "amber": 0,   "warm": 0,   "cool": 0},
    "green":   {"red": 0,   "green": 255, "blue": 0,   "amber": 0,   "warm": 0,   "cool": 0},
    "blue":    {"red": 0,   "green": 0,   "blue": 255, "amber": 0,   "warm": 0,   "cool": 0},
    "purple":  {"red": 200, "green": 0,   "blue": 255, "amber": 0,   "warm": 0,   "cool": 80},
    "magenta": {"red": 255, "green": 0,   "blue": 255, "amber": 0,   "warm": 0,   "cool": 0},
    "cyan":    {"red": 0,   "green": 255, "blue": 255, "amber": 0,   "warm": 0,   "cool": 200},
    # Pro W has no white channel — it produces white via warm+cool together
    "white":   {"red": 220, "green": 220, "blue": 220, "white": 200, "amber": 0,   "warm": 200, "cool": 200},
    "cool":    {"red": 180, "green": 220, "blue": 255, "white": 180, "amber": 0,   "warm": 0,   "cool": 255},
    "warm":    {"red": 255, "green": 170, "blue": 80,  "white": 80,  "amber": 180, "warm": 255, "cool": 0},
    "amber":   {"red": 255, "green": 120, "blue": 0,   "amber": 255, "warm": 120, "cool": 0},
}


def _color_updates(color, intensity, fixtures, current) -> tuple[str, list]:
    """(colour name, (channel, level) pairs) for adjust_color. Pure: the
    live action and the virtual preview both use it."""
    color_key = str(color or "white").strip().lower()
    preset = COLOR_PRESETS.get(color_key, COLOR_PRESETS["white"])
    relative = str(intensity or "").strip().startswith(("+", "-"))
    updates = []

    # Roles whose values we set explicitly from the color preset
    color_roles = {"red", "green", "blue", "white", "warm", "cool", "amber",
                   "uv", "cyan", "magenta", "yellow", "indigo", "lime"}
    # Roles we leave alone: dimmer (set explicitly above), pan/tilt (motion)
    keep_alone_roles = {"dimmer", "pan", "tilt"}

    for fixture in fixtures:
        roles = _fixture_roles(fixture)
        if "dimmer" in roles and not relative:
            updates.append((_absolute_channel(fixture, roles["dimmer"]), _parse_level(intensity, default=220)))

        for role, base in preset.items():
            if role not in roles:
                continue
            absolute = _absolute_channel(fixture, roles[role])
            if relative:
                value = _parse_level(intensity, current.get(absolute), default=current.get(absolute, 0))
            else:
                scale = _parse_level(intensity, default=255) / 255
                value = round(base * scale)
            updates.append((absolute, value))

        # Zero non-color, non-dimmer, non-motion control channels on absolute
        # color sets so leftover macro/strobe/program/speed values don't bleed
        # through from previously applied scenes.
        if not relative:
            color_offsets = {
                roles[r] for r in color_roles
                if r in roles and isinstance(roles[r], int)
            }
            keep_offsets = {
                roles[r] for r in keep_alone_roles
                if r in roles and isinstance(roles[r], int)
            }
            channel_count = int(fixture.get("channels", 0))
            for offset in range(channel_count):
                if offset in color_offsets or offset in keep_offsets:
                    continue
                updates.append((_absolute_channel(fixture, offset), 0))
    return color_key, updates


def apply_color_live(color, intensity=None, target_groups=None):
    fixtures = _target_fixtures(target_groups)
    current = get_current_channel_values()
    color_key, updates = _color_updates(color, intensity, fixtures, current)
    success = set_channel_values(updates)
    return {
        "success": success,
        "output": f"Applied {color_key} to {len(updates)} channels live via WebSocket",
        "error": "" if success else f"Failed to apply {color_key} via WebSocket",
    }


# ----------------------------------------------------------------------------
# Color temperature — Kelvin-based white balance (issue #6)
# ----------------------------------------------------------------------------
#
# Per-fixture-type strategy:
#
#   • Warm + cool (+ optional amber) — WWA/tungsten fixtures like the
#     SlimPAR Pro W. Linear mix between warm and cool channels by Kelvin
#     position. Below 2700K we blend toward amber for candle-warmth.
#
#   • RGB / RGBA / RGBW — drive the RGB channels with Tanner Helland's
#     CCT-to-RGB approximation. RGBW additionally pushes the white
#     channel at full so cooler colors look clean rather than blue.
#
#   • White-only or dimmer-only — set the channel at intensity. Includes a
#     per-fixture note in the response since CCT can't actually be expressed.
#
# Kelvin is clamped to 1800–10000 (candle → overcast sky).


def _cct_to_rgb(kelvin: float) -> tuple[int, int, int]:
    """Approximate the color of a black-body radiator at the given Kelvin
    temperature as 8-bit RGB. Uses Tanner Helland's algorithm — widely-cited,
    accurate enough for stage lighting (where the eye + fixture optics smear
    away any precision past ~50K anyway).

    Reference: https://tannerhelland.com/2012/09/18/convert-temperature-rgb-algorithm-code.html
    """
    temp = max(1000.0, min(40000.0, float(kelvin))) / 100.0

    # Red
    if temp <= 66:
        r = 255.0
    else:
        r = temp - 60.0
        r = 329.698727446 * (r ** -0.1332047592)

    # Green
    if temp <= 66:
        g = 99.4708025861 * math.log(temp) - 161.1195681661
    else:
        g = temp - 60.0
        g = 288.1221695283 * (g ** -0.0755148492)

    # Blue
    if temp >= 66:
        b = 255.0
    elif temp <= 19:
        b = 0.0
    else:
        b = temp - 10.0
        b = 138.5177312231 * math.log(b) - 305.0447927307

    def clamp(v: float) -> int:
        return max(0, min(255, round(v)))

    return clamp(r), clamp(g), clamp(b)


# Kelvin anchors for the warm + cool channel mix on WWA fixtures.
# 2700K is conventional tungsten (pure warm); 6500K is daylight (pure cool).
_WWA_WARM_K = 2700
_WWA_COOL_K = 6500
# Below this we start blending the warm channel toward amber for very-warm
# (candle / firelight) territory.
_AMBER_THRESHOLD_K = 2700
# Below this we are fully amber, no warm.
_AMBER_FLOOR_K = 1800


def _wwa_mix(kelvin: float) -> dict[str, float]:
    """Return {role: 0..1} mix for a fixture's warm/cool/amber channels.

    Outside the warm/cool range we clamp to the nearest anchor. Below 2700K
    we additionally taper warm→amber so candle-warm Kelvin (~1900K) reads
    correctly on fixtures that have an amber channel.
    """
    k = float(kelvin)
    # Warm/cool linear mix in the canonical range
    span = _WWA_COOL_K - _WWA_WARM_K
    cool_amount = max(0.0, min(1.0, (k - _WWA_WARM_K) / span))
    warm_amount = max(0.0, min(1.0, (_WWA_COOL_K - k) / span))

    # Amber blend below 2700K
    if k < _AMBER_THRESHOLD_K:
        amber_span = _AMBER_THRESHOLD_K - _AMBER_FLOOR_K
        amber_amount = max(0.0, min(1.0, (_AMBER_THRESHOLD_K - k) / amber_span))
        # Shift some warm to amber proportionally
        warm_amount *= (1.0 - amber_amount)
    else:
        amber_amount = 0.0

    return {"warm": warm_amount, "cool": cool_amount, "amber": amber_amount}


def _fixture_values_to_rgb(channels: list) -> tuple[int, int, int] | None:
    """Map a fixture's channel breakdown to a display RGB triple (0–255 each).

    Uses the same CCT/WWA math as DMX output.  Returns None when no usable
    color role is found so the caller can substitute a neutral fallback.

    The Console mirrors this in the browser (``liveRgb`` in
    static/js/console_view.js); tests/fixtures/live_colour_cases.json holds
    the cases both must agree on, so change them together.
    """
    roles: dict[str, int] = {}
    for ch in channels:
        role = ch.get("role")
        if role:
            # Keep the highest value when the same role appears on multiple channels.
            roles[role] = max(roles.get(role, 0), ch["value"])

    def _s(v: int) -> float:
        return v / 255.0

    dim = _s(roles["dimmer"]) if "dimmer" in roles else 1.0

    has_rgb = any(r in roles for r in ("red", "green", "blue", "uv"))
    has_wwa = any(r in roles for r in ("warm", "cool"))

    if has_rgb:
        r = roles.get("red", 0)
        g = roles.get("green", 0)
        b = roles.get("blue", 0)
        w = roles.get("white", 0)
        r = min(255, r + w)
        g = min(255, g + w)
        b = min(255, b + w)
        # Amber approximated as orange-yellow (255, 191, 0)
        a = roles.get("amber", 0)
        r = min(255, r + a)
        g = min(255, g + round(a * 191 / 255))
        # UV approximated as the deep violet it shows as (110, 0, 200)
        uv = roles.get("uv", 0)
        r = min(255, r + round(uv * 110 / 255))
        b = min(255, b + round(uv * 200 / 255))
        return (round(r * dim), round(g * dim), round(b * dim))

    if has_wwa:
        warm = _s(roles.get("warm", 0))
        cool = _s(roles.get("cool", 0))
        amber = _s(roles.get("amber", 0))
        total = warm + cool + amber
        if total == 0:
            return None
        # Weighted Kelvin from warm/cool balance
        warm_cool_sum = warm + cool
        warm_frac = warm / warm_cool_sum if warm_cool_sum > 0 else 1.0
        kelvin = _WWA_WARM_K + (1.0 - warm_frac) * (_WWA_COOL_K - _WWA_WARM_K)
        base_r, base_g, base_b = _cct_to_rgb(kelvin)
        # Fold amber into the CCT result
        base_r = min(255, base_r + round(amber * 255))
        base_g = min(255, base_g + round(amber * 191))
        scale = min(1.0, total) * dim
        return (round(base_r * scale), round(base_g * scale), round(base_b * scale))

    if "dimmer" in roles:
        # Dimmer-only fixture: render as neutral white scaled by level
        v = round(255 * dim)
        return (v, v, v)

    return None


def apply_color_temperature_live(kelvin, intensity=None, target_groups=None):
    """Set the targeted fixtures to a Kelvin white balance.

    Args:
        kelvin: target color temperature in Kelvin. Numbers or numeric strings.
                Clamped to [1800, 10000].
        intensity: optional 0–255, percentage, or relative (+/-) — same shape
                   accepted by apply_color_live. Defaults to full (255).
        target_groups: optional list of group names. Omit for the entire rig.

    Per-fixture strategy is chosen automatically based on which color roles
    the .qxf parser exposes for that fixture.
    """
    try:
        k = float(kelvin)
    except (TypeError, ValueError):
        return {
            "success": False,
            "output": "",
            "error": f"Invalid kelvin value: {kelvin!r}",
        }
    k = max(1800.0, min(10000.0, k))
    fixtures = _target_fixtures(target_groups)
    updates, per_fixture_notes, rgb = _cct_updates(k, intensity, fixtures)
    success = set_channel_values(updates)
    return {
        "success": success,
        "output": f"Applied {k:.0f}K to {len(per_fixture_notes)} fixture(s) ({len(updates)} channels)",
        "error": "" if success else f"Failed to apply {k:.0f}K via WebSocket",
        "kelvin": k,
        "rgb": list(rgb),
        "fixtures": per_fixture_notes,
    }


def _cct_updates(k: float, intensity, fixtures) -> tuple[list, list, tuple]:
    """(updates, per-fixture notes, display rgb) for a Kelvin white on
    *fixtures*. Pure: the live action and the virtual preview share it.
    *k* is already clamped to 1800–10000."""
    intensity_scale = _parse_level(intensity, default=255) / 255 if intensity is not None else 1.0
    intensity_scale = max(0.0, min(1.0, intensity_scale))
    master_intensity = round(255 * intensity_scale)

    updates = []
    per_fixture_notes = []

    # Pre-compute the RGB tint once — same for every fixture, only mix-in
    # differs per fixture type.
    rgb = _cct_to_rgb(k)

    # Roles we explicitly set vs. roles we leave untouched
    color_roles = {"red", "green", "blue", "white", "warm", "cool", "amber",
                   "uv", "cyan", "magenta", "yellow", "indigo", "lime"}
    keep_alone_roles = {"dimmer", "pan", "tilt"}

    for fixture in fixtures:
        roles = _fixture_roles(fixture)
        has_warm = "warm" in roles
        has_cool = "cool" in roles
        has_rgb = all(r in roles for r in ("red", "green", "blue"))
        has_white = "white" in roles
        has_amber = "amber" in roles

        if has_warm and has_cool:
            # Strategy A — WWA / tungsten fixture
            mix = _wwa_mix(k)
            for role in ("warm", "cool", "amber"):
                if role not in roles:
                    continue
                value = round(255 * mix[role] * intensity_scale)
                updates.append((_absolute_channel(fixture, roles[role]), value))
            per_fixture_notes.append({
                "id": fixture["id"],
                "name": fixture.get("name", ""),
                "strategy": "wwa",
                "applied": {role: round(255 * mix[role] * intensity_scale)
                            for role in ("warm", "cool", "amber") if role in roles},
            })
        elif has_rgb:
            # Strategy B — RGB / RGBA / RGBW fixture, Tanner Helland tint
            r_val = round(rgb[0] * intensity_scale)
            g_val = round(rgb[1] * intensity_scale)
            b_val = round(rgb[2] * intensity_scale)
            updates.append((_absolute_channel(fixture, roles["red"]), r_val))
            updates.append((_absolute_channel(fixture, roles["green"]), g_val))
            updates.append((_absolute_channel(fixture, roles["blue"]), b_val))

            applied = {"red": r_val, "green": g_val, "blue": b_val}

            # RGBW — push the white channel at full intensity so cool whites
            # don't read as blue. Skip if no white channel.
            if has_white:
                w_val = master_intensity
                updates.append((_absolute_channel(fixture, roles["white"]), w_val))
                applied["white"] = w_val

            # RGBA — use amber to reinforce warmth below ~3500K
            if has_amber and not has_white:
                # Map 1800K..3500K → amber 255..0
                amber_amount = max(0.0, min(1.0, (3500 - k) / (3500 - 1800)))
                a_val = round(255 * amber_amount * intensity_scale)
                updates.append((_absolute_channel(fixture, roles["amber"]), a_val))
                applied["amber"] = a_val

            per_fixture_notes.append({
                "id": fixture["id"],
                "name": fixture.get("name", ""),
                "strategy": "rgbw" if has_white else ("rgba" if has_amber else "rgb"),
                "applied": applied,
            })
        elif has_white:
            # Strategy C — white-only fixture, can't express CCT, just set intensity
            updates.append((_absolute_channel(fixture, roles["white"]), master_intensity))
            per_fixture_notes.append({
                "id": fixture["id"],
                "name": fixture.get("name", ""),
                "strategy": "white_only",
                "note": "Fixture has no warm/cool or RGB channels; CCT can't be expressed. Set white at intensity.",
                "applied": {"white": master_intensity},
            })
        elif "brightness" in roles or "dimmer" in roles:
            # Strategy D — dimmer-only fixture, even less than white
            offsets = roles.get("brightness", [roles["dimmer"]] if "dimmer" in roles else [])
            for offset in offsets:
                updates.append((_absolute_channel(fixture, offset), master_intensity))
            per_fixture_notes.append({
                "id": fixture["id"],
                "name": fixture.get("name", ""),
                "strategy": "dimmer_only",
                "note": "Fixture has no color channels; CCT can't be expressed. Set dimmer at intensity.",
                "applied": {"dimmer": master_intensity},
            })
        else:
            per_fixture_notes.append({
                "id": fixture["id"],
                "name": fixture.get("name", ""),
                "strategy": "skip",
                "note": "No usable color or brightness channel found.",
            })
            continue

        # Drive the dimmer channel up so the colored channels are actually visible
        if "dimmer" in roles and isinstance(roles["dimmer"], int):
            updates.append((_absolute_channel(fixture, roles["dimmer"]), master_intensity))

        # Zero out non-color, non-motion channels (same pattern as
        # apply_color_live) so macro/strobe/program state doesn't bleed in.
        color_offsets = {
            roles[r] for r in color_roles
            if r in roles and isinstance(roles[r], int)
        }
        keep_offsets = {
            roles[r] for r in keep_alone_roles
            if r in roles and isinstance(roles[r], int)
        }
        channel_count = int(fixture.get("channels", 0))
        for offset in range(channel_count):
            if offset in color_offsets or offset in keep_offsets:
                continue
            updates.append((_absolute_channel(fixture, offset), 0))
    return updates, per_fixture_notes, rgb


# ----------------------------------------------------------------------------
# Palette — assign different colors/CCTs to different groups in one call
# (issue #7)
# ----------------------------------------------------------------------------
#
# This is the "set the room" primitive — three-point lighting in one move.
# Functionally it's a dispatcher over apply_color_live / apply_color_temperature_live
# per group, but the ergonomics are different: agents (and humans) tend to
# think "here's my palette" as a unit, not as a sequence of independent
# color calls.
#
# Each assignment value is normalized to either {color, intensity} or
# {kelvin, intensity}. The accepted shapes are documented on the MCP tool.


def _normalize_palette_value(value):
    """Coerce a palette assignment value into a routing dict.

    Returns a dict with one of these shapes:
        {"kelvin": float, "intensity": ...}    → routed to color_temperature
        {"color":  str,   "intensity": ...}    → routed to adjust_color
        {"error":  str}                        → unparseable

    Accepted input shapes:
        "warm"                                  → color preset
        3200, 3200.0                            → Kelvin number
        "3200"                                  → Kelvin (numeric string)
        "5600K"                                 → Kelvin (with K suffix)
        {"color": "warm", "intensity": "70%"}   → explicit color
        {"kelvin": 3200, "intensity": "50%"}    → explicit Kelvin
        {"k": 3200}                             → Kelvin (short key)
    """
    if isinstance(value, dict):
        intensity = value.get("intensity")
        kelvin = value.get("kelvin") or value.get("k")
        color = value.get("color")
        if kelvin is not None:
            try:
                return {"kelvin": float(kelvin), "intensity": intensity}
            except (TypeError, ValueError):
                return {"error": f"Invalid kelvin in palette dict: {kelvin!r}"}
        if color is not None:
            return {"color": str(color), "intensity": intensity}
        return {"error": "palette dict requires 'kelvin' or 'color'"}

    if isinstance(value, bool):
        # Bool is technically a number in Python — explicitly reject
        return {"error": f"Invalid palette value: {value!r}"}

    if isinstance(value, (int, float)):
        return {"kelvin": float(value), "intensity": None}

    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return {"error": "Empty palette value"}
        # Try Kelvin number with optional K suffix
        kelvin_candidate = stripped.rstrip("Kk").strip() if stripped[-1] in "Kk" else stripped
        try:
            k_val = float(kelvin_candidate)
            # Only treat as Kelvin if it's in a plausible range — otherwise
            # it's likely an intensity-as-string or a malformed color name
            if 1000 <= k_val <= 40000:
                return {"kelvin": k_val, "intensity": None}
        except ValueError:
            pass
        # Otherwise interpret as a color preset name
        return {"color": stripped, "intensity": None}

    return {"error": f"Unsupported palette value type: {type(value).__name__}"}


def apply_palette_live(assignments):
    """Apply a palette: assign different colors/CCTs to different groups in
    one round trip.

    Note: unlike most other actions, palette does NOT accept a
    `target_groups` argument — the assignments dict's keys ARE the targets.
    Group names not present in the assignments are left untouched.

    Args:
        assignments: dict mapping group_name → value. See
                     `_normalize_palette_value` for the accepted value shapes.
    """
    if not isinstance(assignments, dict) or not assignments:
        return {
            "success": False,
            "output": "",
            "error": "assignments must be a non-empty object mapping group → value",
        }

    per_group = {}
    overall_success = True

    for group_name, raw_value in assignments.items():
        routing = _normalize_palette_value(raw_value)
        if "error" in routing:
            per_group[group_name] = {
                "success": False,
                "error": routing["error"],
                "value": raw_value,
            }
            overall_success = False
            continue

        try:
            if "kelvin" in routing:
                result = apply_color_temperature_live(
                    routing["kelvin"],
                    routing.get("intensity"),
                    target_groups=[group_name],
                )
                per_group[group_name] = {
                    "success": bool(result.get("success")),
                    "strategy": "color_temperature",
                    "kelvin": routing["kelvin"],
                    "intensity": routing.get("intensity"),
                    "fixtures_touched": len(result.get("fixtures", [])),
                    "output": result.get("output", ""),
                    "error": result.get("error", "") if not result.get("success") else "",
                }
            else:
                result = apply_color_live(
                    routing["color"],
                    routing.get("intensity"),
                    target_groups=[group_name],
                )
                per_group[group_name] = {
                    "success": bool(result.get("success")),
                    "strategy": "color_preset",
                    "color": routing["color"],
                    "intensity": routing.get("intensity"),
                    "output": result.get("output", ""),
                    "error": result.get("error", "") if not result.get("success") else "",
                }
            if not per_group[group_name]["success"]:
                overall_success = False
        except Exception as e:
            per_group[group_name] = {
                "success": False,
                "error": f"{type(e).__name__}: {e}",
            }
            overall_success = False

    successful = sum(1 for r in per_group.values() if r.get("success"))
    return {
        "success": overall_success,
        "applied_to": len(assignments),
        "successful": successful,
        "groups": per_group,
        "output": f"Palette applied · {successful}/{len(assignments)} groups",
        "error": "" if overall_success else "One or more group assignments failed — see per-group results",
    }


# ----------------------------------------------------------------------------
# Strobe — first-class abstraction over the per-fixture strobe channel
# (issue #5)
# ----------------------------------------------------------------------------
#
# QLC+ fixtures with a dedicated strobe channel almost universally follow
# the convention:
#
#     DMX 0–9    : rest (no strobe)
#     DMX 10–255 : slow → fast strobe
#
# We can't statically know the exact rate-to-DMX mapping for every fixture
# (it varies — some go to 20Hz, some 25Hz, some have non-linear ramps), so
# v1 uses a linear approximation: rate 0 → DMX 0 (rest), rate 20Hz → DMX 255
# (typically the fastest the fixture can do). Most stage fixtures look right
# at this mapping. Future work: parse <Capability> ranges from the .qxf to
# get per-fixture-accurate Hz mappings.


# Fixtures that hit pure-pulse at this Hz get full DMX (255).
_STROBE_MAX_HZ = 20.0
# DMX value where the strobe channel transitions out of "rest" zone.
_STROBE_DMX_REST_FLOOR = 10
_STROBE_DMX_MAX = 255


def _strobe_dmx_value(rate) -> int:
    """Map a rate input to a DMX channel value.

    Accepts:
        "off" / "0" / 0 / 0.0 / None  → 0  (rest)
        positive number (Hz)          → 10..255 linearly (clamped to 0..20 Hz)
    """
    if rate is None:
        return 0
    if isinstance(rate, str):
        normalized = rate.strip().lower()
        if normalized in ("off", "stop", "rest", "none", "0", "0hz"):
            return 0
        # Strip a trailing "hz" if present
        if normalized.endswith("hz"):
            normalized = normalized[:-2].strip()
        try:
            rate_val = float(normalized)
        except ValueError:
            return 0
    else:
        try:
            rate_val = float(rate)
        except (TypeError, ValueError):
            return 0

    if rate_val <= 0:
        return 0
    clamped = min(_STROBE_MAX_HZ, rate_val)
    span = _STROBE_DMX_MAX - _STROBE_DMX_REST_FLOOR
    return int(round(_STROBE_DMX_REST_FLOOR + (clamped / _STROBE_MAX_HZ) * span))


def _strobe_updates(rate, intensity, fixtures) -> tuple[int, list, list]:
    """(strobe DMX value, updates, per-fixture report) for a strobe on
    *fixtures*. Pure: the live action and the virtual preview share it."""
    dmx_value = _strobe_dmx_value(rate)
    rest = (dmx_value == 0)
    updates = []
    per_fixture = []
    for fixture in fixtures:
        roles = _fixture_roles(fixture)
        strobe_offset = roles.get("strobe")

        if not isinstance(strobe_offset, int):
            # No strobe channel: flash its brightness channels instead
            # (_strobe_flash_levels / the flash runner), so a strobe hits
            # every light, not only the ones with a strobe channel.
            if _strobe_flash_offsets(roles):
                per_fixture.append({
                    "id": fixture["id"],
                    "name": fixture.get("name", ""),
                    "status": "flash",
                    "applied": {"flash": "off" if rest else "dimmer"},
                })
            else:
                per_fixture.append({
                    "id": fixture["id"],
                    "name": fixture.get("name", ""),
                    "status": "skipped",
                    "reason": "no strobe channel and no dimmer or colour channels to flash",
                })
            continue

        strobe_abs = _absolute_channel(fixture, strobe_offset)
        updates.append((strobe_abs, dmx_value))

        applied = {"strobe": dmx_value}

        # Drive dimmer to make the strobe visible (only if caller specified
        # an intensity and we're not resting)
        if intensity is not None and not rest:
            parsed_intensity = _parse_level(intensity, default=255)
            if "dimmer" in roles and isinstance(roles["dimmer"], int):
                dim_abs = _absolute_channel(fixture, roles["dimmer"])
                updates.append((dim_abs, parsed_intensity))
                applied["dimmer"] = parsed_intensity
            elif "brightness" in roles and roles["brightness"]:
                for offset in roles["brightness"]:
                    abs_ch = _absolute_channel(fixture, offset)
                    updates.append((abs_ch, parsed_intensity))
                applied[f"brightness({len(roles['brightness'])} channels)"] = parsed_intensity

        per_fixture.append({
            "id": fixture["id"],
            "name": fixture.get("name", ""),
            "status": "applied",
            "applied": applied,
        })
    return dmx_value, updates, per_fixture


# Fixtures with no strobe channel strobe by flashing their brightness
# channels (the dimmer, else the colour channels of a plain RGB par) between
# the look and 0 at the rate, on the QLC+ loop, until a strobe "off". One
# flash strobe runs at a time: a new one takes over (channels it no longer
# targets go back to the look) and "off" stops it whatever it targets.
_FLASH_STROBE_MAX_HZ = 15.0   # half-periods ≥ 33 ms: about what DMX over the WebSocket keeps up with
# {"gen", "hz", "levels": {abs channel: level when "on"}}. Swapped whole,
# never resized in place: the QLC+ loop thread reads it (#169).
_flash_strobe = {"gen": 0, "hz": 0.0, "levels": {}}


def _strobe_flash_offsets(roles) -> list:
    """The channels a flash strobe toggles: the dimmer, else the
    brightness-tracking channels (R, G, B of a 3-channel par)."""
    if isinstance(roles.get("dimmer"), int):
        return [roles["dimmer"]]
    return [o for o in roles.get("brightness") or [] if isinstance(o, int)]


def _strobe_flash_hz(rate) -> float:
    """Flash rate for *rate* (the strobe action's), clamped to what a
    brightness flash can show; 0 means off."""
    dmx = _strobe_dmx_value(rate)
    return 0.0 if dmx == 0 else min(_FLASH_STROBE_MAX_HZ, max(0.5, _strobe_hz(dmx)))


def _strobe_flash_levels(fixtures, current, intensity=None, keep=None) -> dict:
    """{abs channel: "on" level} for the fixtures with no strobe channel.
    "On" is the look now (*current*), or *intensity* when given; channels
    already flashing keep their level from *keep* (they may be dark mid-flash)."""
    level = _parse_level(intensity, default=255) if intensity is not None else None
    keep = keep or {}
    out = {}
    for fixture in fixtures:
        roles = _fixture_roles(fixture)
        if isinstance(roles.get("strobe"), int):
            continue
        for offset in _strobe_flash_offsets(roles):
            ch = _absolute_channel(fixture, offset)
            if level is not None:
                out[ch] = level
            elif ch in keep:
                out[ch] = keep[ch]
            else:
                out[ch] = max(0, min(255, int(current.get(ch, 0) or 0)))
    return out


def _strobe_flash_lit(elapsed_s: float, hz: float) -> bool:
    """Whether a flash strobe at *hz* is lit *elapsed_s* after it started:
    dark for the first half-period (so a hit shows at once), then lit."""
    if hz <= 0:
        return True
    return int(max(0.0, elapsed_s) * hz * 2) % 2 == 1


def _strobe_flash_next_s(elapsed_s: float, hz: float) -> float:
    """Seconds from *elapsed_s* to the flash's next on/off edge."""
    half = 1.0 / (2 * hz)
    return half - (max(0.0, elapsed_s) % half) or half


async def _send_if_flash_current(commands, gen) -> bool:
    """Send a flash frame unless the strobe was stopped or replaced. The
    check sits inside the WebSocket lock, so a stop's restore (queued on the
    loop after it bumps gen) always lands after the last frame."""
    if MOCK_DMX:
        if _flash_strobe["gen"] != gen:
            return False
        _mock_dmx.apply_commands(_flash.filter_commands(commands))
        return True
    ws = await _ensure_qlc_ws()
    async with _qlc_ws_lock:
        if _flash_strobe["gen"] != gen:
            return False
        for command in _flash.filter_commands(commands):
            await ws.send(command)
    return True


async def _run_flash_strobe_async(gen) -> None:
    """Flash the strobe's channels until its gen changes. Loop-thread code:
    plain reads of _flash_strobe, no locks or logging (eventlet)."""
    t0 = time.monotonic()
    lit = None
    try:
        while _flash_strobe["gen"] == gen:
            hz = _flash_strobe["hz"]
            elapsed = time.monotonic() - t0
            now_lit = _strobe_flash_lit(elapsed, hz)
            if now_lit != lit:
                levels = _flash_strobe["levels"]
                frame = [(ch, v if now_lit else 0) for ch, v in sorted(levels.items())]
                if not await _send_if_flash_current(_channel_commands(frame), gen):
                    return
                lit = now_lit
            await asyncio.sleep(_strobe_flash_next_s(time.monotonic() - t0, hz))
    except asyncio.CancelledError:
        raise
    except Exception:
        return


def _flash_strobe_start(fixtures, rate, intensity=None) -> dict:
    """Start (or take over) the flash strobe on *fixtures*' brightness
    channels. Returns the new levels."""
    global _flash_strobe
    hz = _strobe_flash_hz(rate)
    old = _flash_strobe
    needed = [_absolute_channel(f, o) for f in fixtures
              if not isinstance(_fixture_roles(f).get("strobe"), int)
              for o in _strobe_flash_offsets(_fixture_roles(f))]
    if hz <= 0 or not needed:
        _flash_strobe_stop()
        return {}
    current = get_current_channel_values(max(needed)) if intensity is None else {}
    levels = _strobe_flash_levels(fixtures, current, intensity, keep=old["levels"])
    gen = old["gen"] + 1
    _flash_strobe = {"gen": gen, "hz": hz, "levels": levels}
    dropped = [(ch, v) for ch, v in old["levels"].items() if ch not in levels]
    if dropped:
        set_channel_values(dropped)
    _qlc_submit(_run_flash_strobe_async(gen))
    return levels


def _flash_strobe_stop(*, restore: bool = True) -> int:
    """Stop the flash strobe; its channels go back to the look unless
    *restore* is False (a blackout). Returns how many channels it had."""
    global _flash_strobe
    old = _flash_strobe
    _flash_strobe = {"gen": old["gen"] + 1, "hz": 0.0, "levels": {}}
    if restore and old["levels"]:
        set_channel_values(sorted(old["levels"].items()))
    return len(old["levels"])


def _note_flash_strobe_base(channel_values) -> None:
    """Hub-side writes to a flashing channel (a scene, a colour) change the
    level it flashes back to. Values only: the dict never changes size."""
    levels = _flash_strobe["levels"]
    if not levels:
        return
    for ch, val in channel_values:
        try:
            ch = int(ch)
        except (TypeError, ValueError):
            continue
        if ch in levels:
            levels[ch] = max(0, min(255, int(val)))


# ----------------------------------------------------------------------------
# Momentary flash: hold a group (or a palette) until released (flash_layer.py)
# ----------------------------------------------------------------------------
#
# Every channel write passes through _flash on the QLC+ loop thread
# (_qlc_send_commands), and press and release run there too, so the layer is
# only ever touched on that one thread and needs no lock. The hub asks
# through _qlc_run and gets back plain data.

_flash = flash_layer.FlashLayer()
FLASH_OWNER_API = "api"
FLASH_OWNER_OSC = "osc"
FLASH_OWNER_MIDI = "midi"


def _flash_intensity_channels(fixtures) -> list:
    """The channels a flash raises on *fixtures*: each one's dimmer, else its
    brightness channels (the R, G and B of a plain RGB par)."""
    out = []
    for f in fixtures:
        out.extend(_absolute_channel(f, o) for o in _strobe_flash_offsets(_fixture_roles(f)))
    return out


def _flash_plan(body) -> tuple[dict, set, str | None]:
    """({channel: level}, LTP channels, error) for a flash request.

    {"group": "Front"} or {"groups": [...]} or {"fixtures": [ids]}: their
    intensity channels at "level" (default full, HTP). {"palette": ref}: the
    palette's own levels (LTP, so a colour replaces the look's).
    {"solo": true}: every other fixture's intensity is held at 0 as well."""
    body = body if isinstance(body, dict) else {}
    if body.get("palette") not in (None, ""):
        found, _missing = _resolve_palettes([body["palette"]])
        if not found:
            return {}, set(), f"No palette {body['palette']!r}"
        levels = {}
        for ch, v in (found[0].get("values") or {}).items():
            try:
                levels[int(ch)] = max(0, min(255, int(v)))
            except (TypeError, ValueError):
                continue
        if not levels:
            return {}, set(), "That palette sets no channels"
        return levels, set(levels), None
    groups = body.get("groups")
    if groups is None and body.get("group") not in (None, ""):
        groups = [body["group"]]
    if isinstance(groups, str):
        groups = [groups]
    ids = body.get("fixtures")
    if not groups and not ids:
        return {}, set(), "Name a group, fixtures or a palette to flash"
    wanted = set()
    if groups:
        found_ids = _group_fixture_ids([str(g) for g in groups])
        wanted |= {str(i) for i in (found_ids or ())}
    if ids:
        if not isinstance(ids, list):
            return {}, set(), "fixtures must be a list of fixture ids"
        wanted |= {str(i) for i in ids}
    every = get_workspace_fixtures()
    fixtures = [f for f in every if str(f["id"]) in wanted]
    if not fixtures:
        return {}, set(), "No fixtures in that group"
    level = _parse_level(body.get("level"), default=255)
    levels = {ch: level for ch in _flash_intensity_channels(fixtures)}
    if not levels:
        return {}, set(), "Those fixtures have no dimmer or brightness channel"
    ltp = set()
    if body.get("solo") is True:
        for ch in _flash_intensity_channels([f for f in every if str(f["id"]) not in wanted]):
            if ch not in levels:
                levels[ch] = 0
                ltp.add(ch)
    return levels, ltp, None


async def _flash_send_frame(frame: dict) -> None:
    if frame:
        await _qlc_send_raw(_channel_commands(sorted(frame.items())))


async def _flash_press_async(levels, ltp, owner, key):
    unknown = [ch for ch in levels if not _flash.known(ch)]
    current = await _fetch_channel_values(max(unknown)) if unknown else {}
    hold, frame = _flash.press(levels, ltp=ltp, owner=owner, key=key, current=current)
    await _flash_send_frame(frame)
    return hold, frame, _flash.holds()


async def _flash_release_async(hold_id=None, owner=None, key=None, everything=False):
    if everything:
        frame = _flash.release_all()
    elif hold_id is not None:
        frame = _flash.release(hold_id)
    else:
        frame = _flash.release_where(owner=owner, key=key)
    await _flash_send_frame(frame)
    return frame, _flash.holds()


async def _flash_holds_async():
    return _flash.holds()


async def _flash_drop_all_async():
    return _flash.drop_all()


def _flash_after(frame: dict, holds: list) -> None:
    if frame:
        _emit("channel_change", _channel_change_payload(_channel_commands(sorted(frame.items()))))
    _emit("flash_state", {"holds": holds, "owners": flash_layer.owner_count(holds)})


def _flash_press(body, *, owner=FLASH_OWNER_API, key=None) -> dict:
    """Press a flash from the hub. Returns {"success", "hold", ...}."""
    levels, ltp, error = _flash_plan(body)
    if error:
        return {"success": False, "error": error}
    if key is None and isinstance(body, dict) and body.get("key") not in (None, ""):
        key = str(body["key"])
    try:
        hold, frame, holds = _qlc_run(_flash_press_async(levels, ltp, owner, key), timeout=5)
    except Exception as e:
        return {"success": False, "error": f"Couldn't reach QLC+: {type(e).__name__}"}
    _flash_after(frame, holds)
    return {"success": True, "hold": hold, "channels": len(levels), "holds": holds}


def _flash_release(*, hold_id=None, owner=None, key=None, everything=False) -> dict:
    try:
        frame, holds = _qlc_run(_flash_release_async(hold_id, owner, key, everything), timeout=5)
    except Exception as e:
        return {"success": False, "error": f"Couldn't reach QLC+: {type(e).__name__}"}
    _flash_after(frame, holds)
    return {"success": True, "released_channels": len(frame), "holds": holds}


def _flash_drop_all() -> None:
    """A blackout: end every flash and restore nothing (it writes 0 itself)."""
    try:
        if _qlc_run(_flash_drop_all_async(), timeout=5):
            _emit("flash_state", {"holds": [], "owners": 0})
    except Exception as e:
        print(f"flash drop error: {type(e).__name__}: {e}")


@app.route("/api/flash", methods=["GET"])
def flash_holds():
    """The flashes held now."""
    try:
        holds = _qlc_run(_flash_holds_async(), timeout=5)
    except Exception as e:
        return jsonify({"success": False, "error": f"Couldn't reach QLC+: {type(e).__name__}"}), 503
    return jsonify({"success": True, "holds": holds})


FLASH_MAX_SECONDS = 60


def _flash_seconds(value) -> tuple[float | None, str | None]:
    """(seconds, error) for a timed flash's "seconds". None or 0 is no timer."""
    if value in (None, "", 0):
        return None, None
    try:
        if isinstance(value, bool):
            raise ValueError
        seconds = float(value)
    except (TypeError, ValueError):
        return None, "seconds must be a number"
    if not math.isfinite(seconds) or seconds < 0 or seconds > FLASH_MAX_SECONDS:
        return None, f"seconds must be between 0 and {FLASH_MAX_SECONDS}"
    return (seconds or None), None


def _flash_later(seconds: float, fn) -> None:
    """Run fn after *seconds* off the request (a green thread under eventlet)."""
    def _run():
        time.sleep(seconds)
        fn()
    threading.Thread(target=_run, daemon=True, name="flash-timer").start()


@app.route("/api/flash", methods=["POST"])
def flash_press():
    """Hold a flash until it's released: {"group": "Front"} (or "groups",
    or "fixtures": [ids]) with optional "level" (default full) and "solo",
    or {"palette": "Red"}. Optional "key": pressing the same key again
    replaces that flash. Optional "seconds" (up to 60) lets go of it by
    itself after that long. Returns the hold id to release."""
    body = request.get_json(silent=True)
    seconds, error = _flash_seconds(body.get("seconds") if isinstance(body, dict) else None)
    if error:
        return jsonify({"success": False, "error": error}), 400
    result = _flash_press(body)
    if result["success"] and seconds:
        hold = result["hold"]
        _flash_later(seconds, lambda: _flash_release(hold_id=hold))
        result["release_in"] = seconds
    status = 200 if result["success"] else (503 if "QLC+" in result.get("error", "") else 400)
    return jsonify(result), status


@app.route("/api/flash/<int:hold_id>/release", methods=["POST"])
def flash_release(hold_id):
    """Let go of one flash: its channels go back to the look underneath."""
    result = _flash_release(hold_id=hold_id)
    return jsonify(result), 200 if result["success"] else 503


@app.route("/api/flash/release", methods=["POST"])
def flash_release_some():
    """Let go of flashes: {"key": "..."} releases the API flashes with that
    key; no body releases every flash, however it was pressed."""
    body = request.get_json(silent=True) or {}
    key = body.get("key") if isinstance(body, dict) else None
    if key not in (None, ""):
        result = _flash_release(owner=FLASH_OWNER_API, key=str(key))
    else:
        result = _flash_release(everything=True)
    return jsonify(result), 200 if result["success"] else 503


# Socket.IO: a page holding a flash (a busking surface) presses and releases
# over its open connection, and every flash it holds is let go if the
# connection drops, so a tablet that loses Wi-Fi can't leave a group stuck.

_flash_sio_owners: set = set()   # connections that have pressed a flash (hub only)


@socketio.on("flash_press")
def _on_socket_flash_press(data):
    data = data if isinstance(data, dict) else {}
    key = data.get("key")
    result = _flash_press(data, owner=f"sio:{request.sid}", key=None if key in (None, "") else str(key))
    if result.get("success"):
        _flash_sio_owners.add(request.sid)
    return result


@socketio.on("flash_release")
def _on_socket_flash_release(data):
    """{"hold": id} or {"key": ...} releases one of this connection's
    flashes; an empty message releases all of them."""
    data = data if isinstance(data, dict) else {}
    owner = f"sio:{request.sid}"
    if data.get("hold") is not None:
        return _flash_release_own(owner, data["hold"])
    key = data.get("key")
    return _flash_release(owner=owner, key=None if key in (None, "") else str(key))


def _flash_release_own(owner, hold_id) -> dict:
    """Release *hold_id* only if *owner* holds it."""
    try:
        hold_id = int(hold_id)
        holds = _qlc_run(_flash_holds_async(), timeout=5)
    except (TypeError, ValueError):
        return {"success": False, "error": "hold must be a flash id"}
    except Exception as e:
        return {"success": False, "error": f"Couldn't reach QLC+: {type(e).__name__}"}
    if not any(h["id"] == hold_id and h["owner"] == owner for h in holds):
        return {"success": False, "error": "Not a flash this connection holds"}
    return _flash_release(hold_id=hold_id)


@socketio.on("latency_ping")
def _on_socket_latency_ping(data=None):
    """Answered at once, for a page to time a round trip over its socket:
    emit {"t": <its own clock>} with an ack; the ack echoes "t" and adds the
    server's time (epoch ms)."""
    t = data.get("t") if isinstance(data, dict) else None
    if isinstance(t, bool) or not isinstance(t, (int, float)):
        t = None
    return {"t": t, "server_ms": int(time.time() * 1000)}


@socketio.on("disconnect")
def _on_socket_disconnect(*_args):
    """Let go of every flash the closed connection was holding."""
    sid = request.sid
    if sid not in _flash_sio_owners:
        return
    _flash_sio_owners.discard(sid)
    try:
        _flash_release(owner=f"sio:{sid}")
    except Exception as e:
        print(f"flash release on disconnect: {type(e).__name__}: {e}")


def apply_strobe_live(rate, intensity=None, target_groups=None):
    """Strobe targeted fixtures at the given rate.

    Args:
        rate: 0–20 Hz, or "off"/"0" to stop. Above 20Hz clamps to 20Hz.
        intensity: Optional brightness level (0-255 / "%" / "+/-") applied
                   to the fixture's dimmer / brightness-tracking channels
                   so the strobe is visible. If None, brightness is left
                   alone (operator wants to strobe at whatever's currently lit).
        target_groups: Optional group names to limit the strobe. Omit to
                       target every fixture in the workspace.

    Fixtures without a dedicated strobe channel flash their dimmer (or
    colour channels) between the look and 0 at the rate instead, until a
    strobe "off" (status "flash" in the response). Only fixtures with
    neither are skipped.
    """
    fixtures = _target_fixtures(target_groups)
    if not fixtures:
        return {
            "success": False,
            "output": "",
            "error": "No fixtures matched the request",
        }

    dmx_value, updates, per_fixture = _strobe_updates(rate, intensity, fixtures)
    rest = (dmx_value == 0)

    skipped = sum(1 for f in per_fixture if f["status"] == "skipped")
    applied_count = sum(1 for f in per_fixture if f["status"] == "applied")
    flash_count = sum(1 for f in per_fixture if f["status"] == "flash")

    if applied_count == 0 and flash_count == 0:
        if rest:
            _flash_strobe_stop()
        return {
            "success": False,
            "output": "",
            "error": "None of the targeted fixtures has a strobe, dimmer or colour channel",
            "fixtures": per_fixture,
        }

    # Reconstruct a human-readable rate string for the response
    if rest:
        rate_label = "off"
    else:
        # Reverse-engineer the rate from the DMX value (after clamping) for
        # display — avoids re-parsing a potentially string `rate`
        span = _STROBE_DMX_MAX - _STROBE_DMX_REST_FLOOR
        approx_hz = ((dmx_value - _STROBE_DMX_REST_FLOOR) / span) * _STROBE_MAX_HZ
        rate_label = f"~{approx_hz:.1f}Hz"

    success = set_channel_values(updates) if updates else True
    if rest:
        _flash_strobe_stop()
    elif flash_count:
        _flash_strobe_start(fixtures, rate, intensity)
        _clear_blackout_flag()
    flashed = f" ({flash_count} by flashing the dimmer)" if flash_count and not rest else ""
    return {
        "success": success,
        "output": (
            f"Strobe {'stopped' if rest else 'at ' + rate_label} "
            f"on {applied_count + flash_count} fixture(s){flashed}, {skipped} skipped"
        ),
        "error": "" if success else "Failed to apply strobe via WebSocket",
        "rate": rate_label,
        "dmx_value": dmx_value,
        "fixtures": per_fixture,
    }


FADE_MAX_S = 600            # longest brightness fade an action may ask for (#167)
_fade_gen = 0               # a full blackout bumps this; running fades stop (#161)


# The brightness fade that is running, if any. Same hand-off as _look_state:
# the hub starts a fade by replacing the dict (one assignment) and the loop
# task stops once the dict isn't its own any more, so a new fade ends the old
# one. A hub write to a channel mid-fade (a scene, a fader, MIDI) adds it to
# "overridden" and the fade leaves that channel alone from then on.
_bright_fade: dict = {"overridden": set(), "fading": False}


def _note_brightness_fade_external_write(channel_values) -> None:
    state = _bright_fade
    if not state.get("fading"):
        return
    for ch, _val in channel_values:
        try:
            state["overridden"].add(int(ch))
        except (TypeError, ValueError):
            continue


def _fade_brightness_frame(channels, target_value, ratio: float, overridden) -> list:
    """(channel, level) pairs for one step of a brightness fade, without the
    channels something else has written since it started. Pure."""
    return [(channel, max(0, min(255, round(start + (target_value - start) * ratio))))
            for channel, start in channels if channel not in overridden]


async def _fade_brightness_async(channels, target_value, seconds, steps, state=None):
    """Run a multi-step fade over the persistent QLC+ WebSocket. Stops early
    when a full blackout bumps _fade_gen (a plain int read: loop-thread safe)
    or a newer fade replaces *state*. Each step goes through
    _qlc_send_commands, so a reconnect part-way doesn't end the fade."""
    gen = _fade_gen
    if state is None:
        state = _bright_fade
    try:
        for step in range(1, steps + 1):
            if _fade_gen != gen or _bright_fade is not state:
                return False
            frame = _fade_brightness_frame(channels, target_value, step / steps, state["overridden"])
            if frame:
                await _qlc_send_commands([f"CH|{channel}|{val}" for channel, val in frame])
            if step < steps and seconds > 0:
                await asyncio.sleep(seconds / steps)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as e:
        print(f"Fade WebSocket error: {e}")
        return False
    finally:
        if _bright_fade is state:
            state["fading"] = False


def fade_brightness_live(target, duration, target_groups=None, *, wait=True):
    """Fade brightness channels to *target* over *duration* seconds. With
    wait=False (a cue list's fade cue) the fade runs on the QLC+ loop and this
    returns at once, so it doesn't hold up the hub for the whole fade (#167)."""
    fixtures = _target_fixtures(target_groups)
    current = get_current_channel_values()
    channels = []
    for fixture in fixtures:
        roles = _fixture_roles(fixture)
        for offset in roles.get("brightness", []):
            absolute = _absolute_channel(fixture, offset)
            channels.append((absolute, current.get(absolute, 0)))

    try:
        seconds = min(FADE_MAX_S, max(0, float(duration)))
    except (TypeError, ValueError):
        seconds = 3
    if seconds != seconds:  # NaN
        seconds = 3
    steps = max(1, min(30, math.ceil(seconds * 10)))
    target_value = _parse_level(target, default=0)
    if _flash_limited([(ch, target_value) for ch, _level in channels]) is None:
        return {"success": False, "output": "", "error": "Stopped by the flash limits"}

    # A new fade takes over from one still running (they'd fight otherwise).
    global _bright_fade
    state = _bright_fade = {"overridden": set(), "fading": True,
                            "channels": frozenset(ch for ch, _level in channels)}

    if not wait:
        _qlc_submit(_fade_brightness_async(channels, target_value, seconds, steps, state))
        return {
            "success": True,
            "output": f"Fading {len(channels)} brightness channels to {target_value} over {seconds:g}s",
            "error": "",
        }

    try:
        success = _qlc_run(
            _fade_brightness_async(channels, target_value, seconds, steps, state),
            timeout=seconds + 5,
        )
    except Exception as e:
        print(f"fade error: {e}")
        success = False

    return {
        "success": success,
        "output": f"Faded {len(channels)} brightness channels to {target_value} over {seconds:g}s",
        "error": "" if success else "Fade WebSocket connection failed",
    }


def execute_command(command):
    """Execute a shell command and return output"""
    return _run_command(subprocess, command)


_native_subprocess_module = None


def _native_subprocess():
    """The unpatched subprocess module under eventlet (the green one waits on
    the hub, which a real OS thread such as a thread-pool worker doesn't run).
    Call it on the hub first: eventlet.patcher.original() swaps sys.modules
    entries while it imports. Its own internals still use the patched
    time.sleep and threading.Lock; from a pool thread those fall back to
    blocking that thread, which is what a pool thread is for."""
    global _native_subprocess_module
    if _native_subprocess_module is None:
        if _eventlet_active():
            import eventlet.patcher
            _native_subprocess_module = eventlet.patcher.original("subprocess")
        else:
            _native_subprocess_module = subprocess
    return _native_subprocess_module


def _execute_command_native(command):
    """execute_command for a real OS thread (eventlet's thread pool)."""
    return _run_command(_native_subprocess(), command)


def _run_command(sp, command):
    try:
        result = sp.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=30
        )
        return {
            "success": result.returncode == 0,
            "output": result.stdout,
            "error": result.stderr
        }
    except sp.TimeoutExpired:
        return {
            "success": False,
            "output": "",
            "error": "Command timed out"
        }
    except Exception as e:
        return {
            "success": False,
            "output": "",
            "error": str(e)
        }


# ----------------------------------------------------------------------------
# AI providers
# ----------------------------------------------------------------------------
# Every AI request walks a chain of providers (ai_providers.py): the user's
# own key (AI_PROVIDER / AI_PROVIDER_FAILOVER), with any provider an extension
# registered ahead of it. These make blocking HTTP calls: hub side only, never
# on the QLC+ loop thread.

def _extension_ai_providers() -> list:
    # EXTENSIONS is built at the end of this module, once every route exists.
    registry = globals().get("EXTENSIONS")
    return registry.ai_providers() if registry else []


def _ai_registry(purpose: str) -> dict:
    """Every provider there is, by id; the built-ins with their key and model."""
    found = {}
    for name in ("anthropic", "openai"):
        model, key = _provider_config(name, purpose)
        found[name] = ai_providers.builtin(name, key, model)
    found["ollama"] = ai_providers.builtin("ollama", "", AI_MODEL)
    found.update({p.id: p for p in _extension_ai_providers()})
    return found


def _load_ai_order() -> list:
    try:
        return ai_providers.normalize_order(json.loads(AI_CHAIN_FILE.read_text()))
    except (OSError, ValueError):
        return []


def _ai_chain(purpose: str, need_tools: bool = False) -> list:
    """The providers to try for *purpose*, in order."""
    from_env = ai_providers.env_chain(purpose, _AI_FAILOVER_CHAIN, AI_PROVIDER, need_tools)
    return ai_providers.resolve_chain(_ai_registry(purpose), from_env, _load_ai_order(), need_tools)


def _ai_model(provider, purpose: str, override: str | None = None) -> str:
    """The model to ask *provider* for: the caller's, the provider's own, or
    the user's configured model for its wire format."""
    if override:
        return override
    model = provider.model
    if callable(model):
        try:
            model = model(purpose)
        except Exception:
            model = None
    if model:
        return str(model)
    base = "anthropic" if provider.wire == ai_providers.ANTHROPIC_WIRE else "openai"
    return _provider_config(base, purpose)[0]


def _ai_error_parts(exc) -> tuple:
    """(HTTP status, JSON body) of a failed request; None where there is none."""
    response = getattr(exc, "response", None)
    if response is None:
        return None, None
    try:
        body = response.json()
    except Exception:
        body = None
    return response.status_code, body


def _ai_post(provider, purpose: str, body: dict, timeout: float, stream: bool = False) -> tuple:
    """POST one request. Returns (reply JSON, reply headers); raises. A model
    that refuses forced tool use is asked again with tool_choice "auto"."""
    import requests

    url = provider.endpoint()
    headers = {"Content-Type": "application/json", **provider.headers(purpose)}
    stream = stream and ai_providers.can_stream(provider.wire)
    if stream:
        body = ai_providers.with_stream(provider.wire, body)

    def send(payload):
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout,
                             **({"stream": True} if stream else {}))
        resp.raise_for_status()
        reply_headers = requests.structures.CaseInsensitiveDict(getattr(resp, "headers", None) or {})
        if not stream:
            return resp.json(), reply_headers
        late: dict = {}
        assemble = (ai_providers.assemble_openai_stream if provider.wire == ai_providers.OPENAI_WIRE
                    else ai_providers.assemble_anthropic_stream)
        data = assemble(resp.iter_lines(), late)
        reply_headers.update(late)
        return data, reply_headers

    try:
        return send(body)
    except requests.HTTPError as e:
        forced = (provider.wire == ai_providers.ANTHROPIC_WIRE
                  and body.get("tool_choice") not in (None, {"type": "auto"}))
        if forced and ai_providers.is_tool_choice_refusal(*_ai_error_parts(e)):
            return send({**body, "tool_choice": {"type": "auto"}})
        raise


def _ai_failure(provider, exc) -> dict:
    """The result fields for a request to *provider* that raised."""
    import requests

    status, body = _ai_error_parts(exc)
    # No answer we can read (including a provider's own function raising):
    # another provider may manage.
    unreadable = isinstance(exc, ValueError) or not isinstance(exc, requests.RequestException)
    retry = unreadable or _is_failover_error(exc) or (status == 401 and not provider.builtin)
    network = isinstance(exc, (requests.ConnectionError, requests.Timeout))
    if not provider.builtin:
        error = ai_providers.error_text(provider.label, status, body,
                                        "can't be reached" if network else f"failed ({type(exc).__name__})")
    elif provider.id == "ollama" and network:
        error = "Ollama not running. Start with: ollama serve"
    else:
        detail = ai_models.api_error_message(body)
        error = f"{provider.label} API error: {exc}" + (f" ({detail})" if detail else "")
    return {"error": error, "should_failover": retry, "http_status": status}


def _ai_meta(provider, reply_headers: list) -> dict | None:
    """What a provider says about its answer (shown in the UI), or None."""
    if provider.meta is None or not reply_headers:
        return None
    try:
        meta = provider.meta(reply_headers)
        return json.loads(json.dumps(meta)) if isinstance(meta, dict) and meta else None
    except Exception:
        return None


def _log_ai_usage(provider_id: str, purpose: str, model: str, usage) -> None:
    if usage:
        log.debug("ai_usage", provider=provider_id, purpose=purpose, model=model, usage=usage)


def _run_ai_chain(chain: list, attempt) -> dict:
    """ai_providers.run_chain with this process's circuit breaker."""
    def breaker_open(pid):
        with _breaker_lock:
            return _breaker_is_open(_provider_breaker, pid, time.time())

    def failed(pid):
        with _breaker_lock:
            _breaker_record_failure(_provider_breaker, pid, time.time())

    def succeeded(pid):
        with _breaker_lock:
            _breaker_record_success(_provider_breaker, pid)

    def warn(event, **kw):
        if kw.get("reason") != "unavailable":  # an extension that isn't set up
            logging.warning("%s: %s", event, kw)

    return ai_providers.run_chain(chain, attempt, breaker_open=breaker_open, record_failure=failed,
                                  record_success=succeeded, warn=warn)


def _ai_request(purpose: str, *, messages: list, system: str | None = None, tools: list | None = None,
                max_tokens: int | None = None, tool_choice: str | None = None, stream: bool = False,
                timeout: float | None = None, cap_openai: bool = True, schema: dict | None = None) -> dict:
    """One request (no tool loop) through the chain. Returns the reply
    ({content, stop_reason, usage, model, provider_meta}) with served_by and
    attempts; served_by None or stop_reason "error" means it failed.
    *cap_openai* False leaves max_tokens off OpenAI requests, whose reasoning
    models count their thinking against it. *schema* ({name, schema}) asks for
    a JSON reply of that shape; only providers with a structured-output
    parameter of their own are asked."""
    def attempt(provider):
        try:
            model = _ai_model(provider, purpose)
            refusal = ""
            if tools and provider.wire == ai_providers.OPENAI_WIRE:
                refusal = ai_models.openai_tools_refusal(model)
            if refusal:
                return {"stop_reason": "error", "error": refusal, "should_failover": False, "http_status": None}
            capped = max_tokens if cap_openai or provider.wire != ai_providers.OPENAI_WIRE else None
            body = ai_providers.request_body(provider.wire, model, messages, system=system, tools=tools,
                                             max_tokens=capped, tool_choice=tool_choice, schema=schema)
            wait = timeout or (60 if provider.wire == ai_providers.OLLAMA_WIRE else 30)
            data, headers = _ai_post(provider, purpose, body, wait, stream)
            reply = ai_providers.parse_reply(provider.wire, data)
        except Exception as e:
            return {"stop_reason": "error", **_ai_failure(provider, e)}
        served = model if provider.builtin else reply["model"] or model
        _log_ai_usage(provider.id, purpose, served, reply["usage"])
        return {**reply, "model": served, "provider_meta": _ai_meta(provider, [headers])}

    chain = _ai_chain(purpose, bool(tools))
    if schema is not None:
        usable = [p for p in chain if ai_providers.supports_schema(p.wire)]
        if chain and not usable:
            return {"stop_reason": "error", "served_by": None, "switched": False, "attempts": [],
                    "should_failover": False, "http_status": None,
                    "error": "None of the AI providers set up here can return structured output "
                             "(the Anthropic and OpenAI-style ones can)."}
        chain = usable
    result = _run_ai_chain(chain, attempt)
    if result["served_by"] is None and not any("error" in a for a in result["attempts"]):
        result["error"] = "No AI provider is available."
    return result


def _ai_messages(purpose: str, *, messages: list, system: str | None = None, tools: list | None = None,
                 max_tokens: int = 4096, tool_choice: str | None = None, stream: bool = False,
                 timeout: float = 120, schema: dict | None = None) -> dict:
    """ctx.ai_messages() for extensions (docs/EXTENSIONS.md). Never raises."""
    if schema is not None and (problem := ai_providers.schema_error(schema)):
        return {"success": False, "error": f"Invalid schema: {problem}.", "status": None, "attempts": []}
    try:
        result = _ai_request(purpose, messages=messages, system=system, tools=tools, max_tokens=max_tokens,
                             tool_choice=tool_choice, stream=stream, timeout=timeout, schema=schema)
    except Exception as e:
        log.warning("ai_messages_failed", purpose=purpose, error=str(e))
        return {"success": False, "error": f"AI request failed: {e}", "status": None, "attempts": []}
    if result["stop_reason"] == "error":
        return {"success": False, "error": result.get("error"), "status": result.get("http_status"),
                "attempts": result["attempts"]}
    reply = {"success": True, "provider": result["served_by"],
             **{k: result.get(k) for k in ("content", "stop_reason", "usage", "model", "provider_meta",
                                           "attempts")}}
    if schema is not None:
        reply["parsed"] = ai_providers.parsed_json(result.get("content"))
    return reply


def _generate_scene_xml(description: str, style: str, fixtures, timeout: float = 60) -> dict:
    """One scene from the AI for *fixtures* (scene_gen.inventory). Returns
    {success, scene_xml, provider, model, provider_meta}, or {success: False,
    error, code}: code "ai_unavailable" means no AI is set up at all."""
    reply = _ai_request(
        "scene", system=scene_gen.system_prompt(style),
        messages=[{"role": "user", "content": scene_gen.user_prompt(description, style, fixtures)}],
        max_tokens=scene_gen.MAX_TOKENS, timeout=timeout, cap_openai=False)
    if reply["stop_reason"] == "error":
        nothing_set_up = (not _extension_ai_providers()
                          and all("skipped" in a for a in reply["attempts"]))
        return {"success": False, "error": reply.get("error") or "Scene generation failed",
                "code": scene_gen.NO_AI if nothing_set_up else "ai_failed"}
    xml = scene_gen.clean_response(ai_providers.text_of(reply["content"]))
    problem = scene_gen.check_xml(xml)
    if problem:
        return {"success": False, "error": problem, "code": "ai_failed"}
    return {"success": True, "scene_xml": xml, "provider": reply["served_by"], "model": reply["model"],
            "provider_meta": reply["provider_meta"]}


def interpret_command(user_input, info: dict | None = None):
    """
    Use AI to interpret natural language command and convert to lighting action

    Args:
        user_input: Natural language command from user
        info: filled with who answered (provider, model, provider_meta)

    Returns:
        dict: Action data with action type, parameters, and explanation
    """

    if not user_input or not user_input.strip():
        return {
            "action": "error",
            "parameters": {},
            "explanation": "Empty command"
        }

    # Check AI configuration
    from_extensions = _extension_ai_providers()
    if not from_extensions and AI_PROVIDER not in ["anthropic", "openai", "ollama"]:
        return {
            "action": "error",
            "parameters": {},
            "explanation": f"Invalid AI provider: {AI_PROVIDER}"
        }

    if not any(p.is_available() for p in _ai_chain("command")):
        return {
            "action": "error",
            "parameters": {},
            "explanation": ("No AI provider is available right now. Set an API key in .env."
                            if from_extensions else "AI_API_KEY not configured")
        }

    # Build prompt for AI
    system_prompt = """\
You are a lighting control assistant.
Convert natural language commands into structured lighting actions.

Available actions:
1. adjust_brightness: Change overall brightness (value: -100 to +100 or absolute 0-255)
2. adjust_color: Change color (color: red/green/blue/warm/cool/etc, intensity: 0-255)
3. apply_template: Use a template (template: youtube-studio/party/ambient/
   spotlight/work-light/warm-white/cool-white)
4. generate_scene: Create new scene from description (description: text)
5. fade: Fade to black or specific level (duration: seconds, target: 0-255)
6. activate_scene: Apply an existing named scene (scene: Red/Blue/Green/
   Lights ON/Lights OFF/Work Light/Purple/Warm Amber/Spotlight/etc)

Respond ONLY with valid JSON in this format:
{
  "action": "action_name",
  "parameters": {
    "param1": "value1",
    "param2": "value2"
  },
  "explanation": "Brief explanation of what will happen"
}

Examples:
Input: "make it brighter"
Output: {"action": "adjust_brightness", "parameters": {"value": "+50"},
         "explanation": "Increasing brightness by 50"}

Input: "add more blue"
Output: {"action": "adjust_color", "parameters": {"color": "blue", "intensity": "+50"},
         "explanation": "Adding more blue to the scene"}

Input: "switch to party mode"
Output: {"action": "apply_template", "parameters": {"template": "party"},
         "explanation": "Applying party template"}

Input: "warm sunset ambiance"
Output: {"action": "generate_scene", "parameters": {"description": "warm sunset ambiance"},
         "explanation": "Generating warm sunset scene"}

Input: "fade to black over 5 seconds"
Output: {"action": "fade", "parameters": {"duration": "5", "target": "0"},
         "explanation": "Fading to black over 5 seconds"}

Input: "turn on red scene"
Output: {"action": "activate_scene", "parameters": {"scene": "Red"},
         "explanation": "Applying the Red scene"}"""

    user_prompt = f"Convert this command: {user_input}"

    reply = _ai_request("command", system=system_prompt, messages=[{"role": "user", "content": user_prompt}],
                        max_tokens=1024, cap_openai=False)
    if reply["stop_reason"] == "error":
        return {
            "action": "error",
            "parameters": {},
            "explanation": reply.get("error") or "AI request failed"
        }
    if info is not None:
        info.update(provider=reply["served_by"], model=reply["model"], provider_meta=reply["provider_meta"])
    response = ai_providers.text_of(reply["content"])

    # Parse JSON response
    try:
        # Extract JSON from response (handle markdown code blocks)
        if "```json" in response:
            response = response.split("```json")[1].split("```")[0].strip()
        elif "```" in response:
            response = response.split("```")[1].split("```")[0].strip()

        return json.loads(response)
    except json.JSONDecodeError:
        # Log the full response server-side for debugging, but don't leak it to the client
        # (audit item #33 — prevents AI response/system prompt disclosure)
        print(f"[interpret_command] Failed to parse AI response: {response[:200]}")
        return {
            "action": "error",
            "parameters": {},
            "explanation": "AI returned an invalid response format. Please try again."
        }


def _run_lightsctl(command: str, env: str = "") -> dict:
    """With QLC+'s files on another machine, lightsctl builds the scene and
    deploys it over SSH (a workstation checkout only)."""
    if not LIGHTSCTL.exists():
        return {"success": False, "output": "", "error": f"No workspace at {WORKSPACE_PATH}"}
    return execute_command(f"{env}{LIGHTSCTL} {command} --add-to-workspace")


def _template_scene(template: str, group_name: str | None = None) -> dict:
    """A built-in template over the workspace's fixtures (one group's when
    named): {success, output, error, scene_xml}."""
    fixture_ids = None
    if group_name:
        fixture_ids = _group_fixture_ids([group_name])
        if not fixture_ids:
            return {"success": False, "output": "", "error": f"Group '{group_name}' has no fixtures"}
    try:
        fixtures = scene_gen.inventory(WORKSPACE_PATH, keep_ids=fixture_ids)
    except (OSError, ET.ParseError) as e:
        return {"success": False, "output": "", "error": f"Could not read the workspace: {e}"}
    return {"success": True, "output": f"Template '{template}'", "error": "",
            "scene_xml": scene_templates.render(template, fixtures)}


def execute_lighting_action(action_data, target_groups=None, *, from_cue_list=False):
    """Execute the interpreted lighting action.

    *from_cue_list* is set when a running cue list fires the cue: fades then
    don't block, and a blackout cue doesn't pause the list that fired it.

    When QLC+'s files are on this machine (HOST.is_local), scenes are built
    here and applied immediately through QLC+ WebSocket channel updates. The
    workspace is not modified for runtime commands.

    If target_groups is a non-empty list, the action is applied to each named
    group in sequence.
    """
    action = action_data.get("action")
    params = action_data.get("parameters", {})

    def _remote_scene(description, group_name=None):
        """lightsctl must not call back into this server, which is busy
        waiting for it."""
        safe_desc = description.replace("'", "'\\''")
        if group_name:
            safe_group = group_name.replace("'", "'\\''")
            command = f"group-scene '{safe_group}' '{safe_desc}'"
        else:
            command = f"generate-scene '{safe_desc}'"
        return _run_lightsctl(command, env="LIGHTS_SCENE_SERVER=off ")

    # "apply": false builds the scene without sending it to the rig, for
    # programming while someone is on stage.
    live = params.get("apply", True) not in (False, "false", "0", 0, "no")
    here = HOST.is_local and WORKSPACE_PATH.exists()

    def _needs_the_pi(what):
        return {"success": False, "output": "",
                "error": f"{what} needs the control server running on the Pi."}

    def _use_scene(result, scene_xml_content, keep_ids=None):
        if keep_ids is not None:
            scene_xml_content = _filter_scene_xml_fixtures(scene_xml_content, keep_ids)
        if not live:
            return _generated_scene_result(result, scene_xml_content)
        apply_result = apply_scene_xml_live(scene_xml_content)
        result["success"] = apply_result["success"]
        result["output"] = (result.get("output", "") + "\n" + apply_result["output"]).strip()
        result["error"] = apply_result["error"] if not apply_result["success"] else result.get("error", "")
        # Stash the scene XML so the caller can offer a "save" option
        result["scene_xml"] = scene_xml_content
        return result

    def _make_scene(description, group_name=None, keep_ids=None):
        """generate_scene on the Pi: ask the AI from here."""
        def failed(why):
            return {"success": False, "output": "", "error": why}

        fixture_ids = None
        if group_name:
            fixture_ids = _group_fixture_ids([group_name])
            if not fixture_ids:
                return failed(f"Group '{group_name}' has no fixtures")
        style = "complete" if group_name else os.getenv("AI_SCENE_STYLE") or "complete"
        try:
            fixtures = scene_gen.inventory(WORKSPACE_PATH, keep_ids=fixture_ids)
        except (OSError, ET.ParseError) as e:
            return failed(f"Could not read the workspace: {e}")
        # A cue fires on the thread that runs every cue: don't hold it long.
        made = _generate_scene_xml(description, style, fixtures, timeout=30 if from_cue_list else 60)
        if not made["success"]:
            if made.get("code") != scene_gen.NO_AI or group_name:
                return failed(made["error"])
            # No AI set up at all: the offline mock.
            try:
                xml = scene_templates.mock_scene(description, style, fixtures)
            except ValueError as e:
                return failed(str(e))
            note = "No AI is set up: offline mock scene"
            return _use_scene({"success": True, "output": note, "error": ""}, xml, keep_ids)
        keep = keep_ids if keep_ids is not None else fixture_ids
        note = f"Scene generated by {made['provider']} ({made['model']})"
        result = _use_scene({"success": True, "output": note, "error": ""}, made["scene_xml"], keep)
        if made.get("provider_meta"):
            result["provider_meta"] = made["provider_meta"]
        return result

    def _apply_template(template, group_name=None, keep_ids=None):
        result = _template_scene(template, group_name)
        if not result["success"]:
            return result
        return _use_scene(result, result.pop("scene_xml"), keep_ids)

    # Fixtures picked on the Stage tab can't go through the per-group
    # generators, so generate for the whole rig and keep only the targets.
    _names, _picked = _split_targets(target_groups)

    if action == "apply_template":
        template = params.get("template")
        # Validate template against known whitelist (audit item #5 — prevents shell injection)
        if not template or template not in scene_templates.TEMPLATES:
            return {
                "success": False,
                "output": "",
                "error": f"Unknown template: {template}. Valid: {sorted(scene_templates.TEMPLATES)}",
            }
        if _picked:
            if not here:
                return _needs_the_pi("Targeting single fixtures")
            return _apply_template(template, keep_ids=_group_fixture_ids(target_groups))
        groups = target_groups if target_groups else []
        if groups:
            # Apply template to each selected group
            if not here and not live:
                return _needs_the_pi("Generating without applying")
            combined_output = ""
            for gname in groups:
                if here:
                    result = _apply_template(template, group_name=gname)
                else:
                    safe_name = gname.replace("'", "'\\''")
                    result = _run_lightsctl(f"group-template '{safe_name}' {template}")
                combined_output += result.get("output", "") + "\n"
                if not result["success"]:
                    return result
            return {"success": True, "output": combined_output.strip(), "error": ""}
        if here:
            return _apply_template(template)
        return _run_lightsctl(f"generate-from-template {template}")

    elif action == "generate_scene":
        description = params.get("description", "")
        if _picked:
            if not here:
                return _needs_the_pi("Targeting single fixtures")
            return _make_scene(description, keep_ids=_group_fixture_ids(target_groups))
        if not here and not live:
            return _needs_the_pi("Generating without applying")
        groups = target_groups if target_groups else []
        if groups:
            combined_output, scenes, values = "", [], {}
            for gname in groups:
                result = (_make_scene(description, group_name=gname) if here
                          else _remote_scene(description, gname))
                combined_output += result.get("output", "") + "\n"
                if not result["success"]:
                    return result
                if result.get("scene_xml"):
                    scenes.append({"group": gname, "scene_xml": result["scene_xml"]})
                values.update(result.get("values") or {})
            out = {"success": True, "output": combined_output.strip(), "error": "", "applied": live}
            if scenes:
                out["scenes"] = scenes          # one scene per group; save_scene takes each
            if len(scenes) == 1:
                out["scene_xml"] = scenes[0]["scene_xml"]
            if values:
                out["values"] = values
            return out
        return _make_scene(description) if here else _remote_scene(description)

    elif action == "adjust_brightness":
        value = params.get("value", "+50")
        return apply_brightness_live(value, target_groups=target_groups)

    elif action == "adjust_color":
        color = params.get("color", "white")
        intensity = params.get("intensity", "200")
        return apply_color_live(color, intensity, target_groups=target_groups)

    elif action == "color_temperature":
        kelvin = params.get("kelvin") or params.get("k")
        if kelvin is None:
            return {"success": False, "output": "", "error": "Missing required parameter 'kelvin'"}
        intensity = params.get("intensity")
        return apply_color_temperature_live(kelvin, intensity, target_groups=target_groups)

    elif action == "palette":
        # Palette uses its own per-group assignments — target_groups is
        # ignored (the assignments dict's keys are the targets).
        assignments = params.get("assignments")
        return apply_palette_live(assignments)

    elif action == "strobe":
        rate = params.get("rate")
        if rate is None:
            return {"success": False, "output": "", "error": "Missing required parameter 'rate'"}
        intensity = params.get("intensity")
        return apply_strobe_live(rate, intensity, target_groups=target_groups)

    elif action == "fade":
        duration = params.get("duration", "3")
        target = params.get("target", "0")
        return fade_brightness_live(target, duration, target_groups=target_groups,
                                    wait=not from_cue_list)

    elif action == "blackout":
        r = _do_blackout(target_groups or None, pause_cue_lists=not from_cue_list)
        return {"success": r["success"], "output": f"Blackout: {r['channels_zeroed']} channels at 0",
                "error": r["error"]}

    elif action == "activate_scene":
        scene = params.get("scene") or params.get("name") or params.get("id")
        fade = params.get("fade_ms", params.get("fade"))
        fade_ms = _parse_time_ms(fade) if fade not in (None, "") else None
        return apply_existing_scene_live(scene, fade_ms)

    elif action in ("start_chase", "stop_chase"):
        # The same helpers as /api/chases/<id>/start and /stop, so cue lists,
        # batch and the AI start tap chases on the tap clock, stop them, and
        # end a blackout like the Chases tab does.
        chase_ref = params.get("chase") or params.get("name") or params.get("id")
        if chase_ref is None:
            return {"success": False, "output": "", "error": "Missing 'chase' parameter"}
        start = action == "start_chase"
        result, _status = (_start_chase_by_ref if start else _stop_chase_by_ref)(chase_ref)
        ok = bool(result.get("success"))
        name = (result.get("chase") or {}).get("name")
        return {
            "success": ok,
            "output": f"{'Started' if start else 'Stopped'} chase '{name}'" if ok else "",
            "error": "" if ok else result.get("error") or "Chase didn't respond",
        }

    elif action == "apply_palette":
        ref = params.get("palette") or params.get("name") or params.get("id")
        palette = palettes.find(_load_palettes()["palettes"], ref)
        if palette is None:
            return {"success": False, "output": "", "error": f"Palette not found: {ref}"}
        fade = params.get("fade_ms", params.get("fade"))
        fade_ms = _parse_time_ms(fade) if fade not in (None, "") else 0
        updates = sorted((int(ch), int(v)) for ch, v in palette["values"].items())
        ok = _look_fade(updates, fade_ms) if fade_ms else set_channel_values(updates)
        return {"success": bool(ok), "output": f"Applied palette '{palette['name']}'", "error": ""}

    elif action == "start_effect":
        ref = params.get("effect") or params.get("name") or params.get("id")
        fade = params.get("fade_ms", params.get("fade"))
        fade_ms = (_parse_time_ms(fade) or 0) if fade not in (None, "") else None   # None: the effect's own
        try:
            started = _fx_start(ref, fade_ms)
        except EffectError as e:
            return {"success": False, "output": "", "error": str(e)}
        return {"success": True, "output": f"Started effect '{started['name']}'", "error": ""}

    elif action == "stop_effect":
        ref = params.get("effect") or params.get("name") or params.get("id")
        fade = params.get("fade_ms", params.get("fade"))
        fade_ms = (_parse_time_ms(fade) or 0) if fade not in (None, "") else None   # None: each effect's own
        fading = set(_fx_fading_out())
        stopped = _fx_stop(ref if ref not in (None, "", "all") else None, fade_ms=fade_ms)
        faded = fade_ms if fade_ms is not None else set(_fx_fading_out()) - fading
        verb = "Fading out" if stopped and faded else "Stopped"
        return {"success": True, "output": f"{verb} {', '.join(stopped) or 'nothing'}", "error": ""}

    elif action == "audio_react":
        err = _cue_audio_react({**params, "groups": params.get("groups") or target_groups or None})
        if err:
            return {"success": False, "output": "", "error": err}
        return {"success": True, "output": f"Audio react: {audio_react.describe(_audio_react_state())}",
                "error": ""}

    elif action == "audio_react_stop":
        running = _audio_react is not None
        _stop_audio_react()
        return {"success": True, "output": "Stopped audio react" if running else "Audio react wasn't on",
                "error": ""}

    else:
        return {
            "success": False,
            "output": "",
            "error": f"Unknown action: {action}"
        }


@app.route("/")
def index():
    """Serve the control interface"""
    return _page_response(render_template("index.html"))


@app.route("/show")
def show_mode():
    """Show mode (#141): a locked full-screen page for running a cue stack.
    Its own page, so no editing control from index.html is reachable."""
    return _page_response(render_template("show.html", show_settings=_show_settings()))


# Show mode's options, set on the Settings tab (never from Show mode itself).
# Held in memory: Show mode reads them with the page and with its 10 s
# restart check (GET /api/show/resume), so they cost no file read there.
SHOW_SETTINGS_DEFAULTS = {
    "waveform": True,   # the running song's waveform under the bar, while Music is ticked
}
_show_settings_cache: dict | None = None


def _clean_show_settings(data) -> dict:
    """Stored or sent settings → every known key with a valid value; unknown
    keys and wrong types fall back to the defaults."""
    data = data if isinstance(data, dict) else {}
    return {k: data[k] if isinstance(data.get(k), type(d)) else d for k, d in SHOW_SETTINGS_DEFAULTS.items()}


def _show_settings() -> dict:
    global _show_settings_cache
    if _show_settings_cache is None:
        try:
            stored = json.loads(SHOW_SETTINGS_FILE.read_text())
        except (OSError, ValueError):
            stored = {}
        _show_settings_cache = _clean_show_settings(stored)
    return dict(_show_settings_cache)


@app.route("/api/show/settings", methods=["GET"])
def get_show_settings():
    return jsonify({"success": True, "settings": _show_settings()})


@app.route("/api/show/settings", methods=["POST"])
def set_show_settings():
    """Body: any of {"waveform": bool}. Show mode pages pick it up within about 10 s."""
    global _show_settings_cache
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "Body must be a JSON object"}), 400
    for k, v in body.items():
        if k not in SHOW_SETTINGS_DEFAULTS:
            return jsonify({"success": False, "error": f"Unknown Show mode setting: {k}"}), 400
        if not isinstance(v, type(SHOW_SETTINGS_DEFAULTS[k])):
            return jsonify({"success": False, "error": f"{k} must be true or false"}), 400
    settings = {**_show_settings(), **body}
    try:
        SHOW_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(SHOW_SETTINGS_FILE, json.dumps(settings))
    except OSError as e:
        return jsonify({"success": False, "error": f"Couldn't save the setting: {e}"}), 500
    _show_settings_cache = settings
    return jsonify({"success": True, "settings": dict(settings)})


# ----------------------------------------------------------------------------
# Auth — shared password + signed session cookie (issue #25)
# ----------------------------------------------------------------------------

def _safe_next(value) -> str:
    """Where to go after logging in: a same-origin path only (never "//host"
    or a URL), so the login page can't be used as an open redirect."""
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value or ":" in value.split("?")[0]:
        return "/"
    return value


@app.route("/login", methods=["GET", "POST"])
def login():
    """Login form. In open mode (no LIGHTS_PASSWORD) just bounce to /."""
    nxt = _safe_next(request.values.get("next"))
    if LIGHTS_PASSWORD is None:
        return redirect(nxt)

    if request.method == "GET":
        return render_template("login.html", error=None, next=nxt)

    ip = _rate_limit_key(request.remote_addr, request.headers.get("X-Forwarded-For"))
    now = time.time()
    allowed, retry_after = _login_rate_check(_LOGIN_ATTEMPTS, ip, now)
    if not allowed:
        return render_template(
            "login.html",
            error=f"Too many attempts. Try again in {retry_after}s.", next=nxt,
        ), 429

    password = request.form.get("password", "")
    if _verify_password(password, LIGHTS_PASSWORD):
        _LOGIN_ATTEMPTS.pop(ip, None)
        session["authed"] = True
        session["pw"] = _PASSWORD_TAG
        session.permanent = bool(request.form.get("remember"))
        return redirect(nxt)

    _LOGIN_ATTEMPTS.setdefault(ip, []).append(now)
    return render_template("login.html", error="Incorrect password", next=nxt), 401


@app.route("/api/auth/check", methods=["GET"])
def auth_check():
    """204 when this request may use the server (signed in, or open mode);
    `_require_auth` answers 401 first otherwise. nginx's auth_request puts
    QLC+'s web page at /qlc/ behind the same login with this."""
    return "", 204


@app.route("/logout", methods=["GET", "POST"])
def logout():
    """Clear the session cookie and send the user back to the login form."""
    session.clear()
    return redirect("/login")


# ----------------------------------------------------------------------------
# PWA support — manifest + service worker so the web UI installs as a phone app
# ----------------------------------------------------------------------------

@app.route("/manifest.json", methods=["GET"])
def pwa_manifest():
    """Web App Manifest — lets the browser offer "Add to Home Screen"."""
    manifest = {
        "name": BRAND["name"],
        "short_name": BRAND["short_name"],
        "description": "Drive a QLC+ DMX rig from the browser.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#0a0a0a",
        "theme_color": "#0a0a0a",
        "categories": ["productivity", "utilities"],
        # The swatch mark as SVG for browsers that take it, plus PNGs:
        # Android's installer wants 192/512 rasters, and iOS ignores the
        # manifest entirely (index.html links apple-touch-icon.png).
        "icons": [
            {
                "src": "/icon.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            },
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    response = jsonify(manifest)
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


@app.route("/api/brand", methods=["GET"])
def get_brand():
    """The branding the pages use now: name, accent and the text colour on
    it, plus the accent BRAND_ACCENT gives and whether an extension set
    the one in use."""
    brand = _current_brand()
    return jsonify({"success": True, **brand, "default_accent": BRAND["accent"],
                    "accent_source": "extension" if brand["accent"] != BRAND["accent"] else "env"})


@app.route("/icon.svg", methods=["GET"])
def pwa_icon():
    """SVG icon used by the manifest: the eight-cell scene swatch, the same
    mark the header shows when no custom logo is installed."""
    svg = _swatch_icon_svg(192)
    response = app.response_class(svg, mimetype="image/svg+xml")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.route("/show-icon.svg", methods=["GET"])
def show_icon():
    """Show mode's own tab icon, so its tab stands out from the main page's."""
    response = app.response_class(_show_icon_svg(64, BRAND["accent"]), mimetype="image/svg+xml")
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


def _show_icon_svg(size: int, accent: str) -> str:
    """Show mode's mark: the GO panel, a block of the brand accent with a
    play triangle cut out of it. Plain shapes, so it reads at 16 px."""
    r = size * 0.19
    a, b, c = size * 0.36, size * 0.26, size * 0.74
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}">'
        f'<rect width="{size}" height="{size}" rx="{r:.1f}" fill="{html.escape(accent, quote=True)}"/>'
        f'<path d="M{a:.1f} {b:.1f} L{c + size * 0.02:.1f} {size / 2:.1f} L{a:.1f} {c:.1f} Z" fill="#0a0a0a"/></svg>'
    )


def _swatch_icon_svg(size: int) -> str:
    """The swatch mark as a square SVG: eight fixture cells (the Sunset
    scene) on ink, with a margin so it survives a maskable crop."""
    cells = ["#ff3c00", "#ffff57", "#ff3c00", "#ff3c00",
             "#dc1e50", "#ff3c00", "#dc1e50", "#dc1e50"]
    pad_x, pad_y = size * 0.2, size * 0.28
    gap = size * 0.02
    w = (size - 2 * pad_x - gap * 7) / 8
    rects = "".join(
        f'<rect x="{pad_x + i * (w + gap):.1f}" y="{pad_y:.1f}" width="{w:.1f}" '
        f'height="{size - 2 * pad_y:.1f}" fill="{c}"/>'
        for i, c in enumerate(cells)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}">'
        f'<rect width="{size}" height="{size}" fill="#0a0a0a"/>{rects}</svg>'
    )


@app.route("/theme.css", methods=["GET"])
def serve_theme_css():
    """Optional per-install stylesheet: control-server/static/theme.css,
    loaded after the built-in styles. 404 when absent."""
    if not _THEME_CSS.exists():
        abort(404)
    response = send_from_directory(str(_THEME_CSS.parent), "theme.css", mimetype="text/css")
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/logo", methods=["GET"])
def serve_logo():
    """Serve a custom logo from the static/ directory.

    Convention: drop a file named 'logo.png', 'logo.webp', 'logo.svg', or
    'logo.jpg' into control-server/static/ to brand the interface. The file
    is gitignored so each deployment can have its own identity.

    Returns 404 if no logo file is present (the template falls back to the
    built-in SVG icon).
    """
    static_dir = Path(__file__).parent / "static"
    for ext in ("webp", "png", "svg", "jpg", "jpeg", "gif"):
        logo_file = static_dir / f"logo.{ext}"
        if logo_file.exists():
            mime_map = {
                "webp": "image/webp", "png": "image/png", "svg": "image/svg+xml",
                "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
            }
            response = send_from_directory(str(static_dir), f"logo.{ext}", mimetype=mime_map[ext])
            response.headers["Cache-Control"] = "public, max-age=86400"
            return response
    abort(404)


@app.route("/sw.js", methods=["GET"])
def pwa_service_worker():
    """Tiny service worker — installability requirement on Chrome/Android.

    Doesn't do offline caching (would conflict with live DMX state).
    Network-first for everything; the only purpose is the install prompt.
    """
    js = (
        "// Lights Pi service worker — install only, no caching\n"
        "self.addEventListener('install', e => self.skipWaiting());\n"
        "self.addEventListener('activate', e => self.clients.claim());\n"
        "self.addEventListener('fetch', e => { /* let the network handle it */ });\n"
    )
    response = app.response_class(js, mimetype="application/javascript")
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


# ---------------------------------------------------------------------------
# Mock-only debug endpoint — only registered when MOCK_DMX=1
# ---------------------------------------------------------------------------
if MOCK_DMX:
    @app.route("/debug/dmx-state", methods=["GET"])
    def debug_dmx_state():
        """Return the current mock DMX bus state (MOCK_DMX=1 only)."""
        return jsonify(_mock_dmx.snapshot())


@app.route("/api/command", methods=["POST"])
def handle_command():
    """Handle natural language command"""
    import time as _time

    data = request.json
    user_input = data.get("command", "").strip()
    # Group names plus any fixture IDs picked on the Stage tab; None = all fixtures
    target_groups = _command_targets(data)

    if not user_input:
        return jsonify({
            "success": False,
            "error": "No command provided"
        }), 400

    # Interpret command using AI (with timing)
    t0 = _time.time()
    ai: dict = {}
    action_data = interpret_command(user_input, ai)
    interpret_ms = round((_time.time() - t0) * 1000)
    answered_by = {"provider": ai.get("provider") or AI_PROVIDER, "model": ai.get("model") or AI_MODEL,
                   **({"provider_meta": ai["provider_meta"]} if ai.get("provider_meta") else {})}

    if action_data.get("action") == "error":
        return jsonify({
            "success": False,
            "error": action_data.get("explanation"),
            "action": action_data,
            "debug": {
                "interpret_ms": interpret_ms,
                **answered_by,
                "is_local": HOST.is_local,
            }
        }), 400

    # Execute the action (with timing)
    t1 = _time.time()
    result = execute_lighting_action(action_data, target_groups=target_groups)
    execute_ms = round((_time.time() - t1) * 1000)

    return jsonify({
        "success": result["success"],
        "action": action_data,
        "groups": target_groups,
        "output": result.get("output", ""),
        "error": result.get("error", "") if not result["success"] else "",
        "log": result.get("error", "") if result["success"] else "",
        "scene_xml": result.get("scene_xml"),  # present for generate_scene/apply_template
        "debug": {
            "interpret_ms": interpret_ms,
            "execute_ms": execute_ms,
            "total_ms": interpret_ms + execute_ms,
            **answered_by,
            "is_local": HOST.is_local,
        }
    })


@app.route("/api/action", methods=["POST"])
def handle_action():
    """Dispatch a structured lighting action without going through the AI interpreter.

    Body:
        {
            "action": "<adjust_brightness|adjust_color|fade|apply_template|generate_scene|activate_scene>",
            "parameters": { ... action-specific ... },
            "groups": ["group-name", ...],  # optional, applies to all fixtures if omitted
            "fixtures": [0, 3]              # optional fixture IDs, added to the groups
        }

    Designed for programmatic callers (e.g. the MCP server) that have already
    resolved the user's intent into a structured action and don't need the AI
    pass that /api/command performs.
    """
    import time as _time

    data = request.get_json(silent=True) or {}
    action = (data.get("action") or "").strip()
    if not action:
        return jsonify({"success": False, "error": "Missing 'action' field"}), 400

    action_data = {
        "action": action,
        "parameters": data.get("parameters", {}) or {},
        "explanation": data.get("explanation", ""),
    }
    target_groups = _command_targets(data)

    t0 = _time.time()
    result = execute_lighting_action(action_data, target_groups=target_groups)
    execute_ms = round((_time.time() - t0) * 1000)

    return jsonify({
        "success": result["success"],
        "action": action_data,
        "groups": target_groups,
        "output": result.get("output", ""),
        "error": result.get("error", "") if not result["success"] else "",
        "scene_xml": result.get("scene_xml"),
        # generate_scene: per-group scenes, levels, and whether it reached the rig
        **{k: result[k] for k in ("scenes", "values", "applied") if k in result},
        "debug": {
            "execute_ms": execute_ms,
            "is_local": HOST.is_local,
        }
    })


_HEALTHZ_UNSET = object()


def _dmx_device_readable(dev):
    return os.access(dev, os.R_OK)


# USB vendor:product of the FTDI FT232 inside the ENTTEC DMX USB Pro.
DMX_USB_IDS = (("0403", "6001"),)
_USB_SYSFS_ROOT = USB_SYSFS_ROOT


def _find_usb_device_sysfs(sysfs_root=_USB_SYSFS_ROOT, ids=DMX_USB_IDS):
    """Return "vvvv:pppp" for the first enumerated USB device matching `ids`
    under `sysfs_root` (each entry holding idVendor / idProduct files), else None.

    QLC+ claims the FT232 through libftdi, which detaches ftdi_sio, so
    /dev/ttyUSB* is gone in normal operation while the device itself is
    still enumerated. That makes the USB ids the reliable presence signal.
    """
    wanted = {(v.lower(), p.lower()) for v, p in ids}
    try:
        entries = sorted(os.listdir(sysfs_root))
    except OSError:
        return None
    for name in entries:
        base = os.path.join(sysfs_root, name)
        try:
            with open(os.path.join(base, "idVendor")) as fh:
                vid = fh.read().strip().lower()
            with open(os.path.join(base, "idProduct")) as fh:
                pid = fh.read().strip().lower()
        except OSError:
            continue
        if (vid, pid) in wanted:
            return f"{vid}:{pid}"
    return None


def _count_usb_devices_sysfs(sysfs_root=None, ids=DMX_USB_IDS) -> int:
    """How many enumerated USB devices match *ids*. The ENTTEC's id is the
    stock FT232's, which USB-serial cables and Arduino clones share (#483)."""
    wanted = {(v.lower(), p.lower()) for v, p in ids}
    sysfs_root = sysfs_root or _USB_SYSFS_ROOT
    try:
        entries = os.listdir(sysfs_root)
    except OSError:
        return 0
    count = 0
    for name in entries:
        base = os.path.join(sysfs_root, name)
        try:
            with open(os.path.join(base, "idVendor")) as fh:
                vid = fh.read().strip().lower()
            with open(os.path.join(base, "idProduct")) as fh:
                pid = fh.read().strip().lower()
        except OSError:
            continue
        count += (vid, pid) in wanted
    return count


def _tty_usb_id(dev, tty_sysfs_root=None):
    """ "vvvv:pppp" of the USB device behind a serial node such as
    /dev/ttyUSB0, or None. Walks up from the tty's sysfs device to the first
    folder that has idVendor / idProduct."""
    tty_sysfs_root = tty_sysfs_root or HOST.tty_sysfs_root
    if not tty_sysfs_root:
        return None
    try:
        base = os.path.realpath(os.path.join(tty_sysfs_root, os.path.basename(dev), "device"))
    except OSError:
        return None
    for _ in range(6):
        try:
            with open(os.path.join(base, "idVendor")) as fh:
                vid = fh.read().strip().lower()
            with open(os.path.join(base, "idProduct")) as fh:
                pid = fh.read().strip().lower()
            return f"{vid}:{pid}"
        except OSError:
            parent = os.path.dirname(base)
            if parent == base:
                return None
            base = parent
    return None


def _dmx_serial_node(devices=None, usb_id_fn=_tty_usb_id, ids=DMX_USB_IDS):
    """The /dev node of a USB DMX adapter the kernel's serial driver holds,
    or None. Other serial devices (a MIDI or Arduino board) don't count."""
    wanted = {f"{v.lower()}:{p.lower()}" for v, p in ids}
    for dev in (HOST.dmx_tty_devices() if devices is None else devices):
        if usb_id_fn(dev) in wanted:
            return dev
    return None


_dmx_adapter_cache = {"at": 0.0, "state": None}
DMX_ADAPTER_CACHE_S = 5.0


def _dmx_adapter_state(now=None, on_error=None) -> dict:
    """{"held": True | False | None, "device": node or None}: whether QLC+
    still holds the USB DMX adapter (output_patch.adapter_held). Kept for a
    few seconds: Show mode asks on a timer."""
    now = time.monotonic() if now is None else now
    cached = _dmx_adapter_cache["state"]
    if cached is not None and now - _dmx_adapter_cache["at"] < DMX_ADAPTER_CACHE_S:
        return cached
    state = {"held": None, "device": None}
    try:
        if not MOCK_DMX and not OUTPUT_PREVIEW and HOST.can("qlc_restart"):
            try:
                workspace = WORKSPACE_PATH.read_bytes()
            except OSError:
                workspace = None
            connected = _qlc_ws is not None and not getattr(_qlc_ws, "closed", False)
            since = _qlc_ws_connected_at
            node = _dmx_serial_node()
            state = {"device": node, "held": output_patch.adapter_held(
                patched=output_patch.uses_usb_adapter(output_patch.read_universes(workspace)),
                qlc_connected_s=(now - since) if connected and since is not None else None,
                serial_node=node)}
            # With two devices of that id, the serial node may be the other
            # one's (a USB-serial cable, a second adapter) while QLC+ holds
            # the real adapter: "lost" would be a false alarm, and Reconnect
            # would restart a working QLC+. Say "can't tell" (#483).
            several = _count_usb_devices_sysfs()
            if state["held"] is False and several > 1:
                state = {"device": node, "held": None, "several": several}
    except Exception as e:
        # on_error: a caller in the thread pool, which must not log (logging
        # takes green locks); it reports the error on the hub itself.
        (on_error or (lambda msg: log.warning("dmx_adapter_check_failed", error=msg)))(f"{type(e).__name__}: {e}")
    _dmx_adapter_cache.update(at=now, state=state)
    return state


_LSUSB_ID_RE = re.compile(r"\bID\s+([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\b")


def _count_dmx_usb_lsusb(lsusb_text, ids=DMX_USB_IDS):
    """Count `lsusb` lines whose "ID vvvv:pppp" matches a DMX interface id.

    Matches by id rather than by name: lsusb names the ENTTEC's chip
    "Future Technology Devices International, Ltd FT232 Serial (UART) IC".
    """
    wanted = {(v.lower(), p.lower()) for v, p in ids}
    count = 0
    for line in (lsusb_text or "").splitlines():
        m = _LSUSB_ID_RE.search(line)
        if m and (m.group(1).lower(), m.group(2).lower()) in wanted:
            count += 1
    return count


def _healthz_status(
    qlc_ws=_HEALTHZ_UNSET,
    last_dmx_ts=_HEALTHZ_UNSET,
    workspace_path=None,
    dmx_device_glob=None,
    dmx_readable_fn=None,
    now=None,
    usb_sysfs_root=None,
    qlc_timeouts=None,
    qlc_loop_restarts=None,
    dmx_adapter=None,
):
    """Aggregate health of all subsystems. Returns (payload_dict, all_critical_ok).

    All parameters are injectable for unit testing; defaults pull from live globals.
    dmx_readable_fn: optional callable(path) -> bool; defaults to os.access(path, os.R_OK).
    qlc_timeouts: consecutive QLC+ calls that never completed. A connected
    WebSocket on a wedged loop still looks "connected", so this is what
    actually shows the bridge has stopped working.
    """
    if qlc_ws is _HEALTHZ_UNSET:
        qlc_ws = _qlc_ws
    # None (not the sentinel) means "read live": tests reload app.py, which
    # mints a new _HEALTHZ_UNSET that old default args no longer match.
    if qlc_timeouts is None:
        qlc_timeouts = _qlc_consecutive_timeouts
    if qlc_loop_restarts is None:
        qlc_loop_restarts = _qlc_loop_restarts
    if last_dmx_ts is _HEALTHZ_UNSET:
        last_dmx_ts = _last_dmx_write_ts
    if workspace_path is None:
        workspace_path = WORKSPACE_PATH
    if now is None:
        now = time.time()
    if dmx_readable_fn is None:
        dmx_readable_fn = _dmx_device_readable

    ws_ok = False
    try:
        if qlc_ws is not None and not getattr(qlc_ws, "closed", False):
            ws_ok = True
    except Exception:
        pass

    dmx_device = None
    try:
        devices = (
            dmx_device_glob
            if dmx_device_glob is not None
            else HOST.dmx_tty_devices()
        )
        if devices:
            dev = devices[0]
            dmx_device = dev if dmx_readable_fn(dev) else None
    except Exception:
        pass
    if dmx_device is None:
        # No tty node is normal while QLC+ holds the FT232 via libftdi;
        # fall back to "is the ENTTEC enumerated on USB?".
        try:
            usb_id = _find_usb_device_sysfs(usb_sysfs_root or HOST.usb_sysfs_root)
            if usb_id:
                dmx_device = f"usb:{usb_id}"
        except Exception:
            pass

    dmx_age = None
    if last_dmx_ts is not None:
        dmx_age = round(now - last_dmx_ts, 1)

    workspace_ok = False
    try:
        if workspace_path.exists():
            ET.parse(str(workspace_path))
            workspace_ok = True
    except Exception:
        pass

    bridge_ok = qlc_timeouts < QLC_WEDGE_TIMEOUTS

    payload = {
        "flask": True,
        "qlc_ws": ws_ok,
        "qlc_bridge_ok": bridge_ok,
        "qlc_consecutive_timeouts": qlc_timeouts,
        "qlc_loop_restarts": qlc_loop_restarts,
        "dmx_device": dmx_device or False,
        # False: QLC+ lost the adapter to a replug and sends to nothing (#478).
        # Not part of the 200/503 verdict: a deploy must not fail on a cable.
        "dmx_adapter_held": (_dmx_adapter_state() if dmx_adapter is None else dmx_adapter)["held"],
        "last_dmx_write_age_s": dmx_age,
        "workspace_loaded": workspace_ok,
    }

    all_ok = ws_ok and workspace_ok and bridge_ok
    return payload, all_ok


@app.route("/healthz", methods=["GET"])
def healthz():
    """Deep health endpoint. 200 = all critical checks green, 503 = any red."""
    payload, all_ok = _healthz_status()
    return jsonify(payload), 200 if all_ok else 503


SSE_HEARTBEAT_S = 15.0
# How often a quiet stream looks whether the server is stopping.
SSE_STOP_POLL_S = 1.0
# Whether the server is shutting down; gunicorn.conf.py's post_worker_init
# points it at the worker (alive goes false on SIGTERM).
_stream_stop_check = [lambda: False]


def set_stream_stop_check(check) -> None:
    """Tell open event streams how to see that the server is stopping:
    *check()* is true from then on."""
    _stream_stop_check[0] = check


def _sse_stream(q, allowed, heartbeat, *, stopping=None, heartbeat_s=SSE_HEARTBEAT_S,
                poll_s=SSE_STOP_POLL_S, clock=time.monotonic):
    """SSE frames from subscriber queue *q* until the server stops.

    A heartbeat (service_status, from *heartbeat()*) goes out after
    *heartbeat_s* without an event: it keeps proxies from closing the
    connection, and it is the write that finds a client that has gone, so the
    caller's finally unsubscribes. The queue is read in *poll_s* slices, so
    on shutdown the stream ends within one: gunicorn waits for open requests
    before the worker exits, and a stream that never ended held every restart
    up for the whole graceful timeout."""
    stopping = stopping or (lambda: _stream_stop_check[0]())
    quiet_since = clock()
    while not stopping():
        try:
            envelope = q.get(timeout=poll_s)
        except queue.Empty:
            if clock() - quiet_since >= heartbeat_s:
                quiet_since = clock()
                yield format_sse("service_status", heartbeat())
            continue
        quiet_since = clock()
        if allowed is None or envelope["type"] in allowed:
            yield format_sse(envelope["type"], envelope["data"])


def _sse_heartbeat() -> dict:
    return {
        "uptime_s": round(time.time() - START_TIME),
        "qlc_connected": _qlc_ws is not None and not getattr(_qlc_ws, "closed", False),
    }


@app.route("/api/events", methods=["GET"])
def sse_events():
    """Server-Sent Events stream for real-time rig state changes.

    Optional query param:
        ?filter=scenes,channels,groups,qlc,status,audio,effects,flash,master,chases,cues
    Omit *filter* (or leave empty) to receive all event types; event_bus.py
    says which types each word selects.

    Event types:
        channel_change  — {channels: [{channel, value}, ...]}
        scene_activated — {scene_id, scene_name}
        group_modified  — {group_name, action: created|updated|deleted}
        qlc_disconnect  — {url}
        qlc_reconnect   — {url}
        service_status  — {uptime_s, qlc_connected}  (heartbeat, ≤15 s)
        audio_state / audio_level / audio_bpm / audio_onset — the mic, with
            ?filter=audio (audio_state is sent once on connect)
        effects / effects_speed — ?filter=effects
        flash_state     — ?filter=flash
        grand_master    — {value, percent}, ?filter=master
        chase_started / chase_stopped — {chase_id, chase_name}, ?filter=chases
        cue_stack / cue_stack_modified — ?filter=cues
    """
    allowed = parse_filter(request.args.get("filter"))

    @stream_with_context
    def _generate():
        # The bus does the filtering: a stream that only wants scene events
        # isn't woken ten times a second by the mic's levels, and it falls
        # idle, so the heartbeat below goes out and finds a closed client.
        q = EVENT_BUS.subscribe(types=allowed)
        try:
            # An SSE comment straight away, so the headers go out and the
            # client knows it's connected before the first event or heartbeat.
            yield ": connected\n\n"
            if allowed is not None and "audio_state" in allowed:
                yield format_sse("audio_state", _audio_engine.get_state())
            yield from _sse_stream(q, allowed, _sse_heartbeat)
        except GeneratorExit:
            pass
        finally:
            EVENT_BUS.unsubscribe(q)

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return Response(_generate(), mimetype="text/event-stream", headers=headers)


@app.route("/api/status", methods=["GET"])
def get_status():
    """Get detailed multi-service health status"""
    import time as _time

    services = {}

    # 1. AI Provider
    ai_ok = False
    ai_detail = ""
    ai_latency = None
    if AI_PROVIDER == "ollama":
        try:
            t0 = _time.time()
            import requests as _req
            r = _req.get("http://localhost:11434/api/tags", timeout=3)
            ai_latency = round((_time.time() - t0) * 1000)
            ai_ok = r.status_code == 200
            ai_detail = "running" if ai_ok else f"HTTP {r.status_code}"
        except Exception as e:
            ai_detail = str(e)
    elif AI_PROVIDER in ("openai", "anthropic"):
        ai_ok = bool(AI_API_KEY)
        ai_detail = "key configured" if ai_ok else "API key missing"
    else:
        ai_detail = f"unknown provider: {AI_PROVIDER}"

    services["ai"] = {
        "name": f"AI ({AI_PROVIDER})",
        "ok": ai_ok,
        "detail": ai_detail,
        "model": AI_MODEL,
        "latency_ms": ai_latency,
    }
    ai_provider, ai_model = AI_PROVIDER, AI_MODEL
    # An extension's provider that would answer next takes the .env one's place.
    if _extension_ai_providers():
        first = next((p for p in _ai_chain("command") if p.is_available()), None)
        if first is not None and not first.builtin:
            ai_provider, ai_model = first.id, _ai_model(first, "command")
            services["ai"] = {"name": f"AI ({first.label})", "ok": True, "detail": "available",
                              "model": ai_model, "latency_ms": None}

    # 2. QLC+ WebSocket health. Inspect our persistent connection rather than
    # opening a fresh TCP probe — under load, QLC+ may not accept new TCP
    # connections within a tight timeout even though the existing WebSocket
    # is fully functional. Report the persistent connection's live state.
    ws_ok = False
    ws_detail = "unknown"
    try:
        if MOCK_DMX:
            ws_ok = True
            ws_detail = "connected (mock)"
        elif _qlc_ws is None:
            ws_detail = "not connected (will reconnect on next command)"
        elif getattr(_qlc_ws, "closed", False):
            ws_detail = "closed (will reconnect on next command)"
        else:
            ws_ok = True
            ws_detail = f"connected at {QLC_WS_URL}"
    except Exception as e:
        ws_detail = f"check failed: {e}"
    services["qlc_ws"] = {
        "name": "QLC+ WebSocket",
        "ok": ws_ok,
        "detail": ws_detail,
        "url": QLC_WS_URL if not MOCK_DMX else "mock",
    }

    # 3. QLC+ Service
    qlc_running = False
    qlc_detail = "unknown"
    try:
        qlc_running, qlc_detail = _qlc_service_status()
    except Exception:
        qlc_detail = "check failed"

    services["qlc_service"] = {
        "name": "QLC+ Service",
        "ok": qlc_running,
        "detail": qlc_detail,
    }

    # 4. Workspace file
    ws_exists = WORKSPACE_PATH.exists()
    services["workspace"] = {
        "name": "Workspace",
        "ok": ws_exists,
        "detail": str(WORKSPACE_PATH) if ws_exists else "file not found",
        "path": str(WORKSPACE_PATH),
    }

    overall_ok = all(s["ok"] for s in services.values())

    return jsonify({
        # Legacy fields for backward compat
        "qlc_running": qlc_running,
        "workspace": str(WORKSPACE_PATH),
        "workspace_exists": ws_exists,
        "ai_provider": ai_provider,
        "ai_model": ai_model,
        # New rich status
        "ok": overall_ok,
        "services": services,
        "is_local": HOST.is_local,
        "host": HOST.name,
        "capabilities": HOST.capabilities(),
        "output": OUTPUT,
        "log_sources": list(HOST.log_sources) if HOST.can("logs") else [],
        **({"qlc_process": HOST.qlc_process()} if HOST.qlc_process() else {}),
        "active_workspace": _active_workspace_name(),
        "workspace_count": len(_list_workspace_files()),
    })


@app.route("/api/templates", methods=["GET"])
def list_templates():
    """List available templates"""
    templates = [
        {"name": "youtube-studio", "description": "Bright neutral white for video recording"},
        {"name": "party", "description": "Vibrant alternating colors"},
        {"name": "ambient", "description": "Soft warm glow"},
        {"name": "spotlight", "description": "Single fixture at full"},
        {"name": "work-light", "description": "Bright neutral white"},
        {"name": "warm-white", "description": "Warm white (2700K-3000K)"},
        {"name": "cool-white", "description": "Cool white (5000K-6500K)"}
    ]

    return jsonify({"templates": templates})


@app.route("/api/scenes", methods=["GET"])
def list_scenes():
    """List existing scene functions from the loaded workspace, each with a swatch URI."""
    try:
        root = _workspace_root() if WORKSPACE_PATH.exists() else None
        scenes = get_workspace_scenes(root=root)
        fixtures = get_workspace_fixtures(root=root) if root is not None else []
        try:
            mtime = WORKSPACE_PATH.stat().st_mtime
        except OSError:
            mtime = 0.0

        engine = _engine_element(root) if root is not None else None
        elems_by_id = dict(_iter_scene_functions(engine)) if engine is not None else {}

        for s in scenes:
            try:
                elem = elems_by_id.get(s["id"])
                s["swatch"] = _get_scene_swatch(s["id"], elem, mtime, fixtures=fixtures) if elem is not None else None
                s["colors"] = _get_scene_colors(s["id"], elem, mtime, fixtures=fixtures) if elem is not None else []
            except Exception:
                s["swatch"] = None
                s["colors"] = []
            s["fade_ms"] = _scene_fade_in_ms(elem) if elem is not None else 0
        return jsonify({"scenes": scenes})
    except Exception as e:
        return jsonify({"error": str(e), "scenes": []}), 500


@app.route("/api/scenes/<path:scene_id>/activate", methods=["POST"])
def activate_scene(scene_id):
    """Apply an existing workspace scene live.

    Optional body {"fade_ms": 3000} (or "fade": "3s") crossfades to it; by
    default the scene's own fade-in time is used, and 0 snaps."""
    body = request.get_json(silent=True) or {}
    raw = body.get("fade_ms", body.get("fade")) if isinstance(body, dict) else None
    fade_ms = None
    if raw not in (None, ""):
        fade_ms = _parse_time_ms(raw)
        if fade_ms is None or fade_ms < 0 or fade_ms > cue_stack.MAX_TIME_MS:
            return jsonify({"success": False, "error": "fade_ms must be a time from 0 to 1 hour"}), 400
    try:
        result = apply_existing_scene_live(scene_id, fade_ms)
        status = 200 if result["success"] else 404
        return jsonify({
            "success": result["success"],
            "action": {
                "action": "activate_scene",
                "parameters": {"scene": scene_id},
                "explanation": result["output"] if result["success"] else result["error"],
            },
            "output": result.get("output", ""),
            "error": result.get("error", "") if not result["success"] else "",
        }), status
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


def _blind_values(raw) -> tuple[dict | None, str | None]:
    """Levels edited blind (the Console's Blind mode) instead of the live
    output: {"channel": level}. Returns (None, None) when not given."""
    if raw in (None, {}):
        return None, None
    values, err = palettes.clean_values(raw)
    if err:
        return None, f"values: {err}"
    return {int(ch): v for ch, v in values.items()}, None


@app.route("/api/scenes/save", methods=["POST"])
def save_scene():
    """Save a scene to the workspace permanently.

    Accepts either:
      - scene_xml: raw QLC+ scene XML to inject directly
      - snapshot: true — captures the current live channel state as a new scene

    Required: name (the scene name to save as)
    Optional: path (folder path within QLC+, e.g. "AI Generated")
    """
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"success": False, "error": "Send a JSON object"}), 400
    name = _text_field(data, "name")
    if not name:
        return jsonify({"success": False, "error": "Scene name is required"}), 400
    scene_xml = _text_field(data, "scene_xml")
    snapshot = data.get("snapshot", False)
    path = _text_field(data, "path", "AI Generated")
    if scene_xml:
        err = scene_xml_error(scene_xml)
        if err:
            return jsonify({"success": False, "error": err}), 400

    try:
        if not scene_xml and snapshot:
            # Build scene XML from current live channel values
            scene_xml = _snapshot_current_state_as_xml(name, path)
        elif not scene_xml and not snapshot:
            return jsonify({
                "success": False,
                "error": "Provide scene_xml or set snapshot=true"
            }), 400

        # If scene_xml was provided but doesn't have the right Name, patch it
        if scene_xml and name:
            scene_xml = _patch_scene_name(scene_xml, name, path)

        # Inject into workspace
        if not WORKSPACE_PATH.exists():
            return jsonify({"success": False, "error": "Workspace file not found"}), 500

        with _WORKSPACE_LOCK:
            next_id = get_next_scene_id()
            success = _inject_scene_into_workspace(scene_xml, next_id)

        if success:
            return jsonify({
                "success": True,
                "scene": {"id": next_id, "name": name, "path": path},
                "message": f"Scene '{name}' saved (ID {next_id})",
            })
        else:
            return jsonify({"success": False, "error": "Failed to inject scene into workspace"}), 500

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/scenes/snapshot", methods=["POST"])
def snapshot_scene():
    """Capture the current live channel state as a new saved scene.

    Body: { "name": "My Scene Name", "path": "AI Generated",
            "values": {"1": 255, ...} }   # optional: levels edited blind, not the live output
    """
    data = request.get_json(silent=True) or {}
    name = _text_field(data, "name")
    if not name:
        return jsonify({"success": False, "error": "Scene name is required"}), 400
    path = _text_field(data, "path", "AI Generated")
    try:
        blind, err = _blind_values(data.get("values"))
        if err:
            return jsonify({"success": False, "error": err}), 400

        scene_xml = _snapshot_current_state_as_xml(name, path, values=blind)
        if not scene_xml:
            return jsonify({"success": False, "error": "Could not read current channel values"}), 500

        with _WORKSPACE_LOCK:
            next_id = get_next_scene_id()
            success = _inject_scene_into_workspace(scene_xml, next_id)

        if success:
            return jsonify({
                "success": True,
                "scene": {"id": next_id, "name": name, "path": path},
                "message": f"Snapshot saved as '{name}' (ID {next_id})",
            })
        else:
            return jsonify({"success": False, "error": "Failed to inject scene into workspace"}), 500

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


def _snapshot_current_state_as_xml(name: str, path: str = "AI Generated", values: dict | None = None) -> str:
    """Build a QLC+ scene XML from the current live channel values (or the
    given {channel: level}, e.g. a look edited blind)."""
    fixtures = get_workspace_fixtures()
    if values is None:
        values = get_current_channel_values()
    if not values:
        return ""

    fixture_vals = []
    for fixture in fixtures:
        pairs = []
        for offset in range(fixture["channels"]):
            abs_ch = fixture["universe"] * 512 + fixture["address"] + offset + 1
            val = values.get(abs_ch, 0)
            # QLC+ reads FixtureVal channels 0-based. Writing them 1-based shifts
            # every value up one channel when QLC+ itself plays the scene.
            pairs.append(f"{offset},{val}")
        if pairs:
            fixture_vals.append(
                f'  <FixtureVal ID="{fixture["id"]}">{",".join(pairs)}</FixtureVal>'
            )

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE Function>\n'
        f'<Function Type="Scene" Name="{_xml_escape(name)}" Path="{_xml_escape(path)}">\n'
        '  <Speed FadeIn="0" FadeOut="0" Duration="0"/>\n'
        + "\n".join(fixture_vals) + "\n"
        '</Function>'
    )
    return xml


_SCENE_XML_CHILDREN = {"Speed", "FixtureVal", "ChannelGroupsVal"}


def scene_xml_error(scene_xml: str) -> str | None:
    """Why *scene_xml* can't go into the workspace as a scene, or None. It
    is appended to the show file as given, so it has to be one
    <Function Type="Scene"> holding only what a scene holds: anything else
    (a script, a chaser, a second copy of a fixture) would be loaded by QLC+
    as part of the show. Pure."""
    try:
        root = _parse_scene_xml(scene_xml)
    except ET.ParseError as e:
        return f"scene_xml is not valid XML: {e}"
    tag = root.tag.rsplit("}", 1)[-1]
    if tag != "Function":
        return f"scene_xml must be a QLC+ <Function Type=\"Scene\"> element, not <{tag}>"
    if root.get("Type") != "Scene":
        return f"scene_xml must be a scene (Type=\"Scene\"), not Type=\"{root.get('Type') or ''}\""
    if root.get("Name") is None:
        return "scene_xml: the scene needs a Name"
    for child in root:
        tag = child.tag.rsplit("}", 1)[-1] if isinstance(child.tag, str) else "comment"
        if tag not in _SCENE_XML_CHILDREN or len(child):
            return f"scene_xml: <{tag}> does not belong in a scene"
        if tag != "FixtureVal":
            continue
        try:
            if int(child.get("ID", "")) < 0:
                raise ValueError
            pairs = [int(v) for v in (child.text or "").split(",") if v.strip()]
        except ValueError:
            return "scene_xml: FixtureVal needs a fixture ID and channel,value numbers"
        bad_channel = any(not 0 <= ch <= 512 for ch in pairs[0::2])
        if len(pairs) % 2 or bad_channel or any(not 0 <= v <= 255 for v in pairs[1::2]):
            return "scene_xml: FixtureVal holds channel,value pairs: channels up to 512, values 0 to 255"
    return None


def channel_request(data) -> tuple[tuple | None, str | None]:
    """(fixture_id, channel offset, value) from a /api/channel body, or an
    error. Whole numbers only (True is not 1): fixture id and channel from 0,
    value 0 to 255. Pure."""
    if not isinstance(data, dict):
        return None, "Send a JSON object"
    if data.get("fixture_id") is None or data.get("value") is None:
        return None, "Missing fixture_id or value"
    out = []
    for key, top in (("fixture_id", None), ("channel", 511), ("value", 255)):
        raw = data.get(key, 0)
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            return None, f"{key} must be a whole number"
        try:
            num = float(raw)
        except ValueError:
            return None, f"{key} must be a whole number"
        if num != num or num != int(num) or num < 0 or (top is not None and num > top):
            return None, f"{key} must be a whole number from 0" + (f" to {top}" if top is not None else "")
        out.append(int(num))
    return tuple(out), None


def _patch_scene_name(scene_xml: str, name: str, path: str) -> str:
    """Ensure the scene XML has the correct Name and Path attributes."""
    import re
    # Replace Name attribute
    scene_xml = re.sub(
        r'Name="[^"]*"',
        f'Name="{_xml_escape(name)}"',
        scene_xml,
        count=1,
    )
    # Add or replace Path attribute
    if 'Path="' in scene_xml:
        scene_xml = re.sub(
            r'Path="[^"]*"',
            f'Path="{_xml_escape(path)}"',
            scene_xml,
            count=1,
        )
    else:
        scene_xml = scene_xml.replace(
            'Type="Scene"',
            f'Type="Scene" Path="{_xml_escape(path)}"',
            1,
        )
    return scene_xml


def _xml_escape(text: str) -> str:
    """Escape text for use in XML attributes."""
    return (text
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&apos;"))


def _normalize_scene_fixture_vals(scene_root, fixtures=None) -> int:
    """Rewrite every <FixtureVal> in a scene to QLC+'s native 0-based channels.

    Scenes arrive from several writers (AI generation, MCP/API clients, templates) and some
    historically used 1-based channels, which QLC+ misreads: values land one channel too high
    and the last one falls off the end of the fixture. The base is decided per fixture by
    _decode_fixture_val_pairs (a 0 means 0-based; the fixture's channel count means 1-based;
    otherwise the data is ambiguous and left alone). Returns how many FixtureVals changed.
    """
    if fixtures is None:
        fixtures = get_workspace_fixtures()
    by_id = {str(f["id"]): f for f in fixtures}
    changed = 0
    for fixture_val in _find_children(scene_root, "FixtureVal"):
        fixture = by_id.get(str(fixture_val.get("ID")))
        if not fixture or not fixture_val.text:
            continue
        parts = [p.strip() for p in fixture_val.text.split(",") if p.strip() != ""]
        try:
            pairs = [(int(parts[i]), int(parts[i + 1])) for i in range(0, len(parts) - 1, 2)]
        except ValueError:
            continue
        if not pairs:
            continue
        decoded = _decode_fixture_val_pairs(pairs, int(fixture.get("channels", 0)))
        if decoded != pairs:
            fixture_val.text = ",".join(f"{ch},{val}" for ch, val in decoded)
            changed += 1
    return changed


def _parse_scene_xml(scene_xml: str):
    """The root element of a scene's XML (its <!DOCTYPE Function> line, if
    any, dropped). Raises ET.ParseError."""
    text = scene_xml.strip()
    if "<!DOCTYPE" in text:
        text = text.split("<!DOCTYPE Function>")[-1].strip()
    return ET.fromstring(text)


def _inject_scene_into_workspace(scene_xml: str, scene_id: int) -> bool:
    """Inject scene XML into the workspace file's Engine element.

    Uses Python XML manipulation directly (no external scripts needed).
    """
    try:
        with _WORKSPACE_LOCK:
            tree = ET.parse(WORKSPACE_PATH)
            root = tree.getroot()
            engine = _engine_element(root)
            if engine is None:
                print("Error: No Engine element in workspace")
                return False

            scene_root = _parse_scene_xml(scene_xml)

            # Set the ID attribute
            scene_root.set("ID", str(scene_id))

            # Store channels in QLC+'s native 0-based form whatever the writer used
            _normalize_scene_fixture_vals(scene_root, get_workspace_fixtures(root))

            # Append to Engine
            engine.append(scene_root)

            # Write back
            _atomic_write_tree(tree)
        return True
    except Exception as e:
        print(f"Error injecting scene: {e}")
        return False


@app.route("/api/groups", methods=["GET"])
def list_groups():
    """List fixture groups"""
    try:
        # The active workspace's groups, the same file every save writes to.
        groups_dict = _load_groups()
        groups = []
        for group_name, group_info in groups_dict.items():
            groups.append({
                "name": group_name,
                "fixtures": _normalize_fixture_ids(group_info.get("fixtures", [])),
                "description": group_info.get("description", "")
            })

        return jsonify({"groups": groups})
    except Exception as e:
        return jsonify({"error": str(e), "groups": []}), 500


@app.route("/api/groups/<group_name>/template", methods=["POST"])
def apply_group_template(group_name):
    """Apply a template to a specific fixture group"""
    try:
        data = request.get_json(silent=True) or {}
        template = data.get("template")

        if not template:
            return jsonify({"success": False, "error": "Template name required"}), 400

        # Validate template against known whitelist (audit item #5)
        if template not in scene_templates.TEMPLATES:
            return jsonify({
                "success": False,
                "error": f"Unknown template: {template}. Valid: {sorted(scene_templates.TEMPLATES)}",
            }), 400

        # If local, apply the template scene immediately with no QLC+ restart.
        if HOST.is_local and WORKSPACE_PATH.exists():
            result = _template_scene(template, group_name)
            if result["success"]:
                apply_result = apply_scene_xml_live(result.pop("scene_xml"))
                result["success"] = apply_result["success"]
                result["output"] = f"{result['output']}\n{apply_result['output']}".strip()
                result["error"] = apply_result["error"]
        else:
            safe_name = group_name.replace("'", "'\\''")
            result = _run_lightsctl(f"group-template '{safe_name}' {template}")

        success = result["success"]
        return jsonify({
            "success": success,
            "action": {"action": "apply_template", "explanation": f"Applied {template} to {group_name}",
                       "parameters": {"template": template, "group": group_name}},
            "output": result.get("output", ""),
            "error": result.get("error", "") if not success else "",
            "log": result.get("error", "") if success else "",
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/fixtures", methods=["GET"])
def list_fixtures():
    """List all fixtures from workspace, with resolved per-channel info.

    Each fixture now includes a `channel_info` array with the channel's
    name, offset, role, preset, group, and colour metadata sourced from
    the QLC+ .qxf fixture definitions when available.
    """
    try:
        fixtures = get_workspace_fixtures()
        # Every fixture carries its stage label ("" when none). With
        # ?order=stage they come left to right as placed on the Stage plan,
        # unplaced ones after; otherwise by QLC+ id.
        layout = _load_stage_layout()
        if request.args.get("order") == "stage":
            fixtures = stage_names.stage_ordered(fixtures, layout)
        else:
            fixtures = stage_names.with_labels(fixtures, layout)
        for fixture in fixtures:
            fixture["channel_info"] = _fixture_channels_info(fixture)
        return jsonify({"fixtures": fixtures})
    except Exception as e:
        return jsonify({"error": str(e), "fixtures": []}), 500


@app.route("/api/fixture_channels/<int:fixture_id>", methods=["GET"])
def fixture_channels(fixture_id):
    """Return resolved channel info for a single fixture.

    Reads the fixture's .qxf definition (manufacturer + model + mode) and
    returns each channel's offset, name, role, preset, group, and colour.
    Useful for the UI to render correct labels and color hints.
    """
    try:
        fixtures = get_workspace_fixtures()
        match = next((f for f in fixtures if str(f["id"]) == str(fixture_id)), None)
        if match is None:
            return jsonify({"error": f"Fixture {fixture_id} not found"}), 404
        return jsonify({
            "fixture": {
                "id": match["id"],
                "name": match["name"],
                "manufacturer": match["manufacturer"],
                "model": match["model"],
                "mode": match["mode"],
                "channels": match["channels"],
            },
            "channel_info": _fixture_channels_info(match),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/fixture_definitions/reload", methods=["POST"])
def reload_fixture_definitions():
    """Force reload of cached .qxf fixture definitions from disk."""
    try:
        count = fixture_definitions.reload_definitions()
        return jsonify({"success": True, "indexed": count})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ----------------------------------------------------------------------------
# Fixture profile editor — QLC+ .qxf files in the user fixtures folder (see
# qxf.py and fixture_profiles.py), plus a live test of one channel
# ----------------------------------------------------------------------------

_fixture_profile_lock = threading.Lock()   # one save/delete at a time


def _profile_error(message: str, status: int = 400, **extra):
    return jsonify({"success": False, "error": message, **extra}), status


def _profile_patched(profile: dict) -> list:
    return [f["name"] for f in fixture_profiles.patched(
        get_workspace_fixtures(), profile["manufacturer"], profile["model"])]


def _profile_detail(profile_id: str, profile: dict) -> dict:
    fixtures = get_workspace_fixtures()
    return {
        "success": True, "id": profile_id, "profile": profile, "issues": qxf.validate(profile),
        "patched": [f["name"] for f in fixture_profiles.patched(fixtures, profile["manufacturer"], profile["model"])],
        "patch_warnings": fixture_profiles.patch_warnings(profile, fixtures),
        "overrides_library": fixture_definitions.library_definition(
            profile["manufacturer"], profile["model"]) is not None,
    }


def _profile_store(profile: dict, profile_id: str | None = None, *, allow_invalid: bool = False):
    """Check a profile and save it over *profile_id* (None: a new file).
    Returns the route's response. *allow_invalid*: a copy of a library file
    with faults of its own is saved so the editor can fix them."""
    errors = qxf.errors(qxf.validate(profile))
    if errors and not allow_invalid:
        return _profile_error(errors[0]["message"], issues=errors)
    base = fixture_definitions.USER_FIXTURE_DIR
    with _fixture_profile_lock:
        if fixture_profiles.find(base, profile["manufacturer"], profile["model"], exclude=profile_id):
            return _profile_error(
                f"You already have a profile for {profile['manufacturer']} {profile['model']}", 409)
        try:
            saved_id = fixture_profiles.write(base, profile, profile_id)
        except OSError as e:
            return _profile_error(f"Couldn't save the profile: {e.strerror or e}", 500)
    _fixture_definitions_changed()
    return jsonify(_profile_detail(saved_id, profile))


def _fixture_definitions_changed() -> None:
    fixture_definitions.reload_user_definitions()
    _bust_scene_swatch_cache()
    _show_changed(show_snapshot.FIXTURE_PREFIX)


@app.route("/api/fixture_profiles", methods=["GET"])
def list_fixture_profiles():
    """The user's own fixture definitions, and the options a profile can use."""
    base = fixture_definitions.USER_FIXTURE_DIR
    profiles, unreadable = fixture_profiles.listing(base)
    previous = fixture_profiles.backups(base)
    fixtures = get_workspace_fixtures()
    for entry in profiles:
        entry["patched"] = [f["name"] for f in fixture_profiles.patched(
            fixtures, entry["manufacturer"], entry["model"])]
        entry["restorable"] = entry["id"] in previous
    for entry in unreadable:
        entry["restorable"] = entry["id"] in previous
    return jsonify({
        "profiles": profiles, "unreadable": unreadable, "deleted": fixture_profiles.deleted_listing(base),
        "folder": str(base),
        "options": {"types": qxf.TYPES, "groups": qxf.GROUPS, "colours": qxf.COLOURS,
                    "channel_presets": qxf.CHANNEL_PRESETS, "capability_presets": qxf.CAPABILITY_PRESETS,
                    "resources": qxf.RESOURCES, "colour_names": qxf.QT_COLOUR_NAMES,
                    "connectors": qxf.CONNECTORS},
    })


@app.route("/api/fixture_profiles/library", methods=["GET"])
def search_fixture_library():
    """Search the definitions QLC+ ships: ?q=chauvet slimpar"""
    query = (request.args.get("q") or "").strip()
    if len(query) < 2:
        return jsonify({"fixtures": []})
    return jsonify({"fixtures": fixture_profiles.search(fixture_definitions.library_definitions(), query)})


@app.route("/api/fixture_profiles/gobos", methods=["GET"])
def list_gobos():
    """The gobo images QLC+ ships, by the name a capability's Res1 uses."""
    folder = fixture_profiles.gobo_folder(fixture_definitions.SYSTEM_FIXTURE_DIR)
    return jsonify({"gobos": fixture_profiles.gobos(folder)})


@app.route("/api/fixture_profiles/gobos/<path:name>", methods=["GET"])
def get_gobo(name):
    """One gobo image, for the editor's preview; only images inside the folder."""
    path = fixture_profiles.gobo_path(fixture_profiles.gobo_folder(fixture_definitions.SYSTEM_FIXTURE_DIR), name)
    if path is None:
        return _profile_error("No such gobo", 404)
    response = send_file(path, max_age=86400)
    # An SVG opened on its own is a page; let it draw, never run anything.
    response.headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return response


@app.route("/api/fixture_profiles/files/<path:profile_id>", methods=["GET"])
def get_fixture_profile(profile_id):
    path = fixture_profiles.files(fixture_definitions.USER_FIXTURE_DIR).get(profile_id)
    if path is None:
        return _profile_error("No such profile", 404)
    try:
        profile = fixture_profiles.read(path)
    except (qxf.ProfileError, OSError) as e:
        return _profile_error(str(e), 422)
    if request.args.get("download"):
        return Response(path.read_bytes(), mimetype="application/xml", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(path.name)}"})
    return jsonify(_profile_detail(profile_id, profile))


@app.route("/api/fixture_profiles", methods=["POST"])
def create_fixture_profile():
    """Save a new profile: {"profile": {...}} (shape in qxf.py)."""
    try:
        profile = qxf.normalize((request.get_json(silent=True) or {}).get("profile"))
    except qxf.ProfileError as e:
        return _profile_error(str(e))
    return _profile_store(profile)


@app.route("/api/fixture_profiles/files/<path:profile_id>", methods=["PUT"])
def update_fixture_profile(profile_id):
    if profile_id not in fixture_profiles.files(fixture_definitions.USER_FIXTURE_DIR):
        return _profile_error("No such profile", 404)
    try:
        profile = qxf.normalize((request.get_json(silent=True) or {}).get("profile"))
    except qxf.ProfileError as e:
        return _profile_error(str(e))
    return _profile_store(profile, profile_id)


@app.route("/api/fixture_profiles/duplicate", methods=["POST"])
def duplicate_fixture_profile():
    """Copy a definition into the user folder:
    {"manufacturer", "model", "new_manufacturer"?, "new_model"?, "from": "library"|"user"}.
    Keeping a library definition's names makes the copy replace it."""
    body = request.get_json(silent=True) or {}
    manufacturer = str(body.get("manufacturer") or "").strip()
    model = str(body.get("model") or "").strip()
    if not manufacturer or not model:
        return _profile_error("manufacturer and model are required")
    lookup = (fixture_definitions.library_definition if body.get("from") != "user"
              else fixture_definitions.get_definition)
    definition = lookup(manufacturer, model)
    if definition is None:
        return _profile_error(f"No definition for {manufacturer} {model}", 404)
    try:
        profile = fixture_profiles.read(definition.source_path)
    except (qxf.ProfileError, OSError) as e:
        return _profile_error(str(e), 422)
    profile["manufacturer"] = str(body.get("new_manufacturer") or "").strip() or profile["manufacturer"].strip()
    profile["model"] = str(body.get("new_model") or "").strip() or profile["model"].strip()
    return _profile_store(profile, allow_invalid=True)


@app.route("/api/fixture_profiles/import", methods=["POST"])
def import_fixture_profile():
    """Add an uploaded .qxf (multipart "file"), such as the Open Fixture
    Library's QLC+ export. ?replace=1 overwrites your profile of that name."""
    upload = request.files.get("file")
    if upload is None:
        return _profile_error("Choose a .qxf file")
    return _profile_import(upload.read(), bool(request.args.get("replace")))


def _profile_import(data: bytes, replace: bool):
    """Add a .qxf file's profile; *replace* overwrites your profile of that
    manufacturer and model. Returns the route's response."""
    try:
        profile = qxf.normalize(qxf.parse(data))
    except qxf.ProfileError as e:
        return _profile_error(f"That isn't a fixture definition: {e}")
    existing = None
    if replace:
        existing = fixture_profiles.find(
            fixture_definitions.USER_FIXTURE_DIR, profile["manufacturer"], profile["model"])
    # As a library copy: a file with faults of its own (a colour QLC+ can't
    # read, say) is saved so the editor can fix it, not refused outright.
    return _profile_store(profile, existing, allow_invalid=True)


@app.route("/api/fixture_profiles/ofl", methods=["GET"])
def search_open_fixture_library():
    """Search the Open Fixture Library: ?q=slimpar pro. The one place, with
    its import, where this server goes out to the internet for fixtures, so
    the UI calls it only when the user asks."""
    try:
        fixtures = ofl.search(request.args.get("q") or "")
    except ofl.OflError as e:
        return _profile_error(str(e), e.status)
    return jsonify({"success": True, "fixtures": fixtures})


@app.route("/api/fixture_profiles/ofl/import", methods=["POST"])
def import_open_fixture_library():
    """Download a fixture's QLC+ export from the Open Fixture Library and add
    it as an uploaded .qxf would be: {"key": "chauvet-dj/slimpar-pro-w",
    "replace"?: true}."""
    body = request.get_json(silent=True) or {}
    try:
        data = ofl.download(body.get("key"))
    except ofl.OflError as e:
        return _profile_error(str(e), e.status)
    return _profile_import(data, body.get("replace") is True)


@app.route("/api/fixture_profiles/restore", methods=["POST"])
def restore_fixture_profile():
    """Swap a profile's previous version (<name>.qxf.bak) back in: {"id"}.
    Works for a deleted profile too. The file it replaces is kept as the
    .bak, so restoring again undoes it."""
    profile_id = (request.get_json(silent=True) or {}).get("id")
    base = fixture_definitions.USER_FIXTURE_DIR
    with _fixture_profile_lock:
        backup = fixture_profiles.backups(base).get(profile_id) if isinstance(profile_id, str) else None
        if backup is None:
            return _profile_error("There's no previous version of that profile", 404)
        try:
            profile = qxf.normalize(fixture_profiles.read(backup))
        except (qxf.ProfileError, OSError) as e:
            return _profile_error(f"The previous version can't be read: {e}", 422)
        if fixture_profiles.find(base, profile["manufacturer"], profile["model"], exclude=profile_id):
            return _profile_error(
                f"You already have another profile for {profile['manufacturer']} {profile['model']}", 409)
        # As delete does: the version in use may be the only definition
        # patched fixtures have, and the previous one may be for another
        # fixture (renamed since), so QLC+ would be left without one.
        current_path = fixture_profiles.files(base).get(profile_id)
        force = (request.get_json(silent=True) or {}).get("force") is True
        if current_path is not None and not force:
            try:
                current = fixture_profiles.read(current_path)
            except (qxf.ProfileError, OSError):
                current = None
            if (current is not None
                    and fixture_profiles._key(current["manufacturer"], current["model"])
                    != fixture_profiles._key(profile["manufacturer"], profile["model"])):
                names = _profile_patched(current)
                if names and fixture_definitions.library_definition(
                        current["manufacturer"], current["model"]) is None:
                    return _profile_error(
                        f"The previous version is for {profile['manufacturer']} {profile['model']}, "
                        f"and patched fixtures use this one: " + ", ".join(names), 409, patched=names)
        if not force:
            # Same fixture, but a mode patched fixtures use is missing from the
            # previous version (renamed since, say): QLC+ would stop at its
            # load-error dialog on the next start, with its web page closed.
            modes = {mode["name"] for mode in profile["modes"]}
            missing = [f"\"{f['name']}\" uses mode \"{f.get('mode') or ''}\""
                       for f in fixture_profiles.patched(get_workspace_fixtures(),
                                                         profile["manufacturer"], profile["model"])
                       if (f.get("mode") or "") not in modes]
            if missing:
                return _profile_error("The previous version doesn't have a mode patched fixtures use: "
                                      + "; ".join(missing), 409, missing_modes=missing)
            errors = qxf.errors(qxf.validate(profile))
            if errors:
                return _profile_error(f"The previous version has a fault: {errors[0]['message']}",
                                      409, issues=errors)
        try:
            kept = fixture_profiles.restore(base, profile_id)
        except FileExistsError as e:
            return _profile_error(str(e), 409)
        except OSError as e:
            return _profile_error(f"Couldn't restore the profile: {e.strerror or e}", 500)
    _fixture_definitions_changed()
    return jsonify({**_profile_detail(profile_id, profile), "backup": kept})


@app.route("/api/fixture_profiles/files/<path:profile_id>", methods=["DELETE"])
def delete_fixture_profile(profile_id):
    """Remove a user profile (kept as .qxf.bak). A profile patched fixtures
    depend on, with no library definition behind it, needs ?force=1."""
    base = fixture_definitions.USER_FIXTURE_DIR
    path = fixture_profiles.files(base).get(profile_id)
    if path is None:
        return _profile_error("No such profile", 404)
    try:
        profile = fixture_profiles.read(path)
    except (qxf.ProfileError, OSError):
        profile = None
    if profile is not None and not request.args.get("force"):
        names = _profile_patched(profile)
        if names and fixture_definitions.library_definition(profile["manufacturer"], profile["model"]) is None:
            return _profile_error("Patched fixtures use this profile: " + ", ".join(names), 409, patched=names)
    with _fixture_profile_lock:
        try:
            backup = fixture_profiles.remove(path)
        except OSError as e:
            return _profile_error(f"Couldn't delete the profile: {e.strerror or e}", 500)
    _fixture_definitions_changed()
    return jsonify({"success": True, "backup": backup})


@app.route("/api/fixture_profiles/apply", methods=["POST"])
def apply_fixture_profiles():
    """Restart QLC+ so it reads the definitions again; it only does at start.
    The output drops until the last look is put back. Refused (409,
    ``missing_fixtures``) when a patched fixture's definition or mode is gone,
    which would leave QLC+ stuck at start-up; {"force": true} goes ahead."""
    if not HOST.can("qlc_restart"):
        return _profile_error("This server can't restart QLC+; restart it yourself", 409)
    try:
        workspace = Path(WORKSPACE_PATH).read_bytes()
    except OSError:
        workspace = b""
    missing = _workspace_missing_fixtures(workspace)
    if missing and (request.get_json(silent=True) or {}).get("force") is not True:
        return _missing_fixtures_response(missing, "Restarting")
    _channel_test_release()
    result = _restart_qlc(fresh=True)
    if not result.get("success"):
        return _profile_error(result.get("error") or "QLC+ didn't restart", 503)
    return jsonify({"success": True})


# The live test drives one channel at a time. It writes straight to QLC+, not
# through set_channel_values(), so the looks effects and cue fades work from
# stay as they were; releasing puts the old level back. A browser that goes
# away without releasing is covered by the lease.
CHANNEL_TEST_LEASE_S = 20.0
_channel_test: dict | None = None
_channel_test_lock = threading.RLock()


def _channel_test_send(channel: int, value: int) -> bool:
    commands = _channel_commands([(channel, value)])
    try:
        _qlc_run(_qlc_send_commands(commands), timeout=5)
    except Exception as e:
        print(f"channel test write failed: {type(e).__name__}: {e}")
        return False
    _emit("channel_change", _channel_change_payload(commands))
    return True


async def _flash_under_async(channel: int) -> int | None:
    return _flash.under(channel) if channel in _flash.held_channels() else None


def _qlc_owns_channel(flag: tuple | None) -> bool:
    """Whether a channel's level is QLC+'s own to give back: an intensity
    channel (type "0.#RRGGBB") that is not a Simple Desk override. Pure.

    Its level is then a running function's, or 0. A reset returns it to
    exactly that, where writing the old level back would pin the channel
    against QLC+'s functions (#447). Other channels are written back as
    before: a reset moves a non-intensity channel to its default, which is
    not always the level it had (a stopped scene leaves its own behind)."""
    if not flag:
        return False
    kind, overridden = flag
    return not overridden and str(kind).split(".")[0] == "0"


async def _channel_test_qlc_owned_async(channel: int) -> bool:
    if channel in _flash.held_channels():
        return False            # the server holds it: its level is written back
    _values, flags = await _fetch_channel_flags(channel)
    return _qlc_owns_channel(flags.get(channel))


def _channel_test_qlc_owned(channel: int) -> bool:
    """Whether to give *channel* back with a reset when a test on it ends
    (_qlc_owns_channel). False whenever QLC+ can't say."""
    if MOCK_DMX:
        return False
    try:
        return bool(_qlc_run(_channel_test_qlc_owned_async(channel), timeout=4))
    except Exception as e:
        print(f"channel test read failed: {type(e).__name__}: {e}")
        return False


def _channel_test_reset(channel: int) -> bool:
    """Give *channel* back to QLC+ (sdResetChannel): its output goes to the
    level a running function has for it, or to 0."""
    try:
        _qlc_run(_qlc_request_reply(_reset_channel_commands([channel])[0], "getChannelsValues", timeout=2.0),
                 timeout=4)
    except Exception as e:
        print(f"channel test reset failed: {type(e).__name__}: {e}")
        return False
    return True


def _channel_test_level(channel: int) -> int | None:
    """The level *channel* is at, looking under a held flash: QLC+ would give
    the flash's level, and putting that back would leave it on."""
    try:
        under = _qlc_run(_flash_under_async(channel), timeout=2)
    except Exception as e:
        print(f"channel test read failed: {type(e).__name__}: {e}")
        return None
    return under if under is not None else get_current_channel_values(channel).get(channel)


def _channel_test_arm(hold: dict) -> None:
    if hold.get("timer") is not None:
        hold["timer"].cancel()
    timer = threading.Timer(CHANNEL_TEST_LEASE_S, _channel_test_release, args=(hold["channel"],))
    timer.daemon = True
    hold["timer"] = timer
    timer.start()


def _channel_test_drop(channels: set | None = None) -> None:
    """Forget the test without writing. With *channels*, only a test on one of them."""
    global _channel_test
    if _channel_test is None:
        return
    with _channel_test_lock:
        hold = _channel_test
        if hold is None or (channels is not None and hold["channel"] not in channels):
            return
        _channel_test = None
        if hold.get("timer") is not None:
            hold["timer"].cancel()


def _channel_test_release(only_channel: int | None = None) -> bool:
    """End the test, if one is running. Returns False when the old level
    couldn't be written back (the hold is kept, to try again)."""
    global _channel_test
    with _channel_test_lock:
        hold = _channel_test
        if hold is None or (only_channel is not None and hold["channel"] != only_channel):
            return True
        current = _channel_test_level(hold["channel"])
        level = fixture_profiles.release_level(hold["value"], hold["previous"], current)
        if level is not None:
            # The level was QLC+'s own before the test: hand the channel back
            # instead of pinning it at that level (#447).
            done = (_channel_test_reset(hold["channel"]) if hold.get("qlc_owned")
                    else _channel_test_send(hold["channel"], level))
            if not done:
                _channel_test_arm(hold)
                return False
        _channel_test_drop()
        return True


def _channel_test_look() -> dict:
    """{channel: level} underneath the test, so it isn't saved as the look."""
    hold = _channel_test
    return {hold["channel"]: hold["previous"]} if hold else {}


@app.route("/api/fixture_test", methods=["POST"])
def start_channel_test():
    """Drive one channel of a patched fixture: {"fixture_id", "channel"
    (0-based offset), "value"}. {"keepalive": true} only renews the lease."""
    global _channel_test
    body = request.get_json(silent=True) or {}
    if body.get("keepalive"):
        with _channel_test_lock:
            if _channel_test is None:
                return jsonify({"success": True, "active": False})
            _channel_test_arm(_channel_test)
        return jsonify({"success": True, "active": True})
    value = body.get("value")
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 255:
        return _profile_error("value must be a whole number from 0 to 255")
    channel, error = fixture_profiles.channel_test_target(
        get_workspace_fixtures(), body.get("fixture_id"), body.get("channel"))
    if error:
        return _profile_error(error)
    if not qlc_readable_channel(channel):
        universe = (channel - 1) // 512 + 1
        if _qlc_universe_live is None:
            return _profile_error(f"QLC+ hasn't said yet whether it has universe {universe}. "
                                  "Try again in a few seconds.", 409)
        return _profile_error(f"QLC+ has no universe {universe}: it loads the workspace's "
                              "universes when it starts, so restart QLC+ first", 409)
    with _channel_test_lock:
        if _channel_test is not None and _channel_test["channel"] != channel:
            if not _channel_test_release():
                return _profile_error("Couldn't release the channel under test", 503)
        if _channel_test is None:
            previous = _channel_test_level(channel)
            if previous is None:   # nothing to put back later, so don't touch it
                return _profile_error("Couldn't read that channel's level from QLC+", 503)
            _channel_test = {"channel": channel, "previous": int(previous), "value": value, "timer": None,
                             "qlc_owned": _channel_test_qlc_owned(channel)}
        _channel_test["value"] = value
        _channel_test_arm(_channel_test)
        if not _channel_test_send(channel, value):
            return _profile_error("QLC+ didn't take the value", 503)
    return jsonify({"success": True, "active": True, "address": channel, "value": value})


@app.route("/api/fixture_test", methods=["DELETE"])
def release_channel_test():
    if not _channel_test_release():
        return _profile_error("Couldn't release the channel under test", 503)
    return jsonify({"success": True, "active": False})


@app.route("/api/channel", methods=["POST"])
def set_channel():
    """Set DMX channel value"""
    try:
        parsed, err = channel_request(request.get_json(silent=True))
        if err:
            return jsonify({"success": False, "error": err}), 400
        fixture_id, channel_offset, value = parsed   # channel: 0-based offset within fixture

        # Get fixture info from workspace (read only: the shared, cached tree)
        root = _workspace_root()
        ns = {'qlc': 'http://www.qlcplus.org/Workspace'}

        fixture = root.find(f".//qlc:Fixture[qlc:ID='{fixture_id}']", ns)
        if fixture is None:
            return jsonify({"success": False, "error": f"Fixture {fixture_id} not found"}), 404

        info = _fixture_to_dict(fixture)
        err = _fixture_offset_error(info, channel_offset)
        if err:
            return jsonify({"success": False, "error": err, "channels": info["channels"]}), 400
        universe = info["universe"]
        base_address = info["address"]

        # Calculate actual DMX address (1-based)
        dmx_address = base_address + channel_offset + 1

        # Set channel value
        success = set_channel_value(universe, dmx_address, int(value))

        return jsonify({
            "success": success,
            "fixture_id": fixture_id,
            "universe": universe,
            "address": dmx_address,
            "value": value
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/channel_values", methods=["POST"])
def put_channel_values():
    """Put a set of levels on the rig: {"values": {"1": 255, ...}, "fade_ms": 0}.
    Used by the Console's Blind mode to show a look edited off-line."""
    body = request.get_json(silent=True) or {}
    values, err = _blind_values(body.get("values"))
    if err or not values:
        return jsonify({"success": False, "error": err or "values is required"}), 400
    fade = body.get("fade_ms", body.get("fade"))
    fade_ms = _parse_time_ms(fade) if fade not in (None, "") else 0
    if fade_ms is None or fade_ms < 0 or fade_ms > cue_stack.MAX_TIME_MS:
        return jsonify({"success": False, "error": "fade_ms must be a time from 0 to 1 hour"}), 400
    updates = sorted(values.items())
    ok = _look_fade(updates, fade_ms) if fade_ms else set_channel_values(updates)
    return jsonify({"success": bool(ok), "channels": len(updates)})


@app.route("/api/channel_values", methods=["GET"])
def get_channel_values():
    """Get current DMX channel values from QLC+ via WebSocket.

    QLC+ 4.x response format for getChannelsValues:
        QLC+API|getChannelsValues|<universe>|<ch>|<val>|<pct>.<color>|<ch>|<val>|...
    where universe and ch are 1-based.

    Returns dict keyed by 1-based absolute channel number within universe 0:
        { "1": 0, "4": 241, "7": 255, ... }
    """
    # Determine how many channels we need (highest fixture end address)
    max_ch = 32
    try:
        for fixture in get_workspace_fixtures():
            top = fixture["universe"] * 512 + fixture["address"] + fixture["channels"]
            max_ch = max(max_ch, top)
    except Exception:
        pass

    try:
        values = {str(k): v for k, v in get_current_channel_values(max_ch).items()}
        return jsonify({"values": values})
    except Exception as e:
        return jsonify({"values": {}, "error": str(e)})


# =============================================================================
# Tier 1 endpoints — group CRUD, scene management, identify, blackout, batch
# =============================================================================
#
# These extend the API surface without changing existing behavior. Each block
# is bracketed with a short rationale so it's easy to find later.


# ----------------------------------------------------------------------------
# Group CRUD
# ----------------------------------------------------------------------------
# Storage: ~/.qlcplus/fixture_groups.json. The on-disk format is
#     {"groups": {<name>: {"fixtures": [<id>...], "description": "..."}}}
# Some legacy files store the inner dict directly without the "groups" key —
# _load_groups handles both, _save_groups always writes the wrapped form.

def _load_groups() -> dict:
    """Return the groups dict in {name: {fixtures, description}} form.

    Tolerates the legacy unwrapped format. Returns an empty dict if the file
    doesn't exist yet.
    """
    gf = _groups_file()
    if not gf.exists():
        return {}
    try:
        data = json.loads(gf.read_text())
    except json.JSONDecodeError:
        _quarantine_corrupt(gf)
        return {}
    if isinstance(data, dict) and "groups" in data and isinstance(data["groups"], dict):
        groups = data["groups"]
    else:
        groups = data if isinstance(data, dict) else {}
    # Older files (imported from QLC+) store fixture IDs as strings ("4"); the API compares ints,
    # so removing "4" silently did nothing. Normalise here so every read sees ints.
    for info in groups.values():
        if isinstance(info, dict) and "fixtures" in info:
            info["fixtures"] = _normalize_fixture_ids(info.get("fixtures"))
    return groups


def _save_groups(groups: dict) -> None:
    """Persist the groups dict in the canonical wrapped format."""
    gf = _groups_file()
    gf.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(gf, json.dumps({"groups": groups}, indent=2))


def _existing_fixture_ids() -> set:
    """Set of int fixture IDs declared in the current workspace."""
    return {int(f["id"]) for f in get_workspace_fixtures()}


def _normalize_fixture_ids(raw):
    """Coerce a fixture_ids input into a deduped list of ints.

    Accepts list of ints / numeric strings, drops anything unparseable.
    """
    result = []
    seen = set()
    for v in raw or []:
        try:
            fid = int(v)
        except (TypeError, ValueError):
            continue
        if fid not in seen:
            seen.add(fid)
            result.append(fid)
    return result


def _name_slash_response():
    """400 for a name with "/" in it. Names go into URLs (/api/groups/<name>,
    /api/cue_lists/<name>, ...) and a "/" decodes back into a path separator
    before Flask routes the request, so the item could never be reached."""
    return jsonify({"success": False, "error": 'name can\'t contain "/"'}), 400


@app.route("/api/groups", methods=["POST"])
def create_group():
    """Create a new fixture group.

    Body:
        {
          "name": "key-lights",
          "fixtures": [0, 3, 4],
          "description": "Front key wash"   # optional
        }
    """
    data = request.get_json(silent=True) or {}
    name = _text_field(data, "name")
    description = _text_field(data, "description")
    if not name:
        return jsonify({"success": False, "error": "name is required"}), 400
    if "/" in name:
        return _name_slash_response()

    groups = _load_groups()
    if name in groups:
        return jsonify({"success": False, "error": f"Group '{name}' already exists"}), 409

    fixture_ids = _normalize_fixture_ids(data.get("fixtures"))
    valid_ids = _existing_fixture_ids()
    unknown = [fid for fid in fixture_ids if fid not in valid_ids]
    if unknown:
        return jsonify({
            "success": False,
            "error": f"Unknown fixture IDs: {unknown}",
            "valid_fixture_ids": sorted(valid_ids),
        }), 400

    groups[name] = {
        "fixtures": fixture_ids,
        "description": description,
    }
    _save_groups(groups)
    _emit("group_modified", {"group_name": name, "action": "created"})
    return jsonify({
        "success": True,
        "group": {
            "name": name,
            "fixtures": fixture_ids,
            "description": groups[name]["description"],
        },
    })


def _group_used_by(name: str, cue_lists: list, effects_list: list, palette_list: list, stacks: list) -> list:
    """What names the group *name*: timeline cues, effects, palettes and
    cue stack cues (their audio react). One entry per thing, with how many
    of its cues use the group. Pure, so it is tested without files."""
    def names(groups):
        return isinstance(groups, list) and name in groups

    out = []
    for cl in cue_lists:
        n = sum(1 for c in cl.get("cues") or []
                if names(c.get("groups")) or names((c.get("parameters") or {}).get("groups")))
        if n:
            out.append({"kind": "timeline", "id": cl.get("id"), "name": cl.get("name", ""), "cues": n})
    for e in effects_list:
        if names(e.get("groups")):
            out.append({"kind": "effect", "id": e.get("id"), "name": e.get("name", "")})
    for p in palette_list:
        if names((p.get("scope") or {}).get("groups")):
            out.append({"kind": "palette", "id": p.get("id"), "name": p.get("name", "")})
    for s in stacks:
        n = sum(1 for c in s.get("cues") or [] if names((c.get("audio_react") or {}).get("groups")))
        if n:
            out.append({"kind": "stack", "id": s.get("id"), "name": s.get("name", ""), "cues": n})
    return out


def _group_users(name: str) -> list:
    return _group_used_by(name, _load_cue_lists()["cue_lists"], _load_effects()["effects"],
                          _load_palettes()["palettes"], _load_cue_stacks()["stacks"])


@app.route("/api/groups/<group_name>/usage", methods=["GET"])
def group_usage(group_name):
    """What uses a group, so the UI can say so before deleting it."""
    if group_name not in _load_groups():
        return jsonify({"success": False, "error": f"Group '{group_name}' not found"}), 404
    return jsonify({"success": True, "used_by": _group_users(group_name)})


@app.route("/api/groups/<group_name>", methods=["DELETE"])
def delete_group(group_name):
    """Remove a fixture group; 404 if missing. Refused (409, with used_by)
    while timelines, effects, palettes or cue stacks name it, unless
    ?force=1. With force those keep the name and target nothing."""
    groups = _load_groups()
    if group_name not in groups:
        return jsonify({"success": False, "error": f"Group '{group_name}' not found"}), 404
    users = _group_users(group_name)
    if users and request.args.get("force") not in ("1", "true", "yes"):
        return jsonify({"success": False, "error": f"{len(users)} item(s) use {group_name}",
                        "used_by": users}), 409
    del groups[group_name]
    _save_groups(groups)
    _emit("group_modified", {"group_name": group_name, "action": "deleted"})
    return jsonify({"success": True, "used_by": users})


@app.route("/api/groups/<group_name>", methods=["PATCH"])
def update_group(group_name):
    """Rename a group or update its description / fixture list.

    Body (all fields optional):
        {
          "name": "new-name",
          "description": "...",
          "fixtures": [0, 3, 4]   # replaces the full list
        }
    """
    data = request.get_json(silent=True) or {}
    groups = _load_groups()
    if group_name not in groups:
        return jsonify({"success": False, "error": f"Group '{group_name}' not found"}), 404

    group = groups[group_name]
    new_name = (data.get("name") or "").strip()
    if new_name and new_name != group_name:
        if "/" in new_name:
            return _name_slash_response()
        if new_name in groups:
            return jsonify({
                "success": False,
                "error": f"Group '{new_name}' already exists"
            }), 409
        groups[new_name] = group
        del groups[group_name]
        group_name = new_name

    if "description" in data:
        groups[group_name]["description"] = (data.get("description") or "").strip()

    if "fixtures" in data:
        fixture_ids = _normalize_fixture_ids(data.get("fixtures"))
        valid_ids = _existing_fixture_ids()
        unknown = [fid for fid in fixture_ids if fid not in valid_ids]
        if unknown:
            return jsonify({
                "success": False,
                "error": f"Unknown fixture IDs: {unknown}"
            }), 400
        groups[group_name]["fixtures"] = fixture_ids

    _save_groups(groups)
    _emit("group_modified", {"group_name": group_name, "action": "updated"})
    return jsonify({
        "success": True,
        "group": {
            "name": group_name,
            "fixtures": groups[group_name].get("fixtures", []),
            "description": groups[group_name].get("description", ""),
        },
    })


@app.route("/api/groups/<group_name>/fixtures", methods=["POST"])
def add_fixtures_to_group(group_name):
    """Append fixture IDs to a group (preserving existing members).

    Body: { "fixtures": [0, 3, 4] }
    """
    data = request.get_json(silent=True) or {}
    groups = _load_groups()
    if group_name not in groups:
        return jsonify({"success": False, "error": f"Group '{group_name}' not found"}), 404

    to_add = _normalize_fixture_ids(data.get("fixtures"))
    valid_ids = _existing_fixture_ids()
    unknown = [fid for fid in to_add if fid not in valid_ids]
    if unknown:
        return jsonify({
            "success": False,
            "error": f"Unknown fixture IDs: {unknown}"
        }), 400

    current = list(groups[group_name].get("fixtures") or [])
    seen = set(current)
    for fid in to_add:
        if fid not in seen:
            current.append(fid)
            seen.add(fid)
    groups[group_name]["fixtures"] = current
    _save_groups(groups)
    _emit("group_modified", {"group_name": group_name, "action": "updated"})

    return jsonify({
        "success": True,
        "group": {
            "name": group_name,
            "fixtures": current,
            "description": groups[group_name].get("description", ""),
        },
    })


@app.route("/api/groups/<group_name>/fixtures", methods=["DELETE"])
def remove_fixtures_from_group(group_name):
    """Remove fixture IDs from a group. Missing IDs are ignored silently.

    Body: { "fixtures": [3, 4] }
    """
    data = request.get_json(silent=True) or {}
    groups = _load_groups()
    if group_name not in groups:
        return jsonify({"success": False, "error": f"Group '{group_name}' not found"}), 404

    to_remove = set(_normalize_fixture_ids(data.get("fixtures")))
    current = [fid for fid in (groups[group_name].get("fixtures") or []) if fid not in to_remove]
    groups[group_name]["fixtures"] = current
    _save_groups(groups)
    _emit("group_modified", {"group_name": group_name, "action": "updated"})

    return jsonify({
        "success": True,
        "group": {
            "name": group_name,
            "fixtures": current,
            "description": groups[group_name].get("description", ""),
        },
    })


# ----------------------------------------------------------------------------
# Workspace management — list / current / create / load / delete / import / export
# ----------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# DMX output: the patch, the interfaces and the preview mode (output_patch.py,
# dmx_discovery.py)
# ---------------------------------------------------------------------------

def _preview_refresh_unpatch() -> None:
    global _preview_unpatch
    try:
        workspace = WORKSPACE_PATH.read_bytes()
    except OSError:
        workspace = None
    _preview_unpatch = output_patch.preview_commands(workspace)


# Preview emptied the patch of a QLC+ we didn't start; the file says so until
# a live start has put it back.
PREVIEW_MARKER = "preview-unpatched"
PREVIEW_RETRY_MAX_S = 2.0


def _preview_mark_unpatched() -> None:
    try:
        WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
        (WORKSPACE_DIR / PREVIEW_MARKER).touch()
    except OSError as e:
        print(f"Warning: restart QLC+ yourself after preview ({type(e).__name__}: {e})")


def _repatch_after_preview() -> None:
    """The first live start after preview: restart QLC+ so it loads the
    workspace's patch again."""
    marker = WORKSPACE_DIR / PREVIEW_MARKER
    if not marker.exists():
        return
    result = _restart_qlc()
    if not result.get("success"):
        print(f"Warning: QLC+ is still unpatched from preview, restart it: {result.get('error')}")
        if HOST.can("qlc_restart"):
            return      # try again at the next start
    marker.unlink(missing_ok=True)


def _preview_keeper_loop() -> None:
    """QLC+ may restart on its own and load the patched workspace again:
    reconnect promptly, which unpatches it (see _ensure_qlc_ws)."""
    delay = 1.0
    while True:
        time.sleep(delay)
        try:
            if _qlc_ws is None:
                _preview_refresh_unpatch()      # another workspace may have more universes
                _qlc_run(_ensure_qlc_ws(), timeout=5)
            delay = 1.0
        except Exception:
            delay = min(delay * 2, PREVIEW_RETRY_MAX_S)


def _qlc_output_lines() -> dict:
    """QLC+'s output lines and live patch, from its configuration page."""
    if MOCK_DMX:
        raise output_patch.PatchError("There is no QLC+ to ask in mock mode", 503)
    import requests

    try:
        response = requests.get(f"http://{QLC_HOST}:{QLC_PORT}/config", auth=QLC_AUTH, timeout=5)
        response.raise_for_status()
    except requests.RequestException as e:
        raise output_patch.PatchError(f"QLC+ didn't answer: {type(e).__name__}", 503) from e
    response.encoding = "utf-8"
    return output_patch.parse_config_page(response.text)


def _output_error(e: output_patch.PatchError):
    return jsonify({"success": False, "error": str(e)}), e.status


@app.route("/api/output", methods=["GET"])
def get_output():
    """The output mode and the patch saved in the workspace."""
    try:
        workspace = WORKSPACE_PATH.read_bytes()
    except OSError:
        workspace = None
    return jsonify({"success": True, "output": OUTPUT, "universes": output_patch.read_universes(workspace),
                    "adapter": _dmx_adapter_state()})


@app.route("/api/output/reconnect", methods=["POST"])
def reconnect_output():
    """Restart QLC+ so it opens the USB DMX adapter again after a replug. The
    look comes back on its own (see _restore_after_qlc_restart). Only when
    QLC+ has lost the adapter: 409 otherwise, so a stray press can't drop a
    working output."""
    _dmx_adapter_cache.update(state=None)
    state = _dmx_adapter_state()
    if state["held"] is not False:
        return jsonify({"success": False, "error": "QLC+ has not lost the DMX adapter", "adapter": state}), 409
    if _qlc_restarts_running:
        # A second show device pressing inside the restart: one is enough.
        return jsonify({"success": False, "restarting": True, "error": "QLC+ is already restarting"}), 409
    log.warning("dmx_adapter_reconnect", device=state["device"])
    result = _restart_qlc()
    _dmx_adapter_cache.update(state=None)
    if not result.get("success"):
        return jsonify({"success": False, "error": result.get("error") or "QLC+ didn't restart"}), 502
    return jsonify({"success": True})


@app.route("/api/output/lines", methods=["GET"])
def get_output_lines():
    """QLC+'s output plugins and lines, and what each universe goes to now."""
    try:
        return jsonify({"success": True, **_qlc_output_lines()})
    except output_patch.PatchError as e:
        return _output_error(e)


@app.route("/api/output/interfaces", methods=["GET"])
def get_output_interfaces():
    """USB DMX adapters plugged into this machine."""
    ports = dmx_discovery.serial_ports()
    found = dmx_discovery.usb_interfaces(ports or [], dmx_discovery.sysfs_usb(HOST.usb_sysfs_root))
    return jsonify({"success": True, "serial_ports": ports is not None, "interfaces": found})


@app.route("/api/output/artnet/scan", methods=["POST"])
def scan_artnet_nodes():
    """Poll the network for Art-Net nodes. Body: {"timeout_s": 1.5}."""
    body = request.get_json(silent=True)
    timeout = body.get("timeout_s", 1.5) if isinstance(body, dict) else 1.5
    if not isinstance(timeout, (int, float)) or not 0.2 <= timeout <= 5:
        return jsonify({"success": False, "error": '"timeout_s" must be from 0.2 to 5'}), 400
    local = [dmx_discovery.default_ipv4()]
    try:     # QLC+ names its Art-Net lines after this machine's addresses
        local += [line["name"] for plugin in _qlc_output_lines()["plugins"] if plugin["name"] == "ArtNet"
                  for line in plugin["lines"]]
    except output_patch.PatchError:
        pass
    try:
        nodes = dmx_discovery.scan_artnet([ip for ip in local if ip], timeout=timeout)
    except OSError as e:
        return jsonify({"success": False, "error": f"Couldn't poll the network: {e.strerror or e}"}), 502
    return jsonify({"success": True, "nodes": nodes})


@app.route("/api/output/patch", methods=["POST"])
def patch_output():
    """Patch a universe to an output line, in QLC+ and in the workspace.
    See output_patch.parse_patch_request for the body."""
    if OUTPUT_PREVIEW:
        return jsonify({"success": False, "error": output_patch.PREVIEW_REFUSAL, "output": OUTPUT}), 409
    try:
        wanted = output_patch.parse_patch_request(request.get_json(silent=True))
        if not HOST.is_local or not WORKSPACE_PATH.exists():
            raise output_patch.PatchError("There is no workspace on this machine to save the patch in", 409)
        universe = wanted["universe"]
        qlc = _qlc_output_lines()
        if universe >= len(qlc["universes"]):
            raise output_patch.PatchError(f"QLC+ has universes 0 to {len(qlc['universes']) - 1}", 404)
        before = WORKSPACE_PATH.read_bytes()
        output, saved = None, {}
        if not wanted["unpatch"]:
            output = output_patch.resolve_line(qlc["plugins"], wanted)
            saved = output_patch.saved_parameters(before, universe, output)
            parameters = saved if wanted["parameters"] is None else wanted["parameters"]
            output = {**output, "parameters": parameters}
        output_patch.set_output(before, universe, output)   # an unreadable file fails before QLC+ changes
        # Plugin parameters (an Art-Net node's address) have no WebSocket
        # command: QLC+ takes them from the workspace as it loads it.
        needs_reload = bool(saved or (output and output["parameters"]))
        if not needs_reload:
            commands = output_patch.patch_commands(universe, output_patch.output_count(before, universe), output)
            try:
                _qlc_run(_qlc_send_commands(commands), timeout=5)
            except Exception as e:
                raise output_patch.PatchError(f"QLC+ didn't take it: {type(e).__name__}", 502) from e
        with _WORKSPACE_LOCK:
            updated = output_patch.set_output(WORKSPACE_PATH.read_bytes(), universe, output)
            _write_file_atomic(WORKSPACE_PATH, updated)
            autostart = WORKSPACE_DIR / "autostart.qxw"
            if autostart.exists():
                _write_file_atomic(autostart, updated)
    except output_patch.PatchError as e:
        return _output_error(e)
    result = {"success": True, "universe": universe, "output": output, "applied": not needs_reload}
    if needs_reload:
        restart = _restart_qlc()
        result["applied"] = bool(restart.get("success"))
        if not result["applied"]:
            result["warning"] = "Saved. Restart QLC+ to apply it."
    log.info("output_patched", universe=universe, plugin=output and output["plugin"],
             line=output and output["line"], applied=result["applied"])
    return jsonify(result)


@app.route("/api/workspaces", methods=["GET"])
def list_workspaces():
    """List .qxw files in ~/.qlcplus/, excluding reserved aliases."""
    return jsonify({"success": True, "workspaces": _list_workspace_files()})


@app.route("/api/workspaces/current", methods=["GET"])
def get_current_workspace():
    """Return the active workspace name and path."""
    active = _active_workspace_name()
    ws_path = WORKSPACE_DIR / f"{active}.qxw"
    return jsonify({
        "success": True,
        "name": active,
        "filename": f"{active}.qxw",
        "path": str(ws_path),
        "exists": ws_path.exists(),
    })


@app.route("/api/workspaces", methods=["POST"])
def create_workspace():
    """Create a new empty workspace (or copy from an existing one).

    Body: { "name": "venue-a", "copy_from": "studio" }
    """
    if not HOST.is_local:
        return jsonify({"success": False, "error": "workspace ops require local mode"}), 503

    data = request.get_json(silent=True) or {}
    raw_name = _text_field(data, "name")
    copy_from = _text_field(data, "copy_from")
    if not raw_name.endswith(".qxw"):
        raw_name = raw_name + ".qxw"
    name = _safe_workspace_name(raw_name)
    if not name:
        return jsonify({"success": False, "error": "invalid workspace name — use [A-Za-z0-9._-] + .qxw suffix"}), 400

    dest = WORKSPACE_DIR / name
    if dest.exists():
        return jsonify({"success": False, "error": f"Workspace '{name}' already exists"}), 409

    if copy_from:
        if not copy_from.endswith(".qxw"):
            copy_from = copy_from + ".qxw"
        # default.qxw is a valid COPY source (read-only) even though it is a reserved alias, so the
        # live workspace can be saved under a name before switching away from it.
        safe_copy_from = "default.qxw" if copy_from == "default.qxw" else _safe_workspace_name(copy_from)
        if not safe_copy_from:
            return jsonify({"success": False, "error": "invalid source workspace name"}), 400
        src = WORKSPACE_DIR / safe_copy_from
        if not src.exists():
            return jsonify({"success": False, "error": f"Source workspace '{safe_copy_from}' not found"}), 404
        _atomic_copy(src, dest)
        _copy_workspace_groups(src.stem, dest.stem)
        if data.get("fixtures_only"):
            try:
                _strip_workspace_to_fixtures(dest)
            except Exception as exc:  # leave no half-made workspace behind
                dest.unlink(missing_ok=True)
                _workspace_groups_path(dest.stem).unlink(missing_ok=True)
                return jsonify({"success": False, "error": f"could not strip scenes: {exc}"}), 500
    else:
        _atomic_write_text(_workspace_groups_path(dest.stem), '{"groups": {}}')
        _QXW_SKELETON = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE Workspace>\n'
            '<Workspace xmlns="http://www.qlcplus.org/Workspace" '
            'CurrentWindow="VirtualConsole">\n'
            ' <Engine>\n'
            ' </Engine>\n'
            ' <VirtualConsole>\n'
            '  <Frame/>\n'
            ' </VirtualConsole>\n'
            '</Workspace>\n'
        )
        _atomic_write_text(dest, _QXW_SKELETON)

    return jsonify({
        "success": True,
        "name": dest.stem,
        "filename": name,
        "path": str(dest),
    }), 201


@app.route("/api/workspaces/<name>/load", methods=["POST"])
def load_workspace(name):
    """Switch the active workspace.

    Copies <name>.qxw → default.qxw and autostart.qxw, updates the pointer
    file, busts the scene swatch cache, then attempts a QLC+ service restart.
    Refuses (409, ``missing_fixtures``) a workspace using a fixture definition
    QLC+ doesn't have, unless the body is {"force": true}.
    """
    if not HOST.is_local:
        return jsonify({"success": False, "error": "workspace ops require local mode"}), 503

    if not name.endswith(".qxw"):
        name = name + ".qxw"
    if name == "default.qxw" and not any(w["active"] and not w.get("live") for w in _list_workspace_files()):
        # The live default is what is already running; "switching" to it is a no-op.
        return jsonify({"success": True, "message": "already active", "name": "default"}), 200
    safe = _safe_workspace_name(name)
    if not safe:
        return jsonify({"success": False, "error": "invalid workspace name"}), 400

    src = WORKSPACE_DIR / safe
    if not src.exists():
        return jsonify({"success": False, "error": f"Workspace '{safe}' not found"}), 404

    active = _active_workspace_name()
    if src.stem == active:
        return jsonify({"success": True, "message": "already active", "name": active}), 200

    body = request.get_json(silent=True) or {}
    missing = _workspace_missing_fixtures(src.read_bytes())
    if missing and body.get("force") is not True:
        return _missing_fixtures_response(missing, "Switching to it")

    # default.qxw is where the ACTIVE workspace is edited (scenes saved through the API, QLC+ saves),
    # so write it back to its named file before overwriting it, or edits made since the last
    # switch would be lost. An unnamed live default has no file to go back to: keep a copy instead.
    # Each file is replaced whole (the Pi browns out: a copy cut short would
    # leave QLC+ a truncated workspace to start from), and under the lock so
    # a scene save can't land in default.qxw between the copies.
    default_path = WORKSPACE_DIR / "default.qxw"
    with _WORKSPACE_LOCK:
        backup = _backup_unnamed_live_workspace()
        if active != "default" and default_path.exists() and (WORKSPACE_DIR / f"{active}.qxw").exists():
            _atomic_copy(default_path, WORKSPACE_DIR / f"{active}.qxw")
        autostart_path = WORKSPACE_DIR / "autostart.qxw"
        _atomic_copy(src, default_path)
        _atomic_copy(src, autostart_path)
        _set_active_workspace_name(src.stem)
    _bust_scene_swatch_cache()
    _show_changed("workspace.qxw", "fixture_groups.json")

    _qlc_started_chases.clear()     # the old workspace's chase ids mean nothing now
    _preshow_forget()               # and nor do its fixture ids
    restart_result = _restart_qlc()
    return jsonify({
        "success": True,
        "name": src.stem,
        "backup": backup,
        "restarted": restart_result.get("success", False),
        "needs_manual_restart": not restart_result.get("success", False),
        "restart_error": restart_result.get("error") if not restart_result.get("success") else None,
    })


@app.route("/api/workspaces/<name>", methods=["DELETE"])
def delete_workspace(name):
    """Delete a named workspace. Refuses to delete the active workspace."""
    if not HOST.is_local:
        return jsonify({"success": False, "error": "workspace ops require local mode"}), 503

    if not name.endswith(".qxw"):
        name = name + ".qxw"
    safe = _safe_workspace_name(name)
    if not safe:
        return jsonify({"success": False, "error": "invalid workspace name"}), 400

    ws_path = WORKSPACE_DIR / safe
    if not ws_path.exists():
        return jsonify({"success": False, "error": f"Workspace '{safe}' not found"}), 404

    if ws_path.stem == _active_workspace_name():
        return jsonify({"success": False, "error": "cannot delete the active workspace"}), 409

    ws_path.unlink()
    return jsonify({"success": True, "name": ws_path.stem})


@app.route("/api/workspaces/<name>/export", methods=["GET"])
def export_workspace(name):
    """Download a workspace file as .qxw."""
    if not name.endswith(".qxw"):
        name = name + ".qxw"
    safe = _safe_workspace_name(name)
    if not safe:
        return jsonify({"success": False, "error": "invalid workspace name"}), 400

    ws_path = WORKSPACE_DIR / safe
    if not ws_path.exists():
        return jsonify({"success": False, "error": f"Workspace '{safe}' not found"}), 404

    return send_file(ws_path, as_attachment=True, download_name=safe)


@app.route("/api/workspaces/import", methods=["POST"])
def import_workspace():
    """Upload a .qxw file as a new named workspace.

    Multipart form: file field 'workspace', optional 'name' field (derived
    from filename when absent).
    """
    # A show workspace with many scenes passes the app-wide 1 MB (#453).
    request.max_content_length = WORKSPACE_IMPORT_MAX_BYTES + _MULTIPART_OVERHEAD_BYTES
    if not HOST.is_local:
        return jsonify({"success": False, "error": "workspace ops require local mode"}), 503

    if "workspace" not in request.files:
        return jsonify({"success": False, "error": "no 'workspace' file in request"}), 400

    f = request.files["workspace"]
    filename = secure_filename(f.filename or "")
    if not filename.endswith(".qxw"):
        return jsonify({"success": False, "error": "file must have a .qxw extension"}), 400

    # Allow caller to override the stored name
    custom_name = (request.form.get("name") or "").strip()
    if custom_name:
        if not custom_name.endswith(".qxw"):
            custom_name = custom_name + ".qxw"
        filename = custom_name

    safe = _safe_workspace_name(filename)
    if not safe:
        shown = filename[:-len(".qxw")][:60]
        return jsonify({"success": False, "error":
                        f"Workspace name {shown!r} can't be used: letters, digits, '.', '-' and '_' only, "
                        "with no spaces"}), 400

    dest = WORKSPACE_DIR / safe
    if dest.exists():
        return jsonify({"success": False, "error": f"Workspace '{safe}' already exists"}), 409

    # Write to temp file first so we can validate before persisting
    with tempfile.NamedTemporaryFile(suffix=".qxw", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        f.save(tmp_path)

    if not _validate_qxw(tmp_path):
        tmp_path.unlink(missing_ok=True)
        return jsonify({"success": False, "error": "file is not a valid QLC+ workspace XML"}), 422

    raw = tmp_path.read_bytes()
    tmp_path.unlink(missing_ok=True)
    fixed = workspace_file.with_doctype(raw)        # QLC+ loads nothing without it (#434)
    # Whole and on disk before it is listed (temp file, fsync, rename), and
    # with the other workspace writers, so two uploads of one name can't
    # both pass the check above (#453).
    with _WORKSPACE_LOCK:
        if dest.exists():
            return jsonify({"success": False, "error": f"Workspace '{safe}' already exists"}), 409
        _disk_io(atomic_file.write_bytes, dest, fixed)
    return jsonify({
        "success": True,
        # Imported anyway: the definitions can be added before switching to it.
        "missing_fixtures": _workspace_missing_fixtures(dest.read_bytes()),
        "name": dest.stem,
        "filename": safe,
        "path": str(dest),
    }), 201


# ----------------------------------------------------------------------------
# Stage layout — fixture-position persistence
# ----------------------------------------------------------------------------
# Storage: ~/.qlcplus/stage_layout.json, same tolerant load/save pattern as
#     GROUPS_FILE / CUE_LISTS_FILE. Shape:
#     {"room": {"width": <num>, "height": <num>},
#      "positions": {"<fixture_id>": {"x": <num>, "y": <num>, "rotation": <deg, optional>}},
#      "labels": {"<fixture_id>": "L1"},   (optional stage names, see stage_names.py)
#      "stage_edge": <metres from the back wall, optional>,
#      "locked": true}   (optional: the Stage tab won't move placed fixtures)
# Fixture IDs are stored as string keys in the "positions" dict (unlike
# groups, which store fixture IDs as an int list) since JSON object keys are
# always strings.

def _load_stage_layout() -> dict:
    """Return the stage layout dict with "room" and "positions" keys.

    Returns the default empty shape if the file is missing, unreadable, or
    not a JSON object. Positions are returned as stored, with no check
    against the current workspace's fixture list — a position for a fixture
    ID that no longer exists is returned unchanged rather than dropped.
    """
    if not STAGE_LAYOUT_FILE.exists():
        return {"room": {}, "positions": {}}
    try:
        data = json.loads(STAGE_LAYOUT_FILE.read_text())
    except json.JSONDecodeError:
        return {"room": {}, "positions": {}}
    if not isinstance(data, dict):
        return {"room": {}, "positions": {}}
    data.setdefault("room", {})
    data.setdefault("positions", {})
    return data


def _save_stage_layout(layout: dict) -> None:
    """Persist the stage layout dict."""
    STAGE_LAYOUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(STAGE_LAYOUT_FILE, json.dumps(layout, indent=2))


@app.route("/api/stage_layout", methods=["GET"])
def get_stage_layout():
    """Return the stored stage layout (room dimensions + fixture positions).

    Positions are returned exactly as stored, even for fixture IDs that are
    no longer present in the current workspace — this endpoint never
    cross-checks against the workspace fixture list, so it can't crash on a
    stale position entry.
    """
    return jsonify({**_load_stage_layout(), "background": _stage_background_version()})


@app.route("/api/stage_layout", methods=["POST"])
def save_stage_layout():
    """Save room dimensions and fixture positions.

    Body:
        {
          "room": {"width": 20, "height": 12},
          "positions": {"0": {"x": 1.2, "y": 3.4}, "3": {"x": 5.0, "y": 2.0}},
          "labels": {"0": "L1", "3": "Stage left wash"},
          "stage_edge": 4.5,
          "locked": true
        }

    "room" and "positions" are optional and default to {}. "labels" (a short
    stage name per fixture, shown before its QLC+ name across the UI) keeps
    the stored labels when left out; blank labels are dropped. Entries in "positions" whose
    value isn't a dict with numeric "x"/"y" are dropped rather than failing
    the whole request. Fixture IDs are not validated against the current
    workspace — a position may be saved for a fixture that doesn't exist
    (yet, or anymore).

    "stage_edge" (where the stage meets the audience, in metres from the back
    wall; null removes it) and "locked" (the Stage tab won't move placed
    fixtures; false removes it) are optional too: left out, the stored ones
    stay. They're stored only when set, so a plain layout keeps its shape.

    While the stored layout is locked, a save that moves, turns or removes a
    placed fixture, or moves the stage edge, is refused with 409 and the
    stored layout (so a page open since before the lock catches up). New
    fixtures, names and the room size still save. A body with "locked": false
    unlocks and saves in one go.
    """
    data = request.get_json(silent=True) or {}

    room = data.get("room")
    room = room if isinstance(room, dict) else {}

    positions = {}
    for fid, pos in (data.get("positions") or {}).items():
        if not isinstance(pos, dict):
            continue
        try:
            x = float(pos["x"])
            y = float(pos["y"])
        except (KeyError, TypeError, ValueError):
            continue
        entry = {"x": x, "y": y}
        aim = _normalize_aim(pos.get("rotation"))
        if aim is not None:
            entry["rotation"] = aim
        positions[str(fid)] = entry

    # Labels are optional in the body: leave them out to keep the stored ones.
    if "labels" in data:
        labels = stage_names.clean_labels(data.get("labels"))
    else:
        labels = stage_names.clean_labels(_load_stage_layout().get("labels"))
    layout = {"room": room, "positions": positions, "labels": labels}
    stored = _load_stage_layout()
    unlocking = "locked" in data and not bool(data["locked"])
    if stored.get("locked") is True and not unlocking:
        moved = _stage_lock_violations(stored, positions, data)
        if moved:
            return jsonify({
                "success": False, "locked": True, "moved": moved,
                "error": "The stage layout is locked. Unlock it to move fixtures or the stage edge.",
                "layout": {**stored, "background": _stage_background_version()},
            }), 409
    edge = _normalize_stage_edge(data["stage_edge"] if "stage_edge" in data else stored.get("stage_edge"))
    if edge is not None:
        layout["stage_edge"] = edge
    if (bool(data["locked"]) if "locked" in data else stored.get("locked") is True) is True:
        layout["locked"] = True
    _save_stage_layout(layout)
    return jsonify({"success": True, **layout, "background": _stage_background_version()})


def _stage_lock_violations(stored: dict, positions: dict, body: dict) -> list:
    """What a save would change that a locked layout keeps still.

    Fixture ids (as strings) whose stored position is removed, moved or
    turned by *positions*, plus "stage_edge" when *body* moves the edge.
    Fixtures with no stored position are free to be placed. Pure.
    """
    out = []
    for fid, old in (stored.get("positions") or {}).items():
        if not isinstance(old, dict):
            continue
        new = positions.get(str(fid))
        if new is None:
            out.append(str(fid))
            continue
        try:
            same = (round(float(old["x"]), 3) == round(new["x"], 3)
                    and round(float(old["y"]), 3) == round(new["y"], 3))
        except (KeyError, TypeError, ValueError):
            same = False
        if not same or _normalize_aim(old.get("rotation")) != new.get("rotation"):
            out.append(str(fid))
    edge = _normalize_stage_edge(stored.get("stage_edge"))
    if "stage_edge" in body and _normalize_stage_edge(body["stage_edge"]) != edge:
        out.append("stage_edge")
    return out


def _normalize_stage_edge(value):
    """The stage edge in metres from the back wall (centimetres), or None.

    None, booleans, non-numbers and negative or non-finite values mean no
    stage edge. It isn't checked against the room depth: the plan draws it
    at the front wall when the room is shallower.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        y = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(y) or y < 0:
        return None
    return round(y, 2)


def _normalize_aim(value):
    """Aim of a fixture on the plan, in whole degrees 0–359, or None.

    0 points at the front of the room (down the plan), and angles run
    clockwise as seen from above. None (or anything non-numeric) means the
    fixture has no aim set, which the plan draws without an arrow.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        deg = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(deg):
        return None
    return int(round(deg)) % 360


# Floor-plan image drawn under the Stage grid. One file, kept next to the
# layout; PNG, JPEG or WebP only (no SVG: it can carry script).
STAGE_BACKGROUND_MAX_BYTES = 8 * 1024 * 1024
# Room for the multipart boundary and headers around the image itself.
_MULTIPART_OVERHEAD_BYTES = 64 * 1024
WORKSPACE_IMPORT_MAX_BYTES = 16 * 1024 * 1024
_STAGE_BACKGROUND_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}


def _image_kind(head: bytes):
    """Return 'png', 'jpg' or 'webp' from a file's first bytes, else None."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def _stage_background_file():
    for ext in _STAGE_BACKGROUND_TYPES:
        path = STAGE_LAYOUT_FILE.parent / f"stage_background.{ext}"
        if path.exists():
            return path
    return None


def _stage_background_version():
    """Modification time of the floor-plan image (a cache key), or None."""
    path = _stage_background_file()
    return int(path.stat().st_mtime) if path else None


@app.route("/api/stage/background", methods=["GET"])
def get_stage_background():
    path = _stage_background_file()
    if not path:
        return jsonify({"error": "No floor plan uploaded"}), 404
    ext = path.suffix.lstrip(".")
    return send_from_directory(str(path.parent), path.name, mimetype=_STAGE_BACKGROUND_TYPES[ext])


@app.route("/api/stage/background", methods=["POST"])
def upload_stage_background():
    """Store a floor-plan image (multipart field ``image``), replacing any old one."""
    # The app-wide 1 MB body limit would refuse most photos of a room before
    # this view runs its own check; lift it for this request only. It must be
    # set before request.files is first read.
    request.max_content_length = STAGE_BACKGROUND_MAX_BYTES + _MULTIPART_OVERHEAD_BYTES
    upload = request.files.get("image")
    if upload is None:
        return jsonify({"success": False, "error": "Send the image as the 'image' field"}), 400
    data = upload.read(STAGE_BACKGROUND_MAX_BYTES + 1)
    if len(data) > STAGE_BACKGROUND_MAX_BYTES:
        return jsonify({"success": False, "error": "Image is larger than 8 MB"}), 413
    kind = _image_kind(data[:16])
    if kind is None:
        return jsonify({"success": False, "error": "Use a PNG, JPEG or WebP image"}), 415
    STAGE_LAYOUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    # The new picture first, whole, then the old one: a power cut in between
    # leaves a picture either way.
    old = _stage_background_file()
    new = STAGE_LAYOUT_FILE.parent / f"stage_background.{kind}"
    atomic_file.write_bytes(new, data)
    if old and old != new:
        old.unlink(missing_ok=True)
    _show_changed(show_snapshot.STAGE_BACKGROUND)
    return jsonify({"success": True, "background": _stage_background_version()})


@app.route("/api/stage/background", methods=["DELETE"])
def delete_stage_background():
    path = _stage_background_file()
    if path:
        path.unlink(missing_ok=True)
        _show_changed(show_snapshot.STAGE_BACKGROUND)
    return jsonify({"success": True, "background": None})


def _live_fixture_colors(fixtures: list, values: dict, channel_info_fn) -> list:
    """Turn current DMX values into one display colour per fixture.

    *values* is keyed by absolute 1-based channel number (int or str, as
    /api/channel_values returns it). *channel_info_fn(fixture)* returns the
    fixture's resolved channel list (offset + role). A fixture whose channels
    carry no colour or dimmer role gets ``rgb: None`` so the UI can draw it
    neutral, and ``level`` is the brightest of its channels (0–255) so a lit
    fixture without a colour role still reads as on.
    """
    lookup = {str(k): v for k, v in (values or {}).items()}
    out = []
    for fixture in fixtures:
        base = int(fixture.get("universe", 0)) * 512 + int(fixture.get("address", 0))
        channels = []
        level = 0
        for ci in channel_info_fn(fixture):
            offset = int(ci.get("offset", 0))
            try:
                value = int(lookup.get(str(base + offset + 1), 0))
            except (TypeError, ValueError):
                value = 0
            level = max(level, value)
            channels.append({"offset": offset, "role": ci.get("role"), "value": value})
        rgb = _fixture_values_to_rgb(channels)
        out.append({
            "id": fixture.get("id"),
            "name": fixture.get("name", ""),
            "rgb": list(rgb) if rgb else None,
            "level": level,
        })
    return out


@app.route("/api/stage/colors", methods=["GET"])
def stage_colors():
    """Current display colour of every fixture, for the Stage tab.

    Returns ``{"fixtures": [{"id", "name", "stage_label", "rgb": [r, g, b] | null,
    "level"}]}``, left to right on the Stage plan (unplaced fixtures after).
    Uses the same colour maths as the scene swatches, applied to live output.
    """
    try:
        fixtures = stage_names.stage_ordered(get_workspace_fixtures(), _load_stage_layout())
    except Exception as e:
        return jsonify({"fixtures": [], "error": str(e)}), 500
    values = get_current_channel_values()
    colours = _live_fixture_colors(fixtures, values, _fixture_channels_info)
    for out, f in zip(colours, fixtures, strict=True):
        out["stage_label"] = f["stage_label"]
    return jsonify({"fixtures": colours})


# ----------------------------------------------------------------------------
# Scene management — describe / delete / rename / duplicate
# ----------------------------------------------------------------------------

def _scene_value_breakdown(scene_root, fixtures=None) -> list:
    """Convert a scene <Function> element to a fixture-keyed value breakdown.

    Returns a list of dicts:
        [{ "fixture_id": 0, "fixture_name": "SlimPAR Pro",
           "channels": [{ "offset": 0, "name": "Dimmer", "value": 200 }, ...] }, ...]

    The channel name comes from the .qxf parser when available.
    """
    if fixtures is None:
        fixtures = get_workspace_fixtures()
    fixtures_by_id = {str(f["id"]): f for f in fixtures}
    out = []
    for fixture_val in _find_children(scene_root, "FixtureVal"):
        fid = fixture_val.get("ID")
        fixture = fixtures_by_id.get(str(fid))
        if not fixture or not fixture_val.text:
            continue

        raw_parts = [p.strip() for p in fixture_val.text.split(",") if p.strip() != ""]
        pairs = []
        for i in range(0, len(raw_parts) - 1, 2):
            try:
                pairs.append((int(raw_parts[i]), int(raw_parts[i + 1])))
            except ValueError:
                continue
        if not pairs:
            continue

        channel_info = _fixture_channels_info(fixture)
        info_by_offset = {ci["offset"]: ci for ci in channel_info}

        channels = []
        for offset, value in _decode_fixture_val_pairs(pairs, int(fixture.get("channels", 0))):
            ci = info_by_offset.get(offset, {})
            channels.append({
                "offset": offset,
                "name": ci.get("name", f"Ch {offset + 1}"),
                "role": ci.get("role"),
                "value": value,
            })

        out.append({
            "fixture_id": int(fid),
            "fixture_name": fixture.get("name", ""),
            "channels": channels,
        })
    return out


def _rgb_hex(rgb) -> str | None:
    """(r, g, b) as "#rrggbb", or None for no colour."""
    if not rgb:
        return None
    return "#" + "".join(f"{max(0, min(255, int(v))):02x}" for v in rgb[:3])


def _scene_colors(scene_root, fixtures=None) -> list:
    """The colour a scene gives each fixture it sets, in workspace order:
    "#rrggbb", or None for a fixture whose levels carry no colour."""
    breakdown = _scene_value_breakdown(scene_root, fixtures=fixtures)
    return [_rgb_hex(_fixture_values_to_rgb(fix["channels"])) for fix in breakdown]


def _palette_colors(values: dict, fixtures: list, channel_info_fn) -> list:
    """The colour a palette gives each fixture it covers: "#rrggbb", or None
    when the levels it sets on that fixture carry no colour.

    *values* is the palette's {"absolute channel": level}. Only the channels
    the palette sets count, so a colour palette without a dimmer shows its
    colour at full, and an intensity palette shows as grey at its level.
    Fixtures it doesn't touch are left out."""
    lookup = {}
    for k, v in (values or {}).items():
        try:
            lookup[int(k)] = int(v)
        except (TypeError, ValueError):
            continue
    out = []
    for fixture in fixtures:
        try:
            base = int(fixture.get("universe", 0)) * 512 + int(fixture.get("address", 0))
        except (TypeError, ValueError):
            continue
        channels = []
        for ci in channel_info_fn(fixture):
            ch = base + int(ci.get("offset", 0)) + 1
            if ch in lookup:
                channels.append({"offset": ci.get("offset", 0), "role": ci.get("role"), "value": lookup[ch]})
        if channels:
            out.append(_rgb_hex(_fixture_values_to_rgb(channels)))
    return out


def _scene_swatch_svg(scene_root, fixtures=None) -> str:
    """Return a data:image/svg+xml URI with one color band per fixture.

    Falls back to a dark neutral strip when no color roles are resolvable.
    """
    colors = _scene_colors(scene_root, fixtures=fixtures)
    if not colors:
        return _neutral_swatch_svg()

    bands = []
    for hexcol in colors:
        if hexcol:
            r, g, b = (int(hexcol[i:i + 2], 16) for i in (1, 3, 5))
            bands.append(f"rgb({r},{g},{b})")
        else:
            bands.append("rgb(34,34,34)")

    n = len(bands)
    bw = 100.0 / n
    # Use viewBox="0 0 100 1" coordinate space — no % units needed, no extra encoding.
    rects = "".join(
        f"<rect x='{i * bw:.3f}' y='0' width='{bw:.3f}' height='1' fill='{col}'/>"
        for i, col in enumerate(bands)
    )
    svg = (
        f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 1' "
        f"preserveAspectRatio='none'>{rects}</svg>"
    )
    # Encode for safe embedding in CSS url('...') inside an HTML style="" attribute.
    encoded = svg.replace("<", "%3C").replace(">", "%3E").replace("'", "%27")
    return f"data:image/svg+xml;charset=utf-8,{encoded}"


def _neutral_swatch_svg() -> str:
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1 1'>"
        "<rect width='1' height='1' fill='rgb(34,34,34)'/></svg>"
    )
    encoded = svg.replace("<", "%3C").replace(">", "%3E").replace("'", "%27")
    return f"data:image/svg+xml;charset=utf-8,{encoded}"


def _get_scene_swatch(scene_id: int, scene_elem, workspace_mtime: float, fixtures=None) -> str | None:
    """Return cached swatch URI for a scene, re-computing when workspace changed."""
    global _scene_swatch_cache, _scene_swatch_cache_mtime
    if workspace_mtime != _scene_swatch_cache_mtime:
        _scene_swatch_cache.clear()
        _scene_swatch_cache_mtime = workspace_mtime
    if scene_id not in _scene_swatch_cache:
        try:
            _scene_swatch_cache[scene_id] = _scene_swatch_svg(scene_elem, fixtures=fixtures)
        except Exception:
            _scene_swatch_cache[scene_id] = None
    return _scene_swatch_cache[scene_id]


def _get_scene_colors(scene_id: int, scene_elem, workspace_mtime: float, fixtures=None) -> list:
    """Cached _scene_colors for a scene; shares the swatch cache and its
    invalidation (the workspace changing, or a scene being saved)."""
    _get_scene_swatch(scene_id, scene_elem, workspace_mtime, fixtures=fixtures)
    key = ("colors", scene_id)
    if key not in _scene_swatch_cache:
        try:
            _scene_swatch_cache[key] = _scene_colors(scene_elem, fixtures=fixtures)
        except Exception:
            _scene_swatch_cache[key] = []
    return _scene_swatch_cache[key]


@app.route("/api/scenes/<path:scene_id>", methods=["GET"])
def describe_scene(scene_id):
    """Return the contents of a saved scene: fixture/channel/value breakdown."""
    scene = _find_scene_element(scene_id)
    if scene is None:
        return jsonify({"success": False, "error": f"Scene not found: {scene_id}"}), 404
    return jsonify({
        "success": True,
        "scene": {
            "id": int(scene.get("ID", "0")) if (scene.get("ID") or "").isdigit() else scene.get("ID"),
            "name": scene.get("Name", ""),
            "path": scene.get("Path", ""),
        },
        "fixtures": _scene_value_breakdown(scene),
    })


@app.route("/api/scenes/<path:scene_id>", methods=["DELETE"])
def delete_scene(scene_id):
    """Delete a saved scene from the workspace permanently."""
    try:
        with _WORKSPACE_LOCK:
            tree = ET.parse(WORKSPACE_PATH)
            root = tree.getroot()
            engine = _engine_element(root)
            if engine is None:
                return jsonify({"success": False, "error": "No Engine element in workspace"}), 500

            needle = str(scene_id).strip().lower()
            ns = "http://www.qlcplus.org/Workspace"
            target = None
            for func in list(engine.findall(f"{{{ns}}}Function")) + list(engine.findall("Function")):
                if func.get("Type") != "Scene":
                    continue
                if func.get("ID") == str(scene_id) or (func.get("Name") or "").lower() == needle:
                    target = func
                    break
            if target is None:
                return jsonify({"success": False, "error": f"Scene not found: {scene_id}"}), 404

            engine.remove(target)
            _atomic_write_tree(tree)
        return jsonify({
            "success": True,
            "deleted": {"id": target.get("ID"), "name": target.get("Name")},
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/scenes/<path:scene_id>", methods=["PATCH"])
def rename_scene(scene_id):
    """Rename a scene or set its fade-in.

    Body: { "name": "New Name", "path": "AI Generated", "fade_ms": 2000 }
    fade_ms is the scene's own fade-in (QLC+ <Speed FadeIn>), used when it's
    recalled without a fade of its own."""
    data = request.get_json(silent=True) or {}
    new_name = _text_field(data, "name")
    new_path = _text_field(data, "path", None)
    fade_ms = None
    if data.get("fade_ms", data.get("fade")) not in (None, ""):
        fade_ms = _parse_time_ms(data.get("fade_ms", data.get("fade")))
        if fade_ms is None or fade_ms < 0 or fade_ms > cue_stack.MAX_TIME_MS:
            return jsonify({"success": False, "error": "fade_ms must be a time from 0 to 1 hour"}), 400
    if not new_name and new_path is None and fade_ms is None:
        return jsonify({"success": False, "error": "Provide name, path and/or fade_ms"}), 400

    try:
        with _WORKSPACE_LOCK:
            tree = ET.parse(WORKSPACE_PATH)
            root = tree.getroot()
            engine = _engine_element(root)
            if engine is None:
                return jsonify({"success": False, "error": "No Engine element in workspace"}), 500

            needle = str(scene_id).strip().lower()
            ns = "http://www.qlcplus.org/Workspace"
            target = None
            for func in list(engine.findall(f"{{{ns}}}Function")) + list(engine.findall("Function")):
                if func.get("Type") != "Scene":
                    continue
                if func.get("ID") == str(scene_id) or (func.get("Name") or "").lower() == needle:
                    target = func
                    break
            if target is None:
                return jsonify({"success": False, "error": f"Scene not found: {scene_id}"}), 404

            if new_name:
                target.set("Name", new_name)
            if new_path is not None:
                target.set("Path", new_path)
            if fade_ms is not None:
                _set_scene_fade_in(target, fade_ms)
            _atomic_write_tree(tree)
        return jsonify({
            "success": True,
            "scene": {
                "id": target.get("ID"),
                "name": target.get("Name"),
                "path": target.get("Path", ""),
                "fade_ms": _scene_fade_in_ms(target),
            },
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


def _set_scene_fade_in(scene, fade_ms: int) -> None:
    speeds = _find_children(scene, "Speed")
    if speeds:
        speeds[0].set("FadeIn", str(int(fade_ms)))
        return
    ns = "http://www.qlcplus.org/Workspace"
    tag = f"{{{ns}}}Speed" if scene.tag.startswith("{") else "Speed"
    speed = ET.Element(tag, {"FadeIn": str(int(fade_ms)), "FadeOut": "0", "Duration": "0"})
    scene.insert(0, speed)


def _find_scene_function(engine, scene_id):
    needle = str(scene_id).strip().lower()
    ns = "http://www.qlcplus.org/Workspace"
    for func in list(engine.findall(f"{{{ns}}}Function")) + list(engine.findall("Function")):
        if func.get("Type") == "Scene" and (
                func.get("ID") == str(scene_id) or (func.get("Name") or "").lower() == needle):
            return func
    return None


@app.route("/api/scenes/<path:scene_id>/record", methods=["POST"])
def record_scene(scene_id):
    """Update a scene from the rig: its levels become the current output.

    Keeps the fixtures the scene already has; {"all": true} (or a scene with
    no fixtures yet) takes every fixture in the workspace."""
    data = request.get_json(silent=True) or {}
    if _find_scene_element(scene_id) is None:
        return jsonify({"success": False, "error": f"Scene not found: {scene_id}"}), 404
    fixtures = {str(f["id"]): f for f in get_workspace_fixtures()}
    values = get_current_channel_values()
    if not values:
        return jsonify({"success": False, "error": "Could not read current channel values"}), 503
    try:
        with _WORKSPACE_LOCK:
            tree = ET.parse(WORKSPACE_PATH)
            root = tree.getroot()
            engine = _engine_element(root)
            target = _find_scene_function(engine, scene_id) if engine is not None else None
            if target is None:
                return jsonify({"success": False, "error": f"Scene not found: {scene_id}"}), 404
            existing = _find_children(target, "FixtureVal")
            keep = [fv.get("ID") for fv in existing if fv.get("ID") in fixtures]
            ids = list(fixtures) if data.get("all") or not keep else keep
            for fv in existing:
                target.remove(fv)
            ns = "http://www.qlcplus.org/Workspace"
            tag = f"{{{ns}}}FixtureVal" if target.tag.startswith("{") else "FixtureVal"
            for fid in ids:
                f = fixtures[fid]
                pairs = []
                for offset in range(int(f["channels"])):
                    abs_ch = f["universe"] * 512 + f["address"] + offset + 1
                    pairs.append(f"{offset},{int(values.get(abs_ch, 0) or 0)}")
                el = ET.SubElement(target, tag, {"ID": fid})
                el.text = ",".join(pairs)
            _atomic_write_tree(tree)
        _bust_scene_swatch_cache()
        return jsonify({"success": True, "scene": {"id": target.get("ID"), "name": target.get("Name")},
                        "fixtures": len(ids)})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/scenes/<path:scene_id>/duplicate", methods=["POST"])
def duplicate_scene(scene_id):
    """Duplicate an existing scene under a new name. Body: { "name": "..." }"""
    data = request.get_json(silent=True) or {}
    new_name = _text_field(data, "name")
    if not new_name:
        return jsonify({"success": False, "error": "name is required"}), 400
    if "/" in new_name:
        return _name_slash_response()

    try:
        import copy as _copy
        with _WORKSPACE_LOCK:
            tree = ET.parse(WORKSPACE_PATH)
            root = tree.getroot()
            engine = _engine_element(root)
            if engine is None:
                return jsonify({"success": False, "error": "No Engine element in workspace"}), 500

            needle = str(scene_id).strip().lower()
            ns = "http://www.qlcplus.org/Workspace"
            source = None
            for func in list(engine.findall(f"{{{ns}}}Function")) + list(engine.findall("Function")):
                if func.get("Type") != "Scene":
                    continue
                if func.get("ID") == str(scene_id) or (func.get("Name") or "").lower() == needle:
                    source = func
                    break
            if source is None:
                return jsonify({"success": False, "error": f"Scene not found: {scene_id}"}), 404
            for func in list(engine.findall(f"{{{ns}}}Function")) + list(engine.findall("Function")):
                if func.get("Type") == "Scene" and (func.get("Name") or "").lower() == new_name.lower():
                    return jsonify({"success": False, "error": f"A scene called {new_name} already exists"}), 409

            clone = _copy.deepcopy(source)
            clone.set("Name", new_name)
            new_id = get_next_scene_id()
            clone.set("ID", str(new_id))
            engine.append(clone)
            _atomic_write_tree(tree)
        return jsonify({
            "success": True,
            "scene": {
                "id": new_id,
                "name": new_name,
                "source_id": source.get("ID"),
                "source_name": source.get("Name"),
            },
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ----------------------------------------------------------------------------
# identify_fixture — visual ping
# ----------------------------------------------------------------------------

async def _identify_fixture_async(fixture, duration=2.0, pulses=4):
    """Flash a fixture's dimmer/brightness channels on-off-on-off then restore.

    Uses the persistent QLC+ WebSocket. Total pattern time ≈ `duration`
    seconds spread across `pulses` on-off cycles, then a final restore frame.
    """
    ws = await _ensure_qlc_ws()
    roles = _fixture_roles(fixture)
    brightness_offsets = roles.get("brightness", [])
    if not brightness_offsets:
        # Fall back to channel 0 if we can't find a brightness channel
        brightness_offsets = [0]

    # Read current values so we can restore them when done
    max_ch = fixture["universe"] * 512 + fixture["address"] + fixture["channels"]
    current = await _fetch_channel_values(max_ch)

    abs_channels = [_absolute_channel(fixture, offset) for offset in brightness_offsets]
    half_period = duration / (pulses * 2) if pulses > 0 else 0.25

    async def _send(value):
        commands = [f"CH|{ch}|{value}" for ch in abs_channels]
        async with _qlc_ws_lock:
            for cmd in _flash.filter_commands(commands):
                await ws.send(cmd)

    try:
        for _ in range(pulses):
            await _send(255)
            await asyncio.sleep(half_period)
            await _send(0)
            await asyncio.sleep(half_period)
        # Restore previous values
        restore_commands = [f"CH|{ch}|{int(current.get(ch, 0))}" for ch in abs_channels]
        async with _qlc_ws_lock:
            for cmd in _flash.filter_commands(restore_commands):
                await ws.send(cmd)
        return True
    except Exception as e:
        print(f"identify_fixture error: {e}")
        return False


@app.route("/api/fixtures/<int:fixture_id>/identify", methods=["POST"])
def identify_fixture(fixture_id):
    """Pulse a single fixture so the user can visually identify which is which.

    Body (optional):
        { "duration": 2.0, "pulses": 4 }
    """
    fixtures = get_workspace_fixtures()
    match = next((f for f in fixtures if int(f["id"]) == int(fixture_id)), None)
    if match is None:
        return jsonify({"success": False, "error": f"Fixture {fixture_id} not found"}), 404

    data = request.get_json(silent=True) or {}
    try:
        duration = max(0.5, min(10.0, float(data.get("duration", 2.0))))
    except (TypeError, ValueError):
        duration = 2.0
    try:
        pulses = max(1, min(10, int(data.get("pulses", 4))))
    except (TypeError, ValueError):
        pulses = 4

    try:
        success = _qlc_run(
            _identify_fixture_async(match, duration=duration, pulses=pulses),
            timeout=duration + 5,
        )
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

    return jsonify({
        "success": success,
        "fixture": {
            "id": match["id"],
            "name": match["name"],
        },
        "duration": duration,
        "pulses": pulses,
    })


# ----------------------------------------------------------------------------
# blackout — instant zero on all (or grouped) fixtures
# ----------------------------------------------------------------------------

def _do_blackout(target_groups=None, *, pause_cue_lists=True):
    """Instantly drive every channel of the targeted fixtures to 0.

    Distinct from fade(target:0, duration:0) because it writes EVERY channel
    on the fixture (not just brightness-role channels), so any active strobe,
    macro, or color state is also cleared. Use for "kill it all" moments.
    """
    global _fade_gen, _blackout_seq
    if has_request_context() and _FLASH_ENVIRON_KEY in request.environ:
        request.environ[_FLASH_ENVIRON_KEY]["dark"] += 1
    fixtures = _target_fixtures(target_groups)
    stopped_taps: list[str] = []
    if target_groups is None:
        if pause_cue_lists:
            # First, and with no wait before it: a cue stack move that is
            # part-way through, or queued behind one, sees this and leaves
            # the rig dark (#457). Not for a timeline's own blackout cue,
            # which is part of the show the move is starting.
            _blackout_seq += 1
        # A full blackout stops everything that could bring the rig back up a
        # moment later (#161): a cue stack fade or follow, effects, look and
        # brightness fades, audio-reactive lighting, tap and audio chases, and
        # (unless a cue list's own cue fired it) running timed cue lists,
        # which pause where they are so GO/resume carries on.
        if _stack_rt.get("timeline") is None or _stack_rt["following"]:
            # A stack cue's timeline keeps its watch: it pauses with the
            # timeline (or the blackout is one of the timeline's own cues).
            _cue_stack_cancel()
            # A follow already handed to the hub checks the run before it GOes.
            _stack_rt["run"] += 1
        _fx_stop(None, restore=False)
        _look_cancel()
        _fade_gen += 1
        _flash_strobe_stop(restore=False)
        _flash_drop_all()
        _stop_audio_react(restore=False)
        stopped_taps = [c for c in list(_tap_runners) if _stop_tap_runner(c, teardown=False)]
        with _active_audio_chases_lock:
            audio_chases = list(_active_audio_chases)
        for chase_key in audio_chases:
            _stop_audio_chase(chase_key)
        if pause_cue_lists:
            for cl_id, entry in list(_active_cue_lists.items()):
                if "clock" in entry and not entry["clock"]["paused"]:
                    _cue_list_transport(cl_id, "pause")
    else:
        # A group blackout lets go of held flashes first, so none of them
        # keeps a blacked-out fixture lit.
        _flash_release(everything=True)

    updates = []
    for fixture in fixtures:
        for offset in range(int(fixture.get("channels", 0))):
            updates.append((_absolute_channel(fixture, offset), 0))

    # A test on a channel going dark is over: releasing it later could light it again.
    _channel_test_drop({channel for channel, _ in updates})
    success = set_channel_values(updates) if updates else True
    error = "" if success else "Blackout didn't reach the lights: QLC+ didn't take the write"
    if target_groups is None and success:
        # Zeroed channels don't stop a chase running inside QLC+: its next
        # step would light the rig again.
        stuck = _stop_qlc_chases()
        if stuck:
            success = False
            error = "Blackout didn't stop every chase: QLC+ didn't take the stop for " + \
                ", ".join(str(fid) for fid in stuck)
    # Other screens show a tap chase as running until told. Said after the
    # write, so nothing here can hold up the lights going dark.
    for chase_id in stopped_taps:
        chase = _find_function_element(chase_id, function_type="Chaser")
        _emit("chase_stopped", {"chase_id": int(chase_id),
                                "chase_name": chase.get("Name") if chase is not None else None})
    if target_groups is None and success:
        # Show mode shows BLACKOUT until a GO, a restore or any light comes
        # back; only once the blackout has reached QLC+.
        _stack_rt["blackout"] = True
        _emit_cue_stack_state()
    return {
        "success": success,
        "fixtures": len(fixtures),
        "channels_zeroed": len(updates),
        "groups": target_groups,
        "error": error,
    }


# ----------------------------------------------------------------------------
# Grand master — QLC+'s own output master (see grand_master.py)
# ----------------------------------------------------------------------------

def _gm_file_read() -> dict:
    try:
        data = json.loads(GRAND_MASTER_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _gm_file_update(**changes) -> None:
    data = _gm_file_read()
    data.update(changes)
    data = {k: v for k, v in data.items() if v is not None}
    try:
        GRAND_MASTER_FILE.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(GRAND_MASTER_FILE, json.dumps(data))
    except OSError as e:
        log.warning("grand_master_save_failed", error=str(e))


def _load_grand_master() -> int:
    return grand_master.stored_level(_gm_file_read())


def _save_grand_master(level: int) -> None:
    _gm_file_update(value=int(level))


def _ensure_even_master() -> int:
    """Force LTP on the colour channels of fixtures that have a dimmer, in
    the live workspace, so the grand master scales every fixture once (see
    grand_master.py). Returns how many fixtures changed; 0 when all are set."""
    ns = "http://www.qlcplus.org/Workspace"
    with _WORKSPACE_LOCK:
        if not WORKSPACE_PATH.exists():
            return 0
        tree = ET.parse(WORKSPACE_PATH)
        changed = 0
        for el in _fixture_elements(tree.getroot()):
            offsets = grand_master.even_ltp_offsets(_fixture_channels_info(_fixture_to_dict(el)))
            if not offsets:
                continue
            ltp = el.find(f"{{{ns}}}ForcedLTP")
            text = grand_master.merged_forced_ltp(ltp.text if ltp is not None else None, offsets)
            if text is None:
                continue
            if ltp is None:
                ltp = ET.SubElement(el, f"{{{ns}}}ForcedLTP")
            ltp.text = text
            changed += 1
        if changed:
            ET.register_namespace("", ns)
            _atomic_write_tree(tree)
    return changed


_even_pending_cache = {"at": 0.0, "value": False}


def _even_master_pending() -> bool:
    """True while QLC+ is still running the workspace it loaded before the
    marks went in (it reads them on its next start)."""
    stamp = _gm_file_read().get("even_pending_qlc_start")
    if not stamp or MOCK_DMX or not HOST.can("qlc_restart"):
        return False
    now = time.time()
    if now - _even_pending_cache["at"] < 10:
        return _even_pending_cache["value"]
    current = _qlc_service_started_at()
    pending = bool(current) and current == stamp
    if current and not pending:
        _gm_file_update(even_pending_qlc_start=None)   # QLC+ restarted since
    _even_pending_cache.update(at=now, value=pending)
    return pending


def _add_missing_workspace_doctypes() -> list:
    """Put the DOCTYPE back in workspace files that lost it (#434): the
    active one, autostart.qxw and the named ones. Older versions of the
    server wrote them without it, so QLC+ loaded nothing from them; it
    loads the fixed file the next time it starts. Returns the names fixed."""
    paths = {WORKSPACE_PATH, WORKSPACE_DIR / "autostart.qxw"}
    with contextlib.suppress(OSError):
        paths.update(WORKSPACE_DIR.glob("*.qxw"))
    fixed = []
    with _WORKSPACE_LOCK:
        for path in sorted(paths):
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            data = workspace_file.with_doctype(raw)
            if data == raw:
                continue
            try:
                missing = _workspace_missing_fixtures(raw)
            except Exception:       # noqa: BLE001 - can't tell: leave the file as it is
                missing = [{}]
            if missing:
                # QLC+ couldn't load it anyway: stock QLC+ stops at a dialog
                # and never opens its web port (#352). Leave it as it was.
                names = ", ".join(f"{m.get('manufacturer', '?')} {m.get('model', '?')}" for m in missing)
                print(f"workspace DOCTYPE: left {path.name} as it is; fixture definitions missing: {names}")
                continue
            try:
                atomic_file.write_bytes(path, data)
            except OSError as e:
                print(f"workspace DOCTYPE: couldn't fix {path.name}: {e}")
                continue
            fixed.append(path.name)
    if fixed:
        print(f"workspace DOCTYPE: added to {', '.join(fixed)}; QLC+ loads them from its next start")
    if WORKSPACE_PATH.name in fixed and HOST.can("qlc_restart") and not MOCK_DMX:
        # The running QLC+ has none of the workspace yet: the grand master
        # card asks for the restart that loads it, like a new even-master mark.
        stamp = _qlc_service_started_at()
        if stamp:
            _gm_file_update(even_pending_qlc_start=stamp)
    return fixed


def _mark_even_master_at_startup() -> None:
    try:
        changed = _ensure_even_master()
    except Exception as e:
        print(f"even-master marks skipped: {type(e).__name__}: {e}")
        return
    if changed and HOST.can("qlc_restart") and not MOCK_DMX:
        stamp = _qlc_service_started_at()
        if stamp:
            _gm_file_update(even_pending_qlc_start=stamp)
        print(f"even master: marked {changed} fixture(s); applies when QLC+ next restarts")


_grand_master_level = _load_grand_master()


def _grand_master_state() -> dict:
    level = _grand_master_level
    return {"value": level, "percent": grand_master.percent(level), "mock": MOCK_DMX,
            "scales": "even", "restart_needed": _even_master_pending()}


@app.route("/api/grand_master", methods=["GET"])
def get_grand_master():
    """The grand master level. It scales every intensity channel (dimmers and
    red/green/blue/amber/white) in QLC+ on output; stored looks never change."""
    return jsonify(_grand_master_state())


@app.route("/api/grand_master/apply", methods=["POST"])
def apply_even_grand_master():
    """Restart QLC+ so it loads the even-master marks. The look comes back
    on its own after the restart (see _restore_after_qlc_restart)."""
    changed = _ensure_even_master()
    if MOCK_DMX or not HOST.can("qlc_restart"):
        return jsonify({"success": True, "marked": changed, "restarted": False})
    result = _restart_qlc()
    _even_pending_cache.update(at=0.0)
    if not result.get("success"):
        return jsonify({"success": False, "error": result.get("error") or "QLC+ didn't restart"}), 502
    return jsonify({"success": True, "marked": changed, "restarted": True})


@app.route("/api/grand_master", methods=["POST"])
def set_grand_master():
    """Body: {"value": 0-255} or {"percent": 0-100}."""
    global _grand_master_level
    level, err = grand_master.level_from_body(request.get_json(silent=True))
    if err:
        return jsonify({"success": False, "error": err}), 400
    try:
        _qlc_run(_qlc_send_commands([grand_master.command(level)]), timeout=5)
    except Exception as e:
        return jsonify({"success": False, "error": f"QLC+ didn't take it: {type(e).__name__}"}), 502
    _grand_master_level = level
    _save_grand_master(level)
    state = _grand_master_state()
    _emit("grand_master", {"value": level, "percent": state["percent"]})
    return jsonify({"success": True, **state})


@app.route("/api/blackout", methods=["POST"])
def blackout():
    """Instantly drive every channel of the targeted fixtures to 0.

    Body (optional): { "groups": ["key-lights"] }  # defaults to all fixtures
    """
    data = request.get_json(silent=True) or {}
    target_groups = data.get("groups") or None
    result = _do_blackout(target_groups)
    return jsonify(result), 200 if result["success"] else 502


# ----------------------------------------------------------------------------
# batch_action — dispatch multiple actions in a single HTTP round trip
# ----------------------------------------------------------------------------

@app.route("/api/batch", methods=["POST"])
def batch_action():
    """Execute an ordered list of actions in one request.

    Body:
        {
          "actions": [
            { "action": "adjust_color", "parameters": {"color": "warm"}, "groups": ["key-lights"] },
            { "action": "adjust_color", "parameters": {"color": "cool"}, "groups": ["fill-lights"] },
            { "action": "fade", "parameters": {"target": "0", "duration": "5"} }
          ]
        }

    Returns a per-action result array plus an aggregate success flag.
    Stops on first failure and reports which step broke; remaining
    actions are skipped (stop_on_error: true by default).
    """
    import time as _time
    data = request.get_json(silent=True) or {}
    actions = data.get("actions") or []
    stop_on_error = data.get("stop_on_error", True)

    if not isinstance(actions, list) or not actions:
        return jsonify({"success": False, "error": "Provide non-empty 'actions' array"}), 400

    # Cap batch size to prevent amplification abuse (audit item #32)
    MAX_BATCH_SIZE = 20
    if len(actions) > MAX_BATCH_SIZE:
        return jsonify({
            "success": False,
            "error": f"Too many actions ({len(actions)}). Maximum is {MAX_BATCH_SIZE} per request.",
        }), 400

    results = []
    overall_success = True
    t0 = _time.time()

    for i, step in enumerate(actions):
        if not isinstance(step, dict):
            results.append({"index": i, "success": False, "error": "step must be an object"})
            overall_success = False
            if stop_on_error:
                break
            continue

        action_data = {
            "action": step.get("action"),
            "parameters": step.get("parameters", {}) or {},
            "explanation": step.get("explanation", ""),
        }
        groups = step.get("groups") or None

        try:
            result = execute_lighting_action(action_data, target_groups=groups)
            results.append({
                "index": i,
                "action": action_data["action"],
                "success": result["success"],
                "output": result.get("output", ""),
                "error": result.get("error", "") if not result["success"] else "",
            })
            if not result["success"]:
                overall_success = False
                if stop_on_error:
                    break
        except Exception as e:
            results.append({
                "index": i,
                "action": action_data["action"],
                "success": False,
                "error": str(e),
            })
            overall_success = False
            if stop_on_error:
                break

    return jsonify({
        "success": overall_success,
        "executed": len(results),
        "total_requested": len(actions),
        "results": results,
        "debug": {
            "total_ms": round((_time.time() - t0) * 1000),
        },
    })


# =============================================================================
# Diagnostics surface (issue #9)
# =============================================================================
#
# test_dmx       — visible R/G/B sweep across every color-aware fixture
# get_logs      — read systemd journal for a known service (allowlisted)
# get_system   — Pi-level health: CPU temp, load, mem, disk, uptime, USB,
#                  service status
#
# All three are intended to help an agent / operator debug a misbehaving
# rig without SSHing in. None of them touch persistent state; test_dmx
# saves & restores channel values so the rig returns to its pre-test look.


# ----------------------------------------------------------------------------
# test_dmx
# ----------------------------------------------------------------------------

async def _test_dmx_async(fixtures, duration=5.0):
    """Drive a known-good R → G → B → off sweep across every color-aware
    fixture's channels, then restore the previous values.

    Phase split: 4 phases of duration/4 each (red, green, blue, off-restore).
    Within each phase we send one frame at the start; QLC+ holds it until
    the next frame.
    """
    ws = await _ensure_qlc_ws()

    # Snapshot pre-test channel values so we can restore precisely
    max_ch = 32
    for f in fixtures:
        max_ch = max(max_ch, f["universe"] * 512 + f["address"] + f["channels"])
    pre_values = await _fetch_channel_values(max_ch)

    # Collect (absolute_channel, role) tuples for every targeted fixture's
    # color-relevant channels. Falls back to brightness if no color roles
    # exist (e.g. single-channel dimmers — they'll just pulse on/off).
    color_role_priorities = [
        ("red", "green", "blue"),               # RGB fixtures
        ("warm", "cool", "amber"),              # WWA / tungsten fixtures
        ("white",),                             # white-only
    ]
    fixture_plans = []
    for fixture in fixtures:
        roles = _fixture_roles(fixture)
        plan = {}
        for triplet in color_role_priorities:
            if any(r in roles for r in triplet):
                for r in triplet:
                    if r in roles and isinstance(roles[r], int):
                        plan[r] = _absolute_channel(fixture, roles[r])
                break
        # Fall back to brightness/dimmer for fixtures without color channels
        if not plan and "brightness" in roles:
            plan["dimmer"] = _absolute_channel(fixture, roles["brightness"][0])
        fixture_plans.append((fixture, plan, roles))

    async def _send_frame(commands):
        async with _qlc_ws_lock:
            for cmd in _flash.filter_commands(commands):
                await ws.send(cmd)

    # Map phase → role pattern for each fixture type
    def _phase_value(plan, phase):
        """Return a {abs_channel: value} map for the given phase index."""
        out = {}
        for role, abs_ch in plan.items():
            if role == "red":
                out[abs_ch] = 255 if phase == 0 else 0
            elif role == "green":
                out[abs_ch] = 255 if phase == 1 else 0
            elif role == "blue":
                out[abs_ch] = 255 if phase == 2 else 0
            elif role == "warm":
                out[abs_ch] = 255 if phase == 0 else 0
            elif role == "cool":
                out[abs_ch] = 255 if phase == 2 else 0
            elif role == "amber":
                out[abs_ch] = 255 if phase == 1 else 0
            elif role == "white":
                out[abs_ch] = 255 if phase in (0, 1, 2) else 0
            elif role == "dimmer":
                out[abs_ch] = 255 if phase in (0, 1, 2) else 0
        return out

    phase_duration = max(0.5, duration / 4)
    try:
        for phase in range(3):
            commands = []
            for _fixture, plan, roles in fixture_plans:
                # Drive dimmer channel up too if it exists (so RGB-only
                # writes don't appear black due to a closed dimmer)
                if "dimmer" in roles and isinstance(roles["dimmer"], int):
                    dimmer_ch = _absolute_channel(_fixture, roles["dimmer"])
                    commands.append(f"CH|{dimmer_ch}|255")
                for ch, val in _phase_value(plan, phase).items():
                    commands.append(f"CH|{ch}|{val}")
            await _send_frame(commands)
            await asyncio.sleep(phase_duration)

        # Restore phase — push every channel that we touched back to its
        # pre-test value
        restore_commands = []
        seen_channels = set()
        for _fixture, plan, roles in fixture_plans:
            for ch in plan.values():
                seen_channels.add(ch)
            if "dimmer" in roles and isinstance(roles["dimmer"], int):
                seen_channels.add(_absolute_channel(_fixture, roles["dimmer"]))
        for ch in sorted(seen_channels):
            restore_commands.append(f"CH|{ch}|{int(pre_values.get(ch, 0))}")
        await _send_frame(restore_commands)
        return True
    except Exception as e:
        print(f"test_dmx error: {e}")
        return False


@app.route("/api/diagnostics/test_dmx", methods=["POST"])
def diagnostics_test_dmx():
    """Run a known-good color sweep across every targeted fixture.

    Body (optional):
        { "duration": 5.0, "groups": ["key-lights"] }

    Returns after the sweep completes (typically 5 seconds). Channel state
    is snapshotted before the test and restored at the end, so the rig
    returns to whatever it looked like before the call.
    """
    data = request.get_json(silent=True) or {}
    try:
        duration = max(2.0, min(30.0, float(data.get("duration", 5.0))))
    except (TypeError, ValueError):
        duration = 5.0
    target_groups = data.get("groups") or None
    fixtures = _target_fixtures(target_groups)

    if not fixtures:
        return jsonify({
            "success": False,
            "error": "No fixtures matched the request",
        }), 400

    try:
        success = _qlc_run(
            _test_dmx_async(fixtures, duration=duration),
            timeout=duration + 10,
        )
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

    return jsonify({
        "success": success,
        "fixtures_tested": len(fixtures),
        "duration": duration,
        "groups": target_groups,
        "pattern": "red → green → blue → restore",
    })


# ----------------------------------------------------------------------------
# get_logs — read systemd journals (allowlisted services only)
# ----------------------------------------------------------------------------

@app.route("/api/diagnostics/logs/<service>", methods=["GET"])
def diagnostics_logs(service):
    """Return the last N lines of a service's log.

    Path: /api/diagnostics/logs/<service>?n=50

    Allowed services are the host's log sources (on the Pi: qlcplus-web,
    lighting-control, lighting-mcp, nginx, dmx-monitor). Unknown service
    names are rejected (allowlist enforced — no shell injection surface).
    """
    sources = HOST.log_sources
    if service not in sources:
        return jsonify({
            "success": False,
            "error": f"Unknown service '{service}'. Allowed: {sorted(sources)}",
        }), 400

    try:
        n = int(request.args.get("n", 50))
    except (TypeError, ValueError):
        n = 50
    n = max(1, min(500, n))

    unit = sources[service]

    if not HOST.can("logs"):
        # When running remotely (e.g. developer workstation pointed at a
        # remote rig) we can't read journals directly — bail out clearly.
        return jsonify({
            "success": False,
            "error": "get_logs is only available when running on the Pi itself",
            "is_local": False,
        }), 503

    result = HOST.read_log(service, n)
    raw = result.get("output", "")
    lines = [line for line in raw.splitlines() if line.strip()]

    return jsonify({
        "success": result["success"],
        "service": service,
        "unit": unit,
        "lines_returned": len(lines),
        "lines_requested": n,
        "lines": lines,
        "error": result.get("error", "") if not result["success"] else "",
    })


# ----------------------------------------------------------------------------
# get_system_info — Pi-level health & inventory
# ----------------------------------------------------------------------------

def _filter_dmx_usb_lines(lines: list[str]) -> list[str]:
    """Filter `lsusb` lines down to DMX-interface candidates.

    Matching by name alone is not enough: the ENTTEC DMX USB Pro's FT232
    enumerates in `lsusb` as "Future Technology Devices International, Ltd
    FT232 Serial (UART) IC" — no "FTDI", "ENTTEC", or "DMX" substring —
    so the vendor id 0403 (FTDI) must be matched too.
    """
    keys = ("ftdi", "enttec", "dmx", "0403:")
    return [ln for ln in lines if any(k in ln.lower() for k in keys)]


# Bit positions documented for `vcgencmd get_throttled` (Raspberry Pi firmware).
_THROTTLED_BITS = (
    (0, "undervoltage_now"),
    (1, "freq_capped_now"),
    (2, "throttled_now"),
    (3, "soft_temp_limit_now"),
    (16, "undervoltage_since_boot"),
    (17, "freq_capped_since_boot"),
    (18, "throttled_since_boot"),
    (19, "soft_temp_limit_since_boot"),
)


def _qlc_package_status(version: str | None) -> dict | None:
    """Whether an installed qlcplus package has the web-server connection fix.

    QLC+ before 4.14.2 stops accepting web connections after its 30th
    (upstream 371deebde4), which wedges the control server until QLC+ is
    restarted. lights-pi's own builds (version containing "lightspi") carry
    the fix, including the patched 4.14.1. Pure; `version` is the Debian
    package version from dpkg-query, e.g. "4.14.1-1" or "4.14.4-0+lightspi1".
    """
    version = (version or "").strip()
    if not version:
        return None
    upstream = version.split(":", 1)[-1].split("-", 1)[0].split("~", 1)[0]
    try:
        parts = tuple(int(p) for p in upstream.split(".")[:3])
    except ValueError:
        return {"version": version, "connection_fix": None}
    fixed = "lightspi" in version or parts >= (4, 14, 2)
    return {"version": version, "connection_fix": fixed}


def _decode_throttled(raw: str) -> dict | None:
    """Decode `vcgencmd get_throttled` output (e.g. "throttled=0x50005").

    Returns None when the input doesn't parse. `ok` is True only when no
    flag has ever been set since boot — the since-boot bits are what make
    an intermittent brownout remotely observable after the fact.
    """
    text = (raw or "").strip()
    if "=" in text:
        text = text.split("=", 1)[1].strip()
    try:
        value = int(text, 16)
    except (TypeError, ValueError):
        return None
    issues = [name for bit, name in _THROTTLED_BITS if value & (1 << bit)]
    return {
        "raw": f"0x{value:x}",
        "ok": value == 0,
        "issues": issues,
    }


def _analyze_boot_history(prev_boot_tail: str, current_kernel_log: str) -> dict:
    """Classify whether the previous boot ended cleanly.

    Two independent signals, both usable without any state file:
      - the tail of the previous boot's journal (`journalctl -b -1 -n 40`):
        a clean shutdown always leaves a shutdown trail (systemd-shutdown,
        "Journal stopped", ...); an abrupt end (power loss, watchdog reset,
        kernel hang) leaves none.
      - the current boot's kernel log: ext4 logs "orphan cleanup" /
        "recovering journal" when the filesystem wasn't cleanly unmounted.

    Returns {"previous_boot_unclean": bool|None, "evidence": [...]} —
    None when there is nothing to judge from (no previous boot journal
    and no kernel evidence, e.g. journals not persistent).
    """
    clean_markers = (
        "journal stopped",
        "systemd-shutdown",
        "reached target final",
        "powering off",
        "rebooting",
        "shutting down",
    )
    fs_markers = ("orphan cleanup", "recovering journal", "not properly unmounted")

    prev = (prev_boot_tail or "").lower()
    kern = (current_kernel_log or "").lower()

    evidence = [m for m in fs_markers if m in kern]
    if prev and not any(m in prev for m in clean_markers):
        evidence.append("previous boot journal ends without a shutdown sequence")

    if not prev and not evidence:
        return {"previous_boot_unclean": None, "evidence": []}
    return {"previous_boot_unclean": bool(evidence), "evidence": evidence}


# Computed once per process — the answer cannot change within a boot, and
# dmx-monitor polls /api/diagnostics/system every 15 s.
_BOOT_HISTORY_CACHE: dict | None = None


def _boot_history() -> dict:
    global _BOOT_HISTORY_CACHE
    if _BOOT_HISTORY_CACHE is None:
        _BOOT_HISTORY_CACHE = _analyze_boot_history(*HOST.boot_journals())
    return _BOOT_HISTORY_CACHE


@app.route("/api/diagnostics/system", methods=["GET"])
def diagnostics_system():
    """Return Pi-level health info: CPU temp, load, memory, disk, uptime,
    USB devices (ENTTEC filter), and service status for the three services
    we manage.

    Most fields are best-effort — fields that aren't available on this
    platform (e.g. /sys/class/thermal on macOS dev machines) are reported
    as null rather than failing the whole call.
    """
    import shutil as _shutil

    out: dict = {
        "is_local": HOST.is_local,
        "platform": sys.platform,
    }

    # CPU temperature — Linux only
    try:
        out["cpu_temp_c"] = HOST.cpu_temp_c()
    except Exception:
        out["cpu_temp_c"] = None

    # Load average — POSIX
    try:
        load1, load5, load15 = os.getloadavg()
        out["load_avg"] = {"1m": round(load1, 2), "5m": round(load5, 2), "15m": round(load15, 2)}
    except (OSError, AttributeError):
        out["load_avg"] = None

    # Memory — /proc/meminfo (Linux only)
    mem = HOST.meminfo()
    if mem:
        total_kb = mem.get("MemTotal", 0)
        avail_kb = mem.get("MemAvailable", mem.get("MemFree", 0))
        used_kb = max(0, total_kb - avail_kb)
        out["memory"] = {
            "total_mb": round(total_kb / 1024, 1),
            "used_mb": round(used_kb / 1024, 1),
            "available_mb": round(avail_kb / 1024, 1),
            "used_pct": round((used_kb / total_kb) * 100, 1) if total_kb else None,
        }
    else:
        out["memory"] = None

    # Disk usage — / and /home if present
    disk = {}
    for mount in ("/", "/home"):
        try:
            usage = _shutil.disk_usage(mount)
            disk[mount] = {
                "total_gb": round(usage.total / (1024 ** 3), 1),
                "used_gb": round(usage.used / (1024 ** 3), 1),
                "free_gb": round(usage.free / (1024 ** 3), 1),
                "used_pct": round((usage.used / usage.total) * 100, 1),
            }
        except FileNotFoundError:
            continue
        except Exception:
            disk[mount] = None
    out["disk"] = disk

    # Uptime — /proc/uptime (Linux) seconds since boot
    try:
        seconds = HOST.uptime_s()
        if seconds is not None:
            out["uptime_seconds"] = int(seconds)
            # Human-readable summary
            d, rem = divmod(int(seconds), 86400)
            h, rem = divmod(rem, 3600)
            m, _ = divmod(rem, 60)
            parts = []
            if d:
                parts.append(f"{d}d")
            if h:
                parts.append(f"{h}h")
            if m or not parts:
                parts.append(f"{m}m")
            out["uptime_human"] = " ".join(parts)
        else:
            out["uptime_seconds"] = None
            out["uptime_human"] = None
    except Exception:
        out["uptime_seconds"] = None
        out["uptime_human"] = None

    # USB devices — filter to FTDI / ENTTEC related lines
    pi_health = HOST.can("pi_health")
    if pi_health:
        usb = HOST.usb_listing()
        if usb["success"]:
            all_lines = [ln for ln in usb["output"].splitlines() if ln.strip()]
            out["usb"] = {
                "all_count": len(all_lines),
                "dmx_related": _filter_dmx_usb_lines(all_lines),
                "dmx_count": _count_dmx_usb_lsusb(usb["output"]),
            }
        else:
            out["usb"] = None
    else:
        out["usb"] = None

    # Power health — undervoltage/throttle flags from the firmware. The
    # since-boot bits latch, so an intermittent brownout stays visible here
    # long after it happened.
    if pi_health:
        vc = HOST.power_flags()
        out["power"] = _decode_throttled(vc["output"]) if vc["success"] else None
    else:
        out["power"] = None

    # Previous-boot forensics — did the last boot end without a shutdown
    # sequence (power loss / watchdog reset / hang)?
    out["boot"] = _boot_history() if pi_health else None

    # Installed QLC+ package, and whether it has the web-server fix.
    if pi_health:
        q = HOST.qlc_package_version()
        out["qlc"] = _qlc_package_status(q["output"]) if q["success"] else None
    else:
        out["qlc"] = None

    # Service status for the three units (only when local).
    # Distinguishes "not_installed" (unit file missing) from "inactive"
    # (loaded but stopped) — see _systemd_unit_state. Lets the UI render
    # an "install MCP" affordance instead of just a red dot.
    services_status = {}
    if pi_health:
        for label, unit in HOST.units.items():
            if label == "nginx":
                continue  # nginx is optional and reporting failure noisy
            services_status[label] = HOST.unit_state(unit)
    out["services"] = services_status or None

    return jsonify({"success": True, **out})


# ----------------------------------------------------------------------------
# rf_scan — 2.4 GHz WiFi survey for wireless-DMX interference
# ----------------------------------------------------------------------------
#
# Wireless DMX transmitters (D-Fi Hub and similar) share the 2.4 GHz ISM
# band with WiFi. We can survey what the Pi's own WiFi radio hears there,
# but the transmitter itself is broadcast-only — there's no software
# readback of its channel or of what the receiver actually sees. QLC+ has
# no visibility into this either: it only knows DMX universe/channel
# addressing (which fixture gets which DMX slot), a completely separate
# layer from the transmitter's own RF channel, which lives entirely in the
# transmitter's own firmware/display. So the operator has to tell us what
# their transmitter is set to (from its own display) if they want a
# concrete overlap check — see _load_rf_settings / rf_settings routes.

_WIFI_NONOVERLAPPING_CHANNELS = (1, 6, 11)

# Chauvet's D-Fi Hub / Hub 2 manuals document 16 selectable channels
# (CH01-CH16) and an operating range of 2.412-2.484 GHz, but don't publish
# which frequency each channel number maps to. This assumes even spacing
# across that documented range — an ESTIMATE, not a verified table.
_DFI_CHANNEL_COUNT = 16
_DFI_FREQ_RANGE_MHZ = (2412.0, 2484.0)
_DFI_CHANNEL_SPACING_MHZ = (_DFI_FREQ_RANGE_MHZ[1] - _DFI_FREQ_RANGE_MHZ[0]) / (_DFI_CHANNEL_COUNT - 1)

# Effective-interference bands (dBm, after spectral-mask attenuation and
# power-summing every radio). Shared with the UI via the response so the
# spectrum bars and suggestions agree.
_RF_BAND_LOUD_DBM = -60.0
_RF_BAND_MODERATE_DBM = -75.0

# 802.11 OFDM transmit spectral mask for a 20 MHz channel, as
# (offset from centre MHz, attenuation dB) breakpoints: flat across the
# occupied ±9 MHz, -20 dBr at ±11, -28 dBr at ±20, -40 dBr at ±30. Values
# between breakpoints are linearly interpolated; beyond the last breakpoint
# an AP is treated as contributing nothing. 40 MHz (HT40) APs use the same
# shape stretched x2. The mask is a regulatory worst case — real radios
# usually roll off faster — so this errs towards flagging interference.
_WIFI_MASK_20MHZ = ((0.0, 0.0), (9.0, 0.0), (11.0, -20.0), (20.0, -28.0), (30.0, -40.0))

# What a Wi-Fi survey from the Pi structurally cannot tell you. Surfaced in
# the rf_scan response and as the last suggestion so nobody over-trusts it.
_RF_SCAN_LIMITATIONS = (
    "Only Wi-Fi access-point beacons are visible: Bluetooth, microwave ovens, "
    "other wireless DMX and other non-Wi-Fi 2.4 GHz gear don't show up.",
    "Levels are what the Pi's antenna hears where the Pi sits, not what the "
    "D-Fi receiver hears at the fixtures.",
    "One scan is a snapshot of beacon strength, not airtime; a busy network "
    "and an idle one at the same level look identical (the Pi 3's radio "
    "can't report channel busy-time).",
    "D-Fi channel frequencies are a linear estimate across 2412-2484 MHz; "
    "Chauvet doesn't publish the real table.",
)


def _dfi_channel_to_freq_mhz(channel):
    """Estimate a D-Fi-style transmitter's RF frequency for channel 1-16.
    See the module note above — this is a linear-spacing estimate, not a
    Chauvet-published mapping."""
    if channel is None or not (1 <= channel <= _DFI_CHANNEL_COUNT):
        return None
    lo, _hi = _DFI_FREQ_RANGE_MHZ
    return lo + (channel - 1) * _DFI_CHANNEL_SPACING_MHZ


def _wifi_mask_attenuation_db(offset_mhz, width_mhz=20):
    """Attenuation (dB, <= 0) of a Wi-Fi transmitter's power `offset_mhz`
    away from its centre frequency, per the 802.11 OFDM spectral mask
    (_WIFI_MASK_20MHZ, scaled for wider channels). None when the offset is
    past the mask's last breakpoint — i.e. no meaningful contribution."""
    scale = (width_mhz or 20) / 20.0
    d = abs(offset_mhz)
    points = [(x * scale, y) for x, y in _WIFI_MASK_20MHZ]
    if d > points[-1][0]:
        return None
    for (x0, y0), (x1, y1) in zip(points, points[1:], strict=False):
        if d <= x1:
            if x1 == x0:
                return y1
            return y0 + (y1 - y0) * (d - x0) / (x1 - x0)
    return points[-1][1]


def _radio_center_mhz(radio):
    return radio.get("center_freq_mhz") or radio.get("freq_mhz")


def _interference_at_freq_dbm(radios, freq_mhz):
    """Effective Wi-Fi interference (dBm) at freq_mhz: each radio's received
    signal attenuated by the spectral mask at that offset, then power-summed
    in milliwatts (two equal -80 dBm contributions make -77 dBm). Power-sum
    rather than "loudest wins" because a receiver sees all of them at once.
    None when no radio reaches this frequency."""
    if freq_mhz is None:
        return None
    total_mw = 0.0
    for r in radios:
        center = _radio_center_mhz(r)
        sig = r.get("signal_dbm")
        if center is None or sig is None:
            continue
        att = _wifi_mask_attenuation_db(freq_mhz - center, r.get("width_mhz") or 20)
        if att is None:
            continue
        total_mw += 10 ** ((sig + att) / 10.0)
    if total_mw <= 0:
        return None
    return 10 * math.log10(total_mw)


def _rf_band(dbm):
    """'loud' / 'moderate' / 'quiet' for an effective-interference level."""
    if dbm is None or dbm < _RF_BAND_MODERATE_DBM:
        return "quiet"
    return "loud" if dbm >= _RF_BAND_LOUD_DBM else "moderate"


def _dfi_channel_interference_dbm(radios, channel):
    """Score one D-Fi channel: the worst effective interference across its
    estimated frequency ± one channel spacing (~4.8 MHz). The margin hedges
    the linear channel→frequency estimate: the mask edge next to a loud AP
    is a cliff (0 → -20 dB within 2 MHz), so a channel that's only quiet at
    one exact frequency isn't a safe pick when the real frequency could be
    a channel away. Sampled every ~1.2 MHz. None = nothing reaches it."""
    f = _dfi_channel_to_freq_mhz(channel)
    if f is None:
        return None
    margin = _DFI_CHANNEL_SPACING_MHZ
    offsets = [margin * k / 4 for k in range(-4, 5)]
    vals = [v for v in (_interference_at_freq_dbm(radios, f + d) for d in offsets)
            if v is not None]
    return max(vals) if vals else None


def _bssid_radio_key(bssid):
    """Key identifying the physical radio behind a BSSID. Routers advertise
    extra SSIDs (guest, IoT) from the same radio using BSSIDs that differ
    only in the first octet — the locally-administered bits — so
    D8:0D:17:AF:09:30 and DE:0D:17:AF:09:30 are one radio. None if the
    BSSID doesn't parse."""
    if not bssid:
        return None
    parts = bssid.lower().split(":")
    if len(parts) != 6 or not all(len(p) == 2 for p in parts):
        return None
    return ":".join(parts[1:])


def _dedupe_radios(access_points):
    """Collapse access points that are the same physical radio (see
    _bssid_radio_key; same channel too) into one record carrying the
    loudest signal and every SSID it advertises. APs without a usable
    BSSID are kept as-is. Loudest first."""
    radios = {}
    order = []
    for i, ap in enumerate(access_points):
        rk = _bssid_radio_key(ap.get("bssid"))
        key = (rk, ap.get("channel")) if rk else ("#", i)
        ssid = ap.get("ssid") or "(hidden network)"
        if key not in radios:
            radios[key] = {**ap, "ssids": [ssid]}
            order.append(key)
            continue
        r = radios[key]
        if ssid not in r["ssids"]:
            r["ssids"].append(ssid)
        sig = ap.get("signal_dbm")
        if sig is not None and (r.get("signal_dbm") is None or sig > r["signal_dbm"]):
            r["signal_dbm"] = sig
    out = [radios[k] for k in order]
    out.sort(key=lambda r: r["signal_dbm"] if r.get("signal_dbm") is not None else -999, reverse=True)
    return out


def _radio_label(radio):
    names = radio.get("ssids") or [radio.get("ssid") or "(hidden network)"]
    return " / ".join(names)


def _load_rf_settings() -> dict:
    """Return saved wireless-DMX-transmitter settings ({} if never set).
    This is operator-entered (from the transmitter's own display) — there's
    no software readback of the transmitter's actual channel."""
    if not RF_SETTINGS_FILE.exists():
        return {}
    try:
        data = json.loads(RF_SETTINGS_FILE.read_text())
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _save_rf_settings(settings: dict) -> None:
    RF_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(RF_SETTINGS_FILE, json.dumps(settings, indent=2))


def _wifi_channel_from_freq(freq_mhz):
    """2.4 GHz center frequency (MHz) -> WiFi channel number, or None
    outside the 2.4 GHz band (e.g. 5 GHz results `iw scan` also returns)."""
    if freq_mhz is None:
        return None
    if 2412 <= freq_mhz <= 2472:
        return round((freq_mhz - 2407) / 5)
    if freq_mhz == 2484:
        return 14
    return None


_IW_BSS_RE = re.compile(r"^BSS\s+([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})")


def _parse_iw_scan_output(raw: str) -> list[dict]:
    """Parse `iw dev <iface> scan` text into 2.4 GHz access-point records:
    {bssid, ssid, signal_dbm, freq_mhz, channel, width_mhz,
    center_freq_mhz}, loudest first.

    freq_mhz/channel are the primary 20 MHz channel. An HT40 AP (HT
    operation: secondary channel offset above/below, STA channel width
    any) gets width_mhz=40 and a centre shifted 10 MHz towards its
    secondary channel; everything else is 20 MHz centred on freq_mhz.

    5 GHz results are dropped — they share no spectrum with wireless DMX.
    Mirrors the awk parser `lightsctl.sh`'s `rf-scan` command already uses.
    """
    access_points = []
    current = None

    def flush():
        if not current:
            return
        freq = current.get("freq_mhz")
        ch = _wifi_channel_from_freq(freq)
        if ch is None:
            return
        offset = current.get("secondary_offset")
        width = 40 if offset in ("above", "below") and current.get("sta_width_any") else 20
        center = freq
        if width == 40:
            center = freq + (10 if offset == "above" else -10)
        access_points.append({
            "bssid": current.get("bssid"),
            "ssid": current.get("ssid") or None,
            "signal_dbm": current.get("signal_dbm"),
            "freq_mhz": freq,
            "channel": ch,
            "width_mhz": width,
            "center_freq_mhz": center,
        })

    for line in raw.splitlines():
        if line.startswith("BSS "):
            flush()
            m = _IW_BSS_RE.match(line)
            current = {"bssid": m.group(1).lower() if m else None}
            continue
        if current is None:
            continue
        stripped = line.strip().lstrip("* ").strip()
        if stripped.startswith("freq:"):
            try:
                current["freq_mhz"] = float(stripped.split()[1])
            except (IndexError, ValueError):
                pass
        elif stripped.startswith("signal:"):
            try:
                current["signal_dbm"] = float(stripped.split()[1])
            except (IndexError, ValueError):
                pass
        elif stripped.startswith("SSID:"):
            current["ssid"] = stripped.split("SSID:", 1)[1].strip()
        elif stripped.startswith("secondary channel offset:"):
            current["secondary_offset"] = stripped.split(":", 1)[1].strip().lower()
        elif stripped.startswith("STA channel width:"):
            current["sta_width_any"] = stripped.split(":", 1)[1].strip().lower() == "any"
    flush()

    access_points.sort(key=lambda ap: ap["signal_dbm"] if ap["signal_dbm"] is not None else -999, reverse=True)
    return access_points


def _recommend_dfi_channel(radios):
    """Score every D-Fi channel (see _dfi_channel_interference_dbm) and pick
    the quietest. Ties (e.g. several channels nothing reaches) go to the
    channel furthest from any radio's centre. Returns (per_channel list,
    recommendation dict or None when no radios were heard)."""
    per_channel = []
    for ch in range(1, _DFI_CHANNEL_COUNT + 1):
        f = _dfi_channel_to_freq_mhz(ch)
        dbm = _dfi_channel_interference_dbm(radios, ch)
        per_channel.append({
            "channel": ch,
            "est_freq_mhz": round(f, 1),
            "interference_dbm": None if dbm is None else round(dbm, 1),
            "band": _rf_band(dbm),
        })
    centers = [_radio_center_mhz(r) for r in radios if _radio_center_mhz(r) is not None
               and r.get("signal_dbm") is not None]
    if not centers:
        return per_channel, None

    def sort_key(entry):
        dbm = entry["interference_dbm"]
        clearance = min(abs(entry["est_freq_mhz"] - c) for c in centers)
        return (dbm if dbm is not None else -200.0, -clearance)

    ranked = sorted(per_channel, key=sort_key)
    best = ranked[0]
    best_dbm = best["interference_dbm"] if best["interference_dbm"] is not None else -200.0
    alternates = [e["channel"] for e in ranked[1:]
                  if (e["interference_dbm"] if e["interference_dbm"] is not None else -200.0) - best_dbm <= 3.0]
    return per_channel, {**best, "alternates": sorted(alternates)}


def _dfi_channels_hit_by(radio, threshold_dbm):
    """D-Fi channels whose estimated frequency gets at least threshold_dbm
    from this one radio alone (after spectral-mask attenuation)."""
    return [ch for ch in range(1, _DFI_CHANNEL_COUNT + 1)
            if (_interference_at_freq_dbm([radio], _dfi_channel_to_freq_mhz(ch)) or -999) >= threshold_dbm]


def _fmt_dbm(dbm):
    return "nothing measurable" if dbm is None else f"{dbm:.0f} dBm"


def _analyze_rf_channels(access_points: list[dict], transmitter: dict = None) -> dict:
    """Summarize 2.4 GHz occupancy for wireless-DMX channel choice.

    Radios are deduped (_dedupe_radios), then interference is modelled in
    MHz: each radio spreads per the 802.11 spectral mask and contributions
    power-sum (_interference_at_freq_dbm). From that:
      - per_channel_congestion_dbm: effective interference at each Wi-Fi
        channel centre 1-11 (kept for the UI / backward compatibility),
      - quiet_window: quietest 3-Wi-Fi-channel window (backward compat),
      - dfi_channels / recommended_dfi_channel: every D-Fi channel scored
        at its (estimated) frequency, and the quietest one,
      - suggestions + limitations in plain language.

    `transmitter`, if given, is the operator-entered wireless-DMX-transmitter
    settings from _load_rf_settings(): {"mode": "auto"|"manual"|"unknown",
    "channel": 1-16 or None}. "manual" with a channel adds a concrete check
    of that channel; "auto" adds a note that channel choice matters less.
    """
    heard = [ap for ap in access_points if ap.get("channel") and 1 <= ap["channel"] <= 14
             and ap.get("signal_dbm") is not None]
    radios = _dedupe_radios(heard)

    congestion = {}
    for ch in range(1, 12):
        dbm = _interference_at_freq_dbm(radios, 2407 + 5 * ch)
        congestion[ch] = None if dbm is None else round(dbm, 1)

    def window_loudness(start):
        vals = [congestion[c] for c in range(start, start + 3) if congestion.get(c) is not None]
        return max(vals) if vals else -200.0
    quiet_start = min(range(1, 10), key=window_loudness)
    quiet_window = [quiet_start, quiet_start + 2]

    dfi_channels, recommended = _recommend_dfi_channel(radios)

    suggestions = []
    if not radios:
        suggestions.append(
            "No 2.4 GHz Wi-Fi networks detected — the band looks clear right now. "
            "If the lights still drop out, look past Wi-Fi (see the limits below)."
        )
    else:
        if recommended:
            alt = recommended["alternates"]
            alt_text = (f" Within 3 dB: CH{', CH'.join(f'{c:02d}' for c in alt)}." if alt else "")
            suggestions.append(
                f"Clearest D-Fi channel on this scan: CH{recommended['channel']:02d} "
                f"(~{recommended['est_freq_mhz']:.0f} MHz estimated, Wi-Fi interference "
                f"{_fmt_dbm(recommended['interference_dbm'])}).{alt_text} The channel→frequency "
                "table is an estimate, so a neighbouring channel may be the real match."
                + (" Band-edge channels are where that estimate is least certain — if this one "
                   "misbehaves, try the alternatives." if recommended["channel"] in (1, _DFI_CHANNEL_COUNT) else "")
            )
        for r in radios:
            if r["signal_dbm"] < _RF_BAND_LOUD_DBM:
                break
            near = _dfi_channels_hit_by(r, _RF_BAND_MODERATE_DBM)
            avoid = (f" Its spill-over stays above {_RF_BAND_MODERATE_DBM:.0f} dBm across roughly "
                     f"D-Fi CH{near[0]:02d}–CH{near[-1]:02d}; keep the transmitter out of that range."
                     if near else "")
            suggestions.append(
                f"{_radio_label(r)} is loud: {r['signal_dbm']:.0f} dBm on Wi-Fi channel {r['channel']}.{avoid}"
            )
        crowded_offgrid = [r for r in radios
                           if r["channel"] not in _WIFI_NONOVERLAPPING_CHANNELS and r["signal_dbm"] >= -65]
        if crowded_offgrid:
            names = ", ".join(_radio_label(r) for r in crowded_offgrid)
            suggestions.append(
                f"{names} — loud and not on the standard non-overlapping 1/6/11 channel set. "
                "If it's a network you control, moving it to channel 1, 6, or 11 frees up more of the band."
            )

    # Concrete cross-reference against what the operator told us their
    # transmitter is set to (see _load_rf_settings — no software readback).
    transmitter = transmitter or {}
    t_mode = transmitter.get("mode")
    t_channel = transmitter.get("channel")
    transmitter_note = None
    if t_mode == "auto":
        transmitter_note = (
            "Your transmitter is set to Auto — it already re-scans and picks its own clear "
            "channel, so this Wi-Fi survey matters less for channel choice. If dropouts persist "
            "in Auto mode, channel congestion is a less likely cause."
        )
    elif t_mode == "manual" and t_channel:
        est_freq = _dfi_channel_to_freq_mhz(t_channel)
        if est_freq is not None:
            t_dbm = _dfi_channel_interference_dbm(radios, t_channel)
            band = _rf_band(t_dbm)
            head = (f"Transmitter channel CH{t_channel:02d} (~{est_freq:.0f} MHz, estimated — Chauvet "
                    "doesn't publish an exact channel table)")
            if t_dbm is None:
                transmitter_note = f"{head} looks clear right now."
            else:
                if band == "quiet":
                    verdict = "Looks fine."
                elif (recommended and recommended["channel"] != t_channel
                      and recommended["interference_dbm"] is not None
                      and t_dbm - recommended["interference_dbm"] >= 6.0) or (
                        recommended and recommended["channel"] != t_channel
                        and recommended["interference_dbm"] is None):
                    verdict = (f"Consider moving it to CH{recommended['channel']:02d} "
                               f"({_fmt_dbm(recommended['interference_dbm'])}).")
                else:
                    verdict = "That's already about as clear as this Wi-Fi environment gets right now."
                transmitter_note = f"{head} sees {band} Wi-Fi interference ({t_dbm:.0f} dBm). {verdict}"
    if transmitter_note:
        suggestions.insert(0, transmitter_note)

    suggestions.append(
        "What this can't see: Bluetooth, microwaves, other wireless DMX and other non-Wi-Fi "
        "2.4 GHz gear, or conditions at the D-Fi receiver — only Wi-Fi beacons heard at the Pi."
    )

    return {
        "model": "802.11 OFDM spectral mask, power-summed per deduped radio",
        "per_channel_congestion_dbm": congestion,
        "quiet_window": quiet_window,
        "nonoverlapping_channels": list(_WIFI_NONOVERLAPPING_CHANNELS),
        "radios": radios,
        "dfi_channels": dfi_channels,
        "recommended_dfi_channel": recommended,
        "bands_dbm": {"loud": _RF_BAND_LOUD_DBM, "moderate": _RF_BAND_MODERATE_DBM},
        "limitations": list(_RF_SCAN_LIMITATIONS),
        "suggestions": suggestions,
        "transmitter": transmitter or None,
    }


# Periodic background survey, so congestion over an evening can be lined up
# against reported dropouts. One compact JSON line per scan in a bounded
# file. Runs as a plain threading.Thread with time.sleep — both green under
# gunicorn's eventlet monkey-patching (same pattern as the last-look saver),
# and execute_command's subprocess call is the same one the route makes.
RF_HISTORY_FILE = data_path("rf_history.jsonl")
RF_HISTORY_INTERVAL_S = int(os.getenv("RF_HISTORY_INTERVAL_S", "900"))  # 0 disables
RF_HISTORY_MAX_ENTRIES = 7 * 24 * 4  # a week at 15-minute spacing


def _rf_history_entry(analysis: dict, ts: float) -> dict:
    """Compact record of one scan for the history file."""
    rec = analysis.get("recommended_dfi_channel") or {}
    t = analysis.get("transmitter") or {}
    t_channel = t.get("channel") if t.get("mode") == "manual" else None
    t_entry = next((c for c in analysis.get("dfi_channels", []) if c["channel"] == t_channel), None)
    return {
        "ts": round(ts),
        "radios": [{"ssids": r.get("ssids"), "channel": r.get("channel"), "dbm": r.get("signal_dbm")}
                   for r in analysis.get("radios", [])],
        "dfi_dbm": {str(c["channel"]): c["interference_dbm"] for c in analysis.get("dfi_channels", [])},
        "recommended_dfi_channel": rec.get("channel"),
        "transmitter_channel": t_channel,
        "transmitter_dbm": t_entry["interference_dbm"] if t_entry else None,
    }


def _append_bounded_jsonl(path: Path, entry: dict, max_entries: int) -> None:
    """Append one JSON line, keeping only the newest max_entries lines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text().splitlines() if path.exists() else []
    lines.append(json.dumps(entry, separators=(",", ":")))
    lines = lines[-max_entries:]
    atomic_file.write_bytes(path, ("\n".join(lines) + "\n").encode())


def _read_rf_history(path: Path, limit: int = None) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out[-limit:] if limit else out


def _run_rf_scan():
    """Run `iw scan` and analyze it. Returns (access_points, analysis) or
    raises RuntimeError with the scan's error."""
    result = HOST.wifi_scan()
    if not result["success"]:
        raise RuntimeError(result.get("error") or "iw scan failed — is wlan0 up?")
    access_points = _parse_iw_scan_output(result["output"])
    return access_points, _analyze_rf_channels(access_points, transmitter=_load_rf_settings())


def _rf_history_loop():
    while True:
        time.sleep(RF_HISTORY_INTERVAL_S)
        try:
            _aps, analysis = _run_rf_scan()
            _append_bounded_jsonl(RF_HISTORY_FILE, _rf_history_entry(analysis, time.time()),
                                  RF_HISTORY_MAX_ENTRIES)
        except Exception as e:  # a busy radio or failed scan just skips a sample
            log.warning("rf_history_scan_failed", error=str(e))


@app.route("/api/diagnostics/rf_scan", methods=["POST"])
def diagnostics_rf_scan():
    """Survey the 2.4 GHz band from the Pi's own WiFi radio and analyze it
    for wireless-DMX interference risk.

    Returns detected access points plus a spectral-overlap analysis, a
    recommended D-Fi channel and plain-language suggestions. Local-only —
    needs `iw` + the wlan0 radio.
    """
    if not HOST.can("rf_scan"):
        return jsonify({
            "success": False,
            "error": "rf_scan is only available when running on the Pi itself",
            "is_local": False,
        }), 503

    try:
        access_points, analysis = _run_rf_scan()
    except RuntimeError as e:
        return jsonify({"success": False, "error": str(e)}), 500

    return jsonify({
        "success": True,
        "interface": "wlan0",
        "access_points": access_points,
        "analysis": analysis,
        "limitations": analysis["limitations"],
    })


@app.route("/api/diagnostics/rf_history", methods=["GET"])
def diagnostics_rf_history():
    """Background rf_scan samples (every RF_HISTORY_INTERVAL_S, newest last),
    for lining up Wi-Fi congestion against reported light dropouts.
    ?limit=N returns only the newest N."""
    try:
        limit = int(request.args.get("limit", 0)) or None
    except ValueError:
        limit = None
    return jsonify({
        "success": True,
        "interval_s": RF_HISTORY_INTERVAL_S,
        "entries": _read_rf_history(RF_HISTORY_FILE, limit),
    })


@app.route("/api/diagnostics/rf_settings", methods=["GET"])
def get_rf_settings():
    """Return the operator-entered wireless-DMX-transmitter settings, if any
    have been saved. There's no software readback of the transmitter's
    actual channel — this is only ever what the operator told us."""
    return jsonify({"success": True, "transmitter": _load_rf_settings() or None})


@app.route("/api/diagnostics/rf_settings", methods=["POST"])
def set_rf_settings():
    """Save what the operator says their wireless DMX transmitter is set to
    (read off the transmitter's own display), so rf_scan can cross-check a
    live WiFi survey against it.

    Body: { "mode": "auto"|"manual"|"unknown", "channel": 1-16 or null }
    "channel" is only meaningful (and required) when mode is "manual".
    """
    body = request.get_json(silent=True) or {}
    mode = body.get("mode")
    if mode not in ("auto", "manual", "unknown"):
        return jsonify({"success": False, "error": "mode must be 'auto', 'manual', or 'unknown'"}), 400

    channel = body.get("channel")
    if mode == "manual":
        try:
            channel = int(channel)
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "channel must be an integer 1-16 when mode is 'manual'"}), 400
        if not (1 <= channel <= 16):
            return jsonify({"success": False, "error": "channel must be between 1 and 16"}), 400
    else:
        channel = None

    settings = {"mode": mode, "channel": channel}
    _save_rf_settings(settings)
    return jsonify({"success": True, "transmitter": settings})


# =============================================================================
# Chases / sequences (issue #4)
# =============================================================================
#
# A chase in QLC+ is a <Function Type="Chaser"> in the workspace's Engine
# element. Each chase has function-level Speed (default FadeIn/Hold/FadeOut)
# plus an ordered list of <Step> elements that reference scenes by ID and
# can override per-step timing.
#
# Playback is driven over the QLC+API WebSocket via
#     QLC+API|setFunctionStatus|<id>|1   (start)
#     QLC+API|setFunctionStatus|<id>|0   (stop)
#
# Chase XML format we generate (QLC+ 4.14.x):
#     <Function ID="N" Type="Chaser" Name="..." Path="...">
#       <Speed FadeIn="500" FadeOut="500" Duration="2000"/>
#       <Direction>Forward</Direction>
#       <RunOrder>Loop</RunOrder>
#       <SpeedModes FadeIn="Default" FadeOut="Default" Duration="Default"/>
#       <Step Number="0" FadeIn="500" Hold="2000" FadeOut="500" Values="42"/>
#       <Step Number="1" FadeIn="500" Hold="2000" FadeOut="500" Values="43"/>
#       ...
#     </Function>


# Enum normalization tables — accept lowercase, store canonical
_CHASE_DIRECTIONS = {"forward": "Forward", "backward": "Backward"}
_CHASE_RUN_ORDERS = {
    "loop": "Loop",
    "singleshot": "SingleShot",
    "single-shot": "SingleShot",
    "single_shot": "SingleShot",
    "pingpong": "PingPong",
    "ping-pong": "PingPong",
    "ping_pong": "PingPong",
    "random": "Random",
}


def _normalize_direction(value: str | None, default: str = "Forward") -> str:
    if not value:
        return default
    return _CHASE_DIRECTIONS.get(str(value).strip().lower(), default)


def _normalize_run_order(value: str | None, default: str = "Loop") -> str:
    if not value:
        return default
    return _CHASE_RUN_ORDERS.get(str(value).strip().lower(), default)


_CHASE_TEMPO_SOURCES = {"fixed": "fixed", "tap": "tap", "audio": "audio"}


def _normalize_tempo_source(value, default: str = "fixed") -> str:
    if not value or isinstance(value, bool):
        return default
    return _CHASE_TEMPO_SOURCES.get(str(value).strip().lower(), default)


def _bpm_to_step_ms(bpm: float) -> int:
    """Convert BPM to step hold duration in milliseconds. 120 BPM → 500ms."""
    return round(60000 / bpm)


def _tap_intervals_to_bpm(intervals_ms: list) -> float | None:
    """Average the last 4 tap intervals and return BPM, or None if outside 40–240 range."""
    if not intervals_ms:
        return None
    recent = intervals_ms[-4:]
    avg_ms = sum(recent) / len(recent)
    if avg_ms <= 0:
        return None
    bpm = 60000 / avg_ms
    if bpm < 40 or bpm > 240:
        return None
    return float(bpm)


def _chase_step_scene_ids(chase_element) -> list:
    """Return the ordered list of scene function IDs from a chase's <Step> elements."""
    steps = []
    for step in _find_children(chase_element, "Step"):
        num_str = step.get("Number", "0")
        num = int(num_str) if num_str.isdigit() else 0
        raw = step.get("Values") or (step.text or "").strip()
        if raw and str(raw).isdigit():
            steps.append((num, int(raw)))
    steps.sort(key=lambda x: x[0])
    return [sid for _, sid in steps]


def _update_tap_runner_bpm(chase_id: str, step_ms: float) -> bool:
    """Update the step interval of a live server-side tap runner.

    Returns True if a running tap runner was found and updated.
    Pure state mutation — no I/O; the running asyncio loop reads the updated value.
    """
    state = _tap_runners.get(str(chase_id))
    if state is None:
        return False
    state["step_ms"] = float(step_ms)
    return True


def _scene_channel_commands(scene_id) -> list:
    """Resolve a scene to CH|abs|val commands, mirroring _mock_chase_run's step logic."""
    scene_elem = _find_scene_element(scene_id)
    if scene_elem is None:
        return []
    cvs = scene_to_channel_values(scene_elem)
    return [f"CH|{ch}|{max(0, min(255, val))}" for ch, val in cvs if int(ch) > 0]


def _tap_runner_blackout_commands(scene_ids: list) -> list:
    """CH|<abs>|0 for every channel touched across scene_ids, deduped in first-seen order.

    Used to clear a tap runner's footprint on stop — a surgical blackout that only
    zeroes channels the runner actually wrote, not the whole rig.
    """
    channels = []
    seen = set()
    for scene_id in scene_ids:
        for cmd in _scene_channel_commands(scene_id):
            parts = cmd.split("|")
            if len(parts) != 3:
                continue
            ch = parts[1]
            if ch not in seen:
                seen.add(ch)
                channels.append(ch)
    return [f"CH|{ch}|0" for ch in channels]


def _tap_next_step(due: float, step_s: float, now: float) -> tuple:
    """When the next chase step is due and how long to sleep until then.
    Pure. *due* is when the step just sent was due. A runner that has fallen
    a whole step behind (a send that stalled) starts a new grid from *now*
    instead of firing a burst to catch up."""
    due += max(0.01, step_s)
    if due < now:
        due = now
    return due, due - now


def _start_tap_runner(chase_id: str, scene_ids: list, initial_step_ms: float) -> bool:
    """Start a server-side asyncio loop that steps a tap-source chase through scenes.

    Each iteration resolves the next step's scene to channel values and emits
    CH|abs|val frames (same replace-per-step behaviour as _mock_chase_run), then
    sleeps for state['step_ms'] ms so that BPM changes take effect on the very
    next step.

    Returns False without touching any existing runner if there are no playable
    steps, so a failed start never silently kills a runner already in progress.
    """
    if not scene_ids:
        return False
    _stop_tap_runner(chase_id, teardown=False)  # cancel any existing runner for this chase
    _start_qlc_loop()  # ensure background event loop is running
    # Resolve every step here on the hub, once: the loop thread must not
    # re-parse the workspace on each step (#169).
    steps = []
    for scene_id in scene_ids:
        try:
            steps.append(_scene_channel_commands(scene_id))
        except Exception as exc:
            log.warning("tap_runner_step_unresolved", chase=str(chase_id), scene=scene_id,
                        error=f"{type(exc).__name__}: {exc}")
            steps.append([])
    state: dict = {"step_ms": float(initial_step_ms), "running": True, "scene_ids": list(scene_ids)}
    _tap_runners[str(chase_id)] = state
    _clear_blackout_flag()
    n = len(steps)

    async def _loop() -> None:
        idx = 0
        failed = False
        loop = asyncio.get_running_loop()
        due = loop.time()
        while state["running"]:
            commands = steps[idx % n]
            try:
                if commands:
                    await _qlc_send_commands(commands)
                failed = False
            except Exception as exc:
                if not failed:  # once per run of failures; the loop thread can't log
                    print(f"[tap-runner {chase_id}] send failed: {type(exc).__name__}: {exc}")
                failed = True
            # Steps land on a fixed grid from the first one: sleeping a whole
            # step after each send would add the send time to every step and
            # the chase would drift behind the tapped tempo.
            due, pause = _tap_next_step(due, state["step_ms"] / 1000.0, loop.time())
            await asyncio.sleep(pause)
            idx = (idx + 1) % n

    state["task"] = _qlc_submit(_loop())
    return True


def _stop_tap_runner(chase_id: str, teardown: bool = True) -> bool:
    """Cancel a running server-side tap runner. Returns True if one was active.

    teardown=True (stop/user-facing) blackouts the runner's channel footprint so
    the rig doesn't stay lit at the last step's values. teardown=False (internal
    restart path in _start_tap_runner) skips the blackout so restarting a tap
    chase doesn't clobber the freshly-started runner's first frame.
    """
    state = _tap_runners.pop(str(chase_id), None)
    if not state:
        return False
    state["running"] = False
    if state.get("task") is not None:
        state["task"].cancel()
    if teardown:
        try:
            commands = _tap_runner_blackout_commands(state.get("scene_ids", []))
            if commands:
                _qlc_run(_qlc_send_commands(commands), timeout=5)
        except Exception:
            pass
    return True


def _engine_functions(engine):
    """All <Function> children of Engine, namespace-tolerant."""
    if engine is None:
        return []
    ns = "http://www.qlcplus.org/Workspace"
    return list(engine.findall(f"{{{ns}}}Function")) + list(engine.findall("Function"))


def get_next_function_id() -> int:
    """Return the next unused Function ID across the entire workspace.

    Functions of every type (Scene, Chaser, EFX, Sequence, …) share a single
    ID space in QLC+, so this scans ALL functions — not just scenes.
    Generalization of the existing get_next_scene_id which only saw scenes.
    """
    if not WORKSPACE_PATH.exists():
        return 0
    root = _workspace_root()
    engine = _engine_element(root)
    if engine is None:
        return 0
    max_id = -1
    for func in _engine_functions(engine):
        fid = func.get("ID", "")
        if fid.isdigit():
            n = int(fid)
            if n > max_id:
                max_id = n
    return max_id + 1


def _find_function_element(id_or_name, function_type: str | None = None):
    """Find a Function by ID or by case-insensitive Name.

    If function_type is given (e.g. "Chaser"), only matches functions of
    that type — so "Red" won't accidentally resolve to a chase if a scene
    of the same name exists.
    """
    if not WORKSPACE_PATH.exists():
        return None
    root = _workspace_root()
    engine = _engine_element(root)
    if engine is None:
        return None
    needle = str(id_or_name).strip().lower()
    for func in _engine_functions(engine):
        if function_type and func.get("Type") != function_type:
            continue
        if func.get("ID") == str(id_or_name) or (func.get("Name") or "").lower() == needle:
            return func
    return None


def get_workspace_chases() -> list[dict]:
    """Return chase summaries from the loaded workspace."""
    if not WORKSPACE_PATH.exists():
        return []
    root = _workspace_root()
    engine = _engine_element(root)
    if engine is None:
        return []
    out = []
    for func in _engine_functions(engine):
        if func.get("Type") != "Chaser":
            continue
        fid = func.get("ID", "")
        speed = next(iter(_find_children(func, "Speed")), None)
        direction = next(iter(_find_children(func, "Direction")), None)
        run_order = next(iter(_find_children(func, "RunOrder")), None)
        steps = _find_children(func, "Step")
        out.append({
            "id": int(fid) if fid.isdigit() else fid,
            "name": func.get("Name", ""),
            "path": func.get("Path", ""),
            "steps": len(steps),
            "direction": direction.text if direction is not None else "Forward",
            "run_order": run_order.text if run_order is not None else "Loop",
            "tempo_source": func.get("TempoSource", "fixed"),
            "speed": {
                "fade_in_ms":  int(speed.get("FadeIn", "0"))   if speed is not None else 0,
                "fade_out_ms": int(speed.get("FadeOut", "0"))  if speed is not None else 0,
                "hold_ms":     int(speed.get("Duration", "0")) if speed is not None else 0,
            },
        })
    return out


def _describe_chase_full(chase_element) -> dict:
    """Return the full chase shape (used by /api/chases/<id> GET)."""
    fid = chase_element.get("ID", "")
    speed = next(iter(_find_children(chase_element, "Speed")), None)
    direction = next(iter(_find_children(chase_element, "Direction")), None)
    run_order = next(iter(_find_children(chase_element, "RunOrder")), None)

    # Resolve scene ID → scene name for friendlier output
    scenes_by_id = {str(s["id"]): s for s in get_workspace_scenes()}

    steps = []
    for step in _find_children(chase_element, "Step"):
        # QLC+ writes the scene reference as the Values attribute in 4.12+
        scene_id = step.get("Values") or (step.text or "").strip()
        scene_info = scenes_by_id.get(str(scene_id))
        steps.append({
            "number": int(step.get("Number", "0")) if step.get("Number", "").isdigit() else 0,
            "scene_id": int(scene_id) if scene_id and str(scene_id).isdigit() else scene_id,
            "scene_name": scene_info["name"] if scene_info else None,
            "fade_in_ms":  int(step.get("FadeIn", "-1"))  if step.get("FadeIn", "-1").lstrip("-").isdigit() else -1,
            "hold_ms":     int(step.get("Hold", "-1"))    if step.get("Hold", "-1").lstrip("-").isdigit() else -1,
            "fade_out_ms": int(step.get("FadeOut", "-1")) if step.get("FadeOut", "-1").lstrip("-").isdigit() else -1,
        })
    steps.sort(key=lambda s: s["number"])

    return {
        "id": int(fid) if fid.isdigit() else fid,
        "name": chase_element.get("Name", ""),
        "path": chase_element.get("Path", ""),
        "direction": direction.text if direction is not None else "Forward",
        "run_order": run_order.text if run_order is not None else "Loop",
        "tempo_source": chase_element.get("TempoSource", "fixed"),
        "speed": {
            "fade_in_ms":  int(speed.get("FadeIn", "0"))   if speed is not None else 0,
            "fade_out_ms": int(speed.get("FadeOut", "0"))  if speed is not None else 0,
            "hold_ms":     int(speed.get("Duration", "0")) if speed is not None else 0,
        },
        "steps": steps,
    }


def _resolve_scene_id(scene_ref) -> int | None:
    """Coerce a step's scene_ref (int ID or string name) to a numeric scene ID."""
    if isinstance(scene_ref, bool):
        return None
    if isinstance(scene_ref, (int, float)):
        return int(scene_ref)
    if isinstance(scene_ref, str):
        text = scene_ref.strip()
        if text.isdigit():
            return int(text)
        # Look up by case-insensitive name
        needle = text.lower()
        for scene in get_workspace_scenes():
            if scene["name"].lower() == needle:
                return scene["id"]
    return None


def _build_chase_xml(
    name: str,
    steps: list,
    fade_in_ms: int,
    hold_ms: int,
    fade_out_ms: int,
    direction: str,
    run_order: str,
    path: str,
    chase_id: int,
    tempo_source: str = "fixed",
) -> str:
    """Generate the <Function Type="Chaser"> XML to inject into the workspace."""
    func_tag = (
        f'<Function ID="{chase_id}" Type="Chaser"'
        f' Name="{_xml_escape(name)}" Path="{_xml_escape(path)}" TempoSource="{tempo_source}">'
    )
    lines = [
        func_tag,
        f'  <Speed FadeIn="{fade_in_ms}" FadeOut="{fade_out_ms}" Duration="{hold_ms}"/>',
        f'  <Direction>{direction}</Direction>',
        f'  <RunOrder>{run_order}</RunOrder>',
        '  <SpeedModes FadeIn="Default" FadeOut="Default" Duration="Default"/>',
    ]
    for i, step in enumerate(steps):
        # step is { scene_id, fade_in_ms?, hold_ms?, fade_out_ms? } (already
        # normalized by the caller)
        sfi = step.get("fade_in_ms", fade_in_ms)
        sh  = step.get("hold_ms",    hold_ms)
        sfo = step.get("fade_out_ms", fade_out_ms)
        lines.append(
            f'  <Step Number="{i}" FadeIn="{sfi}" Hold="{sh}" FadeOut="{sfo}" Values="{step["scene_id"]}"/>'
        )
    lines.append('</Function>')
    return "\n".join(lines)


def _inject_chase_into_workspace(chase_xml: str) -> bool:
    """Inject the chase XML into the workspace's Engine element."""
    try:
        with _WORKSPACE_LOCK:
            tree = ET.parse(WORKSPACE_PATH)
            root = tree.getroot()
            engine = _engine_element(root)
            if engine is None:
                return False
            chase_root = ET.fromstring(chase_xml.strip())
            engine.append(chase_root)
            _atomic_write_tree(tree)
        return True
    except Exception as e:
        print(f"_inject_chase_into_workspace error: {e}")
        return False


# QLC+ applies a start or stop on its master timer's next tick (about 20 ms),
# so the status read after it is retried until it matches, for this long.
FUNCTION_STATUS_SETTLE_S = 0.5
FUNCTION_STATUS_POLL_S = 0.04


async def _set_function_status_async(function_id: int, running: bool) -> tuple[bool, str]:
    """Tell QLC+ to start or stop a function, then read its status back.

    QLC+ never answers setFunctionStatus (webaccess.cpp returns without a
    reply), so waiting for an answer only ever timed out (#424). It does
    answer getFunctionStatus: Running, Stopped, or Undefined for an id it
    doesn't have. Returns (settled, last status reply): settled is False if
    the status still didn't match after FUNCTION_STATUS_SETTLE_S. A start
    raises LookupError if QLC+ has no such function; a stop counts that as
    stopped."""
    flag = "1" if running else "0"
    ws = await _ensure_qlc_ws()
    async with _qlc_ws_lock:
        await ws.send(f"QLC+API|setFunctionStatus|{function_id}|{flag}")
    return await _confirm_function_status_async(ws, function_id, running)


async def _confirm_function_status_async(ws, function_id: int, running: bool) -> tuple[bool, str]:
    """Read a function's status back after a start or stop was sent, as
    _set_function_status_async describes."""
    want = "Running" if running else "Stopped"
    deadline = time.monotonic() + FUNCTION_STATUS_SETTLE_S
    while True:
        try:
            reply = await _qlc_request_reply(
                f"QLC+API|getFunctionStatus|{function_id}",
                response_marker="getFunctionStatus",
                timeout=1.0,
            )
        except Exception as e:
            # The command went out; only the read-back failed. Not settled:
            # a start still counts as taken (QLC+ applies it), a stop stays listed.
            return False, f"QLC+ didn't confirm the status ({type(e).__name__})"
        status = reply.rsplit("|", 1)[-1].strip()
        if status == want:
            return True, reply
        if status not in ("Running", "Stopped"):
            if not running:
                return True, reply      # QLC+ has no such function: nothing runs to stop
            raise LookupError(f"QLC+ doesn't have function {function_id} loaded ({status or 'no status'})")
        if time.monotonic() >= deadline:
            return False, reply
        await asyncio.sleep(FUNCTION_STATUS_POLL_S)
        if not running:
            # QLC+ ignores a stop for a function that hasn't reached its
            # first tick yet; a stop is safe to repeat. (A start isn't: a
            # single-shot chase that already ended would play again.)
            async with _qlc_ws_lock:
                await ws.send(f"QLC+API|setFunctionStatus|{function_id}|0")


# Chases the server started in QLC+ (function ids) and hasn't stopped since.
# Zeroed channels don't stop a QLC+ chase lighting its next step, so a full
# blackout stops each of these (_stop_qlc_chases). Only the hub touches it.
_qlc_started_chases: set[int] = set()


def set_function_status(function_id: int, running: bool) -> tuple[bool, str]:
    """Sync wrapper around setFunctionStatus. Returns (ok, raw_response)."""
    ok, raw = _send_function_status(function_id, running)
    if ok and running:
        _qlc_started_chases.add(int(function_id))
    elif ok:
        _qlc_started_chases.discard(int(function_id))
    return ok, raw


async def _stop_functions_async(function_ids: list[int]) -> dict[int, bool]:
    """Send every stop first, then read each status back. One at a time,
    each confirmed before the next, put the last stop of a blackout seconds
    late when QLC+ was slow to answer reads. Returns {id: settled}."""
    ws = await _ensure_qlc_ws()
    async with _qlc_ws_lock:
        for fid in function_ids:
            await ws.send(f"QLC+API|setFunctionStatus|{fid}|0")
    settled = {}
    for fid in function_ids:
        try:
            settled[fid], _raw = await _confirm_function_status_async(ws, fid, False)
        except Exception:       # noqa: BLE001 - not confirmed: stays listed
            settled[fid] = False
    return settled


def _send_function_stops(function_ids: list[int]) -> dict[int, bool]:
    """Stop several functions at once: {id: QLC+ took the stop}."""
    if MOCK_DMX:
        return {fid: _send_function_status(fid, False)[0] for fid in function_ids}
    try:
        return _qlc_run(_stop_functions_async(function_ids), timeout=4 + 1.5 * len(function_ids))
    except Exception as e:      # noqa: BLE001 - nothing confirmed: all stay listed
        print(f"blackout: QLC+ chase stops not confirmed: {type(e).__name__}: {e}")
        return {}


def _stop_qlc_chases() -> list[int]:
    """Stop every chase the server started in QLC+. Returns the ids QLC+
    didn't take the stop for (they stay listed, so the next blackout tries
    again)."""
    chases = {}
    for fid in sorted(_qlc_started_chases):
        chase = _find_function_element(str(fid), function_type="Chaser")
        if chase is None:
            # Not a chase in this workspace any more (switched, restored or
            # deleted): there is nothing in QLC+ to stop, and a stop that
            # gets no answer must not fail every blackout from now on.
            _qlc_started_chases.discard(fid)
            continue
        chases[fid] = chase
    if not chases:
        return []
    settled = _send_function_stops(list(chases))
    failed = []
    for fid, chase in chases.items():
        if not settled.get(fid):
            failed.append(fid)
            continue
        _qlc_started_chases.discard(fid)
        _emit("chase_stopped", {"chase_id": fid, "chase_name": chase.get("Name")})
    return failed


def _send_function_status(function_id: int, running: bool) -> tuple[bool, str]:
    if MOCK_DMX:
        if running:
            started = _mock_chase_start(function_id)
            if not started:
                return False, f"mock chase {function_id} not started (missing or empty)"
            return True, "QLC+API|setFunctionStatus|OK"
        _mock_chase_stop(function_id)
        return True, "QLC+API|setFunctionStatus|OK"
    try:
        settled, raw = _qlc_run(_set_function_status_async(function_id, running), timeout=4)
    except LookupError as e:
        return False, str(e)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"
    if not settled and not running:
        # Still running: keep it listed so the next blackout stops it again.
        return False, f"QLC+ still reports function {function_id} running"
    # A start that reads Stopped was taken: a single-shot chase can end
    # within the settle time. Tracking it is harmless (stopping a stopped
    # chase does nothing).
    return True, raw


# ---------------------------------------------------------------------------
# Mock chase stepper — runs in-process when MOCK_DMX=1
# ---------------------------------------------------------------------------
# Chases in production are executed by QLC+ itself; in mock mode we need an
# in-process stepper so the bus reflects what would be on the wire.

_mock_chase_tasks: dict[int, "concurrent.futures.Future"] = {}

# Bumped on every start/stop for a function_id. `_mock_chase_run` checks this
# before every bus write, so a racing/stale task self-terminates even if
# `Future.cancel()` hasn't been delivered yet — see the note in
# `_mock_chase_start` about why cancellation alone isn't sufficient.
_mock_chase_generation: dict[int, int] = {}

# Guards the generation-bump + registry read-modify-write in
# `_mock_chase_start`/`_mock_chase_stop` so two genuinely concurrent
# start/stop calls for the same function_id (Flask runs threaded) can't both
# read the same prior generation and register with an identical value.
# A plain Lock suffices: neither function calls `Future.cancel()` while
# holding it (that's deferred until after release — see the comment in
# `_mock_chase_start`), so there's no reentrant path.
_mock_chase_lock = threading.Lock()

# Floor on each mock chase step's sleep so a zero-fade/zero-hold step (or a
# chase with absent/non-numeric timing that falls back to 0) still yields to
# the shared _qlc_loop every iteration instead of busy-spinning it forever.
_MOCK_CHASE_MIN_STEP_S = 0.02


# Dedicated RNG for `Random` run_order playback, kept separate from the
# `random` module's global state so tests can get deterministic picks via
# `_mock_chase_random.seed(...)` without disturbing (or being disturbed by)
# unrelated code that calls `random.seed()`/`random.random()` elsewhere.
_mock_chase_random = random.Random()


def _chase_index_sequence(n: int, run_order: str, rng=None):
    """Yield step indices in playback order for the given run_order.

    Loop: 0..n-1 repeating. SingleShot: 0..n-1 once. PingPong: bounces
    forward then back without repeating the endpoints. Random: an endless
    stream of `randrange(n)` picks from *rng* (default the mock chase RNG;
    the virtual preview passes a seeded one so it's repeatable).
    """
    if n <= 0:
        return
    if run_order == "Random":
        rng = rng or _mock_chase_random
        while True:
            yield rng.randrange(n)
    elif run_order == "PingPong":
        while True:
            yield from range(n)
            yield from range(n - 2, 0, -1)
    elif run_order == "SingleShot":
        yield from range(n)
    else:  # Loop (and anything unrecognized)
        while True:
            yield from range(n)


def _mock_chase_start(function_id: int) -> bool:
    """Start an in-process chase stepper for the given function ID.

    Returns True if a stepper was actually spawned.
    """
    chase_elem = None
    try:
        for func in _engine_functions(_engine_element(_workspace_root())):
            if func.get("Type") == "Chaser" and func.get("ID") == str(function_id):
                chase_elem = func
                break
    except Exception:
        pass
    if chase_elem is None:
        _mock_chase_stop(function_id)  # cancel any existing stepper anyway
        return False

    chase_info = _describe_chase_full(chase_elem)
    if not chase_info["steps"]:
        _mock_chase_stop(function_id)  # cancel any existing stepper anyway
        return False

    if _qlc_loop is None:
        _start_qlc_loop()

    # Single atomic section: pop the old registration, bump the generation,
    # and register the new future all under one lock acquisition, so a
    # concurrent start/stop for the same function_id can never observe (or
    # race into) a torn state — e.g. an old task still registered under a
    # newer generation. The old future's cancel() is deliberately deferred
    # until AFTER the lock is released: concurrent.futures.Future.cancel()
    # invokes done-callbacks synchronously (in the calling thread) when the
    # future hasn't started running yet, and our own done-callback below
    # also acquires this lock — cancelling while still holding it would
    # deadlock (this is a plain Lock, not reentrant).
    with _mock_chase_lock:
        old_fut = _mock_chase_tasks.pop(function_id, None)
        gen = _mock_chase_generation.get(function_id, 0) + 1
        _mock_chase_generation[function_id] = gen

        fut = asyncio.run_coroutine_threadsafe(
            _mock_chase_run(function_id, chase_info, gen),
            _qlc_loop,
        )
        _mock_chase_tasks[function_id] = fut

    if old_fut is not None:
        old_fut.cancel()

    def _cleanup(_done, _fid=function_id, _fut=fut):
        # Identity-guarded: only remove OUR registration. Without this, an
        # old (cancelled) task's cleanup can run after a restart has already
        # registered a newer task under the same function_id, popping the
        # new one and leaking the old stepper forever.
        with _mock_chase_lock:
            if _mock_chase_tasks.get(_fid) is _fut:
                _mock_chase_tasks.pop(_fid, None)

    fut.add_done_callback(_cleanup)
    return True


def _mock_chase_stop(function_id: int) -> None:
    """Cancel the in-process chase stepper for the given function ID."""
    # Bump the generation unconditionally (even with no task registered) so
    # a task that hasn't been scheduled onto the loop yet — and therefore
    # has nothing to cancel() — still notices it's stale on its first turn.
    with _mock_chase_lock:
        _mock_chase_generation[function_id] = _mock_chase_generation.get(function_id, 0) + 1
        task = _mock_chase_tasks.pop(function_id, None)
    if task is not None:
        task.cancel()


async def _mock_chase_run(function_id: int, chase_info: dict, gen: int) -> None:
    """Async chase stepper: apply each step's scene to the mock bus on schedule.

    `asyncio.Task.cancel()` delivered via `run_coroutine_threadsafe` is only
    honoured at the next `await` point — but a brand-new task always runs its
    body synchronously up to its *first* await regardless of when cancel()
    was requested (cancellation propagation itself is one loop-tick behind
    task creation). That lets a stale task from a start->restart->stop burst
    slip in a bus write before it notices it's cancelled. Checking the
    generation counter both before and after building the write (scene
    lookup re-parses the workspace XML from disk, which is slow enough for a
    stop() on another thread to land in between) closes that gap.
    """
    steps = chase_info["steps"]
    default_speed = chase_info.get("speed", {})
    run_order = chase_info.get("run_order", "Loop")

    try:
        for i in _chase_index_sequence(len(steps), run_order):
            if _mock_chase_generation.get(function_id) != gen:
                return
            step = steps[i]
            scene_id = step.get("scene_id")
            hold_ms = step.get("hold_ms", -1)
            if hold_ms < 0:
                hold_ms = default_speed.get("hold_ms", 2000)
            fade_in_ms = step.get("fade_in_ms", -1)
            if fade_in_ms < 0:
                fade_in_ms = default_speed.get("fade_in_ms", 500)

            # Apply the scene to the mock bus
            if scene_id is not None:
                try:
                    # Build CH commands and apply directly — calling
                    # set_channel_values() here would deadlock because
                    # _qlc_run uses run_coroutine_threadsafe on the same
                    # loop this coroutine is running on.
                    commands = _scene_channel_commands(scene_id)
                    # Re-check freshness: the scene lookup above re-parses
                    # the workspace XML from disk, which is slow enough
                    # for a stop() on another thread to have landed while
                    # we were building `commands`.
                    if commands and _mock_chase_generation.get(function_id) == gen:
                        _mock_dmx.apply_commands(commands)
                except Exception as e:
                    print(f"[mock-chase {function_id}] step {i} apply error: {e}")

            # Honour timing (fade_in + hold). Always yield at least once per
            # iteration — a zero-timing step must not starve the shared
            # _qlc_loop (see OSS-885 / lights-pi#65). SingleShot termination
            # is handled by _chase_index_sequence itself (it simply stops
            # yielding), so no separate break condition is needed here.
            total_sleep = max((fade_in_ms + hold_ms) / 1000, _MOCK_CHASE_MIN_STEP_S)
            await asyncio.sleep(total_sleep)
    except asyncio.CancelledError:
        pass


# ------------------------------- endpoints ----------------------------------


def _dominant_color(colors: list) -> str | None:
    """The colour most of a look's fixtures show ("#rrggbb"), first seen on a
    tie; None when every fixture is dark or has no colour."""
    counts: dict = {}
    for c in colors or []:
        if c and c != "#000000":
            counts[c] = counts.get(c, 0) + 1
    if not counts:
        return None
    best = max(counts.values())
    return next(c for c in counts if counts[c] == best)


def _chase_step_colors(chase_element, scene_elems: dict, workspace_mtime: float, fixtures: list) -> list:
    """One colour per chase step, in step order: the main colour of the
    step's scene (None for a dark step or a scene that no longer exists)."""
    steps = []
    for step in _find_children(chase_element, "Step"):
        number = step.get("Number", "0")
        scene_id = (step.get("Values") or (step.text or "")).strip()
        steps.append((int(number) if number.isdigit() else 0, scene_id))
    steps.sort(key=lambda x: x[0])
    out = []
    for _n, scene_id in steps:
        sid = int(scene_id) if scene_id.isdigit() else scene_id
        elem = scene_elems.get(sid)
        colors = _get_scene_colors(sid, elem, workspace_mtime, fixtures=fixtures) if elem is not None else []
        out.append(_dominant_color(colors))
    return out


@app.route("/api/chases", methods=["GET"])
def list_chases():
    """List all chases (Chaser functions) in the loaded workspace.

    ?colors=1 adds "colors" to each chase: one "#rrggbb" (or null) per step,
    for the swatch pickers. Off by default: tap tempo fetches this list on
    every tap."""
    try:
        chases = get_workspace_chases()
        if request.args.get("colors") and chases:
            root = _workspace_root()
            engine = _engine_element(root)
            fixtures = get_workspace_fixtures(root=root)
            try:
                mtime = WORKSPACE_PATH.stat().st_mtime
            except OSError:
                mtime = 0.0
            scene_elems = dict(_iter_scene_functions(engine)) if engine is not None else {}
            funcs = {}
            for func in (_engine_functions(engine) if engine is not None else []):
                if func.get("Type") == "Chaser":
                    fid = func.get("ID", "")
                    funcs[int(fid) if fid.isdigit() else fid] = func
            for c in chases:
                try:
                    func = funcs.get(c["id"])
                    c["colors"] = _chase_step_colors(func, scene_elems, mtime, fixtures) if func is not None else []
                except Exception:
                    c["colors"] = []
        return jsonify({"chases": chases})
    except Exception as e:
        return jsonify({"error": str(e), "chases": []}), 500


@app.route("/api/chases/<path:chase_id>", methods=["GET"])
def describe_chase(chase_id):
    """Return the full chase definition, including resolved per-step scene names."""
    chase = _find_function_element(chase_id, function_type="Chaser")
    if chase is None:
        return jsonify({"success": False, "error": f"Chase not found: {chase_id}"}), 404
    return jsonify({"success": True, "chase": _describe_chase_full(chase)})


@app.route("/api/chases", methods=["POST"])
def create_chase():
    """Create a new chase.

    Body:
        {
          "name": "Sunset",
          "steps": [                # required, ordered
            "Warm",                  # scene name (or numeric ID)
            42,                      # scene ID
            { "scene": "Amber", "hold_ms": 4000 }
          ],
          "fade_in_ms":  500,       # default per step
          "hold_ms":     2000,
          "fade_out_ms": 500,
          "direction":   "Forward",  # Forward | Backward
          "run_order":   "Loop",     # Loop | SingleShot | PingPong | Random
          "path":        "AI Generated"
        }
    """
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"success": False, "error": "name is required"}), 400

    raw_steps = data.get("steps") or []
    if not isinstance(raw_steps, list) or not raw_steps:
        return jsonify({"success": False, "error": "steps must be a non-empty array"}), 400

    fade_in_ms   = max(0, int(data.get("fade_in_ms",  500)))
    hold_ms      = max(0, int(data.get("hold_ms",     2000)))
    fade_out_ms  = max(0, int(data.get("fade_out_ms", 500)))
    direction    = _normalize_direction(data.get("direction"))
    run_order    = _normalize_run_order(data.get("run_order"))
    tempo_source = _normalize_tempo_source(data.get("tempo_source"))
    path         = (data.get("path") or "AI Generated").strip()

    # Normalize and validate steps. Each step becomes
    # { scene_id, fade_in_ms?, hold_ms?, fade_out_ms? }.
    normalized_steps = []
    unknown_refs = []
    for i, raw in enumerate(raw_steps):
        if isinstance(raw, dict):
            scene_ref = raw.get("scene") or raw.get("scene_id") or raw.get("id")
            step_fade_in  = raw.get("fade_in_ms")
            step_hold     = raw.get("hold_ms")
            step_fade_out = raw.get("fade_out_ms")
        else:
            scene_ref = raw
            step_fade_in = step_hold = step_fade_out = None

        scene_id = _resolve_scene_id(scene_ref)
        if scene_id is None:
            unknown_refs.append({"step": i, "ref": scene_ref})
            continue

        normalized = {"scene_id": scene_id}
        if step_fade_in is not None:
            normalized["fade_in_ms"] = max(0, int(step_fade_in))
        if step_hold is not None:
            normalized["hold_ms"] = max(0, int(step_hold))
        if step_fade_out is not None:
            normalized["fade_out_ms"] = max(0, int(step_fade_out))
        normalized_steps.append(normalized)

    if unknown_refs:
        return jsonify({
            "success": False,
            "error": "One or more steps reference unknown scenes",
            "unknown": unknown_refs,
        }), 400

    with _WORKSPACE_LOCK:
        # Reject duplicate names — chase Name is the agent-friendly key.
        # Checked inside the lock so a racing create_chase can't slip a
        # second chase in under the same name between check and write.
        if _find_function_element(name, function_type="Chaser") is not None:
            return jsonify({"success": False, "error": f"Chase '{name}' already exists"}), 409

        chase_id = get_next_function_id()
        chase_xml = _build_chase_xml(
            name=name, steps=normalized_steps,
            fade_in_ms=fade_in_ms, hold_ms=hold_ms, fade_out_ms=fade_out_ms,
            direction=direction, run_order=run_order, path=path,
            chase_id=chase_id, tempo_source=tempo_source,
        )
        if not _inject_chase_into_workspace(chase_xml):
            return jsonify({"success": False, "error": "Failed to write chase to workspace"}), 500

    return jsonify({
        "success": True,
        "chase": {
            "id": chase_id,
            "name": name,
            "path": path,
            "steps": len(normalized_steps),
            "direction": direction,
            "run_order": run_order,
            "tempo_source": tempo_source,
            "speed": {
                "fade_in_ms":  fade_in_ms,
                "hold_ms":     hold_ms,
                "fade_out_ms": fade_out_ms,
            },
        },
    })


@app.route("/api/chases/<path:chase_id>", methods=["DELETE"])
def delete_chase(chase_id):
    """Remove a chase from the workspace. A running one is stopped first:
    once it's gone from the workspace nothing can find it to stop it."""
    chase = _find_function_element(chase_id, function_type="Chaser")
    fid = chase.get("ID") if chase is not None else None
    if fid and fid.isdigit() and (fid in _tap_runners or int(fid) in _qlc_started_chases):
        result, _status = _stop_chase_by_ref(fid)
        if not result.get("success"):
            return jsonify({"success": False, "error": "The chase is running and didn't stop, so it wasn't deleted: "
                            + (result.get("error") or "QLC+ didn't answer")}), 502
    try:
        with _WORKSPACE_LOCK:
            tree = ET.parse(WORKSPACE_PATH)
            root = tree.getroot()
            engine = _engine_element(root)
            if engine is None:
                return jsonify({"success": False, "error": "No Engine element in workspace"}), 500

            needle = str(chase_id).strip().lower()
            target = None
            for func in _engine_functions(engine):
                if func.get("Type") != "Chaser":
                    continue
                if func.get("ID") == str(chase_id) or (func.get("Name") or "").lower() == needle:
                    target = func
                    break
            if target is None:
                return jsonify({"success": False, "error": f"Chase not found: {chase_id}"}), 404

            engine.remove(target)
            _atomic_write_tree(tree)
        return jsonify({
            "success": True,
            "deleted": {"id": target.get("ID"), "name": target.get("Name")},
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ---------------------------------------------------------------------------
# Handing channels over to a chase QLC+ runs (#447)
# ---------------------------------------------------------------------------
# Every level the server writes (CH|<abs>|<value>) is a Simple Desk override
# in QLC+, and an override wins over QLC+'s own functions until
# sdResetChannel lets go of it. A chase started with setFunctionStatus would
# never show on a channel the server has written since QLC+ started.
#
# Measured in QLC+ 4.14.4 (docs/QLC_WEBSOCKET_API.md, "Simple Desk overrides"):
#   - a reset while a running function holds the channel puts the output
#     straight on the function's level, a fade included, with no frame of
#     anything else;
#   - a reset with no function on the channel drops it to 0 (to its default
#     for a non-intensity channel), and so does a reset of a channel that
#     was never overridden but still shows a level a stopped function left.
# So the order is: start the chase, see that QLC+ reports it running, and
# only then reset the channels that QLC+ itself says are overridden.


def _chase_channels(chase_element) -> set[int]:
    """Absolute channels (1-based) the chase's step scenes set."""
    channels = set()
    for scene_id in _chase_step_scene_ids(chase_element):
        scene = _find_scene_element(scene_id)
        if scene is None:
            continue
        channels.update(int(ch) for ch, _val in scene_to_channel_values(scene) if int(ch) > 0)
    return channels


def _handover_channels(function_channels, flags: dict, driven) -> list[int]:
    """Channels to reset so a running QLC+ function shows on them. Pure.

    Only those the function uses, that QLC+ reports as overridden (*flags*,
    from _parse_channel_flags) and that nothing in the server is driving
    right now (*driven*): a running effect or fade would write its next
    frame and take the channel straight back, which shows as a flicker."""
    driven = set(driven)
    return sorted(ch for ch in set(function_channels)
                  if ch not in driven and flags.get(ch, ("", False))[1])


def _reset_channel_commands(channels) -> list[str]:
    """sdResetChannel takes the same absolute, 1-based number as CH. Pure."""
    return [f"QLC+API|sdResetChannel|{int(ch)}" for ch in channels]


def _server_driven_channels() -> set[int]:
    """Channels something in the server keeps writing: under a running
    effect or audio-react, in a look, cue stack or brightness fade, in the
    flash strobe or a tap chase, or under the fixture editor's channel test.
    Hub side. (Held flashes are added on the QLC+ loop, where the flash
    layer lives.)"""
    driven = set(_fx_base)
    stack_fade = _stack_rt.get("fade")
    if stack_fade:      # also while it waits out the cue's delay
        driven.update(set(stack_fade.get("channels", ())) - _stack_rt["overridden"])
    bright = _bright_fade
    if bright.get("fading"):
        driven.update(set(bright.get("channels", ())) - bright["overridden"])
    driven.update(_flash_strobe["levels"])
    react = _audio_react
    if react:
        driven.update(react.get("base") or ())
    look = _look_state
    if look.get("fading"):
        driven.update(look.get("target", set()) - look["overridden"])
    for state in list(_tap_runners.values()):
        for scene_id in state.get("scene_ids") or ():
            scene = _find_scene_element(scene_id)
            if scene is not None:
                driven.update(int(ch) for ch, _val in scene_to_channel_values(scene))
    hold = _channel_test
    if hold:
        driven.add(hold["channel"])
    return driven


# QLC+ reports a function it has just started as Stopped for a while: asked
# right after the start it said Stopped 300 times of 300, and Running after
# 54 ms (75 ms at most), in QLC+ 4.14.4. So Stopped is asked again, this long.
HANDOVER_RUNNING_WAIT_S = 0.6
HANDOVER_RUNNING_POLL_S = 0.03


async def _function_running_async(function_id: int) -> bool:
    """Whether QLC+ reports the function running, waiting out the moment
    after a start in which it still says Stopped."""
    deadline = asyncio.get_running_loop().time() + HANDOVER_RUNNING_WAIT_S
    while True:
        reply = await _qlc_request_reply(f"QLC+API|getFunctionStatus|{int(function_id)}",
                                         "getFunctionStatus", timeout=1.0)
        status = reply.rsplit("|", 1)[-1].strip()
        if status == "Running":
            return True
        if status != "Stopped" or asyncio.get_running_loop().time() >= deadline:
            return False        # no such function in QLC+, or it never started (or has ended)
        await asyncio.sleep(HANDOVER_RUNNING_POLL_S)


async def _hand_over_to_function_async(function_id: int, channels: set, driven: set,
                                       blackouts: int | None = None) -> list[int] | None:
    """Reset the overridden channels among *channels*, once QLC+ reports the
    function running. Returns the channels reset, or None when nothing was
    handed over: the function isn't running (a reset would then drop its
    channels to 0), a full blackout has come in since the start
    (*blackouts* is _fade_gen as it was then), or the levels couldn't be read."""
    _values, flags = await _fetch_channel_flags(max(channels))
    if not flags:
        return None
    if not _handover_channels(channels, flags, ()):
        return []       # nothing of the chase's is pinned
    # Asked last, right before the resets: a single-shot chase can end at
    # any time, and its channels then belong to the look again.
    if not await _function_running_async(function_id):
        return None
    if blackouts is not None and _fade_gen != blackouts:    # a plain int read: loop-thread safe
        return None
    resets = _handover_channels(channels, flags, set(driven) | _flash.held_channels())
    if not resets:
        return []
    # QLC+ answers each reset with a getChannelsValues message, so each goes
    # out as a request for it. All at once: one by one, the chase would take
    # the rig over a channel at a time.
    answers = await asyncio.gather(
        *[_qlc_request_reply(cmd, "getChannelsValues", timeout=2.0) for cmd in _reset_channel_commands(resets)],
        return_exceptions=True)
    failed = [ch for ch, answer in zip(resets, answers, strict=True) if isinstance(answer, BaseException)]
    if failed:
        print(f"chase {function_id}: QLC+ didn't answer the reset of channel(s) {failed}")
    return resets


def _hand_over_to_chase(chase_element, function_id: int, blackouts: int | None = None) -> list[int]:
    """Let a chase QLC+ has just started show on the channels the server has
    written. Never raises: a chase left pinned is no worse than before."""
    if MOCK_DMX:
        return []       # the mock stepper writes the bus itself
    try:
        channels = _chase_channels(chase_element)
        if not channels:
            return []
        released = _qlc_run(
            _hand_over_to_function_async(int(function_id), channels, _server_driven_channels(), blackouts),
            timeout=4)
    except Exception as e:      # noqa: BLE001 - the chase runs either way
        print(f"chase {function_id}: channels not handed over to QLC+: {type(e).__name__}: {e}")
        return []
    if released is None:
        return []
    with _channel_test_lock:
        hold = _channel_test
        if hold is not None and hold["channel"] in channels:
            # The chase owns the channel under test from now on: the test's
            # release gives it to the chase, not back to the old look.
            hold["qlc_owned"] = True
    return released


def _chase_start_met_blackout(function_id: int, name, released: list) -> tuple[dict, int]:
    """A full blackout came in while the chase was starting. It may have
    looked for chases to stop before this one was listed, so the chase is
    stopped here, anything handed to it goes back to 0, and show mode keeps
    saying BLACKOUT."""
    stopped, raw = set_function_status(int(function_id), running=False)
    if released:
        set_channel_values([(ch, 0) for ch in released])
    error = "A blackout came in while the chase was starting, so the chase was stopped"
    if not stopped:
        error = f"A blackout came in while the chase was starting, and QLC+ didn't take its stop: {raw}"
    return {
        "success": False,
        "chase": {"id": int(function_id), "name": name},
        "response": raw,
        "error": error,
        "released_channels": [],
    }, 200


def _start_chase_by_ref(chase_id):
    """Start chase playback. Returns (result_dict, http_status).

    For tap-source chases the server drives the step loop so that BPM changes
    take effect immediately without touching QLC+'s in-memory timing.
    Fixed/audio chases delegate to QLC+ via setFunctionStatus, and QLC+ is
    then given the chase's channels the server had written (#447).
    """
    chase = _find_function_element(chase_id, function_type="Chaser")
    if chase is None:
        return {"success": False, "error": f"Chase not found: {chase_id}"}, 404
    fid = chase.get("ID")
    if not (fid and fid.isdigit()):
        return {"success": False, "error": f"Chase has no numeric ID: {chase.get('Name')}"}, 500
    name = chase.get("Name")

    if chase.get("TempoSource", "fixed") == "tap":
        scene_ids = _chase_step_scene_ids(chase)
        speed = next(iter(_find_children(chase, "Speed")), None)
        initial_step_ms = float(speed.get("Duration", "500")) if speed is not None else 500.0
        started = _start_tap_runner(fid, scene_ids, initial_step_ms)
        if not started:
            return {
                "success": False,
                "chase": {"id": int(fid), "name": name},
                "response": "",
                "error": "chase has no playable steps",
            }, 400
        _emit("chase_started", {"chase_id": int(fid), "chase_name": name})
        return {
            "success": True,
            "chase": {"id": int(fid), "name": name},
            "response": "tap runner started",
            "error": "",
        }, 200

    blackouts = _fade_gen       # a full blackout bumps it
    ok, raw = set_function_status(int(fid), running=True)
    released = []
    if ok and _fade_gen != blackouts:
        return _chase_start_met_blackout(int(fid), name, released)
    if ok:
        # After the start, never before: a reset ahead of it showed a dark
        # frame in 2 of 300 hand-overs (#447).
        released = _hand_over_to_chase(chase, int(fid), blackouts)
        if _fade_gen != blackouts:
            return _chase_start_met_blackout(int(fid), name, released)
        _clear_blackout_flag()
        _emit("chase_started", {"chase_id": int(fid), "chase_name": name})
    return {
        "success": ok,
        "chase": {"id": int(fid), "name": name},
        "response": raw,
        "error": "" if ok else raw,
        "released_channels": released,
    }, 200


def _stop_chase_by_ref(chase_id):
    """Stop chase playback. Returns (result_dict, http_status).

    Cancels the server-side tap runner if active, and also sends a
    setFunctionStatus stop to QLC+ (harmless if the chaser wasn't running there).
    """
    chase = _find_function_element(chase_id, function_type="Chaser")
    if chase is None:
        return {"success": False, "error": f"Chase not found: {chase_id}"}, 404
    fid = chase.get("ID")
    if not (fid and fid.isdigit()):
        return {"success": False, "error": f"Chase has no numeric ID: {chase.get('Name')}"}, 500
    name = chase.get("Name")
    tap_was_running = _stop_tap_runner(fid)
    ok, raw = set_function_status(int(fid), running=False)
    if ok or tap_was_running:
        _emit("chase_stopped", {"chase_id": int(fid), "chase_name": name})
    return {
        "success": ok or tap_was_running,
        "chase": {"id": int(fid), "name": name},
        "response": "tap runner stopped" if tap_was_running else raw,
        "error": "" if (ok or tap_was_running) else raw,
    }, 200


@app.route("/api/chases/<path:chase_id>/start", methods=["POST"])
def start_chase(chase_id):
    """Start chase playback."""
    result, status = _start_chase_by_ref(chase_id)
    return jsonify(result), status


@app.route("/api/chases/<path:chase_id>/stop", methods=["POST"])
def stop_chase(chase_id):
    """Stop chase playback."""
    result, status = _stop_chase_by_ref(chase_id)
    return jsonify(result), status


@app.route("/api/chases/<path:chase_id>/tempo", methods=["POST"])
def set_chase_tempo(chase_id):
    """Rewrite step Hold times for a chase from a tap-tempo BPM value.

    Body: { "bpm": 120 }
    Validates 40–240 BPM. Updates Speed Duration + every Step Hold in the workspace XML.
    """
    try:
        data = request.get_json(silent=True) or {}
        bpm_raw = data.get("bpm")
        if bpm_raw is None:
            return jsonify({"success": False, "error": "bpm is required"}), 400
        try:
            bpm = float(bpm_raw)
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "bpm must be a number"}), 400
        if not math.isfinite(bpm) or bpm < 40 or bpm > 240:
            return jsonify({
                "success": False,
                "error": f"BPM must be between 40 and 240, got {bpm}",
            }), 400

        step_ms = _bpm_to_step_ms(bpm)

        with _WORKSPACE_LOCK:
            tree = ET.parse(WORKSPACE_PATH)
            root = tree.getroot()
            engine = _engine_element(root)
            if engine is None:
                return jsonify({"success": False, "error": "No Engine element in workspace"}), 500

            needle = str(chase_id).strip().lower()
            target = None
            for func in _engine_functions(engine):
                if func.get("Type") != "Chaser":
                    continue
                if func.get("ID") == str(chase_id) or (func.get("Name") or "").lower() == needle:
                    target = func
                    break
            if target is None:
                return jsonify({"success": False, "error": f"Chase not found: {chase_id}"}), 404

            speed = next(iter(_find_children(target, "Speed")), None)
            if speed is not None:
                speed.set("Duration", str(step_ms))

            for step in _find_children(target, "Step"):
                step.set("Hold", str(step_ms))

            _atomic_write_tree(tree)

        # Update the live server-side tap runner if this chase is currently running.
        # The async loop reads state['step_ms'] on every iteration so the next step
        # fires at the new BPM without any restart or QLC+ reload.
        live_updated = _update_tap_runner_bpm(target.get("ID", ""), step_ms)

        return jsonify({
            "success": True,
            "bpm": bpm,
            "step_ms": step_ms,
            "live_updated": live_updated,
            "chase": {"id": target.get("ID"), "name": target.get("Name")},
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# =============================================================================
# Cue lists — audio-synced show programming (issue #8)
# =============================================================================
#
# A *cue list* is an ordered list of cues; each cue has an absolute timestamp
# relative to GO and an action to dispatch. When the operator (or agent)
# presses GO, the server starts an internal clock and fires each cue at its
# at_ms timestamp. This is the QLab / ETC Ion model — the "cue stack" that
# every live show is built on.
#
# Sync-mode only for v1: the user runs their audio in OBS / Logic / whatever
# and presses GO on the cue list at the same moment. The server doesn't play
# audio itself. Future work could add player-mode.
#
# Persistence: ~/.qlcplus/cue_lists.json (separate from QLC+ workspace —
# cue lists are a control-server concept, not a QLC+ function type).
#
# Cue shape (all forms accepted by the API):
#
#   { "at": "0:32",        "scene": "Chorus" }
#   { "at": "1:45.500",    "chase": "Sunset" }
#   { "at_ms": 32000,      "action": "strobe", "parameters": {"rate": 12} }
#   { "at": "0:08",        "scene": "Daylight", "groups": ["key-lights"] }
#
# Internally everything is normalized to:
#   { "at_ms": int, "action": str, "parameters": dict, "groups": list|null }


def _load_cue_lists() -> dict:
    """Return the persisted cue-list registry, tolerant of missing file."""
    if not CUE_LISTS_FILE.exists():
        return {"next_id": 1, "cue_lists": []}
    try:
        data = json.loads(CUE_LISTS_FILE.read_text())
    except json.JSONDecodeError:
        _quarantine_corrupt(CUE_LISTS_FILE)
        return {"next_id": 1, "cue_lists": []}
    if not isinstance(data, dict):
        return {"next_id": 1, "cue_lists": []}
    data.setdefault("next_id", 1)
    data.setdefault("cue_lists", [])
    return data


def _save_cue_lists(data: dict) -> None:
    CUE_LISTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(CUE_LISTS_FILE, json.dumps(data, indent=2))
    _store_view_drop(CUE_LISTS_FILE)


def _cue_lists_view() -> dict:
    """The cue-list registry for READING only: shared between calls, parsed
    once per version of the file (_store_view). Never change it; edits go
    through _load_cue_lists() / _find_cue_list() and _save_cue_lists()."""
    return _store_view(CUE_LISTS_FILE, _load_cue_lists)


def _parse_time_ms(value) -> int | None:
    """Coerce a time input to milliseconds.

    Accepts:
        12345           int / float → ms
        "12345"         numeric string → ms
        "12345ms"       explicit ms
        "32s"           seconds
        "0:32"          MM:SS
        "0:32.5"        MM:SS.fff
        "1:23:45"       HH:MM:SS
        "1:23:45.250"   HH:MM:SS.fff
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        return max(0, int(value))

    text = str(value).strip().lower()
    if not text:
        return None

    # Handle suffix forms
    if text.endswith("ms"):
        try:
            return max(0, int(float(text[:-2].strip())))
        except ValueError:
            return None
    if text.endswith("s") and not text.endswith("ms"):
        try:
            return max(0, int(float(text[:-1].strip()) * 1000))
        except ValueError:
            return None

    # Colon-separated forms
    if ":" in text:
        parts = text.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        if len(nums) == 2:
            minutes, seconds = nums
            return max(0, int((minutes * 60 + seconds) * 1000))
        if len(nums) == 3:
            hours, minutes, seconds = nums
            return max(0, int((hours * 3600 + minutes * 60 + seconds) * 1000))
        return None

    # Plain numeric → ms
    try:
        return max(0, int(float(text)))
    except ValueError:
        return None


def _format_time_ms(ms: int) -> str:
    """Format ms as M:SS.mmm or H:MM:SS.mmm for display."""
    if ms is None:
        return "—"
    ms = max(0, int(ms))
    millis = ms % 1000
    total_s = ms // 1000
    h = total_s // 3600
    m = (total_s % 3600) // 60
    s = total_s % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}.{millis:03d}"
    return f"{m}:{s:02d}.{millis:03d}"


def _normalize_cue(raw_cue) -> dict:
    """Resolve a raw cue dict into the canonical internal form.

    Returns a dict with one of:
        {"error": "..."}           — couldn't parse
        {"at_ms", "action", "parameters", "groups"} (+ "note" when the cue has one)

    Accepted shapes for the action portion:
        {"scene": "Name"}                  → activate_scene
        {"chase": "Name"}                  → start_chase
        {"action": "strobe", "parameters": {...}}
        {"action": "blackout"}
    """
    if not isinstance(raw_cue, dict):
        return {"error": f"Cue must be an object, got {type(raw_cue).__name__}"}

    norm = _normalize_cue_action(raw_cue)
    if "error" in norm:
        return norm
    note_raw = raw_cue.get("note")
    if note_raw not in (None, ""):
        if not isinstance(note_raw, str):
            return {"error": "Cue 'note' must be text"}
        note = " ".join(note_raw.split())
        if len(note) > cue_stack.MAX_TEXT:
            return {"error": f"Cue 'note' is longer than {cue_stack.MAX_TEXT} characters"}
        if note:
            norm["note"] = note
    return norm


def _normalize_cue_action(raw_cue: dict) -> dict:
    """_normalize_cue without the note: time, action and groups."""
    at_input = raw_cue.get("at") if "at" in raw_cue else raw_cue.get("at_ms")
    if at_input is None:
        return {"error": "Cue missing 'at' or 'at_ms'"}
    at_ms = _parse_time_ms(at_input)
    if at_ms is None:
        return {"error": f"Cue 'at' is not parseable: {at_input!r}"}

    groups = raw_cue.get("groups") or None

    # Resolve the action portion
    fade_raw = raw_cue.get("fade_ms", raw_cue.get("fade"))
    fade = {}
    if fade_raw not in (None, ""):
        fade_ms = _parse_time_ms(fade_raw)
        if fade_ms is None or fade_ms < 0 or fade_ms > cue_stack.MAX_TIME_MS:
            return {"error": f"Cue 'fade' is not a time from 0 to 1 hour: {fade_raw!r}"}
        fade = {"fade_ms": fade_ms}
    if "scene" in raw_cue:
        return {
            "at_ms": at_ms,
            "action": "activate_scene",
            "parameters": {"scene": raw_cue["scene"], **fade},
            "groups": groups,
        }
    if "palette" in raw_cue:
        return {
            "at_ms": at_ms,
            "action": "apply_palette",
            "parameters": {"palette": raw_cue["palette"], **fade},
            "groups": groups,
        }
    if "chase" in raw_cue:
        return {
            "at_ms": at_ms,
            "action": "start_chase",
            "parameters": {"chase": raw_cue["chase"]},
            "groups": groups,
        }
    if "action" in raw_cue:
        return {
            "at_ms": at_ms,
            "action": str(raw_cue["action"]),
            "parameters": raw_cue.get("parameters", {}) or {},
            "groups": groups,
        } if isinstance(raw_cue.get("parameters", {}) or {}, dict) else {
            "error": "Cue 'parameters' must be an object",
        }
    return {"error": "Cue must have 'scene', 'palette', 'chase', or 'action'"}


def _validate_cue_action(cue: dict) -> str | None:
    """Cross-check that the cue references existing scenes/chases. Returns
    an error string or None.

    Doesn't validate action names since execute_lighting_action will reject
    unknown ones at fire time — but the agent gets a much better signal if
    we catch broken refs before storage.
    """
    action = cue["action"]
    params = cue["parameters"]
    if action == "activate_scene":
        scene_ref = params.get("scene") or params.get("name") or params.get("id")
        if _find_scene_element(scene_ref) is None:
            return f"Scene not found: {scene_ref!r}"
    elif action in ("start_chase", "stop_chase"):
        chase_ref = params.get("chase") or params.get("name") or params.get("id")
        if _find_function_element(chase_ref, function_type="Chaser") is None:
            return f"Chase not found: {chase_ref!r}"
    elif action == "apply_palette":
        ref = params.get("palette") or params.get("name") or params.get("id")
        if palettes.find(_load_palettes()["palettes"], ref) is None:
            return f"Palette not found: {ref!r}"
    elif action in ("start_effect", "stop_effect"):
        ref = params.get("effect") or params.get("name") or params.get("id")
        if action == "start_effect" and effects.find(_load_effects()["effects"], ref) is None:
            return f"Effect not found: {ref!r}"
        fade = params.get("fade_ms", params.get("fade"))
        if fade not in (None, ""):
            fade_ms = _parse_time_ms(fade)
            if fade_ms is None or not 0 <= fade_ms <= cue_stack.MAX_TIME_MS:
                return f"Effect fade is not a time from 0 to 1 hour: {fade!r}"
    elif action == "audio_react":
        _settings, err = audio_react.parse_settings(params, require_effect=True)
        if err:
            return f"audio_react: {err}"
    return None


def _normalize_cues(raw_cues, check_refs: bool = True) -> tuple[list[dict], list[dict]]:
    """Normalize and validate a cue array. Returns (cues sorted by time, errors).

    Errors are ``{"index", "error"}`` against the input order. With
    *check_refs* off, scene and chase names aren't looked up (each lookup
    parses the workspace file; preview checks only the cue it fires).
    """
    if not isinstance(raw_cues, list) or not raw_cues:
        return [], [{"index": None, "error": "cues must be a non-empty array"}]
    cues, errors = [], []
    for i, raw in enumerate(raw_cues):
        norm = _normalize_cue(raw)
        if "error" in norm:
            errors.append({"index": i, "error": norm["error"]})
            continue
        ref_err = _validate_cue_action(norm) if check_refs else None
        if ref_err:
            errors.append({"index": i, "error": ref_err})
            continue
        cues.append(norm)
    cues.sort(key=lambda c: c["at_ms"])
    return cues, errors


def _serialize_cue(cue: dict) -> dict:
    """Cue → API-friendly form with both numeric and human-readable time."""
    return {
        "at_ms": cue["at_ms"],
        "at": _format_time_ms(cue["at_ms"]),
        "action": cue["action"],
        "parameters": cue["parameters"],
        "groups": cue.get("groups"),
        **({"note": cue["note"]} if cue.get("note") else {}),
    }


# How far into a timeline its song starts, so the lights can run before the
# music (a lead-in) and the song comes in at "song starts at". Song time is
# timeline time minus this. Stored on the cue list as audio_offset_ms.
AUDIO_OFFSET_MAX_MS = 10 * 60 * 1000


def _parse_audio_offset_ms(value) -> tuple[int | None, str | None]:
    """(offset in ms, None) for a valid "song starts at", else (None, error).
    Milliseconds, or a time like "0:10" or "10s" (_parse_time_ms), 0 to
    AUDIO_OFFSET_MAX_MS; null means 0."""
    if value is None:
        return 0, None
    if isinstance(value, str):
        text = value.strip()
        parsed = _parse_time_ms(text) if not text.startswith("-") else -1
        if parsed is None:
            return None, "audio_offset_ms must be milliseconds or a time like 0:10 or 10s"
        value = parsed
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None, "audio_offset_ms must be milliseconds or a time like 0:10 or 10s"
    if value < 0:
        return None, "audio_offset_ms can't be negative: the song can start later than the lights, not earlier"
    if value > AUDIO_OFFSET_MAX_MS:
        return None, f"audio_offset_ms is at most {AUDIO_OFFSET_MAX_MS} (10 minutes)"
    return int(round(value)), None


def _cue_list_audio_offset(cl: dict) -> int:
    """The stored "song starts at" (ms), 0 when unset or unreadable."""
    v = cl.get("audio_offset_ms")
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 0


def _serialize_cue_list(cl: dict, include_runtime: bool = False, include_cues: bool = True) -> dict:
    out = {
        "id": cl["id"],
        "name": cl["name"],
        "description": cl.get("description", ""),
        "duration_ms": cl.get("duration_ms", 0),
        "duration": _format_time_ms(cl.get("duration_ms", 0)),
        "cue_count": len(cl.get("cues", [])),
        "audio_file": cl.get("audio_file"),
        "audio_offset_ms": _cue_list_audio_offset(cl),
    }
    if include_cues:
        out["cues"] = [_serialize_cue(c) for c in cl.get("cues", [])]
        out["cues_version"] = _cues_version(cl.get("cues", []))
    if include_runtime:
        out["runtime"] = _cue_list_runtime(_active_cue_lists.get(cl["id"]))
    return out


def _find_cue_list(id_or_name) -> tuple[dict, dict] | tuple[None, None]:
    """Return (full_store, found_cue_list) or (None, None) if not found.

    Accepts either an integer ID or a case-insensitive name match.
    """
    return _match_cue_list(_load_cue_lists(), id_or_name)


def _find_cue_list_ro(id_or_name) -> dict | None:
    """The cue list by id or name for READING only (it is the shared
    _cue_lists_view() copy: never change it), or None."""
    return _match_cue_list(_cue_lists_view(), id_or_name)[1]


def _match_cue_list(data: dict, id_or_name) -> tuple[dict, dict] | tuple[None, None]:
    match = id_then_name(data["cue_lists"], id_or_name)
    return (data, match) if match is not None else (None, None)


def id_then_name(items: list, ref):
    """The item whose id is *ref*, else the one named *ref* (case ignored),
    else None. Ids first, over the whole list: the page always asks by id,
    and in one pass a timeline NAMED "2" ahead of the one whose ID is 2 was
    opened, run or deleted in its place. Pure."""
    needle = str(ref).strip()
    for item in items:
        if str(item["id"]) == needle:
            return item
    needle = needle.lower()
    for item in items:
        if str(item.get("name") or "").lower() == needle:
            return item
    return None


def _cue_active_at(cues: list[dict], at_ms: int) -> dict | None:
    """Return the last cue whose at_ms <= at_ms, or None if at_ms is
    before the first cue (or there are no cues)."""
    candidates = [c for c in cues if c["at_ms"] <= at_ms]
    if not candidates:
        return None
    return max(candidates, key=lambda c: c["at_ms"])


def _audio_file_path(cl: dict) -> Path | None:
    """Resolve a cue list's associated audio file within CUE_AUDIO_DIR.

    Returns None if there's no audio_file set, it's an absolute path, or it
    resolves outside CUE_AUDIO_DIR (path traversal guard).
    """
    audio_file = cl.get("audio_file")
    if not audio_file:
        return None
    if Path(audio_file).is_absolute():
        return None
    candidate = (CUE_AUDIO_DIR / audio_file).resolve()
    audio_dir = CUE_AUDIO_DIR.resolve()
    if audio_dir not in candidate.parents and candidate != audio_dir:
        return None
    return candidate


def _wav_peaks(path: Path, resolution_ms: int = 50) -> list[dict]:
    """Return per-bucket {"peak", "rms"} amplitude data (normalized 0-1)
    for a PCM WAV file, one bucket per resolution_ms of audio.

    Pure stdlib (wave + array) — deliberately avoids numpy so this helper
    (and CI) never depends on it.
    """
    import array

    with wave.open(str(path), "rb") as wf:
        n_channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        frame_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    type_codes = {1: "b", 2: "h", 4: "i"}
    if sample_width not in type_codes or n_channels < 1 or frame_rate <= 0:
        return []

    samples = array.array(type_codes[sample_width])
    samples.frombytes(raw[: len(raw) - (len(raw) % (sample_width * n_channels))])
    max_val = float(2 ** (8 * sample_width - 1))

    frames_per_bucket = max(1, int(frame_rate * resolution_ms / 1000))
    samples_per_bucket = frames_per_bucket * n_channels

    peaks = []
    for start in range(0, len(samples), samples_per_bucket):
        bucket = samples[start:start + samples_per_bucket]
        if not bucket:
            continue
        peak = max(abs(s) for s in bucket) / max_val
        rms = math.sqrt(sum((s / max_val) ** 2 for s in bucket) / len(bucket))
        peaks.append({"peak": round(min(1.0, peak), 4), "rms": round(min(1.0, rms), 4)})
    return peaks


# ----------------------------------------------------------------------------
# Playback engine — one asyncio task per running cue list
# ----------------------------------------------------------------------------

# Registry of currently-playing cue lists.
# Shape: { cue_list_id: { 'task', 'started_at', 'cues_fired', 'cue_list' } }
_active_cue_lists: dict[int, dict] = {}
_active_cue_lists_lock = threading.Lock()


CUE_LIST_TICK_S = 0.05            # longest sleep: how soon a pause or jump is noticed
CUE_LIST_EXTERNAL_HOLD_S = 0.5    # an external clock that goes quiet this long means "paused"
CUE_LIST_EXTERNAL_JUMP_MS = 250   # external time this far from ours is a jump, not drift


def _transport_now() -> float:
    """The clock cue list runs are timed on (the cue_transport anchors, the
    external-time hold, a stack fade's progress): seconds that only go
    forward, like _fx_clock. Not the wall clock: the Pi has no RTC, and an
    NTP step mid-run would fire every remaining cue at once or freeze the
    list (#411). Wall time is kept only for display ("started_at") and in the
    saved show state, which outlives a reboot."""
    return time.monotonic()


async def _run_cue_list_async(
    cue_list_id: int,
    cues: list[dict],
    *,
    now=_transport_now,
    sleep=asyncio.sleep,
    entry: dict | None = None,
):
    """Play a cue list: fire each cue when the list's clock reaches its at_ms.

    The clock lives in ``entry["clock"]`` (see cue_transport.py) and the hub
    swaps it to pause, resume or jump. When its ``gen`` changes, the look for
    the new position is replayed and playback carries on from there. With
    ``entry["external"]`` the clock follows another app's time (OSC), holds
    when that goes quiet, and the run doesn't end at the last cue.

    Designed to tolerate cue dispatch failures: one bad cue prints a warning
    but the remaining cues still fire on schedule.

    ``now`` and ``sleep`` are injectable for testing with a fake clock.
    """
    started_at = now()
    fired_indexes: list[int] = []

    # This runs on the QLC+ loop thread, which must not take green locks
    # (_active_cue_lists_lock is one under eventlet). Single dict operations
    # are atomic under the GIL, so read and write the registry without it.
    if entry is None:
        entry = _active_cue_lists.setdefault(cue_list_id, {})
    if "clock" not in entry:
        entry["clock"] = cue_transport.new_clock(0, started_at)
    entry.setdefault("started_at", time.time())     # wall time, for display only
    entry["cues_fired"] = fired_indexes

    # Stable order in case caller passed cues out of timestamp order
    pairs = sorted(enumerate(cues), key=lambda item: item[1]["at_ms"])
    ordered = [cue for _, cue in pairs]
    original = [idx for idx, _ in pairs]

    def fire(i, pos=None):
        cue = ordered[i]
        action_data = {"action": cue["action"], "parameters": cue["parameters"]}
        # A replay (a start or a jump part-way in) fires cues after their
        # time: their fades only run for what's left of them.
        late = pos - cue["at_ms"] if pos is not None else 0
        # execute_lighting_action is sync and waits on this same loop for
        # its channel writes, so on the loop thread it must run on the hub
        # instead (deferred, fire-and-forget), on this list's own lane: in
        # order, without holding up MIDI or other lists (#412). Elsewhere it
        # runs inline.
        _call_on_hub_in_order(("cue_list", cue_list_id), _if_still_running, entry, _before_blackout, _blackout_seq,
                              _fire_cue, cue_list_id, original[i], cue["action"], action_data, cue.get("groups"),
                              late)
        fired_indexes.append(original[i])

    gen = None
    nxt = 0
    applied = None
    try:
        while True:
            t = now()
            clock = entry["clock"]
            # Saved while running or paused (#live edits): take the new cues.
            # Upcoming cues fire as edited; the look here is applied again
            # only if the edit changed it (re-firing an unchanged look would
            # restart its effects).
            update = entry.get("cues_update")
            if update is not None and update is not applied:
                applied = update
                here = cue_transport.position(clock, t)
                before = [ordered[i] for i in cue_transport.replay_indexes(ordered, here)]
                pairs = sorted(enumerate(update), key=lambda item: item[1]["at_ms"])
                ordered = [cue for _, cue in pairs]
                original = [idx for idx, _ in pairs]
                nxt = cue_transport.next_index(ordered, here)
                if [ordered[i] for i in cue_transport.replay_indexes(ordered, here)] != before:
                    gen = None
            if (entry.get("external") and not clock["paused"] and entry.get("last_ext") is not None
                    and t - entry["last_ext"] > CUE_LIST_EXTERNAL_HOLD_S):
                clock = cue_transport.pause(clock, t)
                entry["clock"] = clock
            pos = cue_transport.position(clock, t)
            if clock["gen"] != gen:
                gen = clock["gen"]
                if pos > cue_transport.EPSILON_MS:
                    # A jump or a start part-way in: the replay window opens at
                    # the last base cue, so stops before it never fire. Stop
                    # effects this point wouldn't have running (on the hub,
                    # ahead of the replayed cues).
                    _call_on_hub_in_order(("cue_list", cue_list_id), _if_still_running, entry, _fx_reconcile,
                                          cue_transport.effects_at(ordered, pos))
                for i in cue_transport.replay_indexes(ordered, pos):
                    fire(i, pos)
                nxt = cue_transport.next_index(ordered, pos)
            elif not clock["paused"]:
                due = cue_transport.due_indexes(ordered, nxt, pos)
                for i in due:
                    fire(i)
                nxt += len(due)
            entry["next"] = nxt
            # Done once every cue has fired and the song (if any) has ended:
            # a timeline whose last cue comes early keeps running to the end
            # of its song, like the cursor and the cue stack's follow do.
            if (nxt >= len(ordered) and not clock["paused"] and not entry.get("external")
                    and pos >= entry.get("end_ms", 0)):
                break
            if clock["paused"]:
                await sleep(CUE_LIST_TICK_S)
            else:
                await sleep(cue_transport.sleep_for(ordered, nxt, pos, CUE_LIST_TICK_S))
    except asyncio.CancelledError:
        # Normal path for stop_cue_list — just exit cleanly
        raise
    except Exception as e:
        print(f"[cue-list {cue_list_id}] playback engine error: {e}")
    finally:
        # Only drop our own registration; a restart may have replaced it.
        if _active_cue_lists.get(cue_list_id) is entry:
            _active_cue_lists.pop(cue_list_id, None)


# Cue actions that wait on something slow (an AI provider, tens of seconds).
SLOW_CUE_ACTIONS = frozenset({"generate_scene"})


def _if_still_running(entry: dict, fn, *args) -> None:
    """Run a cue list's queued hub call unless its run has been stopped since
    (a stop, the same list started again, a cue stack moving on). A cue can
    wait on its lane behind a slow QLC+; fired after the stop it would light
    its look over whatever replaced the run. A run that played to its end is
    not stopped, so its last cues still fire."""
    if not entry.get("stopped"):
        with _played_for(entry.get("origin", flash_limits.LOCAL)):
            fn(*args)


def _fire_cue(cue_list_id, idx, action, action_data, groups, late_ms: float = 0) -> None:
    """Fire one cue. A slow action gets its own greenlet (a thread without
    eventlet): a list's cues run in order on its hub lane, and a 30 s AI call
    there would hold back every later cue of the list until it returned."""
    if action in SLOW_CUE_ACTIONS:
        threading.Thread(
            target=_fire_cue_now, args=(cue_list_id, idx, action, action_data, groups, late_ms),
            daemon=True, name=f"cue-{action}",
        ).start()
        return
    _fire_cue_now(cue_list_id, idx, action, action_data, groups, late_ms)


def _fire_cue_now(cue_list_id, idx, action, action_data, groups, late_ms: float = 0) -> None:
    """Run one cue's action, reporting (not raising) failures so one bad cue
    doesn't stop the rest of the list. *late_ms*: replayed this long after
    its time, so only the rest of its fade runs (see _late_action)."""
    try:
        if late_ms > 0:
            action_data = _late_action(action_data, late_ms, _scene_fade_lookup())
        result = execute_lighting_action(action_data, target_groups=groups, from_cue_list=True)
        if isinstance(result, dict) and not result.get("success", True):
            print(f"[cue-list {cue_list_id}] cue #{idx} ({action}) failed: {result.get('error')}")
    except Exception as e:
        print(f"[cue-list {cue_list_id}] cue #{idx} ({action}) failed: {e}")


def _cue_list_end_ms(cue_list: dict) -> int:
    """Where a run ends: the timeline's length (its last cue or its song,
    whichever is later). 0 if the song's length can't be read, so the run
    ends at its last cue as before."""
    try:
        return int(_cue_list_length_ms(cue_list))
    except Exception as exc:
        print(f"[cue-list {cue_list.get('id')}] couldn't read its length: {type(exc).__name__}: {exc}")
        return 0


def _go_cue_list(cue_list: dict, at_ms: float = 0, *, external: bool = False, paused: bool = False) -> bool:
    """Start playback at *at_ms* (the look for that moment is applied first).
    If already running, cancel the old run and start fresh (matches "press
    GO twice = restart")."""
    cl_id = cue_list["id"]
    with _active_cue_lists_lock:
        existing = _active_cue_lists.get(cl_id)
    if existing and existing.get("task"):
        existing["task"].cancel()
    if existing:
        existing["stopped"] = True         # a cue stack waiting on the old run lets go

    # A fresh registry entry per run, so the old run's cleanup can't remove it.
    now = _transport_now()
    entry = {
        "clock": cue_transport.new_clock(at_ms, now, paused=paused),
        "external": external,
        "last_ext": now if external else None,
        "started_at": time.time(),         # wall time, for display only
        "cues_fired": [],
        "next": 0,
        "end_ms": _cue_list_end_ms(cue_list),
        "origin": _effect_origin(),
    }
    with _active_cue_lists_lock:
        _active_cue_lists[cl_id] = entry

    # Schedule the coroutine on the QLC+ background loop so we share an
    # event loop with the WebSocket writes (no cross-loop weirdness).
    cues = list(cue_list.get("cues", []))
    entry["task"] = _qlc_submit(_run_cue_list_async(cl_id, cues, entry=entry))
    return True


def _cue_list_transport(cl_id: int, op: str, at_ms: float | None = None) -> dict | None:
    """Pause, resume or seek a running cue list. Returns its runtime, or
    None if it isn't running. Swaps the clock in one assignment (see
    cue_transport.py), which the runner picks up within a tick."""
    entry = _active_cue_lists.get(cl_id)
    if entry is None or "clock" not in entry:
        return None
    now = _transport_now()
    clock = entry["clock"]
    if op == "pause":
        entry["clock"] = cue_transport.pause(clock, now)
    elif op == "resume":
        if clock["paused"]:
            entry["clock"] = cue_transport.resume(clock, now)
    elif op == "seek":
        entry["clock"] = cue_transport.seek(clock, at_ms or 0, now)
    else:
        raise ValueError(op)
    if op != "pause" and _request_origin() != flash_limits.LOCAL:
        entry["origin"] = _request_origin()    # what it fires from here on is the model's doing
    if op != "pause":
        entry["external"] = False          # a hand on the transport takes over from the clock
    return _cue_list_runtime(entry, now)


def _cue_list_external_time(cue_list: dict, seconds: float) -> str:
    """Follow another app's playhead (OSC /cue_list/<id>/time). Starts the
    list if needed; jumps when the time moves more than a small drift."""
    pos = seconds * 1000
    now = _transport_now()
    entry = _active_cue_lists.get(cue_list["id"])
    if entry is None or "clock" not in entry:
        _go_cue_list(cue_list, pos, external=True)
        return "started"
    entry["external"] = True
    entry["last_ext"] = now
    clock = entry["clock"]
    if abs(cue_transport.position(clock, now) - pos) > CUE_LIST_EXTERNAL_JUMP_MS:
        entry["clock"] = cue_transport.seek(clock, pos, now, paused=False)
        return "jumped"
    entry["clock"] = cue_transport.retime(clock, pos, now)
    return "following"


def _cue_list_runtime(entry: dict | None, now: float | None = None) -> dict:
    if not entry or "clock" not in entry:
        return {"running": False}
    now = _transport_now() if now is None else now
    pos = int(cue_transport.position(entry["clock"], now))
    return {
        "running": True,
        "paused": entry["clock"]["paused"],
        "external": bool(entry.get("external")),
        "elapsed_ms": pos,
        "elapsed": _format_time_ms(pos),
        "cues_fired": entry.get("next", len(entry.get("cues_fired", []))),
        "started_at": entry.get("started_at"),
    }


def _stop_cue_list(cl_id: int) -> bool:
    with _active_cue_lists_lock:
        entry = _active_cue_lists.get(cl_id)
    if not entry:
        return False
    entry["stopped"] = True                # a cue stack waiting on its end lets go
    task = entry.get("task")
    if task is not None:
        task.cancel()
    # The runner's own cleanup never runs if it is cancelled before it
    # starts, so drop the entry here too (only if it's still this run's).
    with _active_cue_lists_lock:
        if _active_cue_lists.get(cl_id) is entry:
            _active_cue_lists.pop(cl_id, None)
    # A stop between a strobe cue and its "off" would leave a dimmer flash
    # running for good; the look comes back instead.
    _flash_strobe_stop()
    return True


# ----------------------------------------------------------------------------
# endpoints
# ----------------------------------------------------------------------------


@app.route("/api/cue_lists", methods=["GET"])
def list_cue_lists():
    """List every saved cue list with runtime status for any currently playing.
    ?colors=1 adds "colors": the main colour of each scene or palette cue, in
    time order, for the swatch strips in the cue stack picker. ?summary=1
    leaves out each list's "cues" (cue_count stays), for pickers that only
    show the lists: the cues are most of the reply."""
    data = _cue_lists_view()
    summary = bool(request.args.get("summary"))
    out = [_serialize_cue_list(cl, include_runtime=True, include_cues=not summary)
           for cl in data["cue_lists"]]
    if request.args.get("colors"):
        try:
            fixtures = get_workspace_fixtures()
        except Exception:       # noqa: BLE001
            fixtures = []
        seen: dict = {}         # one look's colour, shared by every list that uses it
        for row, cl in zip(out, data["cue_lists"], strict=True):
            row["colors"] = _cue_list_colors(cl, fixtures, seen)
    return jsonify({"cue_lists": out})


CUE_LIST_SWATCH_MAX = 24


def _cue_list_colors(cl: dict, fixtures: list, seen: dict | None = None) -> list:
    """The main colour of each scene or palette cue in a timeline, in time
    order (None for a dark one), for the swatch strips in the pickers. Each
    look is read once however often the timeline uses it; pass the same
    *seen* for every list in a request to read it once for all of them."""
    seen = {} if seen is None else seen
    out = []
    for cue in sorted(cl.get("cues") or [], key=lambda c: c.get("at_ms", 0)):
        params = cue.get("parameters") or {}
        if cue.get("action") == "activate_scene":
            ref = params.get("scene") or params.get("name") or params.get("id")
            look = {"scene_id": str(ref)} if ref not in (None, "") else None
        elif cue.get("action") == "apply_palette":
            ref = params.get("palette") or params.get("name") or params.get("id")
            look = {"palettes": [str(ref)]} if ref not in (None, "") else None
        else:
            continue
        if look is None:
            continue
        key = json.dumps(look, sort_keys=True)
        if key not in seen:
            seen[key] = _dominant_color(_cue_colors({"look": look}, fixtures))
        out.append(seen[key])
        if len(out) >= CUE_LIST_SWATCH_MAX:
            break
    return out


@app.route("/api/cue_lists/active", methods=["GET"])
def list_active_cue_lists():
    """List only cue lists that are currently playing, with elapsed time.

    Every open Show tab polls this, so when nothing is playing it answers
    without reading the cue list file off the SD card."""
    with _active_cue_lists_lock:
        snapshot = dict(_active_cue_lists)
    if not snapshot:
        return jsonify({"active": []})
    data = _cue_lists_view()
    by_id = {cl["id"]: cl for cl in data["cue_lists"]}
    active = []
    for cl_id, runtime in snapshot.items():
        cl = by_id.get(cl_id)
        if cl is None:
            continue
        rt = _cue_list_runtime(runtime)
        if not rt["running"]:
            continue
        active.append({
            "id": cl_id,
            "name": cl["name"],
            "elapsed_ms": rt["elapsed_ms"],
            "elapsed": rt["elapsed"],
            "paused": rt["paused"],
            "external": rt["external"],
            "cues_fired": rt["cues_fired"],
            "cues_total": len(cl["cues"]),
            "duration_ms": cl.get("duration_ms", 0),
        })
    return jsonify({"active": active})


def _cues_version(cues) -> str:
    """A short hash of a cue list's or a stack's cues as stored. Editors send
    it back with a save ("base_cues_version"); a different one means someone
    else (another device, chat, the MCP server) saved the cues meanwhile
    (#416). Only the cues: a song attached or a rename isn't a conflict for a
    save that replaces the cues."""
    raw = json.dumps(cues or [], sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.blake2b(raw.encode(), digest_size=8).hexdigest()


def _stale_cues_response(body: dict, stored_cues, kind: str, current):
    """A 409 with the current copy when *body* replaces the cues from a stale
    base, a 400 when the base isn't a string, else None. No base: no check
    (MCP, chat and scripts overwrite, as before). *current* builds the copy
    to send back, and is only called for a stale save."""
    if "cues" not in body or body.get("base_cues_version") is None:
        return None
    base = body["base_cues_version"]
    if not isinstance(base, str):
        return jsonify({"success": False, "error": "base_cues_version must be a string"}), 400
    if base == _cues_version(stored_cues):
        return None
    what = "timeline" if kind == "cue_list" else "cue stack"
    return jsonify({
        "success": False, "stale": True,
        "error": f"This {what} was changed somewhere else since you opened it",
        kind: current(),
    }), 409


def _cue_list_version(cl: dict) -> str:
    """A short hash of a cue list as stored (its cues, name, length, song
    settings): it changes whenever any of them does, and only then."""
    raw = json.dumps(cl, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.blake2b(raw.encode(), digest_size=8).hexdigest()


@app.route("/api/cue_lists/<cl_id_or_name>", methods=["GET"])
def describe_cue_list(cl_id_or_name):
    """Return a single cue list's full definition plus runtime status and
    what the Pi holds of its song ("audio").

    "version" changes whenever the stored cue list does. ?known_version=<it>
    leaves out "cues" while it still matches ("cues_unchanged": true), so a
    page polling a running list (Show mode, twice a second) gets the clock,
    marks and song details without the whole cue array each time."""
    cl = _find_cue_list_ro(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    version = _cue_list_version(cl)
    unchanged = request.args.get("known_version") == version
    out = _serialize_cue_list(cl, include_runtime=True, include_cues=not unchanged)
    out["version"] = version
    if unchanged:
        out["cues_unchanged"] = True
    out["audio"] = _cue_list_audio_info(cl)
    # Rehearsal markers ride along so Show mode's poll sees new ones; they are not cues.
    out["marks"] = _rehearsal_marks_payload(cl["id"])["marks"]
    return jsonify({"success": True, "cue_list": out})


@app.route("/api/cue_lists", methods=["POST"])
def create_cue_list():
    """Create a new cue list.

    Body:
        {
          "name": "YouTube Intro",
          "description": "30-second series intro",      # optional
          "cues": [
            { "at": "0:00",     "scene": "Daylight" },
            { "at": "0:08",     "chase": "Sunset" },
            { "at": "0:15.500", "scene": "Warm" },
            { "at": "0:22",     "action": "strobe",   "parameters": {"rate": 8} },
            { "at": "0:24",     "action": "strobe",   "parameters": {"rate": "off"} },
            { "at": "0:28",     "action": "fade",     "parameters": {"target": "0", "duration": "2"} },
            { "at": "0:30",     "action": "blackout" }
          ]
        }
    """
    body = request.get_json(silent=True) or {}
    name = _text_field(body, "name")
    description = _text_field(body, "description")
    if not name:
        return jsonify({"success": False, "error": "name is required"}), 400
    if "/" in name:
        return _name_slash_response()

    raw_cues = body.get("cues") or []
    if not isinstance(raw_cues, list) or not raw_cues:
        return jsonify({"success": False, "error": "cues must be a non-empty array"}), 400

    # Normalize + validate
    cues = []
    errors = []
    for i, raw in enumerate(raw_cues):
        norm = _normalize_cue(raw)
        if "error" in norm:
            errors.append({"index": i, "error": norm["error"]})
            continue
        ref_err = _validate_cue_action(norm)
        if ref_err:
            errors.append({"index": i, "error": ref_err})
            continue
        cues.append(norm)

    if errors:
        return jsonify({
            "success": False,
            "error": "One or more cues are invalid",
            "cue_errors": errors,
        }), 400

    cues.sort(key=lambda c: c["at_ms"])
    duration_ms = cues[-1]["at_ms"] if cues else 0

    data = _load_cue_lists()
    if any(cl["name"].lower() == name.lower() for cl in data["cue_lists"]):
        return jsonify({"success": False, "error": f"Cue list '{name}' already exists"}), 409

    offset, offset_err = _parse_audio_offset_ms(body.get("audio_offset_ms"))
    if offset_err:
        return jsonify({"success": False, "error": offset_err}), 400

    cl_id = data["next_id"]
    data["next_id"] = cl_id + 1
    new_cl = {
        "id": cl_id,
        "name": name,
        "description": description,
        "duration_ms": duration_ms,
        "cues": cues,
        "audio_file": _text_field(body, "audio_file") or None,
    }
    if offset:
        new_cl["audio_offset_ms"] = offset
    data["cue_lists"].append(new_cl)
    _save_cue_lists(data)

    return jsonify({"success": True, "cue_list": _serialize_cue_list(new_cl)})


@app.route("/api/cue_lists/<cl_id_or_name>", methods=["PATCH"])
def update_cue_list(cl_id_or_name):
    """Update a cue list — rename, change description, or replace the cues array."""
    body = request.get_json(silent=True) or {}
    data, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    stale = _stale_cues_response(body, cl.get("cues", []), "cue_list", lambda: _serialize_cue_list(cl))
    if stale:
        return stale

    new_name = _text_field(body, "name")          # a non-string answers 400, not 500
    if new_name and new_name.lower() != cl["name"].lower():
        if "/" in new_name:
            return _name_slash_response()
        if any(other["name"].lower() == new_name.lower() for other in data["cue_lists"] if other["id"] != cl["id"]):
            return jsonify({"success": False, "error": f"Cue list '{new_name}' already exists"}), 409
        cl["name"] = new_name

    if "description" in body:
        cl["description"] = _text_field(body, "description")

    if "audio_offset_ms" in body:
        offset, offset_err = _parse_audio_offset_ms(body.get("audio_offset_ms"))
        if offset_err:
            return jsonify({"success": False, "error": offset_err}), 400
        if offset:
            cl["audio_offset_ms"] = offset
        else:
            cl.pop("audio_offset_ms", None)

    dropped_song = None
    if "audio_file" in body:
        new_audio = _text_field(body, "audio_file") or None
        if new_audio != cl.get("audio_file"):
            # A waveform drawn from the old file would now be wrong, and so would its song.
            _waveform_sidecar_path(cl["id"]).unlink(missing_ok=True)
            dropped_song = _drop_stored_audio(cl)
        cl["audio_file"] = new_audio
        if new_audio is None:
            cl.pop("audio_offset_ms", None)     # no song, nothing to start later

    if "cues" in body:
        raw_cues = body["cues"]
        if not isinstance(raw_cues, list) or not raw_cues:
            return jsonify({"success": False, "error": "cues must be a non-empty array"}), 400
        cues = []
        errors = []
        for i, raw in enumerate(raw_cues):
            norm = _normalize_cue(raw)
            if "error" in norm:
                errors.append({"index": i, "error": norm["error"]})
                continue
            ref_err = _validate_cue_action(norm)
            if ref_err:
                errors.append({"index": i, "error": ref_err})
                continue
            cues.append(norm)
        if errors:
            return jsonify({
                "success": False,
                "error": "One or more cues are invalid",
                "cue_errors": errors,
            }), 400
        cues.sort(key=lambda c: c["at_ms"])
        cl["cues"] = cues
        cl["duration_ms"] = cues[-1]["at_ms"] if cues else 0

    _save_cue_lists(data)
    _release_songs([dropped_song], data)
    _cue_list_live_update(cl)
    return jsonify({"success": True, "cue_list": _serialize_cue_list(cl)})


def _merged_scene_xml(scene_xmls: list, name: str) -> str:
    """One scene called *name* from several (one per targeted group)."""
    root = _scene_root_from_xml(scene_xmls[0])
    for xml in scene_xmls[1:]:
        for value in list(_scene_root_from_xml(xml)):
            if str(value.tag).rsplit("}", 1)[-1] != "FixtureVal":
                continue
            for earlier in list(root):
                if earlier.tag == value.tag and earlier.get("ID") == value.get("ID"):
                    root.remove(earlier)
            root.append(value)
    root.set("Type", "Scene")
    root.set("Name", name)
    root.set("Path", "AI Generated")
    return ET.tostring(root, encoding="unicode")


@app.route("/api/cue_lists/<cl_id_or_name>/cues/<int:index>/save_as_scene", methods=["POST"])
def cue_save_as_scene(cl_id_or_name, index):
    """Generate the scene of a generate_scene cue now, save it to the
    workspace and point the cue at it, so the cue needs no AI during a show
    (the pre-show check's fix). Lights nothing."""
    def find():
        data, cl = _find_cue_list(cl_id_or_name)
        if cl is None:
            return None, None, None
        cues = sorted(cl.get("cues", []), key=lambda c: c["at_ms"])
        return data, cl, cues

    def fail(error, status):
        return jsonify({"success": False, "error": error}), status

    _data, cl, cues = find()
    if cl is None:
        return fail(f"Cue list not found: {cl_id_or_name}", 404)
    if not 0 <= index < len(cues) or cues[index].get("action") != "generate_scene":
        return fail("That cue doesn't generate a scene. Run the check again.", 409)
    cue = cues[index]
    params = cue.get("parameters") or {}
    # Without this the offline mock would be saved as if it were the AI's.
    if not any(p.is_available() for p in _ai_chain("scene")):
        return fail("No AI provider is available to generate the scene.", 503)

    made = execute_lighting_action({"action": "generate_scene", "parameters": {**params, "apply": False}},
                                   target_groups=cue.get("groups"))
    xmls = [s["scene_xml"] for s in made.get("scenes") or []] or [made.get("scene_xml")]
    if not made.get("success") or not xmls[0]:
        return fail(made.get("error") or "Scene generation failed", 502)

    # Generating takes a while; the cue list may have been edited meanwhile.
    data, cl, cues = find()
    if cl is None or index >= len(cues) or cues[index] != cue:
        return fail("The cue changed while the scene was being made. Run the check again.", 409)

    base = "AI: " + (" ".join(str(params.get("description") or "").split())[:40] or "scene")
    with _WORKSPACE_LOCK:     # the name too: two of these at once must not pick the same one
        taken = {s["name"] for s in get_workspace_scenes()}
        name = next(n for n in (base if i == 1 else f"{base} {i}" for i in range(1, 1000)) if n not in taken)
        scene_id = get_next_scene_id()
        if not _inject_scene_into_workspace(_merged_scene_xml(xmls, name), scene_id):
            return fail("Failed to save the scene to the workspace", 500)

    # The workspace write waits in the thread pool, and other requests run
    # meanwhile: read the cue lists again, or this save would put an older
    # copy back over whatever they saved.
    data, cl, cues = find()
    if cl is None or index >= len(cues) or cues[index] != cue:
        return fail(f'The cue changed while the scene was being saved. The scene is in the library as "{name}".',
                    409)

    fade = {k: params[k] for k in ("fade_ms", "fade") if k in params}
    cues[index] = {**cue, "action": "activate_scene", "parameters": {"scene": name, **fade}, "groups": None}
    cl["cues"] = cues
    _save_cue_lists(data)
    _cue_list_live_update(cl)
    return jsonify({"success": True, "scene": {"id": scene_id, "name": name},
                    "cue": _serialize_cue(cues[index])})


def _cue_list_live_update(cl: dict) -> None:
    """A saved change reaches a run of this cue list that's going (playing
    or paused) straight away: its cues, and where it ends (a new last fade,
    song or "song starts at"). No stop and restart needed. Plain dict
    assignments, which the runner on the QLC+ loop picks up within a tick."""
    entry = _active_cue_lists.get(cl["id"])
    if entry is None or "clock" not in entry:
        return
    entry["end_ms"] = _cue_list_end_ms(cl)
    entry["cues_update"] = list(cl.get("cues") or [])
    tl = _stack_rt.get("timeline")
    if tl and tl.get("entry") is entry:
        tl["length_ms"] = _cue_list_length_ms(cl)


@app.route("/api/cue_lists/<cl_id_or_name>", methods=["DELETE"])
def delete_cue_list(cl_id_or_name):
    """Remove a cue list. Stops playback first if it's currently running."""
    data, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    _stop_cue_list(cl["id"])
    _waveform_sidecar_path(cl["id"]).unlink(missing_ok=True)
    dropped = _drop_stored_audio(cl)
    data["cue_lists"] = [c for c in data["cue_lists"] if c["id"] != cl["id"]]
    _save_cue_lists(data)
    _release_songs([dropped], data)
    with _rehearsal_marks_lock:
        marks_store = _load_rehearsal_marks()
        if rehearsal_marks.drop_list(marks_store, cl["id"]):
            _save_rehearsal_marks(marks_store)
    return jsonify({"success": True, "deleted": {"id": cl["id"], "name": cl["name"]}})


# ----------------------------------------------------------------------------
# Rehearsal markers: notes dropped at a time during a run (rehearsal_marks.py)
# ----------------------------------------------------------------------------
# Their own file, so saving the cues can never lose them and they can never
# change a cue. Show mode reads them with every cue list poll, so readers
# share the parsed store (_store_view), re-read only when the file changes.

_rehearsal_marks_lock = threading.Lock()


def _read_rehearsal_marks() -> dict:
    path = REHEARSAL_MARKS_FILE
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return rehearsal_marks.empty_store()
    except (json.JSONDecodeError, UnicodeDecodeError):
        _quarantine_corrupt(path)
        return rehearsal_marks.empty_store()
    return rehearsal_marks.coerce_store(raw)


def _rehearsal_marks_view() -> dict:
    """The marker store for READING only: shared between calls, so never
    change it. Edits take _load_rehearsal_marks() under the lock."""
    return _store_view(REHEARSAL_MARKS_FILE, _read_rehearsal_marks)


def _load_rehearsal_marks() -> dict:
    """A private copy of the marker store, for an edit that is then saved."""
    return json.loads(json.dumps(_rehearsal_marks_view()))


def _save_rehearsal_marks(data: dict) -> None:
    REHEARSAL_MARKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(REHEARSAL_MARKS_FILE, json.dumps(data, indent=2))
    _store_view_drop(REHEARSAL_MARKS_FILE)


def _rehearsal_marks_payload(cl_id) -> dict:
    marks = rehearsal_marks.marks_for(_rehearsal_marks_view(), cl_id)
    return {
        "marks": [rehearsal_marks.serialize(m, _format_time_ms) for m in marks],
        "summary": rehearsal_marks.summary(marks),
    }


def _mark_not_found(cl_id_or_name):
    return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404


@app.route("/api/cue_lists/<cl_id_or_name>/marks", methods=["GET"])
def list_rehearsal_marks(cl_id_or_name):
    """Every rehearsal marker on a cue list, in time order."""
    cl = _find_cue_list_ro(cl_id_or_name)
    if cl is None:
        return _mark_not_found(cl_id_or_name)
    return jsonify({"success": True, "cue_list_id": cl["id"], **_rehearsal_marks_payload(cl["id"])})


@app.route("/api/cue_lists/<cl_id_or_name>/marks", methods=["POST"])
def add_rehearsal_mark(cl_id_or_name):
    """Drop a marker. Body: {"at_ms"?: int, "note"?: str}.

    Without at_ms the marker lands at the list's playback position on the
    Pi, so a tap from any device marks the same moment; that needs the list
    to be running."""
    body = request.get_json(silent=True) or {}
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return _mark_not_found(cl_id_or_name)
    at_ms = body.get("at_ms")
    if at_ms is None:
        rt = _cue_list_runtime(_active_cue_lists.get(cl["id"]))
        if not rt["running"]:
            return jsonify({"success": False, "error": "The cue list isn't running; give at_ms"}), 400
        at_ms = rt["elapsed_ms"]
    with _rehearsal_marks_lock:
        store = _load_rehearsal_marks()
        mark, err = rehearsal_marks.add_mark(store, cl["id"], at_ms, body.get("note"), now=time.time())
        if err:
            return jsonify({"success": False, "error": err}), 400
        _save_rehearsal_marks(store)
    return jsonify({"success": True, "mark": rehearsal_marks.serialize(mark, _format_time_ms)}), 201


@app.route("/api/cue_lists/<cl_id_or_name>/marks/<int:mark_id>", methods=["PATCH"])
def update_rehearsal_mark(cl_id_or_name, mark_id):
    """Change a marker. Body: any of {"note": str, "resolved": bool, "at_ms": int}."""
    body = request.get_json(silent=True)
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return _mark_not_found(cl_id_or_name)
    with _rehearsal_marks_lock:
        store = _load_rehearsal_marks()
        mark, err = rehearsal_marks.update_mark(store, cl["id"], mark_id, body if body is not None else {})
        if err == "not found":
            return jsonify({"success": False, "error": f"Marker not found: {mark_id}"}), 404
        if err:
            return jsonify({"success": False, "error": err}), 400
        _save_rehearsal_marks(store)
    return jsonify({"success": True, "mark": rehearsal_marks.serialize(mark, _format_time_ms)})


@app.route("/api/cue_lists/<cl_id_or_name>/marks/<int:mark_id>", methods=["DELETE"])
def delete_rehearsal_mark(cl_id_or_name, mark_id):
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return _mark_not_found(cl_id_or_name)
    with _rehearsal_marks_lock:
        store = _load_rehearsal_marks()
        mark = rehearsal_marks.delete_mark(store, cl["id"], mark_id)
        if mark is None:
            return jsonify({"success": False, "error": f"Marker not found: {mark_id}"}), 404
        _save_rehearsal_marks(store)
    return jsonify({"success": True, "deleted": mark["id"]})


@app.route("/api/cue_lists/<cl_id_or_name>/marks/resolved", methods=["DELETE"])
def clear_resolved_rehearsal_marks(cl_id_or_name):
    """Delete every resolved marker on the list."""
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return _mark_not_found(cl_id_or_name)
    with _rehearsal_marks_lock:
        store = _load_rehearsal_marks()
        gone = rehearsal_marks.clear_resolved(store, cl["id"])
        if gone:
            _save_rehearsal_marks(store)
    return jsonify({"success": True, "deleted": gone})


@app.route("/api/cue_lists/<cl_id_or_name>/stack_cues", methods=["GET"])
def cue_list_stack_cues(cl_id_or_name):
    """A timeline's scene and palette cues as cue stack cues, in time order,
    without making a stack: what "Add its looks" puts in a stack's run order.
    Same rules as to_cue_stack; ``left_out`` lists what a stack can't hold."""
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404

    def scene_fade(ref):
        scene = _find_scene_element(ref)
        return _scene_fade_in_ms(scene) if scene is not None else None

    raw, notes = cue_stack.from_cue_list(cl.get("cues") or [], _format_time_ms, scene_fade)
    return jsonify({"success": True, "cue_list": {"id": cl["id"], "name": cl["name"]},
                    "cues": raw, "left_out": notes})


@app.route("/api/cue_lists/<cl_id_or_name>/to_cue_stack", methods=["POST"])
def cue_list_to_cue_stack(cl_id_or_name):
    """Make a cue stack from a timed cue list: same looks, same order, no
    times. Each scene or palette cue becomes a cue you fire with GO.

    Body (optional): {"name": "Shadow World"}. Defaults to the list's name,
    with a number added if a stack already has it. The cue list is unchanged.
    Returns the new stack and ``left_out``: cues a stack can't hold (chases,
    effects on their own).
    """
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "Body must be a JSON object"}), 400

    def scene_fade(ref):
        scene = _find_scene_element(ref)
        return _scene_fade_in_ms(scene) if scene is not None else None

    raw, notes = cue_stack.from_cue_list(cl.get("cues") or [], _format_time_ms, scene_fade)
    if not raw:
        return jsonify({"success": False, "error": "This cue list has no scene or palette cues to put in a stack",
                        "left_out": notes}), 400
    cues, err = _cue_stack_body_cues({"cues": raw})
    if err:
        return err

    data = _load_cue_stacks()
    taken = {s["name"].lower() for s in data["stacks"]}
    base = str(body.get("name") or cl["name"]).strip()[:76] or cl["name"][:76]
    if "/" in base:
        return _name_slash_response()
    name, n = base, 2
    while name.lower() in taken:
        name, n = f"{base} {n}", n + 1
    stack = {"id": data["next_id"], "name": name,
             "description": f"From the timeline {cl['name']}"[:cue_stack.MAX_DESCRIPTION], "cues": cues}
    data["next_id"] += 1
    data["stacks"].append(stack)
    _save_cue_stacks(data)
    _emit("cue_stack_modified", {"id": stack["id"], "action": "created"})
    return jsonify({"success": True, "cue_stack": _serialize_cue_stack(stack), "left_out": notes})


@app.route("/api/cue_lists/<cl_id_or_name>/go", methods=["POST"])
def go_cue_list(cl_id_or_name):
    """GO — start cue list playback, from the top or from a point.

    Optional ``at_ms`` (or ``at`` like "2:30") in the JSON body or query
    string starts there: the look for that moment is applied first and later
    cues fire on time. If the list is already running, the old run is
    cancelled and a fresh run starts ("press GO twice = restart").
    """
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    if not cl.get("cues"):
        return jsonify({"success": False, "error": "Cue list is empty"}), 400
    at_ms, err = _cue_list_at_ms(request)
    if err:
        return jsonify({"success": False, "error": err}), 400
    # {"if_stopped": true}: a start, never a restart. Show mode sends it: a
    # GO whose answer was lost on the way back looks unanswered there, and the
    # second press would otherwise start a running list (and its song) again
    # from the top.
    body = request.get_json(silent=True) if request.data else None
    if isinstance(body, dict) and body.get("if_stopped") is True:
        running = _cue_list_runtime(_active_cue_lists.get(cl["id"]))
        if running.get("running"):
            return jsonify({"success": False, "already_running": True, "runtime": running,
                            "error": f"{cl['name']} is already running"}), 409
    _go_cue_list(cl, at_ms or 0)
    return jsonify({
        "success": True,
        "at_ms": at_ms or 0,
        # The clock as it stands now: the browser starts the song from it.
        "runtime": _cue_list_runtime(_active_cue_lists.get(cl["id"])),
        "cue_list": {"id": cl["id"], "name": cl["name"]},
        "started_at": time.time(),
        "duration_ms": cl.get("duration_ms", 0),
        "duration": _format_time_ms(cl.get("duration_ms", 0)),
        "cue_count": len(cl["cues"]),
    })


@app.route("/api/cue_lists/<cl_id_or_name>/stop", methods=["POST"])
def stop_cue_list(cl_id_or_name):
    """Stop a running cue list. Fixtures hold whatever state the last fired
    cue left them in — follow with blackout() or activate_scene() if you
    want a deterministic finish."""
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    was_running = _stop_cue_list(cl["id"])
    return jsonify({
        "success": True,
        "cue_list": {"id": cl["id"], "name": cl["name"]},
        "was_running": was_running,
    })


def _cue_list_at_ms(req) -> tuple[float | None, str | None]:
    """A start or seek point from ``at_ms`` / ``at`` in the body or query."""
    body = req.get_json(silent=True) if req.data else None
    body = body if isinstance(body, dict) else {}
    raw = body.get("at_ms", body.get("at", req.args.get("at_ms", req.args.get("at"))))
    if raw in (None, ""):
        return None, None
    ms = _parse_time_ms(raw)
    if ms is None or ms < 0:
        return None, "at_ms must be a time like 150000 or \"2:30\""
    return float(ms), None


def _cue_list_transport_route(cl_id_or_name, op, at_ms=None):
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    runtime = _cue_list_transport(cl["id"], op, at_ms)
    if runtime is None:
        return jsonify({"success": False, "error": f"{cl['name']} isn't running",
                        "runtime": {"running": False}}), 409
    return jsonify({"success": True, "cue_list": {"id": cl["id"], "name": cl["name"]}, "runtime": runtime})


@app.route("/api/cue_lists/<cl_id_or_name>/pause", methods=["POST"])
def pause_cue_list(cl_id_or_name):
    """Pause a running cue list: the look and the elapsed time hold."""
    return _cue_list_transport_route(cl_id_or_name, "pause")


@app.route("/api/cue_lists/<cl_id_or_name>/resume", methods=["POST"])
def resume_cue_list(cl_id_or_name):
    """Resume from the paused time; the current cue's look is re-applied."""
    return _cue_list_transport_route(cl_id_or_name, "resume")


@app.route("/api/cue_lists/<cl_id_or_name>/seek", methods=["POST"])
def seek_cue_list(cl_id_or_name):
    """Jump a running cue list to ``at_ms`` (or ``at``), keeping play/pause."""
    at_ms, err = _cue_list_at_ms(request)
    if err or at_ms is None:
        return jsonify({"success": False, "error": err or "at_ms (or at) is required"}), 400
    return _cue_list_transport_route(cl_id_or_name, "seek", at_ms)


@app.route("/api/cue_lists/<cl_id_or_name>/preview", methods=["POST"])
def preview_cue_list(cl_id_or_name):
    """Preview — apply whatever cue would be active at a given point in
    time, without starting playback or touching any running cue list.

    Body: {"at_ms": 1500}   (also accepts "at" in any _parse_time_ms form)

    Optional "cues": an unsaved cue array (any create/PATCH form) to preview
    against instead of the stored one, so the timeline editor can scrub
    edits before they're saved.

    Powers "click anywhere on the timeline -> preview this instant".
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "Body must be a JSON object"}), 400

    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404

    at_input = body.get("at_ms") if "at_ms" in body else body.get("at")
    at_ms = _parse_time_ms(at_input)
    if at_ms is None:
        return jsonify({"success": False, "error": f"'at_ms' is not parseable: {at_input!r}"}), 400

    cues = cl.get("cues", [])
    if "cues" in body:
        # Unsaved edits: a half-finished cue elsewhere in the list (a chase
        # not picked yet) must not stop scrubbing, so skip cues that don't
        # parse and only check the scene/chase of the one that fires.
        if not isinstance(body["cues"], list):
            return jsonify({"success": False, "error": "cues must be an array"}), 400
        cues, _ = _normalize_cues(body["cues"], check_refs=False)

    # Show the rig what a run would have done by now, like a jump does: stop
    # effects that would have been stopped, then replay from the last base
    # cue with fades snapped. Applying only the latest cue left an effect
    # started earlier running over the look (a stop just before a palette
    # never fired).
    ordered = sorted(cues, key=lambda c: c["at_ms"])
    replay = [ordered[i] for i in cue_transport.replay_indexes(ordered, at_ms)]
    if "cues" in body:
        for cue in replay:
            ref_err = _validate_cue_action(cue)
            if ref_err:
                return jsonify({"success": False, "error": ref_err, "at_ms": cue["at_ms"]}), 400
    _fx_reconcile(cue_transport.effects_at(ordered, at_ms))
    cue = _cue_active_at(cues, at_ms)
    if cue is None:
        return jsonify({"success": True, "at_ms": at_ms, "applied": None})

    try:
        for step in replay:
            execute_lighting_action(
                {"action": step["action"], "parameters": _preview_params(step)},
                target_groups=step.get("groups"),
            )
    except Exception as e:
        log.warning("cue_preview_failed", cue_list_id=cl["id"], action=cue["action"], error=str(e))
        return jsonify({"success": False, "error": f"Failed to apply cue: {e}"}), 500

    return jsonify({"success": True, "at_ms": at_ms, "applied": _serialize_cue(cue)})


def _preview_params(cue: dict) -> dict:
    """A cue's parameters for a preview: scene and palette fades snap, so the
    rig shows that moment straight away."""
    params = dict(cue.get("parameters") or {})
    if cue["action"] in ("apply_palette", "activate_scene"):
        params.pop("fade", None)
        params["fade_ms"] = 0
    return params


# ----------------------------------------------------------------------------
# Virtual rig preview — what cues would do, without writing to QLC+
# ----------------------------------------------------------------------------
#
# POST /api/preview/frames plays cues on a simulated universe (preview_sim)
# and returns each fixture's colour, level and strobe rate over time, for the
# preview drawer's 2D plan and 3D view. Nothing here writes to QLC+, starts a
# chase or effect, or emits an event: each cue is resolved into the channel
# writes the live action would make, using the same helpers the live actions
# use (_color_updates, _cct_updates, _strobe_updates, _brightness_updates,
# scene_to_channel_values, palettes, _fx_plan + effects.py), and the timing follows
# the cue list runner (cues in time order, scene/palette fades like
# _look_fade, chase steps like the mock chase runner).

PREVIEW_MAX_FRAMES = 3000                 # per request; the step grows to fit
PREVIEW_MAX_SPAN_MS = 2 * 60 * 60 * 1000  # two hours
PREVIEW_DEFAULT_STEP_MS = 100
PREVIEW_DEFAULT_TAIL_MS = 5000            # shown after the last cue
PREVIEW_DEFAULT_HEIGHT_M = 3.0            # fixtures hang this high in 3D unless set
PREVIEW_UNSIMULATED = {
    "audio_react": "follows the live microphone, so the preview can't show it",
    "audio_react_stop": "stops audio react, which the preview doesn't show",
    "generate_scene": "makes a new scene with the AI when it fires, so there's nothing to show yet",
    "apply_template": "builds its scene when it fires, so there's nothing to show yet",
}
PREVIEW_VIBRATE_NOTE = "; on the rig each hit flashes and vibrates as it fades"
# Frames simulated between pauses for the rest of the server: about 10 ms
# of work on x86, a few times that on a Pi.
PREVIEW_PAUSE_EVERY = 25
PREVIEW_COLOUR_MEMO_MAX = 512             # colours kept per fixture, per request


def _strobe_hz(dmx) -> float:
    """Strobe rate a strobe channel level means: the inverse of
    _strobe_dmx_value (0–9 rest, 10–255 → 0–20 Hz)."""
    try:
        v = int(dmx)
    except (TypeError, ValueError):
        return 0.0
    if v < _STROBE_DMX_REST_FLOOR:
        return 0.0
    span = _STROBE_DMX_MAX - _STROBE_DMX_REST_FLOOR
    return max(0.0, (v - _STROBE_DMX_REST_FLOOR) / span * _STROBE_MAX_HZ)


def _preview_chase_steps(chase) -> tuple[list, str]:
    """A chase's steps as preview_sim wants them, timed like the mock runner
    (a step's own fade/hold, else the chase's, else 500 ms / 2 s)."""
    info = _describe_chase_full(chase)
    speed = info.get("speed") or {}
    steps = []
    for step in info["steps"]:
        scene = _find_scene_element(step.get("scene_id")) if step.get("scene_id") is not None else None
        pairs = scene_to_channel_values(scene) if scene is not None else []
        hold = step["hold_ms"] if step["hold_ms"] >= 0 else (speed.get("hold_ms") or 2000)
        fade = step["fade_in_ms"] if step["fade_in_ms"] >= 0 else (speed.get("fade_in_ms") or 500)
        steps.append({"pairs": pairs, "fade_ms": fade, "hold_ms": hold})
    return steps, info.get("run_order", "Loop")


def _preview_resolver(fixtures: list):
    """resolve(cue, levels) -> ops for preview_sim, caching workspace lookups
    for the request. Mirrors execute_lighting_action's dispatch."""
    by_id = {str(f["id"]): f for f in fixtures}
    cache: dict = {}

    def targets(groups):
        ids = _group_fixture_ids(groups)
        return list(fixtures) if ids is None else [by_id[i] for i in sorted(ids) if i in by_id]

    def cached(key, fn):
        if key not in cache:
            cache[key] = fn()
        return cache[key]

    def fade_param(params):
        fade = params.get("fade_ms", params.get("fade"))
        return _parse_time_ms(fade) if fade not in (None, "") else None

    def resolve(cue, levels):
        action = cue["action"]
        params = cue.get("parameters") or {}
        groups = cue.get("groups")
        if action == "activate_scene":
            ref = params.get("scene") or params.get("name") or params.get("id")
            scene = cached(("scene", str(ref)), lambda: _find_scene_element(ref))
            if scene is None:
                return [("note", f"scene not found: {ref}")]
            pairs = cached(("scene_pairs", str(ref)), lambda: scene_to_channel_values(scene))
            fade = fade_param(params)
            return [("look", pairs, _scene_fade_in_ms(scene) if fade is None else fade)]
        if action == "apply_palette":
            ref = params.get("palette") or params.get("name") or params.get("id")
            palette = palettes.find(cached("palettes", lambda: _load_palettes()["palettes"]), ref)
            if palette is None:
                return [("note", f"palette not found: {ref}")]
            pairs = sorted((int(ch), int(v)) for ch, v in palette["values"].items())
            return [("look", pairs, fade_param(params) or 0)]
        if action == "adjust_color":
            _, updates = _color_updates(params.get("color", "white"), params.get("intensity", "200"),
                                        targets(groups), levels)
            return [("set", updates)]
        if action == "adjust_brightness":
            return [("set", _brightness_updates(params.get("value", "+50"), targets(groups), levels))]
        if action == "color_temperature":
            try:
                k = max(1800.0, min(10000.0, float(params.get("kelvin") or params.get("k"))))
            except (TypeError, ValueError):
                return [("note", "colour temperature needs a kelvin value")]
            updates, _, _ = _cct_updates(k, params.get("intensity"), targets(groups))
            return [("set", updates)]
        if action == "palette":
            assignments = params.get("assignments")
            if not isinstance(assignments, dict) or not assignments:
                return [("note", "palette needs assignments")]
            ops = []
            for group, raw in assignments.items():
                routing = _normalize_palette_value(raw)
                if "error" in routing:
                    ops.append(("note", f"{group}: {routing['error']}"))
                elif "kelvin" in routing:
                    k = max(1800.0, min(10000.0, routing["kelvin"]))
                    ops.append(("set", _cct_updates(k, routing.get("intensity"), targets([group]))[0]))
                else:
                    ops.append(("set", _color_updates(routing["color"], routing.get("intensity"),
                                                      targets([group]), levels)[1]))
            return ops
        if action == "strobe":
            if params.get("rate") is None:
                return [("note", "strobe needs a rate")]
            dmx, updates, per_fixture = _strobe_updates(params["rate"], params.get("intensity"), targets(groups))
            ops = [("set", updates)]
            flash = [f["id"] for f in per_fixture if f["status"] == "flash"]
            if dmx == 0:
                ops.append(("flash_stop",))
            elif flash:
                ids = {str(i) for i in flash}
                if params.get("intensity") is not None:
                    flashing = [f for f in targets(groups) if str(f["id"]) in ids]
                    ops.append(("set", sorted(_strobe_flash_levels(flashing, {}, params["intensity"]).items())))
                ops.append(("flash", sorted(ids), _strobe_flash_hz(params["rate"])))
            if not updates and not flash:
                ops.append(("note", "none of these fixtures has a strobe, dimmer or colour channel"))
            return ops
        if action == "fade":
            try:
                seconds = min(FADE_MAX_S, max(0.0, float(params.get("duration", "3"))))
            except (TypeError, ValueError):
                seconds = 3.0
            if seconds != seconds:
                seconds = 3.0
            target = _parse_level(params.get("target", "0"), default=0)
            chans = [(_absolute_channel(f, off), target)
                     for f in targets(groups) for off in _fixture_roles(f).get("brightness", [])]
            return [("fade", chans, seconds * 1000)]
        if action == "blackout":
            pairs = [(_absolute_channel(f, off), 0)
                     for f in targets(groups or None) for off in range(int(f.get("channels", 0)))]
            return [("blackout", pairs, not groups)]
        if action in ("start_chase", "stop_chase"):
            ref = params.get("chase") or params.get("name") or params.get("id")
            chase = cached(("chase", str(ref)), lambda: _find_function_element(ref, function_type="Chaser"))
            if chase is None:
                return [("note", f"chase not found: {ref}")]
            key = str(chase.get("ID"))
            if action == "stop_chase":
                return [("chase_stop", key)]
            steps, run_order = cached(("chase_steps", key), lambda: _preview_chase_steps(chase))
            seed = int(key) if key.isdigit() else 0
            order = _chase_index_sequence(len(steps), run_order, rng=random.Random(seed))
            return [("chase", key, steps, order)]
        if action == "start_effect":
            ref = params.get("effect") or params.get("name") or params.get("id")
            effect = effects.find(cached("effects", lambda: _load_effects()["effects"]), ref)
            if effect is None:
                return [("note", f"effect not found: {ref}")]
            plan, _ = cached(("fx_plan", effect["id"]), lambda: _fx_plan(effect))
            if not plan:
                return [("note", f"none of {effect['name']}'s fixtures can show it")]
            fade = params.get("fade_ms", params.get("fade"))
            fade_ms = (_parse_time_ms(fade) or 0) if fade not in (None, "") else effect.get("fade_in_ms") or 0
            return [("effect", effect, plan, fade_ms)]
        if action == "stop_effect":
            ref = params.get("effect") or params.get("name") or params.get("id")
            fade = params.get("fade_ms", params.get("fade"))
            fade_ms = (_parse_time_ms(fade) or 0) if fade not in (None, "") else None   # None: each effect's own
            if ref in (None, "", "all"):
                return [("effect_stop", None, fade_ms)]
            effect = effects.find(cached("effects", lambda: _load_effects()["effects"]), ref)
            if effect is None:
                return [("note", f"effect not found: {ref}")]
            return [("effect_stop", effect["id"], effect.get("fade_out_ms") or 0 if fade_ms is None else fade_ms)]
        if action == "audio_react" and params.get("decay_style") == "vibrate":
            return [("note", PREVIEW_UNSIMULATED["audio_react"] + PREVIEW_VIBRATE_NOTE)]
        if action in PREVIEW_UNSIMULATED:
            return [("note", PREVIEW_UNSIMULATED[action])]
        return [("note", f"unknown action {action!r}")]

    return resolve


def _preview_fixture_layout(fixtures: list, layout: dict) -> tuple[dict, list]:
    """Room size and each fixture's spot for the drawer. Fixtures not on the
    plan line up along the back wall and say so (placed: False)."""
    room = layout.get("room") or {}

    def dim(v, fallback):
        try:
            n = float(v)
        except (TypeError, ValueError):
            return fallback
        return min(200.0, n) if n > 0 else fallback

    width, depth = dim(room.get("width"), 10.0), dim(room.get("height"), 6.0)
    positions = layout.get("positions") or {}
    labels = stage_names.clean_labels(layout.get("labels"))
    unplaced = [f for f in fixtures if str(f["id"]) not in positions]
    out = []
    for f in fixtures:
        pos = positions.get(str(f["id"]))
        entry = {"id": f["id"], "name": f.get("name") or f"Fixture {f['id']}",
                 "stage_label": labels.get(str(f["id"]), "")}
        if isinstance(pos, dict) and isinstance(pos.get("x"), (int, float)) and isinstance(pos.get("y"), (int, float)):
            entry.update(x=float(pos["x"]), y=float(pos["y"]), placed=True)
            if isinstance(pos.get("rotation"), (int, float)):
                entry["rotation"] = pos["rotation"]
        else:
            i = unplaced.index(f)
            entry.update(x=width * (i + 1) / (len(unplaced) + 1), y=min(0.5, depth / 4), placed=False)
        height = pos.get("z") if isinstance(pos, dict) else None
        entry["z"] = float(height) if isinstance(height, (int, float)) and height > 0 else PREVIEW_DEFAULT_HEIGHT_M
        out.append(entry)
    return {"width": width, "height": depth}, out


def _preview_time(body, key, default):
    if body.get(key) in (None, ""):
        return default, None
    ms = _parse_time_ms(body[key])
    if ms is None:
        return None, f"{key} must be a time like 1500 or \"0:30\""
    return float(ms), None


def _preview_live_levels() -> tuple[dict | None, str | None]:
    """The rig's current levels, to start a preview from: (levels, None), or
    (None, why) when they can't be read. Read-only (getChannelsValues). An
    empty read means the read failed, not that the rig is dark, as for the
    boot restore. Effects and chases running on the rig are caught as they
    are at this moment; the preview doesn't carry them on."""
    if _qlc_consecutive_timeouts >= 2:
        # QLC+ isn't answering: don't make every edit wait out the read's timeout.
        return None, "QLC+ isn't answering, so the preview starts from dark"
    try:
        values = get_current_channel_values()
    except Exception as e:      # noqa: BLE001 - any failure means: start dark
        return None, f"Couldn't read the rig ({e}), so the preview starts from dark"
    if not values:
        return None, "Couldn't read the rig's levels, so the preview starts from dark"
    return {int(ch): max(0, min(255, int(v))) for ch, v in values.items()}, None


PREVIEW_MAX_TEMPO_SECTIONS = 64


def _parse_tempo_map(raw) -> tuple[list | None, str | None]:
    """[{"at_ms", "bpm"}] → ([(at_ms, bpm)] in time order, None), or
    (None, error). None or [] is no map."""
    if raw in (None, []):
        return None, None
    if not isinstance(raw, list):
        return None, "tempo_map must be an array of {at_ms, bpm}"
    if len(raw) > PREVIEW_MAX_TEMPO_SECTIONS:
        return None, f"tempo_map holds at most {PREVIEW_MAX_TEMPO_SECTIONS} sections"
    out = []
    for item in raw:
        try:
            at, bpm = float(item["at_ms"]), float(item["bpm"])
        except (TypeError, KeyError, ValueError):
            return None, "tempo_map entries need at_ms and bpm numbers"
        if not (math.isfinite(at) and at >= 0):
            return None, "tempo_map at_ms must be 0 or more"
        if not (effects.MIN_BPM <= bpm <= effects.MAX_BPM):
            return None, f"tempo_map bpm must be {effects.MIN_BPM:g}-{effects.MAX_BPM:g}"
        out.append((at, bpm))
    return sorted(out), None


PREVIEW_MAX_BEATS = 20000   # ~110 minutes at 180 BPM


def _parse_beat_map(raw) -> tuple[dict | None, str | None]:
    """{"beats": [ms], "downbeats": [ms]} → (the same, sorted, None), or
    (None, error). None, {} or fewer than two beats is no map."""
    if raw in (None, {}):
        return None, None
    if not isinstance(raw, dict):
        return None, "beat_map must be an object with beats (and downbeats) in ms"
    out = {}
    for key in ("beats", "downbeats"):
        vals = raw.get(key) or []
        if not isinstance(vals, list):
            return None, f"beat_map.{key} must be an array of ms"
        if len(vals) > PREVIEW_MAX_BEATS:
            return None, f"beat_map.{key} holds at most {PREVIEW_MAX_BEATS} beats"
        try:
            if any(isinstance(v, bool) for v in vals):
                raise ValueError
            nums = [float(v) for v in vals]
        except (TypeError, ValueError):
            return None, f"beat_map.{key} must be numbers (ms)"
        if not all(math.isfinite(v) and v >= 0 for v in nums):
            return None, f"beat_map.{key} must be 0 or more"
        out[key] = sorted(nums)
    if len(out["beats"]) < 2:
        return None, None
    return out, None


@app.route("/api/preview/frames", methods=["POST"])
def preview_frames():
    """Simulate cues on a virtual rig. Read-only: never writes to QLC+.

    Body:
        {"cues": [...],             # any cue form; unsaved cues are fine
         "cue_list": 3,             # or a stored cue list (id or name);
                                    # with "cues" too, the cues win
         "start_ms": 0, "end_ms": 60000,   # default: 0 to the last cue + 5 s
         "step_ms": 100,            # sample spacing; grows to fit 3000 frames
         "bpm": 124,                # optional tempo for tap/audio-speed effects
         "tempo_map": [{"at_ms": 0, "bpm": 132}, {"at_ms": 208500, "bpm": 111}],
                                    # optional, wins over bpm: the song's tempo
                                    # by section (from Suggest cues' analysis)
         "beat_map": {"beats": [312, 790, ...], "downbeats": [312, ...]},
                                    # optional, wins over both: the tracked
                                    # beats (ms); tap/audio-speed effects count
                                    # beats from the one they start on
         "initial": "live"}         # optional: start from the rig's current
                                    # levels instead of dark ("dark", default)

    Or a cue stack, GOne by hand in the drawer without going live:
        {"stack": {"cues": [...]},  # the stack's cues (unsaved edits fine)
         "cue_stack": 2,            # or a stored stack (id or name)
         "gos": [{"at_ms": 0, "cue": "a1b2c3d4"}, ...]}   # GO / Back / jump:
                                    # the cue (id or number) each press went to
    Stack cues play as the live runner plays them (delay, fade and fade-out
    times, follows, effect starts and stops); ``stack`` in the reply lists
    them (id, number_text, label) and each event has ``cue`` (an index into
    it), ``via`` ("go" or "follow") and ``moved`` (false when a cue had no
    look, so the GO did nothing, as live).

    Returns ``fixtures`` (id, name, x, y, z, placed, rotation) and ``room``
    for drawing, then ``frames``: one entry per sample, each a list with one
    ``[r, g, b, level, strobe_hz]`` per fixture in ``fixtures`` order, or
    null when it's the same as the frame before. ``events`` lists the cues
    that fired (index into the cues sent, time, notes about anything that
    couldn't be shown). ``cuts`` are the times something changed at once (a
    cue fired or a chase stepped): the browser doesn't blend samples across
    them. The simulation starts from a dark rig at 0, or with ``initial:
    "live"`` from the levels the rig shows now: read once from QLC+, never
    written. ``initial`` in the reply says which it used; when the read
    fails it falls back to dark and ``initial_note`` says why.
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "Body must be a JSON object"}), 400

    if "stack" in body or "cue_stack" in body:
        return _preview_stack_frames(body)
    cue_list = None
    if body.get("cue_list") not in (None, ""):
        _, cue_list = _find_cue_list(body["cue_list"])
        if cue_list is None:
            return jsonify({"success": False, "error": f"Cue list not found: {body['cue_list']}"}), 404
    cue_errors = []
    if "cues" in body:
        if not isinstance(body["cues"], list):
            return jsonify({"success": False, "error": "cues must be an array"}), 400
        cues, cue_errors = _normalize_cues(body["cues"], check_refs=False) if body["cues"] else ([], [])
    elif cue_list is not None:
        cues = list(cue_list.get("cues", []))
    else:
        return jsonify({"success": False, "error": "Send cues or a cue_list"}), 400

    last = max((c["at_ms"] for c in cues), default=0)
    default_end = max(last + PREVIEW_DEFAULT_TAIL_MS, (cue_list or {}).get("duration_ms") or 0, 1000)
    return _preview_run(body, cues, cue_errors, default_end)


def _preview_run(body: dict, cues: list, cue_errors: list, default_end: float, stack=None):
    """Simulate *cues* (and a resolved cue *stack*, when given) for
    /api/preview/frames and build its reply."""
    start_ms, err = _preview_time(body, "start_ms", 0.0)
    end_ms, err2 = _preview_time(body, "end_ms", float(default_end))
    step_ms, err3 = _preview_time(body, "step_ms", float(PREVIEW_DEFAULT_STEP_MS))
    if err or err2 or err3:
        return jsonify({"success": False, "error": err or err2 or err3}), 400
    if end_ms < start_ms:
        return jsonify({"success": False, "error": "end_ms is before start_ms"}), 400
    if end_ms - start_ms > PREVIEW_MAX_SPAN_MS:
        return jsonify({"success": False, "error": "Preview at most two hours at a time"}), 400
    step_ms = max(preview_sim.MIN_STEP_MS, step_ms, (end_ms - start_ms) / (PREVIEW_MAX_FRAMES - 1))
    step_ms = math.ceil(step_ms)

    bpm = None
    if body.get("bpm") not in (None, ""):
        try:
            bpm = float(body["bpm"])
        except (TypeError, ValueError):
            bpm = None
        if bpm is None or not (effects.MIN_BPM <= bpm <= effects.MAX_BPM):
            return jsonify({"success": False,
                            "error": f"bpm must be {effects.MIN_BPM:g}-{effects.MAX_BPM:g}"}), 400

    tempo_map, err = _parse_tempo_map(body.get("tempo_map"))
    if err:
        return jsonify({"success": False, "error": err}), 400
    beat_map, err = _parse_beat_map(body.get("beat_map"))
    if err:
        return jsonify({"success": False, "error": err}), 400

    initial_req = body.get("initial") or "dark"
    if initial_req not in ("dark", "live"):
        return jsonify({"success": False, "error": 'initial must be "dark" or "live"'}), 400

    try:
        # Left to right on the Stage plan, so the drawer lists them that way too.
        fixtures = stage_names.stage_ordered(get_workspace_fixtures(), _load_stage_layout())
    except Exception as e:
        return jsonify({"success": False, "error": f"Could not read the fixtures: {e}"}), 500
    initial, initial_note, levels = "dark", None, None
    if initial_req == "live":
        levels, initial_note = _preview_live_levels()
        if levels is not None:
            initial = "live"
    info = {str(f["id"]): _fixture_channels_info(f) for f in fixtures}
    strobe_ch = []
    for f in fixtures:
        off = _fixture_roles(f).get("strobe")
        strobe_ch.append(_absolute_channel(f, off) if isinstance(off, int) else None)
    stage_layout = _load_stage_layout()
    room, placed = _preview_fixture_layout(fixtures, stage_layout)

    resolve = _preview_resolver(fixtures)
    sim = preview_sim.Sim(resolve, initial=levels, bpm=bpm, tempo_map=tempo_map, beat_map=beat_map)
    stack_cues = [_preview_stack_cue(c, resolve) for c in stack] if stack is not None else None
    if stack_cues is not None:
        sim.set_stack(stack_cues)
    frames = []
    fixture_colours = _preview_fixture_colors(fixtures, info)
    for _t, out in sim.run(cues, start_ms=start_ms, end_ms=end_ms, step_ms=step_ms):
        if len(frames) % PREVIEW_PAUSE_EVERY == PREVIEW_PAUSE_EVERY - 1:
            _cooperative_pause()   # up to 3000 frames: let cues, MIDI and SSE through
        colours = fixture_colours(out)
        hz = [sim.flash.get(str(f["id"]), _strobe_hz(out.get(ch, 0)) if ch else 0.0)
              for f, ch in zip(fixtures, strobe_ch, strict=True)]
        frames.append(preview_sim.fixture_frame(colours, hz))

    return jsonify({
        "success": True,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "step_ms": step_ms,
        "bpm": bpm,
        "room": room,
        "stage_edge": _normalize_stage_edge(stage_layout.get("stage_edge")),
        "background": _stage_background_version(),
        "fixtures": placed,
        "frames": preview_sim.compress(frames),
        "events": [{**e, "at": _format_time_ms(e["at_ms"])} for e in sim.events],
        "cuts": [t for t in sim.cuts if start_ms <= t <= end_ms],
        "cue_errors": cue_errors,
        "initial": initial,
        "initial_note": initial_note,
        # "colors": each cue's look per fixture, for the Jump to… swatch picker.
        **({"stack": [{"id": c["id"], "number_text": cue_stack.format_cue_number(c["number"]),
                       "label": c.get("label") or "",
                       "colors": _look_colors(r["pairs"], fixtures)}
                      for c, r in zip(stack, stack_cues, strict=True)]} if stack is not None else {}),
    })


_INT_ONLY = frozenset({int})


def _preview_fixture_colors(fixtures: list, info: dict):
    """colours(values) -> what _live_fixture_colors(fixtures, values, ...)
    returns, for the preview, which asks once per frame (up to 3000) with
    the same fixtures. Each fixture's channels are worked out once, and its
    colour is kept by its channel values, which repeat from frame to frame
    (a held look, a fade on another fixture). *info* is each fixture's
    _fixture_channels_info by str(id). The simulator keys values by int
    channel; other keys are read as _live_fixture_colors reads them. The
    dicts returned are shared between frames: read them, don't change them."""
    plans = []
    for fixture in fixtures:
        base = int(fixture.get("universe", 0)) * 512 + int(fixture.get("address", 0))
        chans = []
        for ci in info[str(fixture["id"])]:
            offset = int(ci.get("offset", 0))
            chans.append((base + offset + 1, offset, ci.get("role")))
        plans.append((fixture, chans, {}))

    def colours(values: dict) -> list:
        if _INT_ONLY.issuperset(map(type, values)):
            get = values.get
        else:                    # read as _live_fixture_colors does
            lookup = {str(k): v for k, v in values.items()}
            get = lambda ch, default: lookup.get(str(ch), default)    # noqa: E731
        out = []
        for fixture, chans, memo in plans:
            key = []
            for ch, _offset, _role in chans:
                try:
                    key.append(int(get(ch, 0)))
                except (TypeError, ValueError):
                    key.append(0)
            key = tuple(key)
            entry = memo.get(key)
            if entry is None:
                rgb = _fixture_values_to_rgb([{"offset": offset, "role": role, "value": value}
                                              for (_ch, offset, role), value in zip(chans, key, strict=True)])
                entry = {"id": fixture.get("id"), "name": fixture.get("name", ""),
                         "rgb": list(rgb) if rgb else None, "level": max((0, *key))}
                if len(memo) >= PREVIEW_COLOUR_MEMO_MAX:   # always changing (an effect): keep memory flat
                    memo.clear()
                memo[key] = entry
            out.append(entry)
        return out

    return colours


def _preview_stack_cue(cue: dict, resolve) -> dict:
    """A cue stack cue resolved for preview_sim.Sim.set_stack: its look's
    levels now (as _cue_stack_go reads them at GO) and its effect triggers as
    ops, stops first, as _cue_stack_effects runs them."""
    try:
        pairs = _cue_look_values(cue)
    except Exception as e:      # noqa: BLE001 - one bad look must not stop the preview
        pairs, note = {}, f"could not read the look: {e}"
    else:
        number = cue_stack.format_cue_number(cue["number"])
        if pairs:
            note = None
        elif cue_stack.timeline_ref(cue) is not None:
            note = f"Cue {number} runs a timeline ({_cue_look_label(cue)}); the preview doesn't play it"
        else:
            note = f"Cue {number} has no look: {_cue_look_label(cue)}"
    fx = []
    stop = cue.get("effects_stop")
    for ref in (["all"] if stop == "all" else stop or []):
        fx += resolve({"action": "stop_effect", "parameters": {"effect": ref}}, {})
    for ref in cue.get("effects_start") or []:
        fx += resolve({"action": "start_effect", "parameters": {"effect": ref}}, {})
    return {"id": cue["id"], "pairs": pairs, "note": note, "fx_ops": fx,
            "fade_ms": cue.get("fade_ms") or 0, "fade_out_ms": cue.get("fade_out_ms"),
            "delay_ms": cue.get("delay_ms") or 0, "follow_ms": cue.get("follow_ms")}


def _preview_stack_frames(body: dict):
    """/api/preview/frames for a cue stack: see preview_frames."""
    if "cues" in body:
        return jsonify({"success": False, "error": "Send cues or a cue stack, not both"}), 400
    raw = None
    if isinstance(body.get("stack"), dict):
        raw = body["stack"].get("cues")
    elif body.get("cue_stack") not in (None, ""):
        _, stored = _find_cue_stack(body["cue_stack"])
        if stored is None:
            return jsonify({"success": False, "error": f"Cue stack not found: {body['cue_stack']}"}), 404
        raw = stored.get("cues", [])
    else:
        return jsonify({"success": False, "error": "stack must be an object with cues"}), 400
    stack, cue_errors = cue_stack.normalize_cues(raw if raw is not None else [], _parse_time_ms)
    if not isinstance(raw, list):
        return jsonify({"success": False, "error": "stack cues must be an array"}), 400
    gos = body.get("gos") or []
    if not isinstance(gos, list):
        return jsonify({"success": False, "error": "gos must be an array"}), 400
    cues, last = [], 0.0
    for i, go in enumerate(gos[:5000]):
        if not isinstance(go, dict):
            cue_errors.append({"index": i, "error": "each GO must be an object", "go": True})
            continue
        at = _parse_time_ms(go.get("at_ms", go.get("at")))
        index = cue_stack.find_cue_index(stack, go.get("cue"))
        if at is None or at < 0:
            cue_errors.append({"index": i, "error": "at_ms must be a time", "go": True})
        elif index is None:
            cue_errors.append({"index": i, "error": f"no cue {go.get('cue')} in the stack", "go": True})
        else:
            cues.append({"at_ms": float(at), "stack_go": index})
            last = max(last, float(at))
    # Long enough for the last GO's cue and its follows to play out.
    chain = sum((c.get("delay_ms") or 0) + max(c.get("fade_ms") or 0, c.get("fade_out_ms") or 0)
                + (c.get("follow_ms") or 0) for c in stack)
    default_end = last + min(chain, 10 * 60 * 1000) + PREVIEW_DEFAULT_TAIL_MS
    return _preview_run(body, cues, cue_errors, default_end, stack=stack)


@app.route("/api/cue_lists/<cl_id_or_name>/waveform", methods=["GET"])
def cue_list_waveform(cl_id_or_name):
    """Return fixed-resolution amplitude peaks for a cue list's associated
    audio file, for the frontend to render as a static timeline overlay.

    No audio playback — display data only. Returns an empty peaks array
    (200) when there's no associated audio, rather than an error, since
    "no audio yet" is a normal state for a cue list.
    """
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404

    got = _read_waveform_sidecar(cl["id"])
    meta = _waveform_meta(cl["id"], *got) if got is not None else None
    if meta is not None:
        extra = {"success": True, "duration_ms": cl.get("duration_ms", 0),
                 "audio_version": _audio_version(cl), "audio_offset_ms": _cue_list_audio_offset(cl)}
        raw = got[0]
        if meta["canonical"]:
            # The file is exactly what the server would send for its peaks:
            # add the other fields to it rather than parse and re-encode
            # tens of thousands of buckets (most of a second on a Pi 3).
            return app.response_class(raw[:-1] + b", " + json.dumps(extra)[1:].encode(),
                                      mimetype="application/json")
        clean, _ = _validate_waveform(json.loads(raw))
        return jsonify({**extra, **clean})

    audio_path = _audio_file_path(cl)
    if audio_path is None or not audio_path.exists():
        return jsonify({
            "success": True,
            "audio_file": cl.get("audio_file"),
            "resolution_ms": 50,
            "peaks": [],
        })

    try:
        peaks = _wav_peaks(audio_path, resolution_ms=50)
    except (wave.Error, EOFError, OSError) as e:
        log.warning("cue_waveform_decode_failed", cue_list_id=cl["id"], audio_file=cl.get("audio_file"), error=str(e))
        return jsonify({
            "success": True,
            "audio_file": cl.get("audio_file"),
            "resolution_ms": 50,
            "peaks": [],
        })

    return jsonify({
        "success": True,
        "audio_file": cl.get("audio_file"),
        "resolution_ms": 50,
        "duration_ms": cl.get("duration_ms", 0),
        "peaks": peaks,
        "audio_version": _audio_version(cl),
        "audio_offset_ms": _cue_list_audio_offset(cl),
    })


# Songs stored on the Pi. The timeline uploads the song it decoded so the
# virtual rig drawer can play it along on any device, after a reload too.
# Playback only ever happens in a browser: the Pi stores and serves the
# file, never plays it, and the live cue list runner doesn't touch audio.
CUE_AUDIO_MAX_BYTES = int(float(os.environ.get("CUE_AUDIO_MAX_MB", "100")) * 1024 * 1024)
CUE_AUDIO_MIN_FREE_BYTES = 256 * 1024 * 1024    # keep this much of the SD card free


def _sniff_audio(head: bytes) -> str | None:
    """The audio format from a file's first bytes, as an extension, or None.

    The stored file's extension (and so the type it's served as) comes from
    here, never from the uploaded name."""
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"OggS":
        return "ogg"
    if head[4:8] == b"ftyp":
        return "m4a"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if head[:3] == b"ID3":
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        # MPEG audio frame sync: layer bits 00 mean ADTS AAC, else MP3.
        return "aac" if (head[1] & 0x06) == 0 else "mp3"
    return None


def _stored_audio_path(cl: dict) -> Path | None:
    """The stored song this cue list uses, if it is on disk. Several
    timelines may share one file (song_library: songs are stored once, by
    their content)."""
    name = cl.get("audio_stored")
    if not song_library.is_stored_name(name):
        return None
    path = CUE_AUDIO_DIR / name
    return path if path.is_file() else None


def _drop_stored_audio(cl: dict) -> str | None:
    """Let go of the cue list's stored song (the waveform and file name are
    separate). Returns the file's name: after saving the cue lists, pass it
    to _release_songs, which deletes it only when nothing else uses it."""
    return cl.pop("audio_stored", None)


# Stored names being written or picked right now, with how many requests
# hold each: a delete or prune running beside them must not take a file
# whose timeline hasn't been saved yet. A name is free once its last holder
# lets go (_hold_song / _unhold_song).
_songs_in_flight: collections.Counter = collections.Counter()


def _hold_song(name: str | None) -> None:
    if name:
        _songs_in_flight[name] += 1


def _unhold_song(name: str | None) -> None:
    if name and _songs_in_flight.get(name, 0) > 0:
        _songs_in_flight[name] -= 1
        if _songs_in_flight[name] <= 0:
            del _songs_in_flight[name]
_song_meta_lock = threading.Lock()


def _song_meta_path() -> Path:
    return CUE_AUDIO_DIR / "library.json"


def _song_meta_load() -> dict:
    """{stored file: {"title", "duration_ms", "keep", "added"}}: what the
    library remembers of a song beyond its file (a kept song has no timeline
    left to name it)."""
    try:
        data = json.loads(_song_meta_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if song_library.is_stored_name(k) and isinstance(v, dict)}


def _song_meta_change(file: str | None = None, drop=(), **fields) -> None:
    """Update one song's entry (fields set to None are removed) and drop
    the entries of *drop*."""
    with _song_meta_lock:
        meta = _song_meta_load()
        if file:
            entry = meta.setdefault(file, {"added": int(time.time())})
            for k, v in fields.items():
                if v is None:
                    entry.pop(k, None)
                else:
                    entry[k] = v
        for name in drop:
            meta.pop(name, None)
        CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(_song_meta_path(), json.dumps(meta, indent=1, sort_keys=True))


def _stored_song_paths() -> list:
    if not CUE_AUDIO_DIR.is_dir():
        return []
    return sorted(p for p in CUE_AUDIO_DIR.iterdir() if song_library.is_stored_name(p.name) and p.is_file())


def _snapshot_song_refs() -> list:
    """[{"file", "name", "songs"}] for every saved snapshot: the songs each
    recorded (read from the manifest only, not the whole zip)."""
    out = []
    for path in sorted(SNAPSHOT_DIR.glob("*.zip")) if SNAPSHOT_DIR.is_dir() else []:
        if not show_snapshot.safe_file(path.name):
            continue
        manifest = show_snapshot.read_manifest(path)
        if manifest is None:
            continue
        out.append({"file": path.name, "name": manifest.get("name") or path.name,
                    "songs": show_snapshot.recorded_songs(manifest) or {}})
    return out


def _release_songs(names, data: dict | None = None) -> list:
    """Delete the stored songs among *names* that nothing uses any more:
    no timeline (in *data*, else as saved), no saved snapshot, not added to
    the library on purpose, not being written. Returns the names deleted.
    Call it after saving the cue lists that let go of them."""
    names = [n for n in names or () if song_library.is_stored_name(n)]
    if not names:
        return []
    lists = (data or _load_cue_lists()).get("cue_lists") or []
    snapshot_shas = set(song_library.snapshot_hashes(_snapshot_song_refs()))

    def sha_of(name):
        identity = _song_identity(CUE_AUDIO_DIR / name)
        return identity["sha256"] if identity else None

    gone = song_library.releasable(names, lists, snapshot_shas, _song_meta_load(), _songs_in_flight, sha_of)
    for name in gone:
        (CUE_AUDIO_DIR / name).unlink(missing_ok=True)
        log.info("song_deleted", file=name, reason="unused")
    if gone:
        _song_meta_change(drop=gone)
    return gone


def _prune_songs() -> list:
    """Delete every stored song nothing uses (after a snapshot goes)."""
    return _release_songs([p.name for p in _stored_song_paths()])


def _hash_file(path: Path) -> str:
    def work() -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    return _run_blocking(work)


def _store_song(tmp: Path, sha256: str, ext: str) -> str:
    """Move a written, fsynced temp file into the library under its content
    name, or drop it when that song is already stored. The name is marked
    in flight: the caller lets go of it (_unhold_song) once a timeline
    names it (or it was given up)."""
    name = song_library.stored_name(sha256, ext)
    _hold_song(name)
    try:
        dest = CUE_AUDIO_DIR / name
        if dest.is_file() and dest.stat().st_size == tmp.stat().st_size:
            tmp.unlink(missing_ok=True)     # the same song is here already: share it
        else:
            os.replace(tmp, dest)
            _disk_io(atomic_file.fsync_dir, CUE_AUDIO_DIR)
    except BaseException:
        _unhold_song(name)
        raise
    return name


def _cue_list_audio_source(cl: dict) -> Path | None:
    """What /audio serves: the uploaded song, else a file placed by hand in
    CUE_AUDIO_DIR under the cue list's audio_file name."""
    path = _stored_audio_path(cl)
    if path is not None:
        return path
    path = _audio_file_path(cl)
    return path if path is not None and path.is_file() else None


def _audio_version(cl: dict) -> str | None:
    """Changes whenever the song served changes (for the browser's cache)."""
    path = _cue_list_audio_source(cl)
    if path is None:
        return None
    st = path.stat()
    return f"{st.st_mtime_ns:x}-{st.st_size:x}"


@app.route("/api/cue_lists/<cl_id_or_name>/audio", methods=["GET"])
def cue_list_audio(cl_id_or_name):
    """Stream a cue list's song, for the virtual rig drawer to play along with
    its preview (in the browser; nothing plays on the Pi).

    Serves the song uploaded with PUT, else a file placed by hand in
    CUE_AUDIO_DIR. 404 when there's neither (the waveform alone is kept).
    Byte ranges are honoured so the browser can seek.
    """
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    path = _cue_list_audio_source(cl)
    if path is None:
        return jsonify({"success": False, "error": "No song for this cue list on the Pi"}), 404
    resp = send_file(path, conditional=True, max_age=0)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/api/cue_lists/<cl_id_or_name>/audio", methods=["PUT"])
def put_cue_list_audio(cl_id_or_name):
    """Store the cue list's song on the Pi, so it plays along on any device.

    The body is the file itself (not a form), streamed to disk. Up to
    CUE_AUDIO_MAX_MB (default 100); the 1 MB limit on other requests doesn't
    apply here. WAV, MP3, AAC/M4A, FLAC, Ogg or WebM, told apart by content.
    Replaces any song stored before. The waveform is separate (PUT
    /waveform); this doesn't change the cue list's audio_file name.
    """
    data, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    length = request.content_length
    if not length:
        return jsonify({"success": False, "error": "Send the song as the request body, with a Content-Length"}), 411
    limit_mb = CUE_AUDIO_MAX_BYTES // (1024 * 1024)
    if length > CUE_AUDIO_MAX_BYTES:
        return jsonify({"success": False, "error": f"The song is larger than {limit_mb} MB (CUE_AUDIO_MAX_MB)"}), 413
    CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(CUE_AUDIO_DIR).free
    if free - length < CUE_AUDIO_MIN_FREE_BYTES:
        msg = f"Not enough space on the Pi for this song ({free // (1024 * 1024)} MB free)"
        return jsonify({"success": False, "error": msg}), 507
    request.max_content_length = CUE_AUDIO_MAX_BYTES
    tmp = CUE_AUDIO_DIR / f".upload-{int(cl['id'])}-{uuid.uuid4().hex}.part"
    written, head, digest = 0, b"", hashlib.sha256()
    name = None
    try:
        with open(tmp, "wb") as out:
            while True:
                chunk = request.stream.read(64 * 1024)
                if not chunk:
                    break
                if len(head) < 16:
                    head = (head + chunk)[:16]
                written += len(chunk)
                if written > CUE_AUDIO_MAX_BYTES:
                    raise ValueError(f"The song is larger than {limit_mb} MB (CUE_AUDIO_MAX_MB)")
                digest.update(chunk)
                out.write(chunk)
            if written == length:
                # On disk before it replaces the old song (a power cut
                # mid-show must not leave half a file), off the hub: a
                # 50 MB fsync on the SD card takes seconds.
                out.flush()
                _disk_io(os.fsync, out.fileno())
        if written != length:
            raise ValueError("The upload was cut short")
        ext = _sniff_audio(head)
        if ext is None:
            tmp.unlink(missing_ok=True)
            msg = "That doesn't look like a WAV, MP3, AAC/M4A, FLAC, Ogg or WebM file"
            return jsonify({"success": False, "error": msg}), 415
        # Stored once, by content: a song another timeline or a snapshot
        # uses is never written over, and the same song uploaded again is
        # shared rather than copied.
        name = _store_song(tmp, digest.hexdigest(), ext)
    except ValueError as e:
        tmp.unlink(missing_ok=True)
        return jsonify({"success": False, "error": str(e)}), 400
    except OSError as e:
        tmp.unlink(missing_ok=True)
        log.warning("cue_audio_store_failed", cue_list_id=cl["id"], error=str(e))
        return jsonify({"success": False, "error": f"Couldn't store the song: {e}"}), 500
    try:
        # The upload took a while and other requests ran meanwhile: save onto the
        # cue lists as they are now, not the copy read before it.
        data, cl = _find_cue_list(cl["id"])
        if cl is None:
            _unhold_song(name)
            name_held, name = name, None        # let go once, here, then release it
            _release_songs([name_held])
            return jsonify({"success": False, "error": "The cue list was deleted during the upload"}), 404
        old = cl.get("audio_stored")
        cl["audio_stored"] = name
        _save_cue_lists(data)
        if cl.get("audio_file") and "title" not in _song_meta_load().get(name, {}):
            _song_meta_change(name, title=str(cl["audio_file"]), duration_ms=_waveform_duration_ms(cl["id"]))
    finally:
        _unhold_song(name)
    if old != name:
        _release_songs([old], data)
    log.info("cue_audio_stored", cue_list_id=cl["id"], bytes=written, format=ext)
    return jsonify({"success": True, "bytes": written, "format": ext, "audio_version": _audio_version(cl)})


@app.route("/api/cue_lists/<cl_id_or_name>/audio", methods=["DELETE"])
def delete_cue_list_audio(cl_id_or_name):
    """Delete the stored song only (frees space); the waveform and the
    cue list's audio_file name stay."""
    data, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    dropped = _drop_stored_audio(cl)
    _save_cue_lists(data)
    _release_songs([dropped], data)
    return jsonify({"success": True})


# Waveforms decoded in the browser. The timeline editor decodes the show's
# audio with Web Audio (any format the browser plays) and sends only the
# peaks, so no audio file crosses the 1 MB request limit and the Pi never
# decodes audio. Stored next to the audio directory, one file per cue list.
WAVEFORM_MAX_BUCKETS = 20000
WAVEFORM_MIN_RESOLUTION_MS = 10


def _waveform_sidecar_path(cl_id) -> Path:
    return CUE_AUDIO_DIR / f"cue_list_{int(cl_id)}.peaks.json"


def _validate_waveform(body) -> tuple[dict | None, str | None]:
    """Check a browser-made waveform. Returns (clean, None) or (None, error).

    Body: {"audio_file": "song.mp3", "resolution_ms": 50,
           "audio_duration_ms": 183000, "peaks": [[peak, rms], ...]}
    Peaks may also be {"peak", "rms"} objects. Values are clamped to 0–1.
    """
    if not isinstance(body, dict):
        return None, "Body must be a JSON object"
    name = str(body.get("audio_file") or "").strip()
    name = Path(name).name[:200]
    if not name:
        return None, "audio_file is required"
    resolution = body.get("resolution_ms")
    if isinstance(resolution, bool) or not isinstance(resolution, (int, float)) or not math.isfinite(resolution):
        return None, "resolution_ms must be a number"
    resolution = int(resolution)
    if resolution < WAVEFORM_MIN_RESOLUTION_MS:
        return None, f"resolution_ms must be at least {WAVEFORM_MIN_RESOLUTION_MS}"
    peaks = body.get("peaks")
    if not isinstance(peaks, list) or not peaks:
        return None, "peaks must be a non-empty array"
    if len(peaks) > WAVEFORM_MAX_BUCKETS:
        return None, f"At most {WAVEFORM_MAX_BUCKETS} peaks; use a coarser resolution_ms"

    def unit(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
            raise ValueError
        return round(min(1.0, max(0.0, float(v))), 4)

    clean = []
    try:
        for bucket in peaks:
            if isinstance(bucket, dict):
                peak, rms = bucket.get("peak"), bucket.get("rms", 0)
            elif isinstance(bucket, (list, tuple)) and len(bucket) == 2:
                peak, rms = bucket
            else:
                raise ValueError
            clean.append({"peak": unit(peak), "rms": unit(rms)})
    except ValueError:
        return None, "Each peak must be [peak, rms] or {peak, rms} with numbers"
    duration = body.get("audio_duration_ms")
    usable = isinstance(duration, (int, float)) and not isinstance(duration, bool) and math.isfinite(duration)
    if not usable or duration <= 0:
        duration = len(clean) * resolution
    return {
        "audio_file": name,
        "resolution_ms": resolution,
        "audio_duration_ms": int(duration),
        "peaks": clean,
    }, None


def _read_waveform_sidecar(cl_id) -> tuple[bytes, tuple[int, int]] | None:
    """(the stored waveform's bytes, its (mtime_ns, size)), or None without
    one. The version comes from the open file, so it always matches the
    bytes even if the waveform is replaced meanwhile."""
    try:
        with open(_waveform_sidecar_path(cl_id), "rb") as f:
            st = os.fstat(f.fileno())
            return f.read(), (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


# cl_id -> ((mtime_ns, size), meta or None): what a timeline's stored waveform
# holds, without its peaks. Reading a waveform means parsing and checking
# every peak: a few hundred ms each on a Pi 3. A cue stack of timelines asks
# for every song's length on each load, and Show mode polls a running timed
# list (with its song's details) twice a second, so it's read once per file.
_waveform_meta_cache: dict = {}


def _waveform_meta(cl_id, raw: bytes | None = None, key: tuple | None = None) -> dict | None:
    """{"audio_file", "resolution_ms", "audio_duration_ms", "buckets",
    "canonical"} for a timeline's stored waveform, or None without a valid
    one. Checked once per file version (modification time and size); pass
    raw and key from _read_waveform_sidecar when the bytes are already read.
    canonical: the file is byte for byte what validating it and encoding the
    result gives (as the server writes it), so it can be served as stored."""
    if key is None:
        try:
            st = _waveform_sidecar_path(cl_id).stat()
        except OSError:
            _waveform_meta_cache.pop(cl_id, None)
            return None
        key = (st.st_mtime_ns, st.st_size)
    hit = _waveform_meta_cache.get(cl_id)
    if hit is not None and hit[0] == key:
        return hit[1]
    if raw is None:
        got = _read_waveform_sidecar(cl_id)
        if got is None:
            _waveform_meta_cache.pop(cl_id, None)
            return None
        raw, key = got
    meta = None
    try:
        clean, err = _validate_waveform(json.loads(raw))
    except ValueError:
        clean, err = None, "not JSON"
    if err is None:
        meta = {"audio_file": clean["audio_file"], "resolution_ms": clean["resolution_ms"],
                "audio_duration_ms": clean["audio_duration_ms"], "buckets": len(clean["peaks"]),
                "canonical": json.dumps(clean).encode() == raw}
    _waveform_meta_cache[cl_id] = (key, meta)
    return meta


def _waveform_duration_ms(cl_id) -> int | None:
    """The song length stored with a timeline's waveform, read once per file
    version (its modification time and size), or None without one."""
    meta = _waveform_meta(cl_id)
    return meta["audio_duration_ms"] if meta else None


def _warm_waveform_durations(pause_s: float = 0.05) -> int:
    """Read every timeline's song length into the cache, so the first cue
    stack load after a restart is as fast as the rest. Pauses between files
    so requests that arrive meanwhile are answered. Returns how many it read."""
    try:
        lists = _load_cue_lists()["cue_lists"]
    except Exception as e:          # noqa: BLE001
        print(f"waveform warm-up: couldn't read the timelines: {e}")
        return 0
    done = 0
    for cl in lists:
        if not cl.get("audio_file"):
            continue
        try:
            _waveform_duration_ms(cl["id"])
            done += 1
        except Exception as e:      # noqa: BLE001
            print(f"waveform warm-up: timeline {cl.get('id')}: {e}")
        time.sleep(pause_s)
    return done


@app.route("/api/cue_lists/<cl_id_or_name>/waveform", methods=["PUT"])
def put_cue_list_waveform(cl_id_or_name):
    """Store a waveform the browser decoded and attach its file name."""
    data, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    clean, err = _validate_waveform(request.get_json(silent=True))
    if err:
        return jsonify({"success": False, "error": err}), 400
    CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(_waveform_sidecar_path(cl["id"]), json.dumps(clean))
    dropped = None
    if clean["audio_file"] != cl.get("audio_file"):
        dropped = _drop_stored_audio(cl)      # a different song: the browser uploads the new one next
    cl["audio_file"] = clean["audio_file"]
    _save_cue_lists(data)
    _release_songs([dropped], data)
    stored = cl.get("audio_stored")
    if stored and song_library.is_stored_name(stored):
        _song_meta_change(stored, duration_ms=clean["audio_duration_ms"])
    _cue_list_live_update(cl)
    return jsonify({
        "success": True,
        "audio_file": clean["audio_file"],
        "audio_duration_ms": clean["audio_duration_ms"],
        "buckets": len(clean["peaks"]),
    })


@app.route("/api/cue_lists/<cl_id_or_name>/waveform", methods=["DELETE"])
def delete_cue_list_waveform(cl_id_or_name):
    """Detach the audio: drop the stored waveform and the file name."""
    data, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    _waveform_sidecar_path(cl["id"]).unlink(missing_ok=True)
    dropped = _drop_stored_audio(cl)
    cl["audio_file"] = None
    cl.pop("audio_offset_ms", None)
    _save_cue_lists(data)
    _release_songs([dropped], data)
    _cue_list_live_update(cl)
    return jsonify({"success": True, "audio_file": None})


# Songs attached over MCP (#224). An agent has no browser to decode the song
# in, so the Pi fetches the file (a path on the Pi, a URL, or base64 for a
# short clip), checks it like PUT /audio does, decodes it into the same
# waveform the browser would make (waveform.py), and stores both.
#
# The decode runs inside the request, not as a background job: ffmpeg's
# output is read through eventlet's green pipe on the hub, and each 16 KB
# chunk is bucketed (and a WAV read) in eventlet's thread pool through
# _run_blocking, so that CPU work never holds the hub (it used to run there,
# p99 25 ms a chunk on a Pi 3). The bucketing touches no green primitive.
# One decode at a time; a second attach gets 409 until the first ends.
CUE_AUDIO_BASE64_MAX_BYTES = int(float(os.environ.get("CUE_AUDIO_BASE64_MAX_MB", "10")) * 1024 * 1024)
CUE_AUDIO_DECODE_TIMEOUT_S = float(os.environ.get("CUE_AUDIO_DECODE_TIMEOUT_S", "600"))
CUE_AUDIO_FETCH_TIMEOUT_S = 120
# Where a path on the Pi may point. The file must also sniff as audio.
CUE_AUDIO_IMPORT_ROOTS = (Path.home(), Path("/tmp"), Path("/media"), Path("/mnt"), Path("/srv"))
_cue_audio_decode_lock = threading.Lock()


class _AttachError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _cooperative_pause() -> None:
    """Let the eventlet hub run other greenlets (a no-op without eventlet)."""
    if _eventlet_active():
        import eventlet
        eventlet.sleep(0)


def _ffmpeg_path() -> str | None:
    return os.environ.get("CUE_AUDIO_FFMPEG") or shutil.which("ffmpeg")


def _attach_source(body) -> tuple[str, str]:
    """Which of path / url / data_base64 the attach body gives, as (kind, value)."""
    if not isinstance(body, dict):
        raise _AttachError("Body must be a JSON object")
    given = [(k, body.get(k)) for k in ("path", "url", "data_base64") if body.get(k) not in (None, "")]
    if len(given) != 1:
        raise _AttachError("Give exactly one of path (a file on the Pi), url, or data_base64")
    kind, value = given[0]
    if not isinstance(value, str):
        raise _AttachError(f"{kind} must be a string")
    return kind, value.strip()


def _import_path_allowed(path: Path) -> bool:
    """True when a resolved path sits under one of CUE_AUDIO_IMPORT_ROOTS."""
    for root in CUE_AUDIO_IMPORT_ROOTS:
        try:
            root = root.resolve()
        except OSError:
            continue
        if path == root or root in path.parents:
            return True
    return False


def _attach_default_name(kind: str, value: str) -> str:
    """A display name for the song when the caller gave none."""
    if kind == "path":
        return Path(value).name
    if kind == "url":
        return Path(urllib.parse.unquote(urllib.parse.urlparse(value).path)).name
    return ""


def _check_audio_room(length: int) -> None:
    limit_mb = CUE_AUDIO_MAX_BYTES // (1024 * 1024)
    if length > CUE_AUDIO_MAX_BYTES:
        raise _AttachError(f"The song is larger than {limit_mb} MB (CUE_AUDIO_MAX_MB)", 413)
    _check_free_room(length)


def _check_free_room(length: int) -> None:
    free = shutil.disk_usage(CUE_AUDIO_DIR).free
    if free - length < CUE_AUDIO_MIN_FREE_BYTES:
        raise _AttachError(f"Not enough space on the Pi for this ({free // (1024 * 1024)} MB free)", 507)


_FREE_CHECK_EVERY_BYTES = 8 * 1024 * 1024


def _write_chunks(tmp: Path, chunks, watch_free: bool = False) -> int:
    """Write an iterable of byte chunks to tmp, enforcing the size limit.
    *watch_free*: also stop (507) when the card would drop under
    CUE_AUDIO_MIN_FREE_BYTES, checked every few MB, for sources whose size
    isn't known for sure beforehand (a song unpacked from a zip)."""
    written, checked = 0, 0
    with open(tmp, "wb") as out:
        for chunk in chunks:
            if not chunk:
                continue
            written += len(chunk)
            if written > CUE_AUDIO_MAX_BYTES:
                raise _AttachError(
                    f"The song is larger than {CUE_AUDIO_MAX_BYTES // (1024 * 1024)} MB (CUE_AUDIO_MAX_MB)", 413)
            if watch_free and written - checked >= _FREE_CHECK_EVERY_BYTES:
                checked = written
                _check_free_room(len(chunk))
            out.write(chunk)
            _cooperative_pause()
    if written == 0:
        raise _AttachError("The song is empty")
    return written


def _read_file_chunks(path: Path):
    with open(path, "rb") as f:
        while True:
            chunk = f.read(256 * 1024)
            if not chunk:
                return
            yield chunk


def _fetch_attach_source(kind: str, value: str, tmp: Path) -> int:
    """Copy the song into tmp from a path, URL or base64. Returns its size."""
    if kind == "path":
        src = Path(value).expanduser()
        if not src.is_absolute():
            raise _AttachError("path must be absolute (a file on the Pi)")
        try:
            src = src.resolve(strict=True)
        except OSError:
            raise _AttachError(f"No such file on the Pi: {value}", 404) from None
        if not _import_path_allowed(src):
            roots = ", ".join(str(r) for r in CUE_AUDIO_IMPORT_ROOTS)
            raise _AttachError(f"path must be under one of: {roots}", 403)
        if not src.is_file():
            raise _AttachError(f"Not a file: {value}")
        _check_audio_room(src.stat().st_size)
        return _write_chunks(tmp, _read_file_chunks(src))
    if kind == "url":
        import requests
        parsed = urllib.parse.urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise _AttachError("url must be an http:// or https:// address")
        try:
            resp = requests.get(value, stream=True, timeout=(10, CUE_AUDIO_FETCH_TIMEOUT_S))
        except requests.RequestException as e:
            raise _AttachError(f"Couldn't fetch the song: {e}", 502) from None
        with resp:
            if resp.status_code != 200:
                raise _AttachError(f"Fetching the song failed: HTTP {resp.status_code}", 502)
            length = resp.headers.get("Content-Length")
            if length and length.isdigit():
                _check_audio_room(int(length))
            try:
                written = _write_chunks(tmp, resp.iter_content(64 * 1024))
            except requests.RequestException as e:
                raise _AttachError(f"Fetching the song failed: {e}", 502) from None
        _check_audio_room(0)
        return written
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, TypeError):
        raise _AttachError("data_base64 isn't valid base64") from None
    if len(raw) > CUE_AUDIO_BASE64_MAX_BYTES:
        limit = CUE_AUDIO_BASE64_MAX_BYTES // (1024 * 1024)
        raise _AttachError(f"base64 songs are limited to {limit} MB; use path or url for longer songs", 413)
    _check_audio_room(len(raw))
    return _write_chunks(tmp, [raw])


def _decode_waveform(path: Path, ext: str) -> dict:
    ffmpeg = _ffmpeg_path()
    if ffmpeg:
        return waveform.decode_ffmpeg(path, ffmpeg, pause=_cooperative_pause,
                                      timeout_s=CUE_AUDIO_DECODE_TIMEOUT_S, offload=_run_blocking)
    if ext == "wav":
        return waveform.decode_wav(path, pause=_cooperative_pause, offload=_run_blocking)
    raise _AttachError(
        f"The Pi can't decode {ext.upper()} without ffmpeg. Install it (./lightsctl.sh control-install, "
        "or sudo apt install --no-install-recommends ffmpeg on the Pi) or attach a WAV.", 501)


@app.route("/api/cue_lists/<cl_id_or_name>/audio/attach", methods=["POST"])
def attach_cue_list_audio(cl_id_or_name):
    """Attach a song to a cue list in one call: store the file and a waveform
    the Pi computes from it (the browser's bucketing rule).

    Body: {"path": "/home/pi/song.mp3"} or {"url": "https://…"} or
    {"data_base64": "…"}, plus an optional "name" to show for the song.
    Same checks as PUT /audio (format from content, CUE_AUDIO_MAX_MB, 256 MB
    left free) and PUT /waveform (bucket limits). Non-WAV songs need ffmpeg.
    """
    request.max_content_length = CUE_AUDIO_BASE64_MAX_BYTES * 4 // 3 + 64 * 1024
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    body = request.get_json(silent=True)
    if not _cue_audio_decode_lock.acquire(blocking=False):
        return jsonify({"success": False, "error": "Another song is being attached; try again when it finishes"}), 409
    CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CUE_AUDIO_DIR / f".attach-{int(cl['id'])}-{uuid.uuid4().hex}.part"
    started = time.monotonic()
    try:
        kind, value = _attach_source(body)
        written = _fetch_attach_source(kind, value, tmp)
        with open(tmp, "rb") as f:
            ext = _sniff_audio(f.read(16))
        if ext is None:
            raise _AttachError("That doesn't look like a WAV, MP3, AAC/M4A, FLAC, Ogg or WebM file", 415)
        try:
            wave_data = _decode_waveform(tmp, ext)
        except waveform.DecodeError as e:
            raise _AttachError(str(e), 422) from None
        name = str(body.get("name") or "").strip() or _attach_default_name(kind, value) or f"song.{ext}"
        clean, err = _run_blocking(_validate_waveform, {"audio_file": name, **wave_data})
        if err:
            raise _AttachError(err, 422)
        # The decode can take a while: re-read the store so edits made
        # meanwhile aren't lost, and stop if the cue list went away.
        data, cl = _find_cue_list(cl["id"])
        if cl is None:
            raise _AttachError(f"Cue list not found: {cl_id_or_name}", 404)
        sha = _hash_file(tmp)
        old = cl.get("audio_stored")
        _atomic_write_text(_waveform_sidecar_path(cl["id"]), json.dumps(clean))
        song = _store_song(tmp, sha, ext)
        try:
            cl["audio_file"] = clean["audio_file"]
            cl["audio_stored"] = song
            _save_cue_lists(data)
            _song_meta_change(song, title=clean["audio_file"], duration_ms=clean["audio_duration_ms"])
        finally:
            _unhold_song(song)
        if old != song:
            _release_songs([old], data)
    except _AttachError as e:
        return jsonify({"success": False, "error": str(e)}), e.status
    except OSError as e:
        log.warning("cue_audio_attach_failed", cue_list_id=cl["id"], error=str(e))
        return jsonify({"success": False, "error": f"Couldn't store the song: {e}"}), 500
    finally:
        tmp.unlink(missing_ok=True)
        _cue_audio_decode_lock.release()
    took = round(time.monotonic() - started, 1)
    log.info("cue_audio_attached", cue_list_id=cl["id"], bytes=written, format=ext,
             buckets=len(clean["peaks"]), seconds=took)
    return jsonify({
        "success": True,
        "cue_list": {"id": cl["id"], "name": cl["name"]},
        "audio": _cue_list_audio_info(cl),
        "seconds": took,
    })


def _cue_list_audio_info(cl: dict) -> dict:
    """What describe_cue_list says about the song: whether one is attached,
    its name and length, and whether the Pi holds the file, the waveform, or
    both (a waveform alone draws the timeline but plays nothing)."""
    song = _cue_list_audio_source(cl)
    wave_data = _waveform_meta(cl["id"])
    duration = wave_data["audio_duration_ms"] if wave_data else None
    if song is not None and wave_data is not None:
        holds = "song_and_waveform"
    elif song is not None:
        holds = "song_only"
    elif wave_data is not None:
        holds = "waveform_only"
    else:
        holds = "none"
    info = {
        "attached": bool(cl.get("audio_file") or song or wave_data),
        "name": cl.get("audio_file"),
        "duration_ms": duration,
        "duration": _format_time_ms(duration) if duration else None,
        "on_pi": holds,
        "song_on_pi": song is not None,
        "waveform_on_pi": wave_data is not None,
        # The song starts this far into the timeline (a lead-in for the lights).
        "offset_ms": _cue_list_audio_offset(cl),
        "starts_at": _format_time_ms(_cue_list_audio_offset(cl)),
    }
    if song is not None:
        info["format"] = song.suffix.lstrip(".")
        info["bytes"] = song.stat().st_size
        info["version"] = _audio_version(cl)      # for /audio?v=…, so a replaced song isn't cached
    if wave_data is not None:
        info["resolution_ms"] = wave_data["resolution_ms"]
        info["waveform_buckets"] = wave_data["buckets"]
    return info


# -----------------------------------------------------------------------------
# The song library (#489): every song stored on this device, picking one for
# a timeline without uploading it again, deleting the ones nothing uses, and
# copying songs in from a read-only music folder. See song_library.py.
# -----------------------------------------------------------------------------

SONG_SETTINGS_FILE = data_path("songs.json")


def _song_title(raw) -> str:
    """A song's display name as PUT /waveform keeps it, so a waveform sent
    later with the same name doesn't count as another song."""
    return Path(str(raw or "").strip()).name[:200]


def _song_library_rows(data: dict | None = None) -> list:
    lists = (data or _load_cue_lists()).get("cue_lists") or []
    files = [i for i in (_song_identity(p) for p in _stored_song_paths()) if i is not None]
    durations = {}
    for cl in lists:
        if cl.get("audio_stored"):
            length = _waveform_duration_ms(cl["id"])
            if length:
                durations[str(cl["id"])] = length
    return song_library.library(files, lists, _snapshot_song_refs(), _song_meta_load(), durations)


def _find_stored_song(ref) -> Path | None:
    """A stored song by its file name or its SHA-256."""
    if not isinstance(ref, str) or not ref.strip():
        return None
    ref = ref.strip()
    if song_library.is_stored_name(ref):
        path = CUE_AUDIO_DIR / ref
        return path if path.is_file() else None
    if song_library.SHA256.match(ref.lower()):
        for path in _stored_song_paths():
            identity = _song_identity(path)
            if identity and identity["sha256"] == ref.lower():
                return path
    return None


def _decode_stored_song(path: Path, title: str) -> dict:
    """The waveform of a stored song, computed on the Pi (one at a time)."""
    ext = song_library.name_ext(path.name) or ""
    if not _cue_audio_decode_lock.acquire(blocking=False):
        raise _AttachError("Another song is being decoded; try again when it finishes", 409)
    try:
        try:
            wave_data = _decode_waveform(path, ext)
        except waveform.DecodeError as e:
            raise _AttachError(str(e), 422) from None
        clean, err = _run_blocking(_validate_waveform, {"audio_file": title, **wave_data})
        if err:
            raise _AttachError(err, 422)
        return clean
    finally:
        _cue_audio_decode_lock.release()


def _use_stored_song(cl_id, path: Path, title: str | None, decode: bool) -> tuple[dict, int]:
    """Point a timeline at a song already stored: the file is shared, not
    copied. Its waveform comes from another timeline that uses the song,
    else from decoding it here when *decode*, else the browser sends one.
    The song is held for the whole call, so a delete or prune running while
    it decodes leaves it alone."""
    _hold_song(path.name)
    try:
        if not path.is_file():
            return {"success": False, "error": "That song is no longer on this device"}, 404
        return _use_stored_song_held(cl_id, path, title, decode)
    finally:
        _unhold_song(path.name)


def _use_stored_song_held(cl_id, path: Path, title: str | None, decode: bool) -> tuple[dict, int]:
    data, cl = _find_cue_list(cl_id)
    if cl is None:
        return {"success": False, "error": f"Cue list not found: {cl_id}"}, 404
    name = path.name
    sharing = [c for c in data["cue_lists"] if c.get("audio_stored") == name and c["id"] != cl["id"]]
    title = _song_title(title) or _song_title(_song_meta_load().get(name, {}).get("title")) \
        or _song_title(next((c.get("audio_file") for c in sharing if c.get("audio_file")), "")) or name
    old = cl.get("audio_stored")
    sidecar = _waveform_sidecar_path(cl["id"])
    have_wave = False
    if old != name or _waveform_meta(cl["id"]) is None:
        clean = None
        for other in sharing:
            got = _read_waveform_sidecar(other["id"]) if _waveform_meta(other["id"]) else None
            if got is None:
                continue
            try:
                clean, err = _validate_waveform({**json.loads(got[0]), "audio_file": title})
            except ValueError:
                clean, err = None, "not JSON"
            if err is None:
                break
            clean = None
        if clean is None and decode:
            try:
                clean = _decode_stored_song(path, title)
            except _AttachError as e:
                if e.status != 501:     # no ffmpeg: the browser decodes it instead
                    return {"success": False, "error": str(e)}, e.status
        # The old waveform drew the old song: replace it or drop it.
        CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
        if clean is not None:
            _atomic_write_text(sidecar, json.dumps(clean))
            have_wave = True
        else:
            sidecar.unlink(missing_ok=True)
        # The decode can take a while: save onto the lists as they are now.
        data, cl = _find_cue_list(cl["id"])
        if cl is None:
            sidecar.unlink(missing_ok=True)
            return {"success": False, "error": f"Cue list not found: {cl_id}"}, 404
        if clean is not None:
            _song_meta_change(name, duration_ms=clean["audio_duration_ms"])
    else:
        have_wave = True
    if not path.is_file():      # held, so only something outside the library took it
        return {"success": False, "error": "That song was deleted while it was being set"}, 409
    old = cl.get("audio_stored")
    cl["audio_stored"] = name
    cl["audio_file"] = title
    _save_cue_lists(data)
    if old != name:
        _release_songs([old], data)
    _cue_list_live_update(cl)
    log.info("song_picked", cue_list_id=cl["id"], file=name, waveform=have_wave)
    return {
        "success": True,
        "cue_list": {"id": cl["id"], "name": cl["name"]},
        "audio": _cue_list_audio_info(cl),
        "needs_waveform": not have_wave,
    }, 200


@app.route("/api/cue_lists/<cl_id_or_name>/audio/library", methods=["POST"])
def use_stored_song(cl_id_or_name):
    """Use a song already on this device for a timeline, instead of uploading
    it again. Body: {"song": stored file name or SHA-256, "name": shown name
    (optional), "decode": true to compute the waveform here when no other
    timeline has one}. Answers needs_waveform when the browser should decode
    the song (GET /audio) and PUT /waveform with the same name."""
    body = request.get_json(silent=True) or {}
    _, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    path = _find_stored_song(body.get("song"))
    if path is None:
        return jsonify({"success": False, "error": "No such song on this device (GET /api/songs lists them)"}), 404
    result, status = _use_stored_song(cl["id"], path, body.get("name"), body.get("decode") is True)
    return jsonify(result), status


def _music_folder_setting() -> str | None:
    """The music folder as set (None: none). Without a setting, CUE_MUSIC_DIR,
    and on a desktop install the user's ~/Music."""
    try:
        settings = json.loads(SONG_SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        settings = {}
    if isinstance(settings, dict) and "music_folder" in settings:
        value = settings["music_folder"]
        return value if isinstance(value, str) and value else None
    env = os.environ.get("CUE_MUSIC_DIR")
    if env:
        return env
    if HOST.name == "desktop":
        return str(Path.home() / "Music")
    return None


def _music_folder() -> tuple[str | None, Path | None]:
    """(the folder as set, the resolved folder when it is there and allowed)."""
    raw = _music_folder_setting()
    if not raw:
        return None, None
    path = Path(raw).expanduser()
    if not song_library.folder_allowed(path, CUE_AUDIO_IMPORT_ROOTS):
        return raw, None
    return raw, path.resolve()


def _music_folder_info() -> dict:
    raw, root = _music_folder()
    return {"path": raw, "available": root is not None,
            "allowed_roots": [str(r) for r in CUE_AUDIO_IMPORT_ROOTS]}


@app.route("/api/songs", methods=["GET"])
def list_songs():
    """Every song stored on this device: its name, length, size, the
    timelines that use it and the snapshots that recorded it. state is
    in_use, kept (only snapshots name it) or unused. Also the disk use and
    the music folder."""
    rows = _song_library_rows()
    try:
        usage = shutil.disk_usage(CUE_AUDIO_DIR if CUE_AUDIO_DIR.is_dir() else CUE_AUDIO_DIR.parent)
        free, total = usage.free, usage.total
    except OSError:
        free = total = None
    return jsonify({
        "success": True,
        "songs": rows,
        "disk": song_library.disk_use(rows, free, total),
        "max_bytes": CUE_AUDIO_MAX_BYTES,
        "music_folder": _music_folder_info(),
    })


@app.route("/api/songs/<file>/audio", methods=["GET"])
def song_file(file):
    """Stream a stored song (to listen before picking it)."""
    path = _find_stored_song(file) if song_library.is_stored_name(file) else None
    if path is None:
        return jsonify({"success": False, "error": "No such song on this device"}), 404
    resp = send_file(path, conditional=True, max_age=0)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/api/songs/<file>", methods=["DELETE"])
def delete_song(file):
    """Delete a stored song. Refused while a timeline uses it, and while a
    saved snapshot recorded it unless the body says {"snapshots": true}."""
    body = request.get_json(silent=True) or {}
    if not song_library.is_stored_name(file):
        return jsonify({"success": False, "error": "No such song on this device"}), 404
    row = next((r for r in _song_library_rows() if r["file"] == file), None)
    if row is None:
        return jsonify({"success": False, "error": "No such song on this device"}), 404
    refusal = song_library.delete_refusal(row, body.get("snapshots") is True)
    if refusal is None and (_songs_in_flight.get(file)
                            or any(cl.get("audio_stored") == file for cl in _load_cue_lists()["cue_lists"])):
        refusal = "A timeline has just started using this song"
    if refusal:
        return jsonify({"success": False, "error": refusal, "song": row}), 409
    (CUE_AUDIO_DIR / file).unlink(missing_ok=True)
    _song_meta_change(drop=[file])
    log.info("song_deleted", file=file, reason="asked", bytes=row["bytes"])
    return jsonify({"success": True, "deleted": file, "freed_bytes": row["bytes"]})


@app.route("/api/songs/prune", methods=["POST"])
def prune_songs():
    """Delete every unused song: no timeline uses it and no saved snapshot
    recorded it (songs copied in from the music folder included). Body
    {"kept": true} also deletes kept songs, the ones only snapshots name."""
    body = request.get_json(silent=True) or {}
    states = {"unused", "kept"} if body.get("kept") is True else {"unused"}
    rows = _song_library_rows()
    lists = _load_cue_lists()["cue_lists"]
    used = {cl.get("audio_stored") for cl in lists} | set(_songs_in_flight)
    gone, freed = [], 0
    for row in rows:
        if row["state"] in states and row["file"] not in used:
            (CUE_AUDIO_DIR / row["file"]).unlink(missing_ok=True)
            gone.append(row["file"])
            freed += row["bytes"]
    if gone:
        _song_meta_change(drop=gone)
        log.info("songs_pruned", count=len(gone), bytes=freed)
    return jsonify({"success": True, "deleted": gone, "freed_bytes": freed})


@app.route("/api/songs/music_folder", methods=["PUT"])
def set_music_folder():
    """Set the read-only folder songs can be copied in from: {"path":
    "/media/usb"} (a USB stick, ~/Music), or {"path": null} for none. It
    must be under one of the folders an attach may read from."""
    body = request.get_json(silent=True) or {}
    raw = body.get("path")
    if raw is not None and not isinstance(raw, str):
        return jsonify({"success": False, "error": "path must be a string or null"}), 400
    raw = (raw or "").strip() or None
    if raw is not None:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            return jsonify({"success": False, "error": "Give the folder's full path"}), 400
        if not song_library.folder_allowed(path, CUE_AUDIO_IMPORT_ROOTS):
            roots = ", ".join(str(r) for r in CUE_AUDIO_IMPORT_ROOTS)
            return jsonify({"success": False,
                            "error": f"Not a folder on this device under one of: {roots}"}), 400
    SONG_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(SONG_SETTINGS_FILE, json.dumps({"music_folder": raw}))
    return jsonify({"success": True, "music_folder": _music_folder_info()})


@app.route("/api/songs/music_folder", methods=["GET"])
def browse_music_folder():
    """One folder of the music folder: ?path=sub/folder (relative to it).
    Lists sub-folders and audio files only; never leaves the folder."""
    raw, root = _music_folder()
    if root is None:
        msg = "No music folder is set" if raw is None else f"The music folder isn't there: {raw}"
        return jsonify({"success": False, "error": msg, "music_folder": _music_folder_info()}), 404
    rel = request.args.get("path", "")
    clean = song_library.clean_relative(rel)
    here = song_library.resolve_in(root, rel)
    if clean is None or here is None or not here.is_dir():
        return jsonify({"success": False, "error": "No such folder in the music folder"}), 404
    entries = []
    try:
        with os.scandir(here) as it:
            for entry in it:
                try:
                    is_dir = entry.is_dir()
                    size = 0 if is_dir else entry.stat().st_size
                except OSError:
                    continue
                entries.append({"name": entry.name, "dir": is_dir, "bytes": size})
    except OSError as e:
        return jsonify({"success": False, "error": f"Couldn't read the folder: {e}"}), 500
    out = song_library.listing(entries)
    path = clean.as_posix() if clean.parts else ""
    return jsonify({"success": True, "music_folder": _music_folder_info(), "path": path,
                    "parent": None if not path else (clean.parent.as_posix() if len(clean.parts) > 1 else ""),
                    **out})


@app.route("/api/songs/music_folder/import", methods=["POST"])
def import_music_folder_song():
    """Copy a song in from the music folder, so the show doesn't depend on
    the stick staying plugged in. Body: {"path": "Album/track.mp3"}
    (relative to the folder), optional "cue_list" to use it there at once
    and "name". The song stays in the library until it is deleted."""
    body = request.get_json(silent=True) or {}
    raw, root = _music_folder()
    if root is None:
        return jsonify({"success": False, "error": "No music folder is set, or it isn't there"}), 404
    rel = body.get("path")
    src = song_library.resolve_in(root, rel) if isinstance(rel, str) and rel.strip() else None
    if src is None or not src.is_file() or not song_library.browsable_song(src.name):
        return jsonify({"success": False, "error": "No such song in the music folder"}), 404
    if body.get("cue_list") is not None:
        _, cl = _find_cue_list(body["cue_list"])
        if cl is None:
            return jsonify({"success": False, "error": f"Cue list not found: {body['cue_list']}"}), 404
    CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CUE_AUDIO_DIR / f".import-{uuid.uuid4().hex}.part"
    digest = hashlib.sha256()
    name = None

    def hashed(chunks):
        for chunk in chunks:
            digest.update(chunk)
            yield chunk
    try:
        _check_audio_room(src.stat().st_size)
        written = _write_chunks(tmp, hashed(_read_file_chunks(src)))
        with open(tmp, "rb") as f:
            ext = _sniff_audio(f.read(16))
            _disk_io(os.fsync, f.fileno())
        if ext is None:
            raise _AttachError("That doesn't look like a WAV, MP3, AAC/M4A, FLAC, Ogg or WebM file", 415)
        name = _store_song(tmp, digest.hexdigest(), ext)
        title = _song_title(body.get("name")) or _song_title(src.name)
        _song_meta_change(name, keep=True, title=title)
    except _AttachError as e:
        tmp.unlink(missing_ok=True)
        return jsonify({"success": False, "error": str(e)}), e.status
    except OSError as e:
        tmp.unlink(missing_ok=True)
        _unhold_song(name)
        log.warning("song_import_failed", error=str(e))
        return jsonify({"success": False, "error": f"Couldn't copy the song: {e}"}), 500
    try:
        log.info("song_imported", file=name, bytes=written, format=ext)
        result = {"success": True, "song": name, "bytes": written, "format": ext, "title": title}
        if body.get("cue_list") is not None:
            used, status = _use_stored_song(body["cue_list"], CUE_AUDIO_DIR / name, title,
                                            body.get("decode") is True)
            if status != 200:
                return jsonify({**used, "song": name}), status
            result.update({k: used[k] for k in ("cue_list", "audio", "needs_waveform")})
        return jsonify(result)
    finally:
        _unhold_song(name)


# =============================================================================
# Audio reactivity — BPM detection + onset flash (issue #28)
# =============================================================================
#
# Architecture:
#   AudioEngine (audio_engine.py) owns the capture thread and the onset detector.
#   It publishes {"type":"bpm"|"onset", ...} events to registered subscribers.
#
#   Two subscribers are wired at engine.start() time:
#     1. _audio_socketio_subscriber  — emits "audio_bpm" / "audio_onset" to
#        all connected browser clients so the UI tab stays live.
#     2. _onset_flash_subscriber     — calls apply_brightness_live for the
#        blink-on-onset effect.  Registered only when react_to is set.
#
#   A beat-clock chase engine (_run_audio_chase_async) drives step scenes in
#   time with detected BPM — required because QLC+ has no runtime speed-
#   control command over the WebSocket.
#
# Storage: audio chase metadata lives in AUDIO_CHASES_FILE (sidecar JSON,
#   same pattern as CUE_LISTS_FILE).  QLC+ workspace XML is untouched.


def _audio_socketio_subscriber(event: dict) -> None:
    """Forward audio engine events to browsers: the Audio tab listens on
    /api/events?filter=audio (SSE); Socket.IO clients get the same events."""
    kind = event.get("type")
    if kind == "bpm":
        name, data = "audio_bpm", {"bpm": event["bpm"]}
    elif kind == "onset":
        name, data = "audio_onset", {
            "onset_ms": event["onset_ms"],
            "rms": event.get("rms", 0),
            "kind": event.get("kind"),
        }
    elif kind == "level":
        name, data = "audio_level", {"level": event["level"], "bands": event.get("bands")}
    else:
        return
    socketio.emit(name, data)
    EVENT_BUS.publish(name, dict(data))


# ---------------------------------------------------------------------------
# Cue stacks (#140): numbered cues fired by hand with GO, each with a fade.
# Rules live in cue_stack.py; storage, looks and the fade runner live here.
# ---------------------------------------------------------------------------
#
# One stack is "active" at a time: the one last sent GO, Back or a jump. Its
# position and any running fade are in _stack_rt. Every fade runs as a single
# task on the QLC+ loop (like the audio effects): it reads the live levels,
# writes at most one frame per CUE_STACK_FRAME_S, and never touches a green
# primitive. A new GO cancels the running task first, so the next fade starts
# from wherever the channels got to.
#
# _stack_rt is a plain dict: the hub sets position fields before submitting a
# fade; the loop task only writes "fade" and "levels", and reads
# "overridden". set_channel_values() (hub) adds channels to "overridden" so a
# hand-moved fader or a blackout wins over a fade still in progress.

CUE_STACKS_FILE = WORKSPACE_DIR / "cue_stacks.json"
CUE_STACK_FRAME_S = 0.04          # 25 frames a second: smooth, light on the link
_stack_rt: dict = {
    "stack_id": None, "index": None, "cue_id": None, "run": 0,
    "fade": None, "following": False, "levels": {}, "overridden": set(), "blackout": False,
    "timeline": None, "fired": 0,
}
_stack_task = None

# One stack move at a time (#454). A move (GO, Back, jump, release, a follow,
# a resume's re-attach) reads the position, then stops what the last cue ran
# and starts the new cue's effects, which wait on QLC+ and so let other hub
# greenlets run, and only then starts its fade. Two moves that overlapped
# stepped from the same cue, or left the earlier cue's fade as the live one.
# Held for the hub side of a move only: the fade, the follow wait and the
# timeline watch run as tasks on the QLC+ loop, so a GO never waits on a fade.
# Re-entrant, because moves nest (a follow GOes, a restore releases). Taken
# on the hub only (request greenlets, deferred calls, MIDI and OSC handlers):
# the QLC+ loop thread reaches a move through _call_on_hub() and never
# touches this lock. A blackout and a QLC+ loop restart cancel the fade
# without it, so neither ever waits behind a move; a move looks at
# _blackout_seq instead.
_stack_move_lock = threading.RLock()

# Counts full blackouts (#457). Blackout never takes the move lock, so a move
# compares this instead: a GO that was waiting for the lock when a blackout
# came in is dropped, and a move that was part-way through (waiting on QLC+
# for its effects) skips its fade and goes dark again.
_blackout_seq = 0

# The count when the move or cue now running was asked for, where that is
# earlier than its effects start (_before_blackout). None: from the start.
_blackout_mark: contextvars.ContextVar = contextvars.ContextVar("blackout_mark", default=None)


def _before_blackout(seen: int | None, fn, *args):
    """Run *fn*, asked for when *seen* blackouts had been: an effect it
    starts after another one doesn't (_fx_start)."""
    token = _blackout_mark.set(seen)
    try:
        return fn(*args)
    finally:
        _blackout_mark.reset(token)


def _stack_move(fn):
    """Run *fn* as one whole cue stack move: see _stack_move_lock."""
    @functools.wraps(fn)
    def one_at_a_time(*args, **kwargs):
        with _stack_move_lock:
            return fn(*args, **kwargs)
    return one_at_a_time


def _load_cue_stacks() -> dict:
    if not CUE_STACKS_FILE.exists():
        return {"next_id": 1, "stacks": []}
    try:
        data = json.loads(CUE_STACKS_FILE.read_text())
    except json.JSONDecodeError:
        _quarantine_corrupt(CUE_STACKS_FILE)
        return {"next_id": 1, "stacks": []}
    except OSError:
        return {"next_id": 1, "stacks": []}
    if not isinstance(data, dict):
        return {"next_id": 1, "stacks": []}
    data.setdefault("next_id", 1)
    data.setdefault("stacks", [])
    return data


def _save_cue_stacks(data: dict) -> None:
    CUE_STACKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(CUE_STACKS_FILE, json.dumps(data, indent=2))
    _store_view_drop(CUE_STACKS_FILE)


def _cue_stacks_view() -> dict:
    """The cue stack store for READING only: shared between calls, parsed
    once per version of the file (_store_view). Never change it; edits go
    through _load_cue_stacks() / _find_cue_stack() and _save_cue_stacks()."""
    return _store_view(CUE_STACKS_FILE, _load_cue_stacks)


def _find_cue_stack(ref) -> tuple[dict, dict] | tuple[None, None]:
    """(store, stack) by numeric id or case-insensitive name, else (None, None)."""
    return _match_cue_stack(_load_cue_stacks(), ref)


def _find_cue_stack_ro(ref) -> dict | None:
    """The stack by id or name for READING only (it is the shared
    _cue_stacks_view() copy: never change it), or None."""
    return _match_cue_stack(_cue_stacks_view(), ref)[1]


def _match_cue_stack(data: dict, ref) -> tuple[dict, dict] | tuple[None, None]:
    match = id_then_name(data["stacks"], ref)
    return (data, match) if match is not None else (None, None)


def _cue_stack_target_ref(ref):
    """Resolve an optional stack reference for OSC/MIDI/agents: the named
    stack, else the active one, else the only one."""
    if ref not in (None, ""):
        return _find_cue_stack(ref)[1]
    if _stack_rt["stack_id"] is not None:
        found = _find_cue_stack(_stack_rt["stack_id"])[1]
        if found:
            return found
    stacks = _load_cue_stacks()["stacks"]
    return stacks[0] if len(stacks) == 1 else None


def _cue_look_values(cue: dict) -> dict:
    """{absolute channel: level} for a cue's look, resolved now (so a scene
    edited after the cue was written plays its current values)."""
    look = cue.get("look") or {}
    if "cue_list" in look:
        return {}                          # a timeline brings its own looks
    if "values" in look:
        return {int(ch): int(v) for ch, v in look["values"].items()}
    if "palettes" in look:
        found = _resolve_palettes(look["palettes"])[0]
        return {int(ch): int(v) for ch, v in palettes.layer(found).items()}
    scene = _find_scene_element(look.get("scene_id"))
    if scene is None:
        return {}
    return {int(ch): max(0, min(255, int(v))) for ch, v in scene_to_channel_values(scene) if int(ch) > 0}


def _look_colors(pairs: dict, fixtures: list) -> list:
    """The colour {absolute channel: level} gives each fixture it sets
    ("#rrggbb" or None), as _palette_colors; [] when it can't be read."""
    try:
        return _palette_colors(pairs, fixtures, _fixture_channels_info)
    except Exception:       # noqa: BLE001 - a swatch must never break a listing
        return []


def _cue_colors(cue: dict, fixtures: list) -> list:
    """A cue's look per fixture, resolved now, for the swatch pickers."""
    try:
        return _look_colors(_cue_look_values(cue), fixtures)
    except Exception:       # noqa: BLE001
        return []


def _cue_look_label(cue: dict) -> str:
    look = cue.get("look") or {}
    if "cue_list" in look:
        cl = _find_cue_list_ro(look["cue_list"])
        return f"Timeline: {cl['name']}" if cl is not None else f"Missing timeline {look['cue_list']}"
    if "values" in look:
        return f"Recorded look ({len(look['values'])} channels)"
    if "palettes" in look:
        found, missing = _resolve_palettes(look["palettes"])
        if not found:
            return f"Missing palette {', '.join(missing)}"
        label = "Palette: " + " + ".join(p["name"] for p in found)
        return label + (f" (missing {', '.join(missing)})" if missing else "")
    scene = _find_scene_element(look.get("scene_id"))
    return f"Scene: {scene.get('Name')}" if scene is not None else f"Missing scene {look.get('scene_id')}"


def _serialize_cue_stack(stack: dict) -> dict:
    return {
        "id": stack["id"],
        "name": stack["name"],
        "description": stack.get("description", ""),
        "cue_count": len(stack.get("cues", [])),
        "cues": [{**cue_stack.public_cue(c), "look_label": _cue_look_label(c), **_cue_timeline_summary(c)}
                 for c in stack.get("cues", [])],
        "cues_version": _cues_version(stack.get("cues", [])),
    }


def _cue_timeline_summary(cue: dict) -> dict:
    """For a cue that runs a timeline: {"timeline": {id, name, duration_ms,
    cue_count, song, audio_version, waveform}} (null when the timeline is
    gone), else nothing. audio_version is set when the Pi holds the song file
    (Show mode downloads it ahead), None otherwise. waveform says the Pi
    holds the song's peaks, so Show mode can fetch them without the WAV
    decode /waveform falls back to; it reuses the song length's cache."""
    ref = cue_stack.timeline_ref(cue)
    if ref is None:
        return {}
    cl = _find_cue_list_ro(ref)
    if cl is None:
        return {"timeline": None}
    return {"timeline": {"id": cl["id"], "name": cl["name"], "duration_ms": _cue_list_length_ms(cl),
                         "cue_count": len(cl.get("cues") or []), "song": bool(cl.get("audio_file")),
                         "audio_version": _audio_version(cl) if cl.get("audio_file") else None,
                         "waveform": bool(cl.get("audio_file")) and _waveform_duration_ms(cl["id"]) is not None}}


def _cue_stack_state() -> dict:
    """What GO will do next and what is running, for the UI, OSC and agents."""
    rt = _stack_rt
    stack = _find_cue_stack_ro(rt["stack_id"]) if rt["stack_id"] is not None else None
    if stack is None:
        return {"active": False, "stack": None, "current": None, "next": None, "fade": None, "following": False,
                "blackout": rt.get("blackout", False), "timeline": None, "fired": rt.get("fired", 0)}
    cues = stack.get("cues", [])
    idx = rt["index"]
    # Renumbering or deleting may have moved the current cue: follow its id.
    if rt["cue_id"] is not None:
        found = cue_stack.find_cue_index(cues, rt["cue_id"])
        idx = found if found is not None else None
    nxt = cue_stack.step_index(len(cues), idx, "next")
    fade = rt["fade"]
    fade_out = None
    if fade:
        elapsed = max(0, int((_transport_now() - fade["started_at"]) * 1000))
        # "channels" is the server's own note of what the fade drives (a
        # frozenset, for _server_driven_channels): not for the reply.
        fade_out = {**{k: v for k, v in fade.items() if k not in ("started_at", "channels")},
                    "elapsed_ms": elapsed}
    # The stack is the shared read-only view and this state goes out as an
    # event (extensions get the object), so the cues in it are copies.
    current = cues[idx] if idx is not None and idx < len(cues) else None
    nxt_cue = cues[nxt] if nxt is not None else None
    return {
        "active": True,
        "stack": {"id": stack["id"], "name": stack["name"], "cue_count": len(cues)},
        "current": cue_stack.public_cue(copy.deepcopy(current)),
        "next": cue_stack.public_cue(copy.deepcopy(nxt_cue)),
        "fade": fade_out,
        "following": rt["following"],
        "blackout": rt.get("blackout", False),
        "timeline": _cue_stack_timeline_state(),
        # Counts GOs since the start: tells a re-fired cue from an update.
        "fired": rt.get("fired", 0),
    }


def _cue_stack_timeline_state() -> dict | None:
    """The timeline the current stack cue started, with its progress, or None."""
    tl = _stack_rt.get("timeline")
    if not tl:
        return None
    entry = tl["entry"]
    clock = entry.get("clock")
    pos = cue_transport.position(clock, _transport_now()) if clock else 0
    prog = cue_stack.timeline_progress(pos, tl["length_ms"], paused=bool(clock and clock["paused"]),
                                       stopped=bool(entry.get("stopped")))
    return {"cue_id": tl["cue_id"], "cue_list_id": tl["cue_list_id"], "name": tl["name"],
            "cue_count": tl["cue_count"], "elapsed": _format_time_ms(prog["elapsed_ms"]),
            "duration": _format_time_ms(tl["length_ms"]), **prog}


def _emit_cue_stack_state() -> None:
    _emit("cue_stack", _cue_stack_state())


def _level_above_zero(value) -> bool:
    try:
        return int(value) > 0
    except (TypeError, ValueError):
        return False


def _clear_blackout_flag() -> None:
    """Something that lights the rig without a hub channel write (a QLC+
    chase, an effect, audio-react, a tap chase) ends a blackout too, so show
    mode and the saved show state stop saying BLACKOUT (#162)."""
    if _stack_rt.get("blackout"):
        _stack_rt["blackout"] = False
        _emit_cue_stack_state()


def _note_cue_stack_external_write(channel_values) -> None:
    """A hub-side write (console fader, scene, blackout) takes its channels
    away from a fade that is still running. Any level above 0 also ends a
    blackout, as far as show mode is concerned."""
    if _stack_rt.get("blackout") and any(_level_above_zero(v) for _ch, v in channel_values):
        _stack_rt["blackout"] = False
        _emit_cue_stack_state()
    if _stack_rt["fade"] is None:
        return
    for ch, _val in channel_values:
        try:
            _stack_rt["overridden"].add(int(ch))
        except (TypeError, ValueError):
            continue


async def _run_cue_stack_fade_async(run: int, cue: dict, target: dict) -> None:
    """Fade to *target* on the QLC+ loop, then run the cue's follow, if any.
    Cancelled by the next GO / Back / release (CancelledError)."""
    rt = _stack_rt
    loop = asyncio.get_running_loop()
    try:
        if cue["delay_ms"]:
            rt["fade"] = {"cue_id": cue["id"], "started_at": _transport_now(), "duration_ms": 0,
                          "delay_ms": cue["delay_ms"], "waiting": True, "channels": frozenset(target)}
            _call_on_hub(_emit_cue_stack_state)  # reads the stack file: hub side
            await asyncio.sleep(cue["delay_ms"] / 1000)
        rt["overridden"] = set()
        live = await _fetch_channel_values(max(target) if target else 1)
        start = {ch: live.get(ch, rt["levels"].get(ch, 0)) for ch in target}
        length = cue_stack.fade_length_ms(start, target, cue["fade_ms"], cue["fade_out_ms"])
        t0 = loop.time()
        rt["fade"] = {"cue_id": cue["id"], "started_at": _transport_now(), "duration_ms": length,
                      "delay_ms": cue["delay_ms"], "waiting": False, "channels": frozenset(target)}
        _call_on_hub(_emit_cue_stack_state)  # reads the stack file: hub side
        sent: dict = {}
        write_fails = _WriteFailures("cue-stack")
        while True:
            elapsed = (loop.time() - t0) * 1000
            frame = cue_stack.fade_frame(start, target, cue["fade_ms"], cue["fade_out_ms"], elapsed)
            changed = [(ch, v) for ch, v in frame.items()
                       if sent.get(ch) != v and ch not in rt["overridden"]]
            for base in (_fx_base, (_audio_react or {}).get("base")):
                # One snapshot each: the hub swaps these dicts, never pops (#169).
                if not base:
                    continue
                # Channels under a running effect or audio react: change the
                # look beneath it (a single-key dict write) and let it draw them.
                under = [(ch, v) for ch, v in changed if ch in base]
                for ch, v in under:
                    base[ch] = v
                sent.update(under)
                changed = [(ch, v) for ch, v in changed if ch not in base]
            if changed:
                try:
                    await _qlc_send_commands(_channel_commands(changed))
                    sent.update(changed)
                    rt["levels"].update(changed)
                    write_fails.ok()
                except Exception as exc:
                    write_fails.failed(exc)
            if elapsed >= length:
                break
            await asyncio.sleep(CUE_STACK_FRAME_S)
        rt["fade"] = None
        if changed or sent:
            _emit("channel_change", _channel_change_payload(_channel_commands(sorted(frame.items()))))
        if cue["follow_ms"] is not None and rt["run"] == run:
            rt["following"] = True
            _call_on_hub(_emit_cue_stack_state)  # reads the stack file: hub side
            await asyncio.sleep(cue["follow_ms"] / 1000)
            rt["following"] = False
            if rt["run"] == run:
                # Resolving the next look reads the workspace: do it on the hub.
                _call_on_hub_in_order("cue_stack", _cue_stack_follow, run)
                return
        _call_on_hub(_emit_cue_stack_state)  # reads the stack file: hub side
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        rt["fade"] = None
        print(f"[cue-stack] fade error: {type(exc).__name__}: {exc}")


@_stack_move
def _cue_stack_follow(run: int) -> None:
    """Hub side of a follow: GO the next cue if nothing else happened since
    (checked once any move it arrived during has finished)."""
    if _stack_rt["run"] != run or _stack_rt["stack_id"] is None:
        return
    with _played_for(_stack_rt.get("origin", flash_limits.LOCAL)):
        _cue_stack_go(_stack_rt["stack_id"], "next")


def _cue_stack_cancel() -> None:
    global _stack_task
    task, _stack_task = _stack_task, None
    if task is not None:
        task.cancel()
    _stack_rt["fade"] = None
    _stack_rt["following"] = False


STACK_FROM_ANY = object()       # _cue_stack_go(expect_from=...): the caller didn't say


def stack_expect_from(body: dict, cues: list | None):
    """Which cue a GO or Back says it was pressed on. Returns
    (expected, error): expected is a cue id, None for "not on a cue", or
    STACK_FROM_ANY when the caller didn't say. Pure.

    ``from`` is Show mode's: a cue id, null before the first cue.
    ``from_cue`` is the agents' (#468): a cue number or id as they read it
    in the stack, or "none". *cues* is None for a stack that doesn't exist:
    that is the GO's own 404 to give."""
    if "from" in body:
        return body["from"], None
    ref = body.get("from_cue")
    if ref is None or str(ref).strip() == "":
        return STACK_FROM_ANY, None
    if str(ref).strip().lower() == "none":
        return None, None
    if cues is None:
        return STACK_FROM_ANY, None
    index = cue_stack.find_cue_index(cues, ref)
    if index is None:
        return STACK_FROM_ANY, f"from_cue: no cue {ref} in this stack"
    return cues[index]["id"], None


def stack_from_mismatch(expected_from, current_id) -> bool:
    """Whether a GO or Back that says which cue it was pressed on
    (*expected_from*: a cue id, or None for "before the first cue") no longer
    matches the cue the stack is on. Pure."""
    if expected_from is STACK_FROM_ANY:
        return False
    return (None if expected_from is None else str(expected_from)) != (None if current_id is None else str(current_id))


def _cue_stack_go(stack_ref, direction: str = "next", cue_ref=None, *, expect_from=STACK_FROM_ANY,
                  resume_only: bool = False) -> tuple[dict, str | None, int]:
    """GO (direction "next"), Back ("back") or jump (cue_ref given).
    Returns (state, error, http_status). One move at a time (#454).

    A press that waited behind another move while a blackout came in is
    dropped with 409: the blackout is the later word, and a GO pressed after
    it (which sees the blackout already) still runs (#457)."""
    seen = _blackout_seq
    with _stack_move_lock:
        if _blackout_seq != seen:
            return _cue_stack_state(), "A blackout came in before this move ran: nothing moved", 409
        return _cue_stack_go_locked(stack_ref, direction, cue_ref, expect_from=expect_from,
                                    resume_only=resume_only, blackout_seen=seen)


def _cue_stack_stay_dark(blackout_seen: int) -> bool:
    """Whether a blackout landed while this move waited on QLC+. If so the
    blackout runs again, over whatever the move started since (an effect,
    audio react, a timeline), and the move must not start its fade (#457)."""
    if _blackout_seq == blackout_seen:
        return False
    _do_blackout(None)
    return True


def _cue_stack_go_locked(stack_ref, direction, cue_ref, *, expect_from, resume_only, blackout_seen):
    """The move itself, under _stack_move_lock. See _cue_stack_go.

    GO and Back step from wherever the stack is, so the same press arriving
    twice (the first answer lost, the operator pressing again) moved two
    cues. A caller that passes *expect_from* (the id of the cue it was
    showing as current, None for none) is refused with 409 when the stack
    has already moved on; the state in the answer shows where it is.
    *resume_only*: a jump to the current cue to carry its paused timeline on
    never restarts a timeline that is already running."""
    global _stack_task
    _, stack = _find_cue_stack(stack_ref)
    if stack is None:
        return _cue_stack_state(), f"Cue stack not found: {stack_ref}", 404
    cues = stack.get("cues", [])
    if not cues:
        return _cue_stack_state(), "This cue stack has no cues", 400
    rt = _stack_rt
    same_stack = rt["stack_id"] == stack["id"]
    if expect_from is not STACK_FROM_ANY:
        state = _cue_stack_state()
        shown = (state["current"] or {}).get("id") if same_stack else None
        if stack_from_mismatch(expect_from, shown):
            return state, "The show has already moved on from that cue", 409
    current = None
    if same_stack and rt["cue_id"] is not None:
        current = cue_stack.find_cue_index(cues, rt["cue_id"])
    if cue_ref is not None:
        index = cue_stack.find_cue_index(cues, cue_ref)
        if index is None:
            return _cue_stack_state(), f"No cue {cue_ref} in {stack['name']}", 404
    else:
        index = cue_stack.step_index(len(cues), current, direction)
        if index is None:
            msg = "Already on the last cue" if direction == "next" else "Already on the first cue"
            return _cue_stack_state(), msg, 409
    cue = cues[index]
    if cue_stack.timeline_ref(cue) is not None:
        on_current = current == index and cue_ref is not None
        # Only show mode says which cue it shows (from). Its jump to that same
        # cue is Restore or RESUME: carry the timeline on, never start it (and
        # its song) again from the top, even from a page loaded before Restore
        # said so itself (#423).
        return _cue_stack_go_timeline(stack, index, cue, resume=on_current,
                                      resume_only=resume_only or (on_current and expect_from is not STACK_FROM_ANY),
                                      blackout_seen=blackout_seen)
    target = _cue_look_values(cue)
    if not target:
        number = cue_stack.format_cue_number(cue["number"])
        return _cue_stack_state(), f"Cue {number} has no look: {_cue_look_label(cue)}", 400

    _cue_stack_cancel()
    _look_cancel()                     # a scene still fading in would fight the cue
    _cue_stack_leave_timeline()
    rt["run"] += 1
    rt["origin"] = _effect_origin()
    rt.update(stack_id=stack["id"], index=index, cue_id=cue["id"], blackout=False, fired=rt.get("fired", 0) + 1)
    _before_blackout(blackout_seen, _cue_stack_effects, cue)
    if _cue_stack_stay_dark(blackout_seen):
        # The stack is on the new cue with nothing running, as a blackout
        # just after the move would have left it.
        return _cue_stack_state(), None, 200
    _stack_task = _qlc_submit(_run_cue_stack_fade_async(rt["run"], cue, target))
    _emit_cue_stack_state()
    return _cue_stack_state(), None, 200


def _cue_list_length_ms(cl: dict) -> int:
    """How long a timeline runs: its last cue, its song or its last fade,
    whichever ends later."""
    song_ms = _waveform_duration_ms(cl["id"]) if cl.get("audio_file") else None
    return cue_stack.timeline_length_ms(cl.get("duration_ms", 0),
                                        song_ms and song_ms + _cue_list_audio_offset(cl),
                                        _cue_fades_end_ms(cl.get("cues") or [], _scene_fade_lookup()))


# A scene cue with no fade of its own fades for the scene's QLC+ fade-in.
# Only scene cues this close to the end are looked up for the run's length:
# an earlier one would need a fade longer than this to matter.
SCENE_FADE_LOOKUP_WINDOW_MS = 60_000


def _scene_fade_lookup():
    """ref -> the scene's own fade-in (ms), cached for one use."""
    cache: dict = {}

    def lookup(ref):
        key = str(ref)
        if key not in cache:
            try:
                scene = _find_scene_element(ref) if ref not in (None, "") else None
                cache[key] = _scene_fade_in_ms(scene) if scene is not None else 0
            except Exception as exc:          # no workspace yet: no fade to count, the cue still fires
                print(f"[cue-list] couldn't read scene {ref!r}'s fade: {type(exc).__name__}: {exc}")
                cache[key] = 0
        return cache[key]
    return lookup


def _cue_fade_ms(cue: dict, scene_fade=None, effect_list=None) -> int:
    """How long a cue takes to land after it fires (ms): a scene's or
    palette's fade (a scene with none of its own fades for the scene's
    fade-in, via *scene_fade(ref)*), an effect cue's fade (with none of its
    own, the effect's fade_in_ms / fade_out_ms; a stop of all effects, the
    longest fade-out of those running), or a brightness fade's duration.
    0 for everything else, or a fade that can't be read. *effect_list*: the
    saved effects, when the caller has them loaded."""
    action = cue.get("action")
    params = cue.get("parameters") or {}
    if action in ("apply_palette", "activate_scene", "start_effect", "stop_effect"):
        raw = params.get("fade_ms", params.get("fade"))
        if raw not in (None, ""):
            return min(_parse_time_ms(raw) or 0, cue_stack.MAX_TIME_MS)
        if action == "activate_scene" and scene_fade is not None:
            return scene_fade(params.get("scene") or params.get("name") or params.get("id"))
        if action in ("start_effect", "stop_effect"):
            return _effect_cue_default_fade(action, params, effect_list)
        return 0
    if action == "fade":
        try:
            seconds = float(params.get("duration", "3"))
        except (TypeError, ValueError):
            seconds = 3.0
        if not math.isfinite(seconds):
            seconds = 3.0
        return int(min(FADE_MAX_S, max(0.0, seconds)) * 1000)
    return 0


def _effect_cue_default_fade(action: str, params: dict, effect_list=None, open_refs=None) -> int:
    """An effect cue's fade when it gives none: the effect's own fade_in_ms
    (a start) or fade_out_ms (a stop). A stop of all effects: the longest
    fade-out of *open_refs* (effects the timeline has started), or with
    None, of those running now."""
    ref = params.get("effect") or params.get("name") or params.get("id")
    key = "fade_in_ms" if action == "start_effect" else "fade_out_ms"
    if action == "stop_effect" and ref in (None, "", "all"):
        if open_refs is None:
            return max((int(r["effect"].get(key) or 0) for r in _fx_running.values()), default=0)
        refs = list(open_refs)
    else:
        refs = [ref]
    if effect_list is None:
        effect_list = _load_effects()["effects"]
    found = [effects.find(effect_list, r) for r in refs]
    return min(max((int(e.get(key) or 0) for e in found if e), default=0), cue_stack.MAX_TIME_MS)


def _cue_fades_end_ms(cues: list, scene_fade=None) -> int:
    """When the last fade in a timeline lands: the latest at_ms + fade. A
    stop of all effects with no fade of its own lands when the slowest
    effect the timeline started before it has faded out."""
    last = max((c.get("at_ms") or 0 for c in cues), default=0)
    out = 0
    effect_list = None
    open_refs: list = []
    for cue in cues:
        at = cue.get("at_ms") or 0
        near_end = at >= last - SCENE_FADE_LOOKUP_WINDOW_MS
        action = cue.get("action")
        params = cue.get("parameters") or {}
        if action in ("start_effect", "stop_effect") and effect_list is None:
            effect_list = _load_effects()["effects"]
        ref = params.get("effect") or params.get("name") or params.get("id")
        no_fade = params.get("fade_ms", params.get("fade")) in (None, "")
        if action == "stop_effect" and ref in (None, "", "all") and no_fade:
            fade = _effect_cue_default_fade(action, params, effect_list, open_refs)
        else:
            fade = _cue_fade_ms(cue, scene_fade if near_end else None, effect_list)
        out = max(out, at + fade)
        if action == "start_effect" and ref not in (None, ""):
            open_refs.append(ref)
        elif action == "stop_effect":
            open_refs = [] if ref in (None, "", "all") else [r for r in open_refs if str(r).lower() != str(ref).lower()]
    return out


def _late_action(action_data: dict, late_ms: float, scene_fade=None) -> dict:
    """A cue fired *late_ms* after its time (a start or a jump part-way in):
    its fade runs only for what's left of it, so the look lands when it
    would have, and a fade that would be over by now is a snap."""
    action = action_data.get("action")
    if late_ms <= 0 or action not in ("apply_palette", "activate_scene", "start_effect", "stop_effect", "fade"):
        return action_data
    fade = _cue_fade_ms(action_data, scene_fade)
    left = max(0, int(fade - late_ms))
    params = dict(action_data.get("parameters") or {})
    if action == "fade":
        params["duration"] = left / 1000
    else:
        params.pop("fade", None)
        params["fade_ms"] = left
    return {**action_data, "parameters": params}


def _cue_stack_go_timeline(stack: dict, index: int, cue: dict, *, resume: bool = False, resume_only: bool = False,
                           blackout_seen: int | None = None):
    """GO on a cue that runs a timeline: start it from the top (its own
    timing, effects and song), and follow on when it ends if the cue says so.
    A jump to the current cue while its timeline is paused (a blackout, a
    resume after a restart) carries on from where it was instead."""
    global _stack_task
    rt = _stack_rt
    number = cue_stack.format_cue_number(cue["number"])
    _, cl = _find_cue_list(cue_stack.timeline_ref(cue))
    if cl is None:
        return _cue_stack_state(), f"Cue {number}: {_cue_look_label(cue)}", 404
    if not cl.get("cues"):
        return _cue_stack_state(), f"Cue {number}: the timeline {cl['name']} has no cues", 400
    tl = rt.get("timeline")
    mine = bool(tl) and tl["cue_id"] == cue["id"]
    ended = mine and _timeline_played_out(tl)
    live = mine and not ended and _active_cue_lists.get(cl["id"]) is tl["entry"]
    if resume and live and tl["entry"]["clock"]["paused"]:
        _cue_stack_cancel()
        _cue_list_transport(cl["id"], "resume")
        rt["run"] += 1
        rt["blackout"] = False
        _stack_task = _qlc_submit(_run_cue_stack_timeline_async(rt["run"], cue, tl["entry"], tl["length_ms"]))
        _emit_cue_stack_state()
        return _cue_stack_state(), None, 200
    if resume and resume_only and live:
        # Already carried on (this is the press's second arrival): leave it running.
        return _cue_stack_state(), None, 200
    if resume and resume_only:
        # Played to its end, or stopped while it was paused: carrying on is no
        # longer possible, and starting its song again from the top is not
        # what was pressed.
        how = "has played to its end" if ended else "has stopped"
        return _cue_stack_state(), f"Cue {number}: its timeline {how}. GO starts the next cue", 409

    _cue_stack_cancel()
    _look_cancel()
    _cue_stack_leave_timeline()
    rt["run"] += 1
    rt["origin"] = _effect_origin()
    rt.update(stack_id=stack["id"], index=index, cue_id=cue["id"], blackout=False, fired=rt.get("fired", 0) + 1)
    _before_blackout(blackout_seen, _cue_stack_effects, cue)
    if blackout_seen is not None and _cue_stack_stay_dark(blackout_seen):
        return _cue_stack_state(), None, 200        # on the cue, its timeline not started
    _go_cue_list(cl, 0)
    _cue_stack_attach_timeline(cue, cl, _active_cue_lists.get(cl["id"]))
    if blackout_seen is not None and _cue_stack_stay_dark(blackout_seen):
        return _cue_stack_state(), None, 200        # started, and paused dark by the blackout
    _emit_cue_stack_state()
    return _cue_stack_state(), None, 200


def _timeline_played_out(tl: dict) -> bool:
    """Whether the stack's timeline has reached its end (it may still be in
    _active_cue_lists for a tick, or waiting out the cue's follow)."""
    entry = tl["entry"]
    clock = entry.get("clock")
    length = entry.get("end_ms") or tl["length_ms"]
    return bool(clock) and bool(length) and cue_transport.position(clock, _transport_now()) >= length


def _cue_stack_attach_timeline(cue: dict, cl: dict, entry: dict | None) -> None:
    """Tie a running timeline to the current stack cue and start the task
    that follows on at its end (hub side)."""
    global _stack_task
    if entry is None:
        return
    length = _cue_list_length_ms(cl)
    _stack_rt["timeline"] = {
        "cue_id": cue["id"], "cue_list_id": cl["id"], "name": cl["name"], "cue_count": len(cl.get("cues") or []),
        "length_ms": length, "entry": entry,
        "effects": cue_stack.timeline_effects(cl.get("cues")),
        "audio_react": cue_stack.timeline_uses_audio_react(cl.get("cues")),
    }
    _stack_task = _qlc_submit(_run_cue_stack_timeline_async(_stack_rt["run"], cue, entry, length))


def _cue_stack_leave_timeline() -> None:
    """The stack moves on from a timeline cue: stop the timeline (if it is
    still that run) and the effects and audio react it started, so one song's
    lighting doesn't run on under the next."""
    tl, _stack_rt["timeline"] = _stack_rt.get("timeline"), None
    if not tl:
        return
    entry = tl["entry"]
    if _active_cue_lists.get(tl["cue_list_id"]) is entry:
        _stop_cue_list(tl["cue_list_id"])
    entry["stopped"] = True
    running = [r["effect"] for r in _fx_running.values()]
    for ref in tl["effects"]:
        effect = effects.find(running, ref)
        if effect is not None:
            _fx_stop(effect["id"])
    if tl["audio_react"] and _audio_react:
        _stop_audio_react()


CUE_STACK_TIMELINE_TICK_S = 0.1


async def _run_cue_stack_timeline_async(run: int, cue: dict, entry: dict, length_ms: int) -> None:
    """Watch a timeline a stack cue started (on the QLC+ loop) and run the
    cue's follow once it has played to its end. Its clock is the timeline's
    own, so a pause or a seek moves the end too. A hand stop (or the same
    timeline started again elsewhere) ends the watch with no follow.
    Plain dict reads only: no green primitives here."""
    rt = _stack_rt
    try:
        while True:
            if rt["run"] != run or entry.get("stopped"):
                return
            clock = entry.get("clock")
            pos = cue_transport.position(clock, _transport_now()) if clock else 0
            length_ms = entry.get("end_ms") or length_ms     # a save can move the end
            if pos >= length_ms:
                break
            left = (length_ms - pos) / 1000
            await asyncio.sleep(max(0.01, min(CUE_STACK_TIMELINE_TICK_S, left)))
        if cue["follow_ms"] is not None and rt["run"] == run:
            rt["following"] = True
            _call_on_hub(_emit_cue_stack_state)
            await asyncio.sleep(cue["follow_ms"] / 1000)
            rt["following"] = False
            if rt["run"] == run:
                # After the timeline's own queued cues, as when one queue
                # carried both: the follow goes through the list's lane, which
                # hands it on to the stack's.
                tl = rt.get("timeline") or {}
                _call_on_hub_in_order(("cue_list", tl.get("cue_list_id")), _call_on_hub_in_order,
                                      "cue_stack", _cue_stack_follow, run)
                return
        _call_on_hub(_emit_cue_stack_state)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[cue-stack] timeline watch error: {type(exc).__name__}: {exc}")


def _cue_stack_effects(cue: dict) -> None:
    """A cue's effect triggers (#146): stop first, then start, so a cue can
    swap one effect for another. A missing effect is logged, not fatal."""
    stop = cue.get("effects_stop")
    if stop == "all":
        _fx_stop(None, fade_ms=None)              # each effect with its own fade-out
    else:
        for ref in stop or []:
            _fx_stop(ref, fade_ms=None)
    for ref in cue.get("effects_start") or []:
        try:
            _fx_start(ref, None)
        except EffectError as e:
            print(f"[cue-stack] cue {cue.get('number')}: {e}")
    # Audio react (stop, then start, as effects): the look underneath comes
    # back before the cue fades to its own.
    if cue.get("audio_react_stop") and _audio_react:
        _stop_audio_react()
    if cue.get("audio_react"):
        err = _cue_audio_react(cue["audio_react"])
        if err:
            print(f"[cue-stack] cue {cue.get('number')}: audio react: {err}")


@_stack_move
def _cue_stack_release() -> dict:
    """Stop any fade or follow and forget the position. Output stays as it is."""
    _cue_stack_cancel()
    _cue_stack_leave_timeline()
    _stack_rt["run"] += 1
    _stack_rt.update(stack_id=None, index=None, cue_id=None, blackout=False)
    _emit_cue_stack_state()
    return _cue_stack_state()


def _cue_stack_body_cues(body, existing=None):
    """Validate a cues array from a request. Returns (cues, error_response).
    *existing*: the cues the array replaces, whose "ext" it keeps unless it
    says otherwise (cue_stack.keep_ext)."""
    cues, errors = cue_stack.normalize_cues(body.get("cues"), _parse_time_ms)
    if errors:
        first = errors[0]
        return None, (jsonify({"success": False, "error": first["error"], "cue_errors": errors}), 400)
    _link_cue_palettes(cues)
    err = _link_cue_timelines(cues)
    if err:
        return None, (jsonify({"success": False, "error": err}), 400)
    if existing:
        cue_stack.keep_ext(cues, body["cues"], existing)
    return cues, None


def _link_cue_timelines(cues: list) -> str | None:
    """Store a timeline cue's timeline by id, so renaming the timeline keeps
    the cue. A timeline that doesn't exist is an error."""
    stored = None
    for cue in cues:
        ref = cue_stack.timeline_ref(cue)
        if ref is None:
            continue
        if stored is None:
            stored = _load_cue_lists()["cue_lists"]
        found = id_then_name(stored, ref)
        if found is None:
            return f"Cue {cue_stack.format_cue_number(cue['number'])}: timeline not found: {ref}"
        cue["look"]["cue_list"] = str(found["id"])
        if not cue.get("label"):
            cue["label"] = found["name"][:cue_stack.MAX_TEXT]
    return None


@app.route("/api/cue_stacks", methods=["GET"])
def list_cue_stacks():
    """All cue stacks, without their cues. ?colors=1 adds "colors" to each:
    the main colour of each cue's look, in cue order (null for a dark cue),
    for the swatch pickers."""
    data = _cue_stacks_view()
    out = [{"id": s["id"], "name": s["name"], "description": s.get("description", ""),
            "cue_count": len(s.get("cues", []))} for s in data["stacks"]]
    if request.args.get("colors"):
        try:
            fixtures = get_workspace_fixtures()
        except Exception:       # noqa: BLE001
            fixtures = []
        for row, stack in zip(out, data["stacks"], strict=True):
            row["colors"] = [_dominant_color(_cue_colors(c, fixtures)) for c in stack.get("cues", [])]
    return jsonify({"cue_stacks": out, "state": _cue_stack_state()})


@app.route("/api/cue_stacks/active", methods=["GET"])
def cue_stack_active():
    """The active stack's position, current and next cue and any running fade."""
    return jsonify(_cue_stack_state())


@app.route("/api/cue_stacks", methods=["POST"])
def create_cue_stack():
    """Create a cue stack.

    Body: {"name": "Act 1", "description": "", "cues": [
             {"number": 1, "label": "Preset", "scene": "Lights ON", "fade": "3s"},
             {"number": 2, "look": {"scene_id": "16"}, "fade_ms": 5000, "follow": "2s"}]}
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "Body must be a JSON object"}), 400
    err = cue_stack.text_error(body)
    if err:
        return jsonify({"success": False, "error": err}), 400
    name = str(body.get("name") or "").strip()
    if not name:
        return jsonify({"success": False, "error": "name is required"}), 400
    if "/" in name:
        return _name_slash_response()
    data = _load_cue_stacks()
    if any(s["name"].lower() == name.lower() for s in data["stacks"]):
        return jsonify({"success": False, "error": f"A cue stack called {name} already exists"}), 409
    cues = []
    if body.get("cues") is not None:
        cues, err = _cue_stack_body_cues(body)
        if err:
            return err
    stack = {"id": data["next_id"], "name": name,
             "description": str(body.get("description") or "").strip(), "cues": cues}
    data["next_id"] += 1
    data["stacks"].append(stack)
    _save_cue_stacks(data)
    _emit("cue_stack_modified", {"id": stack["id"], "action": "created"})
    return jsonify({"success": True, "cue_stack": _serialize_cue_stack(stack)})


@app.route("/api/cue_stacks/<stack_ref>", methods=["GET"])
def describe_cue_stack(stack_ref):
    stack = _find_cue_stack_ro(stack_ref)
    if stack is None:
        return jsonify({"success": False, "error": f"Cue stack not found: {stack_ref}"}), 404
    return jsonify({"success": True, "cue_stack": _serialize_cue_stack(stack), "state": _cue_stack_state()})


@app.route("/api/cue_stacks/<stack_ref>", methods=["PATCH"])
def update_cue_stack(stack_ref):
    """Rename, re-describe, or replace the whole cues array (ids are kept, so
    the position survives renumbering)."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "Body must be a JSON object"}), 400
    data, stack = _find_cue_stack(stack_ref)
    if stack is None:
        return jsonify({"success": False, "error": f"Cue stack not found: {stack_ref}"}), 404
    stale = _stale_cues_response(body, stack.get("cues", []), "cue_stack", lambda: _serialize_cue_stack(stack))
    if stale:
        return stale
    err = cue_stack.text_error(body)
    if err:
        return jsonify({"success": False, "error": err}), 400
    if "name" in body:
        name = str(body.get("name") or "").strip()
        if not name:
            return jsonify({"success": False, "error": "name can't be empty"}), 400
        if "/" in name:
            return _name_slash_response()
        if any(s is not stack and s["name"].lower() == name.lower() for s in data["stacks"]):
            return jsonify({"success": False, "error": f"A cue stack called {name} already exists"}), 409
        stack["name"] = name
    if "description" in body:
        stack["description"] = str(body.get("description") or "").strip()
    if "cues" in body:
        cues, err = _cue_stack_body_cues(body, stack.get("cues"))
        if err:
            return err
        stack["cues"] = cues
    _save_cue_stacks(data)
    _emit("cue_stack_modified", {"id": stack["id"], "action": "updated"})
    return jsonify({"success": True, "cue_stack": _serialize_cue_stack(stack), "state": _cue_stack_state()})


@app.route("/api/cue_stacks/<stack_ref>", methods=["DELETE"])
def delete_cue_stack(stack_ref):
    data, stack = _find_cue_stack(stack_ref)
    if stack is None:
        return jsonify({"success": False, "error": f"Cue stack not found: {stack_ref}"}), 404
    with _stack_move_lock:             # the check and the release are one move
        if _stack_rt["stack_id"] == stack["id"]:
            _cue_stack_release()
    data["stacks"] = [s for s in data["stacks"] if s["id"] != stack["id"]]
    _save_cue_stacks(data)
    _emit("cue_stack_modified", {"id": stack["id"], "action": "deleted"})
    return jsonify({"success": True, "deleted": {"id": stack["id"], "name": stack["name"]}})


@app.route("/api/cue_stacks/<stack_ref>/record", methods=["POST"])
def record_cue(stack_ref):
    """Add a cue holding what the rig is showing now.

    Body (all optional): {"number": 4, "label": "", "note": "", "fade": "3s",
                          "groups": ["front"],   # default: every fixture
                          "values": {"1": 255}}  # levels edited blind instead of the output
    Recording onto an existing number replaces that cue's look and keeps its
    other settings unless given.
    """
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "Body must be a JSON object"}), 400
    data, stack = _find_cue_stack(stack_ref)
    if stack is None:
        return jsonify({"success": False, "error": f"Cue stack not found: {stack_ref}"}), 404
    groups = [g for g in (body.get("groups") or []) if isinstance(g, str)] or None
    channels = []
    for fixture in _target_fixtures(groups):
        channels.extend(_absolute_channel(fixture, off) for off in range(int(fixture.get("channels", 0))))
    if not channels:
        return jsonify({"success": False, "error": "No fixtures to record"}), 400
    blind, err = _blind_values(body.get("values"))
    if err:
        return jsonify({"success": False, "error": err}), 400
    live = blind if blind is not None else get_current_channel_values(max(channels))
    values = {str(ch): int(live.get(ch, 0)) for ch in channels}
    # Reading the output waits on QLC+ and lets other requests run. Load the
    # stacks again so an edit saved meanwhile isn't written over.
    data, stack = _find_cue_stack(stack_ref)
    if stack is None:
        return jsonify({"success": False, "error": f"Cue stack not found: {stack_ref}"}), 404
    cues = stack.get("cues", [])
    number = body.get("number") if body.get("number") not in (None, "") else cue_stack.next_number(cues)
    existing_i = cue_stack.find_cue_index(cues, cue_stack.parse_cue_number(number))
    base = dict(cues[existing_i]) if existing_i is not None else {"fade_ms": 3000}
    for alias in ("fade", "fade_out", "delay", "follow"):
        if alias in body:          # "fade": "5s" in the body beats the old fade_ms
            base.pop(f"{alias}_ms", None)
    settable = ("label", "note", "fade", "fade_ms", "fade_out", "fade_out_ms",
                "delay", "delay_ms", "follow", "follow_ms", "ext")
    raw = {**base, **{k: v for k, v in body.items() if k in settable},
           "number": number, "look": {"values": values}}
    cue, err = cue_stack.normalize_cue(raw, _parse_time_ms)
    if err:
        return jsonify({"success": False, "error": err}), 400
    if existing_i is not None:
        cue["id"] = cues[existing_i]["id"]
        cues[existing_i] = cue
    else:
        cues.append(cue)
    stack["cues"] = sorted(cues, key=lambda c: c["number"])
    _save_cue_stacks(data)
    _emit("cue_stack_modified", {"id": stack["id"], "action": "recorded"})
    return jsonify({"success": True, "cue": cue_stack.public_cue(cue), "replaced": existing_i is not None,
                    "cue_stack": _serialize_cue_stack(stack)})


@app.route("/api/cue_stacks/<stack_ref>/go", methods=["POST"])
def cue_stack_go(stack_ref):
    """GO: fade to the next cue. With {"cue": 12} (number or id), jump to it."""
    body = request.get_json(silent=True) or {}
    body = body if isinstance(body, dict) else {}
    cue_ref = body.get("cue")
    expect_from, bad_from = stack_expect_from(body, (_find_cue_stack(stack_ref)[1] or {}).get("cues"))
    if bad_from:
        return jsonify({"success": False, "error": bad_from, "state": _cue_stack_state()}), 400
    state, err, status = _cue_stack_go(stack_ref, "next", cue_ref=cue_ref if cue_ref not in (None, "") else None,
                                       expect_from=expect_from,
                                       resume_only=body.get("resume") is True)
    if err:
        return jsonify({"success": False, "error": err, "state": state}), status
    return jsonify({"success": True, "state": state})


@app.route("/api/cue_stacks/<stack_ref>/back", methods=["POST"])
def cue_stack_back(stack_ref):
    """Back: fade to the previous cue, using that cue's fade time."""
    body = request.get_json(silent=True) if request.data else None
    body = body if isinstance(body, dict) else {}
    expect_from, bad_from = stack_expect_from(body, (_find_cue_stack(stack_ref)[1] or {}).get("cues"))
    if bad_from:
        return jsonify({"success": False, "error": bad_from, "state": _cue_stack_state()}), 400
    state, err, status = _cue_stack_go(stack_ref, "back", expect_from=expect_from)
    if err:
        return jsonify({"success": False, "error": err, "state": state}), status
    return jsonify({"success": True, "state": state})


@app.route("/api/cue_stacks/<stack_ref>/release", methods=["POST"])
def cue_stack_release(stack_ref):
    """Stop fades and follows and clear the position; the lights stay as they are."""
    _, stack = _find_cue_stack(stack_ref)
    if stack is None:
        return jsonify({"success": False, "error": f"Cue stack not found: {stack_ref}"}), 404
    with _stack_move_lock:             # the check and the release are one move
        if _stack_rt["stack_id"] not in (None, stack["id"]):
            return jsonify({"success": False, "error": f"{stack['name']} isn't the active cue stack",
                            "state": _cue_stack_state()}), 409
        return jsonify({"success": True, "state": _cue_stack_release()})


# ---------------------------------------------------------------------------
# Effects (#146) — see effects.py
# ---------------------------------------------------------------------------
#
# Saved, named effects (dimmer wave/pulse, rainbow, two-colour fade) that
# run on top of the look. One task on the QLC+ loop renders every running
# effect each frame and writes only the channels that changed.
#
# Threading: the hub replaces _fx_running wholesale to start or stop an
# effect, and the runner reads it each frame. _fx_base is the look under
# the effects ({channel: level}); hub writes through set_channel_values()
# and cue stack fade frames update it (instead of writing those channels),
# so a cue changes the look underneath and the effect keeps moving on top.
# Plain dict reads and single-key writes only: no green primitives on the
# loop thread.

EFFECTS_FILE = WORKSPACE_DIR / "effects.json"
EFFECTS_FRAME_S = 0.04            # 25 frames a second, like the audio effects

_fx_running: dict = {}            # effect id -> {"effect", "plan", "channels", "started"}
_fx_base: dict = {}               # channel -> level underneath the running effects
_fx_task = None
_fx_taps: list = []
_fx_tap_bpm: float | None = None
# Every running effect at ½×, 2× and so on, for busking. Swapped whole; the
# runner re-anchors to the beat when "gen" changes, so a change lands on a
# beat instead of jumping mid-cycle.
_fx_speed: dict = {"multiplier": 1.0, "gen": 0}


def _load_effects() -> dict:
    try:
        data = json.loads(EFFECTS_FILE.read_text())
    except json.JSONDecodeError:
        _quarantine_corrupt(EFFECTS_FILE)
        return {"effects": [], "next_id": 1}
    except OSError:
        return {"effects": [], "next_id": 1}
    if not isinstance(data, dict) or not isinstance(data.get("effects"), list):
        return {"effects": [], "next_id": 1}
    data.setdefault("next_id", max((e.get("id", 0) for e in data["effects"]), default=0) + 1)
    return data


def _save_effects(data: dict) -> None:
    EFFECTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(EFFECTS_FILE, json.dumps(data, indent=2))


def _fx_plan(effect: dict) -> tuple[list, set]:
    """The effect's fixtures in spread order, and the channels it writes."""
    fixtures = get_workspace_fixtures()
    ids = set(effect.get("fixtures") or [])
    if effect.get("groups"):
        ids |= {int(f["id"]) for f in _target_fixtures(effect["groups"])}
    if ids:
        fixtures = [f for f in fixtures if int(f["id"]) in ids]
    positions = (_load_stage_layout() or {}).get("positions") or {}
    ordered = effects.order_fixtures(fixtures, positions, effect["order"], effect["reverse"])
    sources = _fx_cycle_sources(effect) if effect["type"] == "color_cycle" else None
    plan, channels = [], set()
    for f in ordered:
        fx = audio_react.plan_fixture(_fixture_roles(f), lambda off, f=f: _absolute_channel(f, off))
        fx["id"] = int(f["id"])
        if sources is not None and fx["rgb"]:
            fx["cycle"] = effects.cycle_colors_for(fx["rgb"], sources)
            if len(fx["cycle"]) < 2:
                continue
            if effect.get("mode") == "random":
                fx.update(effects.random_cycle(fx["cycle"], effect.get("seed"), fx["id"]))
        if effect["type"] in effects.DIMMER_TYPES:
            chans = [fx["dimmer"]] if fx["dimmer"] else fx["brightness"]
            if not chans:
                continue
        else:
            if not fx["rgb"]:
                continue
            chans = list(fx["rgb"])
        plan.append(fx)
        channels.update(chans)
    return plan, channels


def _fx_cycle_sources(effect: dict) -> list:
    """A colour cycle's colours in order: (r, g, b) tuples, or for palettes
    {"values", "swatch"} so each fixture can take its own levels. Palettes
    that no longer exist, or that set no RGB colour anywhere, are skipped."""
    if not effect.get("palettes"):
        return [effects._hex(c) for c in effect.get("colors") or [] if effects._hex(c)]
    rgb_plans = []
    for f in get_workspace_fixtures():
        fx = audio_react.plan_fixture(_fixture_roles(f), lambda off, f=f: _absolute_channel(f, off))
        if fx["rgb"]:
            rgb_plans.append(fx["rgb"])
    found, _missing = _resolve_palettes(effect["palettes"])
    sources = []
    for p in found:
        swatch = effects.palette_swatch(p.get("values") or {}, rgb_plans)
        if swatch is not None:
            sources.append({"values": p.get("values") or {}, "swatch": swatch})
    return sources


def _fx_audio_bpm() -> float | None:
    try:
        return _audio_engine.bpm_snapshot() or None
    except Exception:
        return None


# How far ahead of the beat clock the lights render, to make up for the
# time between the music and the lights: the mic and capture buffer on the
# way in, then the frame, QLC+ and the wireless DMX on the way out. An
# estimate (not yet measured on the rig, #226); set AUDIO_BEAT_LEAD_MS to tune.
try:
    FX_BEAT_LEAD_S = max(-0.5, min(0.5, float(os.environ.get("AUDIO_BEAT_LEAD_MS", "50")) / 1000.0))
except ValueError:
    FX_BEAT_LEAD_S = 0.05

def _fx_clock() -> float:
    """The time effects, tap tempo and the mic's beat clock are measured on:
    seconds that only go forward at one rate. Not the wall clock: the Pi has
    no RTC, so NTP steps it by minutes or hours some time after a cold boot,
    and on the wall clock that step finished every running fade at once and
    threw effects and chases off the beat (or, stepping back, froze them
    until the clock caught up). The mic's capture thread stamps its beat
    clock with the same call (audio_engine.py)."""
    return time.monotonic()


# Tap tempo's beat clock: the taps give the phase as well as the tempo.
_fx_tap_clock = beat_clock.BeatClock(min_bpm=effects.MIN_BPM, max_bpm=effects.MAX_BPM)


# What sets the tempo (tempo_sources.py). Off until someone picks an order on
# the Audio tab; then effects on tap or audio tempo, and audio-tempo chases,
# all follow its clock. The sources and routes are in "Tempo sources" below.
_tempo = tempo_sources.SharedTempo(lambda: _tempo_source_list())


def _fx_follows(effect: dict) -> bool:
    """Whether the effect's speed follows a tempo that can change under it."""
    return effect["speed"]["mode"] in ("tap", "audio")


def _fx_tempos() -> tuple[float | None, float | None]:
    """The (tap, audio) BPM effects follow: the shared clock's for both when
    there is one."""
    shared = _tempo.following()
    if shared is None:
        return _fx_tap_bpm, _fx_audio_bpm()
    bpm = shared.bpm or None
    return bpm, bpm


def _fx_beat(effect: dict, now: float, shared: beat_clock.BeatClock | None = None) -> float | None:
    """The beat position an effect follows now, or None to run free at its
    tempo: the mic's beat clock for "audio" speed (once it has a tempo, and
    it coasts through quiet passages), the taps' for "tap", and the *shared*
    clock for either when there is one."""
    mode = effect["speed"]["mode"]
    if shared is not None and _fx_follows(effect):
        return beat_clock.position_at(shared.snapshot(), now)
    if mode == "audio":
        try:
            snap, _conf = _audio_engine.beat_snapshot()
        except Exception:
            return None
        return beat_clock.position_at(snap, now + FX_BEAT_LEAD_S)
    if mode == "tap" and _fx_tap_bpm:
        return beat_clock.position_at(_fx_tap_clock.snapshot(), now)
    return None


EFFECTS_IDLE_S = 0.25             # how often an idle runner looks for new effects


async def _run_effects_async() -> None:
    """Render every running effect. Once started it stays up and idles when
    nothing runs, so a quick stop-then-start can never find a runner that's
    on its way out."""
    last_sent: dict = {}
    cycles: dict = {}
    anchors: dict = {}   # eid → where its cycles count from on a beat clock
    clocks: dict = {}    # eid → the shared clock its anchor is on, None for its own
    last_t = _fx_clock()
    resend_gen = _output_resend_gen
    speed_gen = _fx_speed["gen"]
    write_fails = _WriteFailures("effects")
    try:
        while True:
            now = _fx_clock()
            if resend_gen != _output_resend_gen:   # QLC+ restarted: what we sent is gone
                resend_gen = _output_resend_gen
                last_sent.clear()
            if not _fx_running:
                last_sent.clear()
                cycles.clear()
                anchors.clear()
                clocks.clear()
                last_t = now
                await asyncio.sleep(EFFECTS_IDLE_S)
                continue
            dt, last_t = now - last_t, now
            speed = _fx_speed
            if speed["gen"] != speed_gen:
                speed_gen = speed["gen"]
                anchors.clear()
            mult = speed["multiplier"]
            shared = _tempo.following()
            merged: dict = {}
            faded_out: list = []
            for eid, run in list(_fx_running.items()):
                effect = run["effect"]
                beat = _fx_beat(effect, now, shared)
                # One Chat started keeps to its flash limit while the shared
                # tempo changes under it (_fx_limit).
                limit = run.get("max_cycles") if shared is not None else None
                if clocks.get(eid) is not shared:
                    clocks[eid] = shared
                    anchors.pop(eid, None)
                if beat is not None:
                    # Locked to the beat: cycles count whole beats from the
                    # beat it started on, so pulses land on the music's beats.
                    per = effects.beats_per_cycle(effect, run.get("steps", 1)) / mult
                    if limit is not None:
                        slowed = effects.tempo_divider(shared.bpm / 60.0 / per, limit, run.get("slowed", 1))
                        if slowed != run.get("slowed", 1):
                            anchors.pop(eid, None)
                        run["slowed"] = slowed
                        per *= slowed
                    if eid not in anchors:
                        anchors[eid] = effects.beat_anchor(beat, cycles.get(eid, 0.0), per)
                    target = effects.beat_cycles(beat, anchors[eid], per)
                    cycles[eid] = (target if limit is None
                                   else effects.limited_cycles(cycles.get(eid, 0.0), target, dt, limit))
                else:
                    anchors.pop(eid, None)
                    bpm = effects.bpm_for(effect, *_fx_tempos())
                    cycle_s = effects.cycle_seconds(effect, bpm, run.get("steps", 1)) / mult
                    if limit is not None:
                        cycle_s = max(cycle_s, 1.0 / limit)
                    cycles[eid] = effects.advance_seconds(cycles.get(eid, 0.0), dt, cycle_s)
                frame = effects.frame(effect, run["plan"], _fx_base, cycles[eid])
                if run.get("fade_ms"):
                    frame = effects.fade_in(frame, _fx_base, (now - run["started"]) * 1000 / run["fade_ms"])
                if run.get("stop_ms"):
                    out = (now - run["stop_at"]) * 1000 / run["stop_ms"]
                    frame = effects.fade_out(frame, _fx_base, out)
                    if out >= 1:
                        faded_out.append((eid, run))
                merged.update(frame)
            for gone in [k for k in cycles if k not in _fx_running]:
                cycles.pop(gone)
                anchors.pop(gone, None)
                clocks.pop(gone, None)
            # Forget channels no effect draws any more: the hub has put them
            # back to the look, so an effect that starts on one again must
            # send its first value even if it equals the last one sent here.
            for ch in [ch for ch in last_sent if ch not in merged]:
                del last_sent[ch]
            changed = [(ch, v) for ch, v in sorted(merged.items()) if last_sent.get(ch) != v]
            sent = True
            if changed:
                try:
                    await _qlc_send_commands(_channel_commands(changed))
                    last_sent.update(changed)
                    write_fails.ok()
                except Exception as exc:
                    sent = False
                    write_fails.failed(exc)
            # A fade-out that has landed: the lights show the look underneath,
            # so the stop can finish (on the hub: it swaps _fx_running).
            for eid, run in faded_out if sent else []:
                if not run.get("finishing"):
                    run["finishing"] = True
                    _call_on_hub_in_order("fx", _fx_finish_stop, eid, run)
            await asyncio.sleep(EFFECTS_FRAME_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[effects] error: {type(exc).__name__}: {exc}")


def _fx_ensure_task() -> None:
    global _fx_task
    task = _fx_task
    done = task is None or (hasattr(task, "done") and task.done())
    if done:
        _fx_task = _qlc_submit(_run_effects_async())


class EffectError(ValueError):
    pass


class EffectBlackedOut(EffectError):
    """A full blackout came in while the effect was being started, and wins."""


def _fx_error_status(error: EffectError) -> int:
    """The HTTP status for an effect that couldn't start."""
    if isinstance(error, EffectBlackedOut):
        return 409
    return 404 if "not found" in str(error) else 400


def _fx_limit(run: dict) -> None:
    """Work out how fast *run* may go before it flashes more than whoever
    started it may make it (flash_limits.cycles_limit). Chat's effects are
    checked at the tempo of the moment, and a shared clock can speed up after
    that. Only the shared clock is held to it (_run_effects_async), but it's
    worked out at the start of every such effect: someone may pick an order
    while it runs."""
    if not _fx_follows(run["effect"]):
        return
    limit = _flash_guard.cycles_limit(run["origin"], run["effect"], run["plan"])
    run["own_limit"] = None if limit is None or math.isinf(limit) else limit


def _fx_share_limits() -> None:
    """Effects on the same lights add up, so each limited one gets its share:
    half the rate for two on one light, and so on."""
    runs = list(_fx_running.values())
    for run in runs:
        own = run.get("own_limit")
        if own is None:
            continue
        ids = {fx["id"] for fx in run["plan"]}
        run["max_cycles"] = own / sum(1 for r in runs if ids & {fx["id"] for fx in r["plan"]})


def _fx_start(ref, fade_ms: int | None = 0) -> dict:
    """Start a saved effect (restart it if it's running). Raises EffectError;
    EffectBlackedOut when a full blackout came in during one of the waits
    here, or since the cue or move that starts it was asked for. A timeline's
    own blackout cue isn't one (_do_blackout).
    *fade_ms*: crossfade from what the lights show into the effect over this
    long (effects.fade_in); None uses the effect's own fade_in_ms. A restart
    of a running effect doesn't fade: the lights already show it."""
    global _fx_running
    mark = _blackout_mark.get()
    seen = _blackout_seq if mark is None else mark
    effect = effects.find(_load_effects()["effects"], ref)
    if effect is None:
        raise EffectError(f"Effect not found: {ref}")

    def still_wanted():
        if _blackout_seq != seen:
            raise EffectBlackedOut(f"{effect['name']} didn't start: a blackout came in first")
    plan, channels = _fx_plan(effect)
    if not plan:
        if effect["type"] == "color_cycle" and effect.get("palettes"):
            raise EffectError(f"{effect['name']} needs at least two colour palettes that set RGB "
                              "colours on its fixtures")
        kind = "a dimmer or colour" if effect["type"] in effects.DIMMER_TYPES else "RGB colour"
        raise EffectError(f"None of {effect['name']}'s fixtures have {kind} channels")
    steps = max((len(fx.get("cycle") or []) for fx in plan), default=1)
    run = {"effect": effect, "plan": plan, "channels": channels, "steps": steps, "origin": _effect_origin()}
    still_wanted()
    _fx_limit(run)                     # may wait on the thread pool: before anything is read
    still_wanted()
    new = [ch for ch in channels if ch not in _fx_base]
    if new:
        current = get_current_channel_values(max(new))
        still_wanted()                 # nothing from here to _fx_running waits
        for ch in new:
            _fx_base[ch] = int(current.get(ch, 0) or 0)
    if fade_ms is None:
        fade_ms = effect.get("fade_in_ms") or 0
    fade_ms = 0 if effect["id"] in _fx_running else max(0, min(int(fade_ms or 0), cue_stack.MAX_TIME_MS))
    _fx_running = {**{k: v for k, v in _fx_running.items() if k != effect["id"]},
                   effect["id"]: {**run, "started": _fx_clock(), "fade_ms": fade_ms}}
    _fx_share_limits()
    _fx_ensure_task()
    _clear_blackout_flag()
    _emit("effects", {"running": sorted(_fx_running)})
    return {"id": effect["id"], "name": effect["name"], "fixtures": len(plan), "channels": len(channels)}


def _fx_stop(ref=None, *, restore: bool = True, fade_ms: int | None = 0) -> list:
    """Stop one effect (or all with ref None). Channels no other effect uses
    go back to the look underneath. Returns the names stopped.

    *fade_ms*: crossfade from the effect into the look underneath over this
    long instead (effects.fade_out); None gives each effect its own
    fade_out_ms. A fading effect keeps running, and the runner finishes the
    stop when it lands (_fx_finish_stop). One already fading out carries on
    with its own fade."""
    global _fx_running, _fx_base
    if ref is None:
        stopping = list(_fx_running.values())
    else:
        effect = effects.find([r["effect"] for r in _fx_running.values()], ref)
        stopping = [_fx_running[effect["id"]]] if effect else []
    if not stopping:
        return []
    names = [r["effect"]["name"] for r in stopping]
    fades = {r["effect"]["id"]: _fx_stop_fade_for(r, fade_ms) for r in stopping}
    fading = {k for k, f in fades.items() if f}
    if fading:
        now = _fx_clock()
        _fx_running = {k: ({**v, "stop_at": now, "stop_ms": fades[k]} if k in fading and not v.get("stop_ms") else v)
                       for k, v in _fx_running.items()}
        stopping = [r for r in stopping if r["effect"]["id"] not in fading]
        if not stopping:
            _emit("effects", {"running": sorted(_fx_running)})
            return names
    ids = {r["effect"]["id"] for r in stopping}
    _fx_running = {k: v for k, v in _fx_running.items() if k not in ids}
    _fx_share_limits()
    still = set().union(*(r["channels"] for r in _fx_running.values())) if _fx_running else set()
    freed = sorted(set().union(*(r["channels"] for r in stopping)) - still)
    # Swap the dict instead of popping keys: the QLC+ loop thread may be
    # writing a fade's level into the old one, and a pop between its "is this
    # channel under an effect" check and its write would put the key back (#169).
    base = _fx_base
    # A look fade still running owns its channels: it carries on from the
    # level it put beneath the effect. Restoring them here would count as a
    # hand on the fader and the fade would let go of them, leaving the
    # effect's colours on the lights.
    look = _look_state
    fading = (look.get("target", set()) - look["overridden"]) if look.get("fading") else set()
    restore_values = [(ch, base.get(ch, 0)) for ch in freed if ch not in fading]
    _fx_base = {ch: v for ch, v in base.items() if ch not in set(freed)}
    if restore and restore_values:
        set_channel_values(restore_values)
    _emit("effects", {"running": sorted(_fx_running)})
    return names


def _fx_stop_fade_for(run: dict, fade_ms) -> int:
    """How long *run* fades out on a stop: *fade_ms*, or with None the
    effect's own fade_out_ms; 0 stops it at once."""
    if fade_ms is None:
        fade_ms = run["effect"].get("fade_out_ms") or 0
    return max(0, min(int(fade_ms or 0), cue_stack.MAX_TIME_MS))


def _fx_fading_out() -> list:
    """Ids of the running effects that are fading out."""
    return [k for k, v in _fx_running.items() if v.get("stop_ms")]


def _fx_finish_stop(eid, run: dict) -> None:
    """The runner's fade-out of *run* has landed: stop it, unless it was
    restarted (or stopped) meanwhile. Its last frame was the look underneath,
    so nothing needs restoring."""
    if _fx_running.get(eid) is run:
        _fx_stop(eid, restore=False)


def _fx_reconcile(expected: list) -> list:
    """Stop running effects a cue list wouldn't have going at this point.

    *expected* holds effect refs (names or ids) from
    cue_transport.effects_at. Effects it names are left alone, so a jump
    doesn't restart them; their start cue, if replayed, does that."""
    running = [r["effect"] for r in _fx_running.values()]
    keep = set()
    for ref in expected:
        effect = effects.find(running, ref)
        if effect is not None:
            keep.add(effect["id"])
    stopped: list = []
    for effect in running:
        if effect["id"] not in keep:
            stopped += _fx_stop(effect["id"])
    return stopped


def _note_effect_base(channel_values) -> None:
    """Hub-side writes to channels under an effect change the look beneath it."""
    if not _fx_base:
        return
    for ch, val in channel_values:
        try:
            ch = int(ch)
        except (TypeError, ValueError):
            continue
        if ch in _fx_base:
            _fx_base[ch] = max(0, min(255, int(val)))


def _fx_state() -> dict:
    return {
        "running": [{"id": r["effect"]["id"], "name": r["effect"]["name"],
                     "bpm": effects.bpm_for(r["effect"], *_fx_tempos()),
                     **({"slowed": r["slowed"]} if r.get("slowed", 1) > 1 and _tempo.following() else {}),
                     **({"fading_out": True} if r.get("stop_ms") else {})}
                    for r in _fx_running.values()],
        "tap_bpm": _fx_tap_bpm,
        "audio_bpm": _fx_audio_bpm(),
        "speed_multiplier": _fx_speed["multiplier"],
        **({"shared": _tempo_brief()} if _tempo.following() else {}),
    }


@app.route("/api/effects", methods=["GET"])
def list_effects():
    """Saved effects, with whether each is running. ?colors=1 adds "swatch"
    to each: the colours it runs through (effects.swatch_colors), for the
    swatch pickers. Not "colors": that's an effect's own setting."""
    running = set(_fx_running)
    out = [effects.public(e, e["id"] in running) for e in _load_effects()["effects"]]
    if request.args.get("colors"):
        cache: dict = {}
        fixtures: list = []   # loaded once, on the first palette step

        def palette_color(ref):
            if ref not in cache:
                try:
                    found, _missing = _resolve_palettes([ref])
                    if not found:
                        cache[ref] = None
                        return None
                    if not fixtures:
                        fixtures.extend(get_workspace_fixtures())
                    values = found[0].get("values") or {}
                    cache[ref] = _dominant_color(_palette_colors(values, fixtures, _fixture_channels_info))
                except Exception:
                    cache[ref] = None
            return cache[ref]

        for e in out:
            try:
                e["swatch"] = effects.swatch_colors(e, palette_color)
            except Exception:
                e["swatch"] = []
    return jsonify({"effects": out, "types": effects.TYPES, **_fx_state()})


@app.route("/api/effects/<ref>", methods=["GET"])
def get_effect(ref):
    """One saved effect by id or name, with whether it's running."""
    effect = effects.find(_load_effects()["effects"], ref)
    if effect is None:
        return jsonify({"success": False, "error": f"Effect not found: {ref}"}), 404
    return jsonify({"success": True, "effect": effects.public(effect, effect["id"] in _fx_running)})


def _fx_link_palettes(effect: dict) -> str | None:
    """Store a colour cycle's palettes as ids, so renaming one keeps the
    effect. Returns an error when one doesn't exist. A random-mode cycle
    without a seed gets one here, kept until it's reshuffled."""
    if effect.get("type") == "color_cycle" and effect.get("mode") == "random" and not effect.get("seed"):
        effect["seed"] = random.randint(1, effects.MAX_SEED)
    if not effect.get("palettes"):
        return None
    found, missing = _resolve_palettes(effect["palettes"])
    if missing:
        return f"Palette not found: {', '.join(missing)}"
    effect["palettes"] = [str(p["id"]) for p in found]
    return None


def _fx_body_fades(body):
    """An effect body's own fades may come as times: "fade_in": "2s" and
    "fade_out": "4s" become fade_in_ms / fade_out_ms. (body, None) or
    (None, error)."""
    if not isinstance(body, dict):
        return body, None
    body = dict(body)
    for key in ("fade_in", "fade_out"):
        if key in body:
            raw = body.pop(key)
            ms = _parse_time_ms(raw) if raw not in (None, "") else 0
            if ms is None:
                return None, f"{key} must be a time like 2s"
            body[f"{key}_ms"] = ms
    return body, None


@app.route("/api/effects", methods=["POST"])
def create_effect():
    """Save an effect. Body: {"name", "type", "groups", "fixtures", "speed":
    {"mode": "bpm"|"tap"|"audio", "bpm"}, "beats", "size", "spread", "order",
    "reverse", "colors"}. A colour cycle also takes "palettes", "hold" and
    speed {"mode": "time", "seconds"}; a waterfall takes "width". Add
    "start": true to run it straight away. "fade_in_ms" / "fade_out_ms" (or
    "fade_in" / "fade_out" as times like "2s") are its own fades, used by
    starts and stops that don't give one."""
    body, err = _fx_body_fades(request.get_json(silent=True))
    effect, err = (None, err) if err else effects.normalize(body)
    if not err:
        err = _fx_link_palettes(effect)
    if err:
        return jsonify({"success": False, "error": err}), 400
    data = _load_effects()
    if len(data["effects"]) >= effects.MAX_EFFECTS:
        return jsonify({"success": False, "error": "Too many effects"}), 400
    if any(e["name"].lower() == effect["name"].lower() for e in data["effects"]):
        return jsonify({"success": False, "error": f"An effect called {effect['name']} already exists"}), 409
    effect = {"id": data["next_id"], **effect}
    data["next_id"] += 1
    data["effects"].append(effect)
    _save_effects(data)
    started = None
    if body.get("start"):
        try:
            started = _fx_start(effect["id"], None)
        except EffectError as e:
            return jsonify({"success": False, "error": str(e), "effect": effects.public(effect)}), _fx_error_status(e)
    return jsonify({"success": True, "effect": effects.public(effect, started is not None)})


@app.route("/api/effects/<ref>", methods=["PATCH"])
def update_effect(ref):
    """Change a saved effect. A running one picks up the change at once.

    Body: any of the fields create_effect takes ("name", "type", "groups",
    "fixtures", "speed", "beats", "size", "spread", "order", "reverse",
    "colors", "palettes", "hold", "mode", "seed", "width", "fade_in_ms",
    "fade_out_ms"); the rest stay as they
    are. "speed" is replaced whole. {"reshuffle": true} gives a random-mode
    colour cycle a new seed: a new order and pace for every fixture."""
    data = _load_effects()
    effect = effects.find(data["effects"], ref)
    if effect is None:
        return jsonify({"success": False, "error": f"Effect not found: {ref}"}), 404
    body, err = _fx_body_fades(request.get_json(silent=True))
    updated, err = (None, err) if err else effects.normalize(body, existing=effect)
    if not err:
        err = _fx_link_palettes(updated)
    if err:
        return jsonify({"success": False, "error": err}), 400
    if any(e["id"] != effect["id"] and e["name"].lower() == updated["name"].lower() for e in data["effects"]):
        return jsonify({"success": False, "error": f"An effect called {updated['name']} already exists"}), 409
    data["effects"] = [updated if e["id"] == effect["id"] else e for e in data["effects"]]
    _save_effects(data)
    running = effect["id"] in _fx_running
    if running:
        try:
            _fx_start(effect["id"])
        except EffectBlackedOut:
            running = False                # the change is saved, and the blackout stopped it
        except EffectError as e:
            _fx_stop(effect["id"])
            return jsonify({"success": False, "error": str(e)}), 400
    return jsonify({"success": True, "effect": effects.public(updated, running)})


@app.route("/api/effects/<ref>", methods=["DELETE"])
def delete_effect(ref):
    data = _load_effects()
    effect = effects.find(data["effects"], ref)
    if effect is None:
        return jsonify({"success": False, "error": f"Effect not found: {ref}"}), 404
    _fx_stop(effect["id"])
    data["effects"] = [e for e in data["effects"] if e["id"] != effect["id"]]
    _save_effects(data)
    return jsonify({"success": True})


@app.route("/api/effects/<ref>/start", methods=["POST"])
def start_effect(ref):
    """Start (or restart) an effect. Body {"fade_ms"?}: crossfade from what
    the lights show into the effect over this long (also "fade": "2s")."""
    body = request.get_json(silent=True) or {}
    fade = body.get("fade_ms", body.get("fade"))
    if fade in (None, ""):
        fade_ms = None                       # the effect's own fade-in
    else:
        fade_ms = _parse_time_ms(fade)
        if fade_ms is None or not 0 <= fade_ms <= cue_stack.MAX_TIME_MS:
            return jsonify({"success": False, "error": "fade must be a time from 0 to 1 hour"}), 400
    try:
        started = _fx_start(ref, fade_ms)
    except EffectError as e:
        return jsonify({"success": False, "error": str(e)}), _fx_error_status(e)
    return jsonify({"success": True, "started": started, **_fx_state()})


def _fx_stop_fade_ms():
    """The fade a stop route asks for: body {"fade_ms"} or {"fade": "2s"}.
    (ms, None); (None, None) when it gives none, so each effect fades out
    for its own fade_out_ms; or (None, error)."""
    body = request.get_json(silent=True) or {}
    fade = body.get("fade_ms", body.get("fade"))
    if fade in (None, ""):
        return None, None
    fade_ms = _parse_time_ms(fade)
    if fade_ms is None or not 0 <= fade_ms <= cue_stack.MAX_TIME_MS:
        return None, "fade must be a time from 0 to 1 hour"
    return fade_ms, None


@app.route("/api/effects/<ref>/stop", methods=["POST"])
def stop_effect(ref):
    """Stop one effect; its channels go back to the look underneath. Body
    {"fade_ms"?} (or "fade": "2s"): crossfade back to it over this long."""
    fade_ms, err = _fx_stop_fade_ms()
    if err:
        return jsonify({"success": False, "error": err}), 400
    stopped = _fx_stop(ref, fade_ms=fade_ms)
    return jsonify({"success": True, "stopped": stopped, **_fx_state()})


@app.route("/api/effects/stop", methods=["POST"])
def stop_all_effects():
    """Stop every effect; body {"fade_ms"?} as for one."""
    fade_ms, err = _fx_stop_fade_ms()
    if err:
        return jsonify({"success": False, "error": err}), 400
    return jsonify({"success": True, "stopped": _fx_stop(None, fade_ms=fade_ms), **_fx_state()})


def _fx_set_speed(value) -> float | None:
    """Set every effect's speed multiplier; None if *value* isn't allowed."""
    global _fx_speed
    mult = effects.speed_multiplier(value)
    if mult is None:
        return None
    if mult != _fx_speed["multiplier"]:
        _fx_speed = {"multiplier": mult, "gen": _fx_speed["gen"] + 1}
        _emit("effects_speed", {"multiplier": mult})
    return mult


@app.route("/api/effects/speed", methods=["GET", "POST"])
def effects_speed():
    """Every running effect at a multiple of its speed: {"multiplier": 2}
    for double time, 0.5 for half. One of 0.25, 0.5, 1, 2 or 4."""
    if request.method == "GET":
        return jsonify({"success": True, "multiplier": _fx_speed["multiplier"],
                        "allowed": list(effects.SPEED_MULTIPLIERS)})
    body = request.get_json(silent=True) or {}
    value = body.get("multiplier") if isinstance(body, dict) else None
    mult = _fx_set_speed(value)
    if mult is None:
        allowed = ", ".join(f"{m:g}" for m in effects.SPEED_MULTIPLIERS)
        return jsonify({"success": False, "error": f"multiplier must be one of {allowed}"}), 400
    return jsonify({"success": True, "multiplier": mult, **_fx_state()})


@app.route("/api/effects/tap", methods=["POST"])
def tap_effect_tempo():
    """Tap tempo: call on every beat. Effects set to "tap" follow it."""
    global _fx_taps, _fx_tap_bpm
    now = _fx_clock()
    _fx_taps, bpm = effects.tap_tempo(_fx_taps, now)
    if bpm:
        _fx_tap_bpm = bpm
        # The tap is a beat: effects on tap tempo pulse on the taps.
        _fx_tap_clock.align(now, bpm, now)
        _tempo_tick()
        _emit_tempo()
    return jsonify({"success": True, "taps": len(_fx_taps), **_fx_state()})


def _fx_tempo_state(now: float | None = None) -> dict:
    """The tap tempo effects on "tap" speed follow, and where its beat is."""
    now = _fx_clock() if now is None else now
    snap = _fx_tap_clock.snapshot() if _fx_tap_bpm else None
    last = beat_clock.last_beat_at(snap, now)
    # The beat clock runs on _fx_clock(); the API gives times of day, so the
    # last beat is reported as that long before the server's time now.
    wall = time.time()
    return {"bpm": _fx_tap_bpm,
            "period_ms": round(snap[2] * 1000, 1) if snap else None,
            "last_beat_ms": round((wall - (now - last)) * 1000) if last is not None else None,
            "server_ms": round(wall * 1000),
            "audio_bpm": _fx_audio_bpm()}


@app.route("/api/effects/tempo", methods=["GET", "POST"])
def effects_tempo():
    """The tap tempo, set in one go rather than tapped: {"bpm": 128} keeps
    the beat where it is; add "phase" (0 to under 1: how far into a beat
    this request arrives, 0 = on the beat) to move it. GET reads it, with
    the time of the last beat (epoch ms, server clock) and the server's
    own time, so a client can work out its offset."""
    global _fx_taps, _fx_tap_bpm
    if request.method == "POST":
        bpm, phase, err = effects.parse_tempo(request.get_json(silent=True))
        if err:
            return jsonify({"success": False, "error": err}), 400
        now = _fx_clock()
        _fx_taps, _fx_tap_bpm = [], bpm
        if phase is None:
            _fx_tap_clock.set_tempo(bpm, now)
        else:
            _fx_tap_clock.align(now - phase * 60.0 / bpm, bpm, now)
        _tempo_tick()
        _emit_tempo()
    return jsonify({"success": True, **_fx_tempo_state()})


def _emit_tempo() -> None:
    """effects_tempo: the tap tempo changed (tapped, or set in one go)."""
    state = _fx_state()
    _emit("effects_tempo", {k: state[k] for k in ("tap_bpm", "audio_bpm", "speed_multiplier", "shared") if k in state})


# ---------------------------------------------------------------------------
# Tempo sources — see tempo_sources.py and midi_clock.py
# ---------------------------------------------------------------------------
#
# Threading: _tempo_tick runs on the hub, TEMPO_TICK_S apart while an order
# is set. The MIDI clock is written by rtmidi's callback thread and read
# here as a tuple; the effects runner, on the QLC+ loop, reads the shared
# clock's tuple.

TEMPO_TICK_S = 0.25
_tempo_settings: dict = tempo_sources.parse_settings(None)
_tempo_lock = threading.Lock()                 # one change of settings at a time
_tempo_loop_started = False
_tempo_change: dict | None = None              # the last change of source, for the page
_tempo_fixed_clock = beat_clock.BeatClock(min_bpm=effects.MIN_BPM, max_bpm=effects.MAX_BPM)
_midi_clock = midi_clock.MidiClock()


def _clock_reading(snap: tuple | None, now: float, confidence: float = 1.0, lead: float = 0.0) -> dict | None:
    """A beat clock's snapshot as a tempo source's answer. *lead*: its beats
    count as this much earlier."""
    beat_at = beat_clock.last_beat_at(snap, now + lead)
    return None if beat_at is None else {"bpm": 60.0 / snap[2], "beat_at": beat_at - lead, "confidence": confidence}


def _tempo_from_mic() -> dict | None:
    snap, confidence = _audio_engine.beat_snapshot()
    return _clock_reading(snap, _fx_clock(), confidence, FX_BEAT_LEAD_S)


def _tempo_from_taps() -> dict | None:
    return _clock_reading(_fx_tap_clock.snapshot(), _fx_clock()) if _fx_tap_bpm else None


def _tempo_source_list() -> list:
    return [
        tempo_sources.ClockSource("midi_clock", "MIDI clock", lambda: _midi_clock.snapshot(_fx_clock())),
        tempo_sources.ClockSource("audio", "Mic", _tempo_from_mic),
        tempo_sources.ClockSource("tap", "Tap tempo", _tempo_from_taps),
        tempo_sources.ClockSource("fixed", "Fixed BPM",
                                  lambda: _clock_reading(_tempo_fixed_clock.snapshot(), _fx_clock())),
        *(tempo_sources.ClockSource(s.id, s.label, s.snapshot, s.extension) for s in EXTENSIONS.clock_sources()),
    ]


def _tempo_brief() -> dict:
    """What drives the shared tempo: {"source", "label", "bpm"}. source is
    None while nothing is there and the last tempo carries on."""
    source = _tempo.selector.driving
    bpm = _tempo.clock.bpm
    return {"source": source, "label": _tempo.labels().get(source) if source else None,
            "bpm": round(bpm, 2) if bpm else None}


def _tempo_tick() -> None:
    """Read the sources and steer the shared clock. Nothing without an order."""
    if _tempo.order is not None:
        _tempo_changed(_tempo.tick(_fx_clock()))


def _tempo_changed(change: dict | None) -> None:
    """Keep the last change of source for the page, and tell everyone."""
    global _tempo_change
    if change is None:
        return
    labels = _tempo.labels()
    _tempo_change = {"reason": change["reason"],
                     "from": change["from"], "from_label": labels.get(change["from"], change["from"]),
                     "to": change["to"], "to_label": labels.get(change["to"], change["to"]),
                     "at_ms": round(time.time() * 1000)}
    _emit("tempo_source", {**_tempo_brief(), "reason": change["reason"], "previous": change["from"]})
    _emit_tempo()


def _tempo_loop() -> None:
    while True:
        time.sleep(TEMPO_TICK_S if _tempo.order is not None else 1.0)
        try:
            _tempo_tick()
        except Exception as e:      # noqa: BLE001 - the next tick may go better
            log.warning("tempo_tick_failed", error=f"{type(e).__name__}: {e}")


def _tempo_apply(settings: dict) -> None:
    """Put tempo settings to work: at start-up, and when they change."""
    global _tempo_settings, _midi_clock, _tempo_loop_started, _tempo_change
    before, _tempo_settings = _tempo_settings, settings
    now = _fx_clock()
    if settings["fixed_bpm"] != before["fixed_bpm"] or _tempo_fixed_clock.snapshot() is None:
        _tempo_fixed_clock.set_tempo(settings["fixed_bpm"], now)
    if settings["midi_port"] != before["midi_port"]:
        _midi_clock = midi_clock.MidiClock()
        _midi_listener.set_clock_port(settings["midi_port"], _midi_clock)
    if settings["order"] != _tempo.order:
        if settings["order"] is None:
            _tempo_change = None
            _tempo.configure(None, now)
            _emit("tempo_source", {"source": None, "label": None, "bpm": None, "reason": "order", "previous": None})
            _emit_tempo()
        else:
            _tempo_changed(_tempo.configure(settings["order"], _fx_clock()))
    else:
        _tempo_tick()
    if settings["order"] is not None and _runtime_initialized and not _tempo_loop_started:
        _tempo_loop_started = True
        threading.Thread(target=_tempo_loop, daemon=True, name="tempo-sources").start()


def _tempo_restore() -> None:
    """The tempo settings from before the restart."""
    try:
        raw = json.loads(TEMPO_SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        raw = None
    _tempo_apply(tempo_sources.parse_settings(raw))


def _tempo_state() -> dict:
    """Everything the Audio tab shows about the tempo."""
    now, wall = _fx_clock(), time.time()
    snap = _tempo.clock.snapshot() if _tempo.following() else None
    last = beat_clock.last_beat_at(snap, now)
    ports = _midi_listener.connected_ports()
    return {
        "order": _tempo.order, "default_order": list(tempo_sources.DEFAULT_ORDER), **_tempo_brief(),
        "period_ms": round(snap[2] * 1000, 1) if snap else None,
        "last_beat_ms": round((wall - (now - last)) * 1000) if last is not None else None,
        "server_ms": round(wall * 1000),
        "sources": _tempo.describe(now), "last_change": _tempo_change, "fixed_bpm": _tempo_settings["fixed_bpm"],
        "midi": {
            "available": _midi_listener.available, "port": _tempo_settings["midi_port"],
            "connected": _midi_listener.clock_port(),
            "ports": [p for p in ports if not midi_engine.is_system_port(p)],
            "state": _midi_clock.state(now), "placed": _midi_clock.placed,
        },
    }


@app.route("/api/tempo", methods=["GET", "POST"])
def tempo_sources_route():
    """What sets the tempo. GET: the order, every source and which one drives.
    POST any of {"order": ["midi_clock", "audio", "tap", "fixed"] or null,
    "midi_port": a port's name or null, "fixed_bpm": 120}. With an order,
    effects on tap or audio tempo and audio-tempo chases follow the first
    source in it that is there; with null each follows its own."""
    if request.method == "POST":
        with _tempo_lock:
            settings, err = tempo_sources.update_settings(
                _tempo_settings, request.get_json(silent=True), [s.id for s in _tempo_source_list()])
            if err:
                return jsonify({"success": False, "error": err}), 400
            try:
                TEMPO_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_text(TEMPO_SETTINGS_FILE, json.dumps(settings))
            except OSError as e:
                return jsonify({"success": False, "error": f"Could not save the tempo settings: {e}"}), 500
            _tempo_apply(settings)
    return jsonify({"success": True, **_tempo_state()})


# ---------------------------------------------------------------------------
# Palettes (#145) — see palettes.py
# ---------------------------------------------------------------------------
#
# Named presets (colour, intensity or a full look) that cue stack cues refer
# to. A cue stores palette ids and reads the palette's levels at GO time,
# so editing a palette changes every cue that uses it.

PALETTES_FILE = WORKSPACE_DIR / "palettes.json"


def _load_palettes() -> dict:
    try:
        data = json.loads(PALETTES_FILE.read_text())
    except json.JSONDecodeError:
        _quarantine_corrupt(PALETTES_FILE)
        return {"palettes": [], "next_id": 1}
    except OSError:
        return {"palettes": [], "next_id": 1}
    if not isinstance(data, dict) or not isinstance(data.get("palettes"), list):
        return {"palettes": [], "next_id": 1}
    data.setdefault("next_id", max((p.get("id", 0) for p in data["palettes"]), default=0) + 1)
    return data


def _save_palettes(data: dict) -> None:
    PALETTES_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(PALETTES_FILE, json.dumps(data, indent=2))


def _resolve_palettes(refs) -> tuple[list, list]:
    """(palettes found in order, refs that matched nothing)."""
    stored = _load_palettes()["palettes"]
    found, missing = [], []
    for ref in refs or []:
        p = palettes.find(stored, ref)
        if p is None:
            missing.append(str(ref))
        else:
            found.append(p)
    return found, missing


def _link_cue_palettes(cues: list) -> None:
    """Store palette references as ids, so renaming a palette keeps its cues.
    A name that matches nothing is kept as typed (shown as missing)."""
    stored = _load_palettes()["palettes"]
    for cue in cues:
        refs = palettes.look_refs(cue.get("look"))
        if refs:
            cue["look"]["palettes"] = [str(p["id"]) if (p := palettes.find(stored, r)) else r for r in refs]


def _palette_channels(scope: dict, kind: str) -> list:
    """Absolute channels a palette of *kind* covers on its fixtures."""
    fixtures = get_workspace_fixtures()
    ids = set(scope.get("fixtures") or [])
    groups = scope.get("groups") or []
    if groups:
        ids |= {int(f["id"]) for f in _target_fixtures(groups)}
    if ids:
        fixtures = [f for f in fixtures if int(f["id"]) in ids]
    channels = set()
    for f in fixtures:
        for off in palettes.offsets_for_kind(_fixture_roles(f), int(f.get("channels", 0)), kind):
            channels.add(_absolute_channel(f, off))
    return sorted(channels)


def _palette_capture(scope: dict, kind: str) -> tuple[dict | None, str | None]:
    """The live output on the palette's channels, as {"channel": level}."""
    channels = _palette_channels(scope, kind)
    if not channels:
        return None, "No channels of that kind on those fixtures"
    current = get_current_channel_values(max(channels))
    return {str(ch): int(current.get(ch, 0) or 0) for ch in channels}, None


def _palette_stacks() -> list:
    return _load_cue_stacks()["stacks"]


@app.route("/api/palettes", methods=["GET"])
def list_palettes():
    stacks = _palette_stacks()
    out = [palettes.public(p, stacks) for p in _load_palettes()["palettes"]]
    # Each palette's colour per fixture it covers, for the swatch pickers.
    try:
        fixtures = get_workspace_fixtures()
    except Exception:
        fixtures = []
    for p in out:
        try:
            p["colors"] = _palette_colors(p.get("values") or {}, fixtures, _fixture_channels_info)
        except Exception:
            p["colors"] = []
    return jsonify({"palettes": out})


@app.route("/api/palettes", methods=["POST"])
def create_palette():
    """Create a palette.

    Body: {"name": "Warm wash", "kind": "color" | "intensity" | "look",
           "groups": ["front"], "fixtures": [1, 2], "note": "",
           "values": {"2": 255, ...}}      # optional: omit to capture the live output
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "Body must be a JSON object"}), 400
    data = _load_palettes()
    if len(data["palettes"]) >= palettes.MAX_PALETTES:
        return jsonify({"success": False, "error": "Too many palettes"}), 400
    name = palettes.clean_name(body.get("name"))
    if name and any(p["name"].lower() == name.lower() for p in data["palettes"]):
        return jsonify({"success": False, "error": f"A palette called {name} already exists"}), 409
    kind = body.get("kind", "look")
    scope = palettes.clean_scope({"groups": body.get("groups"), "fixtures": body.get("fixtures")})
    raw = {"name": name, "kind": kind, "scope": scope, "note": body.get("note", "")}
    if body.get("values") not in (None, {}):
        raw["values"] = body["values"]
    elif kind in palettes.KINDS:
        captured, err = _palette_capture(scope, kind)
        if err:
            return jsonify({"success": False, "error": err}), 400
        raw["values"] = captured
    palette, err = palettes.normalize(raw)
    if err:
        return jsonify({"success": False, "error": err}), 400
    # Capturing the output waits on QLC+ and lets other requests run: load
    # the palettes again, or two captures at once take the same id and one
    # of them (or any palette saved meanwhile) is written over.
    data = _load_palettes()
    if name and any(p["name"].lower() == name.lower() for p in data["palettes"]):
        return jsonify({"success": False, "error": f"A palette called {name} already exists"}), 409
    palette["id"] = data["next_id"]
    data["next_id"] += 1
    data["palettes"].append(palette)
    _save_palettes(data)
    return jsonify({"success": True, "palette": palettes.public(palette, _palette_stacks())})


MAX_PALETTE_BATCH = 200


@app.route("/api/palettes/batch", methods=["POST"])
def create_palettes():
    """Create many palettes at once, all or none.

    Body: {"palettes": [{"name": "Act 1 blue", "kind": "look", "values": {"2": 40, ...},
                         "groups": [...], "fixtures": [...], "note": ""}, ...]}
    Each needs its values (a batch never captures the live output). If any
    palette is invalid or its name is taken, nothing is saved and "errors"
    lists each problem by index.
    """
    body = request.get_json(silent=True)
    items = body.get("palettes") if isinstance(body, dict) else None
    if not isinstance(items, list) or not items:
        return jsonify({"success": False, "error": "palettes must be a non-empty array"}), 400
    if len(items) > MAX_PALETTE_BATCH:
        return jsonify({"success": False, "error": f"At most {MAX_PALETTE_BATCH} palettes per batch"}), 400
    data = _load_palettes()
    if len(data["palettes"]) + len(items) > palettes.MAX_PALETTES:
        return jsonify({"success": False, "error": f"That would make more than {palettes.MAX_PALETTES} palettes"}), 400
    taken = {p["name"].lower() for p in data["palettes"]}
    made, errors = [], []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append({"index": i, "error": "each palette must be an object"})
            continue
        if item.get("values") in (None, {}):
            errors.append({"index": i, "error": "values are required in a batch"})
            continue
        scope = palettes.clean_scope({"groups": item.get("groups"), "fixtures": item.get("fixtures")})
        palette, err = palettes.normalize({"name": item.get("name"), "kind": item.get("kind", "look"),
                                           "scope": scope, "note": item.get("note", ""),
                                           "values": item["values"]})
        if not err and palette["name"].lower() in taken:
            err = f"A palette called {palette['name']} already exists"
        if err:
            errors.append({"index": i, "name": item.get("name"), "error": err})
            continue
        taken.add(palette["name"].lower())
        made.append(palette)
    if errors:
        first = errors[0]
        return jsonify({"success": False, "error": f"Palette {first['index'] + 1}: {first['error']}",
                        "errors": errors, "created": 0}), 400
    for palette in made:
        palette["id"] = data["next_id"]
        data["next_id"] += 1
        data["palettes"].append(palette)
    _save_palettes(data)
    stacks = _palette_stacks()
    return jsonify({"success": True, "created": len(made),
                    "palettes": [palettes.public(p, stacks) for p in made]})


def _palette_or_404(ref):
    data = _load_palettes()
    palette = palettes.find(data["palettes"], ref)
    if palette is None:
        return data, None, (jsonify({"success": False, "error": f"Palette not found: {ref}"}), 404)
    return data, palette, None


@app.route("/api/palettes/<ref>", methods=["GET"])
def describe_palette(ref):
    _, palette, missing = _palette_or_404(ref)
    if missing:
        return missing
    return jsonify({"success": True, "palette": palettes.public(palette, _palette_stacks())})


@app.route("/api/palettes/<ref>", methods=["PATCH"])
def update_palette(ref):
    """Rename, change the note, or replace the values. Every cue that uses
    the palette plays the new values on its next GO."""
    data, palette, missing = _palette_or_404(ref)
    if missing:
        return missing
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "Body must be a JSON object"}), 400
    patch = {k: body[k] for k in ("name", "note", "values") if k in body}
    if "groups" in body or "fixtures" in body:
        patch["scope"] = {"groups": body.get("groups", palette["scope"]["groups"]),
                          "fixtures": body.get("fixtures", palette["scope"]["fixtures"])}
    updated, err = palettes.normalize(patch, existing=palette)
    if err:
        return jsonify({"success": False, "error": err}), 400
    if any(p["id"] != palette["id"] and p["name"].lower() == updated["name"].lower() for p in data["palettes"]):
        return jsonify({"success": False, "error": f"A palette called {updated['name']} already exists"}), 409
    data["palettes"] = [updated if p["id"] == palette["id"] else p for p in data["palettes"]]
    _save_palettes(data)
    return jsonify({"success": True, "palette": palettes.public(updated, _palette_stacks())})


@app.route("/api/palettes/<ref>/record", methods=["POST"])
def record_palette(ref):
    """Replace the palette's levels with the live output on its fixtures
    (same kind and scope)."""
    data, palette, missing = _palette_or_404(ref)
    if missing:
        return missing
    captured, err = _palette_capture(palette["scope"], palette["kind"])
    if err:
        return jsonify({"success": False, "error": err}), 400
    # Reading the output waits on QLC+ and lets other requests run. Load the
    # palettes again so a save made meanwhile isn't written over.
    data, palette, missing = _palette_or_404(ref)
    if missing:
        return missing
    updated = {**palette, "values": captured}
    data["palettes"] = [updated if p["id"] == palette["id"] else p for p in data["palettes"]]
    _save_palettes(data)
    return jsonify({"success": True, "palette": palettes.public(updated, _palette_stacks())})


def _look_levels(ref: dict) -> tuple[dict | None, dict | None, str | None]:
    """A scene's or palette's absolute levels {"channel": level}, plus the
    palette itself when it is one. Error text when it's missing or empty."""
    if ref["kind"] == "palette":
        pal = palettes.find(_load_palettes()["palettes"], ref["name"])
        if pal is None:
            return None, None, f"Palette not found: {ref['name']}"
        return dict(pal.get("values") or {}), pal, None
    scene = _find_scene_element(ref["name"])
    if scene is None:
        return None, None, f"Scene not found: {ref['name']}"
    levels = {str(ch): int(v) for ch, v in scene_to_channel_values(scene)}
    if not levels:
        return None, None, f"Scene {ref['name']} has no levels"
    return levels, None, None


@app.route("/api/looks/replace", methods=["POST"])
def replace_look():
    """Give an existing scene or palette another look's levels, keeping its
    name, so every cue that uses it plays the new levels (#258).

    Body: {"target": {"kind": "scene"|"palette", "name": "SW Finale"},
           "source": {"kind": "scene"|"palette", "name": "Finale Green Sunlight"}}
    A palette takes the source palette's kind and scope, or a scene's levels
    as a full look on every fixture. A scene takes the source's levels on the
    fixtures they cover; its fade-in is kept."""
    body = request.get_json(silent=True) or {}
    target, err = look_copy.clean_ref(body.get("target"), "target")
    if not err:
        source, err = look_copy.clean_ref(body.get("source"), "source")
    if err:
        return jsonify({"success": False, "error": err}), 400
    if look_copy.same_look(target, source):
        return jsonify({"success": False, "error": "target and source are the same"}), 400
    levels, src_palette, err = _look_levels(source)
    if err:
        return jsonify({"success": False, "error": err}), 404

    if target["kind"] == "palette":
        data, palette, missing = _palette_or_404(target["name"])
        if missing:
            return missing
        if src_palette is not None:
            patch = {"values": levels, "kind": src_palette["kind"], "scope": src_palette["scope"]}
        else:
            patch = {"values": levels, "kind": "look", "scope": {"groups": [], "fixtures": []}}
        updated, perr = palettes.normalize(patch, existing=palette)
        if perr:
            return jsonify({"success": False, "error": perr}), 400
        data["palettes"] = [updated if p["id"] == palette["id"] else p for p in data["palettes"]]
        _save_palettes(data)
        return jsonify({"success": True, "target": target, "source": source,
                        "channels": len(updated["values"])})

    count, err, status = _write_scene_levels(target["name"], levels)
    if err:
        return jsonify({"success": False, "error": err}), status
    return jsonify({"success": True, "target": target, "source": source, "fixtures": count})


def _write_scene_levels(scene_ref, levels: dict) -> tuple[int, str | None, int]:
    """Replace a scene's FixtureVals with absolute *levels*, on the fixtures
    they cover. Keeps the scene's name and fade-in. Returns (fixtures written,
    error, HTTP status)."""
    pairs = look_copy.fixture_pairs(get_workspace_fixtures(), levels)
    if not pairs:
        return 0, "No levels on this rig's fixtures", 400
    try:
        with _WORKSPACE_LOCK:
            tree = ET.parse(WORKSPACE_PATH)
            engine = _engine_element(tree.getroot())
            scene = _find_scene_function(engine, scene_ref) if engine is not None else None
            if scene is None:
                return 0, f"Scene not found: {scene_ref}", 404
            for fv in _find_children(scene, "FixtureVal"):
                scene.remove(fv)
            ns = "http://www.qlcplus.org/Workspace"
            tag = f"{{{ns}}}FixtureVal" if scene.tag.startswith("{") else "FixtureVal"
            for fid in sorted(pairs, key=lambda x: int(x) if x.isdigit() else x):
                el = ET.SubElement(scene, tag, {"ID": fid})
                el.text = look_copy.fixture_val_text(pairs[fid])
            _atomic_write_tree(tree)
        _bust_scene_swatch_cache()
    except Exception as e:
        return 0, str(e), 500
    return len(pairs), None, 200


@app.route("/api/scenes/<path:scene_id>/levels", methods=["PUT"])
def put_scene_levels(scene_id):
    """Set a scene's levels from the look editor: {"values": {"channel": level}}.
    Fixtures with no channel in *values* drop out of the scene."""
    body = request.get_json(silent=True) or {}
    values, err = palettes.clean_values(body.get("values"))
    if err:
        return jsonify({"success": False, "error": err}), 400
    count, err, status = _write_scene_levels(scene_id, values)
    if err:
        return jsonify({"success": False, "error": err}), status
    return jsonify({"success": True, "fixtures": count})


@app.route("/api/palettes/<ref>/apply", methods=["POST"])
def apply_palette(ref):
    """Put the palette's levels on the rig now. Optional {"fade_ms": 2000}
    crossfades to them."""
    _, palette, missing = _palette_or_404(ref)
    if missing:
        return missing
    body = request.get_json(silent=True) or {}
    fade = body.get("fade_ms", body.get("fade")) if isinstance(body, dict) else None
    fade_ms = _parse_time_ms(fade) if fade not in (None, "") else 0
    if fade_ms is None or fade_ms < 0 or fade_ms > cue_stack.MAX_TIME_MS:
        return jsonify({"success": False, "error": "fade_ms must be a time from 0 to 1 hour"}), 400
    updates = sorted((int(ch), int(v)) for ch, v in palette["values"].items())
    ok = _look_fade(updates, fade_ms) if fade_ms else set_channel_values(updates)
    return jsonify({"success": bool(ok), "palette": {"id": palette["id"], "name": palette["name"]},
                    "channels": len(updates)})


@app.route("/api/palettes/<ref>", methods=["DELETE"])
def delete_palette(ref):
    """Delete a palette. Refused while cues use it unless ?force=1; with
    force those cues show the palette as missing."""
    data, palette, missing = _palette_or_404(ref)
    if missing:
        return missing
    users = palettes.used_by(palette, _palette_stacks())
    if users and request.args.get("force") not in ("1", "true", "yes"):
        return jsonify({"success": False, "error": f"{len(users)} cue(s) use {palette['name']}",
                        "used_by": users}), 409
    data["palettes"] = [p for p in data["palettes"] if p["id"] != palette["id"]]
    _save_palettes(data)
    return jsonify({"success": True, "used_by": users})


# ---------------------------------------------------------------------------
# Pre-show check and show snapshots (#143) — see preshow.py, show_snapshot.py
# ---------------------------------------------------------------------------
#
# The check gathers facts (the /healthz payload, power flags, services,
# Wi-Fi) and preshow.evaluate() turns them into a verdict. The fixture walk
# is operator-driven: the UI flashes each fixture through the identify route
# and records a pass or fail here, in memory (a restart starts a new walk).
#
# A snapshot zips every piece of show state into SNAPSHOT_DIR. Restore takes
# an automatic snapshot first, so a restore can itself be undone.

SNAPSHOT_DIR = WORKSPACE_DIR / "snapshots"
SNAPSHOT_MAX_UPLOAD_BYTES = show_snapshot.MAX_TOTAL_BYTES
SNAPSHOT_KEEP_AUTO = 10            # automatic "before restore" snapshots kept

# ---------------------------------------------------------------------------
# Show-day resilience — see show_state.py and qlc_watchdog.py
# ---------------------------------------------------------------------------
#
# Where the show is (cue stack position, blackout, running effects, cue
# lists) is saved to show_state.json about once a second when it changes.
# After a restart the cue stack goes back on its cue by itself; effects and
# cue lists wait for someone to press Resume. The saver and the watchdog
# are green threads on the hub; they only read the runtime dicts.

SHOW_STATE_FILE = WORKSPACE_DIR / "show_state.json"
SHOW_STATE_SAVE_S = 1.0
SHOW_STATE_ENABLED = os.getenv("SHOW_RESUME", "1").lower() not in ("0", "false", "no")
QLC_WATCHDOG_ENABLED = os.getenv("QLC_WATCHDOG", "1").lower() not in ("0", "false", "no")
QLC_AUTO_RESTART = os.getenv("QLC_AUTO_RESTART", "1").lower() not in ("0", "false", "no")

_show_resume: dict = {"plan": None, "handled": True, "state": None, "result": None}
_show_state_written: tuple | None = None
_qlc_watch: dict = qlc_watchdog.new_state()


def _show_state_now(now: float | None = None) -> dict:
    """*now*: the wall time the state is stamped with (it outlives a reboot).
    Positions are read on the transport's own clock."""
    now = time.time() if now is None else now
    here = _transport_now()
    lists = []
    for cl_id, entry in list(_active_cue_lists.items()):
        clock = entry.get("clock")
        if clock is not None:
            lists.append({"id": cl_id, "pos_ms": cue_transport.position(clock, here), "paused": clock["paused"]})
    rt = _stack_rt
    return show_state.capture(stack_id=rt["stack_id"], cue_id=rt["cue_id"], blackout=rt.get("blackout", False),
                              effect_ids=list(_fx_running), cue_lists=lists, now=now)


def _load_show_state() -> dict | None:
    try:
        return show_state.parse(SHOW_STATE_FILE.read_text())
    except OSError:
        return None


def _write_show_state(state: dict) -> None:
    SHOW_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(SHOW_STATE_FILE, json.dumps(state))


def _save_show_state_if_changed() -> bool:
    """Write the show's state if it changed since the last write. While an
    interrupted show waits for Resume and nothing has happened since the
    restart, the old file is kept, so a second restart can still offer it."""
    global _show_state_written
    state = _show_state_now()
    fp = show_state.fingerprint(state)
    if fp == _show_state_written:
        return False
    _write_show_state(state)
    _show_state_written = fp
    return True


def _show_state_saver_loop() -> None:
    while True:
        time.sleep(SHOW_STATE_SAVE_S)
        try:
            _save_show_state_if_changed()
        except Exception as e:
            print(f"show-state saver error: {e}")


def _show_resume_init(now: float | None = None) -> dict | None:
    """At startup: read where the show was, put the cue stack back on its
    cue (that changes nothing on stage), and keep the rest for Resume."""
    global _show_state_written
    now = time.time() if now is None else now
    state = _load_show_state()
    plan = show_state.resume_plan(state, now=now, stacks=_load_cue_stacks()["stacks"],
                                  effects=_load_effects()["effects"], cue_lists=_load_cue_lists()["cue_lists"])
    _show_resume.update(plan=plan, handled=not show_state.needs_action(plan), state=state, result=None,
                        offered_at=time.monotonic())
    if plan and plan["stack"] and _stack_rt["stack_id"] is None:
        _stack_rt.update(stack_id=plan["stack"]["id"], index=plan["stack"]["index"], cue_id=plan["stack"]["cue_id"])
    if plan and plan["blackout"]:
        _stack_rt["blackout"] = True
    # Leave the file alone until something actually changes.
    _show_state_written = show_state.fingerprint(_show_state_now(now))
    if plan:
        print(f"show-resume: restored stack={plan['stack'] and plan['stack']['name']} "
              f"effects={len(plan['effects'])} cue_lists={len(plan['cue_lists'])} blackout={plan['blackout']}")
    return plan


def _show_blacked_out(*, boot: bool) -> bool:
    """Whether the show was in blackout, so a saved look must not come back
    up on its own. At boot that's the saved state; afterwards the live flag."""
    if boot:
        st = _show_resume.get("state")
        return bool(st and st["blackout"] and show_state.fresh(st, time.time()))
    return bool(_stack_rt.get("blackout"))


def _show_resume_expired() -> bool:
    """An offer nobody answered for MAX_AGE_S is a different show now (#169).
    Monotonic, so an NTP jump after a cold boot doesn't expire it early."""
    offered = _show_resume.get("offered_at")
    return offered is not None and time.monotonic() - offered > show_state.MAX_AGE_S


def _show_resume_public() -> dict:
    plan = _show_resume["plan"]
    return {
        "pending": bool(plan) and not _show_resume["handled"] and not _show_resume_expired(),
        "plan": plan,
        "result": _show_resume["result"],
        "server_started_at": START_TIME,
    }


def _show_resume_apply(dismiss: bool = False) -> dict:
    """Resume (or dismiss) the effects and cue lists that were running."""
    global _show_state_written
    plan = _show_resume["plan"]
    if not plan or _show_resume["handled"] or _show_resume_expired():
        return {"success": False, "error": "Nothing to resume", **_show_resume_public()}
    _show_resume["handled"] = True
    _show_state_written = None          # write the live state next time, so it isn't offered again
    if dismiss:
        _show_resume["result"] = {"dismissed": True}
        _emit("show_resume", _show_resume_public())
        return {"success": True, **_show_resume_public()}
    started, lists, errors = [], [], []
    seen = _blackout_seq               # a blackout from here on keeps the rest off too
    for e in plan["effects"]:
        try:
            _before_blackout(seen, _fx_start, e["id"])
            started.append(e["name"])
        except EffectError as exc:
            errors.append(str(exc))
    saved = {cl["id"]: cl for cl in _load_cue_lists()["cue_lists"]}
    for cl in plan["cue_lists"]:
        found = saved.get(cl["id"])
        if found is None:
            errors.append(f"Cue list not found: {cl['name']}")
            continue
        _go_cue_list(found, cl["pos_ms"], paused=True)
        lists.append({"id": cl["id"], "name": cl["name"], "at": _format_time_ms(cl["pos_ms"])})
        _show_resume_reattach_timeline(found)
    _show_resume["result"] = {"effects": started, "cue_lists": lists, "errors": errors}
    _emit("show_resume", _show_resume_public())
    return {"success": not errors, **_show_resume_public()}


@_stack_move
def _show_resume_reattach_timeline(cl: dict) -> None:
    """A stack whose current cue ran this timeline picks it back up (paused,
    as the timeline comes back), so GO on that cue carries it on and its
    follow still runs at the end."""
    rt = _stack_rt
    if rt["stack_id"] is None or rt["cue_id"] is None:
        return
    stack = _find_cue_stack(rt["stack_id"])[1]
    cues = (stack or {}).get("cues") or []
    index = cue_stack.find_cue_index(cues, rt["cue_id"])
    if index is None:
        return
    ref = cue_stack.timeline_ref(cues[index])
    found = _find_cue_list(ref)[1] if ref is not None else None
    if found is None or found["id"] != cl["id"]:
        return
    _cue_stack_cancel()
    _stack_rt["timeline"] = None
    _cue_stack_attach_timeline(cues[index], cl, _active_cue_lists.get(cl["id"]))
    _emit_cue_stack_state()


@app.route("/api/show/running", methods=["GET"])
def show_running():
    """Is a show running? True while a cue stack is on a cue or a cue list
    plays (or is paused mid-way)."""
    with _active_cue_lists_lock:
        cue_list_ids = list(_active_cue_lists)
    return jsonify({"success": True, **show_state.running(_cue_stack_state(), cue_list_ids)})


@app.route("/api/show/resume", methods=["GET"])
def show_resume_status():
    """What a restart interrupted: the cue stack position (already back) and
    any effects or cue lists waiting for Resume. Also Show mode's settings,
    so an open Show mode page sees a change without another request."""
    return jsonify({"success": True, **_show_resume_public(), "show_settings": _show_settings()})


@app.route("/api/show/resume", methods=["POST"])
def show_resume():
    """Resume the interrupted show: restart its effects and bring its cue
    lists back, paused where they were. Body {"dismiss": true} forgets it."""
    body = request.get_json(silent=True) or {}
    result = _show_resume_apply(dismiss=bool(body.get("dismiss")))
    return jsonify(result), (409 if result.get("error") == "Nothing to resume" else 200)


def _qlc_reachable(timeout: float = 8.0) -> bool:
    """Can the control server talk to QLC+? While its own WebSocket is up the
    answer is yes and nothing is opened. Only when the link is down does this
    try to reconnect it, which the app needs anyway.

    No periodic HTTP probe of QLC+'s web port: QLC+ stops accepting new
    connections after a few dozen of them, and a probe every 30 s wedged it
    within ~15 minutes on the studio Pi (#187)."""
    if _qlc_link_ok():
        return True
    try:
        _qlc_run(_ensure_qlc_ws(), timeout=timeout)
    except Exception:
        return False
    return _qlc_link_ok()


def _qlc_link_ok() -> bool:
    ws = _qlc_ws
    try:
        connected = ws is not None and not getattr(ws, "closed", False)
    except Exception:
        connected = False
    return connected and _qlc_consecutive_timeouts < QLC_WEDGE_TIMEOUTS


def _qlc_watchdog_tick(now: float | None = None, *, probe=None, service_active=None, restart=None) -> str | None:
    global _qlc_watch
    now = time.time() if now is None else now
    ok = (probe or _qlc_reachable)()
    if service_active is None:
        active = ok or HOST.qlc_active()
    else:
        active = service_active
    was = _qlc_watch["wedged"]
    _qlc_watch, action = qlc_watchdog.step(_qlc_watch, probe_ok=ok, service_active=active,
                                           link_ok=_qlc_link_ok(), now=now, auto_restart=QLC_AUTO_RESTART)
    if _qlc_watch["wedged"] != was:
        log.warning("qlc_web_wedged" if _qlc_watch["wedged"] else "qlc_web_answering")
        _emit("qlc_watchdog", {"wedged": _qlc_watch["wedged"]})
    if action == "restart":
        log.warning("qlc_web_auto_restart", restarts=_qlc_watch["restarts"])
        result = (restart or (lambda: _restart_qlc(recover=True)))()
        print(f"qlc-watchdog: QLC+ wasn't answering and the link was down; restarted it ok={result.get('success')}")
    return action


def _qlc_watchdog_loop() -> None:
    while True:
        time.sleep(qlc_watchdog.PROBE_INTERVAL_S)
        try:
            _qlc_watchdog_tick()
        except Exception as e:
            print(f"qlc-watchdog error: {e}")


def _power_events_summary(now: float | None = None, host=None) -> dict | None:
    """Brown-outs in the kernel log. None when the log can't be read; no
    matches makes the command fail with nothing on stderr."""
    result = (host or HOST).power_log()
    if not result["success"] and (result.get("error") or "").strip():
        return None
    events = preshow.parse_voltage_events(result.get("output") or "")
    return preshow.summarize_voltage_events(events, time.time() if now is None else now)


def _power_supply_check() -> dict:
    """Is a Pi 5 on the 27 W supply? Under-voltage is a separate line."""
    flag = HOST.usb_max_current()
    return pi_model.supply_verdict(
        pi_model.parse_dt_u32(HOST.supply_max_current()),
        pi_model.parse_usb_max_current(flag["output"]) if flag["success"] else None)


# The operator's fixture walk, keyed by fixture id. Fixture ids mean
# nothing in another workspace, so the walk belongs to the workspace it was
# recorded in and starts again when that changes.
_preshow_walk: dict = {"results": {}, "workspace": None}


def _preshow_walk_reset() -> None:
    _preshow_walk["results"] = {}
    _preshow_walk["workspace"] = None


_preshow_generation = [0]


def _preshow_forget() -> None:
    """The show changed under the pre-show check (a workspace switch, a
    restore): its walk and its last run no longer describe this rig."""
    _preshow_generation[0] += 1
    _preshow_walk_reset()
    _preshow_last["facts"] = None


def _preshow_walk_results() -> dict:
    """The walk for the active workspace (empty after a switch)."""
    if _preshow_walk["results"] and _preshow_walk["workspace"] != _active_workspace_name():
        _preshow_walk_reset()
    return _preshow_walk["results"]


def _disk_usage_facts() -> dict:
    """Free space where the show lives."""
    import shutil as _shutil

    usage = _shutil.disk_usage(str(WORKSPACE_DIR))
    return {"free_gb": round(usage.free / (1024 ** 3), 1),
            "used_pct": round(usage.used / usage.total * 100, 1)}


def _preshow_system_facts() -> dict:
    """Pi-only facts. Each is None where it can't be measured (a laptop)."""
    facts: dict = {"power": None, "temp_c": None, "disk": None, "services": None, "wifi": None,
                   "power_events": None, "qlc_web": None}
    try:
        facts["port"] = int(os.getenv("CONTROL_PORT") or 0) or None    # the port this server listens on
    except ValueError:
        pass
    try:
        facts["temp_c"] = HOST.cpu_temp_c()
    except Exception:
        pass
    try:
        facts["disk"] = _disk_usage_facts()
    except Exception:
        pass
    if HOST.can("pi_health") and not MOCK_DMX:
        vc = HOST.power_flags()
        facts["power"] = _decode_throttled(vc["output"]) if vc["success"] else None
        facts["power_events"] = _power_events_summary()
        if pi_model.pi_generation(HOST.pi_model()) == 5:
            facts["power_supply"] = _power_supply_check()
        if QLC_WATCHDOG_ENABLED:
            facts["qlc_web"] = {"wedged": _qlc_watch["wedged"], "since": _qlc_watch["since"]}
        facts["services"] = {label: HOST.unit_state(unit) for label, unit in _preshow_units(HOST).items()}
        wifi = HOST.wifi_status()
        facts["wifi"] = preshow.parse_nmcli_wifi(wifi["output"]) if wifi["success"] else None
    return facts


def _preshow_units(host) -> dict:
    """The services the pre-show check looks at: {API name: unit}."""
    return {label: unit for label, unit in host.units.items() if label not in ("nginx", "dmx-monitor")}


def _ai_cues() -> list:
    """Timeline cues that generate a scene when they fire. Reads the file as
    it is, never through _load_cue_lists(), which moves an unreadable file
    aside: the pre-show check only reads, and a broken file is the integrity
    line's to report."""
    try:
        data = json.loads(CUE_LISTS_FILE.read_text())
    except (OSError, ValueError):
        return []
    return _ai_cues_in(data)


def _ai_cues_in(data) -> list:
    """The generate_scene cues in a parsed cue_lists.json; *index* counts the
    cue list's cues in time order from 0."""
    lists = data.get("cue_lists") if isinstance(data, dict) else None
    out = []
    for cl in lists if isinstance(lists, list) else []:   # a wrongly shaped file is the integrity line's to report
        cues = cl.get("cues") if isinstance(cl, dict) else None
        if not isinstance(cues, list):
            continue
        timed = sorted((c for c in cues if isinstance(c, dict)),
                       key=lambda c: c["at_ms"] if isinstance(c.get("at_ms"), (int, float)) else 0)
        out += [{"cue_list_id": cl.get("id"), "cue_list": cl.get("name"), "index": i}
                for i, cue in enumerate(timed) if cue.get("action") == "generate_scene"]
    return out


def _workspace_fixtures_readable() -> list | None:
    """get_workspace_fixtures(), or None when the workspace file can't be
    parsed (the health line already reports it as unreadable)."""
    try:
        return get_workspace_fixtures()
    except (ET.ParseError, OSError):
        return None


# The last pre-show run's facts (all but the walk), so marking a fixture in
# the walk re-scores that run instead of running every check again.
_preshow_last: dict = {"facts": None, "workspace": None, "checked_at": None}


def _preshow_report() -> dict:
    generation, workspace = _preshow_generation[0], _active_workspace_name()
    facts = _preshow_facts()       # yields for seconds
    checked_at = time.time()
    # A switch or restore while it ran: these facts describe the old rig, so
    # answer this caller but keep nothing for later walk marks to re-score.
    if _preshow_generation[0] == generation and _active_workspace_name() == workspace:
        _preshow_last.update(facts=facts, workspace=workspace, checked_at=checked_at)
    return _preshow_result(facts, _preshow_walk_results(), checked_at)


def _preshow_result(facts: dict, walk: dict, checked_at: float) -> dict:
    """The answer for *facts* with *walk* (preshow.evaluate is pure and cheap).
    Carries the integrity findings and the clock, SD card and snapshot
    results too, so the page fills those panels without scanning again."""
    report = preshow.evaluate({**facts, "walk": walk})
    integrity_report = facts.get("integrity") or {}
    return {
        **report,
        "checked_at": checked_at,
        "fixtures": [{**f, "walk": walk.get(str(f["id"]))} for f in facts["fixtures"]],
        "addresses": facts["addresses"],
        "power_events": facts.get("power_events"),
        "integrity": {k: integrity_report.get(k) for k in ("status", "summary", "findings")},
        "system": {k: facts.get(k) for k in ("clock", "storage", "snapshot")},
    }


def _preshow_rescored() -> dict | None:
    """The last run's report with the walk as it is now, or None when there
    is no run for the active workspace to re-score."""
    if _preshow_last["facts"] is None or _preshow_last["workspace"] != _active_workspace_name():
        return None
    return _preshow_result(_preshow_last["facts"], _preshow_walk_results(), _preshow_last["checked_at"])


def _preshow_facts() -> dict:
    health, _ok = _healthz_status()
    fixtures = [{"id": f["id"], "name": f["name"], "stage_label": f["stage_label"]}
                for f in stage_names.stage_ordered(_workspace_fixtures_readable() or [], _load_stage_layout())]
    facts = {
        "health": health,
        "fixtures": fixtures,
        "addresses": _local_ipv4_addresses(),
        **_preshow_system_facts(),
    }
    link_ok = _qlc_link_ok() or MOCK_DMX
    facts["readback"] = _dmx_readback() if link_ok else None
    if link_ok:
        _qlc_probe_once()  # a fresh QLC+ timing, so the line isn't empty right after a restart
    try:
        facts["integrity"] = _integrity_report()
    except Exception as e:  # noqa: BLE001 - one broken check mustn't take the whole pre-show check down
        log.warning("preshow_integrity_failed", error=str(e))
        facts["integrity"] = {"status": "fail", "findings": [],
                              "summary": f"Couldn't check the show data ({type(e).__name__}: {e})"}
    facts["response_times"] = _response_times()
    facts["clock"] = _clock_check()
    facts["storage"] = _storage_check()
    facts["snapshot"] = _run_blocking(_snapshot_check)     # reads and unpacks snapshot zips
    try:
        facts["songs"] = _song_check(facts["snapshot"])
    except Exception as e:  # noqa: BLE001 - nor one song check
        log.warning("preshow_songs_failed", error=str(e))
    facts["ai_cues"] = _ai_cues()
    facts["extensions"] = EXTENSIONS.preshow_lines()
    return facts


# ----------------------------------------------------------------------------
# DMX read-back, response times and show data integrity — see probes.py and
# integrity.py. The read-back writes only to a channel no fixture uses.
# ----------------------------------------------------------------------------

_qlc_latency: "collections.deque" = collections.deque(maxlen=200)     # (ts, ms) per probe
_qlc_probe_failures: "collections.deque" = collections.deque(maxlen=200)  # ts
_hub_lag: "collections.deque" = collections.deque(maxlen=700)        # (ts, ms) per second
QLC_PROBE_EVERY_S = 15


async def _qlc_probe_async() -> float:
    """One getChannelsValues round trip for channel 1, in ms. Raises on timeout."""
    t0 = time.perf_counter()
    await _qlc_request_reply("QLC+API|getChannelsValues|1|1|1", response_marker="getChannelsValues",
                             timeout=2.0)
    return (time.perf_counter() - t0) * 1000


def _qlc_probe_once() -> float | None:
    """Time one QLC+ round trip and record it. None when it failed."""
    if not MOCK_DMX and not _qlc_link_ok():
        return None
    if _qlc_universe_limit < 1:
        return None     # reading universe 1 would hang a QLC+ that has none
    try:
        ms = _qlc_run(_qlc_probe_async(), timeout=4)
    except Exception:
        _qlc_probe_failures.append(time.time())
        return None
    _qlc_latency.append((time.time(), ms))
    return ms


def _response_time_loop() -> None:
    """Every second, how late a 1 s sleep wakes up (a stalled server wakes
    late); every QLC_PROBE_EVERY_S, one QLC+ round trip. Under eventlet this
    is a green thread, so it measures the hub every request runs on."""
    tick = 0
    while True:
        t0 = time.monotonic()
        time.sleep(1.0)
        _hub_lag.append((time.time(), max(0.0, (time.monotonic() - t0 - 1.0) * 1000)))
        tick += 1
        if _qlc_universe_live is None and tick % QLC_PROBE_EVERY_S != 0 and not MOCK_DMX:
            # Just (re)connected, or QLC+ hasn't answered yet: ask every
            # second rather than every QLC_PROBE_EVERY_S.
            try:
                _check_qlc_universes()
            except Exception as e:
                print(f"QLC+ universe count error: {e}")
        if tick % QLC_PROBE_EVERY_S == 0:
            try:
                _check_qlc_universes()
                _qlc_probe_once()
            except Exception as e:
                print(f"response-time probe error: {e}")


def _response_times(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    qlc = probes.summarize_samples(list(_qlc_latency), now)
    hub = probes.summarize_samples(list(_hub_lag), now)
    timeouts = sum(1 for t in list(_qlc_probe_failures) if now - t <= probes.WINDOW_S)
    return {"qlc": qlc, "hub": hub, "qlc_failures": timeouts,
            "window_s": probes.WINDOW_S, "loop_restarts": _qlc_loop_restarts,
            "verdict": probes.latency_verdict(qlc, hub, timeouts)}


@app.route("/api/diagnostics/response_times", methods=["GET"])
def diagnostics_response_times():
    """QLC+ round trips and server pauses over the last 10 minutes.
    ?probe=N (1-10) runs N QLC+ round trips now first."""
    try:
        n = max(0, min(10, int(request.args.get("probe", 0))))
    except (TypeError, ValueError):
        n = 0
    fresh = [_qlc_probe_once() for _ in range(n)]
    return jsonify({"success": True, "probed_ms": [None if v is None else round(v, 1) for v in fresh],
                    **_response_times()})


READBACK_STEP_S = 1.5      # one test level: write it, then read until it shows or this runs out
READBACK_RUN_TIMEOUT_S = 12
READBACK_FINISH_WAIT_S = 3.0   # after a timeout: how long the next run waits for the old one's restore


async def _dmx_readback_async(channel: int, finished=None, claim=None) -> dict:
    """See _dmx_readback_steps. *finished* (a native threading.Event) is set
    once the run has really ended, restore included, even if cancelled.
    *claim* (a dict) settles a race with the caller giving up before this
    starts: whichever of the two claims it first owns setting *finished*."""
    if claim is not None and claim.setdefault("by", "loop") != "loop":
        return {"error": "given up before it started", "steps": [], "restored": True}
    try:
        return await _dmx_readback_steps(channel)
    finally:
        if finished is not None:
            finished.set()


async def _dmx_readback_steps(channel: int) -> dict:
    """Write two test levels to *channel*, read each back, then restore it.
    QLC+ applies a write on its next tick (~20 ms), so each read retries
    briefly before giving up. Each level gets READBACK_STEP_S, so a slow
    QLC+ ends the test (2 s first read + 3 steps) well inside
    READBACK_RUN_TIMEOUT_S; and if it is cut short anyway (cancelled, a
    write failing), the channel's level is put back on the way out."""
    async def read(timeout: float = 2.0) -> int | None:
        try:
            msg = await _qlc_request_reply(f"QLC+API|getChannelsValues|1|1|{channel}",
                                           response_marker="getChannelsValues", timeout=timeout)
        except Exception:
            return None
        return _parse_channels_values(msg).get(channel)

    async def write_and_read(value: int) -> dict:
        t0 = time.perf_counter()
        deadline = time.monotonic() + READBACK_STEP_S
        await _qlc_send_commands([f"CH|{channel}|{value}"])
        got = None
        while True:
            await asyncio.sleep(0.04)
            got = await read(max(0.1, min(2.0, deadline - time.monotonic())))
            if got is None or got == value or time.monotonic() >= deadline:
                break
        return {"wrote": value, "read": got, "ms": round((time.perf_counter() - t0) * 1000, 1)}

    _dmx_probe_writes.set(True)     # this task only: see _qlc_send_raw
    before = await read()
    if before is None:
        return {"before": None, "steps": [], "restored": None, "error": "QLC+ didn't answer"}
    steps, restored = [], None
    try:
        for value in probes.test_values(before):
            step = await write_and_read(value)
            steps.append(step)
            if step["read"] is None:
                break
        back = await write_and_read(before)
        restored = back["read"] == before
    finally:
        if restored is None:        # cut short before the level went back: put it back now
            with contextlib.suppress(Exception):
                await _qlc_send_commands([f"CH|{channel}|{before}"])
    return {"before": before, "steps": steps, "restored": restored}


# The read-back running now, if any: {"done": Event, "result": dict | None}.
# Only the hub touches it. A second caller waits for that run's answer
# rather than writing the same channel at the same time (two runs read each
# other's test levels, and the later one "restores" the earlier one's 0x5A).
_readback_current: list = [None]


def _dmx_readback() -> dict:
    run = _readback_current[0]
    if run is not None:
        run["done"].wait(READBACK_RUN_TIMEOUT_S + 3)
        return dict(run["result"] or {"status": "skip", "channel": None,
                                      "detail": "Another read-back was running and hasn't finished."})
    run = {"done": threading.Event(), "result": None}
    _readback_current[0] = run
    # Set on the QLC+ loop when the read-back task has really ended. A run
    # that timed out is cancelled, and its restore may still be on its way:
    # the next run waits for it rather than writing the channel beside it (#425).
    finished = _native_threading_module().Event()
    try:
        run["result"] = _dmx_readback_run(finished)
        return dict(run["result"])
    finally:
        deadline = time.monotonic() + READBACK_FINISH_WAIT_S
        while not finished.is_set() and time.monotonic() < deadline:
            time.sleep(0.05)        # green under eventlet: the hub keeps running
        _readback_current[0] = None
        run["done"].set()


def _dmx_readback_run(finished=None) -> dict:
    """One read-back. *finished* is set when nothing more will write the
    test channel: at once if the test doesn't run, else by the task."""
    if finished is None:
        finished = _native_threading_module().Event()
    claim: dict = {}
    try:
        return _dmx_readback_checked(finished, claim)
    except BaseException:
        _readback_give_up(finished, claim)   # this request was killed
        raise


def _readback_give_up(finished, claim: dict) -> None:
    """The caller stopped waiting. If the read-back never started on the QLC+
    loop it now never will, so nothing of ours writes the channel: say so.
    If it did start, it sets *finished* itself once its restore is done.
    (dict.setdefault is atomic, so only one side wins the claim.)"""
    if claim.setdefault("by", "caller") == "caller":
        finished.set()


def _dmx_readback_checked(finished, claim=None) -> dict:
    fixtures = _workspace_fixtures_readable()
    if fixtures is None:
        finished.set()
        return {"status": "skip", "channel": None,
                "detail": "Not run: the workspace file can't be read, so there's no telling which channel is free."}
    channel = probes.pick_test_channel(integrity.patched_channels(fixtures))
    if channel is None:
        finished.set()
        return {"status": "skip", "detail": "Every channel of universe 1 is patched, so there's none free to test.",
                "channel": None}
    if not qlc_readable_channel(channel):
        finished.set()
        return {"status": "skip", "channel": None,
                "detail": "Not run: QLC+ has no universe 1 to test on."}
    claim = {} if claim is None else claim
    try:
        result = _qlc_run(_dmx_readback_async(channel, finished, claim), timeout=READBACK_RUN_TIMEOUT_S)
    except Exception as e:
        _readback_give_up(finished, claim)
        return {"status": "fail", "detail": f"QLC+ didn't answer ({type(e).__name__}).", "channel": channel}
    if result.get("error"):
        return {"status": "fail", "detail": "QLC+ didn't answer the read-back. Check the QLC+ link.",
                "channel": channel, **result}
    verdict = probes.readback_verdict(result["steps"], result["restored"])
    return {**verdict, "channel": channel, **result, "checked_at": time.time()}


@app.route("/api/diagnostics/dmx_readback", methods=["POST"])
def diagnostics_dmx_readback():
    """Write test levels to an unused channel, read QLC+'s output back, restore."""
    result = _dmx_readback()
    return jsonify({"success": result["status"] in ("ok", "warn", "skip"), **result})


_INTEGRITY_FILES = {
    "cue_lists.json": lambda: CUE_LISTS_FILE,
    "cue_stacks.json": lambda: CUE_STACKS_FILE,
    "palettes.json": lambda: PALETTES_FILE,
    "effects.json": lambda: EFFECTS_FILE,
    "fixture_groups.json": lambda: _groups_file(),
    "stage_layout.json": lambda: STAGE_LAYOUT_FILE,
    "midi_mappings.json": lambda: MIDI_MAPPINGS_FILE,
    "osc.json": lambda: OSC_SETTINGS_FILE,
    "audio_chases.json": lambda: AUDIO_CHASES_FILE,
    "chat_tools.json": lambda: CHAT_TOOLS_FILE,
}


def _integrity_report() -> dict:
    """Read every store as raw text (never through its loader, which would
    move an unreadable file aside) and scan the references between them."""
    texts = {}
    for name, where in _INTEGRITY_FILES.items():
        try:
            texts[name] = where().read_text()
        except FileNotFoundError:
            texts[name] = None
        except (OSError, UnicodeDecodeError) as e:
            texts[name] = f"\x00unreadable: {e}"
    quarantined = set()
    for d in {where().parent for where in _INTEGRITY_FILES.values()}:
        try:
            quarantined.update(p.name for p in d.glob("*.corrupt-*"))
        except OSError:
            pass
    fixtures, functions, ws_error = [], [], None
    try:
        root = _workspace_root()
        fixtures = get_workspace_fixtures(root)
        functions = [{"id": f.get("ID"), "name": f.get("Name", ""), "type": f.get("Type")}
                     for f in _engine_functions(_engine_element(root))]
    except FileNotFoundError:
        ws_error = "The workspace file is missing."
    except ET.ParseError as e:
        ws_error = f"The workspace file can't be read ({e})."
    audio_saved = {}
    try:
        for cl in json.loads(texts.get("cue_lists.json") or "{}").get("cue_lists", []):
            if isinstance(cl, dict) and cl.get("audio_file") and _is_int_like(cl.get("id")):
                audio_saved[cl["id"]] = _cue_list_audio_source(cl) is not None
    except (ValueError, AttributeError, TypeError):
        pass
    report = integrity.scan(texts, fixtures, functions, quarantined=sorted(quarantined),
                            audio_saved=audio_saved, workspace_error=ws_error)
    return {**report, "checked_at": time.time()}


def _is_int_like(v) -> bool:
    try:
        int(v)
        return not isinstance(v, bool)
    except (TypeError, ValueError):
        return False


@app.route("/api/diagnostics/integrity", methods=["GET"])
def diagnostics_integrity():
    """Every reference between timelines, cue stacks, palettes, effects,
    groups and the workspace, plus files that don't parse. Read-only."""
    return jsonify({"success": True, **_integrity_report()})


# ----------------------------------------------------------------------------
# Clock, SD card, snapshot age and deployed version — see system_checks.py
# ----------------------------------------------------------------------------

DEPLOY_STAMP_FILE = Path(__file__).parent / ".deployed.json"   # written by scripts/deploy.sh
SNAPSHOT_MATCH_LOOKBACK = 5
# Where the browser looks up the latest release ("" turns the lookup off).
RELEASES_REPO = os.getenv("RELEASES_REPO", "gfargo/lights-pi").strip()


def _clock_check(host=None) -> dict:
    host = host or HOST
    result = host.clock_status()
    info = system_checks.parse_timedatectl(result["output"]) if result["success"] else None
    return {**system_checks.clock_verdict(info, host.uptime_s()), "info": info}


def _storage_write_test() -> dict:
    """Write, sync, read back and delete a small file in the show's folder."""
    # Its own file per call: two checks at once (the page and the MCP tool,
    # say) mustn't overwrite or delete each other's before the read-back.
    path = WORKSPACE_DIR / f".selftest-{os.getpid()}-{os.urandom(6).hex()}.tmp"
    payload = os.urandom(4096)
    t0 = time.perf_counter()
    try:
        WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        ok = path.read_bytes() == payload
        return {"ok": ok, "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": None if ok else "what was read back didn't match"}
    except OSError as e:
        return {"ok": False, "ms": None, "error": e.strerror or str(e)}
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _storage_check(host=None) -> dict:
    host = host or HOST
    log = host.storage_log() if host.can("pi_health") and not MOCK_DMX else {"success": False}
    errors = system_checks.parse_storage_errors(log.get("output") or "") if log.get("success") else None
    mounts = host.mounts()
    read_only = system_checks.root_read_only(mounts) if mounts is not None else None
    write = _run_blocking(_storage_write_test)      # an fsync: off the hub
    return {**system_checks.storage_verdict(errors, read_only, write),
            "errors": errors, "read_only": read_only, "write_test": write}


def _snapshot_check(now: float | None = None) -> dict:
    """Is the show as it is now saved in a snapshot? Compares the files'
    contents with the newest few snapshots (a restore leaves the show matching
    an older one, with the automatic pre-restore snapshot newest)."""
    now = time.time() if now is None else now
    names = sorted((p.name for p in SNAPSHOT_DIR.glob("*.zip") if show_snapshot.safe_file(p.name)),
                   reverse=True) if SNAPSHOT_DIR.is_dir() else []
    current = _snapshot_collect()
    labels = {m: label for m, (label, _json) in show_snapshot.MEMBERS.items()}
    labels[show_snapshot.FIXTURE_PREFIX] = show_snapshot.FIXTURE_LABEL
    labels[show_snapshot.WAVEFORM_PREFIX] = show_snapshot.WAVEFORM_LABEL
    newest = matched = None
    changed: list = []
    for file in names[:SNAPSHOT_MATCH_LOOKBACK]:
        try:
            manifest, files, err = show_snapshot.unpack((SNAPSHOT_DIR / file).read_bytes())
        except OSError:
            continue
        if err:
            continue
        info = {"file": file, "name": manifest.get("name"), "created": manifest.get("created"),
                "note": manifest.get("note")}
        diff = system_checks.changed_members(
            *show_snapshot.comparable(current, files, show_snapshot.covers(manifest)), labels)
        if newest is None:
            newest, changed = info, diff
        if not diff:
            matched = info
            break
    verdict = system_checks.snapshot_verdict(newest, matched, changed, now)
    return {**verdict, "newest": newest, "matched": matched, "changed": [] if matched else changed}


def _song_check(snapshot: dict | None) -> dict | None:
    """The pre-show Songs line: a timeline whose stored song isn't on disk,
    or isn't the one recorded in the snapshot the show matches. Hashing a
    song is cached per file version (_song_identity), and songs stored by
    content carry their hash in the name. Reads the file as it is, like
    _ai_cues: the pre-show check only reads."""
    try:
        data = json.loads(CUE_LISTS_FILE.read_text())
    except (OSError, ValueError):
        return None
    lists = data.get("cue_lists") if isinstance(data, dict) else None
    lists = [cl for cl in lists if isinstance(cl, dict) and "id" in cl] if isinstance(lists, list) else []
    matched = (snapshot or {}).get("matched") or {}
    recorded = None
    if matched.get("file") and show_snapshot.safe_file(matched["file"]):
        manifest = show_snapshot.read_manifest(SNAPSHOT_DIR / matched["file"])
        recorded = show_snapshot.recorded_songs(manifest) if manifest else None
    return song_library.song_line(lists, _songs_on_disk(lists), recorded, matched.get("name"))


def _deploy_stamp(run=None) -> dict | None:
    run = run or execute_command
    try:
        return system_checks.parse_deploy_stamp(DEPLOY_STAMP_FILE.read_text())
    except OSError:
        pass
    # A git checkout (a workstation): describe it the way deploy.sh would.
    if not (SCRIPT_DIR / ".git").exists():
        return None
    describe = run(f"git -C '{SCRIPT_DIR}' describe --tags --always --dirty")
    commit = run(f"git -C '{SCRIPT_DIR}' rev-parse HEAD")
    branch = run(f"git -C '{SCRIPT_DIR}' rev-parse --abbrev-ref HEAD")
    if not describe["success"]:
        return None
    return system_checks.parse_deploy_stamp(json.dumps({
        "describe": describe["output"].strip(), "commit": commit["output"].strip(),
        "branch": branch["output"].strip(), "deployed_at": None}))


@app.route("/api/diagnostics/version", methods=["GET"])
def diagnostics_version():
    """What's deployed. ?latest=v2.27.0 (the browser asks GitHub; the Pi may
    be offline) compares it with the newest release."""
    stamp = _deploy_stamp()
    latest = (request.args.get("latest") or "").strip()[:20] or None
    return jsonify({"success": True, "deployed": stamp, "latest": latest, "releases_repo": RELEASES_REPO,
                    **system_checks.version_verdict(stamp, latest)})


@app.route("/api/diagnostics/system_checks", methods=["GET"])
def diagnostics_system_checks():
    """Clock, SD card and snapshot checks (the card check writes and deletes
    one 4 KB file in ~/.qlcplus)."""
    return jsonify({"success": True, "clock": _clock_check(), "storage": _storage_check(),
                    "snapshot": _run_blocking(_snapshot_check)})


@app.route("/api/preshow", methods=["GET"])
def preshow_check():
    """The pre-show check: one verdict plus every check behind it."""
    return jsonify({"success": True, **_preshow_report()})


@app.route("/api/preshow/walk", methods=["POST"])
def preshow_walk():
    """Record the operator's verdict for one fixture in the walk.

    Body: {"fixture_id": 3, "result": "pass" | "fail" | null}   (null clears it)
    or {"reset": true} to start the walk again.
    """
    body = request.get_json(silent=True) or {}
    if body.get("reset"):
        _preshow_walk_reset()
        return jsonify({"success": True, "walk": {}, "report": _preshow_rescored()})
    try:
        fixture_id = int(body.get("fixture_id"))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"success": False, "error": "fixture_id is required"}), 400
    fixtures = _workspace_fixtures_readable()
    if fixtures is None:
        return jsonify({"success": False, "error": "The workspace file can't be read"}), 409
    if not any(int(f["id"]) == fixture_id for f in fixtures):
        return jsonify({"success": False, "error": f"Fixture {fixture_id} not found"}), 404
    result = body.get("result")
    walk = _preshow_walk_results()
    if result is None:
        walk.pop(str(fixture_id), None)
    elif isinstance(result, str) and result in preshow.WALK_RESULTS:
        walk[str(fixture_id)] = result
        _preshow_walk["workspace"] = _active_workspace_name()
    else:
        return jsonify({"success": False, "error": "result must be \"pass\", \"fail\" or null"}), 400
    return jsonify({"success": True, "walk": walk, "report": _preshow_rescored()})


# ----------------------------------------------------------------------------
# Diagnostics summary — see diag_summary.py
# ----------------------------------------------------------------------------
#
# A green thread wakes every DIAG_SUMMARY_INTERVAL_S and hands the gathering
# to eventlet's thread pool (_run_blocking): commands run there with the
# unpatched subprocess, files are read and parsed there, and nothing in it
# touches a green primitive (no logging, locks, events or queues; errors come
# back as data). It never talks to QLC+ and writes no DMX: the QLC+ line is
# the link state the server already keeps. Back on the hub the facts are
# scored (pure, well under a millisecond) and the summary is swapped in
# whole, so the route only reads it and asking often costs nothing.

DIAG_SUMMARY_ENABLED = os.getenv("DIAG_SUMMARY", "1").lower() not in ("0", "false", "no")
try:
    DIAG_SUMMARY_INTERVAL_S = max(1.0, float(os.getenv("DIAG_SUMMARY_INTERVAL_S", "60")))
except ValueError:
    DIAG_SUMMARY_INTERVAL_S = 60.0
DIAG_SUMMARY_FIRST_DELAY_S = 5.0     # let startup settle before the first pass


def _diag_summary_empty() -> dict:
    # "last" and "restart_times" are monotonic; "checked_at" and each signal's since are wall
    # time, and "clock_offset" is wall minus monotonic as those were stamped.
    return {"ready": False, "facts": {}, "last": {}, "checked_at": {}, "signals": {}, "details": {},
            "seq": 0, "restart_times": [], "restart_total": None, "clock_offset": None,
            "boot_id": None, "app_version": None, "uptime": None, "gather": None}


_diag_summary: dict = _diag_summary_empty()


def _diag_summary_gather(tiers: list, host, run, want_version: bool, now: float) -> dict:
    """The facts for *tiers*. Runs in the thread pool: it must touch no green
    primitive, so *host* and *run* run commands with the unpatched subprocess
    and every error is returned under "_errors" for the hub to log."""
    wall0, cpu0 = time.perf_counter(), time.thread_time()
    facts: dict = {}
    errors: dict = {}

    def attempt(name, fn, default=None):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - one broken fact mustn't lose the rest
            errors[name] = f"{type(e).__name__}: {e}"
            return default

    pi = host.can("pi_health") and not MOCK_DMX
    if "fast" in tiers:
        adapter = _dmx_adapter_state(on_error=lambda msg: errors.__setitem__("dmx_adapter", msg))
        facts["health"] = attempt("health", lambda: _healthz_status(dmx_adapter=adapter)[0], {})
        facts["fixture_count"] = len(attempt("workspace", _workspace_fixtures_readable) or [])
        facts["temp_c"] = attempt("temperature", host.cpu_temp_c)
        facts["power"] = facts["services"] = None
        if pi:
            flags = attempt("power", host.power_flags) or {}
            facts["power"] = _decode_throttled(flags["output"]) if flags.get("success") else None
            facts["services"] = attempt("services", lambda: host.unit_states(_preshow_units(host)))
        facts["uptime_s"] = attempt("uptime", host.uptime_s)
        facts["boot_id"] = attempt("boot_id", host.boot_id)
    if "slow" in tiers:
        facts["disk"] = attempt("disk", _disk_usage_facts)
        facts["clock"] = attempt("clock", lambda: _clock_check(host))
        facts["storage"] = attempt("storage", lambda: _storage_check(host))   # writes one 4 KB file
        facts["wifi"] = facts["power_events"] = None
        if pi:
            facts["power_events"] = attempt("power_events", lambda: _power_events_summary(now, host))
            wifi = attempt("wifi", host.wifi_status) or {}
            facts["wifi"] = preshow.parse_nmcli_wifi(wifi["output"]) if wifi.get("success") else None
    if "scan" in tiers:
        report = attempt("integrity", _integrity_report)
        facts["integrity"] = report if report is not None else {
            "status": "fail", "findings": [], "summary": f"Couldn't check the show data ({errors['integrity']})"}
    if want_version:
        stamp = attempt("version", lambda: _deploy_stamp(run=run))
        facts["app_version"] = (stamp or {}).get("describe")
    facts["_errors"] = errors
    facts["_cost"] = {"ms": round((time.perf_counter() - wall0) * 1000, 1),
                      "cpu_ms": round((time.thread_time() - cpu0) * 1000, 1)}
    return facts


def _diag_summary_clock() -> float:
    """A monotonic clock for the summary: setting the time doesn't move it, and
    it counts time asleep. time.monotonic() stops during sleep on Linux and
    macOS, which would read as the wall clock jumping forward on wake."""
    clock_id = getattr(time, "CLOCK_BOOTTIME", None)      # Linux
    if clock_id is None and sys.platform == "darwin":
        clock_id = time.CLOCK_MONOTONIC
    return time.monotonic() if clock_id is None else time.clock_gettime(clock_id)


def _diag_summary_refresh(now: float | None = None, mono: float | None = None, *, gather=None) -> dict:
    """One pass: gather the tiers that are due (in the pool), score them on
    the hub, and swap in the new summary. *now* is wall time and *mono* the
    monotonic clock the schedule runs on; *gather* replaces the pool step in
    tests. Returns the new state."""
    global _diag_summary
    now = time.time() if now is None else now
    mono = _diag_summary_clock() if mono is None else mono
    prev = _diag_summary
    tiers = diag_summary.due_tiers(prev["last"], mono, DIAG_SUMMARY_INTERVAL_S)
    if not tiers:
        return prev
    _native_subprocess()            # on the hub: original() swaps sys.modules while it imports
    host = HOST.with_runner(_execute_command_native)
    want_version = not prev["ready"]      # what's deployed only changes with a restart
    if gather is None:
        def gather():
            return _run_blocking(_diag_summary_gather, tiers, host, _execute_command_native, want_version, now)
    found = gather()
    for part, error in (found.pop("_errors", None) or {}).items():
        log.warning("diag_summary_gather_failed", part=part, error=error)
    cost = found.pop("_cost", None)

    # In-memory facts, read on the hub.
    if "fast" in tiers:
        found["qlc_web"] = ({"wedged": _qlc_watch["wedged"], "since": _qlc_watch["since"]}
                            if QLC_WATCHDOG_ENABLED and HOST.can("pi_health") and not MOCK_DMX else None)
        found["response_times"] = _response_times(now)
        found["qlc_restarts"] = _qlc_watch["restarts"] + _qlc_loop_restarts
    facts = {**prev["facts"], **found}
    restart_times, restart_total = prev["restart_times"], prev["restart_total"]
    if "qlc_restarts" in found:
        restart_times = diag_summary.count_restarts(restart_times, found["qlc_restarts"], restart_total, mono)
        restart_total = found["qlc_restarts"]
    scored = diag_summary.signals_from_facts(facts, restarts_last_hour=len(restart_times))
    # The clock may have been set (NTP, after a boot with no real-time clock): move the older stamps.
    jump, offset = diag_summary.clock_step(prev["clock_offset"], now, mono)
    if jump:
        log.info("diag_summary_clock_set", seconds=round(jump))
    signals, checked_at = diag_summary.restamp(prev["signals"], prev["checked_at"], jump)
    signals, changed = diag_summary.advance(signals, scored, now)
    uptime = prev["uptime"]
    if found.get("uptime_s") is not None:
        uptime = (found["uptime_s"], time.monotonic())
    state = {
        "ready": True, "facts": facts, "last": {**prev["last"], **dict.fromkeys(tiers, mono)},
        "checked_at": {**checked_at, **dict.fromkeys(tiers, now)}, "clock_offset": offset,
        "signals": signals, "details": {sid: detail for sid, (_s, _v, detail) in scored.items()},
        "seq": prev["seq"] + changed, "restart_times": restart_times, "restart_total": restart_total,
        "boot_id": found.get("boot_id") or prev["boot_id"],
        "app_version": found.get("app_version") or prev["app_version"],
        "uptime": uptime, "gather": {"tiers": tiers, **(cost or {})},
    }
    _diag_summary = state
    return state


def _diag_summary_loop() -> None:
    time.sleep(min(DIAG_SUMMARY_FIRST_DELAY_S, DIAG_SUMMARY_INTERVAL_S))
    while True:
        try:
            _diag_summary_refresh()
        except Exception as e:  # noqa: BLE001 - keep the timer alive
            log.warning("diag_summary_failed", error=f"{type(e).__name__}: {e}")
        time.sleep(DIAG_SUMMARY_INTERVAL_S)


def _diag_summary_show() -> dict:
    with _active_cue_lists_lock:
        cue_list_ids = list(_active_cue_lists)
    running = show_state.running(_cue_stack_state(), cue_list_ids)
    return diag_summary.show_block(running, _stack_rt.get("blackout", False),
                                   grand_master.percent(_grand_master_level))


@app.route("/api/diagnostics/summary", methods=["GET"])
def diagnostics_summary():
    """The cheap pre-show checks as compact data, for anything that watches
    the rig on a timer. Read-only: it answers from what the background
    gatherer last found (fast checks every minute, disk, Wi-Fi, SD card and
    clock every 5, show data every 15), never runs a check itself and never
    writes DMX. ?detail=1 adds each signal's sentence and the gatherer's
    last pass. 503 until the first pass has run (a few seconds after start)."""
    state = _diag_summary
    if not state["ready"]:
        reason = ("The diagnostics summary is turned off (DIAG_SUMMARY=0)." if not DIAG_SUMMARY_ENABLED
                  else "The first check hasn't run yet; try again in a few seconds.")
        resp = jsonify({"v": diag_summary.VERSION, "error": reason})
        resp.status_code = 503
        resp.headers["Retry-After"] = "5"
        return resp
    uptime = None
    if state["uptime"] is not None:
        uptime = state["uptime"][0] + (time.monotonic() - state["uptime"][1])
    detail = (request.args.get("detail") or "").lower() in ("1", "true", "yes")
    body = diag_summary.payload(state, uptime_s=uptime, details=detail, show=_diag_summary_show())
    if detail:
        body["gather"] = state["gather"]
    resp = jsonify(body)
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ----------------------------------------------------------------------------
# Support bundle — see support_bundle.py (what goes in) and redact.py
# ----------------------------------------------------------------------------
#
# Built for a Pi 3 in the middle of a show: the hub only copies what is already
# in memory, and everything else (commands, files, redaction, zipping) runs in
# eventlet's thread pool, so like the summary's gatherer it must touch no green
# primitive. It reads; it never talks to QLC+, writes DMX, scans Wi-Fi or
# writes to the card. One at a time.

_support_bundle_lock = threading.Lock()
SUPPORT_BUNDLE_PACKAGES = ("flask", "flask-socketio", "eventlet", "gunicorn", "websockets", "anthropic",
                           "openai", "numpy", "python-rtmidi", "python-osc")


def _support_bundle_redactor(host) -> redact.Redactor:
    """Knows every secret the server can see: its own environment, the .env
    files beside it (read only to be struck out), the session key and the
    password of a QLC+ it runs itself."""
    sources = [dict(os.environ)]
    for path in (Path(__file__).parent / ".env", SCRIPT_DIR / ".env", SCRIPT_DIR / "mcp-server" / ".env"):
        try:
            sources.append(redact.parse_env_text(path.read_text(errors="replace")))
        except OSError:
            continue
    qlc = host.qlc_auth
    sources.append({"SESSION_SECRET": str(app.secret_key or ""), "QLC_PASSWORD": qlc[1] if qlc else ""})
    return redact.Redactor(redact.secret_values(*sources), home=str(Path.home()))


def _support_bundle_hub_facts() -> dict:
    """What only the hub should read: the last pre-show run, the summary and
    the timings. Nothing here runs a check."""
    state, summary, reason = _diag_summary, None, None
    if state["ready"]:
        uptime = None
        if state["uptime"] is not None:
            uptime = state["uptime"][0] + (time.monotonic() - state["uptime"][1])
        summary = diag_summary.payload(state, uptime_s=uptime, details=True, show=_diag_summary_show())
    else:
        reason = "it is turned off (DIAG_SUMMARY=0)" if not DIAG_SUMMARY_ENABLED else "no pass has run yet"
    return {"summary": summary, "summary_reason": reason, "preshow": _preshow_rescored(),
            "write_test": (state["facts"].get("storage") or {}).get("write_test"),
            "response_times": _response_times(),
            "extensions": [record.to_json() for record in EXTENSIONS.records]}


def _support_bundle_versions() -> dict:
    found = {}
    for name in SUPPORT_BUNDLE_PACKAGES:
        try:
            found[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            continue
    return found


def _support_bundle_system(hub: dict, host, run) -> dict:
    """system.json. A fact this machine can't give is null; one that fails is
    reported in "errors" and the rest still come."""
    errors: dict = {}

    def attempt(name, fn):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - one broken fact mustn't lose the rest
            errors[name] = f"{type(e).__name__}: {e}"
            return None

    stamp = attempt("version", lambda: _deploy_stamp(run=run)) or {}
    memory = attempt("memory", host.meminfo) or {}
    out = {
        "app_version": stamp.get("describe"), "commit": stamp.get("commit"), "deployed_at": stamp.get("deployed_at"),
        "host": host.name, "mock_dmx": MOCK_DMX, "output_mode": OUTPUT["mode"],
        "python": platform.python_version(), "platform": platform.platform(),
        "packages": attempt("packages", _support_bundle_versions),
        "uptime_s": attempt("uptime", host.uptime_s),
        "cpu_temp_c": attempt("temperature", host.cpu_temp_c),
        "memory_kb": {k: memory[k] for k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree") if k in memory},
        "disk": attempt("disk", _disk_usage_facts),
        "clock": attempt("clock", lambda: _clock_check(host)),
        "response_times": hub["response_times"],
        "extensions": support_bundle.extensions_part(hub["extensions"]),
    }
    if host.can("pi_health") and not MOCK_DMX:
        def power():
            flags = host.power_flags()
            return {"flags": _decode_throttled(flags["output"]) if flags.get("success") else None,
                    "brown_outs_last_day": _power_events_summary(time.time(), host)}

        def sd_card():
            log_ = host.storage_log()
            mounts = host.mounts()
            return {"kernel_log": system_checks.parse_storage_errors(log_.get("output") or "")
                    if log_.get("success") else None,
                    "read_only": system_checks.root_read_only(mounts) if mounts is not None else None,
                    "last_write_test": hub["write_test"]}

        def qlc_package():
            found = host.qlc_package_version()
            return _qlc_package_status(found.get("output")) if found.get("success") else None

        def usb_dmx():
            found = host.usb_listing()
            return _filter_dmx_usb_lines(found.get("output", "").splitlines()) if found.get("success") else None

        out.update(pi_model=attempt("pi_model", host.pi_model), power=attempt("power", power),
                   boot_history=attempt("boot_history", lambda: _analyze_boot_history(*host.boot_journals())),
                   sd_card=attempt("sd_card", sd_card), qlc_package=attempt("qlc_package", qlc_package),
                   usb_dmx=attempt("usb_dmx", usb_dmx))
    if errors:
        out["errors"] = errors
    return out


def _support_bundle_snapshot(bundle, redactor) -> None:
    what = "Show snapshot"
    paths = [*_snapshot_paths().values(), *_waveform_files(), _stage_background_file()]
    size = 0
    for path in paths:
        try:
            size += path.stat().st_size if path is not None else 0
        except OSError:
            continue
    if size > support_bundle.SNAPSHOT_MAX_BYTES:
        bundle.omit(what, "the show's files are too big for a bundle; save a snapshot and attach it on its own")
        return
    files = _snapshot_collect()
    if "workspace.qxw" not in files:
        bundle.omit(what, "there is no workspace")
        return
    files, damaged = support_bundle.redact_files(files, redactor)
    if files is None:
        bundle.omit(what, f"{redactor.text(damaged)} holds a password or key that couldn't be struck out "
                          "without damaging the file")
        return
    data = show_snapshot.pack("Support bundle", files, created=time.time(),
                              workspace_name=redactor.show(_active_workspace_name()))
    bundle.add("show_snapshot.zip", "The show as it is now (restore it from Check, Show snapshots)", data)


def _support_bundle_build(hub: dict, host, run, *, snapshot: bool, chat: bool) -> bytes:
    """The zip. Runs in the thread pool: no logging, locks, events or queues."""
    started, created = time.monotonic(), time.time()
    redactor = _support_bundle_redactor(host)
    bundle = support_bundle.Bundle()

    def part(what, fn):
        if time.monotonic() - started > support_bundle.TIME_BUDGET_S:
            bundle.omit(what, "the bundle was taking too long")
            return
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - send what could be read
            bundle.omit(what, f"couldn't be read ({type(e).__name__})")

    def summary():
        if hub["summary"] is None:
            bundle.omit("Diagnostics summary", hub["summary_reason"])
        else:
            bundle.add_json("diagnostics_summary.json", "The background checks' last results",
                            redactor.data(hub["summary"]))

    def preshow_result():
        if hub["preshow"] is None:
            bundle.omit("Pre-show check result",
                        "none has run for this workspace since the server started; run it in Check and "
                        "download again (diagnostics_summary.json has the quick checks)")
        else:
            bundle.add_json("preshow_check.json", "The last pre-show check and the fixture walk",
                            redactor.data(support_bundle.preshow_part(hub["preshow"])))

    def system():
        bundle.add_json("system.json", "Versions, uptime, temperature, power, SD card, disk and clock",
                        redactor.data(_support_bundle_system(hub, host, run)))
        if not (host.can("pi_health") and not MOCK_DMX):
            bundle.omit("Power and throttling history, SD card health", "only a Raspberry Pi reports them")

    def fixtures():
        try:
            universes = output_patch.read_universes(WORKSPACE_PATH.read_bytes())
        except OSError:
            universes = []
        bundle.add_json("fixtures.json", "Fixtures as patched and the DMX output patch", redactor.data(
            support_bundle.fixtures_part(_workspace_fixtures_readable(), universes,
                                         workspace=_active_workspace_name(), output_mode=OUTPUT["mode"])))

    def service_log(source):
        result = host.read_log(source, support_bundle.LOG_LINES)
        if not (result.get("output") or "").strip():
            why = "the log is empty" if result.get("success") else redactor.text(result.get("error") or "")[:200]
            bundle.omit(f"{source} log", why.strip() or "couldn't be read")
            return
        bundle.add(f"logs/{source}.log", f"Recent log of {source}",
                   support_bundle.log_text(result["output"], redactor))

    def chat_history():
        if not CHAT_DB_STATUS["ok"]:
            bundle.omit("Chat history", "the chat database can't be read")
            return
        rows = chat_store.list_conversations(CHAT_DB_PATH)
        newest = ((row, chat_store.get_messages(CHAT_DB_PATH, row["id"]))
                  for row in rows[:support_bundle.CHAT_CONVERSATIONS])
        bundle.add_json("chat_history.json", "Recent chat conversations",
                        support_bundle.chat_part(newest, redactor, total=len(rows)))

    part("Diagnostics summary", summary)
    part("Pre-show check result", preshow_result)
    part("System information", system)
    part("Fixtures and output patch", fixtures)
    if not host.can("logs"):
        bundle.omit("Service logs", "this machine has none the server can read")
    else:
        for source in support_bundle.LOG_SOURCES:
            if source in host.log_sources:
                part(f"{source} log", lambda source=source: service_log(source))
    if snapshot:
        part("Show snapshot", lambda: _support_bundle_snapshot(bundle, redactor))
    else:
        bundle.omit("Show snapshot", "not ticked")
    if chat:
        part("Chat history", chat_history)
    else:
        bundle.omit("Chat history", "not ticked")
    bundle.omit("Settings, .env files and passwords", "never included")
    return bundle.build(created)


@app.route("/api/diagnostics/support_bundle", methods=["POST"])
def diagnostics_support_bundle():
    """Download a zip to attach to a bug report: recent service logs, the last
    pre-show check, system information, the diagnostics summary and the fixture
    and output patch, with secrets struck out. Body (both off unless true):
    {"snapshot": true} adds the show, {"chat": true} the chat history. It never
    runs a check, a scan or a DMX test. 429 while another is being built."""
    body = request.get_json(silent=True) or {}
    if not _support_bundle_lock.acquire(blocking=False):
        resp = jsonify({"success": False, "error": "A support bundle is already being made. Try again shortly."})
        resp.status_code = 429
        resp.headers["Retry-After"] = "10"
        return resp
    started = time.monotonic()
    try:
        _native_subprocess()        # on the hub: original() swaps sys.modules while it imports
        data = _run_blocking(_support_bundle_build, _support_bundle_hub_facts(),
                             HOST.with_runner(_execute_command_native), _execute_command_native,
                             snapshot=body.get("snapshot") is True, chat=body.get("chat") is True)
    except Exception as e:  # noqa: BLE001 - answer in words the page can show
        log.warning("support_bundle_failed", error=f"{type(e).__name__}: {e}")
        return jsonify({"success": False, "error": "The support bundle couldn't be made; see the server log."}), 500
    finally:
        _support_bundle_lock.release()
    log.info("support_bundle_built", bytes=len(data), elapsed_ms=round((time.monotonic() - started) * 1000))
    resp = send_file(io.BytesIO(data), mimetype="application/zip", as_attachment=True,
                     download_name=support_bundle.file_name(time.time()), max_age=0)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _snapshot_paths() -> dict:
    """Snapshot member → where it lives right now."""
    return {
        "workspace.qxw": WORKSPACE_PATH,
        "cue_lists.json": CUE_LISTS_FILE,
        "cue_stacks.json": CUE_STACKS_FILE,
        "fixture_groups.json": _groups_file(),
        "midi_mappings.json": MIDI_MAPPINGS_FILE,
        "osc.json": OSC_SETTINGS_FILE,
        "stage_layout.json": STAGE_LAYOUT_FILE,
        "audio_chases.json": AUDIO_CHASES_FILE,
        "effects.json": EFFECTS_FILE,
        "palettes.json": PALETTES_FILE,
        "chat_tools.json": CHAT_TOOLS_FILE,
        "rehearsal_marks.json": REHEARSAL_MARKS_FILE,
    }


_song_hashes: dict = {}     # (path, size, mtime_ns) → sha256


def _song_identity(path: Path) -> dict | None:
    """{"file", "bytes", "sha256"} of a stored song, or None when it can't
    be read. A song can be 100 MB, so it is hashed off the hub and once per
    version of the file."""
    try:
        st = path.stat()
    except OSError:
        return None
    named = song_library.name_sha(path.name)
    if named:       # stored by content: the name is the hash
        return {"file": path.name, "bytes": st.st_size, "sha256": named}
    key = (str(path), st.st_size, st.st_mtime_ns)
    digest = _song_hashes.get(key)
    if digest is None:
        def work() -> str:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            return h.hexdigest()
        try:
            digest = _run_blocking(work)
        except OSError:
            return None
        for old in [k for k in _song_hashes if k[0] == key[0]]:
            _song_hashes.pop(old, None)
        _song_hashes[key] = digest
    return {"file": path.name, "bytes": st.st_size, "sha256": digest}


def _songs_on_disk(cue_lists: list) -> dict:
    """{cue list id as text: _song_identity} for the lists whose stored song is there."""
    songs = {}
    for cl in cue_lists if isinstance(cue_lists, list) else []:
        try:
            path = _stored_audio_path(cl)
        except (AttributeError, KeyError, TypeError, ValueError):     # not a cue list
            continue
        identity = _song_identity(path) if path is not None else None
        if identity is not None:
            songs[str(cl["id"])] = identity
    return songs


def _waveform_files() -> list:
    return sorted(CUE_AUDIO_DIR.glob("cue_list_*.peaks.json")) if CUE_AUDIO_DIR.is_dir() else []


def _snapshot_collect() -> dict:
    files = {}
    # A restore can remove a member between exists() and the read (this runs
    # off the hub, beside it): a file that's gone is a file the show lacks.
    for member, path in _snapshot_paths().items():
        try:
            files[member] = path.read_bytes()
        except FileNotFoundError:
            continue
    background = _stage_background_file()
    if background is not None:
        try:
            files[background.name] = background.read_bytes()
        except FileNotFoundError:
            pass
    for path in _waveform_files():
        member = show_snapshot.WAVEFORM_PREFIX + path.name
        try:
            if show_snapshot.is_waveform_member(member) and path.stat().st_size <= show_snapshot.MAX_MEMBER_BYTES:
                files[member] = path.read_bytes()
        except OSError:
            continue
    if "workspace.qxw" in files:
        files.update(show_snapshot.fixture_members(files["workspace.qxw"], _user_fixture_files()))
    return files


def _user_fixture_files() -> dict:
    """The .qxf files in the user fixtures folder: {path under it: bytes}."""
    base = fixture_definitions.USER_FIXTURE_DIR
    files = {}
    for path in base.rglob("*.qxf") if base.is_dir() else []:
        try:
            files[path.relative_to(base).as_posix()] = path.read_bytes()
        except OSError:
            continue
    return files


def _install_snapshot_fixtures(files: dict) -> int:
    """Put a snapshot's custom definitions in the user fixtures folder. A
    replaced file is kept beside the new one as <name>.qxf.bak."""
    writes = show_snapshot.plan_fixture_install(files, _user_fixture_files())
    for name, content, replaces in writes:
        path = fixture_definitions.USER_FIXTURE_DIR / name
        if replaces:
            _write_file_atomic(path.with_name(f"{path.name}.bak"), path.read_bytes())
        _write_file_atomic(path, content)
    if writes:
        fixture_definitions.reload_definitions()
    return len(writes)


def _snapshot_pack(name: str, note: str = "", auto: bool = False) -> tuple[bytes, float]:
    """The show as it is now, as a snapshot zip, and when it was taken."""
    files = _snapshot_collect()
    if "workspace.qxw" not in files:
        raise FileNotFoundError("There is no workspace to snapshot")
    created = time.time()
    try:
        cue_lists = json.loads(files.get("cue_lists.json") or b"{}").get("cue_lists")
    except (ValueError, AttributeError):
        cue_lists = []
    data = show_snapshot.pack(name, files, created=created, workspace_name=_active_workspace_name(),
                              note=("auto" if auto else note), auto=auto,
                              songs=_songs_on_disk(cue_lists))
    return data, created


def _snapshot_saved(snap: dict, *, auto: bool, uploaded: bool = False) -> None:
    _emit("snapshot_saved", {"file": snap["file"], "name": snap.get("name"), "note": snap.get("note"),
                             "auto": auto, "uploaded": uploaded})


def _snapshot_save(name: str, note: str = "", auto: bool = False) -> dict:
    data, created = _snapshot_pack(name, note, auto)
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    file = show_snapshot.file_name(name, created)
    path = SNAPSHOT_DIR / file
    n = 1
    while path.exists():                              # two saves in one second
        n += 1
        file = show_snapshot.file_name(f"{name} {n}", created)
        path = SNAPSHOT_DIR / file
    _write_file_atomic(path, data)
    if auto:
        _snapshot_prune_auto()
    manifest = show_snapshot.read_manifest(data) or {}
    snap = show_snapshot.describe(manifest, file, len(data))
    _snapshot_saved(snap, auto=auto)
    return snap


def _extension_snapshot(name: str, note: str, keep: bool) -> bytes:
    """ctx.snapshot(): the zip's bytes; saved in the list only with *keep*.
    Reading and zipping the show takes a while on a Pi: off the hub."""
    def pack() -> bytes:
        if keep:
            return (SNAPSHOT_DIR / _snapshot_save(name, note=note)["file"]).read_bytes()
        return _snapshot_pack(name, note)[0]
    return _run_blocking(pack)


def _snapshot_prune_auto() -> None:
    autos = [s for s in _snapshot_list() if s["auto"]]
    for old in autos[SNAPSHOT_KEEP_AUTO:]:
        (SNAPSHOT_DIR / old["file"]).unlink(missing_ok=True)
    # Songs kept only for those snapshots can go now. Only on the hub: this
    # also runs in eventlet's pool (an extension's snapshot), where logging
    # mustn't be touched; the next prune catches what this one skips.
    if autos[SNAPSHOT_KEEP_AUTO:] and not _must_defer_to_hub():
        _prune_songs()


def _snapshot_list() -> list:
    """Saved snapshots, newest first."""
    if not SNAPSHOT_DIR.is_dir():
        return []
    out = []
    for path in SNAPSHOT_DIR.glob("*.zip"):
        if not show_snapshot.safe_file(path.name):
            continue
        # From the file, not its bytes: only the zip's directory and manifest
        # are read, not tens of MB of floor plans and songs per snapshot.
        try:
            size = path.stat().st_size
        except OSError:
            continue
        manifest = show_snapshot.read_manifest(path)
        if manifest is not None:
            out.append(show_snapshot.describe(manifest, path.name, size))
    out.sort(key=lambda s: (s["created"] or 0, s["file"]), reverse=True)
    return out


def _write_file_atomic(path: Path, data: bytes) -> None:
    """Replace *path* with *data* so a power cut leaves the old file or the
    whole new one (atomic_file.write_bytes: temp file, fsync, rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".qxw":
        data = workspace_file.with_doctype(data)     # #434
    same = _show_file_holds(path, data)
    atomic_file.write_bytes(path, data)
    if not same:
        _note_show_write(path)


def _snapshot_restore(manifest: dict, files: dict, keep_output_patch: bool = True) -> dict:
    """Put every piece of show state back from a validated snapshot.
    Members the snapshot doesn't have are cleared, so the result is exactly
    the show as it was saved. The DMX output setup stays this device's own
    unless *keep_output_patch* is false, and the snapshot's custom fixture
    definitions are installed (none are removed)."""
    # The songs this snapshot recorded are held while it is restored: saving
    # "before" can prune the oldest automatic snapshot, which may be this one.
    by_hash = _songs_by_hash()
    held = {by_hash[s["sha256"]] for s in (show_snapshot.recorded_songs(manifest) or {}).values()
            if s["sha256"] in by_hash}
    for name in held:
        _hold_song(name)
    try:
        before = _snapshot_save(f"Before restoring {manifest.get('name') or 'a snapshot'}", auto=True)
        return _snapshot_restore_held(manifest, files, before, keep_output_patch)
    finally:
        for name in held:
            _unhold_song(name)


def _snapshot_restore_held(manifest: dict, files: dict, before: dict, keep_output_patch: bool) -> dict:
    _show_changed_hold[0] += 1
    try:
        return _snapshot_restore_files(manifest, files, before, keep_output_patch)
    except OSError as e:
        # Some files are the snapshot's by now and some are not. Nothing is
        # rolled back (more writes to a disk that just refused one); the
        # error names the copy saved a moment ago (#476).
        raise SnapshotRestoreFailed(e, before) from e
    finally:
        _show_changed_hold[0] -= 1
        # Members the snapshot lacks were cleared, so every member changed.
        _show_changed(*show_snapshot.MEMBERS, show_snapshot.STAGE_BACKGROUND,
                      *([show_snapshot.FIXTURE_PREFIX] if any(
                          m.startswith(show_snapshot.FIXTURE_PREFIX) for m in files) else []))


def _songs_by_hash() -> dict:
    """{sha256: stored file name} for the songs on this device."""
    out = {}
    for path in _stored_song_paths():
        identity = _song_identity(path)
        if identity is not None:
            out.setdefault(identity["sha256"], path.name)
    return out


def _relink_restored_songs(cue_lists: list, recorded: dict | None) -> list:
    """Point each restored timeline whose song is missing or another one at
    the stored file the snapshot recorded, when it is still on this device
    (kept for the snapshot, or imported with an exported show). Returns
    [{"id", "name", "song"}] for the timelines put back."""
    if not recorded or not isinstance(cue_lists, list):
        return []
    links = song_library.relinks(cue_lists, recorded, _songs_on_disk(cue_lists), _songs_by_hash())
    if not links:
        return []
    data = _load_cue_lists()
    out = []
    for cl in data["cue_lists"]:
        name = links.get(str(cl.get("id")))
        if name:
            cl["audio_stored"] = name
            out.append({"id": cl["id"], "name": cl.get("name"), "song": cl.get("audio_file") or name})
    _save_cue_lists(data)
    log.info("songs_relinked", count=len(out))
    return out


class SnapshotRestoreFailed(OSError):
    """A restore that stopped part-way. *before* is the automatic snapshot of
    the show as it was."""

    def __init__(self, err: OSError, before: dict):
        super().__init__(str(err))
        self.before = before


def _snapshot_stop_running() -> dict:
    """Stop everything that would keep playing the show about to be replaced.

    Effects, audio react and the tempo chases hold their own copy of what
    they play (an effect's resolved channel plan), so they carried on over
    the restored show, on the old patch's addresses, with no row left in the
    UI to stop them from (#476). Nothing is put back underneath them: those
    levels belong to the old show too, and QLC+ restarts on the new one."""
    _cue_stack_release()
    with _active_cue_lists_lock:
        running = list(_active_cue_lists)
    for cl_id in running:
        _stop_cue_list(cl_id)
    stopped_effects = _fx_stop(restore=False, fade_ms=0)
    audio_react = _audio_react is not None
    _stop_audio_react(restore=False)
    chases = [c for c in list(_tap_runners) if _stop_tap_runner(c, teardown=False)]
    with _active_audio_chases_lock:
        audio_chases = list(_active_audio_chases)
    chases += [c for c in audio_chases if _stop_audio_chase(c).get("success")]
    return {"cue_lists": len(running), "effects": stopped_effects, "audio_react": audio_react,
            "tempo_chases": len(chases)}


def _snapshot_restore_files(manifest: dict, files: dict, before: dict, keep_output_patch: bool) -> dict:
    # Anything running would keep playing the old show.
    stopped = _snapshot_stop_running()

    workspace, patch_kept = files["workspace.qxw"], False
    if keep_output_patch:
        workspace, patch_kept = show_snapshot.keep_output_patch(workspace, WORKSPACE_PATH.read_bytes())
    fixtures_installed = _install_snapshot_fixtures(files)    # before QLC+ restarts

    ws_name = str(manifest.get("workspace_name") or "default")
    if _safe_workspace_name(f"{ws_name}.qxw"):
        _set_active_workspace_name(ws_name)
    # Under the lock every workspace save holds from its read to its write: a
    # save still waiting on its fsync would otherwise land the workspace from
    # before the restore on top of this one.
    with _WORKSPACE_LOCK:
        _write_file_atomic(WORKSPACE_PATH, workspace)
        autostart = WORKSPACE_DIR / "autostart.qxw"
        if autostart.exists():
            _write_file_atomic(autostart, workspace)
        named = WORKSPACE_DIR / f"{ws_name}.qxw"
        if ws_name != "default" and _safe_workspace_name(named.name) and named != WORKSPACE_PATH:
            _write_file_atomic(named, workspace)

    # A kind of member the snapshot couldn't hold (it is older than that
    # kind) is left as it is: the snapshot doesn't say the show had none.
    covered = show_snapshot.covers(manifest)
    for member, path in _snapshot_paths().items():   # groups resolve after the pointer moved
        if member == "workspace.qxw":
            continue
        if member in files:
            _write_file_atomic(path, files[member])
        elif member in covered:
            path.unlink(missing_ok=True)
    _store_view_drop(REHEARSAL_MARKS_FILE)
    if show_snapshot.WAVEFORM_PREFIX in covered:
        kept = set()
        for member, content in files.items():
            if show_snapshot.is_waveform_member(member):
                name = member[len(show_snapshot.WAVEFORM_PREFIX):]
                _write_file_atomic(CUE_AUDIO_DIR / name, content)
                kept.add(name)
        for path in _waveform_files():
            if path.name not in kept:
                path.unlink(missing_ok=True)
    old_bg = _stage_background_file()
    if old_bg is not None:
        old_bg.unlink(missing_ok=True)
    for member, content in files.items():
        if member.startswith("stage_background."):
            _write_file_atomic(STAGE_LAYOUT_FILE.parent / member, content)

    if _osc_feedback is not None:
        settings = _load_osc_settings(_osc_config)
        _osc_feedback.configure(settings["mode"], settings["host"], settings["port"])
    _bust_scene_swatch_cache()
    _preshow_forget()
    # Extensions put back files of their own while QLC+ is still down the line.
    # The files are written by now, so QLC+ restarts whatever a hook does
    # (run_restore_hooks contains what it can; a killed request is the rest).
    try:
        extension_results = EXTENSIONS.run_restore_hooks(files, manifest)
    finally:
        can_restart = HOST.can("qlc_restart") and not MOCK_DMX
        restart = _restart_qlc() if can_restart else {"success": False, "error": "not on the Pi"}
        _emit("group_modified", {"group_name": None, "action": "restored"})
        _emit_cue_stack_state()
    # Songs are not in a snapshot. Say which timelines don't have the one
    # they were saved with, instead of playing another song under their cues.
    try:
        cue_lists = json.loads(files.get("cue_lists.json") or b"{}").get("cue_lists")
    except (ValueError, AttributeError):
        cue_lists = []
    recorded = show_snapshot.recorded_songs(manifest)
    relinked = _relink_restored_songs(cue_lists, recorded)
    if relinked:
        cue_lists = _load_cue_lists()["cue_lists"]
    songs = show_snapshot.song_problems(cue_lists, recorded, _songs_on_disk(cue_lists))
    return {
        "restored": manifest.get("name"),
        "workspace_name": ws_name,
        "before": before,
        "stopped": stopped,
        "songs": songs,
        "songs_put_back": relinked,
        "songs_note": show_snapshot.song_problem_text(songs),
        "output_patch_kept": patch_kept,
        "fixtures_installed": fixtures_installed,
        "qlc_restarted": bool(restart.get("success")),
        "extensions": extension_results,
    }


@app.route("/api/snapshots", methods=["GET"])
def list_snapshots():
    return jsonify({"success": True, "snapshots": _snapshot_list()})


@app.route("/api/snapshots", methods=["POST"])
def save_snapshot():
    """Save the whole show. Body: {"name": "Opening night", "note": ""}."""
    body = request.get_json(silent=True) or {}
    err = show_snapshot.text_error(body.get("name"), body.get("note"))
    if err:
        return jsonify({"success": False, "error": err}), 400
    name = show_snapshot.clean_name(body.get("name")) or time.strftime("Snapshot %b %d %H:%M")
    try:
        snap = _snapshot_save(name, note=body.get("note") or "")
    except FileNotFoundError as e:
        return jsonify({"success": False, "error": str(e)}), 409
    return jsonify({"success": True, "snapshot": snap})


@app.route("/api/snapshots/upload", methods=["POST"])
def upload_snapshot():
    """Add a snapshot file (multipart field ``file``) from another Pi or a backup."""
    request.max_content_length = SNAPSHOT_MAX_UPLOAD_BYTES + _MULTIPART_OVERHEAD_BYTES
    upload = request.files.get("file")
    if upload is None:
        return jsonify({"success": False, "error": "Send the snapshot as the 'file' field"}), 400
    data = upload.read(SNAPSHOT_MAX_UPLOAD_BYTES + 1)
    if len(data) > SNAPSHOT_MAX_UPLOAD_BYTES:
        return jsonify({"success": False, "error": "The snapshot is too large"}), 413
    manifest, _files, err = show_snapshot.unpack(data)
    if err:
        return jsonify({"success": False, "error": err}), 400
    name = show_snapshot.clean_name(manifest.get("name")) or "Uploaded snapshot"
    created = manifest.get("created") if isinstance(manifest.get("created"), (int, float)) else time.time()
    file = show_snapshot.file_name(name, created)
    path = SNAPSHOT_DIR / file
    if path.exists():
        return jsonify({"success": False, "error": "That snapshot is already here", "file": file}), 409
    _write_file_atomic(path, data)
    snap = show_snapshot.describe(manifest, file, len(data))
    _snapshot_saved(snap, auto=False, uploaded=True)
    return jsonify({"success": True, "snapshot": snap})


def _snapshot_path_or_404(file):
    if not show_snapshot.safe_file(file):
        return None
    path = SNAPSHOT_DIR / file
    return path if path.is_file() else None


@app.route("/api/snapshots/<file>", methods=["GET"])
def download_snapshot(file):
    path = _snapshot_path_or_404(file)
    if path is None:
        return jsonify({"success": False, "error": "Snapshot not found"}), 404
    return send_file(str(path), mimetype="application/zip", as_attachment=True, download_name=file)


class _ZipSink(io.RawIOBase):
    """A write-only, unseekable stream zipfile writes into; take() hands out
    what was written since the last call (a streamed download)."""

    def __init__(self):
        super().__init__()
        self._buf = bytearray()

    def writable(self):
        return True

    def write(self, b):
        self._buf += b
        return len(b)

    def take(self) -> bytes:
        out = bytes(self._buf)
        self._buf.clear()
        return out


# An exported show with its songs: any size (songs are up to CUE_AUDIO_MAX_MB
# each), so it is streamed out and in, never held in memory.
SHOW_IMPORT_MAX_BYTES = int(float(os.environ.get("SHOW_IMPORT_MAX_MB", "2048")) * 1024 * 1024)


@app.route("/api/snapshots/<file>/export", methods=["GET"])
def export_snapshot_with_songs(file):
    """Download a snapshot together with the songs it recorded, to move the
    show to another device: one zip holding snapshot.zip and songs/<sha256>.<ext>.
    Songs the snapshot recorded that aren't on this device are listed in its
    bundle.json as missing. Import it with POST /api/snapshots/import."""
    path = _snapshot_path_or_404(file)
    if path is None:
        return jsonify({"success": False, "error": "Snapshot not found"}), 404
    manifest = show_snapshot.read_manifest(path)
    if manifest is None:
        return jsonify({"success": False, "error": "The snapshot is damaged"}), 400
    recorded = show_snapshot.recorded_songs(manifest) or {}
    by_hash = _songs_by_hash()
    songs, missing = {}, []
    for entry in recorded.values():
        sha = entry.get("sha256")
        if sha in by_hash:
            songs[sha] = CUE_AUDIO_DIR / by_hash[sha]
        elif sha not in missing:
            missing.append(sha)
    snapshot_bytes = path.read_bytes()
    info = {"format": song_library.BUNDLE_FORMAT, "version": 1, "snapshot": file,
            "songs": sorted(songs), "missing": missing}

    def stream():
        sink = _ZipSink()
        with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
            zf.writestr(song_library.BUNDLE_SNAPSHOT, snapshot_bytes)
            yield sink.take()
            sent, gone = [], list(info["missing"])
            for sha, song in sorted(songs.items()):
                member = song_library.bundle_song_member(sha, song_library.name_ext(song.name))
                # Open the song before its entry starts: a song deleted since
                # the export began leaves no empty entry, and is listed missing.
                try:
                    src = open(song, "rb")
                except OSError as e:
                    log.warning("show_export_song_failed", file=song.name, error=str(e))
                    gone.append(sha)
                    continue
                with src, zf.open(member, "w", force_zip64=True) as out:
                    while chunk := src.read(256 * 1024):
                        out.write(chunk)
                        yield sink.take()
                sent.append(sha)
            # Written last, so it names only the songs the export holds.
            zf.writestr(song_library.BUNDLE_MANIFEST,
                        json.dumps({**info, "songs": sent, "missing": sorted(gone)}, indent=1))
        yield sink.take()

    download = file[:-len(".zip")] + "-with-songs.zip"
    resp = Response(stream_with_context(stream()), mimetype="application/zip")
    resp.headers["Content-Disposition"] = f'attachment; filename="{download}"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _import_bundle_song(zf: zipfile.ZipFile, info: zipfile.ZipInfo, sha: str, ext: str) -> str:
    """Copy one song out of an exported show into the library, checking it
    is the song its name says. Returns the stored name (in flight)."""
    if info.file_size > CUE_AUDIO_MAX_BYTES:
        raise _AttachError(f"A song in the export is larger than {CUE_AUDIO_MAX_BYTES // (1024 * 1024)} MB", 413)
    existing = CUE_AUDIO_DIR / song_library.stored_name(sha, ext)
    if existing.is_file():
        _hold_song(existing.name)
        return existing.name
    tmp = CUE_AUDIO_DIR / f".import-{uuid.uuid4().hex}.part"
    digest = hashlib.sha256()
    try:
        with zf.open(info) as src:
            def chunks():
                while True:
                    chunk = src.read(256 * 1024)
                    if not chunk:
                        return
                    digest.update(chunk)
                    yield chunk
            _write_chunks(tmp, chunks(), watch_free=True)
        if digest.hexdigest() != sha:
            raise _AttachError("A song in the export is damaged (its checksum doesn't match)", 400)
        with open(tmp, "rb") as f:
            sniffed = _sniff_audio(f.read(16))
            _disk_io(os.fsync, f.fileno())
        if sniffed is None:
            raise _AttachError("A file in the export's songs isn't audio", 415)
        return _store_song(tmp, sha, sniffed)
    finally:
        tmp.unlink(missing_ok=True)


@app.route("/api/snapshots/import", methods=["POST"])
def import_snapshot_with_songs():
    """Add a show exported with its songs (GET /api/snapshots/<file>/export):
    the body is the zip itself, streamed. The snapshot joins the list (not
    restored) and its songs join the library, so restoring it puts every
    timeline's song back. Up to SHOW_IMPORT_MAX_MB (2048)."""
    length = request.content_length
    if not length:
        return jsonify({"success": False, "error": "Send the export as the request body, with a Content-Length"}), 411
    if length > SHOW_IMPORT_MAX_BYTES:
        return jsonify({"success": False, "error": "The export is too large (SHOW_IMPORT_MAX_MB)"}), 413
    CUE_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    try:
        _check_free_room(length * 2)        # the upload, then the songs out of it
    except _AttachError as e:
        return jsonify({"success": False, "error": str(e)}), e.status
    request.max_content_length = SHOW_IMPORT_MAX_BYTES
    tmp = CUE_AUDIO_DIR / f".show-import-{uuid.uuid4().hex}.part"
    stored: list = []
    try:
        written = 0
        with open(tmp, "wb") as out:
            while True:
                chunk = request.stream.read(256 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > SHOW_IMPORT_MAX_BYTES:
                    raise _AttachError("The export is too large (SHOW_IMPORT_MAX_MB)", 413)
                out.write(chunk)
        if written != length:
            raise _AttachError("The upload was cut short")
        try:
            zf = zipfile.ZipFile(tmp)
        except (zipfile.BadZipFile, OSError):
            raise _AttachError("That isn't a zip file") from None
        with zf:
            names = zf.namelist()
            err = song_library.bundle_error(names)
            if err:
                raise _AttachError(err)
            snap_info = zf.getinfo(song_library.BUNDLE_SNAPSHOT)
            if snap_info.file_size > SNAPSHOT_MAX_UPLOAD_BYTES:
                raise _AttachError("The snapshot in the export is too large", 413)
            with zf.open(snap_info) as f:
                snapshot_bytes = f.read(SNAPSHOT_MAX_UPLOAD_BYTES + 1)
            if len(snapshot_bytes) > SNAPSHOT_MAX_UPLOAD_BYTES:
                raise _AttachError("The snapshot in the export is too large", 413)
            manifest, files, err = show_snapshot.unpack(snapshot_bytes)
            if err:
                raise _AttachError(err)
            try:
                lists = json.loads(files.get("cue_lists.json") or b"{}").get("cue_lists") or []
            except (ValueError, AttributeError):
                lists = []
            recorded = show_snapshot.recorded_songs(manifest) or {}
            # The songs unpacked can be far larger than the compressed upload:
            # check the room they say they need before writing any.
            incoming = 0
            for info in zf.infolist():
                song = song_library.bundle_song(info.filename)
                if song and not (CUE_AUDIO_DIR / song_library.stored_name(*song)).is_file():
                    incoming += info.file_size
            _check_free_room(incoming)
            titles = {v.get("sha256"): next((cl.get("audio_file") for cl in lists if isinstance(cl, dict)
                                             and str(cl.get("id")) == k and cl.get("audio_file")), None)
                      for k, v in recorded.items()}
            for info in zf.infolist():
                song = song_library.bundle_song(info.filename)
                if song is None:
                    continue
                name = _import_bundle_song(zf, info, *song)
                stored.append(name)
                title = _song_title(titles.get(song[0]))
                if title and "title" not in _song_meta_load().get(name, {}):
                    _song_meta_change(name, title=title)
        snap_name = show_snapshot.clean_name(manifest.get("name")) or "Imported show"
        created = manifest.get("created") if isinstance(manifest.get("created"), (int, float)) else time.time()
        file = show_snapshot.file_name(snap_name, created)
        path = SNAPSHOT_DIR / file
        existed = path.exists()
        if not existed:
            _write_file_atomic(path, snapshot_bytes)
        snap = show_snapshot.describe(manifest, file, len(snapshot_bytes))
    except _AttachError as e:
        for name in stored:
            _unhold_song(name)
        _release_songs(stored)
        return jsonify({"success": False, "error": str(e)}), e.status
    except OSError as e:
        for name in stored:
            _unhold_song(name)
        _release_songs(stored)
        log.warning("show_import_failed", error=str(e))
        return jsonify({"success": False, "error": f"Couldn't import the show: {e}"}), 500
    finally:
        tmp.unlink(missing_ok=True)
    for name in stored:
        _unhold_song(name)
    if not existed:
        _snapshot_saved(snap, auto=False, uploaded=True)
    have = {song_library.name_sha(n) for n in stored}
    missing = sorted({v["sha256"] for v in recorded.values()} - have - set(_songs_by_hash()))
    log.info("show_imported", file=file, songs=len(stored))
    return jsonify({"success": True, "snapshot": snap, "already_here": existed,
                    "songs": len(stored), "songs_missing": len(missing)})


@app.route("/api/snapshots/<file>", methods=["DELETE"])
def delete_snapshot(file):
    path = _snapshot_path_or_404(file)
    if path is None:
        return jsonify({"success": False, "error": "Snapshot not found"}), 404
    path.unlink()
    pruned = _prune_songs()        # songs kept only for this snapshot
    return jsonify({"success": True, "songs_deleted": pruned})


@app.route("/api/snapshots/<file>/restore", methods=["POST"])
def restore_snapshot(file):
    """Replace the whole show with a snapshot. Body must be {"confirm": true}.
    The current show is saved as an automatic snapshot first. This device's
    DMX output setup is kept; send "keep_output_patch": false to take the
    snapshot's instead. A snapshot whose workspace uses a fixture definition
    that neither QLC+ nor the snapshot has is refused (409) unless "force"
    is true."""
    body = request.get_json(silent=True) or {}
    if body.get("confirm") is not True:
        return jsonify({"success": False, "error": "Restoring replaces the whole show: send {\"confirm\": true}"}), 400
    path = _snapshot_path_or_404(file)
    if path is None:
        return jsonify({"success": False, "error": "Snapshot not found"}), 404
    manifest, files, err = show_snapshot.unpack(path.read_bytes())
    if err:
        return jsonify({"success": False, "error": err}), 400
    bundled = {show_snapshot.fixture_identity(content) for member, content in files.items()
               if member.startswith(show_snapshot.FIXTURE_PREFIX)}
    missing = _workspace_missing_fixtures(files["workspace.qxw"], also_present=bundled - {None})
    if missing and body.get("force") is not True:
        return _missing_fixtures_response(missing, "Restoring it")
    try:
        result = _snapshot_restore(manifest, files,
                                   keep_output_patch=body.get("keep_output_patch") is not False)
    except SnapshotRestoreFailed as e:
        saved = (e.before or {}).get("name") or (e.before or {}).get("file")
        return jsonify({"success": False, "before": e.before, "error": (
            f"Restore failed part-way: {e}. Some of the show is from the snapshot and some is not, "
            f"and what was running has been stopped. The show as it was is saved as \"{saved}\": "
            "restore that to go back.")}), 500
    except OSError as e:
        return jsonify({"success": False, "error": f"Restore failed: {e}"}), 500
    return jsonify({"success": True, **result})


# ---------------------------------------------------------------------------
# Audio-reactive effects (flash, amplitude, spectrum) — see audio_react.py
# ---------------------------------------------------------------------------
#
# One task on the QLC+ loop renders a frame every AUDIO_REACT_FRAME_S from
# lock-free engine snapshots and writes only the channels that changed.
# Running there (not as an engine subscriber) keeps hit-to-light latency to
# one frame instead of a trip through the hub drainer. The task reads
# _audio_react (a plain dict, replaced wholesale to reconfigure) and never
# touches a green primitive.
#
# "base" is the look underneath the effect: brightness/colour values from
# before it started, kept current by set_channel_values() so a scene applied
# mid-show becomes what the flash fades back to, and what disable restores.

AUDIO_REACT_FRAME_S = 0.03          # ~33 frames a second
AUDIO_REACT_DEFAULT_DECAY_MS = audio_react.DEFAULT_DECAY_MS
_audio_react: dict | None = None
_audio_react_task = None


def _note_audio_react_base(channel_values) -> None:
    """Record hub-side writes to channels the running effect controls."""
    cfg = _audio_react
    if not cfg:
        return
    base = cfg["base"]
    for ch, val in channel_values:
        try:
            ch = int(ch)
        except (TypeError, ValueError):
            continue
        if ch in base:
            base[ch] = max(0, min(255, int(val)))


def _audio_react_config(body: dict):
    """Validate an enable body's effect settings: see audio_react.parse_settings."""
    return audio_react.parse_settings(body)


def _spectrum_band_of(fixtures: list, bands) -> dict:
    """``{fixture_id: band}`` for the spectrum effect.

    With an explicit *bands* mapping, fixtures it names (by group or ID) get
    that band and the rest sit out. Without one, *fixtures* are split into
    thirds, left to right across the Stage plan when every fixture is on it.
    """
    if not bands:
        positions = _load_stage_layout().get("positions") or {}
        return audio_react.assign_bands([f["id"] for f in fixtures], positions)
    ids = {str(f["id"]): f["id"] for f in fixtures}
    out = {}
    for band in audio_react.BANDS:
        for target in bands.get(band, []):
            if isinstance(target, int):
                members = [str(target)] if str(target) in ids else []
            else:
                # A group name wins; failing that, "3" means fixture 3
                # (agents often send IDs as strings).
                members = [str(f["id"]) for f in _target_fixtures([target])]
                if not members and target.strip() in ids:
                    members = [target.strip()]
            for key in members:
                if key in ids:
                    out.setdefault(ids[key], band)
    return out


async def _run_audio_react_async(cfg: dict) -> None:
    """Render the effect until _audio_react stops being *cfg*."""
    last_sent: dict = {}
    resend_gen = _output_resend_gen
    write_fails = _WriteFailures("audio-react")
    seen_onset, _ = _audio_engine.onset_snapshot()
    flash_at = None
    hit_strength = 1.0
    vibrate = cfg.get("decay_style") == "vibrate"
    strobe_value = _strobe_dmx_value(cfg.get("vibrate_hz")) if vibrate and cfg.get("strobe") else None
    try:
        while _audio_react is cfg:
            if resend_gen != _output_resend_gen:   # QLC+ restarted: what we sent is gone
                resend_gen = _output_resend_gen
                last_sent.clear()
            now_ms = _fx_clock() * 1000
            onset_ms, kind = _audio_engine.onset_snapshot()
            if onset_ms != seen_onset:
                seen_onset = onset_ms
                if audio_react.hit_matches(cfg["react_to"], kind) and (
                        flash_at is None or now_ms - flash_at >= cfg.get("min_gap_ms", 0)):
                    # Timed from when this loop saw the hit (at most a frame
                    # late), on its own clock: onset_ms is a time of day.
                    flash_at = now_ms
                    if vibrate:
                        hit_strength = _audio_engine.hit_strength_snapshot()
            if cfg["effect"] == "flash" and vibrate:
                elapsed = now_ms - flash_at if flash_at else -1.0
                level = audio_react.vibrate_envelope(
                    elapsed, cfg["decay_ms"], hit_strength, cfg["vibrate_hz"], seed=int(flash_at or 0))
                length, _depth = audio_react.vibrate_shape(hit_strength)
                smooth = audio_react.flash_envelope(elapsed, cfg["decay_ms"] * length)
                strobing = strobe_value is not None and audio_react.vibrate_strobe_on(
                    elapsed, cfg["decay_ms"], hit_strength)
                frame = audio_react.vibrate_frame(
                    cfg["plan"], cfg["base"], level, smooth, strobe_value if strobing else None)
            elif cfg["effect"] == "flash":
                strength = audio_react.flash_envelope(now_ms - flash_at, cfg["decay_ms"]) if flash_at else 0.0
                frame = audio_react.flash_frame(cfg["plan"], cfg["base"], strength)
            elif cfg["effect"] == "spectrum":
                frame = audio_react.spectrum_frame(cfg["plan"], _audio_engine.bands_snapshot())
            else:
                frame = audio_react.amplitude_frame(cfg["plan"], _audio_engine.level_snapshot())
            changed = audio_react.changed_values(frame, last_sent)
            if changed:
                try:
                    await _qlc_send_commands(_channel_commands(changed))
                    last_sent.update(changed)
                    write_fails.ok()
                except Exception as exc:
                    write_fails.failed(exc)
            await asyncio.sleep(AUDIO_REACT_FRAME_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[audio-react] error: {type(exc).__name__}: {exc}")


class AudioReactTargetError(ValueError):
    """The requested fixtures for an effect matched nothing."""


def _start_audio_react(settings: dict) -> dict:
    """Start (or replace) the effect described by *settings*.

    Raises AudioReactTargetError, leaving any running effect alone, when an
    explicit spectrum ``bands`` mapping names no fixture in the workspace.

    When it replaces a running effect, the look from before the first effect
    is kept as the one to restore: channels both effects drive keep their old
    base, and channels only the old effect drove are put back now, so they
    don't stay stuck on its last frame.
    """
    global _audio_react, _audio_react_task
    fixtures = _target_fixtures(settings["groups"])
    band_of = _spectrum_band_of(fixtures, settings.get("bands")) if settings["effect"] == "spectrum" else {}
    if settings["effect"] == "spectrum" and settings.get("bands") and not band_of:
        raise AudioReactTargetError(
            "bands matched no fixtures; use group names or fixture IDs from /api/fixtures"
        )
    if band_of:
        fixtures = [f for f in fixtures if f["id"] in band_of]
    plan = []
    for f in fixtures:
        fx = audio_react.plan_fixture(_fixture_roles(f), lambda off, f=f: _absolute_channel(f, off))
        if band_of:
            fx["band"] = band_of[f["id"]]
        if not (settings.get("decay_style") == "vibrate" and settings.get("strobe")):
            fx["strobe"] = None  # only a vibrate with strobe drives it
        plan.append(fx)
    channels = set()
    for fx in plan:
        channels.update(fx["brightness"])
        if fx.get("strobe") is not None:
            channels.add(fx["strobe"])
        if fx["dimmer"] is not None:
            channels.add(fx["dimmer"])
        if fx["rgb"]:
            channels.update(fx["rgb"])
    previous = _audio_react
    _stop_audio_react(restore=False)
    prev_base = (previous or {}).get("base") or {}
    left_over = {ch: v for ch, v in prev_base.items() if ch not in channels}
    if left_over:
        set_channel_values(sorted(left_over.items()))
    current = get_current_channel_values()
    base = {ch: prev_base[ch] if ch in prev_base else int(current.get(ch, 0) or 0) for ch in channels}
    limits = flash_limits.limits_for(_request_origin())
    cfg = {**settings, "plan": plan, "base": base,
           "min_gap_ms": 1000 / limits.max_hz if limits else 0}    # between two flashes
    _audio_react = cfg
    _audio_react_task = _qlc_submit(_run_audio_react_async(cfg))
    _clear_blackout_flag()
    return {"fixtures": len(plan), "channels": len(channels)}


def _stop_audio_react(restore: bool = True) -> None:
    """Stop the effect; with *restore*, put the look underneath back."""
    global _audio_react, _audio_react_task
    cfg, task = _audio_react, _audio_react_task
    _audio_react, _audio_react_task = None, None
    if task is not None:
        task.cancel()
    if restore and cfg and cfg["base"]:
        set_channel_values(sorted(cfg["base"].items()))


def _audio_react_state() -> dict | None:
    cfg = _audio_react
    if not cfg:
        return None
    state = {k: cfg.get(k) for k in ("effect", "react_to", "decay_ms", "groups", "bands")}
    if cfg.get("decay_style") == "vibrate":
        state.update({k: cfg.get(k) for k in ("decay_style", "vibrate_hz", "strobe")})
        state["strobe_fixtures"] = sum(1 for fx in cfg["plan"] if fx.get("strobe") is not None)
    state["fixtures"] = len(cfg["plan"])
    if cfg.get("effect") == "spectrum":
        counts = collections.Counter(fx.get("band") for fx in cfg["plan"])
        state["fixtures_per_band"] = {b: counts.get(b, 0) for b in audio_react.BANDS}
    return state


def _load_audio_chases() -> dict:
    if not AUDIO_CHASES_FILE.exists():
        return {"audio_chases": {}}
    try:
        data = json.loads(AUDIO_CHASES_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {"audio_chases": {}}
    data.setdefault("audio_chases", {})
    return data


def _save_audio_chases(data: dict) -> None:
    AUDIO_CHASES_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(AUDIO_CHASES_FILE, json.dumps(data, indent=2))


# ---------------------------------------------------------------------------
# Beat-clock chase engine
# ---------------------------------------------------------------------------


async def _run_audio_chase_async(chase_key: str, step_channel_values: list) -> None:
    """Step through a chase in time with the detected audio BPM.

    step_channel_values is pre-resolved list of [(abs_ch, val), ...] per step,
    so we avoid re-parsing the workspace XML each beat.
    """
    n = len(step_channel_values)
    if n == 0:
        return

    current_step = 0
    last_beat = None
    clock = None                       # the shared clock last_beat is on, None for the mic's
    write_fails = _WriteFailures(f"audio-chase {chase_key}")
    # Runs on the QLC+ loop thread: no green locks (see _run_cue_list_async),
    # no set_channel_values() (it would wait on this same loop), and no
    # AudioEngine.get_bpm() (it takes the engine's green lock).
    entry = _active_audio_chases.setdefault(chase_key, {})
    entry["running"] = True

    try:
        while True:
            cvs = step_channel_values[current_step % n]
            commands = _channel_commands(cvs) if cvs else []
            if commands:
                try:
                    await _qlc_send_commands(commands)
                    _emit("channel_change", _channel_change_payload(commands))
                    write_fails.ok()
                except Exception as exc:
                    write_fails.failed(exc)
            current_step += 1
            # Step on the next beat of the mic's beat clock; without one,
            # every beat of the detected tempo from here.
            shared = _tempo.following()
            if shared is not clock:              # another clock counts other beats
                clock, last_beat = shared, None
            if shared is not None:
                snap, at = shared.snapshot(), _fx_clock()
            else:
                snap, _conf = _audio_engine.beat_snapshot()
                at = _fx_clock() + FX_BEAT_LEAD_S
            pos = beat_clock.position_at(snap, at)
            if pos is not None:
                target = math.floor(pos) + 1
                if last_beat is not None:
                    target = max(target, last_beat + 1)
                last_beat = target
                longest = 2.0 if shared is None else 60.0 / effects.MIN_BPM
                wait_s = min(longest, beat_clock.seconds_to_beat(snap, at, target))
            else:
                last_beat = None
                bpm = _audio_engine.bpm_snapshot() if shared is None else 0
                wait_s = (bpm_to_interval_ms(bpm) if bpm > 0 else 500.0) / 1000.0
            await asyncio.sleep(wait_s)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[audio-chase {chase_key}] error: {exc}")
    finally:
        if _active_audio_chases.get(chase_key) is entry:
            _active_audio_chases.pop(chase_key, None)


def _start_audio_chase(chase_id_or_name: str, react_to: str = "any") -> dict:
    """Pre-resolve step scenes and launch the beat-clock task."""
    chase = _find_function_element(chase_id_or_name, function_type="Chaser")
    if chase is None:
        return {"success": False, "error": f"Chase not found: {chase_id_or_name}"}

    chase_key = str(chase.get("ID", chase_id_or_name))

    # Stop any existing beat-clock for this chase
    with _active_audio_chases_lock:
        existing = _active_audio_chases.get(chase_key)
    if existing and existing.get("task"):
        existing["task"].cancel()

    # Pre-resolve each step → channel values
    steps = sorted(
        _find_children(chase, "Step"),
        key=lambda s: int(s.get("Number", "0")) if s.get("Number", "0").isdigit() else 0,
    )
    step_cvs = []
    for step in steps:
        scene_ref = step.get("Values") or (step.text or "").strip()
        scene_el = _find_scene_element(scene_ref) if scene_ref else None
        step_cvs.append(scene_to_channel_values(scene_el) if scene_el else [])

    coro = _run_audio_chase_async(chase_key, step_cvs)
    task = _qlc_submit(coro)

    with _active_audio_chases_lock:
        _active_audio_chases[chase_key] = {"task": task, "react_to": react_to}

    # Persist to sidecar
    data = _load_audio_chases()
    data["audio_chases"][chase_key] = {
        "chase_name": chase.get("Name", ""),
        "react_to": react_to,
    }
    _save_audio_chases(data)

    return {
        "success": True,
        "chase": {"id": chase_key, "name": chase.get("Name", "")},
        "react_to": react_to,
    }


def _stop_audio_chase(chase_id_or_name: str) -> dict:
    chase = _find_function_element(chase_id_or_name, function_type="Chaser")
    chase_key = str(chase.get("ID", chase_id_or_name)) if chase else str(chase_id_or_name)
    with _active_audio_chases_lock:
        entry = _active_audio_chases.get(chase_key)
    if not entry:
        return {"success": False, "error": f"Audio chase not running: {chase_id_or_name}"}
    task = entry.get("task")
    if task:
        task.cancel()
    return {"success": True, "chase_key": chase_key}


# ---------------------------------------------------------------------------
# REST endpoints — /api/audio
# ---------------------------------------------------------------------------


@app.route("/api/audio", methods=["GET"])
def get_audio_state():
    """Return current audio engine state, plus the running effect (or null)."""
    return jsonify({**_audio_engine.get_state(), "react": _audio_react_state()})


AUDIO_UNAVAILABLE = ("Audio engine unavailable — install sounddevice and numpy on the Pi. "
                     "See scripts/provisioning/setup.sh for the apt packages.")


def _load_audio_settings() -> dict:
    """The mic settings saved by the last enable/disable/sensitivity change."""
    try:
        raw = json.loads(AUDIO_SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        raw = {}
    return parse_audio_settings(raw)


def _save_audio_settings(enabled: bool | None = None) -> None:
    """Save the engine's sensitivity and device, and *enabled* when given
    (else the saved value), so a restart or deploy brings the mic back."""
    state = _audio_engine.get_state()
    if enabled is None:
        enabled = _load_audio_settings()["enabled"]
    data = parse_audio_settings({"enabled": bool(enabled),
                                 "sensitivity": state.get("sensitivity"),
                                 "device": state.get("device")})
    try:
        AUDIO_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(AUDIO_SETTINGS_FILE, json.dumps(data))
    except OSError as e:
        log.warning("audio_settings_save_failed", error=str(e))


def _restore_audio_settings() -> str:
    """Put back the saved mic settings at startup. Capture starts only when
    the mic was on and its device is plugged in; a missing device is shown
    on the Audio tab. Returns what happened (for the startup log)."""
    saved = _load_audio_settings()
    _audio_engine.configure(device=saved["device"], sensitivity=saved["sensitivity"])
    if not saved["enabled"]:
        return "off"
    if not _audio_engine.available:
        return "unavailable"
    devices = _audio_engine.list_devices()
    if devices is not None and not input_device_present(saved["device"], devices):
        _audio_engine.mark_device_missing(
            f"The mic was on before the restart, but {device_label(saved['device'])} "
            "isn't plugged in. It starts by itself once it's plugged in, or press Enable.")
        _audio_engine.subscribe(_audio_socketio_subscriber)
        _audio_engine.watch_for_device(on_started=lambda: _call_on_hub(_emit_audio_state))
        return "device missing"
    _audio_engine.subscribe(_audio_socketio_subscriber)
    return "on" if _audio_engine.start() else "failed"


def _audio_capture_lost() -> None:
    """The mic's stream failed mid-capture (unplugged, ALSA error). Tell the
    browsers and wait for the device, as at startup. Hub side."""
    log.warning("audio_capture_lost", error=_audio_engine.get_state().get("error"))
    _emit_audio_state()
    _audio_engine.watch_for_device(on_started=lambda: _call_on_hub(_emit_audio_state))


def _emit_audio_state() -> None:
    """Push the engine state to every browser (the Audio tab listens)."""
    socketio.emit("audio_state", {**_audio_engine.get_state(), "react": _audio_react_state()})


def _audio_capture_on(device=None, sensitivity=None) -> bool:
    """Start capture unless it is already running. Capture restarts only when
    *device* or *sensitivity* is given. False when the engine can't run.
    The settings are saved so the mic comes back on after a restart."""
    # Wire SocketIO subscriber (idempotent)
    _audio_engine.unsubscribe(_audio_socketio_subscriber)
    _audio_engine.subscribe(_audio_socketio_subscriber)
    if _audio_engine.get_state()["enabled"] and device is None and sensitivity is None:
        return True
    # Off the hub: a restart waits (up to 2 s) for the old capture thread.
    if not _run_blocking(_audio_engine.start, device=device, sensitivity=sensitivity):
        return False
    _save_audio_settings(enabled=True)
    return True


def _cue_audio_react(settings: dict) -> str | None:
    """Start audio-reactive lighting from a cue (stack or timeline), turning
    capture on first with the last device and sensitivity. Returns an error,
    or None once the effect is running. *settings* may be a stored cue's
    (keys left out when empty); they're checked and completed here."""
    settings, err = audio_react.parse_settings(settings, require_effect=True)
    if err:
        return err
    if not _audio_capture_on():
        return AUDIO_UNAVAILABLE
    try:
        _start_audio_react(settings)
    except AudioReactTargetError as exc:
        return str(exc)
    return None


@app.route("/api/audio/enable", methods=["POST"])
def enable_audio():
    """Start the audio engine and, optionally, an effect.

    Body (all optional):
        {
          "device":      null | int | "hw:1,0",   # sounddevice device id/name
          "sensitivity": 0.02,                     # noise-gate RMS threshold
          "effect":      "flash" | "amplitude" | "spectrum" | null,
          "react_to":    "any" | "kick" | "snare", # which hits flash
          "decay_ms":    250,                      # flash fade-back, 50–2000
          "groups":      ["front"],                # default: every fixture
          "bands":       {"low": ["left"], "high": [3, 4]}  # spectrum; default: auto split
        }

    ``react_to`` without ``effect`` means the flash effect (older callers).
    Calling it again while capture is running only changes the effect;
    capture restarts only when ``device`` or ``sensitivity`` is given.
    """
    body = request.get_json(silent=True) or {}

    settings, err = _audio_react_config(body)
    if err:
        return jsonify({"success": False, "error": err}), 400
    if not _audio_capture_on(body.get("device"), body.get("sensitivity")):
        return jsonify({"success": False, "error": AUDIO_UNAVAILABLE, "available": False}), 503

    if settings["effect"]:
        try:
            _start_audio_react(settings)
        except AudioReactTargetError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
    else:
        _stop_audio_react()
    return jsonify({"success": True, **_audio_engine.get_state(), "react": _audio_react_state()})


@app.route("/api/audio/disable", methods=["POST"])
def disable_audio():
    """Stop the effect (restoring the look underneath) and the audio engine."""
    _stop_audio_react()
    _run_blocking(_audio_engine.stop)     # waits for the capture thread: off the hub
    _audio_engine.unsubscribe(_audio_socketio_subscriber)
    _save_audio_settings(enabled=False)
    return jsonify({"success": True, **_audio_engine.get_state(), "react": None})


@app.route("/api/audio/sensitivity", methods=["POST"])
def set_audio_sensitivity():
    """Set the noise gate without restarting capture (it is saved, and used
    the next time the mic is enabled). Body: {"sensitivity": 0.02}."""
    body = request.get_json(silent=True) or {}
    try:
        value = float(body.get("sensitivity"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "sensitivity must be a number"}), 400
    if not 0 <= value <= 1:
        return jsonify({"success": False, "error": "sensitivity must be between 0 and 1"}), 400
    _audio_engine.set_sensitivity(value)
    _save_audio_settings()
    return jsonify({"success": True, **_audio_engine.get_state()})


@app.route("/api/audio/calibrate", methods=["POST"])
def calibrate_audio():
    """Auto-set noise gate from recent ambient audio samples.

    The engine must already be enabled so samples are available.
    Sets sensitivity to 3× the measured background RMS.
    """
    result = _audio_engine.calibrate()
    if not result["success"]:
        return jsonify(result), 400
    _save_audio_settings()
    return jsonify(result)


@app.route("/api/audio/chase/<path:chase_id>/start", methods=["POST"])
def start_audio_chase(chase_id):
    """Start a beat-clock-driven chase slaved to the detected audio BPM.

    Body (optional):
        { "react_to": "any" | "kick" | "snare" }
    """
    if not _audio_engine.available:
        return jsonify({"success": False, "error": "Audio engine not available"}), 503
    body = request.get_json(silent=True) or {}
    react_to = body.get("react_to", "any")
    result = _start_audio_chase(chase_id, react_to=react_to)
    if not result["success"]:
        return jsonify(result), 404
    return jsonify(result)


@app.route("/api/audio/chase/<path:chase_id>/stop", methods=["POST"])
def stop_audio_chase(chase_id):
    """Stop a running audio-driven chase."""
    result = _stop_audio_chase(chase_id)
    if not result["success"]:
        return jsonify(result), 404
    return jsonify(result)


@app.route("/api/audio/chases", methods=["GET"])
def list_audio_chases():
    """List audio chases and which are currently running."""
    data = _load_audio_chases()
    with _active_audio_chases_lock:
        running_keys = set(_active_audio_chases.keys())
    chases = []
    for key, meta in data["audio_chases"].items():
        chases.append({
            "chase_id": key,
            "chase_name": meta.get("chase_name", ""),
            "react_to": meta.get("react_to", "any"),
            "running": key in running_keys,
        })
    return jsonify({"audio_chases": chases})


# =============================================================================
# MIDI controller input (OSS-1143)
# =============================================================================
#
# Backend-only slice of #26: a python-rtmidi listener thread (mirrors the
# _qlc_loop background-thread pattern above) feeds parsed messages through
# midi_engine.dispatch_midi_message(), which triggers the SAME call paths
# the web UI / MCP tools already use — set_channel_values(), scene
# activation, chase start/stop. No new lighting logic, just new triggers.
#
# Storage: ~/.qlcplus/midi_mappings.json, same {"mappings": [...]} sidecar
# pattern as fixture_groups.json / audio_chases.json.
#
# The hardware-dependent bits (rtmidi port discovery/hot-plug) live in
# midi_engine.MidiListener and are gated behind `.available`, so this
# section — and the server as a whole — imports and runs cleanly on a
# headless Pi with python-rtmidi absent or no controller plugged in.

# Threading: rtmidi calls _on_midi_message on its own native thread. Under
# the eventlet worker that thread must not touch a green primitive (this
# lock, structlog, the QLC+ bridge), so it only parses the message and hands
# it to the hub with _call_on_hub(); everything else runs on the hub.
_midi_mappings_lock = threading.Lock()
_midi_last_values: dict = {}   # mapping_id -> last raw MIDI value (0-127)
_midi_chase_state: dict = {}   # mapping_id -> bool (chase_toggle running state)
_midi_monitor = midi_engine.MidiMonitor()

# Fader coalescing. A moving fader sends ~100 CCs a second; only its latest
# value matters. The rtmidi thread stores the newest message per control in
# _midi_cc_latest and queues one hub call per control until the hub takes it.
# Order matters for not losing the final value: the rtmidi thread writes the
# value *before* checking _midi_cc_queued, and the hub clears the flag
# *before* reading the value. Plain dict/set operations are atomic under the
# GIL, so no lock is shared with the hub.
_midi_cc_latest: dict = {}     # (port, channel, number) -> newest parsed CC
_midi_cc_queued: set = set()   # controls with a hub call already queued


def _load_midi_mappings() -> list:
    if not MIDI_MAPPINGS_FILE.exists():
        return []
    try:
        data = json.loads(MIDI_MAPPINGS_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    mappings = data.get("mappings") if isinstance(data, dict) else None
    return mappings if isinstance(mappings, list) else []


_midi_mappings_cache: tuple | None = None    # (file identity, mappings)


def _midi_mappings_for_dispatch() -> list:
    """The mappings for a MIDI message, READ ONLY: the list is shared between
    calls (the routes that edit mappings use _load_midi_mappings). Read from
    disk once per version of the file, not once per message: a moving fader
    is dozens of messages a second. Saves replace the file, so its identity
    changes and the next message reads it again."""
    global _midi_mappings_cache
    try:
        st = os.stat(MIDI_MAPPINGS_FILE)
    except OSError:
        return []
    key = (str(MIDI_MAPPINGS_FILE), st.st_ino, st.st_mtime_ns, st.st_size)
    cached = _midi_mappings_cache
    if cached is not None and cached[0] == key:
        return cached[1]
    mappings = _load_midi_mappings()
    _midi_mappings_cache = (key, mappings)
    return mappings


def _save_midi_mappings(mappings: list) -> None:
    MIDI_MAPPINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(MIDI_MAPPINGS_FILE, json.dumps({"mappings": mappings}, indent=2))


def _midi_resolve_channel(fixture_id, channel_offset):
    """fixture_id/channel_offset -> absolute DMX channel, or None if the
    fixture doesn't exist in the current workspace (e.g. a stale mapping)."""
    for fixture in get_workspace_fixtures():
        if fixture.get("id") == fixture_id:
            return _absolute_channel(fixture, channel_offset)
    return None


def _midi_start_chase(chase_id) -> bool:
    """Start chase playback for MIDI dispatch: the /api/chases/<id>/start
    helper, without the Flask request/response wrapping (the dispatch runs on
    the hub, outside a request context)."""
    result, _status = _start_chase_by_ref(chase_id)
    return bool(result.get("success"))


def _midi_stop_chase(chase_id) -> bool:
    """Stop chase playback for MIDI dispatch: the /api/chases/<id>/stop helper."""
    result, _status = _stop_chase_by_ref(chase_id)
    return bool(result.get("success"))


def _midi_stack_go(stack_id) -> None:
    stack = _cue_stack_target_ref(stack_id)
    if stack is not None:
        _cue_stack_go(stack["id"], "next")


def _midi_stack_back(stack_id) -> None:
    stack = _cue_stack_target_ref(stack_id)
    if stack is not None:
        _cue_stack_go(stack["id"], "back")


def _midi_effect_toggle(effect_id) -> None:
    effect = effects.find(_load_effects()["effects"], effect_id)
    if effect is None:
        return
    if effect["id"] in _fx_running:
        _fx_stop(effect["id"], fade_ms=None)
    else:
        try:
            _fx_start(effect["id"], None)
        except EffectError as e:
            log.warning("midi_effect_failed", effect=effect_id, error=str(e))


def _midi_flash_press(mapping_id, action) -> None:
    result = _flash_press({"group": action.get("group"), "level": action.get("level"),
                           "solo": action.get("solo") is True},
                          owner=FLASH_OWNER_MIDI, key=str(mapping_id))
    if not result["success"]:
        log.warning("midi_flash_failed", mapping=mapping_id, error=result.get("error"))


def _midi_flash_release(mapping_id) -> None:
    _flash_release(owner=FLASH_OWNER_MIDI, key=str(mapping_id))


def _midi_actions() -> dict:
    return {
        "set_channel_values": set_channel_values,
        "resolve_channel": _midi_resolve_channel,
        "set_master": lambda level: apply_brightness_live(level, target_groups=None),
        "blackout": lambda: _do_blackout(None),
        "stack_go": _midi_stack_go,
        "stack_back": _midi_stack_back,
        "effect_toggle": _midi_effect_toggle,
        "flash_press": _midi_flash_press,
        "flash_release": _midi_flash_release,
        "activate_scene": apply_existing_scene_live,
        "start_chase": _midi_start_chase,
        "stop_chase": _midi_stop_chase,
    }


def _on_midi_message(port_name: str, raw_message: list) -> None:
    """MidiListener callback, on rtmidi's own thread. Parses the message and
    hands it to the hub; never touches app state here (see the threading
    note above). Never raises."""
    try:
        parsed = midi_engine.parse_midi_message(raw_message)
        if parsed is None:
            return
        if parsed["type"] == "cc":
            slot = (port_name, parsed["channel"], parsed["number"])
            _midi_cc_latest[slot] = parsed
            if slot not in _midi_cc_queued:
                _midi_cc_queued.add(slot)
                _call_on_hub_in_order("midi", _handle_midi_cc, port_name, slot)
        else:
            _call_on_hub_in_order("midi", _handle_midi_message, port_name, parsed)
    except Exception as exc:
        print(f"[midi-listener] could not queue message: {type(exc).__name__}: {exc}")


def _handle_midi_cc(port_name: str, slot: tuple) -> None:
    """Hub side of fader coalescing: apply the newest value for one control."""
    _midi_cc_queued.discard(slot)
    parsed = _midi_cc_latest.get(slot)
    if parsed is not None:
        _handle_midi_message(port_name, parsed)


def _handle_midi_message(port_name: str, parsed: dict) -> None:
    """Record one message for the UI and run its mapping. Runs on the hub.
    A mapping that points at a missing fixture, scene or chase is dropped,
    not fatal, so one bad controller can't take anything down."""
    try:
        _midi_monitor.record(port_name, parsed)
        _note_midi_message(port_name, parsed)
        with _midi_mappings_lock:
            mappings = _midi_mappings_for_dispatch()
            result = midi_engine.dispatch_midi_message(
                parsed, mappings, _midi_actions(), _midi_chase_state
            )
            if result.get("matched") and result.get("mapping_id"):
                _midi_last_values[result["mapping_id"]] = parsed["value"]
        if result.get("matched"):
            _emit("midi_dispatch", {
                "port": port_name,
                "mapping_id": result.get("mapping_id"),
                "action": result.get("action"),
            })
    except Exception as exc:
        log.error("midi_dispatch_failed", error=str(exc))


_midi_listener = midi_engine.MidiListener(dispatch_fn=_on_midi_message)


def _midi_connection_status() -> tuple:
    return connections.midi_status(
        _midi_listener.available,
        [p for p in _midi_listener.connected_ports() if not midi_engine.is_system_port(p)],
        _midi_listener.last_error)


def _note_midi_message(port_name: str, parsed: dict) -> None:
    """One MIDI message for the Connections page and its trigger. Never
    raises: the message's mapping still has to run."""
    try:
        text, key = connections.midi_message(parsed)
        _midi_connection.received(text, note=port_name, key=key and f"{port_name} {key}")
        values = {"number": parsed["number"], "channel": parsed["channel"] + 1,
                  "value": parsed["value"], "port": port_name}
        if parsed["type"] == "cc":
            EXTENSIONS.builtin.fire_trigger("midi_control", **values)
        else:
            EXTENSIONS.builtin.fire_trigger("midi_note", pressed=parsed["type"] == "note_on", **values)
    except Exception as e:
        log.warning("midi_note_failed", error=str(e))


@app.route("/api/midi/devices", methods=["GET"])
def midi_devices():
    """List connected MIDI input devices. Always returns 200 with an empty
    list when python-rtmidi isn't installed or nothing is plugged in."""
    return jsonify({
        "devices": _midi_listener.list_device_names(),
        "available": _midi_listener.available,
    })


@app.route("/api/midi/mappings", methods=["GET"])
def list_midi_mappings():
    return jsonify({"mappings": _load_midi_mappings()})


@app.route("/api/midi/mappings", methods=["POST"])
def create_midi_mapping():
    """Create a MIDI mapping.

    Body:
        {
          "name": "Fixture 0 master",           # optional label
          "input": {"type": "cc", "channel": null, "number": 21},
          "action": {"type": "channel", "fixture_id": 0, "channel_offset": 0,
                     "out_min": 0, "out_max": 255, "curve": "linear"}
        }
    """
    data = request.get_json(silent=True) or {}
    mapping, error = midi_engine.build_mapping(data)
    if error:
        return jsonify({"success": False, "error": error}), 400
    with _midi_mappings_lock:
        mappings = _load_midi_mappings()
        mappings.append(mapping)
        _save_midi_mappings(mappings)
    _emit("midi_mapping_modified", {"mapping_id": mapping["id"], "action": "created"})
    return jsonify({"success": True, "mapping": mapping})


@app.route("/api/midi/mappings/<mapping_id>", methods=["PATCH"])
def update_midi_mapping(mapping_id):
    """Replace an existing mapping's input/action/name. Body shape matches POST."""
    data = request.get_json(silent=True) or {}
    with _midi_mappings_lock:
        mappings = _load_midi_mappings()
        existing = next((m for m in mappings if m.get("id") == mapping_id), None)
        if existing is None:
            return jsonify({"success": False, "error": f"Mapping '{mapping_id}' not found"}), 404

        merged = {
            "name": data.get("name", existing.get("name")),
            "input": data.get("input", existing.get("input")),
            "action": data.get("action", existing.get("action")),
        }
        mapping, error = midi_engine.build_mapping(merged, mapping_id=mapping_id)
        if error:
            return jsonify({"success": False, "error": error}), 400

        mappings = [mapping if m.get("id") == mapping_id else m for m in mappings]
        _save_midi_mappings(mappings)
    _emit("midi_mapping_modified", {"mapping_id": mapping_id, "action": "updated"})
    return jsonify({"success": True, "mapping": mapping})


@app.route("/api/midi/mappings/<mapping_id>", methods=["DELETE"])
def delete_midi_mapping(mapping_id):
    with _midi_mappings_lock:
        mappings = _load_midi_mappings()
        remaining = [m for m in mappings if m.get("id") != mapping_id]
        if len(remaining) == len(mappings):
            return jsonify({"success": False, "error": f"Mapping '{mapping_id}' not found"}), 404
        _save_midi_mappings(remaining)
        _midi_last_values.pop(mapping_id, None)
        _midi_chase_state.pop(mapping_id, None)
    _emit("midi_mapping_modified", {"mapping_id": mapping_id, "action": "deleted"})
    return jsonify({"success": True})


@app.route("/api/midi/monitor", methods=["GET"])
def midi_monitor():
    """What the MIDI tab polls: connected controllers, messages newer than
    ``?after=<seq>`` and the latest value of every control seen.

    Devices come from the ports the listener already has open, so polling
    this is cheap (no rtmidi probe). ``system`` marks ports that aren't
    controllers (ALSA's Midi Through, QLC+'s own client).
    """
    try:
        after = max(0, int(request.args.get("after", 0)))
    except (TypeError, ValueError):
        after = 0
    snap = _midi_monitor.snapshot(after)
    return jsonify({
        "available": _midi_listener.available,
        "devices": [
            {"name": name, "system": midi_engine.is_system_port(name)}
            for name in _midi_listener.connected_ports()
        ],
        **snap,
    })


@app.route("/api/midi/state", methods=["GET"])
def midi_state():
    """Last CC value (0-127) seen per mapping, for the future UI tab to poll."""
    with _midi_mappings_lock:
        return jsonify({"state": dict(_midi_last_values)})


# =============================================================================
# Agentic chat (issue: agent-driven web UI experience)
# =============================================================================
#
# Replaces the v2.2-era one-shot "natural language → JSON action" pattern with
# a proper conversational agent that has access to the full tool surface.
# Uses the LLM provider's native tool-calling (Anthropic tool_use / OpenAI
# function calling), runs a multi-step tool dispatch loop server-side, and
# returns the final assistant message + a trace of which tools were called.
#
# Why server-side: the browser shouldn't hold the provider API key, and the
# tool execution needs access to our internal helpers (workspace XML write,
# QLC+ WebSocket, persistent storage).
#
# Stateless: the client sends the full conversation history on each turn,
# the server processes one turn and returns the updated history. Same model
# as ChatGPT / Claude.ai SPAs.


# ----------------------------------------------------------------------------
# Tool registry — single source of truth, consumed by both Anthropic + OpenAI
# ----------------------------------------------------------------------------
#
# Each tool has:
#   • name        — what the LLM calls it
#   • description — what shows in the LLM's tool catalog
#   • input_schema — JSON schema for the arguments (Anthropic format)
#   • handler     — (args) → dict; tool execution
#
# Handlers dispatch via the Flask test client where there's existing endpoint
# logic to reuse (POST/PATCH/DELETE paths with validation), or call helpers
# directly for read-only operations.

def _call_self(method: str, path: str, body: dict | None = None, *, with_status: bool = False,
               origin: str = flash_limits.LOCAL, stopped: list | None = None) -> dict:
    """Dispatch into our own endpoints via Flask's test client.
    Lets chat tool handlers reuse endpoint validation / response shape
    without re-implementing each one. Negligible perf cost (in-process).

    The test client carries no session cookie, so when a password is set it
    authenticates the same way the MCP server does, with the bearer header
    (#171). Nothing here is reachable from outside: the header only exists
    on this in-process request.

    *with_status* adds the HTTP status to an object response as
    ``status_code`` (extensions' ``ctx.call_core``). *origin* is where the
    command came from; what its limits stop is added to *stopped*."""
    headers = {"Authorization": f"Bearer {LIGHTS_PASSWORD}"} if LIGHTS_PASSWORD else {}
    with app.test_client() as client:
        # Marks the request as in-process so the bearer lockout skips it.
        client.environ_base[_INTERNAL_CALL_ENVIRON_KEY] = True
        client.environ_base[_ORIGIN_ENVIRON_KEY] = origin
        client.environ_base[_STOPPED_ENVIRON_KEY] = stopped
        if method == "GET":
            r = client.get(path, headers=headers)
        elif method == "POST":
            r = client.post(path, json=body or {}, headers=headers)
        elif method == "PUT":
            r = client.put(path, json=body or {}, headers=headers)
        elif method == "PATCH":
            r = client.patch(path, json=body or {}, headers=headers)
        elif method == "DELETE":
            r = client.delete(path, json=body or {}, headers=headers)
        else:
            return {"success": False, "error": f"Unknown method: {method}",
                    **({"status_code": 405} if with_status else {})}
        try:
            result = r.get_json()
        except Exception:
            return {"success": r.status_code < 400, "status_code": r.status_code}
        if not with_status:
            return result or {}
        if result is None:
            result = {}
        if isinstance(result, dict):
            result["status_code"] = r.status_code
        return result


def _q(name) -> str:
    """URL-quote a scene / group / cue list / palette name for a path
    segment, so '?', '#' or '/' in a name can't break the route (#172)."""
    from urllib.parse import quote
    return quote(str(name), safe="")


# Chat tools come from the MCP catalog (#201): mcp_tools.py is generated from
# mcp-server/server.py, and its _get/_post/... go through _call_self here, so
# a tool does the same thing from the Chat tab as from an MCP agent. Which
# tools Chat gets is a setting (chat_tools.json); chat_tools.py holds the
# sections, presets and the filter.

CHAT_TOOLS_FILE = data_path("chat_tools.json")


def _chat_tool_transport(method: str, path: str, body: dict | None, params: dict | None) -> dict:
    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        if query:
            path = f"{path}{'&' if '?' in path else '?'}{query}"
    stopped: list = []
    result = _call_self(method, path, body, origin=flash_limits.AI, stopped=stopped)
    if has_request_context() and "chat_stopped" in g:
        g.chat_stopped += [{**s, **g.get("chat_tool", {})} for s in stopped]
    return result


# Every Chat tool, whichever provider's loop runs it, calls through here, so
# this is the one place a command becomes the model's.
mcp_tools.set_transport(_chat_tool_transport)
_flash_guard = flash_guard.Guard(sys.modules[__name__])


def _chat_tool_handler(fn):
    """Call a catalog tool with the LLM's arguments. Arguments the tool
    doesn't take are dropped rather than failing the call."""
    accepted = set(inspect.signature(fn).parameters)

    def handler(args):
        args = {k: v for k, v in (args or {}).items() if k in accepted}
        if has_request_context():
            g.chat_tool = {"asked": flash_limits.describe(fn.__name__, args)}
        return fn(**args)
    return handler


# Legacy names (chat_tools.ALIASES), with the schema older chats called them with.
_CHAT_ALIAS_TOOLS = [
    {
        "name": "update_scene_from_rig",
        "description": "Older name for update_scene with from_rig=True: replace a saved scene's "
                       "levels with what the rig shows now.",
        "input_schema": {"type": "object", "properties": {"scene": {"type": "string"}}, "required": ["scene"]},
        "handler": lambda a: mcp_tools.update_scene(a["scene"], from_rig=True),
    },
    {
        "name": "save_palette",
        "description": "Older name for create_palette: save the live output as a palette.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "kind": {"type": "string", "enum": ["color", "intensity", "look"]},
                "groups": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["name", "kind"],
        },
        "handler": lambda a: mcp_tools.create_palette(a["name"], kind=a.get("kind", "look"),
                                                      groups=a.get("groups")),
    },
]

_chat_catalog_cache: list[dict] | None = None


def _chat_tool_catalog() -> list[dict]:
    """Every catalog tool as an LLM tool definition plus handler, in MCP order."""
    global _chat_catalog_cache
    if _chat_catalog_cache is None:
        _chat_catalog_cache = [
            {**chat_tools.tool_definition(fn), "handler": _chat_tool_handler(fn)}
            for fn in mcp_tools.TOOLS
        ]
    return _chat_catalog_cache


def _load_chat_tool_settings() -> dict:
    try:
        raw = json.loads(CHAT_TOOLS_FILE.read_text())
    except (OSError, ValueError):
        raw = None
    return chat_tools.normalize_settings(raw)


def _save_chat_tool_settings(settings: dict) -> dict:
    settings = chat_tools.normalize_settings(settings)
    CHAT_TOOLS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(CHAT_TOOLS_FILE, json.dumps(settings, indent=2))
    return settings


def _build_chat_tools(settings: dict | None = None, history: list | None = None) -> list[dict]:
    """The tools the Chat agent gets for one turn: the catalog filtered by the
    saved setting (or *settings*), with password mode always winning. Legacy
    names that *history* already used come along so the conversation replays."""
    if settings is None:
        settings = _load_chat_tool_settings()
    catalog = _chat_tool_catalog()
    on = chat_tools.enabled_tools(settings, [t["name"] for t in catalog],
                                  password_mode=LIGHTS_PASSWORD is not None)
    tools = [t for t in catalog if t["name"] in on]
    used = chat_tools.aliases_in_history(history or [])
    tools += [t for t in _CHAT_ALIAS_TOOLS
              if t["name"] in used and chat_tools.ALIASES[t["name"]] in on]
    return tools


def _chat_tool_settings_view(settings: dict | None = None) -> dict:
    settings = _load_chat_tool_settings() if settings is None else settings
    catalog = [{"name": t["name"], "summary": t["summary"]} for t in _chat_tool_catalog()]
    return chat_tools.describe(settings, catalog, password_mode=LIGHTS_PASSWORD is not None)


@app.route("/api/chat/tools", methods=["GET"])
def get_chat_tool_settings():
    """Which tools the Chat agent can use, grouped for the settings panel."""
    return jsonify({"success": True, **_chat_tool_settings_view()})


@app.route("/api/chat/tools", methods=["PUT", "POST"])
def put_chat_tool_settings():
    """Save the Chat tools setting: {"preset": "operator"|"builder"|"custom",
    "tools": {name: bool}} (tools only for custom)."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("preset") not in chat_tools.PRESETS:
        return jsonify({"success": False,
                        "error": "preset must be one of " + ", ".join(chat_tools.PRESETS)}), 400
    if body.get("tools") is not None and not isinstance(body.get("tools"), dict):
        return jsonify({"success": False, "error": "tools must be an object of name: true/false"}), 400
    unknown = sorted(set(body.get("tools") or {}) - set(chat_tools.TOOLS))
    if unknown:
        return jsonify({"success": False, "error": "Unknown tools: " + ", ".join(unknown)}), 400
    settings = _save_chat_tool_settings(body)
    view = _chat_tool_settings_view(settings)
    _emit("chat_tools_changed", {"preset": view["preset"], "count": view["count"]})
    return jsonify({"success": True, **view})


# ----------------------------------------------------------------------------
# Failover error classification
# ----------------------------------------------------------------------------

def _is_failover_error(exc) -> bool:
    """True when the exception indicates a provider failure worth retrying elsewhere.

    Timeouts and connection errors are always failover-eligible.
    HTTP 5xx, 429 (rate-limit), 402 and 403 are failover-eligible
    (ai_providers.failover_status). Other 4xx are real errors — not retried.
    """
    import requests
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    if isinstance(exc, requests.HTTPError):
        status = exc.response.status_code if exc.response is not None else None
        return ai_providers.failover_status(status)
    return False


# ----------------------------------------------------------------------------
# Anthropic tool-use loop
# ----------------------------------------------------------------------------

_CHAT_SYSTEM_PROMPT = (
    "You are the lighting operator for a QLC+ studio rig. The user is a creator, "
    "photographer, theatre LD, or event producer who wants you to drive the rig. "
    "Use the discovery tools (list_fixtures, list_groups, list_scenes, list_chases, "
    "list_cue_lists, list_templates) when you need to understand the current state — "
    "don't ask the user for context you can fetch yourself. "
    "Prefer high-level abstractions (palette, color_temperature, apply_template, "
    "activate_scene) over low-level set_channel writes. "
    "When the user wants a 'show' or 'timed sequence', use cue lists. "
    "When they step through numbered cues by hand (theatre-style GO), use cue stacks. "
    "When the user wants a looping motion sequence, use chases. "
    "For Kelvin requests, use color_temperature with the Kelvin number directly. "
    "Be concise — operators don't want long explanations, they want lights changed. "
    "Your tools are chosen in the Chat tools setting (Settings tab): if a request needs "
    "a tool you don't have, say so and point there instead of improvising with other tools. "
    "For safety your tools can't make lights flash more than 3 times a second: keep strobes at 3 Hz or "
    "slower unless the user asks for a faster one. A tool that reports it was stopped did not run; say so, "
    "and that the user can allow it with the button below your answer."
)


def _anthropic_chat_loop(messages: list, tools: list, model: str, api_key: str, max_iters: int = 10,
                         system: str | None = None, tool_choice: str | None = None,
                         stop_when=None, provider=None, purpose: str = "chat") -> dict:
    """Run Anthropic's tool_use loop against /v1/messages.

    Returns:
        {
          "messages": updated history (assistant messages + tool_result user messages),
          "tool_calls": [{name, input, output}, ...] for telemetry,
          "stop_reason": 'end_turn' | 'max_iters' | 'tool_use' | 'error' | 'stopped',
        }

    *system* replaces the Chat prompt; tool_choice "any" makes every reply a
    tool call (sent as "auto" to models that refuse forced tool use, see
    ai_models.anthropic_tool_choice); *stop_when* (no arguments) is asked after each round of tool
    calls and ends the loop with stop_reason "stopped" when it says so.
    *provider* says where to send the requests (default: Anthropic with
    *api_key*); *purpose* is what they are for.
    """
    provider = provider or ai_providers.builtin("anthropic", api_key, model)
    tool_handlers = {t["name"]: t["handler"] for t in tools}
    tool_calls_made = []
    reply_headers: list = []
    response_model = None

    def done(stop_reason, **extra):
        return {"messages": messages, "tool_calls": tool_calls_made, "stop_reason": stop_reason,
                "response_model": response_model, "provider_meta": _ai_meta(provider, reply_headers), **extra}

    for _ in range(max_iters):
        try:
            payload = ai_providers.request_body(
                ai_providers.ANTHROPIC_WIRE, model, messages, system=system or _CHAT_SYSTEM_PROMPT,
                tools=tools, max_tokens=4096, tool_choice=tool_choice)
            data, headers = _ai_post(provider, purpose, payload, 60)
            reply = ai_providers.parse_reply(ai_providers.ANTHROPIC_WIRE, data)
        except Exception as e:
            return done("error", **_ai_failure(provider, e))
        reply_headers.append(headers)
        response_model = reply["model"]
        _log_ai_usage(provider.id, purpose, response_model or model, reply["usage"])

        # Append assistant response (preserves tool_use blocks for protocol)
        messages.append({"role": "assistant", "content": reply["content"]})

        # Find tool_use blocks
        tool_use_blocks = [b for b in reply["content"] if b.get("type") == "tool_use"]
        if not tool_use_blocks:
            return done(reply["stop_reason"])

        # Execute each requested tool call
        tool_results = []
        for block in tool_use_blocks:
            name = block.get("name")
            tool_input = block.get("input", {}) or {}
            tool_id = block.get("id")
            handler = tool_handlers.get(name)
            if handler is None:
                output = {"error": f"Unknown tool: {name}"}
            else:
                try:
                    output = handler(tool_input)
                except Exception as e:
                    output = {"error": f"{type(e).__name__}: {e}"}

            tool_calls_made.append({"name": name, "input": tool_input, "output": output})
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tool_id,
                "content": json.dumps(output)[:8000],  # cap to keep context manageable
            })

        # Feed tool results back as a user turn
        messages.append({"role": "user", "content": tool_results})
        if stop_when is not None and stop_when():
            return done("stopped")

    return done("max_iters")


# ----------------------------------------------------------------------------
# OpenAI tool-calling loop (parallel path)
# ----------------------------------------------------------------------------

def _openai_chat_loop(messages: list, tools: list, model: str, api_key: str, max_iters: int = 10,
                      system: str | None = None, tool_choice: str | None = None,
                      stop_when=None, provider=None, purpose: str = "chat") -> dict:
    """Run OpenAI's function-calling loop against /v1/chat/completions.

    Translates between OpenAI's message shape and our normalized shape on
    the way out — the client always sees Anthropic-style messages.
    *system*, *tool_choice*, *stop_when*, *provider* and *purpose* as for
    _anthropic_chat_loop (tool_choice "any" is OpenAI's "required").
    """
    provider = provider or ai_providers.builtin("openai", api_key, model)
    tool_handlers = {t["name"]: t["handler"] for t in tools}
    tool_calls_made = []
    reply_headers: list = []
    response_model = None

    def done(stop_reason, **extra):
        return {"messages": messages, "tool_calls": tool_calls_made, "stop_reason": stop_reason,
                "response_model": response_model, "provider_meta": _ai_meta(provider, reply_headers), **extra}

    refusal = ai_models.openai_tools_refusal(model)
    if refusal:
        # Fails the same way on every try, so no request and no failover.
        return done("error", error=refusal, should_failover=False, http_status=None)

    openai_messages = ai_providers.openai_messages(messages, system or _CHAT_SYSTEM_PROMPT)

    for _ in range(max_iters):
        try:
            data, headers = _ai_post(provider, purpose, {
                "model": model,
                "messages": openai_messages,
                "tools": ai_providers.openai_tools(tools),
                # max_tokens is refused by OpenAI's reasoning models;
                # max_completion_tokens works for those and gpt-4.1 alike.
                "max_completion_tokens": 4096,
                **ai_models.openai_extra_params(model),
                **({"tool_choice": ai_providers.openai_tool_choice(tool_choice)} if tool_choice else {}),
            }, 60)
            reply = ai_providers.parse_reply(ai_providers.OPENAI_WIRE, data)
        except Exception as e:
            return done("error", **_ai_failure(provider, e))
        reply_headers.append(headers)
        response_model = reply["model"]
        _log_ai_usage(provider.id, purpose, response_model or model, reply["usage"])

        msg = data["choices"][0]["message"]
        openai_messages.append(msg)

        # Mirror into the Anthropic-style history we return
        messages.append({"role": "assistant", "content": reply["content"]})

        if not msg.get("tool_calls"):
            return done(data["choices"][0].get("finish_reason", "end_turn"))

        # Execute each tool call
        tool_result_blocks = []
        for tc in msg["tool_calls"]:
            name = tc["function"]["name"]
            try:
                tc_input = json.loads(tc["function"]["arguments"])
            except ValueError:
                tc_input = {}
            handler = tool_handlers.get(name)
            if handler is None:
                output = {"error": f"Unknown tool: {name}"}
            else:
                try:
                    output = handler(tc_input)
                except Exception as e:
                    output = {"error": f"{type(e).__name__}: {e}"}

            tool_calls_made.append({"name": name, "input": tc_input, "output": output})
            output_str = json.dumps(output)[:8000]
            openai_messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": output_str,
            })
            tool_result_blocks.append({
                "type": "tool_result",
                "tool_use_id": tc["id"],
                "content": output_str,
            })
        # Mirror into normalized history
        messages.append({"role": "user", "content": tool_result_blocks})
        if stop_when is not None and stop_when():
            return done("stopped")

    return done("max_iters")


# ----------------------------------------------------------------------------
# Failover orchestrator
# ----------------------------------------------------------------------------

def _run_chat_with_failover(incoming_messages: list, tools: list, purpose: str = "chat",
                            model_override: str | None = None, **loop_kwargs) -> dict:
    """Run one chat turn through the provider chain (_ai_chain).

    Skips providers that aren't available (no API key) or whose circuit
    breaker is open; on a failover-eligible error records the failure and
    continues with the next. Returns the loop result dict augmented with
    'served_by', 'served_model', 'provider_label', 'switched', and
    'attempts'. *purpose* picks each provider's model; *model_override*
    replaces it for every provider. *loop_kwargs* go to the provider loop
    (max_iters, system, tool_choice, stop_when).
    """
    messages_to_try = list(incoming_messages)
    ran: list = []      # every tool call of this turn, whichever provider asked for it

    def attempt(provider):
        nonlocal messages_to_try
        model = _ai_model(provider, purpose, model_override)
        key = _provider_config(provider.id)[1] if provider.builtin else ""
        loop = _anthropic_chat_loop if provider.wire == ai_providers.ANTHROPIC_WIRE else _openai_chat_loop
        result = loop(list(messages_to_try), tools, model, key, provider=provider, purpose=purpose,
                      **loop_kwargs)
        ran.extend(result.get("tool_calls") or [])
        if result.get("stop_reason") == "error":
            # Forward messages at the clean turn boundary to the next provider.
            messages_to_try = result.get("messages", messages_to_try)
        result["served_model"] = model if provider.builtin else result.get("response_model") or model
        result["provider_label"] = provider.label
        return result

    result = _run_ai_chain(_ai_chain(purpose, need_tools=True), attempt)
    if result["served_by"] is None:
        result.update(messages=incoming_messages)
    # A turn that failed keeps the calls that ran (#471): their effect on the
    # rig is real, and hiding them made a retry run them a second time.
    result["tool_calls"] = ran
    return result


# Turns that failed after tools had run, by conversation: the next turn there
# is told, so a resent "next cue" doesn't press GO again (#471). In memory
# only: after a restart the page's warning is all there is.
_chat_half_turns: dict[str, list] = {}
_CHAT_HALF_TURNS_MAX = 64


def _chat_remember_half_turn(conv_id, ran: list) -> None:
    _chat_half_turns.pop(conv_id, None)
    if not conv_id or not ran:
        return
    _chat_half_turns[conv_id] = ran
    while len(_chat_half_turns) > _CHAT_HALF_TURNS_MAX:
        _chat_half_turns.pop(next(iter(_chat_half_turns)))


# What a person allowed since Chat's last answer, by conversation: the next
# turn there is told, so it doesn't ask for it again. In memory, as above.
_chat_allowed: dict[str, list] = {}


def _chat_offer_approvals(stopped: list, conv_id) -> list:
    """The turn's stopped actions for the page, each with the id its Allow
    button sends. The ids are made here, after the model's last word, and are
    in no message: the model never sees one, and neither does the history."""
    out, seen = [], set()
    now = time.monotonic()
    for action in stopped:
        same = flash_limits.digest([action["method"], action["path"], action["body"]])
        if same in seen:            # the model asked twice: one button
            continue
        seen.add(same)
        key = secrets.token_urlsafe(24)
        asked = action.get("asked") or flash_limits.describe(None, action["body"])
        _flash_guard.approvals.add(key, {**action, "asked": asked, "conversation_id": conv_id}, now)
        out.append({"id": key, "asked": asked, "reason": action["reason"],
                    "expires_in": _flash_guard.approvals.ttl_s})
    return out


@app.route("/api/chat/approvals/<approval_id>", methods=["POST"])
def allow_stopped_action(approval_id):
    """A person allows one action the flash limits stopped: exactly that
    request runs, once, as theirs. Refused for anything inside this process
    (a Chat tool, an extension), once used or expired, and when what it
    would do has changed since it was stopped."""
    if request.environ.get(_INTERNAL_CALL_ENVIRON_KEY):
        return jsonify({"success": False, "error": "Only a person can allow this"}), 403
    action = _flash_guard.approvals.take(approval_id, time.monotonic())
    if action is None:
        return jsonify({"success": False, "error": "This can't be allowed any more. Ask Chat again."}), 404
    if action["digest"] != _flash_guard.subject_digest(
            action["method"], action["endpoint"], action["view_args"], action["body"], action["origin"]):
        return jsonify({"success": False, "error": "This has changed since it was stopped. Ask Chat again."}), 409
    result = _call_self(action["method"], action["path"], action["body"])
    ok = bool(result.get("success"))
    if ok and action["conversation_id"]:
        _chat_allowed.setdefault(action["conversation_id"], []).append(action["asked"])
        while len(_chat_allowed) > _CHAT_HALF_TURNS_MAX:
            _chat_allowed.pop(next(iter(_chat_allowed)))
    log.info("flash_limit_allowed", asked=action["asked"], success=ok)
    return jsonify({"success": ok, "asked": action["asked"],
                    **({} if ok else {"error": result.get("error") or "It didn't run"})}), 200 if ok else 502


# ----------------------------------------------------------------------------
# Chat history persistence helpers
# ----------------------------------------------------------------------------

def _derive_chat_title(messages: list) -> str:
    """Return a short title from the first user text in messages."""
    for m in messages:
        if m.get("role") == "user":
            content = m.get("content", "")
            if isinstance(content, str):
                return chat_store.derive_title(content)
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        return chat_store.derive_title(block.get("text", ""))
    return "New conversation"


def _try_summarize(conv_id: str) -> None:
    """Background task: generate and persist a 1-2 sentence conversation summary."""
    try:
        msgs = chat_store.get_messages(CHAT_DB_PATH, conv_id)
        lines = []
        for m in msgs[-30:]:
            content = m["content"]
            text = ""
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text", "")
                        break
            if text.strip():
                lines.append(f"{m['role'].upper()}: {text.strip()[:200]}")
        if not lines:
            return
        system = (
            "Summarize this lighting control conversation in 1-2 sentences. "
            "Focus on what was accomplished (scenes created, colors set, issues resolved). "
            "Be concise."
        )
        conv_text = "\n".join(lines)
        reply = _ai_request("summary", system=system, messages=[{"role": "user", "content": conv_text}],
                            max_tokens=1024, cap_openai=False)
        if reply["stop_reason"] == "error":
            return
        summary = ai_providers.text_of(reply["content"]).strip()
        if summary:
            chat_store.update_summary(CHAT_DB_PATH, conv_id, summary)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# /api/conversations routes
# ----------------------------------------------------------------------------

@app.route("/api/conversations", methods=["GET"])
def list_conversations_route():
    return jsonify(chat_store.list_conversations(CHAT_DB_PATH))


@app.route("/api/conversations", methods=["POST"])
def create_conversation_route():
    data = request.get_json(silent=True) or {}
    title = data.get("title", "")
    conv_id = chat_store.create_conversation(CHAT_DB_PATH, title=title)
    return jsonify({"id": conv_id}), 201


@app.route("/api/conversations/search", methods=["GET"])
def search_conversations_route():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify([])
    return jsonify(chat_store.search_conversations(CHAT_DB_PATH, q))


@app.route("/api/conversations/<conv_id>", methods=["GET"])
def get_conversation_route(conv_id):
    if not chat_store.conversation_exists(CHAT_DB_PATH, conv_id):
        return jsonify({"error": "not found"}), 404
    msgs = chat_store.get_messages(CHAT_DB_PATH, conv_id)
    return jsonify({"messages": msgs})


@app.route("/api/conversations/<conv_id>", methods=["DELETE"])
def delete_conversation_route(conv_id):
    chat_store.delete_conversation(CHAT_DB_PATH, conv_id)
    return "", 204


@app.route("/api/conversations/<conv_id>/fork", methods=["POST"])
def fork_conversation_route(conv_id):
    if not chat_store.conversation_exists(CHAT_DB_PATH, conv_id):
        return jsonify({"error": "not found"}), 404
    data = request.get_json(silent=True) or {}
    upto = data.get("upto_index")
    try:
        new_id = chat_store.fork_conversation(CHAT_DB_PATH, conv_id, upto_index=upto)
    except ValueError as err:
        return jsonify({"error": str(err)}), 400
    return jsonify({"id": new_id}), 201


def _no_ai_error(chain: list, builtin_message: str) -> str:
    """Why nothing in *chain* can be used."""
    if all(p.builtin for p in chain):
        return builtin_message
    return "No AI provider is available right now. Set an API key in .env, or see Settings → AI models."


# ----------------------------------------------------------------------------
# /api/chat endpoint
# ----------------------------------------------------------------------------

def _same_chat_message(a, b) -> bool:
    return isinstance(a, dict) and isinstance(b, dict) and \
        a.get("role") == b.get("role") and a.get("content") == b.get("content")


def _chat_history_behind(incoming: list, existing_count: int, last_stored) -> bool:
    """True when the conversation holds messages the browser didn't send: it
    was added to from another device, or by a message sent after a failed
    one. The same message sent again after a failure is not that. Pure."""
    return existing_count >= len(incoming) and not (
        existing_count == len(incoming) and _same_chat_message(last_stored, incoming[-1]))


def _chat_turns_to_store(incoming: list, result: dict, existing_count: int,
                         last_stored=None, sent_count: int | None = None) -> list:
    """The messages of this turn that aren't in the conversation yet. Pure.

    What the turn produced is everything after the *sent_count* messages the
    model was given (all of *incoming* unless some were left out), so it is
    stored whole: slicing by the stored count instead cut a turn in half
    when the browser's copy was older than the stored one, leaving a tool
    result without its tool call (#472). What the browser sent is stored
    from the stored count on; when the conversation is already longer than
    that, only its newest message is new, unless that is the stored one sent
    again after a failure (*last_stored*).

    A turn that failed keeps what the user sent and nothing of the half
    answer: the browser shows the error, drops that half, and sends the same
    message again on retry. The stored history then matches what it sends,
    so the retry's answer is saved whole."""
    sent = len(incoming) if sent_count is None else sent_count
    produced = [] if result.get("stop_reason") == "error" else list(result.get("messages", [])[sent:])
    if existing_count < len(incoming):
        return [*incoming[existing_count:], *produced]
    if incoming and _same_chat_message(last_stored, incoming[-1]):
        return produced
    return [*incoming[-1:], *produced]


@app.route("/api/chat", methods=["POST"])
def handle_chat():
    """Stateless agentic chat — client sends full message history, server
    processes one turn (which may include several internal tool dispatches),
    returns the updated history plus a trace of tool calls.

    Body:
        {
          "messages": [
            { "role": "user", "content": "Set the key lights to 3200K" }
          ]
        }

    Response:
        {
          "success": true,
          "messages": [...updated history...],
          "tool_calls": [{name, input, output}, ...],
          "stopped": [{id, asked, reason, expires_in}, ...],   # what the
                                    # flash limits stopped; a person allows
                                    # one with POST /api/chat/approvals/<id>
          "stop_reason": "end_turn" | "max_iters" | "error",
          "provider": "anthropic",
          "model": "...",
          "history_reload": true,   # only when the stored conversation is
                                    # not what was sent: fetch it again
        }
    """
    data = request.get_json(silent=True) or {}
    incoming_messages = data.get("messages") or []
    if not isinstance(incoming_messages, list) or not incoming_messages:
        return jsonify({"success": False, "error": "messages must be a non-empty array"}), 400

    chain = _ai_chain("chat", need_tools=True)
    if not chain:
        return jsonify({
            "success": False,
            "error": (
                f"Agentic chat requires AI_PROVIDER=anthropic or openai (got {AI_PROVIDER!r}). "
                "Ollama tool-calling is not supported yet."
            ),
        }), 400
    if not any(p.is_available() for p in chain):
        return jsonify({"success": False, "error": _no_ai_error(
            chain, "No API key configured for any provider in the failover chain")}), 400

    # Resolve or create the conversation for persistence.
    # A history that can't be read or written doesn't stop the turn: it runs
    # unsaved, and the answer says so (history_saved).
    conv_id = data.get("conversation_id") or None
    history_error = None
    last_stored = None
    try:
        if conv_id and chat_store.conversation_exists(CHAT_DB_PATH, conv_id):
            existing_count = chat_store.message_count(CHAT_DB_PATH, conv_id)
            last_stored = chat_store.last_message(CHAT_DB_PATH, conv_id)
        else:
            conv_id = chat_store.create_conversation(
                CHAT_DB_PATH, title=_derive_chat_title(incoming_messages)
            )
            existing_count = 0
    except sqlite3.Error as err:
        history_error, conv_id, existing_count = str(err), None, 0

    tools = _build_chat_tools(history=incoming_messages)
    g.chat_stopped = []
    allowed = _chat_allowed.pop(conv_id, [])
    note = "\n\n".join(n for n in (
        chat_tools.retry_note(_chat_half_turns.get(conv_id) or []),
        flash_limits.approved_note(allowed) if allowed else "") if n)
    # A history with a tool result and no tool call is refused outright; one
    # stored before #472 was fixed is sent without it.
    sent_messages = chat_tools.without_orphan_tool_results(incoming_messages)
    reload_history = sent_messages is not incoming_messages or \
        _chat_history_behind(incoming_messages, existing_count, last_stored)
    result = _run_chat_with_failover(list(sent_messages), tools,
                                     **({"system": f"{_CHAT_SYSTEM_PROMPT}\n\n{note}"} if note else {}))
    failed = result.get("stop_reason") == "error"
    ran_before = chat_tools.ran_before_error(result.get("tool_calls")) if failed else []
    if failed:
        if allowed:
            _chat_allowed[conv_id] = allowed        # not told yet
        # A second failure keeps what the first one ran as well.
        _chat_remember_half_turn(conv_id, [*(_chat_half_turns.get(conv_id) or []), *ran_before])
    else:
        _chat_remember_half_turn(conv_id, [])
    served_by = result.get("served_by") or AI_PROVIDER
    served_model = result.get("served_model") or (_provider_config(served_by)[0] if served_by else AI_MODEL)

    # Persist the new turns (everything that wasn't already in the DB).
    # The turn's tools have already run by now, so a failed save must not turn
    # the answer into an error: the caller would retry and run them again.
    if history_error is None:
        try:
            new_turns = _chat_turns_to_store(incoming_messages, result, existing_count,
                                             last_stored, len(sent_messages))
            if new_turns:
                chat_store.append_messages(CHAT_DB_PATH, conv_id, new_turns)

            # Auto-summarise asynchronously when we cross a multiple of CHAT_SUMMARIZE_EVERY.
            total = chat_store.message_count(CHAT_DB_PATH, conv_id)
            if total >= CHAT_SUMMARIZE_EVERY and total % CHAT_SUMMARIZE_EVERY == 0:
                threading.Thread(target=_try_summarize, args=(conv_id,), daemon=True).start()
        except sqlite3.Error as err:
            history_error = str(err)
    if history_error is not None:
        log.error("chat_history_not_saved", error=history_error)

    return jsonify({
        "success": result.get("stop_reason") not in ("error",),
        "messages": result.get("messages", []),
        "tool_calls": result.get("tool_calls", []),
        "stopped": _chat_offer_approvals(g.chat_stopped, conv_id),
        "stop_reason": result.get("stop_reason"),
        "provider": served_by,
        "provider_label": result.get("provider_label"),
        "provider_meta": result.get("provider_meta"),
        "model": served_model,
        "conversation_id": conv_id,
        "switched": result.get("switched", False),
        "failover_chain": [p.id for p in chain],
        "attempts": result.get("attempts", []),
        "history_saved": history_error is None,
        **({"history_reload": True} if reload_history and history_error is None else {}),
        **({"error": result["error"]} if result.get("error") else {}),
        **({"ran_before_error": ran_before} if ran_before else {}),
    })


# ----------------------------------------------------------------------------
# Ask AI to change a timeline cue
# ----------------------------------------------------------------------------
# One cue, one request, a proposal back. cue_edit.py builds the context and
# checks the answer; this runs the provider loop with a few tools that never
# reach the rig, and validates the proposed cue like a save would. Nothing is
# stored: the timeline applies the proposal as an ordinary (undoable) edit.

def _cue_edit_rig() -> dict:
    """The rig's fixtures, groups and named looks for the cue-edit context."""
    def items(result, key):
        value = result.get(key) if isinstance(result, dict) else None
        return value if isinstance(value, list) else []
    pals = items(mcp_tools.list_palettes(), "palettes")
    try:
        rgb_plans = []
        for f in get_workspace_fixtures():
            fx = audio_react.plan_fixture(_fixture_roles(f), lambda off, f=f: _absolute_channel(f, off))
            if fx["rgb"]:
                rgb_plans.append(fx["rgb"])
        for p in pals:
            rgb = effects.palette_swatch(p.get("values") or {}, rgb_plans)
            if rgb is not None:
                p["color"] = cue_edit.hex_color(rgb)
    except Exception as e:   # colours are a nicety; the names still go
        log.warning("cue_edit_palette_colors_failed", error=str(e))
    return cue_edit.summarize_rig(
        fixtures=items(mcp_tools.list_fixtures(), "fixtures"),
        groups=items(mcp_tools.list_groups(), "groups"),
        scenes=items(mcp_tools.list_scenes(), "scenes"),
        palettes=pals,
        effects=items(mcp_tools.list_effects(), "effects"),
        chases=items(mcp_tools.list_chases(), "chases"),
    )


def _cue_edit_tools(current: dict, known_groups: list, state: dict, source: str = "any") -> list[dict]:
    """propose_cue plus the catalog tools in cue_edit.CATALOG_TOOLS, made safe
    for editing: a generated scene is never applied and a new effect never
    starts."""
    by_name = {t["name"]: t for t in _chat_tool_catalog()}
    tools = []
    for name in cue_edit.tools_for(source):
        tool = by_name.get(name)
        if tool is None:
            continue
        handler = tool["handler"]
        if name == "generate_scene":
            handler = (lambda h: lambda a: h({**(a or {}), "apply": False}))(handler)
        elif name == "create_effect":
            handler = (lambda h: lambda a: h({**(a or {}), "start": False}))(handler)

        def recorded(args, _h=handler, _name=name):
            out = _h(args)
            state["calls"].append({"name": _name, "input": args or {}, "output": out})
            return out
        tools.append({**tool, "handler": recorded})

    def propose(args):
        cue, err = cue_edit.proposal_to_cue(current, args, known_groups)
        if not err and source == "new" and not cue_edit.uses_created(cue, cue_edit.created_items(state["calls"])):
            err = ("The user asked for something new: make a palette or effect first "
                   "(create_palettes or create_effect), then propose a cue that uses it.")
        if not err:
            norm = _normalize_cue(cue)
            err = norm.get("error") or _validate_cue_action(norm)
        if err:
            state["errors"].append(err)
            return {"success": False, "error": err}
        state["cue"] = norm
        state["summary"] = str((args or {}).get("summary") or "").strip()[:300]
        return {"success": True}

    tools.append({**cue_edit.PROPOSE_TOOL, "handler": propose})
    return tools


def _look_tweak_fixtures() -> list:
    """Workspace fixtures in stage order with what look_tweak needs."""
    return [{**f, "roles": _fixture_roles(f), "channel_info": _fixture_channels_info(f)}
            for f in stage_names.stage_ordered(get_workspace_fixtures(), _load_stage_layout())]


def _suggest_look_tweak(cl: dict, cues: list, index: int, prompt: str, song, model_override):
    """Ask AI, source "tweak": new levels for the palette or scene cue
    *index* uses. Stores nothing and touches no lights; the browser opens
    the answer in the level editor as unsaved changes."""
    current = cues[index]
    params = current.get("parameters") or {}
    if current["action"] == "apply_palette":
        ref = {"kind": "palette", "name": str(params.get("palette") or "")}
    elif current["action"] == "activate_scene":
        ref = {"kind": "scene", "name": str(params.get("scene") or "")}
    else:
        return jsonify({"success": False, "error": "Tweak works on a cue that applies a palette or a scene."}), 400
    levels, pal, err = _look_levels(ref)
    if err:
        return jsonify({"success": False, "error": err}), 404
    if pal:
        ref["name"] = pal["name"]
    kind = pal.get("kind", "look") if pal else "look"
    fixtures = _look_tweak_fixtures()
    covered = look_tweak.covered_channels(fixtures, kind)
    groups = [{"name": n, "fixtures": _normalize_fixture_ids(g.get("fixtures", []))}
              for n, g in _load_groups().items()]
    cue_ctx = cue_edit.build_context(cl["name"], cues, index, song)
    where = {**cue_ctx["cue"], **({"song": song} if song else {})}
    context = look_tweak.build_context({**ref, "note": (pal or {}).get("note")}, levels, fixtures, kind,
                                       groups, where)
    state: dict = {"values": None, "summary": "", "errors": []}

    def propose(args):
        values, err = look_tweak.apply_changes(levels, (args or {}).get("changes"), covered)
        if err:
            state["errors"].append(err)
            return {"success": False, "error": err}
        state["values"] = values
        state["summary"] = str((args or {}).get("summary") or "").strip()[:300]
        return {"success": True}

    started = time.monotonic()
    result = _run_chat_with_failover(
        [{"role": "user", "content": look_tweak.user_message(context, prompt)}],
        [{**look_tweak.PROPOSE_TOOL, "handler": propose}],
        purpose="cue_edit", model_override=model_override,
        max_iters=look_tweak.MAX_ROUNDS, system=look_tweak.SYSTEM_PROMPT, tool_choice="any",
        stop_when=lambda: state["values"] is not None,
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    served_by = result.get("served_by") or AI_PROVIDER
    meta = {
        "provider": served_by,
        "model": result.get("served_model") or (_provider_config(served_by, "cue_edit")[0] if served_by else ""),
        "provider_meta": result.get("provider_meta"),
        "source": "tweak",
        "rounds": sum(1 for m in result.get("messages", []) if m.get("role") == "assistant"),
        "elapsed_ms": elapsed_ms,
    }
    log.info("look_tweak", cue_list=cl["id"], index=index, look=ref["name"], provider=served_by,
             rounds=meta["rounds"], elapsed_ms=elapsed_ms, proposed=state["values"] is not None)
    if state["values"] is None:
        why = result.get("error") or (state["errors"][-1] if state["errors"]
                                      else "The AI didn't propose new levels.")
        return jsonify({"success": False, "error": why, **meta}), 502 if result.get("error") else 422
    return jsonify({
        "success": True,
        "index": index,
        "look": {**ref, "palette_kind": kind if pal else None},
        "before_values": levels,
        "values": state["values"],
        "level_changes": look_tweak.level_changes(levels, state["values"], fixtures),
        "summary": state["summary"],
        **meta,
    })

def _ai_models_view(saved: dict | None = None) -> dict:
    saved = _load_ai_models() if saved is None else saved
    return ai_models.describe(saved, os.environ, {"openai": _OPENAI_MODEL, "anthropic": _ANTHROPIC_MODEL},
                              _AI_FAILOVER_CHAIN)


@app.route("/api/ai/models", methods=["GET"])
def get_ai_models():
    """Which model Chat and Ask AI on a cue use, per provider in the chain."""
    return jsonify({"success": True, "provider": AI_PROVIDER, **_ai_models_view()})


@app.route("/api/ai/models", methods=["PUT", "POST"])
def put_ai_models():
    """Save {provider: {"chat": model, "cue_edit": model}}; "" goes back to
    the environment's model. Replaces the whole setting."""
    saved, errors = ai_models.parse_update(request.get_json(silent=True))
    if errors:
        return jsonify({"success": False, "error": " ".join(errors)}), 400
    AI_MODELS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(AI_MODELS_FILE, json.dumps(saved, indent=2))
    return jsonify({"success": True, "provider": AI_PROVIDER, **_ai_models_view(saved)})


@app.route("/api/ai/scene", methods=["POST"])
def ai_scene():
    """Scene XML for a rig described in the request; lights nothing and
    saves nothing. This is how lightsctl's generate-scene and group-scene use
    the server's AI providers (scene_gen.py).

    Body: {"description": "...", "style": "complete"?, "fixtures": {...}}.
    """
    body = request.get_json(silent=True) or {}
    description = str(body.get("description") or "").strip()
    fixtures = body.get("fixtures")
    if not description or not isinstance(fixtures, dict):
        return jsonify({"success": False, "code": "bad_request",
                        "error": "Send a description and the fixture inventory."}), 400
    made = _generate_scene_xml(description, str(body.get("style") or "complete"), fixtures, timeout=90)
    if not made["success"]:
        return jsonify(made), 503 if made["code"] == scene_gen.NO_AI else 502
    return jsonify(made)


def _ai_providers_view() -> dict:
    """The providers there are and the order they are tried in. *order* is
    what a plain request would use now; *saved* the user's choice."""
    registry = _ai_registry("chat")
    return {
        "providers": [{"id": p.id, "label": p.label, "builtin": p.builtin, "tools": p.tools,
                       "available": p.is_available()} for p in registry.values()],
        "extensions": any(not p.builtin for p in registry.values()),
        "order": [p.id for p in _ai_chain("command")],
        "saved": _load_ai_order(),
    }


@app.route("/api/ai/providers", methods=["GET"])
def get_ai_providers():
    return jsonify({"success": True, **_ai_providers_view()})


@app.route("/api/ai/providers", methods=["PUT", "POST"])
def put_ai_providers():
    """Save {"order": [first choice, if that fails, ...]}; [] goes back to
    the default. Only matters when an extension has added a provider."""
    if not _extension_ai_providers():
        return jsonify({"success": False,
                        "error": "Only the built-in providers are here: set AI_PROVIDER_FAILOVER in .env."}), 400
    order, error = ai_providers.parse_order(request.get_json(silent=True), _ai_registry("chat"))
    if error:
        return jsonify({"success": False, "error": error}), 400
    AI_CHAIN_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(AI_CHAIN_FILE, json.dumps({"order": order}, indent=2))
    return jsonify({"success": True, **_ai_providers_view()})


@app.route("/api/cue_lists/<cl_id_or_name>/cues/<int:index>/suggest_edit", methods=["POST"])
def suggest_cue_edit(cl_id_or_name, index):
    """Ask the AI to change one cue. Stores nothing.

    Body: {"prompt": "...", "cues": [...]?, "song": {...}?}. *cues* are the
    timeline's unsaved cues (default: the saved ones); *index* counts them
    in time order from 0. *song* is what the music does around the cue
    (AudioCues.songContextAt in the browser).

    Returns {"success", "cue" (normalized, validated), "before", "changes"
    (field-by-field), "summary", "created" ([{kind, name}] saved on the way),
    "provider", "model", "rounds", "elapsed_ms"}.

    "source" picks where the change comes from: "any", "existing", "new",
    or "tweak", which keeps the cue and changes the levels of the palette or
    scene it uses instead (_suggest_look_tweak). That returns {"look",
    "before_values", "values", "level_changes", "summary", ...} and saves
    nothing. "model" overrides the provider's model.
    """
    body = request.get_json(silent=True) or {}
    _data, cl = _find_cue_list(cl_id_or_name)
    if cl is None:
        return jsonify({"success": False, "error": f"Cue list not found: {cl_id_or_name}"}), 404
    prompt, err = cue_edit.clean_prompt(body.get("prompt"))
    if err:
        return jsonify({"success": False, "error": err}), 400
    if "cues" in body:
        cues, errors = _normalize_cues(body["cues"], check_refs=False)
        if errors:
            return jsonify({"success": False, "error": "One or more cues are invalid", "cue_errors": errors}), 400
    else:
        cues = sorted(cl.get("cues", []), key=lambda c: c["at_ms"])
    if not 0 <= index < len(cues):
        return jsonify({"success": False, "error": f"No cue {index + 1}: the list has {len(cues)}."}), 404

    chain = _ai_chain("cue_edit", need_tools=True)
    if not chain:
        return jsonify({
            "success": False,
            "error": (f"Ask AI needs AI_PROVIDER=anthropic or openai (it's {AI_PROVIDER!r}): "
                      "it picks and makes looks with tools, which Ollama can't call. "
                      "Edit the cue by hand, or set an Anthropic or OpenAI key in .env."),
        }), 400
    if not any(p.is_available() for p in chain):
        return jsonify({"success": False,
                        "error": _no_ai_error(chain, "No API key is set for the AI provider.")}), 400
    model_override = body.get("model")
    if model_override is not None and not ai_models.valid_model(model_override):
        return jsonify({"success": False, "error": "model must be a model ID like gpt-6.1-terra."}), 400
    source = body.get("source", "any")
    if source not in cue_edit.SOURCES:
        return jsonify({"success": False, "error": f"source must be one of {', '.join(cue_edit.SOURCES)}."}), 400

    current = cues[index]
    if source == "tweak":
        return _suggest_look_tweak(cl, cues, index, prompt, cue_edit.clean_song(body.get("song")), model_override)
    rig = _cue_edit_rig()
    context = cue_edit.build_context(cl["name"], cues, index, cue_edit.clean_song(body.get("song")), rig)
    state = {"cue": None, "summary": "", "errors": [], "calls": []}
    tools = _cue_edit_tools(current, [g["name"] for g in rig["groups"]], state, source)
    started = time.monotonic()
    result = _run_chat_with_failover(
        [{"role": "user", "content": cue_edit.user_message(context, prompt, source)}], tools,
        purpose="cue_edit", model_override=model_override,
        max_iters=cue_edit.MAX_ROUNDS, system=cue_edit.SYSTEM_PROMPT, tool_choice="any",
        stop_when=lambda: state["cue"] is not None,
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    served_by = result.get("served_by") or AI_PROVIDER
    tool_calls = result.get("tool_calls", [])
    meta = {
        "provider": served_by,
        "model": result.get("served_model") or (_provider_config(served_by, "cue_edit")[0] if served_by else ""),
        "provider_meta": result.get("provider_meta"),
        "source": source,
        "rounds": sum(1 for m in result.get("messages", []) if m.get("role") == "assistant"),
        "elapsed_ms": elapsed_ms,
        "created": cue_edit.created_items(tool_calls),
        "tool_calls": [{"name": c.get("name"), "input": c.get("input")} for c in tool_calls],
    }
    log.info("cue_edit", cue_list=cl["id"], index=index, provider=served_by,
             rounds=meta["rounds"], elapsed_ms=elapsed_ms, proposed=state["cue"] is not None)
    if state["cue"] is None:
        why = result.get("error") or (state["errors"][-1] if state["errors"]
                                      else "The AI didn't propose a change.")
        return jsonify({"success": False, "error": why, **meta}), 502 if result.get("error") else 422
    return jsonify({
        "success": True,
        "index": index,
        "before": _serialize_cue(current),
        "cue": _serialize_cue(state["cue"]),
        "changes": cue_edit.diff_cues(current, state["cue"]),
        "summary": state["summary"],
        **meta,
    })


# ----------------------------------------------------------------------------
# OSC backend — adapter binding OSC router verbs to the in-process helpers
# above. Kept in app.py (rather than osc_backend.py) because it closes over
# Flask-app internals; osc_backend.py itself stays a pure, dependency-light
# module the tests can import without touching app.py's startup side effects.
# ----------------------------------------------------------------------------

def _resolve_osc_ref(ref, items):
    """Match an OSC address segment to a scene/chase ref: ID, name or slug.

    *items* is a list of {"id", "name"} dicts. Returns the ID to hand to the
    existing lookup helpers, or *ref* unchanged when nothing matches (so the
    helper reports "not found" in its usual way).
    """
    ref = str(ref)
    for item in items:
        if str(item.get("id")) == ref or (item.get("name") or "").lower() == ref.lower():
            return item.get("id")
    slug = osc_slug(ref)
    for item in items:
        if slug and osc_slug(item.get("name")) == slug:
            return item.get("id")
    return ref


_osc_bad_channels: set = set()   # (fixture id, channel) already logged as out of range


class _OscActions:
    def activate_scene(self, name):
        apply_existing_scene_live(_resolve_osc_ref(name, get_workspace_scenes()))

    def start_chase(self, name):
        _start_chase_by_ref(_resolve_osc_ref(name, get_workspace_chases()))

    def stop_chase(self, name):
        _stop_chase_by_ref(_resolve_osc_ref(name, get_workspace_chases()))

    def set_channel(self, fixture_id, channel, value):
        fixtures = {str(f["id"]): f for f in get_workspace_fixtures()}
        fixture = fixtures.get(str(fixture_id))
        if fixture is None:
            log.warning("osc_set_channel_unknown_fixture", fixture_id=fixture_id)
            return
        err = _fixture_offset_error(fixture, channel)
        if err:
            # A fader sends dozens of these a second: say so once per address.
            key = (fixture["id"], channel)
            if key not in _osc_bad_channels and len(_osc_bad_channels) < 256:
                _osc_bad_channels.add(key)
                log.warning("osc_set_channel_out_of_range", fixture_id=fixture_id, channel=channel, error=err)
            return
        set_channel_values([(_absolute_channel(fixture, channel), value)])

    def set_master(self, value):
        apply_brightness_live(value, target_groups=None)

    def blackout(self):
        _do_blackout(None)

    def cue_go(self, ref):
        cl = self._resolve_cue_list(ref)
        if cl and cl.get("cues"):
            _go_cue_list(cl)

    def cue_stop(self, ref):
        cl = self._resolve_cue_list(ref)
        if cl:
            _stop_cue_list(cl["id"])

    def stack_go(self, ref, cue=None):
        stack = _cue_stack_target_ref(ref)
        if stack is None:
            log.warning("osc_stack_not_found", ref=ref)
            return
        _state, err, _status = _cue_stack_go(stack["id"], "next", cue_ref=cue)
        if err:
            log.info("osc_stack_go_refused", error=err)

    def stack_back(self, ref):
        stack = _cue_stack_target_ref(ref)
        if stack is not None:
            _cue_stack_go(stack["id"], "back")

    def stack_release(self, ref):
        stack = _cue_stack_target_ref(ref)
        with _stack_move_lock:         # the check and the release are one move
            if stack is not None and _stack_rt["stack_id"] in (None, stack["id"]):
                _cue_stack_release()

    def cue_pause(self, ref):
        for cl_id in self._running_cue_list_ids(ref):
            _cue_list_transport(cl_id, "pause")

    def cue_resume(self, ref):
        for cl_id in self._running_cue_list_ids(ref):
            _cue_list_transport(cl_id, "resume")

    def _running_cue_list_ids(self, ref):
        """The named list, or with no name every list that's playing."""
        if ref is not None:
            _, cl = _find_cue_list(ref)
            return [cl["id"]] if cl else []
        with _active_cue_lists_lock:
            return list(_active_cue_lists)

    def cue_list_time(self, ref, seconds):
        _, cl = _find_cue_list(ref)
        if cl is None:
            cl = next((c for c in _load_cue_lists()["cue_lists"] if osc_slug(c["name"]) == ref), None)
        if cl is None or not cl.get("cues"):
            log.warning("osc_cue_list_not_found", ref=ref)
            return
        _cue_list_external_time(cl, seconds)

    def effect_start(self, ref):
        try:
            _fx_start(ref, None)
        except EffectError as e:
            log.warning("osc_effect_failed", ref=ref, error=str(e))

    def effect_stop(self, ref):
        _fx_stop(ref, fade_ms=None)

    def flash_press(self, group, level=None):
        name = _resolve_osc_ref(group, [{"id": g, "name": g} for g in _load_groups()])
        result = _flash_press({"group": name, "level": level}, owner=FLASH_OWNER_OSC, key=f"group:{name}")
        if not result["success"]:
            log.warning("osc_flash_failed", group=group, error=result.get("error"))

    def flash_release(self, group):
        name = _resolve_osc_ref(group, [{"id": g, "name": g} for g in _load_groups()])
        _flash_release(owner=FLASH_OWNER_OSC, key=f"group:{name}")

    def flash_release_all(self):
        _flash_release(everything=True)

    def effects_speed(self, value):
        if _fx_set_speed(value) is None:
            log.warning("osc_effects_speed_invalid", value=value)

    def _resolve_cue_list(self, ref):
        if ref is not None:
            _, cl = _find_cue_list(ref)
            return cl
        data = _load_cue_lists()
        cue_lists = data["cue_lists"]
        if len(cue_lists) == 1:
            return cue_lists[0]
        log.warning("osc_cue_ref_missing_and_ambiguous", cue_list_count=len(cue_lists))
        return None


# OSC runtime state, shared by init_runtime() and the /api/osc routes.
OSC_SETTINGS_FILE = data_path("osc.json")
_osc_config = OscConfig.from_env()
_osc_monitor = OscMonitor()
_osc_feedback = None    # OscFeedbackClient once the backend starts
_osc_server = None      # the bound UDP server, or None


def _make_osc_udp_client(host, port):
    from pythonosc.udp_client import SimpleUDPClient
    return SimpleUDPClient(host, port)


def _osc_available() -> bool:
    try:
        import pythonosc  # noqa: F401
        return True
    except ImportError:
        return False


def _validate_osc_settings(data, default_port=9000):
    """Check a feedback settings body. Returns (settings, error)."""
    mode = (data.get("mode") or "").strip()
    if mode not in FEEDBACK_MODES:
        return None, f"mode must be one of: {', '.join(FEEDBACK_MODES)}"
    host = (data.get("host") or "").strip()
    try:
        port = int(data.get("port", default_port))
    except (TypeError, ValueError):
        return None, "port must be a number"
    if not 1 <= port <= 65535:
        return None, "port must be between 1 and 65535"
    if mode == "fixed":
        if not host:
            return None, "a fixed address needs a host"
        if not re.fullmatch(r"[A-Za-z0-9.\-:]{1,253}", host):
            return None, "host must be an IP address or hostname"
    return {"mode": mode, "host": host, "port": port}, None


def _load_osc_settings(config: OscConfig) -> dict:
    """Saved feedback settings, else defaults from the environment.

    Without a saved file, feedback replies to the sender on OSC_OUT_PORT,
    unless OSC_OUT_HOST is set, in which case it goes there.
    """
    default = {
        "mode": "fixed" if config.out_host_set else "sender",
        "host": config.out_host if config.out_host_set else "",
        "port": config.out_port,
    }
    try:
        saved = json.loads(OSC_SETTINGS_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return default
    settings, err = _validate_osc_settings(saved if isinstance(saved, dict) else {}, config.out_port)
    return settings if settings else default


def _osc_on_message(source, address, args, result):
    if _osc_feedback is not None:
        _osc_feedback.note_sender(source)
    _osc_monitor.note_received(source, address, args, result)
    _osc_connection.received(**connections.osc_received(source, address, args, result))
    EXTENSIONS.builtin.fire_trigger("osc_message", **connections.osc_values(address, args, source))


def _osc_on_sent(dest, address, value, error):
    _osc_connection.sent(**connections.osc_sent(dest, address, value, error))


def _osc_connection_status() -> tuple:
    return connections.osc_status(_osc_available(), _osc_config.enabled, _osc_server is not None,
                                  _osc_config.listen_port, _osc_monitor.received)


def _osc_status() -> dict:
    settings = _load_osc_settings(_osc_config)
    fb = _osc_feedback
    return {
        "available": _osc_available(),
        "enabled": _osc_config.enabled,
        "listening": _osc_server is not None,
        "listen_port": _osc_config.listen_port,
        "addresses": _local_ipv4_addresses(),
        "feedback": {
            **settings,
            "last_sender": fb.last_sender if fb else None,
            "destination": (":".join(map(str, fb.destination())) if fb and fb.destination() else None),
        },
        "received": _osc_monitor.received,
        "sent": _osc_monitor.sent,
        "last_sent_to": _osc_monitor.last_sent_to,
        "recent": _osc_monitor.recent(),
    }


# (time.monotonic() of the read, addresses): the Settings tab polls /api/osc
# every 3 s, and each read runs `hostname -I`.
_LOCAL_IPV4_TTL_S = 30.0
_local_ipv4_cache: dict = {"at": None, "addrs": []}


def _local_ipv4_addresses() -> list:
    """Non-loopback IPv4 addresses of this machine, best effort, read at
    most once every _LOCAL_IPV4_TTL_S seconds."""
    now = time.monotonic()
    at = _local_ipv4_cache["at"]
    if at is None or not 0 <= now - at < _LOCAL_IPV4_TTL_S:
        _local_ipv4_cache["addrs"] = _read_local_ipv4_addresses()
        _local_ipv4_cache["at"] = now
    return list(_local_ipv4_cache["addrs"])


def _read_local_ipv4_addresses() -> list:
    """Non-loopback IPv4 addresses of this machine, best effort."""
    addrs = []
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2).stdout
        addrs = [a for a in out.split() if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", a)]
    except (OSError, subprocess.SubprocessError):
        pass
    if not addrs:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.0.2.1", 9))  # TEST-NET; nothing is sent
                addrs = [s.getsockname()[0]]
        except OSError:
            pass
    return [a for a in addrs if not a.startswith("127.")]


def _osc_address_book() -> dict:
    """The addresses a layout can use for this workspace's scenes and chases."""
    def entries(items, kind):
        return [{"id": i["id"], "name": i["name"],
                 "address": f"/{kind}/{i['id']}",
                 "alias": f"/{kind}/{osc_slug(i['name'])}" if osc_slug(i["name"]) else None}
                for i in items]
    return {"scenes": entries(get_workspace_scenes(), "scene"),
            "chases": entries(get_workspace_chases(), "chase")}


@app.route("/api/osc", methods=["GET"])
def osc_status():
    """OSC listener state, feedback settings and recent inbound messages."""
    return jsonify(_osc_status())


@app.route("/api/osc/addresses", methods=["GET"])
def osc_addresses():
    """OSC addresses for this workspace's scenes and chases."""
    try:
        return jsonify(_osc_address_book())
    except Exception as e:
        return jsonify({"scenes": [], "chases": [], "error": str(e)}), 500


@app.route("/api/osc/settings", methods=["POST"])
def osc_settings():
    """Set where feedback goes: {"mode": "sender"|"fixed"|"off", "host", "port"}."""
    settings, err = _validate_osc_settings(request.get_json(silent=True) or {}, _osc_config.out_port)
    if err:
        return jsonify({"success": False, "error": err}), 400
    OSC_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(OSC_SETTINGS_FILE, json.dumps(settings, indent=2))
    if _osc_feedback is not None:
        _osc_feedback.configure(settings["mode"], settings["host"], settings["port"])
    return jsonify({"success": True, **_osc_status()})


@app.route("/api/osc/test", methods=["POST"])
def osc_test():
    """Send /state/test 1 to the current feedback destination."""
    if _osc_feedback is None:
        return jsonify({"success": False, "error": "The OSC backend is not running"}), 503
    dest = _osc_feedback.destination()
    if dest is None:
        why = ("Feedback is off." if _osc_feedback.mode == "off"
               else "No device has sent a message yet, so there is no one to reply to.")
        return jsonify({"success": False, "error": why}), 409
    try:
        _osc_feedback.send_message("/state/test", 1)
    except OSError as e:
        return jsonify({"success": False, "error": str(e)}), 502
    return jsonify({"success": True, "sent_to": f"{dest[0]}:{dest[1]}"})


# ---------------------------------------------------------------------------
# Extensions (docs/EXTENSIONS.md)
# ---------------------------------------------------------------------------
# Installed packages with a `lightspi.extensions` entry point add routes under
# /api/ext/<name>, UI tabs, settings, flags and background services. Loaded
# here, after every core route exists and before the first request; services
# start at the end of init_runtime(). A broken extension is recorded as failed
# and never stops the core. With none installed this adds two routes and
# nothing else.
EXTENSIONS_DATA_DIR = Path(os.getenv("LIGHTS_EXTENSIONS_DATA_DIR",
                                     str(data_path("extensions"))))


def _extension_paths() -> dict:
    """ctx.paths: read at call time, since tests and the host layer move them."""
    return {"data_root": data_dir(), "snapshot_dir": SNAPSHOT_DIR, "audio_dir": CUE_AUDIO_DIR,
            "chat_db": CHAT_DB_PATH, "user_fixtures_dir": fixture_definitions.USER_FIXTURE_DIR}


def _run_blocking(fn, *args, **kwargs):
    """Run a blocking call off the hub (eventlet's thread pool) and wait.
    Called off the hub already (the QLC+ loop, a native thread), it just
    runs: waiting on the pool from there would switch threads."""
    if _eventlet_active() and not _must_defer_to_hub():
        import eventlet.tpool
        return eventlet.tpool.execute(fn, *args, **kwargs)
    return fn(*args, **kwargs)


def _call_all_timed(fns: list, timeout: float) -> list:
    """Core.call_all (the extensions' pre-show checks): every one of *fns*
    at once, waiting *timeout* seconds in all. One ("ok", value),
    ("error", exception) or ("timeout", None) per fn, in order. On the hub
    each runs in its own greenlet, and one that hasn't answered is killed;
    elsewhere (tests, a dev server) in threads, left to finish."""
    deadline = time.monotonic() + timeout
    if _eventlet_active() and not _must_defer_to_hub():
        import eventlet
        from extensions import _must_propagate

        def caught(fn):
            # An extension's own failure, an eventlet.Timeout it started
            # included, stays in its greenlet as ("error", e): gt.wait() then
            # raises only what is aimed at the caller (our timer, or this
            # request being killed).
            try:
                return ("ok", fn())
            except BaseException as e:
                if _must_propagate(e):
                    raise
                return ("error", e)

        threads = [eventlet.spawn(caught, fn) for fn in fns]
        out = []
        try:
            for gt in threads:
                timer = eventlet.Timeout(max(0.001, deadline - time.monotonic()))
                try:
                    out.append(gt.wait())
                except eventlet.Timeout as t:
                    if t is not timer:
                        raise
                    gt.kill()
                    out.append(("timeout", None))
                finally:
                    timer.cancel()
        except BaseException:
            for gt in threads:      # the caller is going away: so do its checks
                gt.kill()
            raise
        return out
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(fns)), thread_name_prefix="ext-preshow")
    futures = [pool.submit(fn) for fn in fns]
    pool.shutdown(wait=False)
    done, _pending = concurrent.futures.wait(futures, timeout=max(0.0, deadline - time.monotonic()))
    out = []
    for f in futures:
        if f not in done:
            out.append(("timeout", None))
        elif f.exception() is not None:
            out.append(("error", f.exception()))
        else:
            out.append(("ok", f.result()))
    return out


EXTENSIONS = extensions.load_all(
    app,
    extensions.Core(data_dir=EXTENSIONS_DATA_DIR, call_core=functools.partial(_call_self, with_status=True),
                    call_on_hub=_call_on_hub, run_blocking=_run_blocking, log=log, events=EVENT_BUS,
                    ai_messages=_ai_messages, paths=lambda: _extension_paths(),
                    snapshot=lambda name, note, keep: _extension_snapshot(name, note, keep),
                    clock_status=lambda: _clock_check(), socket_on=socketio.on_event,
                    call_all=_call_all_timed),
    os.environ,
)


def _add_builtin_connections(ctx) -> tuple:
    """MIDI and OSC on the Connections page, declared as an extension
    declares its own. Returns their handles."""
    midi = ctx.add_connection("midi", "MIDI", status=_midi_connection_status)
    midi_params = [{"id": "number", "label": "Number", "type": "number"},
                   {"id": "channel", "label": "Channel (1-16)", "type": "number"},
                   {"id": "value", "label": "Value (0-127)", "type": "number"},
                   {"id": "port", "label": "Controller"}]
    ctx.add_trigger("midi_note", "MIDI button or pad", connection="midi",
                    params=[*midi_params, {"id": "pressed", "label": "Pressed", "type": "bool"}])
    ctx.add_trigger("midi_control", "MIDI fader or knob", connection="midi", params=midi_params)
    osc = ctx.add_connection("osc", "OSC", status=_osc_connection_status)
    ctx.add_trigger("osc_message", "OSC message", connection="osc",
                    params=[{"id": "address", "label": "Address"},
                            {"id": "value", "label": "Number", "type": "number"},
                            {"id": "text", "label": "Text"},
                            {"id": "from", "label": "Sender"}])
    return midi, osc


_midi_connection, _osc_connection = _add_builtin_connections(EXTENSIONS.builtin)


@app.route("/api/connections", methods=["GET"])
def list_connections():
    """The Connections page: each connection's state and last messages each
    way, the triggers with when they last fired, and the actions."""
    return jsonify(EXTENSIONS.connections_view())


@app.route("/api/connections/<connection_id>/pair", methods=["POST"])
def pair_connection(connection_id):
    """Run a connection's pairing (a bridge's link button, say) and wait."""
    status, answer = EXTENSIONS.pair_connection(connection_id)
    return jsonify(answer), status


@app.route("/api/extensions", methods=["GET"])
def list_extensions():
    """The extension manifest: installed extensions, their panels and flags."""
    return jsonify(EXTENSIONS.manifest())


@app.route("/api/extensions/<name>/settings", methods=["GET", "PUT"])
def extension_settings(name):
    """An extension's declared settings and their values; PUT saves some."""
    if request.method == "GET":
        found = EXTENSIONS.settings(name)
        if found is None:
            return jsonify({"success": False, "error": f"No loaded extension named {name}"}), 404
        schema, values = found
        return jsonify({"success": True, "settings": [s.to_json() for s in schema], "values": values,
                        "secrets_set": EXTENSIONS.secrets_set(name)})
    try:
        result = EXTENSIONS.update_settings(name, request.get_json(silent=True))
    except OSError as e:
        return jsonify({"success": False, "error": f"Could not save the settings: {e}"}), 500
    if result is None:
        return jsonify({"success": False, "error": f"No loaded extension named {name}"}), 404
    values, errors = result
    if errors:
        return jsonify({"success": False, "error": "; ".join(errors), "values": values}), 400
    return jsonify({"success": True, "values": values, "secrets_set": EXTENSIONS.secrets_set(name)})


_runtime_initialized = False


def init_runtime() -> None:
    """One-time startup side effects: QLC+ loop, boot-restore, audio subscribe.

    Runs exactly once per process. In production this is called from
    gunicorn's `post_fork` hook (control-server/gunicorn.conf.py) — after
    eventlet's monkey-patching has happened, so _eventlet_active() reports
    correctly and the QLC+ loop thread/bridge take the eventlet-safe path
    (see #47). In local dev it's called from the __main__ block below.
    """
    global _runtime_initialized, _osc_feedback, _osc_server
    if _runtime_initialized:
        return
    _runtime_initialized = True

    # Workspace files that lost their DOCTYPE, before a desktop host starts QLC+.
    try:
        _add_missing_workspace_doctypes()
    except Exception as e:      # noqa: BLE001 - never stop startup for it
        print(f"workspace DOCTYPE check skipped: {type(e).__name__}: {e}")
    # Mark the workspace so the grand master dims every fixture evenly.
    _mark_even_master_at_startup()
    _refresh_qlc_universe_limit()

    # Index the fixture library in the background (the scan runs in the
    # thread pool): lookups that come first wait for it there, off the hub.
    threading.Thread(target=_warm_fixture_index, daemon=True, name="fixture-index").start()

    # Ready the pages now rather than on the first visitor's request.
    try:
        _warm_pages()
    except Exception as e:      # noqa: BLE001 - the first request does it instead
        print(f"Warning: couldn't prepare the pages at startup: {e}")

    # A host that runs QLC+ itself starts it now (after the marks above), and
    # stops it on the way out.
    if not MOCK_DMX:
        HOST.start(spawn=lambda loop: threading.Thread(target=loop, daemon=True, name="qlc-supervisor").start())
        atexit.register(HOST.stop)

    # In preview, a QLC+ we didn't start has the patched workspace loaded:
    # have the commands that unpatch it ready for the first connection.
    preview_unpatches = OUTPUT_PREVIEW and not MOCK_DMX and not HOST.opens_preview_copy
    if preview_unpatches:
        _preview_refresh_unpatch()
        _preview_mark_unpatched()
    elif not OUTPUT_PREVIEW and not MOCK_DMX:
        _repatch_after_preview()

    # Start the dedicated QLC+ WebSocket loop in a background thread.
    # All QLC+ comms go through this one persistent connection.
    _start_qlc_loop()
    if not MOCK_DMX:
        try:
            _qlc_run(_ensure_qlc_ws(), timeout=5)
        except Exception as e:
            print(f"Warning: initial QLC+ connect failed (will retry on demand): {e}")
    if preview_unpatches:
        threading.Thread(target=_preview_keeper_loop, daemon=True, name="preview-output").start()

    # Where the show was before a restart (show_state.py). Read before the
    # boot restore below, which skips putting the look back after a blackout.
    if SHOW_STATE_ENABLED:
        try:
            _show_resume_init()
        except Exception as e:
            print(f"show-resume: couldn't read the saved show state: {e}")
        threading.Thread(target=_show_state_saver_loop, daemon=True, name="show-state").start()
    if QLC_WATCHDOG_ENABLED and HOST.can("qlc_restart") and not MOCK_DMX:
        threading.Thread(target=_qlc_watchdog_loop, daemon=True, name="qlc-watchdog").start()

    # Song lengths for the cue stacks' timeline cues, read before Show mode asks.
    threading.Thread(target=_warm_waveform_durations, daemon=True, name="waveform-warm").start()

    # Boot-time look restore + rolling last-look snapshot (see the
    # boot-restore block near set_channel_values for the rules).
    if BOOT_RESTORE_ENABLED and HOST.is_local:
        threading.Thread(target=_boot_restore_last_look, daemon=True,
                         name="boot-restore").start()
        threading.Thread(target=_last_look_saver_loop, daemon=True,
                         name="last-look-saver").start()

    # Periodic background RF survey (see _rf_history_loop). Needs the
    # machine's wlan0 radio. RF_HISTORY_INTERVAL_S=0 turns it off.
    # Server pauses and QLC+ round trips for Diagnostics (see _response_time_loop).
    threading.Thread(target=_response_time_loop, daemon=True, name="response-times").start()
    # The diagnostics summary's gatherer (see _diag_summary_loop): a green
    # timer that does its work in the thread pool.
    if DIAG_SUMMARY_ENABLED:
        threading.Thread(target=_diag_summary_loop, daemon=True, name="diag-summary").start()

    if HOST.can("rf_scan") and RF_HISTORY_INTERVAL_S > 0:
        threading.Thread(target=_rf_history_loop, daemon=True,
                         name="rf-history").start()

    # Wire audio SocketIO subscriber so BPM/onset events stream to the browser.
    # Capture starts on /api/audio/enable, or below when it was on before.
    # Capture runs on a real OS thread and hands each event to the hub (see
    # AudioEngine's docstring) — never a green thread under eventlet.
    _audio_engine.use_threading(_native_threading_module())
    _audio_engine.set_dispatch(lambda cb, event: _call_on_hub(cb, event))
    _audio_engine.set_on_capture_lost(lambda: _call_on_hub(_audio_capture_lost))
    _audio_engine.subscribe(_audio_socketio_subscriber)
    if _audio_engine.available:
        print("✓ Audio engine ready (numpy + sounddevice found)")
    else:
        print("⚠ Audio engine unavailable — numpy/sounddevice not installed")
    # Mic settings from before the restart (see _restore_audio_settings).
    try:
        print(f"  Audio: saved mic settings restored (mic {_restore_audio_settings()})")
    except Exception as e:
        print(f"⚠ Audio: could not restore saved mic settings: {e}")

    # What sets the tempo, and the port MIDI clock comes from.
    try:
        _tempo_restore()
    except Exception as e:
        log.warning("tempo_settings_failed", error=f"{type(e).__name__}: {e}")

    # Start the MIDI listener thread — device auto-discovery + reconnect on
    # hot-plug. No-op (never opens a port) when python-rtmidi isn't installed.
    _midi_listener.start()
    if _midi_listener.available:
        print("✓ MIDI engine ready (python-rtmidi found)")
    else:
        print("⚠ MIDI engine unavailable — python-rtmidi not installed")

    # OSC backend — inbound UDP listener + outbound /state/* feedback.
    # Fails soft: a busy port or missing python-osc logs a warning, never
    # blocks boot (the QLC+ single-writer path never depends on this).
    if _osc_config.enabled:
        try:
            settings = _load_osc_settings(_osc_config)
            _osc_feedback = OscFeedbackClient(
                _make_osc_udp_client, settings["mode"], settings["host"], settings["port"],
                monitor=_osc_monitor, on_sent=_osc_on_sent,
            )
            _osc_server = start_listener(_osc_config, _OscActions(), on_message=_osc_on_message)
            _osc_emitter = OscStateEmitter(_osc_feedback)
            threading.Thread(
                target=drain_event_bus, args=(EVENT_BUS, _osc_emitter),
                daemon=True, name="osc-state-emitter",
            ).start()
        except Exception as e:
            log.warning("osc_backend_start_failed", error=str(e))

    # Extension services start last, once the QLC+ link, the look and the
    # show state are back, so no extension can delay them (docs/EXTENSIONS.md).
    try:
        EXTENSIONS.start_services(
            spawn=lambda fn, name: threading.Thread(target=fn, daemon=True, name=name).start(),
            spawn_native=lambda fn, name: _native_threading_module().Thread(
                target=fn, daemon=True, name=name).start(),
        )
    except Exception as e:
        log.error("extension_services_failed", error=str(e))


if __name__ == "__main__":
    init_runtime()

    # Run server with SocketIO's built-in dev server (debug=False to avoid
    # stat reloader doubling connections). This path is local-dev only —
    # production runs via `gunicorn -k eventlet -w 1 -c gunicorn.conf.py
    # app:app` (see #47), which calls init_runtime() from post_fork instead.
    #
    # Silence Werkzeug's own "development server" warning (still visible on
    # service start otherwise). The flask-socketio "appears to be used in a
    # production deployment" line lands one level higher (a plain print() in
    # the library) and is harder to filter — left in place as the visible
    # marker that we're on the dev server.
    class _SilenceDevServerWarning(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            return "development server" not in record.getMessage().lower()

    logging.getLogger("werkzeug").addFilter(_SilenceDevServerWarning())

    port = int(os.getenv("CONTROL_PORT", "5000"))
    socketio.run(app, host="0.0.0.0", port=port, debug=False, allow_unsafe_werkzeug=True)
