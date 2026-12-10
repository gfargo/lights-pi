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
    def test_the_request_body_sends_auto_to_a_model_that_refuses(self):
        tool = {"name": "t", "input_schema": {"type": "object"}}
        body = ap.request_body(ap.ANTHROPIC_WIRE, "claude-opus-5-5", [], tools=[tool], tool_choice="any")
        assert body["tool_choice"] == {"type": "auto"}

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


SCHEMA = {"name": "show_plan", "schema": {
    "type": "object", "additionalProperties": False, "required": ["title", "bpm"],
    "properties": {"title": {"type": "string"}, "bpm": {"type": ["integer", "null"]}}}}


class TestStructuredOutput:
    def test_anthropic_uses_output_config(self):
        body = ap.request_body(ap.ANTHROPIC_WIRE, "m", HISTORY, schema=SCHEMA)
        assert body["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA["schema"]}}
        assert "response_format" not in body
        assert "output_config" not in ap.request_body(ap.ANTHROPIC_WIRE, "m", HISTORY)

    def test_openai_uses_strict_response_format(self):
        body = ap.request_body(ap.OPENAI_WIRE, "gpt-4.1", HISTORY, tools=[TOOL], schema=SCHEMA)
        assert body["response_format"] == {"type": "json_schema", "json_schema": {
            "name": "show_plan", "schema": SCHEMA["schema"], "strict": True}}
        assert "tools" in body and "output_config" not in body
        assert "response_format" not in ap.request_body(ap.OPENAI_WIRE, "gpt-4.1", HISTORY)

    def test_ollama_is_never_asked_for_json_in_the_prompt(self):
        assert not ap.supports_schema(ap.OLLAMA_WIRE)
        with pytest.raises(ValueError, match="no structured output"):
            ap.request_body(ap.OLLAMA_WIRE, "llama", HISTORY, schema=SCHEMA)

    @pytest.mark.parametrize("schema", [
        "{}", {}, {"name": "x"}, {"name": "has space", "schema": {"type": "object"}},
        {"name": "n" * 65, "schema": {"type": "object"}}, {"name": "ok", "schema": {}}, {"name": "ok", "schema": []}])
    def test_a_malformed_schema(self, schema):
        assert ap.schema_error(schema)
        with pytest.raises(ValueError):
            ap.request_body(ap.OPENAI_WIRE, "m", HISTORY, schema=schema)

    def test_a_good_schema(self):
        assert ap.schema_error(SCHEMA) is None

    def test_parsed_json(self):
        assert ap.parsed_json([{"type": "text", "text": '{"title": "a", "bpm": null}'}]) == {"title": "a", "bpm": None}
        thinking = [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": '{"a": 1}'}]
        assert ap.parsed_json(thinking) == {"a": 1}
        for bad in ('{"title": "cut', "", "[1, 2]", "3", "not json"):
            assert ap.parsed_json([{"type": "text", "text": bad}]) is None
        assert ap.parsed_json(None) is None


class TestStreamRequest:
    def test_openai_asks_for_usage(self):
        body = {"model": "m"}
        assert ap.with_stream(ap.OPENAI_WIRE, body) == {
            "model": "m", "stream": True, "stream_options": {"include_usage": True}}
        assert body == {"model": "m"}

    def test_anthropic_and_the_rest(self):
        assert ap.with_stream(ap.ANTHROPIC_WIRE, {"model": "m"}) == {"model": "m", "stream": True}
        assert ap.with_stream(ap.OLLAMA_WIRE, {"model": "m", "stream": False}) == {"model": "m", "stream": False}
        assert ap.can_stream(ap.OPENAI_WIRE) and not ap.can_stream(ap.OLLAMA_WIRE)


def _chunk(delta=None, finish=None, usage=None, choices=True, **extra):
    chunk = {"id": "c1", "object": "chat.completion.chunk", "model": "gpt-x", **extra}
    chunk["choices"] = [{"index": 0, "delta": delta or {}, "finish_reason": finish}] if choices else []
    chunk["usage"] = usage
    return f"data: {json.dumps(chunk)}"


def _call_delta(index, **fields):
    function = {k: fields.pop(k) for k in ("name", "arguments") if k in fields}
    return {"tool_calls": [{"index": index, **fields, "function": function}]}


class TestOpenAIStream:
    USAGE = {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}

    def test_text_only(self):
        lines = [_chunk({"role": "assistant", "content": ""}), "", _chunk({"content": "he"}), "",
                 _chunk({"content": "llo"}), "", _chunk(finish="stop"), "",
                 _chunk(choices=False, usage=self.USAGE), "", "data: [DONE]", ""]
        data = ap.assemble_openai_stream(lines)
        assert data["choices"][0]["message"] == {"role": "assistant", "content": "hello"}
        assert data["choices"][0]["finish_reason"] == "stop"
        assert data["usage"] == self.USAGE and data["model"] == "gpt-x"
        reply = ap.parse_reply(ap.OPENAI_WIRE, data)
        assert reply["content"] == [{"type": "text", "text": "hello"}]
        assert reply["stop_reason"] == "end_turn" and reply["usage"] == self.USAGE

    def test_parallel_tool_calls_split_across_chunks(self):
        lines = [
            _chunk({"role": "assistant", "content": None}),
            _chunk(_call_delta(0, id="call_a", type="function", name="set_color", arguments="")),
            _chunk(_call_delta(1, id="call_b", type="function", name="fade", arguments="")),
            _chunk(_call_delta(0, arguments='{"hue"')),
            _chunk(_call_delta(1, arguments='{"secs')),
            _chunk(_call_delta(0, arguments=": 30}")),
            _chunk(_call_delta(1, arguments='": 4}')),
            _chunk(finish="tool_calls"),
            _chunk(choices=False, usage=self.USAGE),
            "data: [DONE]",
        ]
        data = ap.assemble_openai_stream(lines)
        message = data["choices"][0]["message"]
        assert message["content"] is None
        assert [(c["id"], c["function"]) for c in message["tool_calls"]] == [
            ("call_a", {"name": "set_color", "arguments": '{"hue": 30}'}),
            ("call_b", {"name": "fade", "arguments": '{"secs": 4}'})]
        reply = ap.parse_reply(ap.OPENAI_WIRE, data)
        assert reply["stop_reason"] == "tool_use"
        assert reply["content"] == [
            {"type": "tool_use", "id": "call_a", "name": "set_color", "input": {"hue": 30}},
            {"type": "tool_use", "id": "call_b", "name": "fade", "input": {"secs": 4}}]

    def test_calls_arriving_out_of_order_come_back_by_index(self):
        lines = [_chunk(_call_delta(1, id="b", name="two", arguments="{}")),
                 _chunk(_call_delta(0, id="a", name="one", arguments="{}")), _chunk(finish="tool_calls")]
        calls = ap.assemble_openai_stream(lines)["choices"][0]["message"]["tool_calls"]
        assert [c["id"] for c in calls] == ["a", "b"]

    def test_a_gateway_that_leaves_out_the_index(self):
        lines = [_chunk({"tool_calls": [{"id": "a", "function": {"name": "one", "arguments": '{"x"'}}]}),
                 _chunk({"tool_calls": [{"function": {"arguments": ": 1}"}}]}),
                 _chunk({"tool_calls": [{"id": "b", "function": {"name": "two", "arguments": "{}"}}]}),
                 _chunk(finish="tool_calls")]
        calls = ap.assemble_openai_stream(lines)["choices"][0]["message"]["tool_calls"]
        assert [(c["id"], c["function"]["arguments"]) for c in calls] == [("a", '{"x": 1}'), ("b", "{}")]

    def test_usage_comes_from_the_last_chunk_that_has_it(self):
        lines = [_chunk({"content": "x"}, usage={"total_tokens": 1}), _chunk(finish="length"),
                 _chunk(choices=False, usage=self.USAGE)]
        data = ap.assemble_openai_stream(lines)
        assert data["usage"] == self.USAGE
        assert ap.parse_reply(ap.OPENAI_WIRE, data)["stop_reason"] == "max_tokens"

    def test_no_usage_when_the_stream_ends_before_that_chunk(self):
        data = ap.assemble_openai_stream([_chunk({"content": "x"}), _chunk(finish="stop")])
        assert data["usage"] is None

    def test_a_stream_cut_off_mid_way(self):
        lines = [_chunk({"content": "he"}), _chunk({"content": "llo, wor"})]
        with pytest.raises(ValueError, match="before it finished"):
            ap.assemble_openai_stream(lines)
        with pytest.raises(ValueError, match="before it finished"):
            ap.assemble_openai_stream([])

    def test_a_tool_call_cut_off_mid_way(self):
        lines = [_chunk(_call_delta(0, id="a", name="set_color", arguments='{"hue"'))]
        with pytest.raises(ValueError, match="before it finished"):
            ap.assemble_openai_stream(lines)

    def test_an_error_chunk(self):
        lines = [_chunk({"content": "x"}), 'data: {"error": {"message": "Overloaded", "type": "server_error"}}']
        with pytest.raises(ValueError, match="Overloaded"):
            ap.assemble_openai_stream(lines)

    def test_comment_lines_are_reply_headers(self):
        late = {}
        lines = [b": X-Note: 4 left", b"", _chunk({"content": "x"}).encode(), b": ping", _chunk(finish="stop").encode(),
                 b": X-Credits: 12", b"data: [DONE]"]
        ap.assemble_openai_stream(lines, late)
        assert late == {"X-Note": "4 left", "X-Credits": "12"}

    def test_bytes_and_blank_lines(self):
        lines = [line.encode() for line in (_chunk({"content": "é"}), "", _chunk(finish="stop"), "")]
        message = ap.assemble_openai_stream(lines)["choices"][0]["message"]
        assert message["content"] == "é"
