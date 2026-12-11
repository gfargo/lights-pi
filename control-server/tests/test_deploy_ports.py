"""scripts/deploy.sh takes its ports from CONTROL_PORT, QLC_PORT and
MCP_PORT (environment or .env), as lightsctl.sh and the service installers
do, with 5000, 9999 and 5001 when they're unset.

ssh and rsync are stubs that record what would run on the Pi."""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent.parent / "scripts" / "deploy.sh"

STUB = """#!/bin/sh
printf '%s\\n' "$*" >> "$STUB_LOG"
cat > /dev/null 2>&1 || true
exit 0
"""


def _deploy(tmp_path, dotenv: str = "", **env_ports):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name in ("ssh", "rsync"):
        (stubs / name).write_text(STUB)
        (stubs / name).chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    if dotenv:
        (work / ".env").write_text(dotenv)
    log = tmp_path / "remote.log"
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path), "STUB_LOG": str(log),
           "PI_HOST": "pi.test", **env_ports}
    result = subprocess.run(["bash", str(SCRIPT)], cwd=work, env=env, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=60)
    remote = log.read_text() if log.exists() else ""
    return result, remote


def test_default_ports_are_unchanged(tmp_path):
    result, remote = _deploy(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "http://localhost:9999/" in remote
    assert remote.count("http://localhost:5000/healthz") == 3
    assert "http://localhost:5001/mcp" in remote
    assert "Control server: http://pi.test:5000" in result.stdout
    assert "QLC+ web:       http://pi.test:9999" in result.stdout


def test_ports_come_from_the_environment(tmp_path):
    result, remote = _deploy(tmp_path, CONTROL_PORT="5050", QLC_PORT="9898", MCP_PORT="5151")
    assert result.returncode == 0, result.stderr
    assert "http://localhost:9898/" in remote
    assert remote.count("http://localhost:5050/healthz") == 3
    assert "http://localhost:5151/mcp" in remote
    assert ":5000" not in remote and ":9999" not in remote and ":5001" not in remote
    assert "Control server: http://pi.test:5050" in result.stdout


def test_ports_come_from_dotenv(tmp_path):
    result, remote = _deploy(tmp_path, dotenv="CONTROL_PORT=5050\nQLC_PORT=9898\nMCP_PORT=5151\n")
    assert result.returncode == 0, result.stderr
    assert "http://localhost:9898/" in remote and "http://localhost:5050/healthz" in remote
    assert "http://localhost:5151/mcp" in remote


@pytest.mark.parametrize("port", ["5000; touch /tmp/x", "abc", "0", "70000"])
def test_a_port_that_is_not_a_number_stops_before_anything_runs(tmp_path, port):
    result, remote = _deploy(tmp_path, CONTROL_PORT=port)
    assert result.returncode != 0
    assert "CONTROL_PORT must be a port number" in result.stderr
    assert remote == ""


def test_script_parses():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    assert os.access(SCRIPT, os.R_OK)
