"""ctx.ai_messages() with a PDF, and ctx.ai_file_input, end to end.

Fake providers: HTTP is scripted at requests.post; the loader, the chain and
the request building are the real ones.
"""
import json

import extensions
import pytest
import requests

GATEWAY = "http://gateway.test/v1/chat/completions"
MESSAGES = [{"role": "user", "content": [
    {"type": "text", "text": "Read these pages."},
    {"type": "document", "title": "pages-1-10.pdf",
     "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjc="}},
]}]


class _EP:
    dist = None

    def __init__(self, name, register):
        self.name, self._register = name, register

    def load(self):
        return self._register


def _reply(url):
    if "anthropic" in url:
        body = {"content": [{"type": "text", "text": "read"}], "stop_reason": "end_turn", "model": "claude"}
    else:
        body = {"choices": [{"message": {"role": "assistant", "content": "read"}, "finish_reason": "stop"}],
                "model": "gpt"}
    resp = requests.Response()
    resp.status_code = 200
    resp._content = json.dumps(body).encode()
    return resp


@pytest.fixture
def rig(monkeypatch, tmp_path, flask_client):
    """The app with the user's own OpenAI key and Anthropic behind it, and an
    extension that can add a gateway of its own."""
    import app as app_module

    state = {"sent": [], "app": app_module}

    def fake_post(url, headers=None, json=None, timeout=None, stream=False):
        state["sent"].append({"url": url, "body": json})
        return _reply(url)

    def load(files=None, available=lambda: True):
        def register(ctx):
            state["ctx"] = ctx
            if files is None:
                return
            ctx.add_ai_provider("gateway", label="Acme gateway", wire="openai-chat", endpoint=lambda: GATEWAY,
                                headers=lambda purpose: {}, available=available, files=files)

        core = extensions.Core(data_dir=tmp_path / "extensions", ai_messages=app_module._ai_messages,
                               ai_file_input=app_module._ai_file_input, log=app_module.log)
        registry = extensions.load_all(app_module.app, core, {}, entry_points=[_EP("acme", register)])
        assert registry.get("acme").status == "loaded", registry.get("acme").error
        monkeypatch.setattr(app_module, "EXTENSIONS", registry)
        return state["ctx"]

    def env(provider="openai", *, failover=("openai",), openai="own-key", anthropic="", model="gpt-4.1"):
        monkeypatch.setattr(app_module, "AI_PROVIDER", provider)
        monkeypatch.setattr(app_module, "_AI_FAILOVER_CHAIN", list(failover))
        monkeypatch.setattr(app_module, "_OPENAI_API_KEY", openai)
        monkeypatch.setattr(app_module, "_ANTHROPIC_API_KEY", anthropic)
        monkeypatch.setattr(app_module, "_OPENAI_MODEL", model)

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(app_module, "_provider_breaker", {})
    env()
    state["load"], state["env"] = load, env
    return state


def _send(ctx):
    return ctx.ai_messages("script", messages=MESSAGES)


def _urls(rig):
    return [s["url"] for s in rig["sent"]]


def test_openai_gets_the_pdf_inline(rig):
    ctx = rig["load"]()
    assert ctx.ai_file_input is True
    assert _send(ctx)["success"]
    assert _urls(rig) == ["https://api.openai.com/v1/chat/completions"]  # one request, no Files API upload
    assert rig["sent"][0]["body"]["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "Read these pages."},
        {"type": "file", "file": {"filename": "pages-1-10.pdf",
                                  "file_data": "data:application/pdf;base64,JVBERi0xLjc="}},
    ]}]


def test_anthropic_gets_the_block_as_it_is(rig):
    rig["env"]("anthropic", failover=("anthropic",), anthropic="own-key")
    ctx = rig["load"]()
    assert ctx.ai_file_input is True
    assert _send(ctx)["success"]
    assert rig["sent"][0]["body"]["messages"] == MESSAGES


@pytest.mark.parametrize("env", [
    {"provider": "ollama", "failover": ()},
    {"model": "o3-mini"},
])
def test_a_provider_that_cannot_take_it_says_so_and_sends_nothing(rig, env):
    rig["env"](**env)
    ctx = rig["load"]()
    assert ctx.ai_file_input is False
    result = _send(ctx)
    assert result["success"] is False and "can take a file" in result["error"]
    assert rig["sent"] == []


def test_no_provider_at_all(rig):
    rig["env"](openai="")
    ctx = rig["load"]()
    assert ctx.ai_file_input is False
    assert _send(ctx)["error"] == "No AI provider is available."


def test_an_extension_provider_without_files_is_passed_over(rig):
    ctx = rig["load"](files=False)
    assert ctx.ai_file_input is False  # it is the one a request goes to
    assert _send(ctx)["provider"] == "openai"
    assert _urls(rig) == ["https://api.openai.com/v1/chat/completions"]
    assert ctx.ai_messages("script", messages=[{"role": "user", "content": "go"}])["provider"] == "acme.gateway"


def test_an_extension_provider_with_files_gets_the_pdf(rig):
    ctx = rig["load"](files=True)
    assert ctx.ai_file_input is True
    assert _send(ctx)["provider"] == "acme.gateway"
    assert rig["sent"][0]["body"]["messages"][0]["content"][1]["type"] == "file"


def test_it_follows_availability(rig):
    on = {"gateway": True}
    ctx = rig["load"](files=False, available=lambda: on["gateway"])
    assert ctx.ai_file_input is False
    on["gateway"] = False
    assert ctx.ai_file_input is True


def test_a_text_document_is_refused_by_openai_and_not_counted_against_it(rig):
    ctx = rig["load"]()
    block = {"type": "document", "source": {"type": "base64", "media_type": "text/plain", "data": "c2VjcmV0"}}
    result = ctx.ai_messages("script", messages=[{"role": "user", "content": [block]}])
    assert result["success"] is False and result["error"].startswith("OpenAI: Only a base64 PDF")
    assert rig["sent"] == [] and rig["app"]._provider_breaker == {}


def test_chat_history_with_a_file_openai_cannot_take(rig):
    history = [{"role": "user", "content": [{"type": "image", "source": {"type": "base64"}}]}]
    result = rig["app"]._openai_chat_loop(history, [], "gpt-4.1", "sk-test")
    assert result["stop_reason"] == "error" and result["should_failover"] is False
    assert rig["sent"] == []


def test_the_server_gives_extensions_the_real_check():
    import app as app_module

    assert app_module.EXTENSIONS.core.ai_file_input is app_module._ai_file_input
