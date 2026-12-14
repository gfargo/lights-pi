"""An AI provider registered through the extension loader, end to end.

HTTP is scripted at requests.post; the loader, the chain, the loops and the
routes are the real ones.
"""
import json

import ai_providers as ap
import extensions
import pytest
import requests

GATEWAY = "http://gateway.test/v1/messages"
XML = '<Function Type="Scene" Name="x"><FixtureVal ID="1">0,200</FixtureVal></Function>'


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:600]
    return response.get_json()


def _response(status=200, body=None, headers=None, text=None):
    resp = requests.Response()
    resp.status_code = status
    resp._content = (text if text is not None else json.dumps(body or {})).encode()
    resp.headers.update(headers or {})
    return resp


def _says(text, **kw):
    return _response(body={"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                           "model": "gateway-model"}, **kw)


def _calls(name, args):
    return _response(body={"content": [{"type": "tool_use", "id": "tu1", "name": name, "input": args}],
                           "stop_reason": "tool_use", "model": "gateway-model"})


def _refuses(status, message):
    return _response(status, {"type": "error", "error": {"type": "x", "message": message}})


class _EP:
    dist = None

    def __init__(self, name, register):
        self.name, self._register = name, register

    def load(self):
        return self._register


@pytest.fixture
def rig(monkeypatch, tmp_path, flask_client):
    """The app with an extension that adds the provider "acme.gateway", and the
    user's own Anthropic key behind it."""
    import app as app_module

    state = {"available": True, "headers_error": None, "ctx": None, "script": {"gateway": [], "own": []},
             "sent": []}

    def headers(purpose):
        if state["headers_error"]:
            raise state["headers_error"]
        return {"Authorization": "Bearer device", "X-Purpose": purpose}

    def register(ctx):
        state["ctx"] = ctx
        ctx.add_ai_provider(
            "gateway", label="Acme gateway", wire="anthropic-messages", endpoint=lambda: GATEWAY,
            headers=headers, available=lambda: state["available"],
            meta=lambda replies: {"text": replies[-1]["x-note"]} if "x-note" in replies[-1] else {})

    core = extensions.Core(data_dir=tmp_path / "extensions", ai_messages=app_module._ai_messages,
                           log=app_module.log)
    registry = extensions.load_all(app_module.app, core, {}, entry_points=[_EP("acme", register)])
    assert registry.get("acme").status == "loaded", registry.get("acme").error
    monkeypatch.setattr(app_module, "EXTENSIONS", registry)
    monkeypatch.setattr(app_module, "AI_PROVIDER", "anthropic")
    monkeypatch.setattr(app_module, "_AI_FAILOVER_CHAIN", ["anthropic"])
    monkeypatch.setattr(app_module, "_ANTHROPIC_API_KEY", "own-key")
    monkeypatch.setattr(app_module, "_ANTHROPIC_MODEL", "own-model")
    monkeypatch.setattr(app_module, "_provider_breaker", {})
    monkeypatch.delenv("ANTHROPIC_EDIT_MODEL", raising=False)

    def fake_post(url, headers=None, json=None, timeout=None, stream=False):
        who = "gateway" if url == GATEWAY else "own"
        state["sent"].append({"who": who, "headers": headers, "body": json, "stream": stream})
        reply = state["script"][who].pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(requests, "post", fake_post)
    state["client"], state["recorded"] = flask_client
    state["app"] = app_module
    return state


def _chat(rig, text="hi"):
    return rig["client"].post("/api/chat", json={"messages": [{"role": "user", "content": text}]})


def _who(rig):
    return [s["who"] for s in rig["sent"]]


class TestChat:
    def test_goes_to_the_registered_provider_first(self, rig):
        rig["script"]["gateway"].append(_says("hello", headers={"X-Note": "12 left"}))
        body = _ok(_chat(rig))
        assert body["provider"] == "acme.gateway" and body["provider_label"] == "Acme gateway"
        assert body["model"] == "gateway-model" and body["provider_meta"] == {"text": "12 left"}
        assert body["failover_chain"] == ["acme.gateway", "anthropic"] and body["switched"] is False
        sent = rig["sent"][0]
        assert sent["headers"]["Authorization"] == "Bearer device" and sent["headers"]["X-Purpose"] == "chat"
        assert "x-api-key" not in sent["headers"]

    @pytest.mark.parametrize("status", [401, 402, 403, 429, 500])
    def test_falls_back_to_the_users_key(self, rig, status):
        rig["script"]["gateway"].append(_refuses(status, "no"))
        rig["script"]["own"].append(_says("hello"))
        body = _ok(_chat(rig))
        assert _who(rig) == ["gateway", "own"]
        assert body["success"] and body["provider"] == "anthropic" and body["switched"] is True
        assert body["model"] == "own-model" and body["provider_meta"] is None

    @pytest.mark.parametrize("failure", [requests.ConnectionError(), requests.Timeout(),
                                         _response(text="<html>sign in to the wifi</html>"),
                                         _response(body={})])
    def test_falls_back_when_there_is_no_usable_answer(self, rig, failure):
        rig["script"]["gateway"].append(failure)
        rig["script"]["own"].append(_says("hello"))
        assert _ok(_chat(rig))["provider"] == "anthropic"

    def test_a_provider_whose_headers_raise(self, rig):
        rig["headers_error"] = RuntimeError("token file is gone")
        rig["script"]["own"].append(_says("hello"))
        assert _ok(_chat(rig))["provider"] == "anthropic"
        assert _who(rig) == ["own"]

    def test_unavailable_is_not_a_switch(self, rig):
        rig["available"] = False
        rig["script"]["own"].append(_says("hello"))
        body = _ok(_chat(rig))
        assert body["switched"] is False and _who(rig) == ["own"]

    def test_too_large_is_shown_not_retried(self, rig):
        rig["script"]["gateway"].append(_refuses(413, "This conversation is too long."))
        body = _ok(_chat(rig))
        assert body["success"] is False and body["error"] == "Acme gateway: This conversation is too long."
        assert _who(rig) == ["gateway"]

    def test_with_no_other_provider_the_message_is_shown_and_history_kept(self, rig, monkeypatch):
        monkeypatch.setattr(rig["app"], "_ANTHROPIC_API_KEY", "")
        rig["script"]["gateway"].append(_refuses(402, "Quota used up."))
        body = _ok(_chat(rig, "make it blue"))
        assert body["success"] is False and body["error"] == "Acme gateway: Quota used up."
        assert body["messages"] == [{"role": "user", "content": "make it blue"}]
        kept = _ok(rig["client"].get(f"/api/conversations/{body['conversation_id']}"))["messages"]
        assert [m["role"] for m in kept] == ["user"]

    def test_nothing_available(self, rig, monkeypatch):
        monkeypatch.setattr(rig["app"], "_ANTHROPIC_API_KEY", "")
        rig["available"] = False
        body = _ok(_chat(rig), status=400)
        assert "No AI provider is available" in body["error"]

    def test_the_provider_alone_is_enough(self, rig, monkeypatch):
        monkeypatch.setattr(rig["app"], "_ANTHROPIC_API_KEY", "")
        monkeypatch.setattr(rig["app"], "_AI_FAILOVER_CHAIN", [])
        monkeypatch.setattr(rig["app"], "AI_PROVIDER", "ollama")
        rig["script"]["gateway"].append(_says("hello"))
        assert _ok(_chat(rig))["provider"] == "acme.gateway"


class TestChatWithoutItsHistory:
    """The turn's tools have run by the time it is saved: a history that can't
    be written must not turn the answer into an error to retry (#470)."""

    def test_a_damaged_database_still_gets_an_answer(self, rig, monkeypatch, tmp_path):
        bad = tmp_path / "bad.db"
        bad.write_bytes(b"\x07" * 8192)
        monkeypatch.setattr(rig["app"], "CHAT_DB_PATH", bad)
        rig["script"]["gateway"] = [_says("still here")]
        body = _ok(_chat(rig))
        assert body["success"] is True and body["history_saved"] is False
        assert body["conversation_id"] is None
        assert body["messages"][-1]["content"][0]["text"] == "still here"

    def test_a_save_that_fails_after_the_turn(self, rig, monkeypatch):
        import sqlite3

        def full(*_a, **_k):
            raise sqlite3.OperationalError("database or disk is full")
        monkeypatch.setattr(rig["app"].chat_store, "append_messages", full)
        rig["script"]["gateway"] = [_says("done")]
        body = _ok(_chat(rig))
        assert body["success"] is True and body["history_saved"] is False and body["conversation_id"]

    def test_a_saved_turn_says_so(self, rig):
        rig["script"]["gateway"] = [_says("done")]
        assert _ok(_chat(rig))["history_saved"] is True


def _cue_list(client):
    cues = [{"at_ms": 0, "action": "blackout"}, {"at_ms": 5000, "action": "blackout"}]
    return _ok(client.post("/api/cue_lists", json={"name": "Show", "cues": cues}))["cue_list"]["id"]


class TestAskAi:
    def test_uses_the_provider_and_carries_its_note(self, rig):
        cl = _cue_list(rig["client"])
        reply = _calls("propose_cue", {"fade_s": 2, "summary": "Slower."})
        reply.headers["X-Note"] = "11 left"
        rig["script"]["gateway"].append(reply)
        body = _ok(rig["client"].post(f"/api/cue_lists/{cl}/cues/1/suggest_edit", json={"prompt": "slower"}))
        assert body["provider"] == "acme.gateway" and body["provider_meta"] == {"text": "11 left"}
        assert rig["sent"][0]["headers"]["X-Purpose"] == "cue_edit"

    def test_when_every_provider_fails_the_cue_is_unchanged(self, rig):
        cl = _cue_list(rig["client"])
        before = _ok(rig["client"].get(f"/api/cue_lists/{cl}"))["cue_list"]["cues"]
        rig["script"]["gateway"].append(_refuses(500, "down"))
        rig["script"]["own"].append(_refuses(529, "overloaded"))
        body = _ok(rig["client"].post(f"/api/cue_lists/{cl}/cues/1/suggest_edit", json={"prompt": "x"}),
                   status=502)
        assert body["error"].startswith("All providers")
        assert _ok(rig["client"].get(f"/api/cue_lists/{cl}"))["cue_list"]["cues"] == before


class TestForcedToolUse:
    def test_a_model_that_refuses_it_is_sent_auto(self, rig):
        cl = _cue_list(rig["client"])
        rig["script"]["gateway"].append(_calls("propose_cue", {"fade_s": 1, "summary": "x"}))
        _ok(rig["client"].post(f"/api/cue_lists/{cl}/cues/1/suggest_edit",
                               json={"prompt": "x", "model": "claude-opus-5-5"}))
        assert rig["sent"][0]["body"]["tool_choice"] == {"type": "auto"}

    def test_an_unlisted_model_that_refuses_it_is_asked_again(self, rig):
        cl = _cue_list(rig["client"])
        rig["script"]["gateway"] += [
            _refuses(400, 'tool_choice: type "any" is not supported for this model.'),
            _calls("propose_cue", {"fade_s": 1, "summary": "x"}),
        ]
        body = _ok(rig["client"].post(f"/api/cue_lists/{cl}/cues/1/suggest_edit", json={"prompt": "x"}))
        assert body["provider"] == "acme.gateway"
        assert [s["body"]["tool_choice"] for s in rig["sent"]] == [{"type": "any"}, {"type": "auto"}]


class TestOneShotCalls:
    def test_command(self, rig, monkeypatch):
        monkeypatch.setattr(rig["app"], "execute_lighting_action",
                            lambda *a, **kw: {"success": True, "output": "", "error": ""})
        reply = _says('{"action": "blackout", "parameters": {}, "explanation": "off"}')
        reply.headers["X-Note"] = "9 left"
        rig["script"]["gateway"].append(reply)
        body = _ok(rig["client"].post("/api/command", json={"command": "lights out"}))
        assert body["debug"]["provider"] == "acme.gateway" and body["debug"]["provider_meta"] == {"text": "9 left"}
        assert rig["sent"][0]["headers"]["X-Purpose"] == "command"

    def test_command_with_nothing_to_serve_it(self, rig, monkeypatch):
        monkeypatch.setattr(rig["app"], "_ANTHROPIC_API_KEY", "")
        rig["script"]["gateway"].append(_refuses(403, "Not on this account."))
        body = _ok(rig["client"].post("/api/command", json={"command": "lights out"}), status=400)
        assert body["error"] == "Acme gateway: Not on this account."

    def test_summary(self, rig):
        import chat_store

        app = rig["app"]
        conv = chat_store.create_conversation(app.CHAT_DB_PATH, title="t")
        chat_store.append_messages(app.CHAT_DB_PATH, conv, [{"role": "user", "content": "blue please"}])
        rig["script"]["gateway"].append(_says("Set the lights blue."))
        app._try_summarize(conv)
        assert rig["sent"][0]["headers"]["X-Purpose"] == "summary"
        listed = _ok(rig["client"].get("/api/conversations"))
        assert listed[0]["summary"] == "Set the lights blue."


class TestExtensionRequests:
    def test_ai_messages(self, rig):
        rig["script"]["gateway"].append(_says("plan", headers={"X-Note": "5 left"}))
        result = rig["ctx"].ai_messages("plan", system="s", messages=[{"role": "user", "content": "go"}],
                                        max_tokens=50)
        assert result["success"] and result["provider"] == "acme.gateway"
        assert result["content"] == [{"type": "text", "text": "plan"}]
        assert result["provider_meta"] == {"text": "5 left"} and result["model"] == "gateway-model"
        sent = rig["sent"][0]
        assert sent["headers"]["X-Purpose"] == "plan" and sent["body"]["max_tokens"] == 50

    def test_streamed(self, rig):
        events = [
            {"type": "message_start", "message": {"model": "gateway-model", "content": []}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "long plan"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
            {"type": "message_stop"},
        ]
        text = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + ": X-Note: 4 left\n"
        resp = _response(text=text)
        resp._content_consumed = True
        rig["script"]["gateway"].append(resp)
        result = rig["ctx"].ai_messages("plan", messages=[{"role": "user", "content": "go"}], stream=True)
        assert result["content"] == [{"type": "text", "text": "long plan"}]
        assert result["provider_meta"] == {"text": "4 left"}
        assert rig["sent"][0]["stream"] is True and rig["sent"][0]["body"]["stream"] is True

    def test_schema_is_sent_and_the_reply_parsed(self, rig):
        schema = {"name": "plan", "schema": {"type": "object", "properties": {"n": {"type": "integer"}}}}
        rig["script"]["gateway"].append(_says('{"n": 3}'))
        result = rig["ctx"].ai_messages("plan", messages=[{"role": "user", "content": "go"}], schema=schema)
        assert result["success"] and result["parsed"] == {"n": 3}
        assert result["content"] == [{"type": "text", "text": '{"n": 3}'}]
        assert rig["sent"][0]["body"]["output_config"]["format"] == {"type": "json_schema",
                                                                     "schema": schema["schema"]}

    def test_parsed_is_none_when_the_text_is_not_json(self, rig):
        rig["script"]["gateway"].append(_says('{"n": 3'))
        result = rig["ctx"].ai_messages("plan", messages=[{"role": "user", "content": "go"}],
                                        schema={"name": "plan", "schema": {"type": "object"}})
        assert result["success"] and result["parsed"] is None

    def test_no_schema_no_parsed(self, rig):
        rig["script"]["gateway"].append(_says("{}"))
        result = rig["ctx"].ai_messages("plan", messages=[{"role": "user", "content": "go"}])
        assert "parsed" not in result and "output_config" not in rig["sent"][0]["body"]

    def test_a_bad_schema_is_refused_before_any_request(self, rig):
        result = rig["ctx"].ai_messages("plan", messages=[{"role": "user", "content": "go"}],
                                        schema={"name": "no spaces", "schema": {"type": "object"}})
        assert result["success"] is False and "schema name" in result["error"] and rig["sent"] == []

    def test_only_providers_with_structured_output_are_asked(self, rig, monkeypatch):
        app = rig["app"]
        ollama = ap.builtin("ollama", "", "llama")
        gateway = app._ai_chain("plan", False)[0]
        monkeypatch.setattr(app, "_ai_chain", lambda purpose, need_tools: [ollama])
        result = rig["ctx"].ai_messages("plan", messages=[{"role": "user", "content": "go"}],
                                        schema={"name": "plan", "schema": {"type": "object"}})
        assert result["success"] is False and "structured output" in result["error"] and rig["sent"] == []
        monkeypatch.setattr(app, "_ai_chain", lambda purpose, need_tools: [ollama, gateway])
        rig["script"]["gateway"].append(_says("{}"))
        result = rig["ctx"].ai_messages("plan", messages=[{"role": "user", "content": "go"}],
                                        schema={"name": "plan", "schema": {"type": "object"}})
        assert result["success"] and result["provider"] == gateway.id

    def test_openai_wire_streams_and_asks_for_usage(self, rig, monkeypatch):
        app = rig["app"]
        chunks = [
            {"model": "gpt-x", "choices": [{"index": 0, "delta": {"content": '{"n"'}, "finish_reason": None}]},
            {"model": "gpt-x", "choices": [{"index": 0, "delta": {"content": ": 7}"}, "finish_reason": None}]},
            {"model": "gpt-x", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"model": "gpt-x", "choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 3}},
        ]
        text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + ": X-Note: 2 left\ndata: [DONE]\n\n"
        sent = []

        def fake_post(url, headers=None, json=None, timeout=None, stream=False):
            sent.append({"body": json, "stream": stream})
            resp = _response(text=text)
            resp._content_consumed = True
            return resp

        monkeypatch.setattr(requests, "post", fake_post)
        provider = ap.Provider("acme.openai", "Acme", ap.OPENAI_WIRE, lambda: "http://x/v1/chat/completions",
                               lambda purpose: {}, lambda: True,
                               meta=lambda replies: {"text": replies[-1]["x-note"]})
        monkeypatch.setattr(app, "_ai_chain", lambda purpose, need_tools: [provider])
        schema = {"name": "plan", "schema": {"type": "object"}}
        result = app._ai_messages("plan", messages=[{"role": "user", "content": "go"}], stream=True, schema=schema)
        assert result["success"] and result["parsed"] == {"n": 7}
        assert result["usage"] == {"prompt_tokens": 4, "completion_tokens": 3}
        assert result["provider_meta"] == {"text": "2 left"} and result["stop_reason"] == "end_turn"
        body = sent[0]["body"]
        assert sent[0]["stream"] is True and body["stream"] is True
        assert body["stream_options"] == {"include_usage": True}
        assert body["response_format"]["json_schema"]["strict"] is True

    def test_openai_stream_cut_off_is_a_failure(self, rig, monkeypatch):
        app = rig["app"]
        text = f'data: {json.dumps({"choices": [{"index": 0, "delta": {"content": "he"}}]})}\n\n'

        def fake_post(url, headers=None, json=None, timeout=None, stream=False):
            resp = _response(text=text)
            resp._content_consumed = True
            return resp

        monkeypatch.setattr(requests, "post", fake_post)
        provider = ap.Provider("acme.openai", "Acme", ap.OPENAI_WIRE, lambda: "http://x", lambda purpose: {},
                               lambda: True)
        monkeypatch.setattr(app, "_ai_chain", lambda purpose, need_tools: [provider])
        result = app._ai_messages("plan", messages=[{"role": "user", "content": "go"}], stream=True)
        assert result["success"] is False

    def test_failure_never_raises(self, rig, monkeypatch):
        monkeypatch.setattr(rig["app"], "_ANTHROPIC_API_KEY", "")
        rig["script"]["gateway"].append(_refuses(402, "Quota used up."))
        result = rig["ctx"].ai_messages("plan", messages=[{"role": "user", "content": "go"}])
        assert result == {"success": False, "error": "Acme gateway: Quota used up.", "status": 402,
                          "attempts": result["attempts"]}
        rig["available"] = False
        result = rig["ctx"].ai_messages("plan", messages=[{"role": "user", "content": "go"}])
        assert result["error"] == "No AI provider is available."


class TestOrderSetting:
    def test_default_save_and_reset(self, rig):
        client = rig["client"]
        view = _ok(client.get("/api/ai/providers"))
        assert view["extensions"] is True and view["order"] == ["acme.gateway", "anthropic"] and view["saved"] == []
        assert {"id": "acme.gateway", "label": "Acme gateway", "builtin": False, "tools": True,
                "available": True} in view["providers"]

        view = _ok(client.put("/api/ai/providers", json={"order": ["anthropic", "acme.gateway"]}))
        assert view["order"] == ["anthropic", "acme.gateway"]
        rig["script"]["own"].append(_says("hello"))
        assert _ok(_chat(rig))["provider"] == "anthropic"

        assert _ok(client.put("/api/ai/providers", json={"order": []}))["order"] == ["acme.gateway", "anthropic"]
        _ok(client.put("/api/ai/providers", json={"order": ["nope"]}), status=400)

    def test_nothing_to_order_without_an_extension(self, flask_client):
        client, _ = flask_client
        assert _ok(client.get("/api/ai/providers"))["extensions"] is False
        _ok(client.put("/api/ai/providers", json={"order": ["openai"]}), status=400)

    def test_status_names_the_provider_that_would_answer(self, rig):
        body = _ok(rig["client"].get("/api/status"))
        assert body["ai_provider"] == "acme.gateway" and body["services"]["ai"]["name"] == "AI (Acme gateway)"


class TestScenes:
    def test_generate_scene_goes_through_the_chain(self, rig, monkeypatch):
        monkeypatch.setattr(rig["app"], "IS_LOCAL", True)
        rig["script"]["gateway"].append(_says(f"```xml\n{XML}\n```"))
        body = _ok(rig["client"].post("/api/action", json={
            "action": "generate_scene", "parameters": {"description": "dusk", "apply": False}}))
        assert body["success"] and "FixtureVal" in body["scene_xml"]
        assert rig["sent"][0]["headers"]["X-Purpose"] == "scene"
        assert 'scene for: "dusk"' in rig["sent"][0]["body"]["messages"][0]["content"]

    def test_a_failing_provider_makes_nothing_and_never_the_mock(self, rig, monkeypatch):
        app = rig["app"]
        monkeypatch.setattr(app, "IS_LOCAL", True)
        monkeypatch.setattr(app, "_ANTHROPIC_API_KEY", "")
        monkeypatch.setattr(app, "execute_command", lambda cmd: pytest.fail(f"ran {cmd}"))
        rig["script"]["gateway"].append(_refuses(402, "Quota used up."))
        result = app.execute_lighting_action({"action": "generate_scene", "parameters": {"description": "d"}})
        assert result == {"success": False, "output": "", "error": "Acme gateway: Quota used up."}
        assert not [c for c in rig["recorded"] if c.startswith("CH|")]

    def test_the_route_lightsctl_asks(self, rig):
        rig["script"]["gateway"].append(_says(XML))
        body = _ok(rig["client"].post("/api/ai/scene", json={"description": "d", "fixtures": {"fixtures": []}}))
        assert body["scene_xml"] == XML and body["provider"] == "acme.gateway"
        _ok(rig["client"].post("/api/ai/scene", json={"description": "d"}), status=400)

    def test_the_route_says_when_no_ai_is_set_up(self, flask_client, monkeypatch):
        import app as app_module

        client, _ = flask_client
        monkeypatch.setattr(app_module, "_ANTHROPIC_API_KEY", "")
        monkeypatch.setattr(app_module, "_OPENAI_API_KEY", "")
        monkeypatch.setattr(app_module, "AI_PROVIDER", "openai")
        monkeypatch.setattr(app_module, "_AI_FAILOVER_CHAIN", ["openai"])
        body = _ok(client.post("/api/ai/scene", json={"description": "d", "fixtures": {}}), status=503)
        assert body["code"] == "ai_unavailable"


class TestPreshowAiCues:
    def _show(self, rig):
        cues = [{"at_ms": 9000, "action": "generate_scene", "parameters": {"description": "dusk"},
                 "note": "act two"},
                {"at_ms": 0, "action": "blackout"}]
        return _ok(rig["client"].post("/api/cue_lists", json={"name": "Show", "cues": cues}))["cue_list"]["id"]

    def _check(self, rig):
        checks = _ok(rig["client"].get("/api/preshow"))["checks"]
        return next((c for c in checks if c["id"] == "ai_cues"), None)

    def test_warns_and_the_fix_saves_the_scene(self, rig, monkeypatch):
        monkeypatch.setattr(rig["app"], "IS_LOCAL", True)
        assert self._check(rig) is None
        cl = self._show(rig)
        check = self._check(rig)
        assert check["status"] == "warn" and "Cue 2 of “Show”" in check["detail"]
        assert check["fix"]["url"] == f"/api/cue_lists/{cl}/cues/1/save_as_scene"

        rig["script"]["gateway"].append(_says(XML))
        body = _ok(rig["client"].post(check["fix"]["url"]))
        assert body["scene"]["name"] == "AI: dusk"
        cue = _ok(rig["client"].get(f"/api/cue_lists/{cl}"))["cue_list"]["cues"][1]
        assert cue["action"] == "activate_scene" and cue["parameters"] == {"scene": "AI: dusk"}
        assert cue["note"] == "act two" and cue["at_ms"] == 9000
        assert "AI: dusk" in [s["name"] for s in rig["app"].get_workspace_scenes()]
        assert self._check(rig) is None
        assert not [c for c in rig["recorded"] if c.startswith("CH|1|200")]

    def test_the_fix_leaves_the_cue_when_the_ai_fails(self, rig, monkeypatch):
        monkeypatch.setattr(rig["app"], "IS_LOCAL", True)
        monkeypatch.setattr(rig["app"], "_ANTHROPIC_API_KEY", "")
        cl = self._show(rig)
        rig["script"]["gateway"].append(_refuses(500, "down"))
        _ok(rig["client"].post(f"/api/cue_lists/{cl}/cues/1/save_as_scene"), status=502)
        rig["available"] = False
        _ok(rig["client"].post(f"/api/cue_lists/{cl}/cues/1/save_as_scene"), status=503)
        _ok(rig["client"].post(f"/api/cue_lists/{cl}/cues/0/save_as_scene"), status=409)
        cue = _ok(rig["client"].get(f"/api/cue_lists/{cl}"))["cue_list"]["cues"][1]
        assert cue["action"] == "generate_scene"

    def test_the_fix_keeps_an_edit_saved_while_the_scene_was_written(self, rig, monkeypatch):
        """The workspace write waits off the hub (#413), so another request can
        save the cue lists meanwhile: the fix must not put its older copy back."""
        app = rig["app"]
        monkeypatch.setattr(app, "IS_LOCAL", True)
        cl = self._show(rig)
        other = _ok(rig["client"].post("/api/cue_lists", json={"name": "Other", "cues": [{"at_ms": 0, "action": "blackout"}]}))["cue_list"]["id"]
        inject = app._inject_scene_into_workspace

        def inject_while_another_request_saves(xml, scene_id):
            data, found = app._find_cue_list(other)
            found["name"] = "Renamed meanwhile"
            app._save_cue_lists(data)
            return inject(xml, scene_id)

        monkeypatch.setattr(app, "_inject_scene_into_workspace", inject_while_another_request_saves)
        rig["script"]["gateway"].append(_says(XML))
        _ok(rig["client"].post(f"/api/cue_lists/{cl}/cues/1/save_as_scene"))
        assert _ok(rig["client"].get(f"/api/cue_lists/{other}"))["cue_list"]["name"] == "Renamed meanwhile"
        assert _ok(rig["client"].get(f"/api/cue_lists/{cl}"))["cue_list"]["cues"][1]["action"] == "activate_scene"

    def test_the_fix_gives_way_when_its_cue_changed_meanwhile(self, rig, monkeypatch):
        app = rig["app"]
        monkeypatch.setattr(app, "IS_LOCAL", True)
        cl = self._show(rig)
        inject = app._inject_scene_into_workspace

        def inject_while_the_cue_is_edited(xml, scene_id):
            data, found = app._find_cue_list(cl)
            found["cues"][1]["parameters"] = {"description": "dawn"}
            app._save_cue_lists(data)
            return inject(xml, scene_id)

        monkeypatch.setattr(app, "_inject_scene_into_workspace", inject_while_the_cue_is_edited)
        rig["script"]["gateway"].append(_says(XML))
        body = _ok(rig["client"].post(f"/api/cue_lists/{cl}/cues/1/save_as_scene"), status=409)
        assert "AI: dusk" in body["error"]
        cue = _ok(rig["client"].get(f"/api/cue_lists/{cl}"))["cue_list"]["cues"][1]
        assert cue["action"] == "generate_scene" and cue["parameters"] == {"description": "dawn"}


class TestRegistration:
    def _load(self, tmp_path, register):
        from flask import Flask

        core = extensions.Core(data_dir=tmp_path / "extensions")
        return extensions.load_all(Flask("t"), core, {}, entry_points=[_EP("acme", register)])

    def _args(self, **changes):
        return {"label": "L", "wire": "anthropic-messages", "endpoint": lambda: "u", "headers": lambda p: {},
                "available": lambda: True, **changes}

    @pytest.mark.parametrize("bad", [{"wire": "ollama-generate"}, {"wire": "x"}, {"endpoint": "url"},
                                     {"headers": {}}, {"available": True}, {"label": " "}, {"model": 3},
                                     {"meta": "x"}])
    def test_bad_declarations_fail_the_extension(self, tmp_path, bad):
        registry = self._load(tmp_path, lambda ctx: ctx.add_ai_provider("p", **self._args(**bad)))
        assert registry.get("acme").status == "failed" and registry.ai_providers() == []

    def test_declared_twice(self, tmp_path):
        def register(ctx):
            ctx.add_ai_provider("p", **self._args())
            ctx.add_ai_provider("p", **self._args())

        assert self._load(tmp_path, register).get("acme").status == "failed"

    def test_listed_in_the_manifest(self, tmp_path):
        registry = self._load(tmp_path, lambda ctx: ctx.add_ai_provider("p", **self._args()))
        assert registry.manifest()["extensions"][0]["ai_providers"] == ["acme.p"]
