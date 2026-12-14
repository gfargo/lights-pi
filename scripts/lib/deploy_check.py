#!/usr/bin/env python3
"""Verdict for `lightsctl.sh deploy-check`.

Reads, on stdin, what deploy_check.sh gathered from the Pi in one SSH
session: sections that each start with a line `@@name [http status]` and run
to the next such line. Prints one line per check and exits 1 if any failed.

Pure: no network, no files. The shell does the gathering.
"""
from __future__ import annotations

import argparse
import json
import sys

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
MARKS = {OK: "✓", WARN: "!", FAIL: "✗", SKIP: "-"}
# Services whose absence is a failure, and those that may not be installed.
REQUIRED_SERVICES = ("lighting-control", "qlcplus-web")
OPTIONAL_SERVICES = ("lighting-mcp",)
# The wrong-cue id sent with --guards. No cue has it, so a server with the
# guard answers 409 and moves nothing.
GUARD_FROM = "__deploy_check__"


def parse_sections(text: str) -> dict:
    """{name: {"arg": "200", "body": "..."}} from the gathered text."""
    sections: dict = {}
    name = None
    for line in text.splitlines():
        if line.startswith("@@"):
            head = line[2:].split(None, 1)
            if not head:
                name = None
                continue
            name = head[0]
            sections[name] = {"arg": head[1].strip() if len(head) > 1 else "", "body": []}
        elif name is not None:
            sections[name]["body"].append(line)
    return {k: {"arg": v["arg"], "body": "\n".join(v["body"]).strip()} for k, v in sections.items()}


def _json(section: dict | None):
    try:
        return json.loads((section or {}).get("body") or "")
    except ValueError:
        return None


def _line(status: str, label: str, detail: str = "") -> dict:
    return {"status": status, "label": label, "detail": detail}


def check_health(section: dict | None) -> list:
    if section is None:
        return [_line(FAIL, "Control server", "no answer was gathered")]
    code, health = section["arg"], _json(section)
    if not isinstance(health, dict):
        return [_line(FAIL, "Control server", f"/healthz answered {code or 'nothing'}")]
    lines = [_line(OK if code == "200" else FAIL, "Control server", f"/healthz {code}")]
    lines.append(_line(OK if health.get("qlc_ws") else FAIL, "QLC+ connection",
                       "connected" if health.get("qlc_ws") else "not connected"))
    if "qlc_bridge_ok" in health and not health["qlc_bridge_ok"]:
        lines.append(_line(FAIL, "QLC+ bridge", "calls to QLC+ are not being answered"))
    timeouts = health.get("qlc_consecutive_timeouts") or 0
    lines.append(_line(OK if not timeouts else FAIL, "QLC+ timeouts", f"{timeouts} in a row"))
    restarts = health.get("qlc_loop_restarts") or 0
    if restarts:
        lines.append(_line(WARN, "QLC+ loop restarts", f"{restarts} since the server started"))
    lines.append(_line(OK if health.get("workspace_loaded") else FAIL, "Workspace",
                       "loaded" if health.get("workspace_loaded") else "not loaded"))
    lines.append(_line(OK if health.get("dmx_device") else WARN, "DMX adapter",
                       "seen" if health.get("dmx_device") else "not seen by the server"))
    return lines


def check_commit(section: dict | None, expected: str) -> list:
    deployed = _json(section)
    if not isinstance(deployed, dict) or not deployed.get("commit"):
        return [_line(WARN, "Deployed commit", "the Pi has no .deployed.json")]
    commit = str(deployed["commit"])
    label = f"{commit[:7]} ({deployed.get('describe') or '?'})"
    if not expected:
        return [_line(OK, "Deployed commit", label)]
    if commit.startswith(expected) or expected.startswith(commit):
        return [_line(OK, "Deployed commit", label)]
    return [_line(FAIL, "Deployed commit", f"{label}; expected {expected[:7]}")]


def check_preshow(section: dict | None) -> list:
    if section is None:
        return [_line(SKIP, "Pre-show check", "not run")]
    code, report = section["arg"], _json(section)
    if code == "401":
        return [_line(SKIP, "Pre-show check", "the server asks for a password; run it from the page")]
    if code != "200" or not isinstance(report, dict):
        return [_line(FAIL, "Pre-show check", f"/api/preshow answered {code or 'nothing'}")]
    checks = report.get("checks") or []
    failing = [c for c in checks if c.get("status") == FAIL]
    warning = [c for c in checks if c.get("status") == WARN]
    lines = [_line(FAIL if failing or not report.get("ready", True) else OK, "Pre-show check",
                   report.get("summary") or "")]
    for c in failing:
        lines.append(_line(FAIL, f"  {c.get('label')}", c.get("detail") or ""))
    for c in warning:
        lines.append(_line(WARN, f"  {c.get('label')}", c.get("detail") or ""))
    return lines


def check_services(section: dict | None) -> list:
    if section is None:
        return [_line(FAIL, "Services", "not gathered")]
    states = dict(pair.split("=", 1) for pair in section["body"].split() if "=" in pair)
    lines = []
    for name in REQUIRED_SERVICES:
        state = states.get(name, "unknown")
        lines.append(_line(OK if state == "active" else FAIL, name, state))
    for name in OPTIONAL_SERVICES:
        state = states.get(name, "unknown")
        if state == "active":
            lines.append(_line(OK, name, state))
        elif state in ("inactive", "unknown", "not-found"):
            lines.append(_line(SKIP, name, "not installed" if state != "inactive" else "inactive"))
        else:
            lines.append(_line(FAIL, name, state))
    return lines


def check_usb(section: dict | None) -> list:
    if section is None:
        return []
    count = section["body"].strip()
    if not count.isdigit():
        return [_line(SKIP, "DMX adapter on USB", "lsusb not available")]
    return [_line(OK if int(count) else WARN, "DMX adapter on USB",
                  f"{count} found" if int(count) else "no FTDI adapter (0403:6001) on the bus")]


def check_logs(section: dict | None, show: int = 5) -> list:
    if section is None:
        return []
    rows = [r for r in section["body"].splitlines() if r.strip() and not r.startswith("-- ")]
    if not rows:
        return [_line(OK, "Logs since the restart", "no warnings")]
    lines = [_line(WARN, "Logs since the restart", f"{len(rows)} warning line(s)")]
    lines += [_line(WARN, "  log", r.strip()[:200]) for r in rows[-show:]]
    return lines


def check_guards(sections: dict) -> list:
    """The wrong-cue presses sent with --guards: each must be refused (409)
    and the stack must be where it was."""
    if "guard_skip" in sections:
        return [_line(SKIP, "Wrong-cue guards", sections["guard_skip"]["body"] or "no cue stack is active")]
    before, after = _json(sections.get("stack_before")), _json(sections.get("stack_after"))
    lines = []
    for name in ("guard_go", "guard_back"):
        section = sections.get(name)
        if section is None:
            continue
        code = section["arg"]
        lines.append(_line(OK if code == "409" else FAIL, f"Guard: {name[6:].upper()} naming the wrong cue",
                           "refused (409)" if code == "409" else f"answered {code or 'nothing'}"))
    if lines and isinstance(before, dict) and isinstance(after, dict):
        same = (_position(before) == _position(after))
        lines.append(_line(OK if same else FAIL, "Stack position after the guard presses",
                           "unchanged" if same else f"moved: {_position(before)} → {_position(after)}"))
    return lines


def _position(state: dict) -> tuple:
    current = state.get("current") or {}
    return ((state.get("stack") or {}).get("id"), current.get("id"), state.get("fired"), state.get("blackout"))


def evaluate(text: str, expected_commit: str = "") -> list:
    sections = parse_sections(text)
    if "end" not in sections:
        return [_line(FAIL, "Reaching the Pi", "the check did not finish (SSH failed or was cut off)")]
    lines = []
    lines += check_services(sections.get("services"))
    lines += check_health(sections.get("healthz"))
    lines += check_commit(sections.get("deployed"), expected_commit)
    lines += check_preshow(sections.get("preshow"))
    lines += check_usb(sections.get("usb"))
    lines += check_guards(sections)
    lines += check_logs(sections.get("logs"))
    return lines


def render(lines: list) -> str:
    out = []
    for line in lines:
        detail = f": {line['detail']}" if line["detail"] else ""
        out.append(f"{MARKS[line['status']]} {line['label']}{detail}")
    failed = sum(1 for line in lines if line["status"] == FAIL)
    warned = sum(1 for line in lines if line["status"] == WARN)
    out.append("")
    if failed:
        out.append(f"FAILED: {failed} check(s) failed, {warned} warning(s).")
    elif warned:
        out.append(f"Passed with {warned} warning(s).")
    else:
        out.append("Passed.")
    return "\n".join(out)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", default="", help="the commit the Pi should be running")
    args = parser.parse_args(argv)
    lines = evaluate(sys.stdin.read(), args.commit)
    print(render(lines))
    return 1 if any(line["status"] == FAIL for line in lines) else 0


if __name__ == "__main__":
    sys.exit(main())
