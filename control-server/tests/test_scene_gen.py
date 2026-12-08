"""scene_gen.py: prompts, XML checks and the script lightsctl runs."""
import io
import json
from pathlib import Path

import pytest
import scene_gen

XML = '<Function Type="Scene" Name="x"><FixtureVal ID="0">0,255</FixtureVal></Function>'
WORKSPACE = Path(__file__).parent / "integration" / "fixtures" / "test_workspace.qxw"


def test_prompts():
    assert scene_gen.system_prompt("complete").startswith("You are a professional lighting designer")
    assert "For COMPLETE style:" in scene_gen.system_prompt("complete")
    assert "For MODULAR style:" in scene_gen.system_prompt("modular")
    assert scene_gen.system_prompt("nope") == scene_gen.SYSTEM_PROMPT
    prompt = scene_gen.user_prompt("warm", "complete", {"fixtures": [{"id": 7}]})
    assert 'scene for: "warm"' in prompt and '{"fixtures": [{"id": 7}]}' in prompt


@pytest.mark.parametrize("reply", [XML, f"```xml\n{XML}\n```", f"Here you go:\n{XML}\nEnjoy!"])
def test_clean_response(reply):
    assert scene_gen.clean_response(reply) == XML


def test_clean_response_keeps_every_scene_of_the_modular_style():
    assert scene_gen.clean_response(f"{XML}\n{XML}").count("<Function ") == 2


def test_check_xml():
    assert scene_gen.check_xml(XML) is None
    assert scene_gen.check_xml(f'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE Function>\n{XML}') is None
    assert scene_gen.check_xml(XML + XML) is None
    assert "no scene" in scene_gen.check_xml("  ")
    assert "invalid XML" in scene_gen.check_xml("<Function ")
    assert "empty scene" in scene_gen.check_xml('<Function Type="Scene"/>')


def test_inventory():
    all_ids = [f["id"] for f in scene_gen.inventory(WORKSPACE)["fixtures"]]
    assert len(all_ids) >= 2
    assert [f["id"] for f in scene_gen.inventory(WORKSPACE, keep_ids={str(all_ids[0])})["fixtures"]] == all_ids[:1]


def _post(*replies):
    sent = []

    def post(url, body, headers, timeout):
        sent.append((url, body, headers))
        reply = replies[len(sent) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    post.sent = sent
    return post


class TestAskServer:
    def test_uses_the_servers_answer_and_password(self):
        post = _post((200, {"success": True, "scene_xml": XML}))
        result = scene_gen.ask_server("d", "complete", {}, {"CONTROL_PORT": "5099", "LIGHTS_PASSWORD": "pw"}, post)
        assert result["scene_xml"] == XML
        url, body, headers = post.sent[0]
        assert url == "http://127.0.0.1:5099/api/ai/scene" and headers["Authorization"] == "Bearer pw"
        assert body == {"description": "d", "style": "complete", "fixtures": {}}

    @pytest.mark.parametrize("reply", [ConnectionRefusedError(), (404, None), (403, None),
                                       (401, {"error": "authentication required"})])
    def test_no_control_server_here(self, reply):
        assert scene_gen.ask_server("d", "complete", {}, {}, _post(reply)) is None

    def test_a_slow_server_is_not_asked_around(self):
        assert scene_gen.ask_server("d", "c", {}, {}, _post(TimeoutError()))["success"] is False


class TestAskProvider:
    def test_anthropic(self):
        reply = {"content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": XML}]}
        post = _post((200, reply))
        result = scene_gen.ask_provider("d", "complete", {}, {"AI_API_KEY": "k"}, post)
        assert result == {"success": True, "scene_xml": XML}
        url, body, headers = post.sent[0]
        assert "api.anthropic.com" in url and headers["x-api-key"] == "k" and body["max_tokens"] == 8192

    def test_openai_with_its_own_key_and_model(self):
        post = _post((200, {"choices": [{"message": {"content": XML}}]}))
        env = {"AI_PROVIDER": "openai", "OPENAI_API_KEY": "o", "OPENAI_MODEL": "gpt-x"}
        assert scene_gen.ask_provider("d", "complete", {}, env, post)["success"]
        assert post.sent[0][1]["model"] == "gpt-x"

    def test_no_key(self):
        assert scene_gen.ask_provider("d", "c", {}, {}, _post())["code"] == scene_gen.NO_AI

    def test_errors(self):
        env = {"AI_API_KEY": "k"}
        bad = scene_gen.ask_provider("d", "c", {}, env, _post((400, {"error": {"message": "nope"}})))
        assert bad["error"] == "Anthropic API error: nope" and "code" not in bad
        assert "can't be reached" in scene_gen.ask_provider("d", "c", {}, env, _post(OSError("down")))["error"]
        assert "Invalid AI_PROVIDER" in scene_gen.ask_provider("d", "c", {}, {"AI_PROVIDER": "x"}, _post())["error"]


class TestScript:
    def _run(self, monkeypatch, env):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"fixtures": []})))
        return scene_gen.main(["--description", "d"], env)

    def test_exit_status_3_means_no_ai_is_set_up(self, monkeypatch, capsys):
        assert self._run(monkeypatch, {"LIGHTS_SCENE_SERVER": "off"}) == scene_gen.EXIT_NO_AI

    def test_prints_the_servers_scene(self, monkeypatch, capsys):
        monkeypatch.setattr(scene_gen, "ask_server", lambda *a: {"success": True, "scene_xml": XML})
        assert self._run(monkeypatch, {}) == 0
        assert capsys.readouterr().out.strip() == XML

    def test_a_server_failure_is_a_failure(self, monkeypatch, capsys):
        monkeypatch.setattr(scene_gen, "ask_server",
                            lambda *a: {"success": False, "code": "ai_failed", "error": "quota used up"})
        assert self._run(monkeypatch, {}) == 1
        assert "quota used up" in capsys.readouterr().err
