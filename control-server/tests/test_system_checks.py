"""system_checks.py: clock, SD card, snapshot and version verdicts."""
import json

import system_checks as sc

TIMEDATECTL = """Timezone=America/New_York
LocalRTC=no
CanNTP=yes
NTP=yes
NTPSynchronized=yes
TimeUSec=Sat 2026-12-05 21:10:00 EST
"""


def test_clock():
    info = sc.parse_timedatectl(TIMEDATECTL)
    assert info == {"synced": True, "ntp": True, "timezone": "America/New_York"}
    v = sc.clock_verdict(info)
    assert v["status"] == "ok" and "America/New_York" in v["detail"]

    waiting = sc.parse_timedatectl(TIMEDATECTL.replace("NTPSynchronized=yes", "NTPSynchronized=no"))
    assert "within a few minutes of boot" in sc.clock_verdict(waiting, uptime_s=60)["detail"]
    late = sc.clock_verdict(waiting, uptime_s=3600)
    assert late["status"] == "warn" and "no clock battery" in late["detail"]

    off = sc.parse_timedatectl("NTP=no\nNTPSynchronized=no\n")
    assert "set-ntp true" in sc.clock_verdict(off)["detail"]
    assert sc.clock_verdict(None)["status"] == "skip"
    assert sc.clock_verdict(sc.parse_timedatectl(""))["status"] == "skip"


KERNEL_LOG = """1796500000.1 kernel: Booting Linux on physical CPU 0x0
1796500100.5 kernel: mmc0: Timeout waiting for hardware interrupt.
1796500200.0 kernel: hwmon hwmon1: Undervoltage detected!
1796500300.2 kernel: blk_update_request: I/O error, dev mmcblk0, sector 123 op 0x1:(WRITE)
"""


def test_storage_errors_and_mounts():
    errs = sc.parse_storage_errors(KERNEL_LOG)
    assert errs["count"] == 2 and errs["last_at"] == 1796500300.2
    assert "I/O error" in errs["last"]
    assert sc.parse_storage_errors("")["count"] == 0

    mounts = "rootfs / rootfs rw 0 0\n/dev/mmcblk0p2 / ext4 ro,noatime 0 0\n"
    assert sc.root_read_only(mounts) is True
    assert sc.root_read_only(mounts.replace(" ro,", " rw,")) is False
    assert sc.root_read_only("proc /proc proc rw 0 0\n") is None


def test_storage_verdict():
    clean = {"count": 0, "last_at": None, "last": None}
    good = {"ok": True, "ms": 12.0, "error": None}
    v = sc.storage_verdict(clean, False, good)
    assert v["status"] == "ok" and "12 ms" in v["detail"]
    assert sc.storage_verdict(clean, True, good)["status"] == "fail"
    bad = sc.storage_verdict(clean, False, {"ok": False, "ms": None, "error": "No space left on device"})
    assert bad["status"] == "fail" and "No space" in bad["detail"]
    errs = sc.storage_verdict({"count": 3, "last_at": 1.0, "last": "mmc0: error"}, False, good)
    assert errs["status"] == "warn" and "3 card errors" in errs["detail"]
    assert sc.storage_verdict(clean, False, {"ok": True, "ms": 1500.0})["status"] == "warn"
    off_pi = sc.storage_verdict(None, None, good)
    assert off_pi["status"] == "ok" and "isn't readable here" in off_pi["detail"]
    assert sc.storage_verdict(None, None, None)["status"] == "skip"


def test_changed_members():
    labels = {"cue_stacks.json": "Cue stacks", "workspace.qxw": "QLC+ workspace"}
    cur = {"workspace.qxw": b"a", "cue_stacks.json": b"1", "stage_background.png": b"img"}
    assert sc.changed_members(cur, dict(cur), labels) == []
    saved = {"workspace.qxw": b"a", "cue_stacks.json": b"2", "stage_background.jpg": b"img"}
    assert sc.changed_members(cur, saved, labels) == ["Cue stacks", "Floor-plan image"]


def test_snapshot_verdict():
    now = 1_000_000.0
    assert sc.snapshot_verdict(None, None, [], now)["status"] == "warn"
    newest = {"name": "Opening night", "created": now - 7200}
    ok = sc.snapshot_verdict(newest, newest, [], now)
    assert ok["status"] == "ok" and "'Opening night', saved 2 h ago" in ok["detail"]
    older = {"name": "Before restore", "created": now - 3 * 86400}
    assert "'Before restore', saved 3 days ago" in sc.snapshot_verdict(newest, older, [], now)["detail"]
    changed = sc.snapshot_verdict(newest, None, ["Cue stacks", "Palettes", "Effects", "Groups"], now)
    assert changed["status"] == "warn"
    assert "Cue stacks, Palettes, Effects and 1 more" in changed["detail"]


def test_deploy_stamp_and_version():
    stamp = sc.parse_deploy_stamp(json.dumps({"describe": "v2.27.0-2-gabc1234", "commit": "abc1234def",
                                              "branch": "main", "deployed_at": 1796500000}))
    assert stamp["tag"] == "v2.27.0" and stamp["ahead"] == 2 and not stamp["dirty"]
    assert sc.version_verdict(stamp, "v2.27.0")["status"] == "ok"
    behind = sc.version_verdict(stamp, "v2.28.0")
    assert behind["status"] == "warn" and "older than the latest release" in behind["detail"]
    assert sc.version_verdict(stamp)["status"] == "ok"

    dirty = sc.parse_deploy_stamp(json.dumps({"describe": "v2.27.0-dirty", "branch": "feat/x"}))
    v = sc.version_verdict(dirty, "v2.27.0")
    assert dirty["dirty"] and v["status"] == "warn"
    assert "uncommitted changes" in v["detail"] and "branch feat/x" in v["detail"]

    sha_only = sc.parse_deploy_stamp('{"describe": "abc1234"}')
    assert sha_only["tag"] is None and sc.version_verdict(sha_only, "v2.27.0")["status"] == "ok"
    assert sc.parse_deploy_stamp("not json") is None and sc.parse_deploy_stamp(None) is None
    assert sc.version_verdict(None)["status"] == "skip"
    assert sc.version_tuple("v2.10.0") > sc.version_tuple("v2.9.9")
