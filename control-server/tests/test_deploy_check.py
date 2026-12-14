"""`lightsctl.sh deploy-check`: the verdict (scripts/lib/deploy_check.py, pure)
and the command end to end with ssh replaced by a stub that prints a canned
answer."""
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
spec = importlib.util.spec_from_file_location("deploy_check", ROOT / "scripts" / "lib" / "deploy_check.py")
deploy_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy_check)

COMMIT = "7359190aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
HEALTH = {"flask": True, "qlc_ws": True, "qlc_bridge_ok": True, "qlc_consecutive_timeouts": 0,
          "qlc_loop_restarts": 0, "dmx_device": "/dev/dmx0", "workspace_loaded": True}
PRESHOW = {"success": True, "ready": True, "summary": "Ready",
           "checks": [{"id": "qlc", "label": "QLC+", "status": "ok", "detail": ""}]}
STACK = {"active": True, "stack": {"id": 4, "name": "Show", "cue_count": 9},
         "current": {"id": "c3"}, "fired": 12, "blackout": False}


def gathered(*, health=HEALTH, health_code="200", commit=COMMIT, preshow=PRESHOW, preshow_code="200",
             services="lighting-control=active qlcplus-web=active lighting-mcp=active",
             usb="1", logs="", extra="", end=True):
    parts = ["@@services", services,
             f"@@healthz {health_code}", json.dumps(health) if health is not None else "",
             "@@deployed", json.dumps({"commit": commit, "describe": "v2.48.0-3-g7359190"}) if commit else ""]
    if preshow_code:
        parts += [f"@@preshow {preshow_code}", json.dumps(preshow) if preshow is not None else "<html>"]
    parts += ["@@usb", usb, extra, "@@logs", logs]
    if end:
        parts.append("@@end")
    return "\n".join(parts) + "\n"


def statuses(text, commit=COMMIT):
    return {line["label"].strip(): line["status"] for line in deploy_check.evaluate(text, commit)}


def failed(text, commit=COMMIT):
    return [line["label"].strip() for line in deploy_check.evaluate(text, commit) if line["status"] == "fail"]


def test_a_healthy_pi_passes():
    lines = deploy_check.evaluate(gathered(), COMMIT)
    assert {line["status"] for line in lines} == {"ok"}
    assert deploy_check.render(lines).endswith("Passed.")


def test_an_answer_that_was_cut_off_fails():
    assert failed(gathered(end=False)) == ["Reaching the Pi"]
    assert failed("") == ["Reaching the Pi"]


@pytest.mark.parametrize("change, label", [
    ({"qlc_ws": False}, "QLC+ connection"),
    ({"qlc_bridge_ok": False}, "QLC+ bridge"),
    ({"qlc_consecutive_timeouts": 2}, "QLC+ timeouts"),
    ({"workspace_loaded": False}, "Workspace"),
])
def test_each_red_health_field_fails(change, label):
    assert label in failed(gathered(health={**HEALTH, **change}, health_code="503"))


def test_health_that_does_not_answer_fails():
    assert failed(gathered(health=None, health_code="000")) == ["Control server"]


def test_warnings_do_not_fail():
    text = gathered(health={**HEALTH, "dmx_device": False, "qlc_loop_restarts": 1}, usb="0",
                    logs="Dec 13 10:00:01 pi gunicorn[1]: something odd")
    lines = deploy_check.evaluate(text, COMMIT)
    assert not [line for line in lines if line["status"] == "fail"]
    assert statuses(text)["DMX adapter"] == "warn"
    assert statuses(text)["DMX adapter on USB"] == "warn"
    assert statuses(text)["Logs since the restart"] == "warn"
    assert "Passed with" in deploy_check.render(lines)


def test_journalctl_markers_are_not_warnings():
    assert statuses(gathered(logs="-- No entries --"))["Logs since the restart"] == "ok"


def test_the_wrong_commit_fails_and_a_short_sha_matches():
    assert "Deployed commit" in failed(gathered(), "09eec81")
    assert statuses(gathered(), "7359190")["Deployed commit"] == "ok"
    assert statuses(gathered(commit=""))["Deployed commit"] == "warn"


def test_a_failing_preshow_check_fails_and_names_the_line():
    report = {"ready": False, "summary": "Not ready: 1 problem",
              "checks": [{"label": "Storage", "status": "fail", "detail": "Can't save"},
                         {"label": "Fixture walk", "status": "warn", "detail": "0 of 8"}]}
    text = gathered(preshow=report)
    assert failed(text) == ["Pre-show check", "Storage"]
    assert statuses(text)["Fixture walk"] == "warn"


def test_preshow_behind_a_password_is_skipped_and_a_500_fails():
    assert statuses(gathered(preshow=None, preshow_code="401"))["Pre-show check"] == "skip"
    assert failed(gathered(preshow=None, preshow_code="500")) == ["Pre-show check"]
    assert statuses(gathered(preshow_code=""))["Pre-show check"] == "skip"    # --no-preshow


def test_services():
    text = gathered(services="lighting-control=failed qlcplus-web=active lighting-mcp=not-found")
    assert failed(text) == ["lighting-control"]
    assert statuses(text)["lighting-mcp"] == "skip"
    assert failed(gathered(services="lighting-control=active qlcplus-web=active lighting-mcp=failed")) == ["lighting-mcp"]


def guards(go="409", back="409", after=STACK):
    return "\n".join(["@@stack_before", json.dumps(STACK), f"@@guard_go {go}", "{}",
                      f"@@guard_back {back}", "{}", "@@stack_after", json.dumps(after)])


def test_refused_guard_presses_pass():
    text = gathered(extra=guards())
    assert not failed(text)
    assert statuses(text)["Stack position after the guard presses"] == "ok"


def test_a_guard_press_that_was_taken_fails():
    moved = {**STACK, "current": {"id": "c4"}, "fired": 13}
    assert failed(gathered(extra=guards(go="200", after=moved))) == [
        "Guard: GO naming the wrong cue", "Stack position after the guard presses"]


def test_guards_with_no_active_stack_are_skipped():
    text = gathered(extra="@@guard_skip\nno cue stack is active")
    assert statuses(text)["Wrong-cue guards"] == "skip"
    assert not failed(text)


# ── The command, with ssh stubbed ──

def run_command(tmp_path, answer: str, *args):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (tmp_path / "answer.txt").write_text(answer)
    (stubs / "ssh").write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> "{tmp_path}/ssh.log"
cat > "{tmp_path}/stdin.txt"
cat "{tmp_path}/answer.txt"
""")
    (stubs / "ssh").chmod(0o755)
    env = {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "PI_HOST": "pi.test",
           "PI_USER": "tester", "CONTROL_PORT": "5123"}
    return subprocess.run(["bash", str(ROOT / "lightsctl.sh"), "deploy-check", *args],
                          capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60)


def test_the_command_passes_and_fails_by_exit_code(tmp_path):
    ok = run_command(tmp_path, gathered(), "--commit", COMMIT)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "Passed." in ok.stdout
    sent = (tmp_path / "ssh.log").read_text()
    assert "GUARDS=0" in sent and "PRESHOW=1" in sent and "http://127.0.0.1:5123" in sent
    script = (tmp_path / "stdin.txt").read_text()
    assert "/healthz" in script and "@@end" in script


def test_the_command_fails_when_a_check_fails(tmp_path):
    bad = run_command(tmp_path, gathered(health={**HEALTH, "qlc_ws": False}, health_code="503"),
                      "--commit", COMMIT, "--guards", "--no-preshow")
    assert bad.returncode == 1
    assert "FAILED" in bad.stdout
    sent = (tmp_path / "ssh.log").read_text()
    assert "GUARDS=1" in sent and "PRESHOW=0" in sent


def test_the_command_fails_when_ssh_gives_nothing(tmp_path):
    assert run_command(tmp_path, "", "--commit", COMMIT).returncode == 1
