"""Host allowlist (DNS rebinding), cross-site write refusal (CSRF) and
password-bound sessions."""
import importlib
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import (  # noqa: E402
    _host_allowed,
    _parse_allowed_hosts,
    _password_tag,
    _session_authed,
    _split_host,
    _write_origin_allowed,
)

ORIGINS = ["http://lights.local", "http://lights.local:5000", "https://stage.tail1.ts.net:5443"]


class TestSplitHost:
    @pytest.mark.parametrize("raw,expected", [
        ("lights.local:5000", ("lights.local", "5000")),
        ("Lights.Local", ("lights.local", "")),
        ("[::1]:5000", ("::1", "5000")),
        ("[fd7a::1]", ("fd7a::1", "")),
        ("fe80::1", ("fe80::1", "")),
        ("", ("", "")),
        (None, ("", "")),
    ])
    def test_split(self, raw, expected):
        assert _split_host(raw) == expected


class TestHostAllowed:
    @pytest.mark.parametrize("host", [
        "lights.local", "lights.local:5000", "lights.local.", "LIGHTS.LOCAL:5000",
        "localhost", "localhost:5000", "127.0.0.1:5000", "192.168.1.40:5000",
        "[::1]:5000", "[fd7a:115c:a1e0::7233:be4e]:5443", "100.124.190.77",
        "lights", "lights:5000",                      # single-label router DNS
        "pi.lan", "pi.home", "pi.home.arpa", "pi.internal", "pi.localdomain",
        "stage.tail1.ts.net:5443",
    ])
    def test_local_names(self, host):
        assert _host_allowed(host) is True

    @pytest.mark.parametrize("host", [
        "attacker.example", "attacker.example:5000", "lights.local.attacker.example",
        "evil.com", "", None,
    ])
    def test_public_names_refused(self, host):
        assert _host_allowed(host) is False

    def test_extra_names(self):
        extra = _parse_allowed_hosts("lights.church.org, other.example:8080", None)
        assert _host_allowed("lights.church.org:5000", extra) is True
        assert _host_allowed("other.example", extra) is True
        assert _host_allowed("evil.com", extra) is False

    def test_star_turns_the_check_off(self):
        assert _host_allowed("anything.example", _parse_allowed_hosts("*")) is True


class TestParseAllowedHosts:
    def test_mixed_separators_ports_and_empties(self):
        assert _parse_allowed_hosts("a.example:5000 b.example,,C.Example.", "", None) == {
            "a.example", "b.example", "c.example"}


class TestWriteOriginAllowed:
    def call(self, method="POST", origin=None, site=None, host="lights.local:5000",
             fwd=None, loopback=False):
        return _write_origin_allowed(method, origin, site, host, fwd, loopback, ORIGINS)

    @pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "get"])
    def test_reads_always_pass(self, method):
        assert self.call(method=method, origin="https://evil.com", site="cross-site") is True

    def test_program_without_origin(self):
        assert self.call(origin=None) is True

    def test_same_origin(self):
        assert self.call(origin="http://lights.local:5000") is True

    def test_same_host_default_port(self):
        assert self.call(origin="http://lights.local", host="lights.local") is True
        assert self.call(origin="https://lights.local:443", host="lights.local") is True

    def test_configured_origin(self):
        assert self.call(origin="https://stage.tail1.ts.net:5443", host="127.0.0.1:5000") is True

    def test_proxy_forwarded_host_from_loopback(self):
        assert self.call(origin="https://pi.tail9.ts.net:5443", host="127.0.0.1:5000",
                         fwd="pi.tail9.ts.net:5443", loopback=True) is True

    def test_forwarded_host_ignored_from_lan_peer(self):
        assert self.call(origin="https://evil.com", host="lights.local:5000",
                         fwd="evil.com", loopback=False) is False

    def test_cross_site_origin_refused(self):
        assert self.call(origin="https://evil.com") is False

    def test_other_lan_port_refused(self):
        # A page on the same Pi but another port (QLC+'s :9999) is another origin.
        assert self.call(origin="http://lights.local:9999") is False

    def test_null_origin_refused(self):
        assert self.call(origin="null") is False

    def test_sec_fetch_site_cross_site_refused_without_origin(self):
        assert self.call(origin=None, site="cross-site") is False

    def test_sec_fetch_site_same_site_passes(self):
        assert self.call(origin="http://lights.local:5000", site="same-origin") is True


class TestPasswordTag:
    def test_open_mode_has_no_tag(self):
        assert _password_tag(None, "k") is None
        assert _password_tag("", "k") is None

    def test_changes_with_password_and_secret(self):
        a = _password_tag("pw1", "secret")
        assert a == _password_tag("pw1", "secret")
        assert a != _password_tag("pw2", "secret")
        assert a != _password_tag("pw1", "other-secret")
        assert "pw1" not in a

    def test_session_authed(self):
        tag = _password_tag("pw1", "secret")
        assert _session_authed({"authed": True, "pw": tag}, tag) is True
        assert _session_authed({"authed": True}, tag) is False          # pre-upgrade cookie
        assert _session_authed({"authed": True, "pw": tag}, _password_tag("pw2", "secret")) is False
        assert _session_authed({"pw": tag}, tag) is False
        assert _session_authed({"authed": True, "pw": tag}, None) is False


# ---------------------------------------------------------------------------
# Flask integration
# ---------------------------------------------------------------------------


def _reload_app(password=None):
    if password is None:
        os.environ.pop("LIGHTS_PASSWORD", None)
    else:
        os.environ["LIGHTS_PASSWORD"] = password
    import app as _app_module
    importlib.reload(_app_module)
    _app_module.app.config["TESTING"] = True
    return _app_module


@pytest.fixture(scope="module")
def open_app():
    mod = _reload_app(None)
    yield mod
    _reload_app(None)


@pytest.fixture(scope="module")
def password_app():
    mod = _reload_app("guard-pw-1")
    yield mod
    _reload_app(None)


class TestOpenModeGuards:
    def test_unknown_host_gets_421(self, open_app):
        with open_app.app.test_client() as c:
            r = c.get("/api/status", headers={"Host": "attacker.example:5000"})
            assert r.status_code == 421
            assert b"LIGHTS_ALLOWED_HOSTS" in r.data

    def test_local_host_passes(self, open_app):
        with open_app.app.test_client() as c:
            assert c.get("/api/status", headers={"Host": "lights.local:5000"}).status_code == 200

    def test_cross_site_form_post_refused(self, open_app):
        # A plain form post from another site: the case that blacked out a rig.
        with open_app.app.test_client() as c:
            r = c.post("/api/blackout", data="x=1",
                       headers={"Origin": "https://evil.example",
                                "Content-Type": "application/x-www-form-urlencoded"})
            assert r.status_code == 403

    def test_same_origin_write_passes_the_guard(self, open_app):
        # /logout has no side effects in open mode; it just redirects.
        with open_app.app.test_client() as c:
            r = c.post("/logout", headers={"Origin": "http://localhost"})
            assert r.status_code == 302

    def test_program_write_without_origin_passes_the_guard(self, open_app):
        with open_app.app.test_client() as c:
            assert c.post("/logout").status_code == 302

    def test_auth_check_open_mode(self, open_app):
        with open_app.app.test_client() as c:
            assert c.get("/api/auth/check").status_code == 204


class TestPasswordModeSessions:
    def test_auth_check_needs_login(self, password_app):
        with password_app.app.test_client() as c:
            assert c.get("/api/auth/check").status_code == 401
            c.post("/login", data={"password": "guard-pw-1"})
            assert c.get("/api/auth/check").status_code == 204

    def test_session_ends_when_password_changes(self, password_app):
        with password_app.app.test_client() as c:
            c.post("/login", data={"password": "guard-pw-1"})
            assert c.get("/api/status").status_code == 200
            old = password_app._PASSWORD_TAG
            try:
                # What a restart with a new LIGHTS_PASSWORD (same secret key) does.
                password_app._PASSWORD_TAG = password_app._password_tag(
                    "guard-pw-2", password_app.app.config["SECRET_KEY"])
                assert c.get("/api/status").status_code == 401
            finally:
                password_app._PASSWORD_TAG = old

    def test_pre_upgrade_cookie_without_tag_is_signed_out(self, password_app):
        with password_app.app.test_client() as c:
            with c.session_transaction() as sess:
                sess["authed"] = True
            assert c.get("/api/status").status_code == 401
