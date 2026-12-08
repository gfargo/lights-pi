"""ai_models: which model Chat and Ask AI on a cue use."""
import ai_models
import pytest


def test_resolve_order_saved_then_env_then_base():
    env = {"OPENAI_EDIT_MODEL": "gpt-6.1-terra"}
    saved = {"openai": {"cue_edit": "gpt-6-luna"}}
    assert ai_models.resolve("openai", "cue_edit", saved, env, "gpt-4.1") == "gpt-6-luna"
    assert ai_models.resolve("openai", "cue_edit", {}, env, "gpt-4.1") == "gpt-6.1-terra"
    assert ai_models.resolve("openai", "cue_edit", {}, {}, "gpt-4.1") == "gpt-4.1"
    assert ai_models.resolve("openai", "chat", saved, env, "gpt-4.1") == "gpt-4.1"


def test_bad_env_model_is_ignored():
    assert ai_models.env_model("openai", "cue_edit", {"OPENAI_EDIT_MODEL": "two words"}, "base") == "base"


def test_normalize_drops_junk():
    raw = {"openai": {"chat": " gpt-6-luna ", "cue_edit": "bad id", "x": "y"}, "ollama": {"chat": "llama"},
           "anthropic": "nope"}
    assert ai_models.normalize(raw) == {"openai": {"chat": "gpt-6-luna"}, "anthropic": {}}
    assert ai_models.normalize(None) == {"openai": {}, "anthropic": {}}


def test_parse_update():
    saved, errors = ai_models.parse_update({"openai": {"chat": "", "cue_edit": "gpt-6.1-terra"}})
    assert errors == [] and saved == {"openai": {"cue_edit": "gpt-6.1-terra"}, "anthropic": {}}
    assert ai_models.parse_update({"ollama": {}})[1]
    assert ai_models.parse_update({"openai": {"cue_edit": "a b"}})[1]
    assert ai_models.parse_update({"openai": {"tea": "x"}})[1]
    assert ai_models.parse_update([])[1]


def test_describe_lists_chain_providers_only():
    view = ai_models.describe({"anthropic": {"cue_edit": "claude-sonnet-5-5"}}, {},
                              {"anthropic": "claude-haiku-5-5", "openai": "gpt-4.1"}, ["anthropic"])
    assert [p["provider"] for p in view["providers"]] == ["anthropic"]
    uses = {u["purpose"]: u for u in view["providers"][0]["uses"]}
    assert uses["cue_edit"] == {"purpose": "cue_edit", "label": "Ask AI on a cue", "model": "claude-sonnet-5-5",
                                "saved": "claude-sonnet-5-5", "default": "claude-haiku-5-5",
                                "env": "ANTHROPIC_EDIT_MODEL"}
    assert uses["chat"]["env"] is None
    assert view["providers"][0]["suggestions"]


class TestOpenAIExtraParams:
    @pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.1-terra", "gpt-5.6-luna", "GPT-6-Sol", "o3", "o4-mini"])
    def test_reasoning_models_switch_reasoning_off_to_use_tools(self, model):
        assert ai_models.openai_extra_params(model) == {"reasoning_effort": "none"}

    @pytest.mark.parametrize("model", ["gpt-4.1", "gpt-4o", "gpt-4o-mini", "", None, "my-proxy-model"])
    def test_older_models_get_nothing(self, model):
        assert ai_models.openai_extra_params(model) == {}

    @pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-astra", "GPT-6.1-Sol", " gpt-6.2-sol ", "gpt-6.2-sol-2026-12-01"])
    def test_models_that_refuse_none_are_not_sent_it(self, model):
        assert ai_models.openai_extra_params(model) == {}


class TestOpenAIToolsRefusal:
    @pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-astra", "gpt-6.1-sol", "GPT-6.2-SOL"])
    def test_models_that_refuse_none_are_named(self, model):
        msg = ai_models.openai_tools_refusal(model)
        assert model in msg and "gpt-6.1-terra" in msg and "AI models" in msg

    @pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.1-terra", "gpt-6-sol", "gpt-6.1-solar",
                                       "gpt-6.20-sol", "gpt-4.1", "", None])
    def test_other_models_pass(self, model):
        assert ai_models.openai_tools_refusal(model) == ""

    def test_saving_one_for_chat_is_refused(self):
        saved, errors = ai_models.parse_update({"openai": {"chat": "gpt-6.2-sol"}})
        assert saved is None and "gpt-6.2-sol" in errors[0] and "gpt-6-luna" in errors[0]

    def test_other_providers_are_not_checked(self):
        # Not an OpenAI model, but the check is OpenAI's alone.
        saved, errors = ai_models.parse_update({"anthropic": {"chat": "gpt-6.2-sol"}})
        assert errors == [] and saved["anthropic"] == {"chat": "gpt-6.2-sol"}


class TestApiErrorMessage:
    def test_openai_shape(self):
        body = {"error": {"message": "Unsupported value: 'temperature'", "type": "invalid_request_error"}}
        assert ai_models.api_error_message(body) == "Unsupported value: 'temperature'"

    def test_string_error(self):
        assert ai_models.api_error_message({"error": "nope"}) == "nope"

    @pytest.mark.parametrize("body", [None, [], {}, {"error": None}, "text"])
    def test_nothing_useful(self, body):
        assert ai_models.api_error_message(body) == ""


class TestAnthropicToolChoice:
    @pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-1", "claude-fable-5-2",
                                       "claude-mythos-5-1", "claude-mythos-5-2", "us.anthropic.claude-opus-5-5"])
    def test_models_that_refuse_forced_tool_use_get_auto(self, model):
        assert ai_models.refuses_forced_tool_use(model)
        assert ai_models.anthropic_tool_choice("any", model) == {"type": "auto"}

    @pytest.mark.parametrize("model", ["claude-haiku-5-5", "claude-sonnet-5", "claude-opus-5", "claude-sonnet-5-50",
                                       "claude-fable-5-3", "test-model", "", None])
    def test_other_models_keep_any(self, model):
        assert not ai_models.refuses_forced_tool_use(model)
        assert ai_models.anthropic_tool_choice("any", model) == {"type": "any"}

    def test_no_choice_sends_none(self):
        assert ai_models.anthropic_tool_choice(None, "claude-sonnet-5-5") is None
        assert ai_models.anthropic_tool_choice("", "claude-haiku-5-5") is None

    def test_auto_passes_through(self):
        assert ai_models.anthropic_tool_choice("auto", "claude-sonnet-5-5") == {"type": "auto"}
