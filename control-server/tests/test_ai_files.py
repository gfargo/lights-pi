"""A PDF sent with an AI request, the pure half: which wires carry it, how, and
which providers and models can take one."""
import ai_models
import ai_providers as ap
import extensions
import pytest

PDF = {"type": "document", "title": "pages-1-10.pdf",
       "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjc="}}
PART = {"type": "file", "file": {"filename": "pages-1-10.pdf",
                                 "file_data": "data:application/pdf;base64,JVBERi0xLjc="}}


def _text(value):
    return {"type": "text", "text": value}


def _user(*blocks):
    return [{"role": "user", "content": list(blocks)}]


class TestOpenAIWire:
    def test_the_file_and_the_text_are_one_user_message(self):
        sent = ap.request_body(ap.OPENAI_WIRE, "m", _user(_text("Read these."), PDF, _text("Then stop.")),
                               system="s")["messages"]
        assert sent == [{"role": "system", "content": "s"},
                        {"role": "user", "content": [_text("Read these."), PART, _text("Then stop.")]}]

    def test_tool_results_come_before_the_file(self):
        result = {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}
        sent = ap.openai_messages(_user(PDF, result), None)
        assert sent == [{"role": "tool", "tool_call_id": "t1", "content": "ok"},
                        {"role": "user", "content": [PART]}]

    def test_text_without_a_file_is_sent_as_before(self):
        sent = ap.openai_messages(_user(_text("a"), _text("b")), None)
        assert sent == [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}]

    @pytest.mark.parametrize("title, filename", [("script", "script.pdf"), (None, "document.pdf"),
                                                 ("Act 1.PDF", "Act 1.PDF")])
    def test_the_filename(self, title, filename):
        sent = ap.openai_messages(_user({**PDF, "title": title}), None)
        assert sent[0]["content"][0]["file"]["filename"] == filename

    @pytest.mark.parametrize("block", [
        {"type": "document", "source": {"type": "base64", "media_type": "text/plain", "data": "c2VjcmV0"}},
        {"type": "document", "source": {"type": "url", "url": "https://example.com/a.pdf"}},
        {"type": "document", "source": {"type": "file", "file_id": "file-1"}},
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": ""}},
        {"type": "document"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "c2VjcmV0"}},
    ])
    def test_what_it_cannot_send_is_refused_not_sent_as_text(self, block):
        for content in (_user(block), _user({"type": "tool_result", "tool_use_id": "t", "content": [block]})):
            with pytest.raises(ap.UnsupportedBlock) as err:
                ap.request_body(ap.OPENAI_WIRE, "m", content)
            assert "c2VjcmV0" not in str(err.value)


def test_anthropic_wire_sends_the_block_as_it_is():
    messages = _user(_text("Read these."), PDF)
    assert ap.request_body(ap.ANTHROPIC_WIRE, "m", messages)["messages"] == messages


def test_ollama_refuses_a_file_rather_than_dropping_it():
    with pytest.raises(ap.UnsupportedBlock, match="can't take a file"):
        ap.request_body(ap.OLLAMA_WIRE, "m", _user(_text("Read these."), PDF))


def test_has_documents():
    assert ap.has_documents(_user(PDF))
    assert ap.has_documents(_user({"type": "tool_result", "tool_use_id": "t", "content": [PDF]}))
    assert not ap.has_documents(_user(_text("a")))
    assert not ap.has_documents([{"role": "user", "content": "a"}])


def test_the_builtins_that_take_files():
    assert {n: ap.builtin(n, "k", "m").files for n in ("anthropic", "openai", "ollama")} == {
        "anthropic": True, "openai": True, "ollama": False}


@pytest.mark.parametrize("model, takes", [
    ("gpt-4.1", True), ("gpt-4o-mini", True), ("gpt-4-turbo", True), ("gpt-6-luna", True), ("o3", True),
    ("gpt-4", False), ("gpt-4-0613", False), ("gpt-3.5-turbo", False), ("o3-mini", False),
    ("o1-mini", False),
])
def test_openai_models_that_read_images_take_files(model, takes):
    assert ai_models.openai_takes_files(model) is takes


class TestContext:
    def test_false_where_the_core_says_nothing(self, tmp_path):
        ctx = extensions.ExtensionContext("acme", extensions.Core(data_dir=tmp_path))
        assert ctx.ai_file_input is False

    def test_asks_the_core_every_time(self, tmp_path):
        answers = [True, False]
        ctx = extensions.ExtensionContext(
            "acme", extensions.Core(data_dir=tmp_path, ai_file_input=lambda: answers.pop(0)))
        assert ctx.ai_file_input is True
        assert ctx.ai_file_input is False

    def test_a_core_that_raises_counts_as_no(self, tmp_path):
        def broken():
            raise OSError("unreadable")

        ctx = extensions.ExtensionContext("acme", extensions.Core(data_dir=tmp_path, ai_file_input=broken))
        assert ctx.ai_file_input is False

    @pytest.mark.parametrize("declared, files", [({}, False), ({"files": True}, True)])
    def test_an_extension_provider_takes_files_only_when_it_says_so(self, tmp_path, declared, files):
        ctx = extensions.ExtensionContext("acme", extensions.Core(data_dir=tmp_path))
        ctx.add_ai_provider("gw", label="Gateway", wire="openai-chat", endpoint=lambda: "http://x",
                            headers=lambda purpose: {}, available=lambda: True, **declared)
        assert ctx.ai_providers[0].files is files
