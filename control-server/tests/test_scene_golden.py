"""Golden tests for scene generation.

The files in golden/scenes/ were written by the shell code this replaced
(scripts/lib/ai_scene.sh, ai_scene_mock.sh and scene_templates.sh), run over
inventory.json and replies.json. A change here changes what the AI is asked,
what is read from its answer, or what a template does to the rig.
"""
import io
import json
from pathlib import Path

import pytest
import scene_gen
import scene_templates

GOLDEN = Path(__file__).parent / "golden" / "scenes"
INVENTORY = json.loads((GOLDEN / "inventory.json").read_text())
REPLIES = json.loads((GOLDEN / "replies.json").read_text())
MOCK_DESCRIPTIONS = ("warm sunset", "cool blue wash", "red alert", "green forest", "purple haze",
                     "bright white", "amber glow", "evening")


def golden(name: str) -> str:
    return (GOLDEN / name).read_text()


@pytest.mark.parametrize("style", ["complete", "modular", "timeline", "reactive"])
def test_system_prompt(style):
    assert scene_gen.system_prompt(style) == golden(f"system-prompt-{style}.txt")


@pytest.mark.parametrize("case", range(len(REPLIES)))
def test_prompt_and_parsed_reply(case):
    reply = REPLIES[case]
    assert scene_gen.user_prompt(reply["description"], "complete", INVENTORY) == golden(f"user-prompt-{case}.txt")
    parsed = scene_gen.clean_response(reply["reply"])
    assert parsed + "\n" == golden(f"parsed-{case}.xml")
    assert scene_gen.check_xml(parsed) is None


@pytest.mark.parametrize("template", scene_templates.TEMPLATES)
def test_template(template):
    assert scene_templates.render(template, INVENTORY) == golden(f"template-{template}.xml")


@pytest.mark.parametrize("case", range(len(MOCK_DESCRIPTIONS)))
def test_mock_colours(case):
    made = scene_templates.mock_scene(MOCK_DESCRIPTIONS[case], "complete", INVENTORY)
    assert made == golden(f"mock-complete-{case}.xml")


@pytest.mark.parametrize("style", ["modular", "timeline", "reactive"])
def test_mock_styles(style):
    assert scene_templates.mock_scene("warm sunset", style, INVENTORY) == golden(f"mock-{style}.xml")


def test_mock_name_stays_valid_xml():
    made = scene_templates.mock_scene('a "blue" & <red> look', "complete", INVENTORY)
    assert scene_gen.check_xml(scene_gen.clean_response(made)) is None


def test_unknown_names():
    with pytest.raises(ValueError, match="Unknown template"):
        scene_templates.render("disco", INVENTORY)
    with pytest.raises(ValueError, match="Unknown style"):
        scene_templates.mock_scene("x", "disco", INVENTORY)


class TestScript:
    def _run(self, monkeypatch, argv):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(INVENTORY)))
        return scene_templates.main(argv)

    def test_template_and_mock(self, monkeypatch, capsys):
        assert self._run(monkeypatch, ["--template", "party"]) == 0
        assert capsys.readouterr().out == golden("template-party.xml")
        assert self._run(monkeypatch, ["--mock", "warm sunset"]) == 0
        assert capsys.readouterr().out == golden("mock-complete-0.xml")

    def test_unknown_template(self, monkeypatch, capsys):
        assert self._run(monkeypatch, ["--template", "disco"]) == 1
        assert "Unknown template" in capsys.readouterr().err
