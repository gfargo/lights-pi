"""The fixture editor's rules: user profiles on disk, how they match the
patch, and what the live channel test may drive.

Everything takes the folder or the fixture list it works on, so app.py owns
the state and this stays testable.
"""
import json
import os
import shutil
import time
from pathlib import Path

import atomic_file
import qxf

LIBRARY_RESULTS = 50


def _key(manufacturer: str, model: str) -> tuple:
    """Exact, as QLC+ matches a fixture to its definition."""
    return manufacturer, model


def _sort_key(manufacturer: str, model: str) -> tuple:
    return manufacturer.strip().lower(), model.strip().lower(), manufacturer, model


# ---------------------------------------------------------------------------
# User profiles
# ---------------------------------------------------------------------------

RESTORING_SUFFIX = ".restoring"   # a restore in progress (see restore)
BACKUP_SUFFIX = ".bak"
DELETED_KEEP_DAYS = 90            # a deleted profile's .bak is pruned after this


class Scan:
    """What the user fixtures folder holds, from one walk of it: profiles
    (.qxf), previous versions (.qxf.bak) and restores that didn't finish
    (.qxf.restoring). Each maps an id (the path within the folder, minus the
    .bak/.restoring suffix) to its path; the id is the only way a request
    can name a file."""

    def __init__(self, profiles: dict, backups: dict, leftovers: dict):
        self.profiles, self.backups, self.leftovers = profiles, backups, leftovers


def scan(base: Path) -> Scan:
    profiles, backed, leftovers = {}, {}, {}
    if base.is_dir():
        for path in sorted(base.rglob("*.qxf*")):
            name = path.name
            if name.endswith(".qxf"):
                target, ident = profiles, path.relative_to(base).as_posix()
            elif name.endswith(f".qxf{BACKUP_SUFFIX}"):
                target, ident = backed, path.relative_to(base).as_posix()[:-len(BACKUP_SUFFIX)]
            elif name.endswith(f".qxf{RESTORING_SUFFIX}"):
                target, ident = leftovers, path.relative_to(base).as_posix()[:-len(RESTORING_SUFFIX)]
            else:
                continue
            if path.is_file():
                target[ident] = path
    return Scan(profiles, backed, leftovers)


def files(base: Path) -> dict:
    """{id: path} for every .qxf under the user fixtures folder; the id is the
    path within it, and the only way a request can name a file."""
    return scan(base).profiles


def read(path: Path) -> dict:
    """The profile in a file; raises qxf.ProfileError or OSError."""
    return qxf.parse(path.read_bytes())


def summary(profile: dict) -> dict:
    return {
        "manufacturer": profile["manufacturer"], "model": profile["model"], "type": profile["type"],
        "modes": [{"name": mode["name"], "channels": len(mode["channels"])} for mode in profile["modes"]],
    }


_summary_cache: dict = {}    # path -> ((mtime_ns, size), summary dict or error text)


def read_summary(path: Path) -> tuple[dict | None, str | None]:
    """(summary, error) of a profile file, parsed again only when the file
    changed: the list is asked for often and the Pi parses slowly."""
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        cached = _summary_cache.get(path)
        if cached and cached[0] == stamp:
            return cached[1], cached[2]
        try:
            result = (summary(read(path)), None)
        except qxf.ProfileError as e:
            result = (None, str(e))
    except OSError as e:
        return None, str(e)
    if len(_summary_cache) > 2000:
        _summary_cache.clear()
    _summary_cache[path] = (stamp, *result)
    return result


def listing(base: Path, found: Scan | None = None) -> tuple[list, list]:
    """(profiles, unreadable) in the user fixtures folder."""
    profiles, broken = [], []
    for profile_id, path in (found or scan(base)).profiles.items():
        info, error = read_summary(path)
        if info is None:
            broken.append({"id": profile_id, "error": error})
        else:
            profiles.append({"id": profile_id, **info})
    profiles.sort(key=lambda p: _sort_key(p["manufacturer"], p["model"]))
    return profiles, broken


def find(base: Path, manufacturer: str, model: str, exclude: str | None = None) -> str | None:
    """The id of the user profile for a manufacturer and model, if any."""
    wanted = _key(manufacturer, model)
    for entry in listing(base)[0]:
        if entry["id"] != exclude and _key(entry["manufacturer"], entry["model"]) == wanted:
            return entry["id"]
    return None


def _replace(path: Path, data: bytes) -> None:
    atomic_file.write_bytes(path, data)


def write(base: Path, profile: dict, profile_id: str | None = None) -> str:
    """Save a profile over *profile_id*, or as a new file. A replaced file is
    kept beside it as <name>.qxf.bak. Returns the id."""
    data = qxf.serialize(profile)
    found = scan(base)
    existing = found.profiles
    if profile_id is None:
        stem = qxf.file_name(profile["manufacturer"], profile["model"])[:-len(".qxf")]
        # A deleted profile's .bak under that name would attach to the new
        # one (its "Restore previous", and its first save would overwrite it).
        taken = {name.lower() for name in existing} | {name.lower() for name in found.backups}
        profile_id, n = f"{stem}.qxf", 1
        while profile_id.lower() in taken:
            n += 1
            profile_id = f"{stem}-{n}.qxf"
    path = existing.get(profile_id, base / profile_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        _replace(path.with_name(f"{path.name}.bak"), path.read_bytes())
    _replace(path, data)
    return profile_id


def remove(path: Path, base: Path | None = None) -> str:
    """Take a profile out of QLC+'s sight, keeping it as <name>.qxf.bak.
    With *base* (the fixtures folder) the time is recorded for the age limit."""
    backup = path.with_name(f"{path.name}.bak")
    os.replace(path, backup)
    now = time.time()
    if base is not None and now >= CLOCK_SYNCED_AFTER:     # the file's own time is its last save
        try:
            record = _read_deleted_at(base)
            record[path.relative_to(base).as_posix()] = now
            _write_deleted_at(base, record)
        except (OSError, ValueError):
            pass
    return backup.name


# ---------------------------------------------------------------------------
# Gobo images, which capability presets name in Res1
# ---------------------------------------------------------------------------

GOBO_SUFFIXES = (".svg", ".png", ".jpg", ".jpeg", ".gif", ".bmp")


def gobo_folder(fixture_dir: Path) -> Path:
    """QLC+'s gobo images, beside the fixture library it ships:
    /usr/share/qlcplus/fixtures → …/gobos, Resources/Fixtures → …/Gobos."""
    return fixture_dir.parent / ("Gobos" if fixture_dir.name[:1].isupper() else "gobos")


_gobo_cache: dict = {}    # folder -> names; QLC+'s own images change only with QLC+


def gobos(folder: Path) -> list:
    """The name of every image in the gobo folder, such as "Others/rainbow.png",
    which is what a capability's Res1 holds. Read once per folder: the Pi has
    about a thousand."""
    if folder not in _gobo_cache:
        _gobo_cache[folder] = [path.relative_to(folder).as_posix() for path in sorted(folder.rglob("*"))
                               if path.suffix.lower() in GOBO_SUFFIXES and path.is_file()] if folder.is_dir() else []
    return _gobo_cache[folder]


def gobo_path(folder: Path, name: str) -> Path | None:
    """The image file a gobo name stands for, if it is an image inside the
    folder; None for anything else, such as a way out with "..". """
    if Path(name).suffix.lower() not in GOBO_SUFFIXES:
        return None
    try:
        root = folder.resolve()
        path = (folder / name).resolve()
    except (OSError, ValueError):
        return None
    return path if path.is_relative_to(root) and path.is_file() else None


# ---------------------------------------------------------------------------
# Previous versions (<name>.qxf.bak)
# ---------------------------------------------------------------------------

def backups(base: Path) -> dict:
    """{id: path} for every <name>.qxf.bak under the user fixtures folder,
    keyed by the id of the profile it was (which may no longer exist). As
    with files(), the id is the only way a request can name one."""
    return scan(base).backups


def deleted_listing(base: Path, found: Scan | None = None) -> list:
    """Deleted profiles that can be restored: a .bak with no profile beside it."""
    found = found or scan(base)
    deleted = []
    for profile_id, path in found.backups.items():
        if profile_id in found.profiles:
            continue
        entry = {"id": profile_id}
        info, error = read_summary(path)
        if info is None:
            entry["error"] = error
        else:
            entry.update(info)
        deleted.append(entry)
    deleted.sort(key=lambda p: _sort_key(p.get("manufacturer") or p["id"], p.get("model") or ""))
    return deleted


def leftover_listing(base: Path, found: Scan | None = None) -> list:
    """Restores that didn't finish: a <name>.qxf.restoring left by a crash.
    It holds the version from before that restore, which may be the only
    copy of it. put_back() makes it the profile again."""
    found = found or scan(base)
    entries = []
    for profile_id, path in found.leftovers.items():
        entry = {"id": profile_id, "profile_exists": profile_id in found.profiles}
        info, error = read_summary(path)
        if info is None:
            entry["error"] = error
        else:
            entry.update(info)
        entries.append(entry)
    entries.sort(key=lambda p: p["id"].lower())
    return entries


def put_back(base: Path, profile_id: str) -> None:
    """Make the version a crashed restore left in <name>.qxf.restoring the
    profile again. What is there now is kept as the .bak, so nothing is
    lost: if that .bak holds something else (not a copy of the .restoring
    version), this refuses with FileExistsError and changes nothing. Raises
    KeyError for an id with no leftover, OSError when the files can't be moved."""
    swap = scan(base).leftovers[profile_id]
    path = swap.with_name(swap.name[:-len(RESTORING_SUFFIX)])
    backup = path.with_name(f"{path.name}{BACKUP_SUFFIX}")
    if path.exists():
        held, current = swap.read_bytes(), path.read_bytes()
        if current != held:
            if backup.exists() and backup.read_bytes() != held:
                raise FileExistsError(
                    f"{path.name} was saved since the restore crashed, and {backup.name} holds another "
                    f"version, so putting {swap.name} back would lose one. Move or delete one of them, "
                    "or restore from the profile list, and try again.")
            _replace(backup, current)
    os.replace(swap, path)


DELETED_AT_FILE = ".deleted-profiles.json"    # {id: when it was deleted, epoch seconds}
CLOCK_SYNCED_AFTER = 1767225600               # 2026-01-01: an earlier clock hasn't had NTP (the Pi has no RTC)


def _read_deleted_at(base: Path) -> dict:
    try:
        data = json.loads((base / DELETED_AT_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in data.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)} \
        if isinstance(data, dict) else {}


def _write_deleted_at(base: Path, record: dict) -> None:
    path = base / DELETED_AT_FILE
    if record:
        _replace(path, json.dumps(record, sort_keys=True).encode())
    else:
        path.unlink(missing_ok=True)


def prune_deleted(base: Path, ids=None, older_than_days: float | None = None, now: float | None = None) -> list:
    """Delete the .bak files of deleted profiles for good: those named in
    *ids* (None: all). With *older_than_days*, only those deleted that long
    ago, by the record of when each was deleted (not the file's time, which
    is when the profile was last saved). A .bak with no record counts as
    deleted now, so it gets its full time; and nothing is pruned by age
    while the clock looks unsynced, or a record is in the future. A .bak
    with a profile beside it is a previous version, never pruned. Returns
    the ids removed."""
    found = scan(base)
    now = time.time() if now is None else now
    record = _read_deleted_at(base)
    orphans = {pid for pid in found.backups if pid not in found.profiles}
    updated = {pid: record[pid] for pid in orphans if pid in record}
    removed = []
    if older_than_days is not None and now < CLOCK_SYNCED_AFTER:
        return []
    for profile_id in sorted(orphans):
        path = found.backups[profile_id]
        if ids is not None and profile_id not in ids:
            continue
        if older_than_days is not None:
            deleted_at = updated.setdefault(profile_id, now)
            if deleted_at > now or now - deleted_at < older_than_days * 86400:
                continue
        try:
            path.unlink()
        except OSError:
            continue
        _summary_cache.pop(path, None)
        updated.pop(profile_id, None)
        removed.append(profile_id)
    if updated != record:
        try:
            _write_deleted_at(base, updated)
        except OSError:
            pass
    return removed


def restore(base: Path, profile_id: str) -> bool:
    """Swap a profile's .bak in for it. The file it replaces becomes the new
    .bak, so a restore can itself be undone; a deleted profile simply comes
    back. Returns whether a .bak is left. Raises KeyError for an id with no
    backup, OSError when the files can't be moved."""
    backup = backups(base)[profile_id]
    path = backup.with_name(backup.name[:-len(BACKUP_SUFFIX)])
    if not path.exists():
        os.replace(backup, path)
        return False
    swap = path.with_name(f"{path.name}{RESTORING_SUFFIX}")
    if swap.exists():
        raise FileExistsError(f"{swap.name} is left over from a restore that didn't finish. "
                              "Put it back from the profile list first, then try again.")
    # The profile file exists at every step, so a crash (the Pi loses power)
    # can't leave patched fixtures without a definition: at worst a
    # .restoring copy of the current version is left, and the .bak is gone.
    try:
        os.link(path, swap)
    except OSError:
        shutil.copy2(path, swap)
    try:
        os.replace(backup, path)
    except OSError:
        swap.unlink(missing_ok=True)
        raise
    try:
        os.replace(swap, backup)
    except OSError:
        os.replace(path, backup)        # put the two back as they were
        os.replace(swap, path)
        raise
    return True


# ---------------------------------------------------------------------------
# The patch
# ---------------------------------------------------------------------------

def patched(fixtures: list, manufacturer: str, model: str) -> list:
    """The workspace fixtures that use a manufacturer and model."""
    wanted = _key(manufacturer, model)
    return [f for f in fixtures if _key(f.get("manufacturer") or "", f.get("model") or "") == wanted]


def patch_warnings(profile: dict, fixtures: list) -> list:
    """Where a profile no longer agrees with the fixtures patched with it."""
    modes = {mode["name"]: len(mode["channels"]) for mode in profile["modes"]}
    warnings = []
    for fixture in patched(fixtures, profile["manufacturer"], profile["model"]):
        mode, size = fixture.get("mode") or "", int(fixture.get("channels") or 0)
        if mode not in modes:
            warnings.append(f"\"{fixture['name']}\" is patched in mode \"{mode}\", which this profile doesn't have")
        elif modes[mode] != size:
            warnings.append(f"\"{fixture['name']}\" is patched with {size} channels, but mode \"{mode}\" "
                            f"now has {modes[mode]}; patch it again in QLC+")
    return warnings


def search(definitions: list, query: str, limit: int = LIBRARY_RESULTS) -> list:
    """Library definitions whose manufacturer and model hold every word."""
    words = query.lower().split()
    matches = [d for d in definitions if all(w in f"{d.manufacturer} {d.model}".lower() for w in words)]
    matches.sort(key=lambda d: _sort_key(d.manufacturer, d.model))
    return [{"manufacturer": d.manufacturer, "model": d.model, "type": d.type,
             "modes": [{"name": m.name, "channels": m.channel_count()} for m in d.modes.values()]}
            for d in matches[:limit]]


# ---------------------------------------------------------------------------
# Live channel test
# ---------------------------------------------------------------------------

def channel_test_target(fixtures: list, fixture_id, offset) -> tuple[int | None, str | None]:
    """The absolute channel (1-based) to drive for *offset* of a patched
    fixture, or why not.

    A profile being built can be longer than what the fixture was patched as,
    so offsets past the footprint are fine while no other fixture is there.
    """
    fixture = next((f for f in fixtures if str(f.get("id")) == str(fixture_id)), None)
    if fixture is None:
        return None, "Pick a patched fixture to test on"
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return None, "The channel must be a whole number from 0"
    address = fixture["address"] + offset
    if address >= 512:
        return None, f"Channel {offset + 1} is past the end of the DMX universe"
    if offset >= fixture["channels"]:
        for other in fixtures:
            if (other["universe"] == fixture["universe"]
                    and other["address"] <= address < other["address"] + other["channels"]):
                return None, (f"Channel {offset + 1} is past this fixture's patch, "
                              f"on \"{other['name']}\"'s addresses")
    return fixture["universe"] * 512 + address + 1, None


def release_level(held: int, previous: int, current: int | None) -> int | None:
    """What to write when a test ends: the level from before it, unless
    something else has set the channel since (a scene, a fader, a fade)."""
    if current is not None and current != held:
        return None
    return previous
