"""Tests for shared-password auth (issue #25)."""
import os
import sys
from pathlib import Path

import pytest

# Ensure control-server/ is on path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import _is_auth_exempt, _login_rate_check, _rate_limit_key, _verify_password

# ---------------------------------------------------------------------------
# _verify_password — pure
# ---------------------------------------------------------------------------


class TestVerifyPassword:
    def test_match(self):
        assert _verify_password("secret", "secret") is True

    def test_mismatch(self):
        assert _verify_password("wrong", "secret") is False

    def test_none_expected_is_open_mode_never_matches(self):
        assert _verify_password("secret", None) is False

    def test_empty_expected_never_matches(self):
        assert _verify_password("secret", "") is False


# ---------------------------------------------------------------------------
# _is_auth_exempt — pure
# ---------------------------------------------------------------------------


class TestIsAuthExempt:
    @pytest.mark.parametrize(
        "path",
        [
            "/login",
            "/healthz",
            "/manifest.json",
            "/icon.svg",
            "/sw.js",
            "/logo",
            "/static/app.js",
        ],
    )
    def test_exempt_paths(self, path):
        assert _is_auth_exempt(path) is True

    @pytest.mark.parametrize("path", ["/", "/api/status", "/api/blackout", "/logout"])
    def test_guarded_paths(self, path):
        assert _is_auth_exempt(path) is False


# ---------------------------------------------------------------------------
# _login_rate_check — pure, injected state + clock
# ---------------------------------------------------------------------------


class TestLoginRateCheck:
    def test_allows_under_limit(self):
        state = {"1.2.3.4": [0, 1, 2, 3]}
        allowed, retry_after = _login_rate_check(state, "1.2.3.4", now=4)
        assert allowed is True
        assert retry_after == 0

    def test_unknown_ip_allowed(self):
        allowed, retry_after = _login_rate_check({}, "9.9.9.9", now=100)
        assert allowed is True
        assert retry_after == 0

    def test_fifth_failure_locks(self):
        state = {"1.2.3.4": [10, 20, 30, 40, 50]}
        allowed, retry_after = _login_rate_check(state, "1.2.3.4", now=50)
        assert allowed is False
        assert retry_after == 20

    def test_unlocks_after_60s(self):
        state = {"1.2.3.4": [10, 20, 30, 40, 50]}
        allowed, retry_after = _login_rate_check(state, "1.2.3.4", now=70)
        assert allowed is True
        assert retry_after == 0

    def test_lockout_is_per_ip(self):
        state = {"1.2.3.4": [10, 20, 30, 40, 50]}
        allowed, retry_after = _login_rate_check(state, "5.6.7.8", now=50)
        assert allowed is True
        assert retry_after == 0


class TestRateLimitKey:
    def test_remote_peer_keyed_by_address(self):
        assert _rate_limit_key("10.0.0.5", None) == "10.0.0.5"

    def test_remote_peer_cannot_pick_its_key_with_xff(self):
        assert _rate_limit_key("10.0.0.5", "1.1.1.1") == "10.0.0.5"

    def test_local_process_without_xff(self):
        # The MCP server and other processes on the Pi.
        assert _rate_limit_key("127.0.0.1", None) == "local"
        assert _rate_limit_key("::1", "") == "local"

    def test_proxied_request_keyed_by_client(self):
        # tailscale serve → 127.0.0.1:5000 with X-Forwarded-For.
        assert _rate_limit_key("127.0.0.1", "100.64.0.9") == "fwd:100.64.0.9"

    def test_proxied_uses_last_hop_not_client_supplied(self):
        # A client can prepend anything; the proxy appends the real address.
        assert _rate_limit_key("127.0.0.1", "6.6.6.6, 100.64.0.9") == "fwd:100.64.0.9"

    def test_lightsctl_is_counted_apart_from_other_local_callers(self):
        """Both call from the Pi's loopback: wrong passwords typed into the
        CLI must not lock the MCP server out (#453)."""
        assert _rate_limit_key("127.0.0.1", None, "lightsctl") == "local:lightsctl"
        assert _rate_limit_key("127.0.0.1", None, " LightsCtl ") == "local:lightsctl"
        assert _rate_limit_key("127.0.0.1", None, None) == "local"

    def test_the_client_name_buys_nothing_else(self):
        # An unknown name, a remote peer and a proxied visitor keep their own key.
        assert _rate_limit_key("127.0.0.1", None, "anything-else") == "local"
        assert _rate_limit_key("10.0.0.5", None, "lightsctl") == "10.0.0.5"
        assert _rate_limit_key("127.0.0.1", "100.64.0.9", "lightsctl") == "fwd:100.64.0.9"

    def test_garbage_address(self):
        assert _rate_limit_key(None, None) == "unknown"
        assert _rate_limit_key("not-an-ip", "1.2.3.4") == "not-an-ip"


# ---------------------------------------------------------------------------
# Flask integration — LIGHTS_PASSWORD set (auth enforced)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def auth_client():
    """Flask test client with LIGHTS_PASSWORD set."""
    os.environ["LIGHTS_PASSWORD"] = "test-pw-123"
    import importlib

    import app as _app_module
    importlib.reload(_app_module)
    _app_module.app.config["TESTING"] = True
    with _app_module.app.test_client() as client:
        yield client
    # Cleanup — reload with the env cleared so later test modules see open mode.
    os.environ.pop("LIGHTS_PASSWORD", None)
    importlib.reload(_app_module)


class TestAuthIntegrationFlow:
    def test_full_auth_flow(self, auth_client):
        # Unauthenticated JSON API access is blocked with 401.
        r_api = auth_client.get("/api/status")
        assert r_api.status_code == 401

        # Unauthenticated browser navigation redirects to /login.
        r_nav = auth_client.get("/", follow_redirects=False)
        assert r_nav.status_code == 302
        assert r_nav.headers["Location"].endswith("/login")

        # /healthz stays reachable even while unauthenticated (watchdog).
        r_health = auth_client.get("/healthz")
        assert r_health.status_code in (200, 503)

        # GET /login renders the form.
        r_form = auth_client.get("/login")
        assert r_form.status_code == 200

        # Wrong password is rejected.
        r_wrong = auth_client.post("/login", data={"password": "wrong"})
        assert r_wrong.status_code == 401

        # Correct password sets the session cookie and redirects home.
        r_ok = auth_client.post(
            "/login", data={"password": "test-pw-123"}, follow_redirects=False
        )
        assert r_ok.status_code == 302
        assert r_ok.headers["Location"] == "/"

        # Now authenticated.
        r_status = auth_client.get("/api/status")
        assert r_status.status_code == 200

        # Logout clears the session; guarded routes are blocked again.
        auth_client.post("/logout")
        r_after_logout = auth_client.get("/api/status")
        assert r_after_logout.status_code == 401


class TestLoginRateLimitIntegration:
    def test_lockout_after_five_failures(self, auth_client):
        import app as _app_module

        _app_module._LOGIN_ATTEMPTS.clear()
        for _ in range(5):
            r = auth_client.post("/login", data={"password": "wrong"})
            assert r.status_code == 401
        r_locked = auth_client.post("/login", data={"password": "wrong"})
        assert r_locked.status_code == 429
        _app_module._LOGIN_ATTEMPTS.clear()

    def test_proxied_lockout_does_not_block_local_mcp(self, auth_client):
        """Five wrong passwords over Tailscale HTTPS (loopback + XFF) lock that
        visitor out, but the MCP server on loopback keeps working."""
        import app as _app_module

        _app_module._LOGIN_ATTEMPTS.clear()
        proxied = {"X-Forwarded-For": "100.64.0.9"}
        for _ in range(5):
            r = auth_client.post("/login", data={"password": "wrong"}, headers=proxied)
            assert r.status_code == 401
        assert auth_client.post(
            "/login", data={"password": "wrong"}, headers=proxied
        ).status_code == 429
        # Another tailnet device is unaffected.
        assert auth_client.post(
            "/login", data={"password": "wrong"}, headers={"X-Forwarded-For": "100.64.0.10"}
        ).status_code == 401
        # The MCP server (loopback, no XFF) still gets in with its token.
        r_mcp = auth_client.get(
            "/api/status", headers={"Authorization": "Bearer test-pw-123"}
        )
        assert r_mcp.status_code == 200
        _app_module._LOGIN_ATTEMPTS.clear()


# ---------------------------------------------------------------------------
# Flask integration — LIGHTS_PASSWORD unset (open mode, backwards compat)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def open_client():
    """Flask test client with LIGHTS_PASSWORD unset — everything open."""
    os.environ.pop("LIGHTS_PASSWORD", None)
    import importlib

    import app as _app_module
    importlib.reload(_app_module)
    _app_module.app.config["TESTING"] = True
    with _app_module.app.test_client() as client:
        yield client
    importlib.reload(_app_module)


class TestOpenModeBackCompat:
    def test_status_reachable_without_login(self, open_client):
        r = open_client.get("/api/status")
        assert r.status_code == 200

    def test_index_reachable_without_login(self, open_client):
        r = open_client.get("/")
        assert r.status_code == 200

    def test_login_route_redirects_home(self, open_client):
        r = open_client.get("/login", follow_redirects=False)
        assert r.status_code == 302
        assert r.headers["Location"] == "/"
