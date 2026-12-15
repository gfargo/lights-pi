"""MCP and chat tools with LIGHTS_PASSWORD set (#171), error bodies and
quoted names (#172), update_scene's default (#173) and the chat catalog
(#174).

The password is set by patching ``app.LIGHTS_PASSWORD`` (read on every
request by ``_require_auth``) rather than reloading the module, so the
patched_app fixture's redirected paths stay in place.
"""
import asyncio
import inspect

import httpx
import pytest
from werkzeug.exceptions import MethodNotAllowed, NotFound

PASSWORD = "test-pw-171"


@pytest.fixture
def password_app(patched_app, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "LIGHTS_PASSWORD", PASSWORD)
    # Wrong-token attempts share the login form's per-IP record.
    monkeypatch.setattr(app_module, "_LOGIN_ATTEMPTS", {})
    flask_app, recorded = patched_app
    flask_app.config["TESTING"] = True
    return app_module, flask_app, recorded


# ---------------------------------------------------------------------------
# _bearer_matches — pure
# ---------------------------------------------------------------------------

class TestBearerMatches:
    def test_correct_token(self):
        from app import _bearer_matches
        assert _bearer_matches(f"Bearer {PASSWORD}", PASSWORD) is True

    def test_scheme_is_case_insensitive(self):
        from app import _bearer_matches
        assert _bearer_matches(f"bearer {PASSWORD}", PASSWORD) is True

    @pytest.mark.parametrize("header", [
        None, "", "Bearer", "Bearer ", "Bearer wrong", f"Basic {PASSWORD}", PASSWORD,
        f"Bearer {PASSWORD}x", "Bearer é",
    ])
    def test_rejected(self, header):
        from app import _bearer_matches
        assert _bearer_matches(header, PASSWORD) is False

    def test_open_mode_never_matches(self):
        from app import _bearer_matches
        assert _bearer_matches("Bearer anything", None) is False
        assert _bearer_matches("Bearer ", "") is False


# ---------------------------------------------------------------------------
# The gate itself
# ---------------------------------------------------------------------------

class TestRequireAuthWithBearer:
    def test_browser_without_session_gets_401(self, password_app):
        _, flask_app, _ = password_app
        with flask_app.test_client() as client:
            assert client.get("/api/status").status_code == 401
            assert client.get("/", follow_redirects=False).status_code == 302

    def test_correct_bearer_is_let_through(self, password_app):
        _, flask_app, _ = password_app
        with flask_app.test_client() as client:
            r = client.get("/api/fixtures", headers={"Authorization": f"Bearer {PASSWORD}"})
            assert r.status_code == 200
            assert len(r.get_json()["fixtures"]) == 2

    def test_wrong_bearer_gets_401(self, password_app):
        _, flask_app, _ = password_app
        with flask_app.test_client() as client:
            r = client.get("/api/fixtures", headers={"Authorization": "Bearer nope"})
            assert r.status_code == 401
            r = client.post("/api/blackout", json={}, headers={"Authorization": "Bearer nope"})
            assert r.status_code == 401

    def test_bearer_does_not_create_a_session(self, password_app):
        _, flask_app, _ = password_app
        with flask_app.test_client() as client:
            client.get("/api/status", headers={"Authorization": f"Bearer {PASSWORD}"})
            assert client.get("/api/status").status_code == 401


class TestBearerRateLimit:
    """Wrong bearer tokens share the login form's per-IP lockout."""

    ATTACKER = {"REMOTE_ADDR": "10.0.0.66"}
    OTHER = {"REMOTE_ADDR": "10.0.0.7"}

    @staticmethod
    def _get(client, token, environ):
        return client.get("/api/status", headers={"Authorization": f"Bearer {token}"},
                          environ_base=environ)

    def _lock_out(self, app_module, client):
        for _ in range(app_module._LOGIN_MAX_ATTEMPTS):
            assert self._get(client, "wrong", self.ATTACKER).status_code == 401

    def test_wrong_tokens_lead_to_429(self, password_app):
        app_module, flask_app, _ = password_app
        with flask_app.test_client() as client:
            self._lock_out(app_module, client)
            r = self._get(client, "wrong", self.ATTACKER)
            assert r.status_code == 429
            assert int(r.headers["Retry-After"]) >= 1
            assert r.get_json()["error"] == "too many failed attempts"
            # Locked out even with the right token, so guessing can't continue.
            assert self._get(client, PASSWORD, self.ATTACKER).status_code == 429

    def test_correct_token_from_another_ip_still_works(self, password_app):
        app_module, flask_app, _ = password_app
        with flask_app.test_client() as client:
            self._lock_out(app_module, client)
            assert self._get(client, PASSWORD, self.OTHER).status_code == 200

    def test_lockout_expires(self, password_app, monkeypatch):
        app_module, flask_app, _ = password_app
        clock = [1_000_000.0]
        monkeypatch.setattr(app_module.time, "time", lambda: clock[0])
        with flask_app.test_client() as client:
            self._lock_out(app_module, client)
            assert self._get(client, PASSWORD, self.ATTACKER).status_code == 429
            clock[0] += app_module._LOGIN_LOCKOUT_S + 1
            assert self._get(client, PASSWORD, self.ATTACKER).status_code == 200

    def test_requests_without_bearer_are_not_counted(self, password_app):
        app_module, flask_app, _ = password_app
        with flask_app.test_client() as client:
            for _ in range(app_module._LOGIN_MAX_ATTEMPTS + 2):
                assert client.get("/api/status", environ_base=self.ATTACKER).status_code == 401
        assert app_module._LOGIN_ATTEMPTS == {}

    def test_call_self_is_not_counted_or_locked(self, password_app):
        app_module, _, _ = password_app
        # Lock out loopback, where the test client's requests come from.
        app_module._LOGIN_ATTEMPTS["127.0.0.1"] = [app_module.time.time()] * app_module._LOGIN_MAX_ATTEMPTS
        result = app_module._call_self("GET", "/api/fixtures")
        assert len(result["fixtures"]) == 2
        assert len(app_module._LOGIN_ATTEMPTS["127.0.0.1"]) == app_module._LOGIN_MAX_ATTEMPTS

    def test_outside_request_cannot_claim_internal(self, password_app):
        app_module, flask_app, _ = password_app
        with flask_app.test_client() as client:
            r = client.get("/api/status", headers={
                "Authorization": "Bearer wrong",
                "lights_pi.internal_call": "1",
                "X-Lights-Pi-Internal-Call": "1",
            }, environ_base=self.ATTACKER)
            assert r.status_code == 401
        assert len(app_module._LOGIN_ATTEMPTS[self.ATTACKER["REMOTE_ADDR"]]) == 1


# ---------------------------------------------------------------------------
# In-app chat: _call_self and the tool handlers
# ---------------------------------------------------------------------------

class TestChatToolsWithPassword:
    def test_call_self_is_authorised(self, password_app):
        app_module, _, _ = password_app
        result = app_module._call_self("GET", "/api/fixtures")
        assert len(result["fixtures"]) == 2

    def test_chat_write_tool_reaches_the_rig(self, password_app):
        app_module, _, recorded = password_app
        tools = {t["name"]: t for t in app_module._build_chat_tools()}
        recorded.clear()
        result = tools["blackout"]["handler"]({})
        assert result.get("success") is True
        assert any(cmd.startswith("CH|") for cmd in recorded)

    def test_call_self_does_not_open_the_gate_for_others(self, password_app):
        app_module, flask_app, _ = password_app
        app_module._call_self("GET", "/api/status")
        with flask_app.test_client() as client:
            assert client.get("/api/status").status_code == 401


# ---------------------------------------------------------------------------
# MCP server → control server
# ---------------------------------------------------------------------------

def _mcp_client_for(flask_app, mcp_module, headers):
    transport = httpx.WSGITransport(app=flask_app)
    return httpx.Client(transport=transport, base_url="http://testserver", headers=headers)


class TestMcpSendsBearer:
    def test_control_headers(self):
        import server as mcp_module
        assert mcp_module._control_headers("pw") == {"Authorization": "Bearer pw"}
        assert mcp_module._control_headers("") == {}

    def test_http_client_carries_the_header(self, monkeypatch):
        import server as mcp_module
        monkeypatch.setattr(mcp_module, "CONTROL_PASSWORD", PASSWORD)
        monkeypatch.setattr(mcp_module, "_client", None)
        client = mcp_module._http()
        try:
            assert client.headers["authorization"] == f"Bearer {PASSWORD}"
        finally:
            client.close()

    def test_http_client_has_no_header_in_open_mode(self, monkeypatch):
        import server as mcp_module
        monkeypatch.setattr(mcp_module, "CONTROL_PASSWORD", None)
        monkeypatch.setattr(mcp_module, "_client", None)
        client = mcp_module._http()
        try:
            assert "authorization" not in client.headers
        finally:
            client.close()

    def test_mcp_tools_work_with_password_set(self, password_app, monkeypatch):
        import server as mcp_module
        _, flask_app, recorded = password_app
        client = _mcp_client_for(flask_app, mcp_module, mcp_module._control_headers(PASSWORD))
        monkeypatch.setattr(mcp_module, "_client", client)
        try:
            assert len(mcp_module.list_fixtures()["fixtures"]) == 2
            recorded.clear()
            assert mcp_module.blackout().get("success") is True
            assert recorded
        finally:
            client.close()

    def test_mcp_tools_without_header_get_401(self, password_app, monkeypatch):
        import server as mcp_module
        _, flask_app, _ = password_app
        client = _mcp_client_for(flask_app, mcp_module, {})
        monkeypatch.setattr(mcp_module, "_client", client)
        try:
            result = mcp_module.list_fixtures()
            assert result["success"] is False
            assert result["status_code"] == 401
        finally:
            client.close()


# ---------------------------------------------------------------------------
# #172 — error bodies surface, names are quoted
# ---------------------------------------------------------------------------

class TestMcpErrorsAndQuoting:
    def test_get_surfaces_flask_error_message(self, mcp_flask_client):
        mcp_module, _, _ = mcp_flask_client
        result = mcp_module.describe_scene("No Such Scene")
        assert result["success"] is False
        assert result["status_code"] == 404
        assert "Scene not found" in result["error"]

    def test_delete_of_missing_chase_reports_404(self, mcp_flask_client):
        mcp_module, _, _ = mcp_flask_client
        result = mcp_module.delete_chase("nope")
        assert result["success"] is False
        assert result["status_code"] == 404

    def test_update_cue_stack_error_is_a_dict(self, mcp_flask_client):
        mcp_module, _, _ = mcp_flask_client
        result = mcp_module.update_cue_stack("nope", name="x")
        assert result["success"] is False
        assert result["status_code"] == 404

    @pytest.mark.parametrize("name", ["key?lights", "key#lights", "50% wash"])
    def test_group_names_with_url_characters(self, mcp_flask_client, name):
        mcp_module, _, _ = mcp_flask_client
        assert mcp_module.create_group(name, [1, 2]).get("success") is True
        assert mcp_module.update_group(name, description="d").get("success") is True
        result = mcp_module.remove_fixtures_from_group(name, [2])
        assert result.get("success") is True, result
        assert mcp_module.delete_group(name).get("success") is True

    def test_q_quotes_every_reserved_character(self):
        import server as mcp_module
        assert mcp_module._q("a/b?c#d e") == "a%2Fb%3Fc%23d%20e"

    def test_chat_q_matches(self):
        import app as app_module
        assert app_module._q("a/b?c#d e") == "a%2Fb%3Fc%23d%20e"

    def test_chat_tool_with_url_characters(self, patched_app):
        import app as app_module
        tools = {t["name"]: t for t in app_module._build_chat_tools({"preset": "builder"})}
        assert tools["create_group"]["handler"]({"name": "front?#", "fixtures": [1]}).get("success") is True
        assert tools["delete_group"]["handler"]({"name": "front?#"}).get("success") is True


# ---------------------------------------------------------------------------
# #173 — update_scene no longer re-records by default
# ---------------------------------------------------------------------------

class TestUpdateSceneDefault:
    def test_from_rig_defaults_off(self):
        import server as mcp_module
        assert inspect.signature(mcp_module.update_scene).parameters["from_rig"].default is False

    def test_fade_only_does_not_record(self, mcp_flask_client, monkeypatch):
        mcp_module, _, _ = mcp_flask_client
        calls = []
        real_post = mcp_module._post
        monkeypatch.setattr(mcp_module, "_post", lambda p, b=None: calls.append(p) or real_post(p, b))
        mcp_module.update_scene("whatever", fade="2s")
        assert not any(p.endswith("/record") for p in calls)

    def test_nothing_to_change(self):
        import server as mcp_module
        assert mcp_module.update_scene("x")["success"] is False


# ---------------------------------------------------------------------------
# #174 — chat catalog
# ---------------------------------------------------------------------------

def _chat_tools():
    """Everything Chat can be given: Show builder, plus the legacy names."""
    import app as app_module
    history = [{"role": "assistant", "content": [
        {"type": "tool_use", "id": "1", "name": "update_scene_from_rig", "input": {}},
        {"type": "tool_use", "id": "2", "name": "save_palette", "input": {}}]}]
    return app_module._build_chat_tools({"preset": "builder"}, history=history)


class TestChatCatalog:
    def test_names_unique(self):
        names = [t["name"] for t in _chat_tools()]
        assert len(names) == len(set(names))

    def test_show_running_tools_present(self):
        names = {t["name"] for t in _chat_tools()}
        for name in ("list_cue_stacks", "describe_cue_stack", "cue_stack_go", "cue_stack_back",
                     "cue_stack_release", "preshow_check", "resume_show", "pause_cue_list",
                     "resume_cue_list", "seek_cue_list", "update_cue_list", "rf_scan"):
            assert name in names

    def test_rf_scan_is_in_both_catalogs(self):
        import server as mcp_module
        names = {t.name for t in asyncio.run(mcp_module.mcp.list_tools())}
        assert "rf_scan" in names

    def test_chat_tools_are_the_mcp_catalog(self):
        """Show builder is the whole MCP catalog, plus the two names kept for
        saved conversations (#201)."""
        import server as mcp_module
        mcp_names = {t.name for t in asyncio.run(mcp_module.mcp.list_tools())}
        names = {t["name"] for t in _chat_tools()}
        assert names - mcp_names == {"update_scene_from_rig", "save_palette"}
        assert mcp_names <= names

    def test_schemas_match_mcp(self):
        """Chat sends the LLM the same parameters MCP clients see."""
        import server as mcp_module
        mcp_params = {t.name: set(t.inputSchema.get("properties", {}))
                      for t in asyncio.run(mcp_module.mcp.list_tools())}
        for tool in _chat_tools():
            if tool["name"] in mcp_params:
                assert set(tool["input_schema"]["properties"]) == mcp_params[tool["name"]], tool["name"]

    def test_every_chat_tool_hits_a_real_route(self, monkeypatch):
        """Same drift check as test_mcp_routes, for the chat registry."""
        import app as app_module

        calls = []
        monkeypatch.setattr(app_module, "_call_self",
                            lambda m, p, b=None, **kw: calls.append((m, p)) or {})
        adapter = app_module.app.url_map.bind("testserver")
        placeholder = {"string": "probe", "integer": 1, "number": 2.5, "boolean": False,
                       "array": [], "object": {}}
        bad = []
        for tool in _chat_tools():
            props = tool["input_schema"].get("properties", {})
            args = {}
            for name in props:
                prop = props[name]
                kind = prop.get("type", "string")
                kind = kind[0] if isinstance(kind, list) else kind
                args[name] = prop["enum"][0] if "enum" in prop else placeholder.get(kind, "probe")
            if tool["name"] == "resume_show":
                args["action"] = "resume"
            calls.clear()
            tool["handler"](args)
            if not calls:
                bad.append(f"{tool['name']}: no request")
            for method, path in calls:
                try:
                    adapter.match(path.split("?", 1)[0], method=method)
                except (MethodNotAllowed, NotFound):
                    bad.append(f"{tool['name']}: {method} {path}")
        assert not bad, "\n".join(bad)

    def test_resume_show_check_through_chat(self, patched_app):
        tools = {t["name"]: t for t in _chat_tools()}
        assert tools["resume_show"]["handler"]({}).get("success") is True
        assert tools["resume_show"]["handler"]({"action": "bogus"})["success"] is False
