"""AI providers and the order they are tried in: the pure half.

A *provider* is one place an AI request can go. Three are built in
(Anthropic, OpenAI and Ollama, with the user's own settings from ``.env``);
an installed extension can register more with ``ctx.add_ai_provider()``,
for example a company gateway or a proxy on the local network. Every AI
call the server makes walks the *chain*: the providers in order, skipping
any that say they aren't available, moving on when one fails in a way that
another could get right, and stopping with a plain message when none can.

Also here: the two wire formats (Anthropic Messages and OpenAI Chat
Completions), translated to and from the Anthropic-style blocks the rest of
the server speaks.

No Flask, no network, no disk: app.py does the HTTP and reads the setting.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import ai_models

ANTHROPIC_WIRE = "anthropic-messages"
OPENAI_WIRE = "openai-chat"
OLLAMA_WIRE = "ollama-generate"
# What an extension's provider may speak. Both can call tools.
EXTENSION_WIRES = (ANTHROPIC_WIRE, OPENAI_WIRE)

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
OLLAMA_URL = "http://localhost:11434/api/generate"
ANTHROPIC_VERSION = "2023-06-01"

BUILTIN_LABELS = {"anthropic": "Anthropic", "openai": "OpenAI", "ollama": "Ollama"}


def anthropic_headers(api_key: str) -> dict[str, str]:
    return {"Content-Type": "application/json", "x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION}


def openai_headers(api_key: str) -> dict[str, str]:
    return {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}


@dataclass(frozen=True)
class Provider:
    """One place an AI request can go.

    *endpoint*, *headers* (given the purpose) and *available* are called for
    each request; *available* must answer from what is already on this
    machine, never the network. *model* is the model to ask for (a string,
    or a function of the purpose); None means the user's configured model
    for the wire format. *meta* turns the reply's HTTP headers (one dict
    per request) into what the UI may show about the answer. *files* says it
    takes a ``document`` block (a PDF) with the request.
    """
    id: str
    label: str
    wire: str
    endpoint: Callable[[], str]
    headers: Callable[[str], Mapping[str, str]]
    available: Callable[[], bool]
    tools: bool = True
    model: str | Callable[[str], str] | None = None
    meta: Callable[[list], Any] | None = None
    builtin: bool = False
    files: bool = False

    def is_available(self) -> bool:
        try:
            return bool(self.available())
        except Exception:
            return False


def builtin(provider_id: str, api_key: str, model: str) -> Provider:
    """One of the three built-ins, with the key and model it would use now."""
    if provider_id == "anthropic":
        return Provider(provider_id, "Anthropic", ANTHROPIC_WIRE, lambda: ANTHROPIC_URL,
                        lambda purpose: anthropic_headers(api_key), lambda: bool(api_key),
                        model=model, builtin=True, files=True)
    if provider_id == "openai":
        return Provider(provider_id, "OpenAI", OPENAI_WIRE, lambda: OPENAI_URL,
                        lambda purpose: openai_headers(api_key), lambda: bool(api_key),
                        model=model, builtin=True, files=True)
    return Provider("ollama", "Ollama", OLLAMA_WIRE, lambda: OLLAMA_URL,
                    lambda purpose: {"Content-Type": "application/json"}, lambda: True,
                    tools=False, model=model, builtin=True)


# ---------------------------------------------------------------------------
# The chain
# ---------------------------------------------------------------------------

def env_chain(purpose: str, tool_chain: Iterable[str], primary: str, need_tools: bool) -> list[str]:
    """The built-ins ``.env`` asks for, in order.

    *tool_chain* is AI_PROVIDER_FAILOVER (or AI_PROVIDER), which only holds
    providers that call tools. Ollama can't, so it joins only the calls
    that need none, and only when it is AI_PROVIDER. Conversation summaries
    are not made at all with Ollama as AI_PROVIDER.
    """
    chain = list(tool_chain)
    if primary != "ollama" or need_tools:
        return chain
    if purpose == "summary":
        return []
    return ["ollama", *chain]


def resolve_chain(providers: Mapping[str, Provider], from_env: Iterable[str],
                  saved: Iterable[str], need_tools: bool) -> list[Provider]:
    """The providers to try, in order.

    With extension providers registered, the default is those first, then
    what ``.env`` says; a saved order replaces it. With none, the chain is
    what ``.env`` says and a saved order is ignored.
    """
    extras = [pid for pid, p in providers.items() if not p.builtin]
    order = [pid for pid in saved if pid in providers] if extras else []
    if not order:
        order = extras + list(from_env)
    chain: list[Provider] = []
    for pid in order:
        provider = providers.get(pid)
        if provider is None or provider in chain or (need_tools and not provider.tools):
            continue
        chain.append(provider)
    return chain


def parse_order(body: Any, known: Iterable[str]) -> tuple[list[str] | None, str | None]:
    """A PUT body {"order": [provider id, ...]} → (order, error). An empty
    list goes back to the default order."""
    order = body.get("order") if isinstance(body, dict) else None
    if not isinstance(order, list) or not all(isinstance(x, str) for x in order):
        return None, 'Send {"order": [provider id, ...]}.'
    known = set(known)
    unknown = [x for x in order if x not in known]
    if unknown:
        return None, f"Unknown provider {unknown[0]!r}."
    return list(dict.fromkeys(order)), None


def normalize_order(raw: Any) -> list[str]:
    """The saved setting file → a list of ids; [] when unset or unreadable."""
    order = raw.get("order") if isinstance(raw, dict) else None
    if not isinstance(order, list):
        return []
    return list(dict.fromkeys(x for x in order if isinstance(x, str)))


def failover_status(status: int | None, *, builtin_provider: bool = True) -> bool:
    """Whether an HTTP error from one provider is worth trying the next:
    server errors, rate limits, and "can't serve you" (402, 403). An
    extension's provider is also skipped on 401, since its credentials are
    its own business; a built-in 401 is a wrong key the user must see.
    A 400, 404 or 413 would fail the same way anywhere."""
    if status is None:
        return False
    if status >= 500 or status in (429, 402, 403):
        return True
    return status == 401 and not builtin_provider


def run_chain(chain: list[Provider], attempt: Callable[[Provider], dict], *,
              breaker_open: Callable[[str], bool] = lambda pid: False,
              record_failure: Callable[[str], None] = lambda pid: None,
              record_success: Callable[[str], None] = lambda pid: None,
              warn: Callable[..., None] = lambda event, **kw: None) -> dict:
    """Try *attempt* on each provider in turn.

    *attempt* returns a result dict; ``stop_reason == "error"`` marks a
    failure, ``should_failover`` says another provider may do better. The
    result comes back with ``served_by``, ``switched`` (an earlier choice
    was passed over) and ``attempts``. When no provider answered,
    ``served_by`` is None.
    """
    attempts: list[dict] = []
    available = {p.id: p.is_available() for p in chain}
    # Skipping on an open breaker only makes sense with somewhere else to go:
    # with one usable provider it would only manufacture an outage window.
    several = sum(available.values()) > 1
    failures: list[dict] = []

    for provider in chain:
        if not available[provider.id]:
            reason = "no_api_key" if provider.builtin else "unavailable"
            warn("ai_provider_skipped", provider=provider.id, reason=reason)
            attempts.append({"provider": provider.id, "skipped": reason})
            continue
        if several and breaker_open(provider.id):
            warn("ai_provider_skipped", provider=provider.id, reason="breaker_open")
            attempts.append({"provider": provider.id, "skipped": "breaker_open"})
            continue

        result = attempt(provider)
        if result.get("stop_reason") == "error" and result.get("should_failover"):
            record_failure(provider.id)
            warn("ai_provider_failed", provider=provider.id, http_status=result.get("http_status"),
                 error=result.get("error"))
            attempts.append({"provider": provider.id, "error": result.get("error"),
                             "http_status": result.get("http_status")})
            failures.append(result)
            continue

        if result.get("stop_reason") != "error":
            record_success(provider.id)
        result["served_by"] = provider.id
        # An extension provider that simply isn't set up is not a "switch".
        result["switched"] = any(a.get("skipped") != "unavailable" for a in attempts)
        result["attempts"] = attempts
        return result

    # Nobody answered. With one real failure, its own message says most.
    if len(failures) == 1:
        error, status = failures[0].get("error"), failures[0].get("http_status")
    else:
        error = "All providers in failover chain failed or are unavailable."
        status = failures[-1].get("http_status") if failures else None
    return {"stop_reason": "error", "error": error, "http_status": status, "should_failover": False,
            "served_by": None, "switched": False, "attempts": attempts}


def error_text(label: str, status: int | None, body: Any, fallback: str) -> str:
    """What to show for an extension provider's refusal: its own words."""
    message = ai_models.api_error_message(body)
    if message:
        return f"{label}: {message}"
    return f"{label}: HTTP {status}" if status else f"{label}: {fallback}"


# ---------------------------------------------------------------------------
# Forced tool use
# ---------------------------------------------------------------------------
# ai_models.anthropic_tool_choice() covers the models known to refuse it.


def is_tool_choice_refusal(status: int | None, body: Any) -> bool:
    """A 400 about tool_choice, from a model not on that list."""
    return status == 400 and "tool_choice" in ai_models.api_error_message(body)


def openai_tool_choice(tool_choice: str | None) -> str | None:
    return "required" if tool_choice == "any" else tool_choice


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------

def anthropic_tools(tools: Iterable[Mapping]) -> list[dict]:
    return [{"name": t["name"], "description": t.get("description", ""), "input_schema": t["input_schema"]}
            for t in tools]


def openai_tools(tools: Iterable[Mapping]) -> list[dict]:
    return [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                              "parameters": t["input_schema"]}}
            for t in tools]


# Blocks that carry a file, usually as base64. They must never reach a model as
# text: a wire either sends them as a file or refuses the request.
_FILE_BLOCKS = ("document", "image")


class UnsupportedBlock(ValueError):
    """A content block the wire can't send. Another try would fail the same way."""


def _block_type(block: Any) -> Any:
    return block.get("type") if isinstance(block, Mapping) else None


def _user_blocks(messages: Iterable[Mapping]) -> Iterable[Any]:
    """Every block of every user message, tool results' own content included."""
    for m in messages:
        if m.get("role") != "user" or not isinstance(m.get("content"), list):
            continue
        for block in m["content"]:
            yield block
            if _block_type(block) == "tool_result" and isinstance(block.get("content"), list):
                yield from block["content"]


def has_documents(messages: Iterable[Mapping]) -> bool:
    return any(_block_type(b) == "document" for b in _user_blocks(messages))


def _openai_file(block: Mapping) -> dict:
    """A base64 PDF ``document`` block as an inline ``file`` content part. It
    goes with the request, never through the Files API (which keeps the file
    and isn't zero-data-retention eligible). PDF is the only type Chat
    Completions takes this way."""
    source = block.get("source")
    if (block.get("type") != "document" or not isinstance(source, Mapping) or source.get("type") != "base64"
            or source.get("media_type") != "application/pdf" or not isinstance(source.get("data"), str)
            or not source["data"]):
        kind = source.get("media_type") or source.get("type") if isinstance(source, Mapping) else None
        raise UnsupportedBlock("Only a base64 PDF document can be sent as a file to an OpenAI-style "
                               f"provider, not this {block.get('type')} block ({kind or 'no source'}).")
    name = str(block.get("title") or "document")
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return {"type": "file", "file": {"filename": name, "file_data": f"data:application/pdf;base64,{source['data']}"}}


def openai_messages(messages: Iterable[Mapping], system: str | None) -> list[dict]:
    """Anthropic-style history as Chat Completions messages. A user message
    with a file becomes one message holding its text and file parts, after
    any tool results. UnsupportedBlock for a file that can't be sent."""
    out: list[dict] = [{"role": "system", "content": system}] if system else []
    for m in messages:
        content = m["content"]
        if m["role"] == "user":
            if not isinstance(content, list):
                out.append({"role": "user", "content": content})
                continue
            together = any(_block_type(b) in _FILE_BLOCKS for b in content)
            parts: list[dict] = []
            for block in content:
                if _block_type(block) == "tool_result":
                    result = block.get("content", "")
                    if isinstance(result, list) and any(_block_type(b) in _FILE_BLOCKS for b in result):
                        raise UnsupportedBlock("An OpenAI-style provider can't take a file in a tool result.")
                    out.append({"role": "tool", "tool_call_id": block.get("tool_use_id"), "content": result})
                    continue
                if _block_type(block) in _FILE_BLOCKS:
                    parts.append(_openai_file(block))
                    continue
                text = block.get("text", "") if _block_type(block) == "text" else str(block)
                if together:
                    parts.append({"type": "text", "text": text})
                else:
                    out.append({"role": "user", "content": text})
            if parts:
                out.append({"role": "user", "content": parts})
        elif m["role"] == "assistant":
            if not isinstance(content, list):
                out.append({"role": "assistant", "content": content})
                continue
            texts, calls = [], []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    texts.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    calls.append({"id": block.get("id"), "type": "function",
                                  "function": {"name": block.get("name"),
                                               "arguments": json.dumps(block.get("input", {}) or {})}})
            msg: dict = {"role": "assistant", "content": "\n".join(texts) or None}
            if calls:
                msg["tool_calls"] = calls
            elif msg["content"] is None:  # only thinking blocks, say
                msg["content"] = ""
            out.append(msg)
    return out


def openai_blocks(message: Mapping) -> list[dict]:
    """A Chat Completions reply as Anthropic-style content blocks."""
    blocks: list[dict] = []
    if message.get("content"):
        blocks.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls") or []:
        try:
            args = json.loads(call["function"]["arguments"])
        except (ValueError, KeyError):
            args = {}
        blocks.append({"type": "tool_use", "id": call["id"], "name": call["function"]["name"], "input": args})
    return blocks


SCHEMA_WIRES = (ANTHROPIC_WIRE, OPENAI_WIRE)
_SCHEMA_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def supports_schema(wire: str) -> bool:
    """Whether *wire* has a structured-output parameter of its own. Ollama's
    generate endpoint doesn't, and a request is never rewritten to ask for
    JSON in the prompt instead."""
    return wire in SCHEMA_WIRES


def schema_error(schema: Any) -> str | None:
    """Why *schema* (``{"name": ..., "schema": {...}}``) can't be sent, or
    None when it can."""
    if not isinstance(schema, Mapping):
        return 'schema must be {"name": ..., "schema": {...}}'
    name, body = schema.get("name"), schema.get("schema")
    if not isinstance(name, str) or not _SCHEMA_NAME.fullmatch(name):
        return "schema name must be 1 to 64 letters, digits, underscores or dashes"
    if not isinstance(body, Mapping) or not body:
        return "schema.schema must be a JSON Schema object"
    return None


def request_body(wire: str, model: str, messages: list, *, system: str | None = None,
                 tools: list | None = None, max_tokens: int | None = None,
                 tool_choice: str | None = None, schema: Mapping | None = None) -> dict:
    """One request's JSON body in *wire* format. Messages and tools are
    Anthropic-style. *schema* (``{"name", "schema"}``) asks for a reply that
    is a JSON document of that shape, through the wire's own parameter;
    ValueError when the schema is malformed or the wire has none, and
    UnsupportedBlock for a file the wire can't send."""
    if schema is not None:
        problem = schema_error(schema)
        if problem is None and not supports_schema(wire):
            problem = f"the {wire} wire has no structured output"
        if problem:
            raise ValueError(problem)
    if wire == ANTHROPIC_WIRE:
        body: dict = {"model": model, "max_tokens": max_tokens or 4096, "messages": messages}
        if system:
            body["system"] = system
        if schema is not None:
            body["output_config"] = {"format": {"type": "json_schema", "schema": dict(schema["schema"])}}
        if tools:
            body["tools"] = anthropic_tools(tools)
            choice = ai_models.anthropic_tool_choice(tool_choice, model)
            if choice:
                body["tool_choice"] = choice
        return body
    if wire == OPENAI_WIRE:
        body = {"model": model, "messages": openai_messages(messages, system)}
        if max_tokens:
            # max_tokens is refused by OpenAI's reasoning models.
            body["max_completion_tokens"] = max_tokens
        if tools:
            body["tools"] = openai_tools(tools)
            body.update(ai_models.openai_extra_params(model))
            if tool_choice:
                body["tool_choice"] = openai_tool_choice(tool_choice)
        if schema is not None:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": schema["name"], "schema": dict(schema["schema"]), "strict": True}}
        return body
    if wire == OLLAMA_WIRE:
        if any(_block_type(b) in _FILE_BLOCKS for b in _user_blocks(messages)):
            raise UnsupportedBlock("Ollama's generate endpoint can't take a file.")
        text = "\n\n".join(text_of(m["content"]) for m in messages)
        return {"model": model, "prompt": f"{system}\n\n{text}" if system else text, "stream": False}
    raise ValueError(f"unknown wire format {wire!r}")


def can_stream(wire: str) -> bool:
    return wire in (ANTHROPIC_WIRE, OPENAI_WIRE)


def with_stream(wire: str, body: dict) -> dict:
    """*body* with streaming switched on where the wire has it (Anthropic
    Messages, OpenAI Chat); other wires get it back unchanged."""
    if wire == ANTHROPIC_WIRE:
        return {**body, "stream": True}
    if wire == OPENAI_WIRE:
        return {**body, "stream": True, "stream_options": {"include_usage": True}}
    return body


# ---------------------------------------------------------------------------
# Replies
# ---------------------------------------------------------------------------

_OPENAI_STOP = {"stop": "end_turn", "tool_calls": "tool_use", "length": "max_tokens"}


def text_of(content: Any) -> str:
    """All the text in a message's content. A reply can open with a thinking
    block, so the first block is not necessarily the answer."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def parsed_json(content: Any) -> dict | None:
    """The JSON object a structured-output reply holds, or None when its text
    isn't one (cut off by max_tokens, a refusal, or a gateway that ignored the
    schema)."""
    try:
        value = json.loads(text_of(content))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def parse_reply(wire: str, data: Any) -> dict:
    """{content (Anthropic-style blocks), stop_reason, usage, model} from a
    reply's JSON. Raises ValueError when it isn't a reply at all (a captive
    portal's page, an empty object)."""
    try:
        if wire == ANTHROPIC_WIRE:
            content = data["content"]
            if not isinstance(content, list):
                raise ValueError("content is not a list")
            return {"content": content, "stop_reason": data.get("stop_reason") or "end_turn",
                    "usage": data.get("usage"), "model": data.get("model")}
        if wire == OPENAI_WIRE:
            choice = data["choices"][0]
            finish = choice.get("finish_reason")
            return {"content": openai_blocks(choice["message"]),
                    "stop_reason": _OPENAI_STOP.get(finish, finish or "end_turn"),
                    "usage": data.get("usage"), "model": data.get("model")}
        if wire == OLLAMA_WIRE:
            return {"content": [{"type": "text", "text": str(data["response"])}], "stop_reason": "end_turn",
                    "usage": None, "model": data.get("model")}
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise ValueError(f"unexpected reply: {type(e).__name__}: {e}") from e
    raise ValueError(f"unknown wire format {wire!r}")


def _sse_data(lines: Iterable[str | bytes], late_headers: dict | None) -> Iterable[str]:
    """The payload of each ``data:`` line of an event stream. A proxy that
    only knows something at the end can send it as a comment line,
    ``: Name: value``; those are collected in *late_headers*."""
    for line in lines:
        if isinstance(line, bytes):
            line = line.decode("utf-8", "replace")
        if line.startswith(":") and late_headers is not None:
            name, sep, value = line[1:].partition(":")
            if sep:
                late_headers[name.strip()] = value.strip()
        if line.startswith("data:"):
            yield line[5:].strip()


def assemble_anthropic_stream(lines: Iterable[str | bytes], late_headers: dict | None = None) -> dict:
    """The final message from a Messages API event stream, in the shape a
    non-streamed reply has. Raises ValueError on an error event or a stream
    that stops early. Comment lines go to *late_headers* (see _sse_data)."""
    message: dict | None = None
    blocks: dict[int, dict] = {}
    partial_json: dict[int, str] = {}
    finished = False
    for payload in _sse_data(lines, late_headers):
        event = json.loads(payload)
        kind = event.get("type")
        if kind == "message_start":
            message = dict(event["message"])
        elif kind == "content_block_start":
            blocks[event["index"]] = dict(event["content_block"])
        elif kind == "content_block_delta":
            block, delta = blocks[event["index"]], event["delta"]
            if delta["type"] == "text_delta":
                block["text"] = block.get("text", "") + delta["text"]
            elif delta["type"] == "input_json_delta":
                partial_json[event["index"]] = partial_json.get(event["index"], "") + delta["partial_json"]
            elif delta["type"] == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta["thinking"]
            elif delta["type"] == "signature_delta":
                block["signature"] = block.get("signature", "") + delta["signature"]
        elif kind == "content_block_stop":
            raw = partial_json.pop(event["index"], "")
            if raw:
                blocks[event["index"]]["input"] = json.loads(raw)
        elif kind == "message_delta" and message is not None:
            message.update(event.get("delta") or {})
            message["usage"] = {**(message.get("usage") or {}), **(event.get("usage") or {})}
        elif kind == "message_stop":
            finished = True
        elif kind == "error":
            raise ValueError(ai_models.api_error_message(event) or "the stream reported an error")
    if message is None or not finished:
        raise ValueError("the reply stopped before it finished")
    message["content"] = [blocks[i] for i in sorted(blocks)]
    return message


def assemble_openai_stream(lines: Iterable[str | bytes], late_headers: dict | None = None) -> dict:
    """The final reply from a Chat Completions event stream (requested with
    ``stream_options.include_usage``), in the shape a non-streamed reply has,
    so parse_reply() reads it: text deltas are joined, tool call deltas are
    joined by index, and usage comes from the last chunk that carries it.
    Raises ValueError on an error chunk or a stream that stops before a
    ``finish_reason`` arrives (one cut off before the usage-only chunk still
    answers, with usage None).

    Comment lines go to *late_headers* as on the Anthropic wire. Only the
    first choice is read."""
    model: str | None = None
    usage: Any = None
    finish: str | None = None
    texts: list[str] = []
    calls: dict[int, dict] = {}
    for payload in _sse_data(lines, late_headers):
        if payload == "[DONE]":
            break
        chunk = json.loads(payload)
        if not isinstance(chunk, dict):
            continue
        if chunk.get("error"):
            raise ValueError(ai_models.api_error_message(chunk) or "the stream reported an error")
        model = model or chunk.get("model")
        if chunk.get("usage"):
            usage = chunk["usage"]
        choices = chunk.get("choices") or []
        if not choices:
            continue  # the usage-only chunk that closes the stream
        choice = choices[0]
        delta = choice.get("delta") or {}
        if delta.get("content"):
            texts.append(delta["content"])
        for tc in delta.get("tool_calls") or []:
            index = tc.get("index")
            if index is None:  # a gateway that leaves it out: a new id starts a new call
                index = len(calls) if tc.get("id") or not calls else max(calls)
            call = calls.setdefault(index, {"id": None, "type": "function",
                                            "function": {"name": "", "arguments": ""}})
            call["id"] = call["id"] or tc.get("id")
            function = tc.get("function") or {}
            if function.get("name") and not call["function"]["name"]:
                call["function"]["name"] = function["name"]
            call["function"]["arguments"] += function.get("arguments") or ""
        finish = choice.get("finish_reason") or finish
    if finish is None:
        raise ValueError("the reply stopped before it finished")
    message: dict = {"role": "assistant", "content": "".join(texts) or None}
    if calls:
        message["tool_calls"] = [calls[i] for i in sorted(calls)]
    return {"model": model, "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": usage}
