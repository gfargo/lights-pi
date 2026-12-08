"""ai_providers.py: the provider chain, its fallbacks and the wire formats."""
import json

import ai_providers as ap
import pytest


def _provider(pid, *, available=True, tools=True, builtin=False, wire=ap.ANTHROPIC_WIRE):
    fn = available if callable(available) else lambda: available
    return ap.Provider(pid, pid.title(), wire, lambda: "http://x", lambda purpose: {}, fn,
                       tools=tools, builtin=builtin)


def _registry(*extra):
    found = {n: ap.builtin(n, "key", "model") for n in ("anthropic", "openai", "ollama")}
    found.update({p.id: p for p in extra})
    return found


def _ids(chain):
    return [p.id for p in chain]


class TestEnvChain:
    def test_tools_use_the_failover_chain(self):
        assert ap.env_chain("chat", ["openai", "anthropic"], "openai", True) == ["openai", "anthropic"]
        assert ap.env_chain("chat", [], "ollama", True) == []

    def test_ollama_serves_calls_without_tools(self):
        assert ap.env_chain("command", [], "ollama", False) == ["ollama"]
        assert ap.env_chain("scene", ["anthropic"], "ollama", False) == ["ollama", "anthropic"]

    def test_no_summaries_with_ollama(self):
        assert ap.env_chain("summary", ["anthropic"], "ollama", False) == []

    def test_unknown_primary_adds_nothing(self):
        assert ap.env_chain("command", [], "bogus", False) == []


class TestResolveChain:
    def test_without_extensions_it_is_the_env_chain_and_a_saved_order_is_ignored(self):
        chain = ap.resolve_chain(_registry(), ["openai", "anthropic"], ["anthropic"], False)
        assert _ids(chain) == ["openai", "anthropic"]

    def test_extension_providers_go_first_by_default(self):
        chain = ap.resolve_chain(_registry(_provider("ext.a")), ["openai"], [], False)
        assert _ids(chain) == ["ext.a", "openai"]

    def test_a_saved_order_wins(self):
        registry = _registry(_provider("ext.a"))
        assert _ids(ap.resolve_chain(registry, ["openai"], ["anthropic", "ext.a"], False)) == ["anthropic", "ext.a"]
        assert _ids(ap.resolve_chain(registry, ["openai"], ["ext.a"], False)) == ["ext.a"]

    def test_a_saved_order_naming_nothing_known_falls_back(self):
        chain = ap.resolve_chain(_registry(_provider("ext.a")), ["openai"], ["gone.b"], False)
        assert _ids(chain) == ["ext.a", "openai"]

    def test_tool_calls_skip_providers_without_tools(self):
        registry = _registry(_provider("ext.a", tools=False))
        assert _ids(ap.resolve_chain(registry, ["ollama", "openai"], [], True)) == ["openai"]


class TestSettings:
    def test_parse_order(self):
        assert ap.parse_order({"order": ["a", "b", "a"]}, ["a", "b"]) == (["a", "b"], None)
        assert ap.parse_order({"order": []}, ["a"]) == ([], None)
        assert ap.parse_order({"order": ["c"]}, ["a"])[1] == "Unknown provider 'c'."
        assert ap.parse_order({"order": "a"}, ["a"])[0] is None
        assert ap.parse_order(None, ["a"])[0] is None

    def test_normalize_order(self):
        assert ap.normalize_order({"order": ["a", 1, "a"]}) == ["a"]
        assert ap.normalize_order([]) == []
        assert ap.normalize_order(None) == []


@pytest.mark.parametrize("status,expected", [(500, True), (503, True), (429, True), (402, True), (403, True),
                                             (401, False), (400, False), (404, False), (413, False), (None, False)])
def test_failover_status_for_a_builtin(status, expected):
    assert ap.failover_status(status) is expected


def test_an_extension_provider_is_also_skipped_on_401():
    assert ap.failover_status(401, builtin_provider=False) is True
    assert ap.failover_status(413, builtin_provider=False) is False


def _ok():
    return {"stop_reason": "end_turn"}


def _fail(error="boom", status=503, retry=True):
    return {"stop_reason": "error", "error": error, "http_status": status, "should_failover": retry}


class TestRunChain:
    def _run(self, chain, answers, **hooks):
        asked = []

        def attempt(provider):
            asked.append(provider.id)
            return answers[provider.id]()

        return ap.run_chain(chain, attempt, **hooks), asked

    def test_first_answer_wins(self):
        result, asked = self._run([_provider("a"), _provider("b")], {"a": _ok, "b": _ok})
        assert asked == ["a"] and result["served_by"] == "a" and result["switched"] is False

    def test_falls_back_and_says_so(self):
        result, asked = self._run([_provider("a"), _provider("b")], {"a": lambda: _fail(status=402), "b": _ok})
        assert asked == ["a", "b"] and result["served_by"] == "b" and result["switched"] is True
        assert result["attempts"] == [{"provider": "a", "error": "boom", "http_status": 402}]

    def test_an_error_another_provider_cannot_fix_stops_there(self):
        result, asked = self._run([_provider("a"), _provider("b")],
                                  {"a": lambda: _fail(status=413, retry=False), "b": _ok})
        assert asked == ["a"] and result["served_by"] == "a" and result["stop_reason"] == "error"

    def test_unavailable_is_skipped_and_is_not_a_switch(self):
        result, asked = self._run([_provider("a", available=False), _provider("b")], {"b": _ok})
        assert asked == ["b"] and result["switched"] is False
        assert result["attempts"] == [{"provider": "a", "skipped": "unavailable"}]

    def test_available_raising_counts_as_unavailable(self):
        def broken():
            raise RuntimeError("no token file")

        result, asked = self._run([_provider("a", available=broken), _provider("b")], {"b": _ok})
        assert asked == ["b"] and result["served_by"] == "b"

    def test_one_failure_and_nowhere_to_go_keeps_its_message(self):
        chain = [_provider("a"), _provider("b", available=False, builtin=True)]
        result, _ = self._run(chain, {"a": lambda: _fail("A: quota used up", 402)})
        assert result["served_by"] is None and result["error"] == "A: quota used up"
        assert result["http_status"] == 402

    def test_several_failures(self):
        result, _ = self._run([_provider("a"), _provider("b")], {"a": _fail, "b": _fail})
        assert result["served_by"] is None and result["error"].startswith("All providers")

    def test_empty_chain(self):
        result, asked = self._run([], {})
        assert asked == [] and result["served_by"] is None and result["stop_reason"] == "error"

    def test_breaker_skips_only_with_somewhere_else_to_go(self):
        result, asked = self._run([_provider("a"), _provider("b")], {"a": _ok, "b": _ok},
                                  breaker_open=lambda pid: pid == "a")
        assert asked == ["b"] and result["switched"] is True
        result, asked = self._run([_provider("a"), _provider("b", available=False)], {"a": _ok},
                                  breaker_open=lambda pid: True)
        assert asked == ["a"]

    def test_breaker_hooks(self):
        failed, succeeded = [], []
        self._run([_provider("a"), _provider("b")], {"a": _fail, "b": _ok},
                  record_failure=failed.append, record_success=succeeded.append)
        assert (failed, succeeded) == (["a"], ["b"])


def test_error_text_prefers_the_providers_own_words():
    body = {"error": {"type": "x", "message": "Quota used up"}}
    assert ap.error_text("Gateway", 402, body, "failed") == "Gateway: Quota used up"
    assert ap.error_text("Gateway", 502, None, "failed") == "Gateway: HTTP 502"
    assert ap.error_text("Gateway", None, None, "can't be reached") == "Gateway: can't be reached"


class TestForcedToolUse:
    @pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-1",
                                       "claude-fable-5-2", "claude-mythos-5-2", "anthropic/claude-opus-5-5"])
    def test_refusing_models_get_auto(self, model):
        assert ap.anthropic_tool_choice("any", model) == {"type": "auto"}

    @pytest.mark.parametrize("model", ["claude-haiku-5-5", "claude-fable-5", "claude-sonnet-5",
                                       "claude-sonnet-4-6", "test-model"])
    def test_others_are_forced_as_asked(self, model):
        assert ap.anthropic_tool_choice("any", model) == {"type": "any"}

    def test_no_choice_and_auto(self):
        assert ap.anthropic_tool_choice(None, "claude-opus-5-5") is None
        assert ap.anthropic_tool_choice("auto", "x") == {"type": "auto"}

    def test_recognising_a_refusal(self):
        body = {"error": {"message": 'tool_choice: type "tool" and "any" are not supported for this model.'}}
        assert ap.is_tool_choice_refusal(400, body)
        assert not ap.is_tool_choice_refusal(400, {"error": {"message": "bad messages"}})
        assert not ap.is_tool_choice_refusal(500, body)


TOOL = {"name": "t", "description": "d", "input_schema": {"type": "object"}, "handler": print}
HISTORY = [
    {"role": "user", "content": "go"},
    {"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": "s"},
                                      {"type": "tool_use", "id": "1", "name": "t", "input": {"a": 1}}]},
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "ok"}]},
]


class TestWireFormats:
    def test_anthropic_body(self):
        body = ap.request_body(ap.ANTHROPIC_WIRE, "claude-opus-5-5", HISTORY, system="s", tools=[TOOL],
                               max_tokens=99, tool_choice="any")
        assert body["messages"] == HISTORY and body["system"] == "s" and body["max_tokens"] == 99
        assert body["tools"] == [{"name": "t", "description": "d", "input_schema": {"type": "object"}}]
        assert body["tool_choice"] == {"type": "auto"}
        assert set(ap.request_body(ap.ANTHROPIC_WIRE, "m", HISTORY)) == {"model", "max_tokens", "messages"}

    def test_openai_body(self):
        body = ap.request_body(ap.OPENAI_WIRE, "gpt-4.1", HISTORY, system="s", tools=[TOOL], max_tokens=7,
                               tool_choice="any")
        assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "tool"]
        assert body["messages"][2]["tool_calls"][0]["function"] == {"name": "t", "arguments": '{"a": 1}'}
        assert body["tool_choice"] == "required" and body["max_completion_tokens"] == 7
        assert "max_completion_tokens" not in ap.request_body(ap.OPENAI_WIRE, "gpt-4.1", HISTORY)

    def test_ollama_body(self):
        body = ap.request_body(ap.OLLAMA_WIRE, "llama", [{"role": "user", "content": "hi"}], system="s")
        assert body == {"model": "llama", "prompt": "s\n\nhi", "stream": False}

    def test_text_is_found_after_a_thinking_block(self):
        content = [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "yes"}]
        assert ap.text_of(content) == "yes"

    def test_parse_replies(self):
        openai = ap.parse_reply(ap.OPENAI_WIRE, {"choices": [
            {"message": {"content": "hi"}, "finish_reason": "stop"}], "model": "m"})
        assert openai["content"] == [{"type": "text", "text": "hi"}] and openai["stop_reason"] == "end_turn"
        assert ap.text_of(ap.parse_reply(ap.OLLAMA_WIRE, {"response": "r"})["content"]) == "r"

    @pytest.mark.parametrize("wire", [ap.ANTHROPIC_WIRE, ap.OPENAI_WIRE, ap.OLLAMA_WIRE])
    @pytest.mark.parametrize("data", [{}, None, "<html>captive portal</html>", {"content": "no"}])
    def test_what_is_not_a_reply(self, wire, data):
        with pytest.raises(ValueError):
            ap.parse_reply(wire, data)


def _sse(*events):
    return [line for e in events for line in (f"event: {e['type']}", f"data: {json.dumps(e)}", "")]


class TestStream:
    EVENTS = (
        {"type": "message_start", "message": {"model": "m", "usage": {"input_tokens": 3}, "content": []}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hm"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "he"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "llo"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2,
         "content_block": {"type": "tool_use", "id": "1", "name": "t", "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"a"'}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": ": 1}"}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 9}},
        {"type": "message_stop"},
    )

    def test_assembles_the_message(self):
        late = {}
        lines = [line.encode() for line in _sse(*self.EVENTS)] + [b": X-Note: 4 left", b": ping"]
        message = ap.assemble_anthropic_stream(lines, late)
        assert message["content"] == [
            {"type": "thinking", "thinking": "hm", "signature": "sig"},
            {"type": "text", "text": "hello"},
            {"type": "tool_use", "id": "1", "name": "t", "input": {"a": 1}},
        ]
        assert message["stop_reason"] == "tool_use"
        assert message["usage"] == {"input_tokens": 3, "output_tokens": 9}
        assert late == {"X-Note": "4 left"}

    def test_a_stream_that_stops_early(self):
        with pytest.raises(ValueError, match="before it finished"):
            ap.assemble_anthropic_stream(_sse(*self.EVENTS[:-1]))

    def test_an_error_event(self):
        with pytest.raises(ValueError, match="Overloaded"):
            ap.assemble_anthropic_stream(_sse(self.EVENTS[0], {"type": "error", "error": {"message": "Overloaded"}}))
