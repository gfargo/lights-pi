"""DMX output: the run mode, and which interface each universe goes out of.

``LIGHTS_OUTPUT=preview`` runs the server with DMX output off: everything
else works, QLC+ gets a copy of the workspace with no outputs patched, and the
output patch API refuses changes. ``live`` (the default) is normal running.

A patch is QLC+'s own: ``<Output Plugin UID Line>`` under a ``<Universe>`` in
the workspace's InputOutputMap, and ``QLC+IO|OUTPUT|<universe>|<plugin>|<line>``
to change a running QLC+. Line numbers follow QLC+'s enumeration order, which
changes between plugs, so they are always taken from QLC+'s ``/config`` page
and saved with the line's name (``UID``), which QLC+ matches first on load.

Pure helpers only: app.py talks to QLC+ and writes the files.
"""
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from html.parser import HTMLParser
from urllib.parse import urlsplit

from show_snapshot import WORKSPACE_NS

LIVE, PREVIEW = "live", "preview"
MODES = (LIVE, PREVIEW)

# What a new QLC+ has, and the most outputs per universe preview removes.
DEFAULT_UNIVERSES = 4
MAX_OUTPUTS = 4

# Per-universe settings an output plugin takes, saved as <PluginParameters>.
PLUGIN_PARAMETERS = {
    "ArtNet": ("outputIP", "outputUni", "transmitMode"),
    "E1.31": ("multicast", "mcastIP", "mcastFullIP", "ucastIP", "ucastPort",
              "universe", "transmitMode", "priority"),
}
USB_PLUGIN = "DMX USB"

PREVIEW_REFUSAL = ("Preview: DMX output is off, so the output patch can't be changed. "
                   "Restart the server with LIGHTS_OUTPUT=live to patch outputs.")

_DOCTYPE = "<!DOCTYPE Workspace>"


class PatchError(Exception):
    """A patch request that can't be done; *status* is the HTTP answer."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def output_settings(env: Mapping) -> dict:
    """{"mode", "note", "link"} from ``LIGHTS_OUTPUT``, ``LIGHTS_OUTPUT_NOTE``
    and ``LIGHTS_OUTPUT_LINK``. A mode we don't know is an error: guessing
    "live" for a mistyped "preview" would light a rig. The note and link only
    apply to preview, and a link that isn't http(s) is dropped."""
    mode = (env.get("LIGHTS_OUTPUT") or "").strip().lower() or LIVE
    if mode not in MODES:
        raise ValueError(f"LIGHTS_OUTPUT={mode!r}: use one of {', '.join(MODES)}")
    if mode == LIVE:
        return {"mode": mode, "note": "", "link": ""}
    link = (env.get("LIGHTS_OUTPUT_LINK") or "").strip()
    if urlsplit(link).scheme not in ("http", "https"):
        link = ""
    return {"mode": mode, "note": (env.get("LIGHTS_OUTPUT_NOTE") or "").strip(), "link": link}


# ── QLC+'s /config page ──

class _ConfigPage(HTMLParser):
    """Collects the Output column of /config's universe table: one <select>
    per universe, its options "<plugin>|<line>" labelled "[<plugin>] name"."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.universes = []          # {"universe", "name", "options": [[value, label, selected]]}
        self._row_name = None        # text of the row's first cell
        self._in_name = False
        self._select = None
        self._option = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self._row_name = None
        elif tag == "td" and self._row_name is None:
            self._row_name, self._in_name = "", True
        elif tag == "select":
            self._in_name = False
            match = re.match(r"ioChanged\('OUTPUT',\s*(\d+)", attrs.get("onchange") or "")
            if match:
                self._select = {"universe": int(match.group(1)), "name": (self._row_name or "").strip(),
                                "options": []}
                self.universes.append(self._select)
        elif tag == "option" and self._select is not None:
            self._option = [attrs.get("value") or "", "", "selected" in attrs]
            self._select["options"].append(self._option)

    def handle_endtag(self, tag):
        if tag == "td":
            self._in_name = False
        elif tag == "option":
            self._option = None
        elif tag == "select":
            self._select = self._option = None

    def handle_data(self, data):
        if self._option is not None:
            self._option[1] += data
        elif self._in_name:
            self._row_name += data


def parse_config_page(page: str) -> dict:
    """QLC+'s output lines and what each universe is patched to::

        {"plugins": [{"name", "lines": [{"line", "name"}]}],
         "universes": [{"universe", "name", "output": {"plugin", "line", "name"} | None}]}
    """
    parser = _ConfigPage()
    parser.feed(page)
    parser.close()
    if not parser.universes:
        raise PatchError("That isn't QLC+'s configuration page: it lists no universe outputs", 502)

    plugins: dict = {}
    universes = []
    for index, select in enumerate(parser.universes):
        selected = None
        position: dict = {}
        for value, label, is_selected in select["options"]:
            plugin, _, number = value.partition("|")
            if plugin == "None":
                continue
            at = position.get(plugin, 0)
            position[plugin] = at + 1
            # A comma in a line's name shifts QLC+'s own split, so the number
            # can be unusable; the lines are listed in order.
            line = int(number) if number.isdigit() else at
            name = label.strip().removeprefix(f"[{plugin}] ")
            entry = {"plugin": plugin, "line": line, "name": name}
            if index == 0:
                plugins.setdefault(plugin, []).append({"line": line, "name": name})
            if is_selected:
                selected = entry
        universes.append({"universe": select["universe"], "name": select["name"], "output": selected})
    return {"plugins": [{"name": name, "lines": lines} for name, lines in plugins.items()],
            "universes": universes}


# ── Patch requests ──

def parse_patch_request(body) -> dict:
    """Check a patch request::

        {"universe": 0, "plugin": "DMX USB", "line": 0}     # or "name": "<line name>"
        {"universe": 0, "serial": "EN123456"}               # the USB interface with this serial
        {"universe": 1, "plugin": "ArtNet", "line": 0, "parameters": {"outputIP": "2.0.0.5"}}
        {"universe": 0, "plugin": null}                     # unpatch

    "parameters" comes back None when left out (keep what is saved for that
    output) and {} when sent empty (clear it).
    """
    if not isinstance(body, dict):
        raise PatchError("Send a JSON object")
    universe = body.get("universe")
    if not isinstance(universe, int) or isinstance(universe, bool) or universe < 0:
        raise PatchError('"universe" must be a whole number from 0')
    plugin, serial, name, line = (body.get(key) for key in ("plugin", "serial", "name", "line"))
    for key, value in (("plugin", plugin), ("serial", serial), ("name", name)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise PatchError(f'"{key}" must be text')
    if line is not None and (not isinstance(line, int) or isinstance(line, bool) or line < 0):
        raise PatchError('"line" must be a whole number from 0')
    unpatch = plugin is None and serial is None
    if unpatch and "plugin" not in body:
        raise PatchError('Give "plugin" or "serial", or "plugin": null to unpatch the universe')
    if plugin is not None and serial is None and line is None and name is None:
        raise PatchError('Give the output "line" or its "name"')
    parameters = body.get("parameters")
    if parameters is not None and not isinstance(parameters, dict):
        raise PatchError('"parameters" must be an object')
    allowed = PLUGIN_PARAMETERS.get(plugin, ())
    cleaned = {}
    for key, value in (parameters or {}).items():
        if key not in allowed:
            raise PatchError(f"{plugin or 'This output'} takes no parameter {key!r}"
                             + (f"; it takes {', '.join(allowed)}" if allowed else ""))
        text = str(int(value) if isinstance(value, bool) else value)
        if not isinstance(value, (str, int)) or not re.fullmatch(r"[A-Za-z0-9.:_-]{1,64}", text):
            raise PatchError(f"Parameter {key!r} has a value QLC+ can't take")
        cleaned[key] = text
    return {"universe": universe, "unpatch": unpatch, "plugin": plugin, "line": line,
            "name": name, "serial": serial.strip() if serial else None,
            "parameters": None if parameters is None else cleaned}


def resolve_line(plugins: list, request: dict) -> dict:
    """The line of QLC+'s list (``parse_config_page()["plugins"]``) a request
    means, as {"plugin", "line", "name"}. A name or serial wins over a line
    number, which may be stale."""
    plugin = request.get("plugin") or USB_PLUGIN
    lines = next((entry["lines"] for entry in plugins if entry["name"] == plugin), [])
    if not lines:
        raise PatchError(f"QLC+ has no {plugin} output lines", 404)
    serial, name = request.get("serial"), request.get("name")
    if serial:
        found = [item for item in lines if serial.lower() in item["name"].lower()]
        # An ENTTEC Pro reports its own serial to QLC+, which need not be the
        # USB one; with a single interface there is nothing to confuse.
        if not found and len(lines) == 1:
            found = lines
    elif name:
        found = [item for item in lines if item["name"] == name]
    else:
        found = [item for item in lines if item["line"] == request.get("line")]
    if not found:
        listed = "; ".join(f"{item['line']}: {item['name']}" for item in lines)
        raise PatchError(f"QLC+ lists no such {plugin} line. It has {listed}", 404)
    if len(found) > 1 and request.get("line") is not None:
        found = [item for item in found if item["line"] == request["line"]] or found
    return {"plugin": plugin, **found[0]}


def patch_commands(universe: int, existing: int, output: dict | None) -> list:
    """WebSocket commands that leave *universe* with just *output* (or none).
    *existing* is how many outputs it has now."""
    clear = f"QLC+IO|OUTPUT|{universe}|None|0"
    if output:
        return [clear] * existing + [f"QLC+IO|OUTPUT|{universe}|{output['plugin']}|{output['line']}"]
    return [clear] * max(1, existing)


# ── The workspace ──

def _tag(name: str) -> str:
    return f"{{{WORKSPACE_NS}}}{name}"


def _parse(workspace: bytes | None):
    """(root, Engine element) or (None, None)."""
    try:
        root = ET.fromstring(workspace or b"")
    except (ET.ParseError, ValueError, LookupError):
        return None, None
    return root, root.find(_tag("Engine"))


def _serialize(root) -> bytes:
    """With the DOCTYPE, which QLC+'s /loadProject insists on, and a final
    newline, which it cuts the upload at."""
    ET.register_namespace("", WORKSPACE_NS)
    body = ET.tostring(root, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{_DOCTYPE}\n{body}\n'.encode()


def _universe_count(engine) -> int:
    """How many universes the workspace needs."""
    count = DEFAULT_UNIVERSES
    for index, universe in enumerate(engine.findall(f"{_tag('InputOutputMap')}/{_tag('Universe')}")):
        count = max(count, _universe_id(universe, index) + 1)
    for element in engine.findall(f"{_tag('Fixture')}/{_tag('Universe')}"):
        if (element.text or "").strip().isdigit():
            count = max(count, int(element.text) + 1)
    return count


def qlc_universe_count(workspace: bytes | None) -> int:
    """How many universes QLC+ 4.14 has with *workspace* opened at its start.
    Pure. It starts with four; a workspace it loads (only one with
    <!DOCTYPE Workspace>) replaces them with the ones its InputOutputMap
    lists, gaps filled, and adds any its fixtures sit in.

    Reads past these hang QLC+ for good (#344): its getChannelsValues
    answers every channel asked for, across universes, and
    SimpleDesk::getAbsoluteChannelValue returns without releasing the
    universes lock for a universe it doesn't have."""
    if not workspace or b"<!DOCTYPE Workspace" not in workspace[:4096]:
        return DEFAULT_UNIVERSES
    _, engine = _parse(workspace)
    if engine is None:
        return DEFAULT_UNIVERSES
    iomap = engine.find(_tag("InputOutputMap"))
    count = DEFAULT_UNIVERSES
    if iomap is not None:
        ids = [_universe_id(u, i) for i, u in enumerate(iomap.findall(_tag("Universe")))]
        count = max(ids) + 1 if ids else 0
    for element in engine.findall(f"{_tag('Fixture')}/{_tag('Universe')}"):
        if (element.text or "").strip().isdigit():
            count = max(count, int(element.text) + 1)
    return count


def choose_universe_limit(live: int | None, file_count: int, last_live: int | None) -> int:
    """How many universes it is safe to read from QLC+. Pure. *live* is
    what QLC+'s own /config page lists now (None when it couldn't be asked),
    *file_count* is qlc_universe_count of the workspace, *last_live* what
    QLC+ said before. QLC+'s own answer wins. Without it, the workspace file
    can say more than QLC+ loaded (it changes without a QLC+ restart), and a
    read past QLC+'s universes hangs it, so never more than QLC+ last said,
    and only universe 1 if it never said."""
    if live is not None:
        return max(0, live)
    return min(file_count, last_live if last_live is not None else 1)


def _universe_id(universe, index: int) -> int:
    value = universe.get("ID", "")
    return int(value) if value.isdigit() else index


def _universes(engine, count: int) -> dict:
    """{id: <Universe>} of the InputOutputMap, adding the map and universes
    up to *count* where they are missing."""
    io_map = engine.find(_tag("InputOutputMap"))
    if io_map is None:
        io_map = ET.Element(_tag("InputOutputMap"))
        engine.insert(0, io_map)
    found = {_universe_id(u, i): u for i, u in enumerate(io_map.findall(_tag("Universe")))}
    for number in range(count):
        if number not in found:
            found[number] = ET.SubElement(io_map, _tag("Universe"), Name=f"Universe {number + 1}", ID=str(number))
    return found


def _describe(output) -> dict:
    parameters = output.find(_tag("PluginParameters"))
    line = output.get("Line", "")
    return {"plugin": output.get("Plugin", ""), "line": int(line) if line.isdigit() else None,
            "name": output.get("UID", ""),
            "parameters": dict(parameters.attrib) if parameters is not None else {}}


def uses_usb_adapter(universes: list) -> bool:
    """True when a universe of the saved patch goes out through "DMX USB"."""
    return any(o.get("plugin") == USB_PLUGIN for u in universes or [] for o in u.get("outputs") or [])


# How long after it connects QLC+ may take to open the adapter.
ADAPTER_GRACE_S = 45.0


def adapter_held(*, patched: bool, qlc_connected_s: float | None, serial_node: str | None,
                 grace_s: float = ADAPTER_GRACE_S) -> bool | None:
    """Does QLC+ hold the USB DMX adapter? True, False, or None for "can't say".

    QLC+ opens the adapter through libusb, which takes it from the kernel's
    serial driver: while QLC+ holds it there is no /dev/ttyUSB* node for it.
    When the adapter is unplugged and plugged back in (or its hub is), the
    kernel driver gets the new device and the node appears, and QLC+ keeps
    sending to the old one without an error. So a node for the adapter while
    QLC+ has been up for a while means the lights get nothing (#478).

    *patched*: the workspace sends a universe to "DMX USB". *qlc_connected_s*:
    how long this server has been connected to QLC+ (None: it isn't).
    *serial_node*: the adapter's /dev node if it has one."""
    if not patched or qlc_connected_s is None:
        return None
    if not serial_node:
        return True
    return None if qlc_connected_s < grace_s else False


def read_universes(workspace: bytes | None) -> list:
    """The saved patch: [{"universe", "name", "outputs": [...]}]; [] when the
    file can't be read or has no InputOutputMap."""
    _, engine = _parse(workspace)
    if engine is None:
        return []
    out = []
    for index, universe in enumerate(engine.findall(f"{_tag('InputOutputMap')}/{_tag('Universe')}")):
        out.append({"universe": _universe_id(universe, index), "name": universe.get("Name", ""),
                    "outputs": [_describe(o) for o in universe.findall(_tag("Output"))]})
    return out


def output_count(workspace: bytes | None, universe: int) -> int:
    return next((len(u["outputs"]) for u in read_universes(workspace) if u["universe"] == universe), 0)


def saved_parameters(workspace: bytes | None, universe: int, output: dict) -> dict:
    """The plugin parameters saved on *universe* for *output*: the same plugin
    and line name, or line number where the file has no name."""
    outputs = next((u["outputs"] for u in read_universes(workspace) if u["universe"] == universe), [])
    for saved in outputs:
        same = saved["name"] == output["name"] if saved["name"] else saved["line"] == output["line"]
        if saved["plugin"] == output["plugin"] and same:
            return saved["parameters"]
    return {}


def set_output(workspace: bytes, universe: int, output: dict | None) -> bytes:
    """*workspace* with *universe* patched to *output* only, or unpatched.
    *output* is {"plugin", "line", "name", "parameters"?}."""
    root, engine = _parse(workspace)
    if engine is None:
        raise PatchError("The workspace can't be read, so the patch can't be saved", 409)
    element = _universes(engine, max(_universe_count(engine), universe + 1))[universe]
    for old in element.findall(_tag("Output")):
        element.remove(old)
    if output:
        patch = ET.Element(_tag("Output"), Plugin=output["plugin"], UID=output["name"], Line=str(output["line"]))
        if output.get("parameters"):
            ET.SubElement(patch, _tag("PluginParameters"), output["parameters"])
        # QLC+ writes Input, Output, Feedback in that order.
        feedback = element.find(_tag("Feedback"))
        element.insert(len(element) if feedback is None else list(element).index(feedback), patch)
    ET.indent(element, space=" ", level=3)
    return _serialize(root)


def preview_copy(workspace: bytes | None) -> bytes:
    """The workspace QLC+ loads in preview: every output and feedback patch
    removed. The InputOutputMap is always there, because without one QLC+
    keeps the patch it restored at start-up. A missing or unreadable file gives
    a blank workspace, never the original."""
    root, engine = _parse(workspace)
    if engine is None:
        root = ET.Element(_tag("Workspace"), CurrentWindow="VirtualConsole")
        engine = ET.SubElement(root, _tag("Engine"))
        ET.SubElement(ET.SubElement(root, _tag("VirtualConsole")), _tag("Frame"))
    _universes(engine, _universe_count(engine))
    for universe in engine.iter(_tag("Universe")):
        for tag in ("Output", "Feedback"):
            for patch in universe.findall(_tag(tag)):
                universe.remove(patch)
    return _serialize(root)


def preview_commands(workspace: bytes | None) -> list:
    """WebSocket commands that unpatch every output of a QLC+ that loaded the
    workspace by itself (preview on a host that doesn't start QLC+)."""
    _, engine = _parse(workspace)
    count = DEFAULT_UNIVERSES if engine is None else _universe_count(engine)
    commands = []
    for universe in range(count):
        commands += [f"QLC+IO|OUTPUT|{universe}|None|0"] * MAX_OUTPUTS
        commands.append(f"QLC+IO|FB|{universe}|None|0")
    return commands
