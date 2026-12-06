"""ai_models: which model Chat and Ask AI on a cue use."""
import ai_models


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
