"""Crash-safe file writes: after a power cut the file is either the old one or
the whole new one, never empty or half written (#168).

The bytes go to a temp file in the same directory, are flushed and fsynced,
and the temp file is renamed over the target; the directory is then fsynced so
the rename itself survives. Each write has a temp name of its own, so two
writes to the same file can't trample each other's temp file, and a write that
fails leaves no temp file behind. Pure apart from the filesystem.
"""
from __future__ import annotations

import contextlib
import os
import secrets
from pathlib import Path


def write_bytes(path, data: bytes) -> None:
    """Replace *path* with *data* atomically and durably. The new file gets
    the usual mode for a new file (0666 less the umask), as open() gives."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    fsync_dir(path.parent)


def fsync_dir(directory) -> None:
    """Flush a directory's entries (a rename in it) to disk. Best effort: some
    filesystems and platforms can't open or fsync a directory."""
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
