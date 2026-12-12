# AI scene generation (CLI)

`lightsctl.sh generate-scene` turns a plain-language description into a QLC+
scene for the fixtures in a workspace. It runs on your workstation, calls the
configured AI provider, and can inject the result into the Pi's workspace. Where
a control server is running on the same machine (on the Pi), it asks that
server instead, so the server's providers answer.

Most day-to-day use now happens in the web UI instead: the **Scenes** tab
takes a one-line request ("make it warmer"), and the **Chat** tab runs a
tool-using agent that can build, save and recall scenes. See
[CONTROL_SERVER_ARCHITECTURE.md](CONTROL_SERVER_ARCHITECTURE.md). The CLI is
still useful for scripted or offline scene building.

## Setup

Add the provider to your workstation `.env`:

```bash
AI_PROVIDER=anthropic        # anthropic | openai | ollama
AI_API_KEY=...               # not needed for ollama
AI_MODEL=...                 # model name for that provider
AI_SCENE_STYLE=complete      # default --style
AI_SCENE_VARIATIONS=1        # default --variations
```

With no AI set up (no API key, and a provider other than `ollama`), the command
falls back to the mock generator. `--mock` forces it.

## Usage

```bash
# Preview against a local workspace file
./lightsctl.sh generate-scene "warm sunset ambiance" --workspace studio.qxw --preview

# Save the XML
./lightsctl.sh generate-scene "party mode" --workspace studio.qxw --output scenes/party.xml

# Pull the live workspace from the Pi, add the scene, deploy it back
./lightsctl.sh generate-scene "dramatic spotlight" --add-to-workspace

# Generate three and pick one interactively
./lightsctl.sh generate-scene "cool blue ambient" --workspace studio.qxw --variations 3
```

| Option | Meaning |
|---|---|
| `--style <complete\|modular\|timeline\|reactive>` | Scene style (default `complete`) |
| `--preview` | Print the XML, deploy nothing |
| `--add-to-workspace` | Save the scene into the Pi's active workspace through the control server (`POST /api/scenes/save`); it adds a scene each time and leaves the workspace and QLC+ unit alone |
| `--output <file>` | Write the XML to a file |
| `--variations <n>` | Generate n candidates and choose one |
| `--mock` | Use the offline mock generator |
| `--workspace <file>` | Workspace to read fixtures from |

Pass `--workspace` or `--add-to-workspace`; without either the command only
looks for one hard-coded workspace filename in the current directory.

### Styles

- **complete**: one self-contained scene that sets every relevant channel.
  This is the style that is fully supported with real providers.
- **modular**: separate colour/intensity layers meant to be combined.
- **timeline** and **reactive**: currently produced only by the mock
  generator as starting points. For timed sequences use chases and cue lists
  in the web UI; for audio-driven looks use the **Audio** tab.

### Templates

```bash
./lightsctl.sh list-templates
./lightsctl.sh generate-from-template <name> --preview
```

`generate-from-template` accepts `--preview`, `--add-to-workspace`,
`--output` and `--workspace`.

### Fixture groups

`./lightsctl.sh group-scene <group> "<description>"` limits generation to one
fixture group. See the fixture groups section of the [README](../README.md).

## How it works

1. `ai_extract_fixtures` (via `scripts/lib/extract_fixtures.py`) reads the
   workspace and the `.qxf` definitions to get each fixture's channels and
   roles.
2. `control-server/scene_gen.py` builds a system prompt with that channel map
   and gets the scene from the control server, or from Anthropic, OpenAI or
   Ollama when there is no server.
3. The response is cleaned and checked: it must be XML with at least one
   `FixtureVal`.
4. With `--add-to-workspace` the scene is saved on the Pi through the control
   server. `scripts/lib/workspace.sh` still injects scenes into a local `.qxw`
   (`--workspace`).

Templates (`generate-from-template`, `group-template`) and the mock need no AI;
both are in `control-server/scene_templates.py`.

Reference output lives in [`scenes/examples/`](../scenes/examples/).
