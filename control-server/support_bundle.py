"""The support bundle: a zip to attach to a bug report.

This module is the list of what goes in. Each part is built from named fields
of what the server already knows, so something new in a report stays out until
it is named here; free text goes through ``redact.py``. No setting from the
environment or a ``.env`` file is ever copied in.

Pure: app.py gathers (off the eventlet hub), this module shapes and packs.
"""
import io
import json
import time
import xml.etree.ElementTree as ET
import zipfile

import output_patch

# The project's own services, most useful first: later ones are what a full
# bundle or a slow machine leaves out.
LOG_SOURCES = ("lighting-control", "qlcplus-web", "lighting-mcp", "dmx-monitor")
LOG_LINES = 2000
LOG_MAX_BYTES = 512 * 1024      # per service, the newest
LINE_MAX = 4000
MAX_BYTES = 24 * 1024 * 1024    # everything in the zip, before compression
SNAPSHOT_MAX_BYTES = 12 * 1024 * 1024
CHAT_CONVERSATIONS = 20         # the most recently used
CHAT_MESSAGES = 200             # the newest of each
CHAT_TEXT_MAX = 4000
CHAT_MAX_BYTES = 1024 * 1024
TIME_BUDGET_S = 60.0            # a part not started by then is left out

README = "README.txt"
FIXTURE_FIELDS = ("id", "name", "manufacturer", "model", "mode", "universe", "address", "channels")
OUTPUT_PARAMETERS = tuple(sorted({p for names in output_patch.PLUGIN_PARAMETERS.values() for p in names}))
CHECK_FIELDS = ("id", "label", "status", "detail")
FINDING_FIELDS = ("severity", "area", "item", "message")
EXTENSION_FIELDS = ("name", "package", "version", "status", "error", "load_ms")

PRIVACY = """What was struck out: passwords, tokens, API keys, PINs, cookies, private keys,
e-mail addresses and anything shaped like them show as [redacted]. No setting
from the server's environment or .env files is included. A show snapshot is the
show's own files and has to stay loadable: only the server's own passwords and
keys are struck from it, and one that is short, a number or a single word is
left, since it can't be told from show data.

What is still in it: names you gave things (fixtures, scenes, timelines, the
workspace), and network names and addresses, which can appear in the logs and
the checks. The redaction is automatic: look through the files before you post
this somewhere public."""


def file_name(created: float) -> str:
    return time.strftime("lights-support-%Y%m%d-%H%M%S.zip", time.localtime(created))


def _pick(source, fields) -> dict:
    return {k: source[k] for k in fields if k in source} if isinstance(source, dict) else {}


class Bundle:
    """The zip being put together: what's in it, and what was left out and why."""

    def __init__(self, max_bytes: int = MAX_BYTES):
        self.max_bytes = max_bytes
        self.size = 0
        self.files: list = []       # (name, description, bytes)
        self.omitted: list = []     # (what, why)

    def add(self, name: str, description: str, content) -> bool:
        data = content.encode("utf-8", "replace") if isinstance(content, str) else content
        if self.size + len(data) > self.max_bytes:
            self.omit(description, "it would take the bundle over its size limit")
            return False
        self.size += len(data)
        self.files.append((name, description, data))
        return True

    def add_json(self, name: str, description: str, value) -> bool:
        return self.add(name, description, json.dumps(value, indent=2, ensure_ascii=False, default=str) + "\n")

    def omit(self, what: str, why: str) -> None:
        self.omitted.append((what, why))

    def readme(self, created: float) -> str:
        lines = ["Support bundle", "Made " + time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(created)).strip(), "",
                 "In this zip:"]
        lines += [f"  {name}: {description}" for name, description, _ in self.files] or ["  (nothing)"]
        lines += ["", "Left out:"]
        lines += [f"  {what}: {why}" for what, why in self.omitted] or ["  (nothing)"]
        return "\n".join([*lines, "", PRIVACY, ""])

    def build(self, created: float) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr(README, self.readme(created))
            for name, _description, data in self.files:
                zf.writestr(name, data)
        return buf.getvalue()


def log_text(raw: str, redactor) -> str:
    """The newest LOG_MAX_BYTES of a log, redacted, long lines cut. A line cut
    by the byte limit is dropped whole, and lines are cut only after redacting:
    half a secret wouldn't be recognised."""
    data = (raw or "").encode("utf-8", "replace")
    if len(data) > LOG_MAX_BYTES:
        data = data[-LOG_MAX_BYTES:]
        data = data[data.find(b"\n") + 1:] if b"\n" in data else b""
    lines = redactor.log(data.decode("utf-8", "replace").rstrip("\n")).split("\n")
    return "\n".join(line if len(line) <= LINE_MAX else line[:LINE_MAX] + " [cut]" for line in lines) + "\n"


def preshow_part(report: dict) -> dict:
    """A pre-show check's answer (app._preshow_result), by named field."""
    integrity = report.get("integrity") or {}
    return {
        **_pick(report, ("ready", "summary", "checked_at")),
        "checks": [_pick(c, CHECK_FIELDS) for c in report.get("checks") or []],
        "fixture_walk": [_pick(f, ("id", "name", "stage_label", "walk")) for f in report.get("fixtures") or []],
        "show_data": {**_pick(integrity, ("status", "summary")),
                      "findings": [_pick(f, FINDING_FIELDS) for f in integrity.get("findings") or []]},
        "system": {key: _pick(value, ("status", "detail"))
                   for key, value in (report.get("system") or {}).items() if value},
    }


def fixtures_part(fixtures: list | None, universes: list, *, workspace: str, output_mode: str) -> dict:
    """The rig: fixtures as patched, and where each universe goes."""
    return {
        "workspace": workspace,
        "output_mode": output_mode,
        "fixtures": None if fixtures is None else [_pick(f, FIXTURE_FIELDS) for f in fixtures],
        "universes": [{**_pick(u, ("universe", "name")),
                       "outputs": [{**_pick(o, ("plugin", "line", "name")),
                                    "parameters": _pick(o.get("parameters"), OUTPUT_PARAMETERS)}
                                   for o in u.get("outputs") or []]}
                      for u in universes],
    }


def extensions_part(records: list) -> list:
    return [_pick(r, EXTENSION_FIELDS) for r in records]


def _block_text(block) -> str:
    """One block of a stored chat message as text. Pictures and other
    attachments are named, never included."""
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return ""
    kind = block.get("type")
    if kind == "text":
        return str(block.get("text") or "")
    if kind == "tool_use":
        return f"[tool call: {block.get('name')}] {json.dumps(block.get('input'), ensure_ascii=False, default=str)}"
    if kind == "tool_result":
        content = block.get("content")
        inner = "\n".join(_block_text(b) for b in content) if isinstance(content, list) else str(content or "")
        return f"[tool result] {inner}"
    return f"[{kind or 'attachment'} not included]"


def chat_part(conversations, redactor, *, total: int) -> dict:
    """*conversations*: (row from chat_store, its messages) pairs, newest
    first, read one at a time. *total*: how many there are in all."""
    out, size = [], 0
    for row, messages in conversations:
        kept = []
        for message in messages[-CHAT_MESSAGES:]:
            content = message.get("content")
            text = "\n".join(_block_text(b) for b in content) if isinstance(content, list) else _block_text(content)
            text = redactor.text(text)
            if len(text) > CHAT_TEXT_MAX:
                text = text[:CHAT_TEXT_MAX] + " [cut]"
            kept.append({"role": message.get("role"), "text": text})
        entry = {"title": redactor.text(row.get("title") or ""), **_pick(row, ("started_at", "updated_at")),
                 "messages": kept}
        size += len(json.dumps(entry, ensure_ascii=False).encode("utf-8", "replace"))
        if size > CHAT_MAX_BYTES:
            break
        out.append(entry)
    return {"conversations_in_all": total, "included": len(out), "conversations": out}


def _json_shape(value):
    """Everything but what the strings say: keys, order, numbers."""
    if isinstance(value, dict):
        return [(k, _json_shape(v)) for k, v in value.items()]
    if isinstance(value, list):
        return [_json_shape(v) for v in value]
    return "" if isinstance(value, str) else value


def _xml_shape(element):
    return (element.tag, sorted(element.attrib), [_xml_shape(child) for child in element])


def _still_loads(name: str, before: bytes, after: bytes) -> bool:
    """Is *after* the same file as *before* with only words changed? False too
    for a kind of file there is no way to check."""
    if name.endswith(".json"):
        parse, shape = json.loads, _json_shape
    elif name.endswith((".qxw", ".qxf")):
        parse, shape = ET.fromstring, _xml_shape
    else:
        return False
    try:
        return shape(parse(before)) == shape(parse(after))
    except (ValueError, ET.ParseError, LookupError, RecursionError):
        return False


def redact_files(files: dict, redactor) -> tuple:
    """A show snapshot's members with the server's secrets struck out, as far as
    Redactor.show() goes: (files, None), or (None, name) for the first member
    that couldn't be struck without damaging it."""
    out = {}
    for name, data in files.items():
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:      # an image
            out[name] = data
            continue
        struck = redactor.show(text)
        out[name] = data if struck == text else struck.encode("utf-8")
        if struck != text and not _still_loads(name, data, out[name]):
            return None, name
    return out, None
