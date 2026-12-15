"""QLC+'s web page (port 9999) has no login, so setup.sh and harden.sh close
it to the network with one shared rule (scripts/provisioning/qlc_web_guard.sh),
and `lightsctl.sh open-web` reaches it over SSH.

ufw, nft, systemctl, apt-get, ssh and curl are stubs that record what would run
on the Pi; nothing here touches this machine's firewall or any other."""
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "scripts" / "provisioning" / "qlc_web_guard.sh"
SETUP = ROOT / "scripts" / "provisioning" / "setup.sh"
HARDEN = ROOT / "scripts" / "provisioning" / "harden.sh"
QLC_SH = ROOT / "scripts" / "lib" / "qlc.sh"
BASH = shutil.which("bash")

LOG = 'echo "${0##*/} $*" >> "$STUB_LOG"'
STUBS = {
    "nft": LOG + """
case "$1 $2" in
  "-c -f") [ -z "${NFT_REJECTS:-}" ] ;;
  "list table") [ -e "$STATE/table" ] ;;
  "delete table") rm -f "$STATE/table" ;;
esac""",
    "systemctl": LOG + """
case "$1" in
  reload-or-restart) : > "$STATE/table" ;;
  disable) rm -f "$STATE/table" ;;
esac""",
    "ufw": LOG + """
if [ "$1" = status ]; then
  if [ -n "${UFW_ACTIVE:-}" ]; then echo "Status: active"; else echo "Status: inactive"; fi
fi""",
    "apt-get": LOG,
}
# Real tools the scripts need. The PATH holds only these and the stubs.
REAL = ("bash", "cat", "cp", "dirname", "grep", "mkdir", "mv", "rm", "sleep", "tr", "touch")


class FakePi:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.root = tmp_path / "root"
        self.state = tmp_path / "state"
        self.log = tmp_path / "calls.log"
        for d in (self.bin, self.root, self.state):
            d.mkdir()
        for name in REAL:
            (self.bin / name).symlink_to(BASH if name == "bash" else shutil.which(name))
        for name, body in STUBS.items():
            self.stub(name, body)

    def stub(self, name: str, body: str):
        (self.bin / name).unlink(missing_ok=True)
        (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
        (self.bin / name).chmod(0o755)

    def env(self, **extra):
        return {"PATH": str(self.bin), "HOME": str(self.tmp), "STUB_LOG": str(self.log),
                "STATE": str(self.state), **extra}

    def calls(self, *names):
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [c for c in lines if not names or c.split()[0] in names]

    def guard(self, port="9999", lan="0", **env):
        """As the scripts call it: under set -e, with `||` for the failure."""
        script = f'set -euo pipefail\n. "{GUARD}"\nqlc_web_guard "$1" "$2" || exit 7\n'
        return subprocess.run(
            [BASH, "-c", script, "guard", port, lan], capture_output=True, text=True, timeout=30,
            env=self.env(LIGHTS_ROOT=str(self.root), **env))

    @property
    def rules(self):
        return self.root / "etc/lights-pi/qlc-web-guard.nft"

    @property
    def unit(self):
        return self.root / "etc/systemd/system/lights-qlc-web-guard.service"


@pytest.fixture
def pi(tmp_path):
    return FakePi(tmp_path)


def _rule_lines(text):
    """The lines of an nft file that decide what happens to a packet."""
    return [ln.strip() for ln in text.splitlines()
            if not ln.strip().startswith("#") and re.search(r"\b(accept|drop|reject)\b", ln)]


class TestGuard:
    def test_the_exact_rules(self, pi):
        r = pi.guard()
        assert r.returncode == 0, r.stderr
        body = "\n".join(ln for ln in pi.rules.read_text().splitlines() if not ln.startswith("#"))
        assert body == (
            "table inet lights_qlc_web\n"
            "delete table inet lights_qlc_web\n"
            "table inet lights_qlc_web {\n"
            "\tchain input {\n"
            "\t\ttype filter hook input priority filter; policy accept;\n"
            '\t\tiifname != "lo" tcp dport 9999 counter reject with tcp reset\n'
            "\t}\n"
            "}")

    def test_nothing_but_that_port_is_refused(self, pi):
        """No default deny, no flush: SSH, 5000, 5001, OSC, mDNS, Tailscale and
        Art-Net/sACN are as they were."""
        assert pi.guard().returncode == 0
        text = pi.rules.read_text()
        assert _rule_lines(text) == [
            "type filter hook input priority filter; policy accept;",
            'iifname != "lo" tcp dport 9999 counter reject with tcp reset']
        assert "flush" not in text
        # inet covers IPv4 and IPv6; an ip or ip6 table would miss one.
        assert set(re.findall(r"table (\w+) ", text)) == {"inet"}
        # ufw is not installed, enabled or changed by closing the port.
        assert pi.calls("ufw") == []
        assert pi.calls("apt-get") == []

    def test_survives_a_reboot(self, pi):
        assert pi.guard().returncode == 0
        unit = pi.unit.read_text()
        assert f"ExecStart=/usr/sbin/nft -f {pi.rules}\n" in unit
        assert "Before=network-pre.target" in unit
        assert "WantedBy=sysinit.target" in unit
        # nftables.service flushes every table when it restarts or reloads.
        assert "PartOf=nftables.service" in unit
        assert "ReloadPropagatedFrom=nftables.service" in unit
        assert pi.calls("systemctl") == [
            "systemctl daemon-reload",
            "systemctl enable lights-qlc-web-guard.service",
            "systemctl reload-or-restart lights-qlc-web-guard.service"]

    def test_running_twice_changes_nothing(self, pi):
        assert pi.guard().returncode == 0
        first = (pi.rules.read_text(), pi.unit.read_text(), pi.calls())
        pi.log.unlink()
        r = pi.guard()
        assert r.returncode == 0, r.stderr
        assert (pi.rules.read_text(), pi.unit.read_text(), pi.calls()) == first
        assert sorted(p.name for p in pi.rules.parent.iterdir()) == ["qlc-web-guard.nft"]

    def test_another_port(self, pi):
        assert pi.guard(port="9898").returncode == 0
        assert "tcp dport 9898 " in pi.rules.read_text()
        assert "9999" not in pi.rules.read_text()

    @pytest.mark.parametrize("port", ["22", "0", "70000", "", "abc", "99; flush ruleset"])
    def test_a_port_it_will_not_touch(self, pi, port):
        assert pi.guard(port=port).returncode == 7
        assert not pi.rules.exists() and not pi.unit.exists()
        assert pi.calls() == []

    def test_installs_nft_when_missing(self, pi):
        nft = (pi.bin / "nft").read_text()
        (pi.bin / "nft").unlink()
        pi.stub("apt-get", LOG + f"\ncat > '{pi.bin}/nft' <<'EOF'\n{nft}EOF\n"
                f"{shutil.which('chmod')} +x '{pi.bin}/nft'")
        r = pi.guard()
        assert r.returncode == 0, r.stderr
        assert pi.calls("apt-get") == ["apt-get install -y -q nftables"]
        assert pi.rules.exists()

    def test_rules_nft_rejects_are_not_installed(self, pi):
        r = pi.guard(NFT_REJECTS="1")
        assert r.returncode == 7
        assert not pi.rules.exists() and not pi.unit.exists()
        assert not list(pi.rules.parent.iterdir())
        assert pi.calls("systemctl") == []

    def test_a_service_that_fails_is_reported(self, pi):
        pi.stub("systemctl", LOG + '\n[ "$1" != reload-or-restart ]')
        r = pi.guard()
        assert r.returncode == 7
        assert "closed to the network" not in r.stdout


class TestOptOut:
    def test_on_a_fresh_pi_nothing_is_installed(self, pi):
        r = pi.guard(lan="1")
        assert r.returncode == 0, r.stderr
        assert not pi.rules.exists() and not pi.unit.exists()
        assert pi.calls("apt-get", "systemctl") == []
        assert pi.calls("ufw") == ["ufw status"]
        assert "open to the network on 9999" in r.stdout

    def test_removes_the_rule(self, pi):
        assert pi.guard().returncode == 0
        pi.log.unlink()
        for _ in range(2):
            r = pi.guard(lan="1")
            assert r.returncode == 0, r.stderr
        assert not pi.rules.exists() and not pi.unit.exists()
        assert not (pi.state / "table").exists()
        assert pi.calls("systemctl") == [
            "systemctl disable --now lights-qlc-web-guard.service", "systemctl daemon-reload"]

    def test_tells_an_active_ufw_to_allow_it(self, pi):
        assert pi.guard(lan="1", UFW_ACTIVE="1").returncode == 0
        assert pi.calls("ufw") == ["ufw status", "ufw allow 9999/tcp comment QLC+ web UI (no login)"]


def _remote_script(pi, script, **env):
    """What *script* would run on the Pi: ssh is a stub that keeps its stdin."""
    pi.stub("ssh", 'cat > "$STATE/remote.sh"')
    r = subprocess.run(
        [BASH, str(script)], capture_output=True, text=True, timeout=30,
        env={**pi.env(PI_HOST="pi.test", PI_USER="pi", **env),
             "PATH": f"{pi.bin}:/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    remote = (pi.state / "remote.sh").read_text()
    subprocess.run([BASH, "-n", str(pi.state / "remote.sh")], check=True)
    return remote


def _guard_body():
    return GUARD.read_text().rstrip("\n")


class TestBaseSetup:
    def test_closes_the_port_before_qlc_starts(self, pi):
        remote = _remote_script(pi, SETUP)
        assert _guard_body() in remote  # shared, not copied
        call = remote.index('qlc_web_guard "9999" "0" || QLC_GUARD_FAILED=1')
        assert call < remote.index("systemctl restart qlcplus-web.service || true")
        assert re.search(r"apt-get install -y avahi-daemon .* nftables\n", remote)
        assert 'if [[ "${QLC_GUARD_FAILED}" == "1" ]]; then' in remote

    def test_turns_on_no_firewall(self, pi):
        """Base setup must not put a default deny in front of what works."""
        remote = _remote_script(pi, SETUP)
        rest = remote.replace(_guard_body(), "")
        assert not re.search(r"^\s*ufw\b", rest, re.MULTILINE)
        assert "default deny" not in rest and "iptables" not in rest

    def test_opt_out_and_port(self, pi):
        remote = _remote_script(pi, SETUP, QLC_WEB_LAN="1", QLC_PORT="9898")
        assert 'qlc_web_guard "9898" "1" || QLC_GUARD_FAILED=1' in remote


class TestHarden:
    def _run(self, pi, **env):
        """Run harden's remote half here, with /etc and /boot moved under tmp."""
        remote = _remote_script(pi, HARDEN, **env)
        assert _guard_body() in remote
        for name in ("sed", "udevadm", "dpkg-reconfigure"):
            pi.stub(name, LOG)
        etc = pi.root / "etc"
        for d in ("ufw", "systemd", "udev/rules.d"):
            (etc / d).mkdir(parents=True, exist_ok=True)
        (etc / "ufw/before.rules").touch()
        (etc / "systemd/system.conf").write_text("#RuntimeWatchdogSec=0\n")
        remote = remote.replace("/etc/", f"{etc}/").replace("/boot/", f"{pi.root}/boot/")
        pi.log.unlink(missing_ok=True)
        r = subprocess.run([BASH, "-s"], input=remote, capture_output=True, text=True, timeout=30,
                           env=pi.env(DEBIAN_FRONTEND="noninteractive"))
        assert r.returncode == 0, r.stdout + r.stderr
        return r

    def test_exact_firewall_calls_and_ssh_is_never_blocked(self, pi):
        self._run(pi)
        first = pi.calls("ufw")
        assert first == [
            "ufw default deny incoming",
            "ufw default allow outgoing",
            "ufw allow 22/tcp comment SSH",
            "ufw allow 5353/udp comment mDNS (Avahi - lights.local)",
            "ufw allow 80/tcp comment HTTP landing page",
            "ufw allow 443/tcp comment HTTPS (nginx)",
            "ufw allow 5000/tcp comment Control Server",
            "ufw allow 8000/udp comment OSC (TouchOSC, QLab)",
            "ufw delete allow 9999/tcp",
            "ufw --force enable",
            "ufw status verbose"]
        assert first.index("ufw allow 22/tcp comment SSH") < first.index("ufw --force enable")
        assert _rule_lines(pi.rules.read_text())[-1].startswith('iifname != "lo" tcp dport 9999 ')
        self._run(pi)
        assert pi.calls("ufw") == first

    def test_opt_out(self, pi):
        self._run(pi, QLC_WEB_LAN="1")
        assert "ufw allow 9999/tcp comment QLC+ web UI (no login)" in pi.calls("ufw")
        assert "ufw delete allow 9999/tcp" not in pi.calls("ufw")
        assert not pi.rules.exists()

    def test_a_failed_rule_does_not_stop_hardening(self, pi):
        pi.stub("nft", LOG + "\nexit 1")
        r = self._run(pi)
        assert "WARNING: the rule for QLC+'s web port failed" in r.stdout
        assert "udevadm trigger" in pi.calls("udevadm")


class TestQlcWebCommand:
    def _run(self, pi, *args):
        pi.stub("ssh", 'echo "ssh $*" >> "$STUB_LOG"; cat > "$STATE/remote.sh"')
        r = subprocess.run(
            [BASH, str(ROOT / "lightsctl.sh"), "qlc-web", *args], capture_output=True, text=True,
            timeout=30, env={**pi.env(PI_HOST="pi.test", PI_USER="pi", QLC_PORT="9999"),
                             "PATH": f"{pi.bin}:/usr/bin:/bin"})
        return r

    @pytest.mark.parametrize("arg,lan", [("close", "0"), ("open", "1")])
    def test_sends_only_the_rule(self, pi, arg, lan):
        r = self._run(pi, arg)
        assert r.returncode == 0, r.stderr
        sent = (pi.state / "remote.sh").read_text()
        assert sent == f"set -euo pipefail\n{GUARD.read_text()}qlc_web_guard 9999 {lan}\n"
        assert pi.calls("ssh")[0].endswith("pi@pi.test sudo bash -s")

    @pytest.mark.parametrize("nft_exit,says", [(0, "closed to the network"), (1, "qlc-web close")])
    def test_status(self, pi, nft_exit, says):
        pi.stub("ssh", f'echo "ssh $*" >> "$STUB_LOG"; exit {nft_exit}')
        r = subprocess.run(
            [BASH, str(ROOT / "lightsctl.sh"), "qlc-web"], capture_output=True, text=True, timeout=30,
            env={**pi.env(PI_HOST="pi.test", PI_USER="pi"), "PATH": f"{pi.bin}:/usr/bin:/bin"})
        assert r.returncode == 0, r.stderr
        assert says in r.stdout
        assert pi.calls("ssh")[0].endswith("sudo nft list table inet lights_qlc_web")

    def test_status_without_a_connection_claims_nothing(self, pi):
        pi.stub("ssh", "exit 255")
        r = subprocess.run(
            [BASH, str(ROOT / "lightsctl.sh"), "qlc-web"], capture_output=True, text=True, timeout=30,
            env={**pi.env(PI_HOST="pi.test", PI_USER="pi"), "PATH": f"{pi.bin}:/usr/bin:/bin"})
        assert r.returncode == 1
        assert "Couldn't reach pi.test" in r.stderr
        assert "open" not in r.stdout

    def test_unknown_argument(self, pi):
        r = self._run(pi, "shut")
        assert r.returncode == 2
        assert pi.calls("ssh") == []


class TestOpenWeb:
    def _run(self, pi, curl: str, ssh: str):
        pi.stub("curl", curl)
        pi.stub("ssh", ssh)
        pi.stub("open", LOG)
        script = (f'set -euo pipefail\n. "{QLC_SH}"\nSSH_OPTIONS=(-o ConnectTimeout=10)\n'
                  "PI_HOST=pi.test PI_USER=pi PI_HOSTNAME=lights QLC_PORT=9999\nqlc_open_web\n")
        return subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=30,
                              env=pi.env())

    def test_left_open_it_goes_straight_there(self, pi):
        r = self._run(pi, curl="exit 0", ssh=LOG)
        assert r.returncode == 0, r.stderr
        assert pi.calls("ssh") == []
        assert pi.calls("open") == ["open http://lights.local:9999"]

    def test_closed_it_forwards_the_port_over_ssh(self, pi):
        r = self._run(
            pi,
            # Refused on the network; the forwarded port answers once ssh is up.
            curl='case "$*" in *pi.test*) exit 7 ;; *) [ -e "$STATE/up" ] ;; esac',
            ssh=LOG + '\n: > "$STATE/up"\nsleep 1')
        assert r.returncode == 0, r.stderr
        assert pi.calls("ssh") == [
            "ssh -o ConnectTimeout=10 -o ExitOnForwardFailure=yes -N "
            "-L 127.0.0.1:9999:127.0.0.1:9999 pi@pi.test"]
        assert pi.calls("open") == ["open http://localhost:9999"]

    def test_ctrl_c_takes_the_tunnel_down(self, pi):
        """A script's background job ignores SIGINT, so open-web has to end it."""
        pi.stub("curl", 'case "$*" in *pi.test*) exit 7 ;; *) exit 0 ;; esac')
        pi.stub("ssh", f'echo $$ > "$STATE/ssh.pid"\nexec {shutil.which("sleep")} 30')
        pi.stub("open", LOG)
        script = (f'set -euo pipefail\n. "{QLC_SH}"\nPI_HOST=pi.test PI_USER=pi '
                  "PI_HOSTNAME=lights QLC_PORT=9999\nqlc_open_web\n")
        proc = subprocess.Popen(
            [BASH, "-c", script], env=pi.env(), start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            # A test runner that ignores SIGINT would pass that on, and bash
            # can't trap a signal it started with ignored.
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        pid_file = pi.state / "ssh.pid"
        _wait_for(lambda: pi.calls("open") and pid_file.exists() and pid_file.read_text().strip())
        tunnel = int(pid_file.read_text())
        os.killpg(proc.pid, signal.SIGINT)  # what the terminal does on Ctrl-C
        proc.wait(timeout=10)
        _wait_for(lambda: not _running(tunnel))

    def test_a_tunnel_that_cannot_start(self, pi):
        r = self._run(pi, curl="exit 7", ssh="exit 255")
        assert r.returncode == 1
        assert "QLC_TUNNEL_PORT" in r.stderr
        assert pi.calls("open") == []


def _wait_for(condition, seconds=10):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.05)


def _running(pid: int) -> bool:
    """A killed process its new parent hasn't reaped yet (a zombie, as under a
    container's idle PID 1) doesn't count."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0] != "Z"
    except FileNotFoundError:  # no /proc (macOS), or gone since the kill above
        return not Path("/proc").is_dir()


@pytest.mark.parametrize("script", [GUARD, SETUP, HARDEN, QLC_SH, ROOT / "lightsctl.sh"])
def test_script_parses(script):
    subprocess.run([BASH, "-n", str(script)], check=True)
    assert os.access(script, os.R_OK)


LANDING_JS = """
const fs = require('fs');
const page = fs.readFileSync(0, 'utf8');
const script = page.slice(page.lastIndexOf('<script>') + 8, page.lastIndexOf('</script>'));
const out = [];
for (const [host, lan] of [['lights.local', '0'], ['lights.local', '1'], ['pi.tail.ts.net', '0']]) {
  const links = { controlLink: { style: {} }, qlcLink: { style: {} } };
  new Function('location', 'document', script.replaceAll('__QLC_WEB_LAN__', lan))(
    { hostname: host }, { getElementById: id => links[id] });
  out.push([host, lan, links.qlcLink.style.display || 'shown']);
}
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_landing_page_hides_the_qlc_button_on_a_closed_port():
    r = subprocess.run(
        [shutil.which("node"), "-e", LANDING_JS], input=(ROOT / "landing/index.html").read_text(),
        capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(r.stdout) == [
        ["lights.local", "0", "none"], ["lights.local", "1", "shown"],
        ["pi.tail.ts.net", "0", "shown"]]
