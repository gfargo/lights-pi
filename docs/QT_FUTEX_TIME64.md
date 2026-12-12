# Qt timed waits on armhf (QTBUG-110429, #419)

The studio Pi 3 runs Raspbian trixie **armhf**: 32-bit ARM with a 64-bit
`time_t`. On that ABI, Qt 5.15's timed waits don't wait. This page explains
the bug and compares two fixes: (a) a patched `libqt5core5t64`, or (b) moving
the Pi to an arm64 OS.

## The bug

Qt 5.15 implements `QMutex` and `QSemaphore` on Linux with raw `futex`
syscalls (`src/corelib/thread/qfutex_p.h`). A timed wait builds a
`struct timespec` and calls `syscall(__NR_futex, …)`. Under trixie's t64 ABI
that struct is `{int64 tv_sec; int32 tv_nsec; pad}`, but `__NR_futex` on
32-bit ARM still takes the old `{int32 tv_sec; int32 tv_nsec}`. The kernel
reads the low word of `tv_sec` as the seconds and the high word (zero) as the
nanoseconds. **Every timeout is cut to whole seconds.**

What that does to callers:

| Call | Should wait | Waits on stock trixie armhf |
|---|---|---|
| `QSemaphore::tryAcquire(1, 40)` | 40 ms | ~0 ms, returns `false` |
| `QSemaphore::tryAcquire(1, 500)` | 500 ms | ~0 ms, returns `false` |
| `QSemaphore::tryAcquire(1, 1500)` | 1500 ms | 1000 ms, returns `false` |
| `QSemaphore::tryAcquire(1, 1000)` | 1000 ms | 1000 ms (exact seconds survive) |
| `QMutex::tryLock(40)` | 40 ms | ~0 ms, returns `false` |

Qt itself doesn't spin: the wait just returns early with a timeout. Code that
**loops** on a timed wait spins, as QLC+'s idle universe threads did
(`while (running) tryAcquire(1, 40ms)`): ~15,700 futex calls/s and ~18% CPU
per universe on the Pi 3. PR #409 changed QLC+ to an untimed wait. Other
timed waits in QLC+ (`Function::stopAndWait`, uDMX `wait(100)`) still return
early.

The `QSemaphore::tryAcquire(1, 1000)` row matters for testing: an exact
one-second wait looks fine on the broken Qt, so a test has to use sub-second
timeouts.

Only the futex path is affected. `QWaitCondition`, `QThread::msleep`,
`nanosleep` and the rest go through glibc, which already calls the `_time64`
syscalls. arm64 and amd64 don't have the bug (there `time_t` and the syscall
agree).

Upstream: Thiago Macieira's fix, [Gerrit 455491](https://codereview.qt-project.org/c/qt/qtbase/+/455491),
switched to `futex_time64`. It failed CI in 2023 because the CI's QEMU was too
old to emulate that syscall, nobody picked it up, and it was never merged.
Debian's `5.15.15+dfsg-6+deb13u1` carries no patch. The Gerrit page needs a
sign-in to read, so the patch here is written to the same design, not copied
from it.

## (a) Patched qtbase

`scripts/qtbase/patches/qfutex-time64.diff` is 15 lines in `qfutex_p.h`. When
`__NR_futex_time64` exists and `time_t` is wider than `long` (32-bit target,
t64 ABI), Qt calls `futex_time64` instead of `futex`. The choice is made at
compile time: 64-bit builds, and 32-bit builds with a 32-bit `time_t`, compile
to the same code as before. Nothing else in qtbase makes raw time syscalls.

`scripts/qtbase/build-debs.sh` fetches Debian's source package (SHA-256
pinned), adds the patch to the quilt series, rebuilds it in an
`arm32v7/debian:trixie` container and keeps `libqt5core5t64` only, as
`5.15.15+dfsg-6+deb13u1+lightspi1`. The other Qt libraries depend on it
through `qtbase-abi-5-15-15` and symbol versions, not an exact version, so
the distro's `libqt5gui5t64`, `libqt5network5t64` and so on work beside it.
apt accepts the mix (checked in the test container).

### Test results

`scripts/qtbase/futex-test/futex_test.cpp` checks that timed waits last their
timeout. It also runs the QLC+ universe loop (`tryAcquire(1, 40)` for 2 s) and
counts the futex calls Qt makes. `run-in-docker.sh` runs it against Debian's
library and then the patched one, in an armhf container.

RESULTS_PLACEHOLDER

Caveats:

- These numbers are from QEMU user-mode emulation on an M1 Mac, not the Pi 3.
  QEMU reproduces the bug faithfully: it converts the guest's `futex` and
  `futex_time64` timespecs just as the kernel does. Its CPU figures are the
  emulator's, though, and strace can't attach under it. On the Pi, before the
  bug was worked around, the same loop showed ~15,700 futex calls/s and ~18%
  CPU per thread.
- `futex_time64` needs Linux 5.1 or later; Raspberry Pi OS trixie ships 6.12.
  The patch has no fallback: on an older kernel every Qt futex call would fail
  with `ENOSYS` and Qt's mutexes and semaphores would spin. A retry with
  `__NR_futex` on `ENOSYS` would fix that for one extra syscall. It isn't
  needed on the Pi, and QEMU can't exercise it, so it's left out.

### What it costs

- **Build:** BUILD_TIME_PLACEHOLDER on this Mac (emulated), unattended.
- **Upkeep:** we carry a fork of a core system library. Each Debian qtbase
  update (`+deb13u2`, …) sorts above our `+deb13u1+lightspi1`, so either we
  hold the package (and skip Debian's Qt security fixes until we rebuild) or
  apt replaces it and the bug comes back without a sound. Rebuilding is one
  script run with new checksums, and the patch touches two lines that Debian's
  own patches don't.
- **Risk:** small and local. Every `QMutex` and `QSemaphore` in every Qt
  program on the Pi goes through this code. In practice that means only
  QLC+. Untimed waits, wakes and `FUTEX_WAKE_OP` don't change: they pass no
  timespec, and `futex_time64` treats their arguments the same way.
- **Rollback:** `apt install --allow-downgrades libqt5core5t64=5.15.15+dfsg-6+deb13u1`.

## (b) arm64 OS on the Pi

The Pi 3 Model B (BCM2837, Cortex-A53) runs 64-bit Raspberry Pi OS. On arm64,
`time_t` and the futex syscall agree, so this bug and any like it (raw
syscalls with a `timespec`, in any library) disappear without patches. lights-pi
already supports it: `install-on-pi.sh` installs the arm64 QLC+ build, and
setup runs on Pi 4/5 64-bit installs.

What a migration involves:

| Step | Time |
|---|---|
| Back up: `lightsctl.sh backup` (QLC+ config and chat history), plus by hand `~/control-server/.env` (the only copy of the secrets), the scenes and workspaces on the Pi, and the NetworkManager Wi-Fi profiles | 30 min |
| Flash Raspberry Pi OS Lite 64-bit (trixie), first boot, SSH key | 20 min |
| `setup.sh`: packages, QLC+ arm64 build, Wi-Fi, hardening | 30–45 min |
| `control-install`: on a 64-bit OS there are no prebuilt `numpy` or `python-rtmidi` wheels for Python 3.13, so they compile on the Pi. On a Pi 3 with 1 GB RAM and 512 MB swap this is slow and may need more swap | 1–2 h, unattended |
| `mcp-install`, Tailscale re-auth (new node key; the tailnet name may change), restore the backup and `.env` | 30 min |
| Pre-show check, DMX to both fixtures, look restore, a full cue-list run | 1 h |

About **half a day**, with the rig down throughout, and with the old SD card
as rollback (swap it back in). Other costs: 64-bit userspace uses more RAM
(pointers double) on a board with 1 GB, and the Pi's SSH host key and
Tailscale node change.

## Comparison

| | (a) Patched libqt5core5t64 | (b) arm64 OS |
|---|---|---|
| Fixes this bug | Yes, for Qt | Yes |
| Fixes similar t64 bugs elsewhere | No | Yes |
| Rig downtime | One package install and a QLC+ restart: minutes | Half a day |
| Effort | Done (this branch); a rebuild per Debian qtbase update | Half a day once; nothing after |
| Ongoing risk | A forked core library: missed Qt security updates while held, or the bug returning after an unheld update | More RAM use on a 1 GB board; slow first install |
| Rollback | `apt install --allow-downgrades` | Swap the SD card back |
| Proven on the Pi | Not yet (needs the go-ahead after the show) | Not yet (no Pi 3 arm64 install tested) |

## Recommendation

RECOMMENDATION_PLACEHOLDER
