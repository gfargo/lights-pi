"""Clock, SD card, snapshot age and deployed version: facts to verdicts.

Pure: app.py runs timedatectl and journalctl, reads /proc/mounts and the
deploy stamp, lists snapshots and file times, and this module decides what
they mean. Each verdict is {"status": ok|warn|fail|skip, "detail": str}.
"""
import json
import re

# Kernel log lines that point at the SD card or its filesystem going bad.
STORAGE_ERROR_RE = re.compile(
    r"mmc\d*:.*(error|timeout|timed out)|mmcblk\d.*error|I/O error|Buffer I/O error|"
    r"EXT4-fs error|EXT4-fs warning.*(error|corrupt)|blk_update_request|"
    r"Remounting filesystem read-only|SQUASHFS error|FAT-fs.*error",
    re.IGNORECASE,
)


def _verdict(status, detail):
    return {"status": status, "detail": detail}


# ── Clock ──

def parse_timedatectl(text: str) -> dict:
    """`timedatectl show` key=value lines -> {"synced", "ntp", "timezone"}."""
    vals = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            vals[key.strip()] = value.strip()
    yes = {"yes", "true", "1"}
    return {
        "synced": vals.get("NTPSynchronized", "").lower() in yes if "NTPSynchronized" in vals else None,
        "ntp": vals.get("NTP", "").lower() in yes if "NTP" in vals else None,
        "timezone": vals.get("Timezone") or None,
    }


def clock_verdict(info: dict | None, uptime_s: float | None = None) -> dict:
    if not info or info.get("synced") is None:
        return _verdict("skip", "Not measurable here")
    tz = f" ({info['timezone']})" if info.get("timezone") else ""
    if info["synced"]:
        return _verdict("ok", f"Set from the network{tz}")
    if info.get("ntp") is False:
        return _verdict("warn", "Network time is turned off, so the clock may be wrong: "
                                "run `sudo timedatectl set-ntp true` on the Pi.")
    young = uptime_s is not None and uptime_s < 300
    return _verdict("warn", ("Not set from the network yet (the Pi has no clock battery; it usually "
                             "syncs within a few minutes of boot)." if young else
                             "Not set from the network. The Pi has no clock battery, so log and "
                             "snapshot times may be wrong until it reaches the internet."))


# ── SD card ──

def parse_storage_errors(text: str) -> dict:
    """`journalctl -k -b -o short-unix` lines -> {"count", "last_at", "last"}."""
    count, last_at, last = 0, None, None
    for line in (text or "").splitlines():
        parts = line.split(None, 1)
        if len(parts) < 2 or not STORAGE_ERROR_RE.search(parts[1]):
            continue
        count += 1
        try:
            last_at = float(parts[0])
        except ValueError:
            last_at = None
        last = parts[1].strip()[:200]
    return {"count": count, "last_at": last_at, "last": last}


def root_read_only(proc_mounts: str) -> bool | None:
    """Is "/" mounted read-only? None when /proc/mounts has no root line."""
    for line in (proc_mounts or "").splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[1] == "/" and fields[0] != "rootfs":
            return "ro" in fields[3].split(",")
    return None


def storage_verdict(errors: dict | None, read_only: bool | None, write_test: dict | None) -> dict:
    """*write_test*: {"ok", "ms", "error"} from writing and reading back a
    small file in the show's data folder."""
    if read_only:
        return _verdict("fail", "The SD card is mounted read-only (the kernel does this after card "
                                "errors). Nothing can be saved; restart the Pi and replace the card soon.")
    if write_test and not write_test.get("ok"):
        return _verdict("fail", f"Can't save to the show's data folder: {write_test.get('error') or 'unknown error'}")
    ms = (write_test or {}).get("ms")
    saving = "saving works" + (f" ({ms:.0f} ms)" if ms is not None else "")
    slow = ms is not None and ms >= 1000
    if errors and errors["count"]:
        n = errors["count"]
        return _verdict("warn", f"{n} card error{'s' if n != 1 else ''} in the kernel log since boot "
                                f"(last: {errors['last']}). Back up the show and replace the card.")
    if slow:
        return _verdict("warn", f"Saving a small file took {ms:.0f} ms; the card may be failing or full")
    if errors is None:
        if not write_test:
            return _verdict("skip", "Not measurable here")
        return _verdict("ok", f"{saving[0].upper()}{saving[1:]}; the kernel log isn't readable here")
    return _verdict("ok", f"No card errors since boot; {saving}")


# ── Snapshots ──

def changed_members(current: dict, saved: dict, labels: dict | None = None) -> list:
    """Show files that differ between *current* and a snapshot's *saved*
    members ({member: bytes}), as labels. The floor-plan image counts once."""
    labels = labels or {}
    out = []
    for member in sorted(set(current) | set(saved)):
        if current.get(member) != saved.get(member):
            label = labels.get(member) or ("Floor-plan image" if member.startswith("stage_background.") else member)
            if label not in out:
                out.append(label)
    return out


def snapshot_verdict(newest: dict | None, matched: dict | None, changed: list, now: float) -> dict:
    """*newest*: the newest snapshot ({"name", "created"}) or None; *matched*:
    the most recent snapshot identical to the show now, if any of the last
    few is; *changed*: what differs from *newest* when nothing matched."""
    if not newest or not newest.get("created"):
        return _verdict("warn", "No show snapshot saved yet. Save one under Show snapshots before doors.")
    if matched:
        name, when = matched.get("name") or "snapshot", _age(now - (matched.get("created") or now))
        return _verdict("ok", f"The show matches '{name}', saved {when}")
    name, when = newest.get("name") or "snapshot", _age(now - newest["created"])
    shown = ", ".join(changed[:3]) + (f" and {len(changed) - 3} more" if len(changed) > 3 else "")
    return _verdict("warn", f"Changed since the last snapshot ('{name}', {when})"
                            + (f": {shown}" if shown else "") + ". Save a new one before doors.")


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{max(1, seconds // 60)} min ago"
    if seconds < 86400 * 2:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} days ago"


# ── Deployed version ──

DESCRIBE_RE = re.compile(r"^(?P<tag>v\d+\.\d+\.\d+)(?:-(?P<ahead>\d+)-g(?P<sha>[0-9a-f]+))?(?P<dirty>-dirty)?$")


def parse_deploy_stamp(text: str | None) -> dict | None:
    """The JSON deploy.sh writes next to app.py, checked and normalised."""
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    describe = str(data.get("describe") or "").strip()
    m = DESCRIBE_RE.match(describe)
    return {
        "describe": describe or None,
        "commit": str(data.get("commit") or "")[:40] or None,
        "branch": str(data.get("branch") or "") or None,
        "deployed_at": data.get("deployed_at") if isinstance(data.get("deployed_at"), (int, float)) else None,
        "tag": m.group("tag") if m else None,
        "ahead": int(m.group("ahead")) if m and m.group("ahead") else 0,
        "dirty": bool(m and m.group("dirty")) or describe.endswith("-dirty"),
    }


def version_tuple(tag: str | None):
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", str(tag or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def version_verdict(stamp: dict | None, latest_tag: str | None = None) -> dict:
    """*latest_tag*: the newest GitHub release, when the caller could get it."""
    if not stamp:
        return _verdict("skip", "Unknown: this copy wasn't installed by deploy.sh")
    here = stamp.get("tag")
    label = stamp.get("describe") or (stamp.get("commit") or "")[:7] or "unknown"
    notes = []
    if stamp.get("dirty"):
        notes.append("with uncommitted changes")
    if stamp.get("branch") and stamp["branch"] not in ("main", "HEAD"):
        notes.append(f"from branch {stamp['branch']}")
    extra = f" ({'; '.join(notes)})" if notes else ""
    if latest_tag and version_tuple(latest_tag) and version_tuple(here):
        if version_tuple(here) < version_tuple(latest_tag):
            return _verdict("warn", f"{label} is older than the latest release, {latest_tag}{extra}. "
                                    "Deploy with scripts/deploy.sh.")
        return _verdict("warn" if notes else "ok", f"{label}: up to date with {latest_tag}{extra}")
    return _verdict("warn" if notes else "ok", f"{label}{extra}")
