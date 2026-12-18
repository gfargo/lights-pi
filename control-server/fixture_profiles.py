"""The fixture editor's rules: user profiles on disk, how they match the
patch, and what the live channel test may drive.

Everything takes the folder or the fixture list it works on, so app.py owns
the state and this stays testable.
"""
import os
import shutil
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

def files(base: Path) -> dict:
    """{id: path} for every .qxf under the user fixtures folder; the id is the
    path within it, and the only way a request can name a file."""
    if not base.is_dir():
        return {}
    return {path.relative_to(base).as_posix(): path for path in sorted(base.rglob("*.qxf")) if path.is_file()}


def read(path: Path) -> dict:
    """The profile in a file; raises qxf.ProfileError or OSError."""
    return qxf.parse(path.read_bytes())


def summary(profile: dict) -> dict:
    return {
        "manufacturer": profile["manufacturer"], "model": profile["model"], "type": profile["type"],
        "modes": [{"name": mode["name"], "channels": len(mode["channels"])} for mode in profile["modes"]],
    }


def listing(base: Path) -> tuple[list, list]:
    """(profiles, unreadable) in the user fixtures folder."""
    profiles, broken = [], []
    for profile_id, path in files(base).items():
        try:
            profiles.append({"id": profile_id, **summary(read(path))})
        except (qxf.ProfileError, OSError) as e:
            broken.append({"id": profile_id, "error": str(e)})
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
    existing = files(base)
    if profile_id is None:
        stem = qxf.file_name(profile["manufacturer"], profile["model"])[:-len(".qxf")]
        # A deleted profile's .bak under that name would attach to the new
        # one (its "Restore previous", and its first save would overwrite it).
        taken = {name.lower() for name in existing} | {name.lower() for name in backups(base)}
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


def remove(path: Path) -> str:
    """Take a profile out of QLC+'s sight, keeping it as <name>.qxf.bak."""
    backup = path.with_name(f"{path.name}.bak")
    os.replace(path, backup)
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

RESTORING_SUFFIX = ".restoring"   # a restore in progress (see restore)
BACKUP_SUFFIX = ".bak"


def backups(base: Path) -> dict:
    """{id: path} for every <name>.qxf.bak under the user fixtures folder,
    keyed by the id of the profile it was (which may no longer exist). As
    with files(), the id is the only way a request can name one."""
    if not base.is_dir():
        return {}
    found = {}
    for path in sorted(base.rglob(f"*.qxf{BACKUP_SUFFIX}")):
        if path.is_file():
            found[path.relative_to(base).as_posix()[:-len(BACKUP_SUFFIX)]] = path
    return found


def deleted_listing(base: Path) -> list:
    """Deleted profiles that can be restored: a .bak with no profile beside it."""
    current = files(base)
    deleted = []
    for profile_id, path in backups(base).items():
        if profile_id in current:
            continue
        entry = {"id": profile_id}
        try:
            entry.update(summary(read(path)))
        except (qxf.ProfileError, OSError) as e:
            entry["error"] = str(e)
        deleted.append(entry)
    deleted.sort(key=lambda p: _sort_key(p.get("manufacturer") or p["id"], p.get("model") or ""))
    return deleted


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
                              "Check it, then move or delete it, and try again.")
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
