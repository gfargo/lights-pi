"""Show snapshots (#143): the whole show in one file.

A snapshot is a zip with a manifest and one member per piece of show state
(workspace, cue lists and stacks, groups, MIDI bindings, OSC settings, the
stage plan and its floor-plan image). Pure helpers only: app.py decides
where each member lives on disk and what to reload after a restore.

Unpacking never trusts the zip: only known member names are read, each is
size-capped, and nothing is written here, so a crafted archive can't reach
outside the show's files.
"""
import io
import json
import re
import time
import zipfile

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
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 40 * 1024 * 1024
MAX_NAME = 60
MAX_NOTE = 1000


def allowed_member(name: str) -> bool:
    return name in MEMBERS or name in {f"stage_background.{ext}" for ext in IMAGE_TYPES}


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


def pack(name: str, files: dict, *, created: float, workspace_name: str, note: str = "") -> bytes:
    """Build a snapshot zip. *files* maps member name → bytes (missing
    pieces are simply left out and are cleared again on restore)."""
    manifest = {
        "format": FORMAT,
        "version": VERSION,
        "name": name,
        "note": clean_note(note),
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
    """JSON members must parse; the workspace must look like a QLC+ file."""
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
    return None


def describe(manifest: dict, file: str, size: int) -> dict:
    """A snapshot as the API lists it."""
    members = manifest.get("members") or []
    return {
        "file": file,
        "name": manifest.get("name") or file,
        "note": manifest.get("note") or "",
        "created": manifest.get("created"),
        "workspace_name": manifest.get("workspace_name"),
        "size": size,
        "contents": [MEMBERS[m][0] if m in MEMBERS else "Floor-plan image" for m in members],
    }


def read_manifest(data: bytes) -> dict | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            manifest = json.loads(zf.read(MANIFEST))
    except (zipfile.BadZipFile, KeyError, ValueError, OSError):
        return None
    return manifest if isinstance(manifest, dict) and manifest.get("format") == FORMAT else None
