"""Which tools the in-app Chat agent can use (#201).

The Chat agent draws on the same tool catalog as the MCP server. The tool
code itself lives in ``mcp_tools.py``, generated from
``mcp-server/server.py`` (run ``python control-server/chat_tools.py`` after
changing an MCP tool), so a tool behaves the same from Claude Desktop and
from the Chat tab. This module is the pure half: every catalog tool's
settings section and whether it is safe for operators, the presets, the
saved-setting shape, the filter, and turning a tool function's signature
into the JSON schema the LLM sees. No Flask, no disk.

Every MCP tool must be listed in ``TOOLS`` below; a test fails when one is
missing, so a new MCP tool can't silently skip the Chat settings.
"""
from __future__ import annotations

import ast
import inspect
import json
import re
import sys
import types
import typing
from pathlib import Path

# Settings sections, in display order. They follow the MCP catalog's own
# sections, folded into what an operator thinks in.
SECTIONS = [
    ("discovery", "Discovery"),
    ("looks", "Looks and scenes"),
    ("groups", "Groups"),
    ("chases", "Chases"),
    ("cue_lists", "Cue lists"),
    ("cue_stacks", "Cue stacks"),
    ("effects", "Effects"),
    ("palettes", "Palettes"),
    ("audio", "Audio"),
    ("show", "Show and pre-show"),
    ("diagnostics", "Diagnostics"),
    ("admin", "Admin and raw DMX"),
]
SECTION_KEYS = [key for key, _ in SECTIONS]

# Every MCP tool: (section, safe for operators). "Safe for operators" is the
# Operator preset: run scenes, cues, effects and palettes, read anything;
# no deleting, no restructuring, no workspace switching, no raw DMX.
TOOLS: dict[str, tuple[str, bool]] = {
    # Discovery
    "get_status": ("discovery", True),
    "list_fixtures": ("discovery", True),
    "get_fixture_channels": ("discovery", True),
    "list_groups": ("discovery", True),
    "list_scenes": ("discovery", True),
    "list_templates": ("discovery", True),
    "get_channel_values": ("discovery", True),
    # Looks and scenes
    "activate_scene": ("looks", True),
    "apply_template": ("looks", True),
    "adjust_brightness": ("looks", True),
    "adjust_color": ("looks", True),
    "color_temperature": ("looks", True),
    "palette": ("looks", True),
    "fade": ("looks", True),
    "strobe": ("looks", True),
    "flash": ("looks", True),
    "release_flash": ("looks", True),
    "list_flashes": ("looks", True),
    "blackout": ("looks", True),
    "generate_scene": ("looks", True),
    "snapshot_scene": ("looks", True),
    "describe_scene": ("looks", True),
    "save_scene": ("looks", False),
    "update_scene": ("looks", False),
    "rename_scene": ("looks", False),
    "duplicate_scene": ("looks", False),
    "delete_scene": ("looks", False),
    # Groups
    "create_group": ("groups", False),
    "update_group": ("groups", False),
    "add_fixtures_to_group": ("groups", False),
    "remove_fixtures_from_group": ("groups", False),
    "delete_group": ("groups", False),
    # Chases
    "list_chases": ("chases", True),
    "describe_chase": ("chases", True),
    "start_chase": ("chases", True),
    "stop_chase": ("chases", True),
    "create_chase": ("chases", False),
    "delete_chase": ("chases", False),
    # Cue lists
    "list_cue_lists": ("cue_lists", True),
    "describe_cue_list": ("cue_lists", True),
    "get_active_cue_lists": ("cue_lists", True),
    "go_cue_list": ("cue_lists", True),
    "pause_cue_list": ("cue_lists", True),
    "resume_cue_list": ("cue_lists", True),
    "seek_cue_list": ("cue_lists", True),
    "stop_cue_list": ("cue_lists", True),
    "create_cue_list": ("cue_lists", False),
    "update_cue_list": ("cue_lists", False),
    "suggest_cue_edit": ("cue_lists", False),
    "delete_cue_list": ("cue_lists", False),
    "attach_cue_list_audio": ("cue_lists", False),
    "detach_cue_list_audio": ("cue_lists", False),
    "list_songs": ("cue_lists", True),
    "use_stored_song": ("cue_lists", False),
    "delete_unused_songs": ("cue_lists", False),
    # Cue stacks
    "list_cue_stacks": ("cue_stacks", True),
    "describe_cue_stack": ("cue_stacks", True),
    "cue_stack_go": ("cue_stacks", True),
    "cue_stack_back": ("cue_stacks", True),
    "cue_stack_release": ("cue_stacks", True),
    "create_cue_stack": ("cue_stacks", False),
    "update_cue_stack": ("cue_stacks", False),
    "record_cue": ("cue_stacks", False),
    "delete_cue_stack": ("cue_stacks", False),
    # Effects
    "list_effects": ("effects", True),
    "describe_effect": ("effects", True),
    "start_effect": ("effects", True),
    "stop_effect": ("effects", True),
    "tap_tempo": ("effects", True),
    "set_effect_speed": ("effects", True),
    "reshuffle_effect": ("effects", True),
    "create_effect": ("effects", False),
    "update_effect": ("effects", False),
    "delete_effect": ("effects", False),
    # Palettes
    "list_palettes": ("palettes", True),
    "apply_palette": ("palettes", True),
    "create_palette": ("palettes", False),
    "create_palettes": ("palettes", False),
    "update_palette": ("palettes", False),
    "delete_palette": ("palettes", False),
    # Audio
    "get_audio_state": ("audio", True),
    "enable_audio_react": ("audio", True),
    "disable_audio_react": ("audio", True),
    "set_audio_sensitivity": ("audio", True),
    # Show and pre-show
    "preshow_check": ("show", True),
    "identify_fixture": ("show", True),
    "record_fixture_walk": ("show", True),
    "resume_show": ("show", True),
    "list_show_snapshots": ("show", True),
    "save_show_snapshot": ("show", True),
    "restore_show_snapshot": ("show", False),
    # Diagnostics
    "get_system_info": ("diagnostics", True),
    "rf_scan": ("diagnostics", True),
    "get_logs": ("diagnostics", True),
    "test_dmx": ("diagnostics", False),       # sweeps R→G→B over the look
    # Admin and raw DMX
    "list_workspaces": ("admin", True),
    "get_current_workspace": ("admin", True),
    "load_workspace": ("admin", False),
    "create_workspace": ("admin", False),
    "delete_workspace": ("admin", False),
    "set_channel": ("admin", False),
    "batch_action": ("admin", False),
}

# Off whenever LIGHTS_PASSWORD is set, whatever the setting says. The Chat
# agent calls the API with the password's own bearer token (#171), so with a
# password guarding the rig it doesn't get the tools that reach past the
# show: raw DMX writes, swapping or deleting the workspace, replacing the
# whole show from a snapshot, and reading the service journals.
PASSWORD_BLOCKED = frozenset({
    "set_channel", "batch_action",
    "load_workspace", "delete_workspace",
    "restore_show_snapshot",
    "get_logs",
})

# Names older Chat versions used. Saved conversations call them, so they
# keep working, mapped onto the catalog tool they became.
ALIASES = {
    "update_scene_from_rig": "update_scene",
    "save_palette": "create_palette",
}

PRESETS = {
    "operator": "Operator",
    "builder": "Show builder",
    "custom": "Custom",
}
DEFAULT_PRESET = "operator"


def operator_tools(names=None) -> set[str]:
    names = TOOLS if names is None else names
    return {n for n in names if TOOLS.get(n, ("", False))[1]}


def normalize_settings(raw) -> dict:
    """The saved setting, cleaned: ``{"preset": ..., "tools": {name: bool}}``.
    ``tools`` only matters for Custom; unknown names and non-bool values are
    dropped. Anything unreadable is the default (Operator)."""
    if not isinstance(raw, dict):
        return {"preset": DEFAULT_PRESET, "tools": {}}
    preset = raw.get("preset")
    if preset not in PRESETS:
        preset = DEFAULT_PRESET
    tools = {}
    if isinstance(raw.get("tools"), dict):
        tools = {k: v for k, v in raw["tools"].items() if k in TOOLS and isinstance(v, bool)}
    return {"preset": preset, "tools": tools if preset == "custom" else {}}


def enabled_tools(settings, names, password_mode: bool = False) -> set[str]:
    """Which of *names* (the catalog's tool names) Chat may use.

    Operator: the operator-safe tools. Show builder: all of them. Custom:
    the saved choices; a tool with no saved choice (new in the catalog
    since the setting was saved) follows its operator-safe flag. Password
    mode then removes PASSWORD_BLOCKED, whatever the setting says."""
    settings = normalize_settings(settings)
    names = set(names)
    preset = settings["preset"]
    if preset == "builder":
        on = set(names)
    elif preset == "custom":
        choices = settings["tools"]
        on = {n for n in names if choices.get(n, TOOLS.get(n, ("", False))[1])}
    else:
        on = operator_tools(names)
    if password_mode:
        on -= PASSWORD_BLOCKED
    return on


def describe(settings, catalog, password_mode: bool = False) -> dict:
    """What the settings panel shows. *catalog* is ``[{name, summary}]`` in
    catalog order; tools are grouped by section in SECTIONS order."""
    settings = normalize_settings(settings)
    names = [t["name"] for t in catalog]
    on = enabled_tools(settings, names, password_mode)
    sections = []
    for key, label in SECTIONS:
        tools = [{
            "name": t["name"],
            "summary": t.get("summary", ""),
            "enabled": t["name"] in on,
            "operator": TOOLS.get(t["name"], ("", False))[1],
            "blocked": password_mode and t["name"] in PASSWORD_BLOCKED,
        } for t in catalog if TOOLS.get(t["name"], ("admin",))[0] == key]
        if tools:
            sections.append({"key": key, "label": label, "tools": tools})
    return {
        "preset": settings["preset"],
        "preset_label": PRESETS[settings["preset"]],
        "presets": [{"key": k, "label": v} for k, v in PRESETS.items()],
        "count": len(on),
        "total": len(names),
        "password_mode": bool(password_mode),
        "sections": sections,
    }


def aliases_in_history(messages) -> set[str]:
    """Legacy tool names a conversation already used (Anthropic tool_use
    blocks or OpenAI tool_calls). Those are offered again so the history
    replays; new conversations never see them."""
    found = set()
    for msg in messages if isinstance(messages, list) else []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in ALIASES:
                    found.add(block["name"])
        for call in msg.get("tool_calls") or []:
            name = ((call or {}).get("function") or {}).get("name") if isinstance(call, dict) else None
            if name in ALIASES:
                found.add(name)
    return found


def without_orphan_tool_results(messages: list) -> list:
    """*messages* without tool results that have no tool call just before them.

    A provider refuses such a history with a 400 on every request, so a
    conversation that got one stored (#472) could never be used again. The
    orphan blocks are left out, and a message that held nothing else goes
    with them. Returns the same list object when nothing had to go. Pure."""
    out, changed = [], False
    for msg in messages:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            before = out[-1] if out else None
            calls = before.get("content") if isinstance(before, dict) and before.get("role") == "assistant" else None
            asked = {b.get("id") for b in calls if isinstance(b, dict) and b.get("type") == "tool_use"} \
                if isinstance(calls, list) else set()
            kept = [b for b in content
                    if not (isinstance(b, dict) and b.get("type") == "tool_result"
                            and b.get("tool_use_id") not in asked)]
            if len(kept) != len(content):
                changed = True
                if not kept:
                    continue
                msg = {**msg, "content": kept}
        out.append(msg)
    return out if changed else messages


# ---------------------------------------------------------------------------
# Tool function → LLM tool definition
# ---------------------------------------------------------------------------

_SCALARS = {str: "string", int: "integer", float: "number", bool: "boolean",
            dict: "object", list: "array"}


def json_type(annotation) -> dict:
    """JSON schema for one parameter annotation (``str``, ``list[str] | None``,
    ``dict[str, list[str | int]]``...). ``None`` in a union only makes it
    optional, which the caller handles through the default."""
    if annotation is inspect.Parameter.empty or annotation is typing.Any:
        return {}
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        options = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(options) == 1:
            return json_type(options[0])
        schemas = [json_type(a) for a in options]
        kinds = [s.get("type") for s in schemas]
        return {"type": kinds} if all(kinds) and all(len(s) == 1 for s in schemas) else {"anyOf": schemas}
    if origin is list:
        args = typing.get_args(annotation)
        item = json_type(args[0]) if args else {}
        return {"type": "array", "items": item} if item else {"type": "array"}
    if origin is dict:
        args = typing.get_args(annotation)
        schema = {"type": "object"}
        if len(args) == 2 and json_type(args[1]):
            schema["additionalProperties"] = json_type(args[1])
        return schema
    if annotation in _SCALARS:
        return {"type": _SCALARS[annotation]}
    return {}


_ARGS_HEADER = re.compile(r"^\s*Args:\s*$")
_ARG_LINE = re.compile(r"^\s{4,}(\w+):\s*(.*)$")


def split_docstring(doc: str) -> tuple[str, dict]:
    """``(description, {param: text})`` from a Google-style docstring: the
    ``Args:`` block becomes per-parameter descriptions."""
    doc = inspect.cleandoc(doc or "")
    lines = doc.splitlines()
    for i, line in enumerate(lines):
        if _ARGS_HEADER.match(line):
            head, rest = lines[:i], lines[i + 1:]
            break
    else:
        return doc.strip(), {}
    params: dict[str, list[str]] = {}
    current = None
    tail: list[str] = []
    for line in rest:
        indent = len(line) - len(line.lstrip())
        if tail or (line.strip() and indent == 0):
            tail.append(line)              # the Args block is over
        elif not line.strip():
            current = None
        else:
            m = _ARG_LINE.match(line)
            if m and indent <= 4:
                current = m.group(1)
                params[current] = [m.group(2)]
            elif current:
                params[current].append(line.strip())
    description = "\n".join(head).strip()
    if tail:
        description += "\n\n" + "\n".join(tail).strip()
    return description, {k: " ".join(p.strip() for p in v if p.strip()) for k, v in params.items()}


def tool_definition(fn) -> dict:
    """``{name, description, summary, input_schema}`` for one catalog tool."""
    description, param_docs = split_docstring(fn.__doc__ or "")
    hints = typing.get_type_hints(fn)
    properties, required = {}, []
    for name, param in inspect.signature(fn).parameters.items():
        annotation = hints.get(name, param.annotation)
        schema = json_type(annotation)
        if (param.default is inspect.Parameter.empty and isinstance(schema.get("type"), str)
                and type(None) in typing.get_args(annotation)):
            schema["type"] = [schema["type"], "null"]   # required, but may be None
        if name in param_docs:
            schema["description"] = param_docs[name]
        if param.default is inspect.Parameter.empty:
            required.append(name)
        elif param.default is not None:
            schema["default"] = param.default
        properties[name] = schema
    description = re.sub(r"\n{3,}", "\n\n", description)
    first = description.split("\n\n", 1)[0].replace("\n", " ").strip()
    first = re.split(r"(?<!e\.g\.)(?<!i\.e\.)(?<=[.!?])\s+(?=[A-Z])", first, maxsplit=1)[0]
    return {
        "name": fn.__name__,
        "description": description,
        "summary": first,
        "input_schema": {"type": "object", "properties": properties, "required": required},
    }


# ---------------------------------------------------------------------------
# mcp_tools.py generator
# ---------------------------------------------------------------------------

GENERATED_HEADER = '''"""MCP tool catalog for the Chat agent (#201). GENERATED: do not edit.

Made from mcp-server/server.py by ``python control-server/chat_tools.py``.
Each function is an MCP tool's own code; app.py points the transport at the
control server in-process, so Chat runs exactly what MCP agents run.
"""
# ruff: noqa
from typing import Any
from urllib.parse import quote

_transport = None


def set_transport(fn) -> None:
    """fn(method, path, body, params) -> dict, the tool's result."""
    global _transport
    _transport = fn


def _q(name: Any) -> str:
    return quote(str(name), safe="")


def _get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return _transport("GET", path, None, params)


def _post(path: str, payload: dict[str, Any] | None = None,
          timeout: float | None = None) -> dict[str, Any]:
    return _transport("POST", path, payload or {}, None)


def _patch(path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return _transport("PATCH", path, payload or {}, None)


def _delete(path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return _transport("DELETE", path, payload, None)

'''


# ---------------------------------------------------------------------------
# A turn that failed after tools ran (#471)
# ---------------------------------------------------------------------------

_READ_PREFIXES = ("list_", "describe_", "get_")
_READ_TOOLS = frozenset({"preshow_check"})


def tool_changes_things(name: str) -> bool:
    """Whether a tool can change the rig or the show data. Anything not
    plainly a read counts, so a new tool is reported until it is listed."""
    name = str(name or "")
    return not (name.startswith(_READ_PREFIXES) or name in _READ_TOOLS)


def ran_before_error(tool_calls: list) -> list[dict]:
    """The calls of a failed turn whose effect stands: [{name, input, ok}].
    Reads are left out, and so is what the flash limits stopped before it
    began. ok is False when the tool itself reported a failure
    (it may still have done part of its work)."""
    ran = []
    for call in tool_calls or []:
        name = call.get("name")
        if not tool_changes_things(name):
            continue
        out = call.get("output")
        if isinstance(out, dict) and out.get("stopped") is True and not out.get("part_way"):
            continue
        ok = not (isinstance(out, dict) and (out.get("success") is False or "error" in out))
        ran.append({"name": name, "input": call.get("input") or {}, "ok": ok})
    return ran


def retry_note(ran: list[dict]) -> str:
    """What to tell the model on the turn after one that failed part-way."""
    if not ran:
        return ""
    lines = [f"- {c['name']}({json.dumps(c['input'], sort_keys=True)[:300]})"
             f"{'' if c['ok'] else ' (it reported an error)'}" for c in ran]
    return ("The previous attempt at the user's last request stopped on an AI provider error after "
            "these tool calls had ALREADY RUN on the rig. Their effect stands:\n" + "\n".join(lines) +
            "\nThe user may be sending the same request again without knowing that. Do not run these "
            "again. Read the current state first, tell the user what had already happened, and only "
            "do what is still missing.")


def mcp_tool_names(source: str) -> list[str]:
    """Names of the ``@mcp.tool()`` functions in server.py's source, in order."""
    return [node.name for node in _tool_nodes(ast.parse(source))]


def _tool_nodes(tree):
    return [n for n in tree.body if isinstance(n, ast.FunctionDef)
            and any(ast.unparse(d).startswith("mcp.tool") for d in n.decorator_list)]


def generate_module(source: str) -> str:
    """The text of mcp_tools.py for server.py's *source*."""
    lines = source.splitlines()
    nodes = _tool_nodes(ast.parse(source))
    parts = [GENERATED_HEADER]
    for node in nodes:
        start = node.lineno - 1   # the def line; decorators sit above it
        parts.append("\n" + "\n".join(lines[start:node.end_lineno]) + "\n\n")
    names = ", ".join(n.name for n in nodes)
    parts.append("\nTOOLS = [" + names + "]\n")
    return "".join(parts).replace("\n\n\n\n", "\n\n\n")


HERE = Path(__file__).resolve().parent
SERVER_PY = HERE.parent / "mcp-server" / "server.py"
GENERATED_PY = HERE / "mcp_tools.py"


if __name__ == "__main__":   # pragma: no cover - dev tool
    text = generate_module(SERVER_PY.read_text())
    if "--check" in sys.argv:
        current = GENERATED_PY.read_text() if GENERATED_PY.exists() else ""
        sys.exit(0 if current == text else "mcp_tools.py is stale: run python control-server/chat_tools.py")
    GENERATED_PY.write_text(text)
    print(f"wrote {GENERATED_PY.name}: {len(mcp_tool_names(SERVER_PY.read_text()))} tools")
