"""serve.py: who may be listened to, and a whole run with a fake QLC+."""
import json
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest
import serve
from qlc_process import process_command

from tests import fake_qlc

CONTROL_SERVER = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]", "127.0.0.2"])
def test_this_computer_only_needs_no_password(host):
    assert serve.bind_error(host, None) is None


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "studio.local", ""])
@pytest.mark.parametrize("password", [None, "", "   "])
def test_other_devices_need_a_password(host, password):
    assert "LIGHTS_PASSWORD" in serve.bind_error(host, password)


def test_with_a_password_any_address_will_do():
    assert serve.bind_error("0.0.0.0", "hunter2") is None


def test_ui_origins():
    assert serve.ui_origins("127.0.0.1", 5123) == ["http://127.0.0.1:5123", "http://localhost:5123"]
    assert serve.ui_origins("0.0.0.0", 80, others=lambda: ["mac.local", "10.0.0.7"]) == [
        "http://127.0.0.1:80", "http://localhost:80", "http://mac.local:80", "http://10.0.0.7:80"]
    assert "http://10.0.0.7:80" in serve.ui_origins("10.0.0.7", 80, others=list)


def test_defaults():
    args = serve.parse_args([], env={})
    assert (args.host, args.port) == ("127.0.0.1", 0)
    assert serve.parse_args([], env={"CONTROL_PORT": "5000"}).port == 5000
    assert serve.parse_args(["--port", "6001"], env={"CONTROL_PORT": "5000"}).port == 6001


def test_names_prefer_ipv4():
    family, address = serve.address_of("localhost", 0)
    assert family == socket.AF_INET and address[0] == "127.0.0.1"


def test_listening_for_others_without_a_password_exits(capsys, monkeypatch):
    monkeypatch.delenv("LIGHTS_PASSWORD", raising=False)
    assert serve.main(["--host", "0.0.0.0"]) == 2
    assert "LIGHTS_PASSWORD" in capsys.readouterr().err


# ── The whole thing ──

def _lines(stream) -> queue.Queue:
    found: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: [found.put(line) for line in stream], daemon=True).start()
    return found


def _wait_for(condition, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_serve_runs_qlc_and_takes_it_down_again(tmp_path):
    """The server as a launcher runs it: a free port, READY, the desktop host
    starting (fake) QLC+, and SIGTERM stopping both."""
    binary = fake_qlc.install(tmp_path / "bin")
    workspace = tmp_path / "data" / "workspace.qxw"
    workspace.parent.mkdir()
    workspace.write_bytes((CONTROL_SERVER / "tests" / "fixtures" / "sample.qxw").read_bytes())
    env = {k: v for k, v in os.environ.items()
           if k not in ("MOCK_DMX", "CONTROL_PORT", "QLC_PORT", "LIGHTS_PASSWORD", "OSC_ENABLED")}
    env.update(HOME=str(tmp_path), LIGHTS_HOST="desktop", QLC_BIN=str(binary), QLC_WORKSPACE=str(workspace),
               LIGHTS_EXTENSIONS="off", PYTHONWARNINGS="ignore", PYTHONUNBUFFERED="1")
    with open(tmp_path / "stderr.log", "w") as errors:
        server = subprocess.Popen([sys.executable, str(CONTROL_SERVER / "serve.py")], env=env,
                                  stdout=subprocess.PIPE, stderr=errors, text=True)
    qlc_pid = None
    try:
        lines = _lines(server.stdout)

        def ready():
            assert server.poll() is None, (tmp_path / "stderr.log").read_text()[-3000:]
            while not lines.empty():
                line = lines.get()
                if line.startswith("READY port="):
                    return int(line.split("=")[1])
            return None

        port = _wait_for(ready, timeout=60)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=15) as response:
            status = json.load(response)
        assert status["host"] == "desktop" and status["qlc_process"]["state"] == "running"
        qlc_pid = json.loads((workspace.parent / "qlc" / "qlc.pid").read_text())["pid"]
        assert str(binary) in process_command(qlc_pid)
        # The Socket.IO handshake accepts the port it chose.
        handshake = urllib.request.Request(
            f"http://127.0.0.1:{port}/socket.io/?EIO=4&transport=polling",
            headers={"Origin": f"http://127.0.0.1:{port}"})
        with urllib.request.urlopen(handshake, timeout=15) as response:
            assert response.status == 200

        server.send_signal(signal.SIGTERM)
        assert server.wait(timeout=15) == 0
        _wait_for(lambda: str(binary) not in (process_command(qlc_pid) or ""))
        assert not (workspace.parent / "qlc" / "qlc.pid").exists()
    finally:
        if server.poll() is None:
            server.kill()
        if qlc_pid and str(binary) in (process_command(qlc_pid) or ""):
            os.kill(qlc_pid, signal.SIGKILL)
