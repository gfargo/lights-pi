#!/usr/bin/env python3
"""Scenes made without AI: the built-in templates, and the offline mock that
stands in when no AI is set up.

Both take the fixture inventory scene_gen.inventory() returns and give back
scene XML. The control server calls them in-process; lightsctl.sh runs this as
a script (standard library only):

    scene_templates.py --template party < fixtures.json
    scene_templates.py --mock "warm sunset" [--style complete] < fixtures.json
"""
from __future__ import annotations

import argparse
import json
import sys
from xml.sax.saxutils import escape

_PROLOG = '<?xml version="1.0" encoding="UTF-8"?>\n'


def _all_rgbwa(levels: str) -> str:
    """Seven channels: dimmer, red, green, blue, macro, amber, strobe."""
    return ",".join(f"{ch},{level}" for ch, level in enumerate(levels.split()))


# name: (scene name, fade ms, 3-channel RGB, other RGB, anything else)
_PLAIN = {
    "ambient": ("Ambient", 3000, "0,100,1,60,2,20", _all_rgbwa("80 100 60 20 0 40 0"), "0,80"),
    "work-light": ("Work Light", 500, "0,255,1,255,2,255", _all_rgbwa("255 255 255 255 0 0 0"), "0,255"),
    "warm-white": ("Warm White", 1000, "0,255,1,180,2,100", _all_rgbwa("220 255 180 100 0 80 0"), "0,220"),
    "cool-white": ("Cool White", 1000, "0,180,1,220,2,255", _all_rgbwa("220 180 220 255 0 0 0"), "0,220"),
}

# The party colours in turn: magenta, cyan, yellow, green.
_PARTY = (
    ("0,255,1,0,2,255", _all_rgbwa("255 255 0 255 0 0 0")),
    ("0,0,1,255,2,255", _all_rgbwa("255 0 255 255 0 0 0")),
    ("0,255,1,255,2,0", _all_rgbwa("255 255 255 0 0 0 0")),
    ("0,0,1,255,2,0", _all_rgbwa("255 0 255 0 0 0 0")),
)

TEMPLATES = ("youtube-studio", "party", "ambient", "spotlight", "work-light", "warm-white", "cool-white")


def _is_rgb(fixture: dict) -> bool:
    return "rgb" in ",".join(fixture.get("capabilities", []))


def _youtube_studio(fixtures: list):
    for f in fixtures:
        if not _is_rgb(f):
            yield f, "0,255"
        elif f["channels"] == 3:
            yield f, "0,200,1,200,2,200"
        elif f["channels"] >= 7:
            yield f, _all_rgbwa("255 200 200 200 0 0 0")
        # RGB on any other channel count is left alone.


def _party(fixtures: list):
    colour = 0
    for f in fixtures:
        if not _is_rgb(f):
            yield f, "0,255"
            continue
        three, more = _PARTY[colour % len(_PARTY)]
        colour += 1
        yield f, three if f["channels"] == 3 else more


def _spotlight(fixtures: list):
    for index, f in enumerate(fixtures):
        channels = f["channels"]
        if index == 0:
            if not _is_rgb(f):
                yield f, "0,255"
            else:
                yield f, "0,255,1,255,2,255" if channels == 3 else _all_rgbwa("255 255 255 255 0 0 0")
        elif channels == 3:
            yield f, "0,0,1,0,2,0"
        else:
            yield f, _all_rgbwa("0 0 0 0 0 0 0") if channels >= 7 else "0,0"


def _scene(name: str, fade_ms: int, values) -> str:
    lines = [f'  <FixtureVal ID="{f["id"]}">{levels}</FixtureVal>' for f, levels in values]
    return "\n".join([
        f'{_PROLOG}<!DOCTYPE Function>\n<Function Type="Scene" Name="{name}">',
        f'  <Speed FadeIn="{fade_ms}" FadeOut="{fade_ms}" Duration="0"/>',
        *lines,
        "</Function>\n",
    ])


def render(template: str, inventory: dict) -> str:
    """The scene XML of a built-in template over *inventory*'s fixtures."""
    fixtures = inventory.get("fixtures", [])
    if template == "youtube-studio":
        return _scene("YouTube Studio", 1000, _youtube_studio(fixtures))
    if template == "party":
        return _scene("Party Mode", 100, _party(fixtures))
    if template == "spotlight":
        return _scene("Spotlight", 500, _spotlight(fixtures))
    if template not in _PLAIN:
        raise ValueError(f"Unknown template: {template}. Valid: {sorted(TEMPLATES)}")
    name, fade_ms, three, more, other = _PLAIN[template]
    return _scene(name, fade_ms, (
        (f, other if not _is_rgb(f) else three if f["channels"] == 3 else more) for f in fixtures))


# ---------------------------------------------------------------------------
# The offline mock
# ---------------------------------------------------------------------------

# (words in the description, (red, green, blue, dimmer)), first match wins.
_MOCK_COLOURS = (
    (("blue", "cool"), (0, 100, 255, 200)),
    (("red",), (255, 0, 0, 200)),
    (("green",), (0, 255, 0, 200)),
    (("purple",), (200, 0, 255, 180)),
    (("white",), (255, 255, 255, 220)),
)
_MOCK_DEFAULT = (255, 140, 0, 180)  # warm: also "sunset" and "amber"


def _attr(text: str) -> str:
    return escape(text, {'"': "&quot;"})


def _mock_levels(model: str, red: int, green: int, blue: int, dimmer: int) -> str:
    if "SlimPAR Pro H USB" in model:
        return f"0,{dimmer},1,{red},2,{green},3,{blue},4,0,5,0,6,0"
    if "SlimPAR 56" in model:
        return f"0,{red},1,{green},2,{blue}"
    return f"1,{red},2,{green},3,{blue},4,{dimmer}"


def _mock_complete(description: str, fixtures: list) -> str:
    colour = next((rgbd for words, rgbd in _MOCK_COLOURS if any(w in description for w in words)),
                  _MOCK_DEFAULT)
    return _scene(f"AI: {_attr(description)}", 500,
                  ((f, _mock_levels(f.get("model", ""), *colour)) for f in fixtures))


def mock_scene(description: str, style: str, inventory: dict) -> str:
    """A stand-in scene: one colour picked from the words of *description*."""
    fixtures = inventory.get("fixtures", [])
    if style == "complete":
        return _mock_complete(description, fixtures)
    if style == "modular":
        intensity = _scene("AI: Intensity - Medium", 500,
                           ((f, "1,180") for f in fixtures if "SlimPAR Pro H USB" in f.get("model", "")))
        return (f"<!-- Color Layer -->\n{_mock_complete(f'Color: {description}', fixtures)}"
                f"\n<!-- Intensity Layer -->\n{intensity}")
    if style == "timeline":
        return (f'{_PROLOG}<!DOCTYPE Function>\n'
                f'<Function Type="Chaser" Name="AI: {_attr(description)}">\n'
                '  <Speed FadeIn="1000" FadeOut="1000" Duration="3000"/>\n'
                '  <Direction>Forward</Direction>\n'
                '  <RunOrder>Loop</RunOrder>\n'
                '  <!-- Timeline scenes would be implemented as QLC+ Chasers -->\n'
                '  <!-- Step 1: Start state -->\n'
                '  <!-- Step 2: Mid state -->\n'
                '  <!-- Step 3: End state -->\n'
                '</Function>\n')
    if style == "reactive":
        return (f'{_PROLOG}<!-- Reactive scenes require QLC+ Audio Triggers or external control -->\n'
                '<!-- This is a placeholder showing the concept -->\n'
                f'<Function Type="Scene" Name="AI: {_attr(description)} (Reactive)">\n'
                '  <Speed FadeIn="100" FadeOut="100" Duration="0"/>\n'
                '  <!-- Would be controlled by Audio Triggers in Virtual Console -->\n'
                '</Function>\n')
    raise ValueError(f"Unknown style: {style}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="A scene from a template, or an offline mock.")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--template")
    what.add_argument("--mock", metavar="DESCRIPTION")
    parser.add_argument("--style", default="complete", help="mock only")
    args = parser.parse_args(argv)
    try:
        inventory = json.loads(sys.stdin.read())
        xml = (render(args.template, inventory) if args.template is not None
               else mock_scene(args.mock, args.style, inventory))
    except ValueError as e:
        sys.stderr.write(f"Error: {e}\n")
        return 1
    sys.stdout.write(xml)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
