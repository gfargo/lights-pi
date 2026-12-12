"""Show snapshots (#143): the whole show in one file.

A snapshot is a zip with a manifest and one member per piece of show state
(workspace, cue lists and stacks, groups, MIDI bindings, OSC settings, the
stage plan and its floor-plan image), plus any custom fixture definitions
the workspace uses. Pure helpers only: app.py decides where each member
lives on disk and what to reload after a restore.

The DMX output setup belongs to the device, not the show: a restore carries
the receiving workspace's InputOutputMap over to the restored one.

Unpacking never trusts the zip: only known member names are read, each is
size-capped, and nothing is written here, so a crafted archive can't reach
outside the show's files.
"""
import copy
import io
import json
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

FORMAT = "lights-pi-show"
VERSION = 1
MANIFEST = "manifest.json"

# Logical member name → (what it is, is it JSON). The floor-plan image is
# stored as stage_background.<ext>.
MEMBERS = {
    "workspace.qxw": ("QLC+ workspace: fixtures, scenes, chases", False),
    "cue_lists.json": ("Cue lists", True),
    "cue_stacks.json": ("Cue stacks", True),
    "fixture_groups.json": ("Fixture groups", True),
    "midi_mappings.json": ("MIDI bindings", True),
    "osc.json": ("OSC settings", True),
    "stage_layout.json": ("Stage plan", True),
    "audio_chases.json": ("Audio chases", True),
    "effects.json": ("Effects", True),
    "palettes.json": ("Palettes", True),
    "chat_tools.json": ("Chat tools setting", True),
}
IMAGE_TYPES = ("png", "jpg", "webp")
# Custom fixture definitions are stored as fixtures/<file>.qxf.
FIXTURE_PREFIX = "fixtures/"
FIXTURE_LABEL = "Custom fixture definitions"
WORKSPACE_NS = "http://www.qlcplus.org/Workspace"
_FIXTURE_MEMBER = re.compile(r"fixtures/(?!\.)[^/\\]{1,150}\.qxf")
_DOCTYPE = "<!DOCTYPE Workspace>"
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 40 * 1024 * 1024
MAX_NAME = 60
MAX_NOTE = 1000


def allowed_member(name: str) -> bool:
    return (name in MEMBERS or name in {f"stage_background.{ext}" for ext in IMAGE_TYPES}
            or is_fixture_member(name))


def is_fixture_member(name: str) -> bool:
    return bool(_FIXTURE_MEMBER.fullmatch(name)) and name.isprintable()


# What a show_changed event names for the parts that aren't one fixed file.
STAGE_BACKGROUND = "stage_background"


def member_for_path(path, member_paths: dict, stage_dir=None) -> str | None:
    """The snapshot member a write to *path* changes, or None when the file
    isn't part of a snapshot. *member_paths* maps member name → where it
    lives now (app._snapshot_paths()); *stage_dir* holds the floor-plan
    image. Paths are compared as given, so pass them the same way. Custom
    fixture definitions are reported by their callers, not found here."""
    path = Path(path)
    for member, where in member_paths.items():
        if Path(where) == path:
            return member
    if stage_dir is not None and path.parent == Path(stage_dir) and path.name.startswith(STAGE_BACKGROUND + "."):
        return STAGE_BACKGROUND
    return None


def member_label(name: str) -> str:
    if name in MEMBERS:
        return MEMBERS[name][0]
    return FIXTURE_LABEL if name.startswith(FIXTURE_PREFIX) else "Floor-plan image"


def clean_name(raw) -> str:
    """A snapshot's display name: printable, trimmed, at most 60 chars."""
    return _one_line(raw)[:MAX_NAME]


def clean_note(raw) -> str:
    """A note: printable, line breaks kept, at most MAX_NOTE chars."""
    return _note_text(raw)[:MAX_NOTE]


def _one_line(raw) -> str:
    text = "".join(ch if ch.isprintable() else " " for ch in str(raw or ""))
    return " ".join(text.split())


def _note_text(raw) -> str:
    return "\n".join(_one_line(line) for line in str(raw or "").splitlines()).strip()


def text_error(name, note) -> str | None:
    """Why a name or note given to save is too long, rather than cutting it."""
    if len(_one_line(name)) > MAX_NAME:
        return f"name is longer than {MAX_NAME} characters"
    if len(_note_text(note)) > MAX_NOTE:
        return f"note is longer than {MAX_NOTE} characters"
    return None


def file_name(name: str, created: float) -> str:
    """Disk name: <timestamp>-<slug>.zip, sorts oldest first."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(created))
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "snapshot"
    return f"{stamp}-{slug}.zip"


SAFE_FILE = re.compile(r"^\d{8}-\d{6}-[a-z0-9-]{1,40}\.zip$")


def safe_file(name: str) -> bool:
    return bool(SAFE_FILE.match(name or ""))


def pack(name: str, files: dict, *, created: float, workspace_name: str, note: str = "",
         auto: bool = False) -> bytes:
    """Build a snapshot zip. *files* maps member name → bytes (missing
    pieces are simply left out and are cleared again on restore). *auto*
    marks one the app took itself (before a restore), which it may prune."""
    manifest = {
        "format": FORMAT,
        "version": VERSION,
        "name": name,
        "note": clean_note(note),
        "auto": bool(auto),
        "created": created,
        "workspace_name": workspace_name,
        "members": sorted(files),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(MANIFEST, json.dumps(manifest, indent=2))
        for member in sorted(files):
            if not allowed_member(member):
                raise ValueError(f"not a snapshot member: {member}")
            zf.writestr(member, files[member])
    return buf.getvalue()


def unpack(data: bytes) -> tuple[dict | None, dict | None, str | None]:
    """(manifest, files, None) or (None, None, error)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError):
        return None, None, "Not a snapshot file (not a zip)"
    with zf:
        try:
            raw = zf.read(MANIFEST)
            manifest = json.loads(raw)
        except KeyError:
            return None, None, "Not a snapshot file (no manifest)"
        except (ValueError, zipfile.BadZipFile):
            return None, None, "The snapshot's manifest is unreadable"
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
            return None, None, "Not a lights-pi show snapshot"
        if not isinstance(manifest.get("version"), int) or manifest["version"] > VERSION:
            return None, None, "This snapshot is from a newer lights-pi; update first"
        files, total = {}, 0
        for info in zf.infolist():
            if info.filename == MANIFEST:
                continue
            if not allowed_member(info.filename):
                continue        # unknown or path-like names are ignored, never extracted
            if info.file_size > MAX_MEMBER_BYTES:
                return None, None, f"{info.filename} is too large"
            total += info.file_size
            if total > MAX_TOTAL_BYTES:
                return None, None, "The snapshot is too large"
            try:
                content = zf.read(info)
            except (zipfile.BadZipFile, ValueError, OSError):
                return None, None, f"{info.filename} is damaged"
            if len(content) > MAX_MEMBER_BYTES:
                return None, None, f"{info.filename} is too large"
            files[info.filename] = content
    error = validate(files)
    if error:
        return None, None, error
    images = [m for m in files if m.startswith("stage_background.")]
    for extra in images[1:]:
        files.pop(extra)
    return manifest, files, None


def validate(files: dict) -> str | None:
    """JSON members must parse; the workspace must look like a QLC+ file and
    each fixture member like a fixture definition."""
    if "workspace.qxw" not in files:
        return "The snapshot has no workspace"
    head = files["workspace.qxw"][:4096].decode("utf-8", "replace")
    if "qlcplus.org/Workspace" not in head:
        return "The snapshot's workspace isn't a QLC+ workspace"
    for member, (_label, is_json) in MEMBERS.items():
        if is_json and member in files:
            try:
                json.loads(files[member])
            except (ValueError, UnicodeDecodeError):
                return f"{member} in the snapshot is damaged"
    for member, content in files.items():
        if member.startswith(FIXTURE_PREFIX) and fixture_identity(content) is None:
            return f"{member} in the snapshot isn't a fixture definition"
    return None


def is_auto(manifest: dict) -> bool:
    """Did the app take this snapshot itself? Newer manifests say so in
    "auto". Older ones only had the note "auto", which a user can type too,
    so for those the name must also be the automatic one."""
    if "auto" in manifest:
        return manifest["auto"] is True
    return manifest.get("note") == "auto" and str(manifest.get("name") or "").startswith("Before restoring")


def describe(manifest: dict, file: str, size: int) -> dict:
    """A snapshot as the API lists it."""
    members = manifest.get("members") or []
    return {
        "file": file,
        "name": manifest.get("name") or file,
        "note": manifest.get("note") or "",
        "auto": is_auto(manifest),
        "created": manifest.get("created"),
        "workspace_name": manifest.get("workspace_name"),
        "size": size,
        "contents": list(dict.fromkeys(member_label(m) for m in members)),
    }


def read_manifest(data) -> dict | None:
    """The manifest of a snapshot given as bytes or as a path (a path reads
    only the zip's directory and the manifest, not the whole file)."""
    try:
        source = io.BytesIO(data) if isinstance(data, (bytes, bytearray)) else data
        with zipfile.ZipFile(source) as zf:
            manifest = json.loads(zf.read(MANIFEST))
    except (zipfile.BadZipFile, KeyError, ValueError, OSError):
        return None
    return manifest if isinstance(manifest, dict) and manifest.get("format") == FORMAT else None


# ---------------------------------------------------------------------------
# Custom fixture definitions
# ---------------------------------------------------------------------------

def _model_key(manufacturer, model) -> tuple:
    return ((manufacturer or "").strip().lower(), (model or "").strip().lower())


def fixture_identity(content: bytes) -> tuple | None:
    """(manufacturer, model), lower-cased, of a .qxf; None if it isn't one."""
    if b"<!ENTITY" in content:
        return None
    try:
        root = ET.fromstring(content)
    except (ET.ParseError, ValueError, LookupError):
        return None
    # Any or no namespace, as fixture_definitions.py reads them.
    if root.tag.rsplit("}", 1)[-1] != "FixtureDefinition":
        return None
    key = _model_key(root.findtext("{*}Manufacturer"), root.findtext("{*}Model"))
    return key if all(key) else None


def workspace_models(workspace: bytes) -> set:
    """The (manufacturer, model) pairs a workspace's fixtures use."""
    try:
        root = ET.fromstring(workspace)
    except (ET.ParseError, ValueError, LookupError):
        return set()
    return {_model_key(f.findtext(f"{{{WORKSPACE_NS}}}Manufacturer"),
                       f.findtext(f"{{{WORKSPACE_NS}}}Model"))
            for f in root.iter(f"{{{WORKSPACE_NS}}}Fixture")}


def fixture_members(workspace: bytes, definitions: dict) -> dict:
    """Snapshot members for the custom definitions the workspace uses.
    *definitions* maps a path under the user fixtures folder → bytes."""
    wanted = workspace_models(workspace)
    out: dict = {}
    for path in sorted(definitions):
        key = fixture_identity(definitions[path])
        if key not in wanted or len(definitions[path]) > MAX_MEMBER_BYTES:
            continue
        wanted.discard(key)                  # one definition per model
        stem = path.rsplit("/", 1)[-1].removesuffix(".qxf")
        stem = "".join(c if c.isprintable() and c != "\\" else "_" for c in stem).lstrip(".")[:140]
        out[_free_name(f"{FIXTURE_PREFIX}{stem or 'fixture'}.qxf", out)] = definitions[path]
    return out


def _free_name(name: str, taken) -> str:
    stem, n, candidate = name.removesuffix(".qxf"), 1, name
    while candidate in taken:
        n += 1
        candidate = f"{stem}-{n}.qxf"
    return candidate


def plan_fixture_install(files: dict, existing: dict) -> list:
    """What a restore writes to the user fixtures folder, as
    [(path under the folder, bytes, replaces an existing file)].

    *existing* maps path → bytes for the definitions already there. A file
    for the same model is replaced in place, so the show gets the definition
    it was built with; a file for another model is never overwritten.
    """
    writes = []
    taken = set(existing)
    by_model: dict = {}
    for path, content in existing.items():
        by_model.setdefault(fixture_identity(content), []).append(path)
    for member in sorted(files):
        if not member.startswith(FIXTURE_PREFIX):
            continue
        content = files[member]
        same_model = by_model.get(fixture_identity(content))
        if same_model:
            writes += [(path, content, True) for path in sorted(same_model) if existing[path] != content]
            continue
        path = _free_name(member[len(FIXTURE_PREFIX):], taken)
        taken.add(path)
        writes.append((path, content, False))
    return writes


# ---------------------------------------------------------------------------
# The device's DMX output setup
# ---------------------------------------------------------------------------

def _parse_workspace(workspace: bytes):
    """(root, Engine element) or (None, None)."""
    try:
        root = ET.fromstring(workspace)
    except (ET.ParseError, ValueError, LookupError):
        return None, None
    return root, root.find(f"{{{WORKSPACE_NS}}}Engine")


def _shape(element):
    """An element's content, ignoring indentation."""
    if element is None:
        return None
    return (element.tag, sorted(element.attrib.items()), (element.text or "").strip(),
            [_shape(child) for child in element])


def keep_output_patch(restored: bytes, local: bytes) -> tuple[bytes, bool]:
    """*restored* (a snapshot's workspace) with the InputOutputMap of *local*
    (the workspace on this device). Universes only the snapshot has are added
    unpatched. Returns (workspace, kept); (restored, False) if either file
    can't be read. An identical setup returns *restored* byte for byte.
    """
    root, engine = _parse_workspace(restored)
    _, local_engine = _parse_workspace(local)
    if engine is None or local_engine is None:
        return restored, False
    tag, universe = f"{{{WORKSPACE_NS}}}InputOutputMap", f"{{{WORKSPACE_NS}}}Universe"
    theirs, ours = engine.find(tag), local_engine.find(tag)
    if theirs is None and ours is None:
        return restored, True
    merged = copy.deepcopy(ours) if ours is not None else ET.Element(tag)
    have = {u.get("ID") for u in merged.findall(universe)}
    for extra in (theirs.findall(universe) if theirs is not None else []):
        if extra.get("ID") not in have:
            merged.append(ET.Element(universe, extra.attrib))
    if _shape(merged) == _shape(theirs):
        return restored, True
    if theirs is None:
        engine.insert(0, merged)
        merged.tail = engine.text
    else:
        at = list(engine).index(theirs)
        merged.tail = theirs.tail
        engine.remove(theirs)
        engine.insert(at, merged)
    return _write_workspace(root, restored), True


def _write_workspace(root, original: bytes) -> bytes:
    """Always with the DOCTYPE: QLC+ loads nothing from a workspace without
    one (#434), and older versions of the server saved theirs without it."""
    ET.register_namespace("", WORKSPACE_NS)
    body = ET.tostring(root, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{_DOCTYPE}\n{body}\n'.encode()


def _without_output_patch(workspace: bytes) -> bytes | None:
    root, engine = _parse_workspace(workspace)
    if engine is None:
        return None
    for element in engine.findall(f"{{{WORKSPACE_NS}}}InputOutputMap"):
        engine.remove(element)
    return ET.tostring(root)


def comparable(current: dict, saved: dict) -> tuple[dict, dict]:
    """Both sides of "is the show saved?", without the differences a restore
    leaves on purpose: the device's output setup, and the file names custom
    definitions were installed under."""
    def fold(files):
        out = {k: v for k, v in files.items() if not k.startswith(FIXTURE_PREFIX)}
        fixtures = sorted(v for k, v in files.items() if k.startswith(FIXTURE_PREFIX))
        if fixtures:
            out[FIXTURE_PREFIX] = b"\0".join(fixtures)
        return out

    current, saved = fold(current), fold(saved)
    ours, theirs = current.get("workspace.qxw"), saved.get("workspace.qxw")
    if ours and theirs and ours != theirs:
        stripped = _without_output_patch(ours)
        if stripped is not None and stripped == _without_output_patch(theirs):
            saved["workspace.qxw"] = ours
    return current, saved
