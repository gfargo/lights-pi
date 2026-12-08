"""Host check (DNS rebinding) on the MCP server's /mcp endpoint."""
import app as control_app
import pytest
import server as mcp_module
from starlette.testclient import TestClient

HOSTS = [
    "lights.local", "lights.local:5001", "LIGHTS.LOCAL.", "localhost:5001",
    "127.0.0.1:5001", "192.168.1.40", "[::1]:5001", "[fd7a:115c:a1e0::1]:5001",
    "lights", "pi.lan", "pi.home.arpa", "stage.tail1.ts.net",
    "attacker.example", "attacker.example:5001", "lights.local.attacker.example",
    "evil.com", "", None,
]


@pytest.mark.parametrize("host", HOSTS)
def test_same_rules_as_the_control_server(host):
    # Two copies (separate venvs); this keeps them in step.
    assert mcp_module._host_allowed(host) == control_app._host_allowed(host)
    extra = mcp_module._parse_allowed_hosts("lights.church.org, b.example:8080", "evil.com")
    assert extra == control_app._parse_allowed_hosts("lights.church.org, b.example:8080", "evil.com")
    assert mcp_module._host_allowed(host, extra) == control_app._host_allowed(host, extra)


def _client(token="", extra=frozenset()):
    # No `with`: the lifespan (session manager) isn't needed for answers the
    # middleware gives itself.
    return TestClient(mcp_module.build_http_app(token=token, extra_hosts=extra),
                      base_url="http://lights.local:5001")


class TestHostCheckMiddleware:
    def test_unknown_host_gets_421_before_auth(self):
        r = _client(token="sekrit").post("/mcp", json={}, headers={"Host": "attacker.example:5001"})
        assert r.status_code == 421
        assert "LIGHTS_ALLOWED_HOSTS" in r.json()["error"]

    def test_local_host_reaches_the_bearer_gate(self):
        r = _client(token="sekrit").post("/mcp", json={}, headers={"Host": "lights.local:5001"})
        assert r.status_code == 401

    def test_configured_name_allowed(self):
        c = _client(token="sekrit", extra=mcp_module._parse_allowed_hosts("lights.church.org"))
        assert c.post("/mcp", json={}, headers={"Host": "lights.church.org"}).status_code == 401

    def test_star_turns_it_off(self):
        c = _client(token="sekrit", extra=frozenset({"*"}))
        assert c.post("/mcp", json={}, headers={"Host": "anything.example"}).status_code == 401

    def test_open_mode_still_checks_the_host(self):
        r = _client(token="").post("/mcp", json={}, headers={"Host": "attacker.example"})
        assert r.status_code == 421
