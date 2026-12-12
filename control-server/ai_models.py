"""Which model each AI feature uses: the pure half.

Two purposes run through the tool-calling providers: the Chat agent
("chat") and Ask AI on a timeline cue ("cue_edit"). Each can use its own
model per provider, so a fast model can drive Chat while cue edits get a
more capable one, or the other way round.

A model comes from, first to last:
  1. the saved setting (~/.qlcplus/ai_models.json, set in Tools → AI models),
  2. the environment: OPENAI_EDIT_MODEL / ANTHROPIC_EDIT_MODEL for cue_edit,
  3. the provider's model (OPENAI_MODEL / ANTHROPIC_MODEL / AI_MODEL).

No Flask, no disk: app.py reads and writes the file.
"""
from __future__ import annotations

import re

PROVIDERS = ("openai", "anthropic")
PURPOSES = (
    ("chat", "Chat"),
    ("cue_edit", "Ask AI on a cue"),
)
PURPOSE_KEYS = tuple(k for k, _ in PURPOSES)
ENV_VARS = {
    ("openai", "cue_edit"): "OPENAI_EDIT_MODEL",
    ("anthropic", "cue_edit"): "ANTHROPIC_EDIT_MODEL",
}

# Offered in the setting's picker. Any model ID the provider accepts can be
# typed instead; these are only suggestions and are not checked here.
SUGGESTIONS = {
    "openai": [
        {"id": "gpt-6-luna", "note": "fast, low cost"},
        {"id": "gpt-6.1-terra", "note": "balanced: more capable, still quick"},
        {"id": "gpt-5.6-luna", "note": "fast, low cost (older)"},
        {"id": "gpt-5.6-terra", "note": "balanced (older)"},
        {"id": "gpt-4.1", "note": "the old default"},
    ],
    "anthropic": [
        {"id": "claude-haiku-5-5", "note": "fast, low cost"},
        {"id": "claude-sonnet-5-5", "note": "balanced"},
        {"id": "claude-opus-5-5", "note": "most capable, slower"},
    ],
}

_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,99}$")


def valid_model(value) -> bool:
    return isinstance(value, str) and bool(_MODEL_RE.match(value))


def normalize(raw) -> dict:
    """The saved setting, keeping only valid models:
    {provider: {purpose: model}} with blank meaning "not set"."""
    out = {p: {} for p in PROVIDERS}
    if not isinstance(raw, dict):
        return out
    for provider in PROVIDERS:
        section = raw.get(provider)
        if not isinstance(section, dict):
            continue
        for purpose in PURPOSE_KEYS:
            value = section.get(purpose)
            if isinstance(value, str) and valid_model(value.strip()):
                out[provider][purpose] = value.strip()
    return out


def parse_update(body) -> tuple[dict | None, list[str]]:
    """A PUT body {provider: {purpose: model or ""}} → (saved setting, errors).
    An empty string clears that model back to the environment's."""
    errors = []
    if not isinstance(body, dict):
        return None, ["Send {provider: {purpose: model}}."]
    out = {p: {} for p in PROVIDERS}
    for provider, section in body.items():
        if provider not in PROVIDERS:
            errors.append(f"Unknown provider {provider!r}.")
            continue
        if not isinstance(section, dict):
            errors.append(f"{provider}: send {{purpose: model}}.")
            continue
        for purpose, value in section.items():
            if purpose not in PURPOSE_KEYS:
                errors.append(f"{provider}: unknown use {purpose!r}.")
            elif value in (None, ""):
                continue
            elif not isinstance(value, str) or not valid_model(value.strip()):
                errors.append(f"{provider} {purpose}: {value!r} isn't a model ID.")
            elif provider == "openai" and openai_refuses_reasoning_off(value):
                errors.append(f"openai {purpose}: {value.strip()} can't call tools on Chat Completions "
                              f"(it refuses reasoning_effort \"none\"). Pick {TOOL_MODELS_HINT}.")
            else:
                out[provider][purpose] = value.strip()
    return (None, errors) if errors else (out, [])


def env_model(provider: str, purpose: str, env: dict, base: str) -> str:
    """The environment's model for a purpose, else the provider's model."""
    var = ENV_VARS.get((provider, purpose))
    value = (env.get(var) or "").strip() if var else ""
    return value if valid_model(value) else base


# OpenAI's reasoning models (the GPT-5 and GPT-6 lines, o-series) refuse
# function tools on /v1/chat/completions unless reasoning is switched off
# ("Function tools with reasoning_effort are not supported ... set
# reasoning_effort to 'none'"), while gpt-4.1 / gpt-4o refuse the parameter
# altogether. Checked against the API on 2026-12-06.
_OPENAI_REASONING_RE = re.compile(r"^(gpt-[5-9]|gpt-\d{2,}|o\d)", re.IGNORECASE)


# A few answer 400 to reasoning_effort "none", so they can't call tools on
# /v1/chat/completions at all: OpenAI's reasoning guide says so for GPT-6
# Astra and GPT-6.1 Sol, and GPT-6.2 Sol / GPT-6.2 Astra "reject requests
# that set reasoning effort to none". Their tool calls need the Responses
# API, which this server doesn't speak. Checked against OpenAI's docs on
# 2026-12-08.
_OPENAI_NO_NONE_RE = re.compile(r"^(?:gpt-6-astra|gpt-6\.1-sol|gpt-6\.2-sol|gpt-6\.2-astra)(?![0-9a-z.])",
                                re.IGNORECASE)
TOOL_MODELS_HINT = "gpt-6.1-terra or gpt-6-luna"


def openai_refuses_reasoning_off(model: str) -> bool:
    return bool(_OPENAI_NO_NONE_RE.match((model or "").strip()))


def openai_tools_refusal(model: str) -> str:
    """Why *model* can't run Chat or Ask AI on Chat Completions, or ''."""
    if not openai_refuses_reasoning_off(model):
        return ""
    return (f"{model.strip()} can't call tools on OpenAI's Chat Completions API, which Chat and "
            f"Ask AI use: it refuses reasoning_effort \"none\". Pick {TOOL_MODELS_HINT} "
            f"in Tools → AI models.")


def openai_extra_params(model: str) -> dict:
    """Extra Chat Completions parameters a model needs to call tools."""
    if openai_refuses_reasoning_off(model):
        return {}
    if _OPENAI_REASONING_RE.match((model or "").strip()):
        return {"reasoning_effort": "none"}
    return {}


# These models answer 400 to tool_choice "any" and "tool"; "auto" works, and
# the prompts that need a tool call (cue_edit, look_tweak) already ask for one.
_NO_FORCED_TOOLS_RE = re.compile(r"claude-(?:sonnet-5-5|opus-5-5|fable-5-[12]|mythos-5-[12])(?![0-9])")


def refuses_forced_tool_use(model: str) -> bool:
    return bool(_NO_FORCED_TOOLS_RE.search(model or ""))


# A PDF is read as text and page images, so it needs a model that takes images.
# These don't, by OpenAI's model pages (checked 2026-12-12).
_OPENAI_TEXT_ONLY_RE = re.compile(r"^(?:gpt-3\.5|o1-mini|o3-mini|gpt-4(?:-0613)?$)", re.IGNORECASE)


def openai_takes_files(model: str) -> bool:
    return not _OPENAI_TEXT_ONLY_RE.match((model or "").strip())


def anthropic_tool_choice(tool_choice: str | None, model: str) -> dict | None:
    """The Messages API's tool_choice for what the caller wants."""
    if not tool_choice:
        return None
    if tool_choice == "any" and refuses_forced_tool_use(model):
        return {"type": "auto"}
    return {"type": tool_choice}


def api_error_message(body) -> str:
    """The provider's own error text from a JSON error body, or ''."""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or "")[:300]
        if isinstance(err, str):
            return err[:300]
    return ""


def resolve(provider: str, purpose: str, saved: dict, env: dict, base: str) -> str:
    saved_model = (saved.get(provider) or {}).get(purpose)
    return saved_model or env_model(provider, purpose, env, base)


def describe(saved: dict, env: dict, bases: dict, chain: list) -> dict:
    """For the settings panel: every provider in the failover chain, each
    purpose's model now, what the environment would give, and suggestions."""
    providers = []
    for provider in chain:
        if provider not in PROVIDERS:
            continue
        uses = []
        for purpose, label in PURPOSES:
            default = env_model(provider, purpose, env, bases.get(provider, ""))
            saved_model = (saved.get(provider) or {}).get(purpose, "")
            uses.append({
                "purpose": purpose, "label": label,
                "model": saved_model or default, "saved": saved_model, "default": default,
                "env": ENV_VARS.get((provider, purpose)),
            })
        providers.append({"provider": provider, "uses": uses, "suggestions": SUGGESTIONS.get(provider, [])})
    return {"providers": providers}
