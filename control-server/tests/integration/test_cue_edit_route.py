"""POST /api/cue_lists/<id>/cues/<index>/suggest_edit end to end.

The provider is scripted at the HTTP boundary (requests.post), so the real
Anthropic / OpenAI loop, the tools, the validation and the diff all run.
"""
import json

import pytest
import requests


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:600]
    return response.get_json()


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def _tool_use(name, args, i=1):
    return {"content": [{"type": "tool_use", "id": f"tu{i}", "name": name, "input": args}],
            "stop_reason": "tool_use"}


@pytest.fixture
def provider(monkeypatch):
    """Script the provider's replies; returns the list of request payloads."""
    import app as app_module

    monkeypatch.setattr(app_module, "_AI_FAILOVER_CHAIN", ["anthropic"])
    monkeypatch.setattr(app_module, "_ANTHROPIC_MODEL", "test-model")
    monkeypatch.setattr(app_module, "_ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("ANTHROPIC_EDIT_MODEL", raising=False)
    script, sent = [], []

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.append({"url": url, "payload": json})
        if "api.anthropic.com" not in url:
            raise AssertionError(f"unexpected request to {url}")
        return _Resp(script.pop(0))

    monkeypatch.setattr(requests, "post", fake_post)
    return script, sent


def _setup(client):
    _ok(client.post("/api/groups", json={"name": "front", "fixtures": [1]}))
    _ok(client.post("/api/palettes", json={"name": "Ice", "kind": "look", "values": {"1": 200}}))
    _ok(client.post("/api/palettes", json={"name": "Ember", "kind": "look", "values": {"1": 90}}))
    cues = [
        {"at_ms": 0, "action": "blackout"},
        {"at_ms": 32000, "palette": "Ember", "fade": "3s"},
        {"at_ms": 40000, "action": "blackout"},
    ]
    return _ok(client.post("/api/cue_lists", json={"name": "Shadow World", "cues": cues}))["cue_list"]["id"]


SONG = {"tempo_bpm": 77, "section": "strings coming in",
        "moments": [{"kind": "drop", "at_ms": 31800, "what": "strings come in", "db": 13}]}


def test_proposes_an_existing_palette_in_one_round(flask_client, provider):
    client, recorded = flask_client
    script, sent = provider
    cl_id = _setup(client)
    script.append(_tool_use("propose_cue", {"palette": "Ice", "fade_s": 0, "summary": "Snap to ice on the strings."}))

    body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit",
                           json={"prompt": "cold and sudden", "song": SONG}))
    assert body["cue"]["parameters"] == {"palette": "Ice", "fade_ms": 0}
    assert body["before"]["parameters"] == {"palette": "Ember", "fade_ms": 3000}
    assert [c["field"] for c in body["changes"]] == ["target", "fade"]
    assert body["summary"] == "Snap to ice on the strings."
    assert body["created"] == [] and body["rounds"] == 1

    # One request: constrained tools, forced tool use, our system prompt and the context.
    assert len(sent) == 1
    payload = sent[0]["payload"]
    assert payload["tool_choice"] == {"type": "any"}
    assert {t["name"] for t in payload["tools"]} == {"generate_scene", "create_palettes", "create_effect",
                                                      "describe_scene", "propose_cue"}
    assert payload["system"].startswith("You edit one cue")
    msg = payload["messages"][0]["content"]
    assert "strings come in" in msg and '"Ice"' in msg and "cold and sudden" in msg

    # Nothing stored, nothing sent to the rig.
    stored = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["cues"][1]
    assert stored["parameters"]["palette"] == "Ember"
    assert recorded == []


def test_uses_the_unsaved_cues_the_timeline_sends(flask_client, provider):
    client, _ = flask_client
    script, sent = provider
    cl_id = _setup(client)
    script.append(_tool_use("propose_cue", {"fade_s": 1, "summary": "Shorter."}))
    unsaved = [{"at_ms": 0, "action": "blackout"}, {"at_ms": 5000, "action": "apply_palette",
                                                    "parameters": {"palette": "Ice", "fade_ms": 4000}}]
    body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit",
                           json={"prompt": "faster fade", "cues": unsaved}))
    assert body["before"]["at_ms"] == 5000
    assert body["cue"]["parameters"] == {"palette": "Ice", "fade_ms": 1000}


def test_bad_proposal_goes_back_to_the_model_then_creates_a_palette(flask_client, provider):
    client, _ = flask_client
    script, sent = provider
    cl_id = _setup(client)
    script += [
        _tool_use("propose_cue", {"palette": "Nope", "summary": "x"}, 1),
        _tool_use("create_palettes", {"palettes": [{"name": "Deep ice", "kind": "look", "values": {"1": 30}}]}, 2),
        _tool_use("propose_cue", {"palette": "Deep ice", "summary": "Made a darker ice."}, 3),
    ]
    body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit", json={"prompt": "darker ice"}))
    assert body["cue"]["parameters"]["palette"] == "Deep ice"
    assert body["created"] == [{"kind": "palette", "name": "Deep ice"}]
    assert body["rounds"] == 3
    # The model saw why its first proposal failed (the history is one list, shared by every request).
    first_result = sent[1]["payload"]["messages"][2]["content"][0]["content"]
    assert "Palette not found" in first_result


def test_effect_tool_never_starts_and_generate_never_applies(flask_client, provider, monkeypatch):
    import app as app_module

    client, _ = flask_client
    script, _sent = provider
    cl_id = _setup(client)
    seen = []
    original = app_module._call_self

    def spy(method, path, body=None, **kw):
        seen.append((method, path, body))
        if path == "/api/action":
            return {"success": True, "values": {"1": 10}}
        return original(method, path, body, **kw)

    monkeypatch.setattr(app_module, "_call_self", spy)
    script += [
        _tool_use("generate_scene", {"description": "icy", "apply": True}, 1),
        _tool_use("create_effect", {"name": "Shiver", "type": "dimmer_wave", "start": True}, 2),
        _tool_use("propose_cue", {"action": "start_effect", "effect": "Shiver", "summary": "Shiver."}, 3),
    ]
    body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit", json={"prompt": "shiver"}))
    gen = next(b for m, p, b in seen if p == "/api/action")
    assert gen["parameters"]["apply"] is False
    eff = next(b for m, p, b in seen if m == "POST" and p == "/api/effects")
    assert eff["start"] is False
    assert body["created"] == [{"kind": "effect", "name": "Shiver"}]
    assert body["cue"]["action"] == "start_effect"
    assert any(c["field"] == "fade" for c in body["changes"])   # fade dropped with the switch


def test_gives_up_after_the_round_cap(flask_client, provider):
    import cue_edit

    client, _ = flask_client
    script, sent = provider
    cl_id = _setup(client)
    script += [_tool_use("propose_cue", {"palette": "Nope", "summary": "x"}, i) for i in range(cue_edit.MAX_ROUNDS)]
    body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit", json={"prompt": "x"}), status=422)
    assert "Palette not found" in body["error"]
    assert len(sent) == cue_edit.MAX_ROUNDS


def test_openai_path(flask_client, monkeypatch):
    import app as app_module

    client, _ = flask_client
    monkeypatch.setattr(app_module, "_AI_FAILOVER_CHAIN", ["openai"])
    monkeypatch.setattr(app_module, "_OPENAI_MODEL", "gpt-test")
    monkeypatch.setattr(app_module, "_OPENAI_API_KEY", "k")
    monkeypatch.delenv("OPENAI_EDIT_MODEL", raising=False)
    sent = []

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.append(json)
        call = {"id": "c1", "type": "function",
                "function": {"name": "propose_cue", "arguments": '{"palette": "Ice", "summary": "Ice."}'}}
        return _Resp({"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call]},
                                   "finish_reason": "tool_calls"}]})

    monkeypatch.setattr(requests, "post", fake_post)
    cl_id = _setup(client)
    body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit", json={"prompt": "ice"}))
    assert body["cue"]["parameters"]["palette"] == "Ice"
    assert sent[0]["tool_choice"] == "required"
    assert sent[0]["model"] == "gpt-test"
    assert sent[0]["max_completion_tokens"] == 4096 and "max_tokens" not in sent[0]
    assert "reasoning_effort" not in sent[0]  # gpt-test is not a reasoning model
    assert sent[0]["messages"][0]["content"].startswith("You edit one cue")


class TestRefusals:
    def test_ollama_explains_itself(self, flask_client, monkeypatch):
        import app as app_module

        client, _ = flask_client
        monkeypatch.setattr(app_module, "_AI_FAILOVER_CHAIN", [])
        monkeypatch.setattr(app_module, "AI_PROVIDER", "ollama")
        cl_id = _setup(client)
        body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit", json={"prompt": "x"}), status=400)
        assert "Ollama can't call" in body["error"]

    def test_no_key(self, flask_client, monkeypatch):
        import app as app_module

        client, _ = flask_client
        monkeypatch.setattr(app_module, "_AI_FAILOVER_CHAIN", ["anthropic"])
        monkeypatch.setattr(app_module, "_ANTHROPIC_API_KEY", "")
        cl_id = _setup(client)
        assert client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit", json={"prompt": "x"}).status_code == 400

    def test_bad_input(self, flask_client, provider):
        client, _ = flask_client
        cl_id = _setup(client)
        url = f"/api/cue_lists/{cl_id}/cues/1/suggest_edit"
        assert client.post(url, json={}).status_code == 400
        assert client.post(f"/api/cue_lists/{cl_id}/cues/9/suggest_edit", json={"prompt": "x"}).status_code == 404
        assert client.post("/api/cue_lists/999/cues/0/suggest_edit", json={"prompt": "x"}).status_code == 404
        bad = _ok(client.post(url, json={"prompt": "x", "cues": [{"at": "soon"}]}), status=400)
        assert bad["cue_errors"]


def test_chat_loop_defaults_unchanged(flask_client, provider):
    """The Chat agent still gets its own prompt and no forced tool choice."""
    import app as app_module

    script, sent = provider
    script.append({"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn"})
    result = app_module._anthropic_chat_loop([{"role": "user", "content": "hi"}], [], "m", "k")
    assert result["stop_reason"] == "end_turn"
    assert "tool_choice" not in sent[0]["payload"]
    assert sent[0]["payload"]["system"] == app_module._CHAT_SYSTEM_PROMPT
    json.dumps(result)


class TestModels:
    def test_saved_edit_model_is_used_and_chat_keeps_its_own(self, flask_client, provider):
        import app as app_module

        client, _ = flask_client
        script, sent = provider
        cl_id = _setup(client)
        view = _ok(client.put("/api/ai/models", json={"anthropic": {"cue_edit": "claude-sonnet-5-5"}}))
        uses = {u["purpose"]: u for u in view["providers"][0]["uses"]}
        assert uses["cue_edit"]["model"] == "claude-sonnet-5-5" and uses["cue_edit"]["default"] == "test-model"
        assert uses["chat"]["model"] == "test-model"
        script.append(_tool_use("propose_cue", {"palette": "Ice", "summary": "x"}))
        body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit", json={"prompt": "ice"}))
        assert sent[0]["payload"]["model"] == "claude-sonnet-5-5"
        assert body["model"] == "claude-sonnet-5-5"
        assert app_module._provider_config("anthropic")[0] == "test-model"

    def test_env_edit_model_then_request_override(self, flask_client, provider, monkeypatch):
        client, _ = flask_client
        script, sent = provider
        cl_id = _setup(client)
        monkeypatch.setenv("ANTHROPIC_EDIT_MODEL", "claude-haiku-5-5")
        url = f"/api/cue_lists/{cl_id}/cues/1/suggest_edit"
        script += [_tool_use("propose_cue", {"palette": "Ice", "summary": "x"})] * 2
        _ok(client.post(url, json={"prompt": "ice"}))
        assert sent[0]["payload"]["model"] == "claude-haiku-5-5"
        _ok(client.post(url, json={"prompt": "ice", "model": "claude-opus-5-5"}))
        assert sent[1]["payload"]["model"] == "claude-opus-5-5"
        assert client.post(url, json={"prompt": "ice", "model": "no spaces allowed"}).status_code == 400

    def test_bad_settings_are_refused_and_blank_clears(self, flask_client):
        client, _ = flask_client
        assert client.put("/api/ai/models", json={"mystery": {"chat": "x"}}).status_code == 400
        assert client.put("/api/ai/models", json={"anthropic": {"chat": "bad id!"}}).status_code == 400
        assert client.put("/api/ai/models", json={"anthropic": {"tea": "x"}}).status_code == 400
        _ok(client.put("/api/ai/models", json={"anthropic": {"chat": ""}}))


class TestSource:
    def test_existing_only_gets_no_create_tools(self, flask_client, provider):
        client, _ = flask_client
        script, sent = provider
        cl_id = _setup(client)
        script.append(_tool_use("propose_cue", {"palette": "Ice", "summary": "x"}))
        body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit",
                               json={"prompt": "ice", "source": "existing"}))
        assert {t["name"] for t in sent[0]["payload"]["tools"]} == {"describe_scene", "propose_cue"}
        assert "only what already exists" in sent[0]["payload"]["messages"][0]["content"]
        assert body["source"] == "existing"

    def test_new_must_use_something_it_made(self, flask_client, provider):
        client, _ = flask_client
        script, sent = provider
        cl_id = _setup(client)
        script += [
            _tool_use("propose_cue", {"palette": "Ice", "summary": "x"}, 1),
            _tool_use("create_palettes", {"palettes": [{"name": "Glacier", "kind": "look", "values": {"1": 9}}]}, 2),
            _tool_use("propose_cue", {"palette": "Glacier", "summary": "New."}, 3),
        ]
        body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit",
                               json={"prompt": "ice", "source": "new"}))
        assert "something new" in sent[1]["payload"]["messages"][2]["content"][0]["content"]
        assert body["cue"]["parameters"]["palette"] == "Glacier"
        assert body["created"] == [{"kind": "palette", "name": "Glacier"}]

    def test_unknown_source(self, flask_client, provider):
        client, _ = flask_client
        cl_id = _setup(client)
        assert client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit",
                           json={"prompt": "x", "source": "magic"}).status_code == 400


def test_context_carries_library_colours(flask_client, provider):
    client, _ = flask_client
    script, sent = provider
    cl_id = _setup(client)
    _ok(client.post("/api/effects", json={"name": "Drift", "type": "color_cycle",
                                          "colors": ["#0040ff", "#00c0ff"], "start": False}))
    script.append(_tool_use("propose_cue", {"palette": "Ice", "summary": "x"}))
    _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit", json={"prompt": "ice"}))
    ctx = json.loads(sent[0]["payload"]["messages"][0]["content"].split("\n", 1)[1].split("\n\n")[0])
    drift = next(e for e in ctx["rig"]["effects"] if e["name"] == "Drift")
    assert drift["colors"] == ["#0040ff", "#00c0ff"] and drift["type"] == "color_cycle"
    assert {p["name"] for p in ctx["rig"]["palettes"]} == {"Ice", "Ember"}


def test_openai_reasoning_model_turns_reasoning_off(flask_client, monkeypatch):
    """gpt-6 / gpt-5 models refuse tools on Chat Completions unless reasoning_effort is 'none'."""
    import app as app_module

    monkeypatch.setattr(app_module, "_AI_FAILOVER_CHAIN", ["openai"])
    monkeypatch.setattr(app_module, "_OPENAI_MODEL", "gpt-6-luna")
    monkeypatch.setattr(app_module, "_OPENAI_API_KEY", "k")
    monkeypatch.delenv("OPENAI_EDIT_MODEL", raising=False)
    sent = []

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.append(json)
        call = {"id": "c1", "type": "function",
                "function": {"name": "propose_cue",
                             "arguments": '{"palette": "Ice", "summary": "Ice."}'}}
        return _Resp({"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [call]},
                                   "finish_reason": "tool_calls"}]})

    monkeypatch.setattr(requests, "post", fake_post)
    client, _ = flask_client
    cl_id = _setup(client)
    body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit", json={"prompt": "cold"}))
    assert body["cue"]["parameters"]["palette"] == "Ice"
    assert sent[0]["reasoning_effort"] == "none"


def test_openai_refusal_reason_reaches_the_user(flask_client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "_AI_FAILOVER_CHAIN", ["openai"])
    monkeypatch.setattr(app_module, "_OPENAI_MODEL", "gpt-4.1")
    monkeypatch.setattr(app_module, "_OPENAI_API_KEY", "k")
    monkeypatch.delenv("OPENAI_EDIT_MODEL", raising=False)

    class _Bad:
        status_code = 400

        def json(self):
            return {"error": {"message": "Unsupported parameter: 'foo'"}}

    def fake_post(url, headers=None, json=None, timeout=None):
        raise requests.HTTPError("400 Client Error: Bad Request", response=_Bad())

    monkeypatch.setattr(requests, "post", fake_post)
    client, _ = flask_client
    cl_id = _setup(client)
    r = client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit", json={"prompt": "cold"})
    assert r.status_code >= 400
    assert "Unsupported parameter: 'foo'" in r.get_json()["error"]


# --- source "tweak": new levels for the look the cue uses --------------------

def _tweak_setup(client):
    """Test Dimmer is ch 1, Test RGB ch 2-4. "Ember" holds the dimmer only."""
    _setup(client)
    _ok(client.post("/api/palettes", json={"name": "Sky", "kind": "color", "values": {"2": 0, "3": 0, "4": 255}}))
    cues = [{"at_ms": 0, "action": "blackout"}, {"at_ms": 32000, "palette": "Ember", "fade": "3s"},
            {"at_ms": 40000, "palette": "Sky"}, {"at_ms": 50000, "action": "blackout"}]
    return _ok(client.post("/api/cue_lists", json={"name": "Tweaks", "cues": cues}))["cue_list"]["id"]


def test_tweak_proposes_levels_and_saves_nothing(flask_client, provider):
    client, recorded = flask_client
    script, sent = provider
    cl_id = _tweak_setup(client)
    script.append(_tool_use("propose_levels", {"changes": [{"ch": 1, "level": 140}], "summary": "Brighter."}))

    body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/1/suggest_edit",
                           json={"prompt": "a bit brighter", "source": "tweak", "song": SONG}))
    assert body["source"] == "tweak"
    assert body["look"] == {"kind": "palette", "name": "Ember", "palette_kind": "look"}
    assert body["before_values"] == {"1": 90} and body["values"] == {"1": 140}
    assert body["level_changes"] == [{"fixture_id": 1, "fixture": "Test Dimmer",
                                      "channels": [{"ch": 1, "name": "Dimmer", "before": 90, "after": 140}]}]
    assert body["summary"] == "Brighter."

    payload = sent[0]["payload"]
    assert [t["name"] for t in payload["tools"]] == ["propose_levels"]
    assert payload["system"].startswith("You adjust the levels")
    msg = payload["messages"][0]["content"]
    assert "a bit brighter" in msg and '"level":90' in msg and "strings come in" in msg

    assert _ok(client.get("/api/palettes/Ember"))["palette"]["values"] == {"1": 90}
    assert recorded == []


def test_tweak_keeps_a_colour_palette_to_colour(flask_client, provider):
    client, _ = flask_client
    script, _sent = provider
    cl_id = _tweak_setup(client)
    script += [
        _tool_use("propose_levels", {"changes": [{"ch": 1, "level": 50}], "summary": "x"}, 1),
        _tool_use("propose_levels", {"changes": [{"ch": 2, "level": 120}], "summary": "Purple."}, 2),
    ]
    body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/2/suggest_edit",
                           json={"prompt": "more purple", "source": "tweak"}))
    assert body["values"] == {"2": 120, "3": 0, "4": 255}
    assert body["rounds"] == 2


def test_tweak_needs_a_look_cue(flask_client, provider):
    client, _ = flask_client
    cl_id = _tweak_setup(client)
    body = _ok(client.post(f"/api/cue_lists/{cl_id}/cues/0/suggest_edit",
                           json={"prompt": "warmer", "source": "tweak"}), 400)
    assert "palette or a scene" in body["error"]


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-opus-5-5"])
def test_models_that_refuse_forced_tool_use_get_auto(flask_client, provider, model):
    """Sonnet 5.5 and Opus 5.5 answer 400 to tool_choice "any": Ask AI and Tweak send "auto"."""
    client, _ = flask_client
    script, sent = provider
    cl_id = _tweak_setup(client)
    url = f"/api/cue_lists/{cl_id}/cues/1/suggest_edit"
    script.append(_tool_use("propose_cue", {"palette": "Ice", "summary": "x"}))
    _ok(client.post(url, json={"prompt": "ice", "model": model}))
    script.append(_tool_use("propose_levels", {"changes": [{"ch": 1, "level": 140}], "summary": "x"}))
    _ok(client.post(url, json={"prompt": "brighter", "source": "tweak", "model": model}))
    assert [s["payload"]["model"] for s in sent] == [model, model]
    assert [s["payload"]["tool_choice"] for s in sent] == [{"type": "auto"}] * 2
