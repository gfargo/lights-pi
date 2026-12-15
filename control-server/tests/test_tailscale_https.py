"""`lightsctl.sh tailscale-https` serves QLC+'s page, which has no login, on
:9443. The loopback nginx shim in front of it asks the control server first.

scripts/services/tailscale_https.sh runs here end to end: ssh and sudo run the
Pi's half locally, with its files under a temporary directory, and tailscale,
nginx, systemctl and curl are stubs."""
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "services" / "tailscale_https.sh"
BASH = shutil.which("bash")

LOG = 'echo "${0##*/} $*" >> "$STUB_LOG"'
STUBS = {
    # The last argument is the command line for the Pi; its script is on stdin.
    "ssh": 'for last; do :; done\nexec sh -c "$last"',
    "sudo": 'exec "$@"',
    "tailscale": LOG + """
case "$1" in
  status) echo '{"Self":{"DNSName":"pi.tail0.ts.net."}}' ;;
  cert) : > "$3"; : > "$5" ;;
esac""",
    "nginx": LOG + '\n[ -z "${NGINX_REJECTS:-}" ]',
    "systemctl": LOG,
    "curl": LOG + '\nprintf "%s" "${AUTH_CODE:-204}"',
    "openssl": LOG,
}

SHIM = """# Managed by lightsctl tailscale-https.
map $http_upgrade $qlc_connection_upgrade { default upgrade; '' close; }

server {
    listen 127.0.0.1:9998;
    server_name _;

    # QLC+'s web page has no login of its own, so this asks the control server
    # first. Debian's nginx includes the auth_request module.
    location = /_lights_auth {
        internal;
        proxy_pass http://127.0.0.1:5000/api/auth/check;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
    location @lights_login {
        return 302 https://$host:5443/login;
    }

    location / {
        auth_request /_lights_auth;
        error_page 401 = @lights_login;
        proxy_pass http://127.0.0.1:9999;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $qlc_connection_upgrade;
        proxy_set_header Host $host;
        proxy_set_header Accept-Encoding "";      # sub_filter needs an uncompressed body
        proxy_read_timeout 86400;                 # long-lived WebSocket
        sub_filter_types text/javascript application/javascript;
        sub_filter '"ws://"' '"wss://"';
        sub_filter_once off;
    }
}
"""

# The shim as installs before the login have it.
OLD_SHIM = """# Managed by lightsctl tailscale-https.
server {
    listen 127.0.0.1:9998;
    location / { proxy_pass http://127.0.0.1:9999; }
}
"""


class Pi:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.root = tmp_path / "root"
        self.log = tmp_path / "calls.log"
        self.bin.mkdir()
        (self.root / "etc/nginx/conf.d").mkdir(parents=True)
        (self.root / "etc/systemd/system").mkdir(parents=True)
        for name, body in STUBS.items():
            (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
            (self.bin / name).chmod(0o755)
        # The script reads the tailnet name with python3.
        (self.bin / "python3").symlink_to(shutil.which("python3"))
        self.shim = self.root / "etc/nginx/conf.d/qlc-wss-shim.conf"

    def run(self, action="install", **env):
        r = subprocess.run(
            [BASH, str(SCRIPT), action], capture_output=True, text=True, timeout=60,
            env={"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.tmp), "PI_HOST": "pi.test",
                 "STUB_LOG": str(self.log), "LIGHTS_ROOT": str(self.root), **env})
        return r

    def calls(self, name):
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [c for c in lines if c.split()[0] == name]


@pytest.fixture
def pi(tmp_path):
    return Pi(tmp_path)


def test_qlc_is_behind_the_lights_login(pi):
    r = pi.run()
    assert r.returncode == 0, r.stderr
    assert pi.shim.read_text() == SHIM
    assert pi.calls("tailscale")[-2:] == [
        "tailscale serve --bg --https=5443 http://127.0.0.1:5000",
        "tailscale serve --bg --https=9443 http://127.0.0.1:9998"]
    assert pi.calls("nginx") == ["nginx -t"]
    assert "systemctl reload nginx" in pi.calls("systemctl")


def test_its_ports_follow_the_settings(pi):
    r = pi.run(CONTROL_PORT="5050", CONTROL_TLS_PORT="6443", QLC_PORT="9898",
               QLC_TLS_PORT="7443", QLC_SHIM_PORT="9897")
    assert r.returncode == 0, r.stderr
    shim = pi.shim.read_text()
    assert "proxy_pass http://127.0.0.1:5050/api/auth/check;" in shim
    assert "return 302 https://$host:6443/login;" in shim
    assert "proxy_pass http://127.0.0.1:9898;" in shim
    assert "listen 127.0.0.1:9897;" in shim


@pytest.mark.parametrize("code,says,not_says", [
    ("401", "asks for the Lights password", "anyone on your tailnet"),
    ("204", "No LIGHTS_PASSWORD is set: anyone on your tailnet can open QLC+", "asks for"),
    ("000", "didn't answer on :5000", "anyone on your tailnet"),
    ("404", "didn't answer on :5000 (got 404)", "asks for"),
])
def test_says_who_can_open_it(pi, code, says, not_says):
    r = pi.run(AUTH_CODE=code)
    assert r.returncode == 0, r.stderr
    assert says in r.stdout
    assert not_says not in r.stdout
    assert pi.calls("curl")[0].endswith("http://127.0.0.1:5000/api/auth/check")


def test_installing_again_upgrades_an_old_install(pi):
    pi.shim.write_text(OLD_SHIM)
    assert "has no login" in pi.run("status").stdout
    for _ in range(2):
        r = pi.run()
        assert r.returncode == 0, r.stderr
        assert pi.shim.read_text() == SHIM
    assert "behind the Lights login" in pi.run("status").stdout
    assert sorted(p.name for p in pi.shim.parent.iterdir()) == [
        "00-server-names-hash.conf", "qlc-wss-shim.conf", "tailscale-443.conf"]


def test_a_config_nginx_rejects_leaves_the_old_one(pi):
    pi.shim.write_text(OLD_SHIM)
    r = pi.run(NGINX_REJECTS="1")
    assert r.returncode != 0
    assert pi.shim.read_text() == OLD_SHIM
    assert "systemctl reload nginx" not in pi.calls("systemctl")
    assert not [c for c in pi.calls("tailscale") if c.startswith("tailscale serve")]


def test_script_parses():
    subprocess.run([BASH, "-n", str(SCRIPT)], check=True)
