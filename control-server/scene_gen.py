#!/usr/bin/env python3
"""AI scene generation: the prompts, the rig inventory they describe, and
checking what comes back.

The control server uses this in-process, through its AI provider chain.
lightsctl.sh (generate-scene, group-scene) runs it as a script: it asks the
control server on this machine, so the same providers answer, and with no
server there it calls the provider in .env itself. Standard library only,
since the script runs under the system Python.

    scene_gen.py --description "warm sunset" [--style complete] < fixtures.json

Prints the scene XML. Exit status 3 means no AI is set up.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import ai_providers
import fixture_definitions

MAX_TOKENS = 8192
EXIT_NO_AI = 3
NO_AI = "ai_unavailable"
DEFAULT_MODELS = {"anthropic": "claude-sonnet-4-6", "openai": "gpt-4.1", "ollama": "llama2"}

SYSTEM_PROMPT = """\
You are a professional lighting designer with deep expertise in DMX control and
QLC+ scene programming. Your task is to generate scene XML for the user's exact
fixture rig.

CRITICAL OUTPUT RULES:
- Output ONLY valid QLC+ scene XML. No prose, no markdown, no commentary.
- Use ONLY the fixture IDs from the inventory you are given.
- Use ONLY the channel offsets that exist on each fixture (see channel_info).
- Channel numbers in <FixtureVal> are 0-based (QLC+'s native form) and equal the `offset`
  in channel_info: the first channel of a fixture is 0, NOT 1.
- DMX values are integers 0-255.

CHANNEL SEMANTICS (read this carefully):
Each fixture in the inventory comes with a `channel_info` array. Each entry has:
  - offset:  0-based offset within the fixture's DMX footprint
  - name:    manufacturer's channel name
  - role:    semantic role (one of: dimmer, red, green, blue, white, warm,
             cool, amber, uv, cyan, magenta, yellow, lime, indigo, macro,
             strobe, pan, tilt, or null when the channel is a configuration
             knob with no semantic role)
  - preset:  QLC+ preset constant when present (e.g. IntensityWhite)
  - group:   QLC+ channel group (Intensity / Colour / Shutter / Speed / etc.)
  - colour:  the colour subtag for color channels (Red, Green, Blue,
             White, Amber, ...)

WHEN BUILDING A SCENE:
1. Look at each fixture's `channel_info` and pick channels by ROLE, not by
   guessing position. The same offset means different things on different
   fixtures.
2. NEVER write to a channel whose role is null (those are config-only —
   strobe speed, dimmer curve, sound-active mode, etc).
3. To set brightness, write to the channel whose role is "dimmer" if it
   exists, otherwise drive the color channels themselves.
4. To set color:
   - Fixtures with role "red"/"green"/"blue": use RGB.
   - Fixtures with role "warm"/"cool"/"amber" (no RGB, e.g. SlimPAR Pro W):
     mix warm/cool/amber to achieve the requested temperature.
       * Warm white  → warm=255, cool=0,   amber=80-150
       * Neutral     → warm=180, cool=180, amber=60
       * Cool white  → warm=0,   cool=255, amber=0
       * "soft warm" → warm=200, cool=20,  amber=100, dimmer=120-180
   - Fixtures with role "white": use it as a complementary lift on top of RGB.
   - Fixtures with role "amber": adds warm/orange tint, useful for sunset.
   - Fixtures with role "uv":   only use for blacklight effects, otherwise 0.
5. ALWAYS set roles "macro", "strobe", "programs"/null-role-effect channels
   to 0 for static colored scenes — leaving them non-zero will trigger
   strobing or auto-pattern modes that override your color.
6. Match intensity to mood:
   - dim / soft / ambient: dimmer 60-130 (24-50%)
   - normal               : dimmer 180-220 (70-86%)
   - full / bright        : dimmer 240-255

CONCRETE EXAMPLE — a "soft dim warm light" scene on a SlimPAR Pro W (9 Ch
warm/cool/amber, no RGB):
  channel_info offsets are 0-based and the FixtureVal channels use the same numbers:
    0 dimmer=140, 1 warm=240, 2 cool=20, 3 amber=120,
    4 macro=0, 5 strobe=0, 6=0, 7=0, 8=0
  → FixtureVal text: "0,140,1,240,2,20,3,120,4,0,5,0,6,0,7,0,8,0"

OUTPUT FORMAT:
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE Function>
<Function Type="Scene" Name="Scene Name">
  <Speed FadeIn="500" FadeOut="500" Duration="0"/>
  <FixtureVal ID="fixture_id">channel,value,channel,value,...</FixtureVal>
</Function>

Output ONLY this XML. No explanations before or after.
"""

STYLES = {
    "complete": """\

For COMPLETE style:
- Set all relevant channels for each fixture
- Create self-contained scenes
- Include colors, intensities, and positions
- Scene should be immediately playable
""",
    "modular": """\

For MODULAR style:
- Create separate scenes for different aspects (color, intensity, position)
- Name scenes clearly (e.g., "Color: Warm Orange", "Intensity: Evening Glow")
- Allow for composition and reuse
- Each scene should control only one aspect
- Generate 2-3 complementary scenes that can be combined
""",
    "timeline": """\

For TIMELINE style:
- Define keyframes at specific time points
- Include smooth transitions between states
- Specify duration and easing curves
- Create temporal progression (e.g., sunrise over 3 minutes)
- Use <Keyframe Time="milliseconds"> tags
""",
    "reactive": """\

For REACTIVE style:
- Define input mappings (audio, sensors, etc.)
- Create conditional logic for different states
- Map inputs to DMX parameters with curves
- Include threshold-based behaviors
- Use <Mapping> and <Condition> tags
""",
}


def system_prompt(style: str) -> str:
    suffix = STYLES.get(style)
    return SYSTEM_PROMPT + suffix if suffix else SYSTEM_PROMPT


def user_prompt(description: str, style: str, fixtures) -> str:
    """*fixtures* is the inventory (inventory()), as a dict or its JSON."""
    listed = fixtures if isinstance(fixtures, str) else json.dumps(fixtures)
    return f"""\
Generate a QLC+ scene for: "{description}"
Style: {style}

Available Fixtures (USE THESE IDs ONLY):
{listed}

IMPORTANT INSTRUCTIONS:
1. Use ONLY the fixture IDs listed above
2. Output ONLY the XML - no explanations, no markdown code blocks
3. Start with <?xml version="1.0" encoding="UTF-8"?>
4. Use the exact FixtureVal format: <FixtureVal ID="id">channel,value,channel,value,...</FixtureVal>
5. Match the fixture channel counts and capabilities shown above

Generate the scene XML now:
"""


def clean_response(text: str) -> str:
    """The XML out of a reply that may wrap it in a code fence or prose."""
    fence = re.search(r"```(?:xml)?\s*\n?(.*?)\n?```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    xml = re.search(r"(<\?xml.*</Function>|<Function.*</Function>)", text, re.DOTALL)
    return xml.group(1).strip() if xml else text.strip()


def check_xml(xml: str) -> str | None:
    """What is wrong with a generated scene, or None."""
    content = xml.strip()
    if not content:
        return "The AI returned no scene."
    if content.count("<Function ") > 1:  # the modular style
        content = "<Scenes>" + re.sub(r"<\?xml.*?\?>|<!DOCTYPE[^>]*>", "", content) + "</Scenes>"
    try:
        root = ET.fromstring(re.sub(r"<!DOCTYPE[^>]*>", "", content))
    except (ET.ParseError, ValueError) as e:
        return f"The AI returned invalid XML: {e}"
    if not root.findall(".//FixtureVal"):
        return "The AI returned an empty scene (no FixtureVal elements)."
    return None


# ---------------------------------------------------------------------------
# The rig
# ---------------------------------------------------------------------------

def _text(elem, tag: str, default: str = "") -> str:
    child = elem.find(tag)
    if child is None or child.text is None:
        return default
    return child.text.strip()


_CAPABILITIES = (
    ("rgb", {"red", "green", "blue"}),
    ("rgbw", {"red", "green", "blue", "white"}),
    ("rgba", {"red", "green", "blue", "amber"}),
    ("rgbaw", {"red", "green", "blue", "amber", "white"}),
    ("rgbawu", {"red", "green", "blue", "amber", "white", "uv"}),
    ("warm_cool_white", {"warm", "cool"}),
    ("warm_cool_amber", {"warm", "cool", "amber"}),
    ("amber", {"amber"}),
    ("uv", {"uv"}),
    ("dimmer", {"dimmer"}),
    ("strobe", {"strobe"}),
    ("color_macro", {"macro"}),
    ("pan_tilt", {"pan", "tilt"}),
)


def inventory(workspace_path: Path, keep_ids=None) -> dict:
    """{"fixtures": [...]} from a QLC+ workspace, with the per-channel layout
    from the .qxf fixture definitions. *keep_ids* limits it to those."""
    root = ET.parse(workspace_path).getroot()
    ns = root.tag[: root.tag.index("}") + 1] if root.tag.startswith("{") else ""
    keep = None if keep_ids is None else {str(i) for i in keep_ids}

    fixtures = []
    for fix in root.iter(ns + "Fixture"):
        try:
            fid = int(_text(fix, ns + "ID", "0"))
            universe = int(_text(fix, ns + "Universe", "0"))
            address = int(_text(fix, ns + "Address", "0"))
            channels = int(_text(fix, ns + "Channels", "0"))
        except ValueError:
            continue
        if keep is not None and str(fid) not in keep:
            continue
        manufacturer = _text(fix, ns + "Manufacturer")
        model = _text(fix, ns + "Model")
        mode_name = _text(fix, ns + "Mode")

        channel_info: list = []
        roles: set = set()
        fixture_type = ""
        definition = fixture_definitions.get_definition(manufacturer, model)
        if definition is not None:
            fixture_type = definition.type or ""
            mode = definition.get_mode(mode_name)
            for ch in mode.channels if mode is not None else []:
                info = ch.to_dict()
                info["dmx_channel"] = address + ch.offset + 1  # absolute, 1-based as QLC+ counts
                channel_info.append(info)
                if ch.role:
                    roles.add(ch.role)

        capabilities = [cap for cap, required in _CAPABILITIES if required <= roles]
        fixtures.append({
            "id": fid,
            "name": _text(fix, ns + "Name"),
            "manufacturer": manufacturer,
            "model": model,
            "mode": mode_name,
            "type": fixture_type,
            "universe": universe,
            "address": address,
            "channels": channels,
            "capabilities": capabilities or ["unknown"],
            "channel_info": channel_info,  # the authoritative per-channel layout
        })
    return {"fixtures": fixtures}


# ---------------------------------------------------------------------------
# As a script
# ---------------------------------------------------------------------------

def _post(url: str, body: dict, headers: dict, timeout: float):
    """(HTTP status, parsed JSON or None). Raises OSError when nobody answers."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, None


def ask_server(description: str, style: str, fixtures, env, post=_post) -> dict | None:
    """The control server's answer, or None when there is no control server
    here to ask."""
    url = f"http://127.0.0.1:{env.get('CONTROL_PORT') or '5000'}/api/ai/scene"
    headers = {"Content-Type": "application/json"}
    if env.get("LIGHTS_PASSWORD"):
        headers["Authorization"] = f"Bearer {env['LIGHTS_PASSWORD'].strip()}"
    try:
        _status, data = post(url, {"description": description, "style": style, "fixtures": fixtures},
                             headers, 100)
    except TimeoutError:
        return {"success": False, "error": "The control server took too long to answer."}
    except OSError:
        return None
    # Something else on the port, or a server without this route.
    if not isinstance(data, dict) or "success" not in data or not ("scene_xml" in data or "code" in data):
        return None
    return data


def ask_provider(description: str, style: str, fixtures, env, post=_post) -> dict:
    """Ask the provider in the environment directly."""
    name = env.get("AI_PROVIDER") or "anthropic"
    if name not in DEFAULT_MODELS:
        return {"success": False, "error": f"Invalid AI_PROVIDER: {name} (anthropic, openai or ollama)"}
    key = env.get(f"{name.upper()}_API_KEY") or env.get("AI_API_KEY") or ""
    if name != "ollama" and not key:
        return {"success": False, "code": NO_AI, "error": "AI_API_KEY not set in .env file"}
    model = env.get(f"{name.upper()}_MODEL") or env.get("AI_MODEL") or DEFAULT_MODELS[name]
    provider = ai_providers.builtin(name, key, model)
    body = ai_providers.request_body(
        provider.wire, model, [{"role": "user", "content": user_prompt(description, style, fixtures)}],
        system=system_prompt(style), max_tokens=MAX_TOKENS if name == "anthropic" else None)
    try:
        status, data = post(provider.endpoint(), body, dict(provider.headers("scene")), 120)
    except OSError as e:
        hint = " Start Ollama with: ollama serve" if name == "ollama" else ""
        return {"success": False, "error": f"{provider.label} can't be reached ({e}).{hint}"}
    if status >= 400:
        detail = (data or {}).get("error") if isinstance(data, dict) else None
        detail = detail.get("message") if isinstance(detail, dict) else detail
        return {"success": False, "error": f"{provider.label} API error: {detail or f'HTTP {status}'}"}
    try:
        reply = ai_providers.parse_reply(provider.wire, data)
    except ValueError as e:
        return {"success": False, "error": f"{provider.label} API error: {e}"}
    xml = clean_response(ai_providers.text_of(reply["content"]))
    problem = check_xml(xml)
    return {"success": False, "error": problem} if problem else {"success": True, "scene_xml": xml}


def main(argv=None, env=None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description="Generate a QLC+ scene from a description.")
    parser.add_argument("--description", required=True)
    parser.add_argument("--style", default="complete")
    args = parser.parse_args(argv)
    try:
        fixtures = json.loads(sys.stdin.read())
    except ValueError:
        sys.stderr.write("Error: expected the fixture inventory as JSON on stdin\n")
        return 2

    result = None
    # "off": the server itself started this, and can't answer while it waits.
    if env.get("LIGHTS_SCENE_SERVER") != "off":
        result = ask_server(args.description, args.style, fixtures, env)
    if result is None:
        result = ask_provider(args.description, args.style, fixtures, env)

    if result.get("success"):
        print(result["scene_xml"])
        return 0
    if result.get("code") == NO_AI:  # lightsctl may carry on with its mock
        sys.stderr.write(f"{result.get('error') or 'No AI is set up'}\n")
        return EXIT_NO_AI
    sys.stderr.write(f"Error: {result.get('error') or 'scene generation failed'}\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
