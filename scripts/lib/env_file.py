#!/usr/bin/env python3
"""Set or clear LIGHTS_PASSWORD in the Pi's .env files (lightsctl set-password).

Runs on the Pi. The password arrives on stdin (first line; an empty line
clears it), never on the command line, so it stays out of `ps` and shell
history. Every other line of each file is kept as it was.

Both services read these files through systemd's EnvironmentFile=, which
strips surrounding whitespace and takes a single-quoted value literally, so
the value is written single-quoted and a password may not contain a quote.

Standard library only: lightsctl sends this file to the Pi's system python3.
"""
from __future__ import annotations

import argparse
import os
import re
import secrets
import sys
from pathlib import Path

MIN_LENGTH = 8
_PRINTABLE_ASCII = re.compile(r"^[\x20-\x7e]+$")


def password_problem(password: str) -> str | None:
    """Why this password can't be stored, or None when it can."""
    if len(password) < MIN_LENGTH:
        return f"use at least {MIN_LENGTH} characters"
    if not _PRINTABLE_ASCII.match(password):
        # It travels in an HTTP header between the MCP server and Flask.
        return "use plain ASCII letters, digits, spaces and punctuation"
    if password != password.strip():
        return "remove the spaces at the start or end"
    if "'" in password:
        return "leave out the ' character"
    return None


def set_env_value(text: str, key: str, value: str | None) -> str:
    """Return `text` with `key` set to `value` (single-quoted), or removed when
    value is None. The first assignment is replaced in place and any later
    ones dropped; a missing key is appended. Comments and other keys stay."""
    lines = text.splitlines()
    pattern = re.compile(rf"^\s*(export\s+)?{re.escape(key)}\s*=")
    out, placed = [], False
    for line in lines:
        if pattern.match(line):
            if value is not None and not placed:
                out.append(f"{key}='{value}'")
                placed = True
            continue
        out.append(line)
    if value is not None and not placed:
        out.append(f"{key}='{value}'")
    return "\n".join(out) + "\n" if out else ""


def has_value(text: str, key: str) -> bool:
    pattern = re.compile(rf"^\s*(export\s+)?{re.escape(key)}\s*=\s*['\"]?[^'\"\s]")
    return any(pattern.match(line) for line in text.splitlines())


def write_private(path: Path, text: str) -> None:
    """Replace `path` atomically with a 0600 file (it holds secrets)."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def apply(password: str | None, password_files: list[Path], secret_file: Path | None) -> list[str]:
    """Update the files; return one report line per file. A file whose
    directory doesn't exist belongs to a service that isn't installed and is
    skipped."""
    report = []
    for path in password_files:
        if not path.parent.is_dir():
            report.append(f"- {path}: skipped (not installed)")
            continue
        text = path.read_text() if path.exists() else ""
        new = set_env_value(text, "LIGHTS_PASSWORD", password)
        if path == secret_file and password is not None and not has_value(new, "FLASK_SECRET_KEY"):
            # Without a fixed key every restart signs everyone out.
            new = set_env_value(new, "FLASK_SECRET_KEY", secrets.token_hex(32))
            report.append(f"✓ {path}: added FLASK_SECRET_KEY")
        if new != text:
            write_private(path, new)
            report.append(f"✓ {path}: {'set' if password is not None else 'removed'} LIGHTS_PASSWORD")
        else:
            report.append(f"- {path}: no change")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--password-files", nargs="+", type=Path, required=True)
    parser.add_argument("--secret-file", type=Path)
    args = parser.parse_args(argv)

    line = sys.stdin.readline()
    password = line.rstrip("\r\n") or None
    if password is not None:
        problem = password_problem(password)
        if problem:
            print(f"Password not changed: {problem}.", file=sys.stderr)
            return 2
    secret = args.secret_file.expanduser() if args.secret_file else None
    files = [p.expanduser() for p in args.password_files]
    if secret and not secret.parent.is_dir():
        print(f"Password not changed: {secret.parent} not found. "
              "Is the control server installed (lightsctl.sh control-install)?", file=sys.stderr)
        return 1
    for line in apply(password, files, secret):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
