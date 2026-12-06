"""Chat tools setting (#201): catalog drift, presets, filtering, password mode.

Pure helpers in chat_tools.py, plus the generated mcp_tools.py checked
against mcp-server/server.py.
"""
import inspect

import chat_tools
import mcp_tools

SERVER_SRC = chat_tools.SERVER_PY.read_text()
ALL = list(chat_tools.TOOLS)
EFFECT_TOOLS_199 = {"create_effect", "update_effect", "describe_effect", "reshuffle_effect", "tap_tempo"}


class TestCatalogDrift:
    def test_every_mcp_tool_has_a_chat_setting(self):
        """A new MCP tool fails here until it's given a section and an
        operator flag in chat_tools.TOOLS."""
        mcp_names = chat_tools.mcp_tool_names(SERVER_SRC)
        missing = set(mcp_names) - set(chat_tools.TOOLS)
        assert not missing, f"Add to chat_tools.TOOLS: {sorted(missing)}"
        gone = set(chat_tools.TOOLS) - set(mcp_names)
        assert not gone, f"No longer MCP tools: {sorted(gone)}"

    def test_generated_module_is_fresh(self):
        """mcp_tools.py is regenerated whenever server.py's tools change:
        python control-server/chat_tools.py"""
        assert chat_tools.GENERATED_PY.read_text() == chat_tools.generate_module(SERVER_SRC)

    def test_generated_module_has_every_tool(self):
        assert [f.__name__ for f in mcp_tools.TOOLS] == chat_tools.mcp_tool_names(SERVER_SRC)

    def test_sections_are_known(self):
        assert {section for section, _ in chat_tools.TOOLS.values()} <= set(chat_tools.SECTION_KEYS)

    def test_aliases_point_at_catalog_tools(self):
        for alias, target in chat_tools.ALIASES.items():
            assert alias not in chat_tools.TOOLS and target in chat_tools.TOOLS

    def test_password_blocked_are_catalog_tools(self):
        assert chat_tools.PASSWORD_BLOCKED <= set(chat_tools.TOOLS)


class TestPresets:
    def test_default_is_operator(self):
        assert chat_tools.normalize_settings(None)["preset"] == "operator"
        assert chat_tools.enabled_tools(None, ALL) == chat_tools.operator_tools()

    def test_operator_is_safe(self):
        on = chat_tools.enabled_tools({"preset": "operator"}, ALL)
        assert not {n for n in on if n.startswith("delete_")}
        for name in ("load_workspace", "create_workspace", "set_channel", "batch_action",
                     "restore_show_snapshot", "create_effect", "update_cue_list", "test_dmx"):
            assert name not in on, name

    def test_operator_runs_the_show(self):
        on = chat_tools.enabled_tools({"preset": "operator"}, ALL)
        for name in ("activate_scene", "go_cue_list", "stop_cue_list", "cue_stack_go", "cue_stack_back",
                     "start_effect", "stop_effect", "tap_tempo", "apply_palette", "blackout",
                     "start_chase", "preshow_check", "list_fixtures"):
            assert name in on, name

    def test_builder_is_everything(self):
        assert chat_tools.enabled_tools({"preset": "builder"}, ALL) == set(ALL)

    def test_builder_has_the_effect_tools_from_199(self):
        assert EFFECT_TOOLS_199 <= chat_tools.enabled_tools({"preset": "builder"}, ALL)

    def test_only_listed_names(self):
        assert chat_tools.enabled_tools({"preset": "builder"}, ["list_fixtures"]) == {"list_fixtures"}


class TestCustom:
    def test_choices_win(self):
        on = chat_tools.enabled_tools(
            {"preset": "custom", "tools": {"create_effect": True, "activate_scene": False}}, ALL)
        assert "create_effect" in on and "activate_scene" not in on

    def test_unchosen_tool_follows_operator_flag(self):
        """A tool added to the catalog after the setting was saved."""
        on = chat_tools.enabled_tools({"preset": "custom", "tools": {"activate_scene": False}}, ALL)
        assert "start_effect" in on          # operator-safe
        assert "delete_effect" not in on     # not

    def test_choices_dropped_outside_custom(self):
        settings = chat_tools.normalize_settings({"preset": "operator", "tools": {"set_channel": True}})
        assert settings["tools"] == {}
        assert "set_channel" not in chat_tools.enabled_tools(settings, ALL)

    def test_junk_is_cleaned(self):
        settings = chat_tools.normalize_settings(
            {"preset": "custom", "tools": {"nope": True, "blackout": "yes", "fade": False}})
        assert settings == {"preset": "custom", "tools": {"fade": False}}
        assert chat_tools.normalize_settings({"preset": "everything"})["preset"] == "operator"
        assert chat_tools.normalize_settings({"preset": "custom", "tools": []})["tools"] == {}


class TestPasswordMode:
    def test_blocked_whatever_the_setting(self):
        everything = {"preset": "custom", "tools": dict.fromkeys(ALL, True)}
        for settings in ({"preset": "builder"}, everything):
            on = chat_tools.enabled_tools(settings, ALL, password_mode=True)
            assert not on & chat_tools.PASSWORD_BLOCKED
            assert EFFECT_TOOLS_199 <= on

    def test_open_mode_leaves_them(self):
        on = chat_tools.enabled_tools({"preset": "builder"}, ALL, password_mode=False)
        assert chat_tools.PASSWORD_BLOCKED <= on

    def test_describe_marks_blocked(self):
        catalog = [{"name": n, "summary": ""} for n in ALL]
        view = chat_tools.describe({"preset": "builder"}, catalog, password_mode=True)
        tools = {t["name"]: t for s in view["sections"] for t in s["tools"]}
        assert tools["set_channel"]["blocked"] and not tools["set_channel"]["enabled"]
        assert view["count"] == len(ALL) - len(chat_tools.PASSWORD_BLOCKED)


class TestDescribe:
    def test_sections_in_order_with_every_tool(self):
        catalog = [{"name": n, "summary": n} for n in ALL]
        view = chat_tools.describe({"preset": "operator"}, catalog)
        keys = [s["key"] for s in view["sections"]]
        assert keys == [k for k in chat_tools.SECTION_KEYS if k in keys]
        assert sum(len(s["tools"]) for s in view["sections"]) == len(ALL)
        assert view["count"] == len(chat_tools.operator_tools())
        assert view["total"] == len(ALL)
        assert view["preset_label"] == "Operator"


class TestAliasesInHistory:
    def test_anthropic_tool_use(self):
        history = [{"role": "user", "content": "hi"},
                   {"role": "assistant", "content": [
                       {"type": "text", "text": "ok"},
                       {"type": "tool_use", "id": "a", "name": "save_palette", "input": {}},
                       {"type": "tool_use", "id": "b", "name": "blackout", "input": {}}]}]
        assert chat_tools.aliases_in_history(history) == {"save_palette"}

    def test_openai_tool_calls(self):
        history = [{"role": "assistant", "content": None, "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": "update_scene_from_rig", "arguments": "{}"}}]}]
        assert chat_tools.aliases_in_history(history) == {"update_scene_from_rig"}

    def test_junk(self):
        assert chat_tools.aliases_in_history(None) == set()
        assert chat_tools.aliases_in_history(["x", {"content": [1, None]}, {"tool_calls": [None]}]) == set()


class TestSchema:
    def test_json_types(self):
        jt = chat_tools.json_type
        assert jt(str) == {"type": "string"}
        assert jt(int | None) == {"type": "integer"}
        assert jt(list[str] | None) == {"type": "array", "items": {"type": "string"}}
        assert jt(list[dict]) == {"type": "array", "items": {"type": "object"}}
        assert jt(dict) == {"type": "object"}
        assert jt(dict[str, list[str | int]]) == {
            "type": "object",
            "additionalProperties": {"type": "array", "items": {"type": ["string", "integer"]}}}
        assert jt(inspect.Parameter.empty) == {}

    def test_split_docstring(self):
        desc, params = chat_tools.split_docstring('''Do a thing.

        More words.

        Args:
            name: The name,
                  wrapped.
            n:    How many.

        Trailing note.
        ''')
        assert desc == "Do a thing.\n\nMore words.\n\nTrailing note."
        assert params == {"name": "The name, wrapped.", "n": "How many."}

    def test_definition_from_a_catalog_tool(self):
        d = chat_tools.tool_definition(mcp_tools.load_workspace)
        assert d["name"] == "load_workspace"
        assert d["input_schema"]["required"] == ["name"]
        assert "Workspace stem" in d["input_schema"]["properties"]["name"]["description"]
        assert "Args:" not in d["description"]
        assert d["summary"] == "Switch the active workspace."

    def test_defaults_and_nullable(self):
        d = chat_tools.tool_definition(mcp_tools.record_fixture_walk)
        assert d["input_schema"]["properties"]["result"]["type"] == ["string", "null"]
        d = chat_tools.tool_definition(mcp_tools.create_effect)
        props = d["input_schema"]["properties"]
        assert props["type"]["default"] == "dimmer_wave" and "default" not in props["spread"]
        assert d["input_schema"]["required"] == ["name"]

    def test_every_tool_builds(self):
        for fn in mcp_tools.TOOLS:
            d = chat_tools.tool_definition(fn)
            assert d["description"] and d["summary"], fn.__name__
