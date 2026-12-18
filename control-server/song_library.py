"""The songs stored on this device: what each is, who uses it, and the rules
for the music folder and for a snapshot exported with its songs (#489).

Pure apart from the path checks, which resolve paths on disk: app.py reads
the files, the timelines and the snapshot manifests and asks this module
what they mean.

A song is stored once, under its content: ``song_<sha256>.<ext>`` in the
audio folder. Timelines that use the same song share the file, and a song
uploaded twice is kept once. Files stored before this were named after
their timeline (``cue_list_<id>.song.<ext>``); they are read the same way
and never written again, so no write can change a song another timeline or
a snapshot relies on.

A file is
  in use  when a timeline names it,
  kept    when none does but a saved snapshot recorded its hash (restoring
          that snapshot puts it back on its timeline),
  unused  otherwise. It stays only when it was added to the library on
          purpose (from the music folder); a song a timeline or snapshot
          let go of is deleted then.
"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

EXTS = ("mp3", "wav", "flac", "ogg", "m4a", "aac", "webm")
_EXT = "|".join(EXTS)
STORED = re.compile(rf"^(?:cue_list_\d{{1,9}}\.song|song_(?P<sha>[0-9a-f]{{64}}))\.(?P<ext>{_EXT})$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")

# What the music folder lists. The file must still sniff as one of EXTS
# when it is copied in; .opus and .oga are Ogg inside.
BROWSE_EXTS = frozenset({*EXTS, "opus", "oga"})
BROWSE_MAX_ENTRIES = 500

# An exported show: the snapshot zip as it is, then each song it recorded.
BUNDLE_FORMAT = "lights-pi-show-with-songs"
BUNDLE_SNAPSHOT = "snapshot.zip"
BUNDLE_MANIFEST = "bundle.json"
_BUNDLE_SONG = re.compile(rf"^songs/(?P<sha>[0-9a-f]{{64}})\.(?P<ext>{_EXT})$")


def is_stored_name(name) -> bool:
    return isinstance(name, str) and bool(STORED.match(name))


def stored_name(sha256: str, ext: str) -> str:
    if not SHA256.match(sha256 or "") or ext not in EXTS:
        raise ValueError("not a song hash and format")
    return f"song_{sha256}.{ext}"


def name_sha(name: str) -> str | None:
    """The hash a content-named file carries in its name, else None (a file
    named after its timeline has to be hashed)."""
    m = STORED.match(name or "")
    return m.group("sha") if m else None


def name_ext(name: str) -> str | None:
    m = STORED.match(name or "")
    return m.group("ext") if m else None


def snapshot_hashes(snapshots: list) -> dict:
    """{sha256: [snapshot names]} over snapshots given as {"name",
    "songs": recorded_songs()}."""
    out: dict = {}
    for snap in snapshots or []:
        for song in (snap.get("songs") or {}).values():
            sha = song.get("sha256") if isinstance(song, dict) else None
            if isinstance(sha, str) and SHA256.match(sha):
                names = out.setdefault(sha, [])
                if snap.get("name") not in names:
                    names.append(snap.get("name"))
    return out


def _title(file: str, users: list, meta: dict) -> str:
    title = (meta or {}).get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    for cl in users:
        if cl.get("audio_file"):
            return str(cl["audio_file"])
    return file


def library(files: list, cue_lists: list, snapshots: list, meta: dict, durations: dict) -> list:
    """One row per stored song, by title.

    *files*: [{"file", "bytes", "sha256"}] for the songs on disk.
    *cue_lists*: the timelines. *snapshots*: [{"name", "songs"}].
    *meta*: {file: {"title", "duration_ms", "keep"}} the library remembered.
    *durations*: {timeline id as text: song length in ms} from waveforms.
    """
    by_hash = snapshot_hashes(snapshots)
    rows = []
    for f in files:
        name = f["file"]
        users = [cl for cl in cue_lists or [] if isinstance(cl, dict) and cl.get("audio_stored") == name]
        info = (meta or {}).get(name) or {}
        length = next((durations.get(str(cl.get("id"))) for cl in users if durations.get(str(cl.get("id")))), None)
        if length is None and isinstance(info.get("duration_ms"), int):
            length = info["duration_ms"]
        snaps = by_hash.get(f.get("sha256"), [])
        state = "in_use" if users else "kept" if snaps else "unused"
        rows.append({
            "file": name,
            "sha256": f.get("sha256"),
            "bytes": f.get("bytes") or 0,
            "format": name_ext(name),
            "title": _title(name, users, info),
            "duration_ms": length,
            "timelines": [{"id": cl.get("id"), "name": cl.get("name")} for cl in users],
            "snapshots": [s for s in snaps if s],
            "state": state,
            "keep": bool(info.get("keep")),
        })
    rows.sort(key=lambda r: (r["title"].lower(), r["file"]))
    return rows


def disk_use(rows: list, free: int | None, total: int | None) -> dict:
    """Bytes the songs take, by state, and the card's free space."""
    def size(state=None):
        return sum(r["bytes"] for r in rows if state is None or r["state"] == state)
    return {
        "songs_bytes": size(),
        "in_use_bytes": size("in_use"),
        "kept_bytes": size("kept"),
        "unused_bytes": size("unused"),
        "unused_count": sum(1 for r in rows if r["state"] == "unused"),
        "free_bytes": free,
        "total_bytes": total,
    }


def releasable(names, cue_lists: list, snapshot_shas, meta: dict, busy, sha_of) -> list:
    """Which of *names* can be deleted now: no timeline names it, no
    snapshot recorded its hash, it wasn't added to the library on purpose,
    and it isn't being written. *sha_of(name)* gives a file's hash (None
    when it can't be read: then it is left alone)."""
    used = {cl.get("audio_stored") for cl in cue_lists or [] if isinstance(cl, dict)}
    out = []
    for name in sorted({n for n in names or () if isinstance(n, str)}):
        if not is_stored_name(name) or name in used or name in (busy or ()):
            continue
        if ((meta or {}).get(name) or {}).get("keep"):
            continue
        sha = sha_of(name)
        if sha is None or sha in snapshot_shas:
            continue
        out.append(name)
    return out


def delete_refusal(row: dict, snapshots_ok: bool) -> str | None:
    """Why a song can't be deleted from the library, or None."""
    if row["timelines"]:
        names = ", ".join(f"“{t.get('name') or t.get('id')}”" for t in row["timelines"])
        return f"{names} {'uses' if len(row['timelines']) == 1 else 'use'} this song. Pick another song there first."
    if row["snapshots"] and not snapshots_ok:
        return (f"{len(row['snapshots'])} saved snapshot{'s' if len(row['snapshots']) != 1 else ''} "
                "recorded this song, and restoring one would put it back on its timeline. "
                "Send {\"snapshots\": true} to delete it anyway.")
    return None


def relinks(cue_lists: list, recorded: dict | None, on_disk: dict, by_hash: dict) -> dict:
    """After a restore: {timeline id as text: stored file} for each timeline
    whose song is missing or not the one the snapshot recorded, when a file
    with the recorded hash is on this device. *on_disk*: {id: identity} as
    app._songs_on_disk gives; *by_hash*: {sha256: file name}."""
    out = {}
    for cl in cue_lists or []:
        if not isinstance(cl, dict) or not cl.get("audio_stored"):
            continue
        key = str(cl.get("id"))
        want = (recorded or {}).get(key) or {}
        sha = want.get("sha256")
        if not sha or sha not in by_hash:
            continue
        now = on_disk.get(key)
        if now is not None and now.get("sha256") == sha:
            continue
        out[key] = by_hash[sha]
    return out


def song_line(cue_lists: list, on_disk: dict, recorded: dict | None, snapshot_name: str | None) -> dict | None:
    """The pre-show check's Songs line ({"status", "detail"}), or None when
    no timeline names a stored song. Warns: the Pi never plays the song, but
    the cues were placed against one."""
    named = [cl for cl in cue_lists or [] if isinstance(cl, dict) and cl.get("audio_stored")]
    if not named:
        return None
    missing, different = [], []
    for cl in named:
        key = str(cl.get("id"))
        now, want = on_disk.get(key), (recorded or {}).get(key)
        label = f"“{cl.get('name') or cl.get('id')}”"
        if now is None:
            missing.append(label)
        elif want and want.get("sha256") and want["sha256"] != now.get("sha256"):
            different.append(label)
    parts = []
    if missing:
        parts.append(f"the song for {', '.join(missing)} isn't on this device")
    if different:
        parts.append(f"{', '.join(different)} {'has' if len(different) == 1 else 'have'} "
                     f"a different song than the one in snapshot “{snapshot_name}”")
    if parts:
        return {"status": "warn", "detail": "; ".join(parts)[:1].upper() + "; ".join(parts)[1:] + "."}
    what = f"{len(named)} timeline{'s' if len(named) != 1 else ''}"
    tail = f", as saved in “{snapshot_name}”" if recorded is not None and snapshot_name else ""
    return {"status": "ok", "detail": f"{what} {'has its' if len(named) == 1 else 'have their'} song{tail}"}


# --- the music folder -----------------------------------------------------

def folder_allowed(path: Path, roots) -> bool:
    """A music folder must be an existing folder under one of *roots* (the
    paths an attach may read from) once symlinks are resolved."""
    try:
        path = Path(path).expanduser()
        if not path.is_absolute():
            return False
        path = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if not path.is_dir():
        return False
    for root in roots:
        try:
            root = Path(root).resolve()
        except (OSError, RuntimeError):
            continue
        if path == root or root in path.parents:
            return True
    return False


def clean_relative(rel) -> PurePosixPath | None:
    """A path inside the music folder as the browser sends it ("" is the
    folder itself), or None when it could leave the folder or names a
    hidden file: no absolute paths, no "..", no backslashes or NULs."""
    if rel is None:
        rel = ""
    if not isinstance(rel, str) or len(rel) > 1024 or "\x00" in rel or "\\" in rel:
        return None
    rel = rel.strip()
    if rel.startswith(("/", "~")):
        return None
    rel = rel.rstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if any(p == ".." or p.startswith(".") for p in parts):
        return None
    return PurePosixPath(*parts) if parts else PurePosixPath()


def resolve_in(root: Path, rel) -> Path | None:
    """*rel* (clean_relative's rules) inside *root*, resolved, or None when
    it is missing or a symlink takes it out of the folder."""
    clean = clean_relative(rel)
    if clean is None:
        return None
    try:
        base = Path(root).resolve(strict=True)
        path = (base / clean).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if path != base and base not in path.parents:
        return None
    return path


def browsable_song(name: str) -> bool:
    if name.startswith("."):
        return False
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return ext in BROWSE_EXTS


def listing(entries: list, max_entries: int = BROWSE_MAX_ENTRIES) -> dict:
    """What the browser shows of one folder. *entries*: [{"name", "dir",
    "bytes"}] as read from disk. Folders first, then songs, by name; hidden
    entries and files that aren't songs are left out."""
    dirs = sorted((e for e in entries if e.get("dir") and not e["name"].startswith(".")),
                  key=lambda e: e["name"].lower())
    songs = sorted((e for e in entries if not e.get("dir") and browsable_song(e["name"])),
                   key=lambda e: e["name"].lower())
    total = len(dirs) + len(songs)
    rows = [{"name": e["name"], "dir": True} for e in dirs] + \
           [{"name": e["name"], "dir": False, "bytes": e.get("bytes") or 0} for e in songs]
    return {"entries": rows[:max_entries], "truncated": total > max_entries}


# --- a snapshot exported with its songs -----------------------------------

def bundle_song_member(sha256: str, ext: str) -> str:
    return f"songs/{sha256}.{ext}"


def bundle_song(member: str) -> tuple[str, str] | None:
    """(sha256, ext) for a song member of an exported show, else None."""
    m = _BUNDLE_SONG.match(member or "")
    return (m.group("sha"), m.group("ext")) if m else None


def bundle_error(names: list) -> str | None:
    """Why a zip isn't an exported show, or None. Only the snapshot, the
    small manifest and songs named by their hash may be in it."""
    if BUNDLE_SNAPSHOT not in names:
        return "This isn't a show exported with its songs (no snapshot.zip in it)"
    for name in names:
        if name in (BUNDLE_SNAPSHOT, BUNDLE_MANIFEST) or name.endswith("/") and name == "songs/":
            continue
        if bundle_song(name) is None:
            return f"Unexpected file in the export: {name[:80]}"
    if len(names) != len(set(names)):
        return "The export names a file twice"
    return None
