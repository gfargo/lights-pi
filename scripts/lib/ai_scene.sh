#!/usr/bin/env bash
# AI Scene Generation Library
# Generates QLC+ scenes using AI based on natural language descriptions

set -euo pipefail

# Load environment variables
if [[ -f "${ENV_FILE:-}" ]]; then
  source "${ENV_FILE}"
fi

# --- jq-free helpers (Python fallback) ---
# JSON-encode a string for safe embedding in JSON payloads
# Replaces: jq -Rs .
_json_encode() {
  python3 -c "import sys,json; print(json.dumps(sys.stdin.read()))"
}

# Check if a JSON path exists / matches (for jq -e style checks)
_json_check() {
  local expr="$1"
  python3 -c "
import sys, json
try:
    data = json.load(sys.stdin)
    ${expr}
except Exception:
    sys.exit(1)
"
}

# The prompts, the AI request and the XML check live in scene_gen.py.
AI_SCENE_GEN="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/control-server/scene_gen.py"
export AI_SCENE_GEN

# AI Configuration
AI_PROVIDER="${AI_PROVIDER:-anthropic}"
AI_API_KEY="${AI_API_KEY:-}"
AI_MODEL="${AI_MODEL:-claude-sonnet-4-6}"
AI_SCENE_STYLE="${AI_SCENE_STYLE:-complete}"
AI_SCENE_VARIATIONS="${AI_SCENE_VARIATIONS:-1}"

# Validate AI configuration
function ai_validate_config() {
  # Check provider
  case "$AI_PROVIDER" in
    anthropic|openai|ollama) ;;
    *)
      echo "Error: Invalid AI_PROVIDER: $AI_PROVIDER" >&2
      echo "Valid options: anthropic, openai, ollama" >&2
      return 1
      ;;
  esac
  
  # API key only required for anthropic and openai
  if [[ "$AI_PROVIDER" != "ollama" ]] && [[ -z "$AI_API_KEY" ]]; then
    echo "Error: AI_API_KEY not set in .env file" >&2
    echo "Add: AI_API_KEY=sk-ant-... (for $AI_PROVIDER)" >&2
    return 1
  fi
  
  # Check if Ollama is running
  if [[ "$AI_PROVIDER" == "ollama" ]]; then
    if ! curl -s http://localhost:11434/api/tags >/dev/null 2>&1; then
      echo "Error: Ollama is not running" >&2
      echo "Start Ollama with: ollama serve" >&2
      return 1
    fi
    
    # Check if model is available
    if ! curl -s http://localhost:11434/api/tags | _json_check "
models = data.get('models', [])
if not any(m['name'].startswith('$AI_MODEL') for m in models):
    sys.exit(1)
" 2>/dev/null; then
      echo "Warning: Model '$AI_MODEL' may not be available in Ollama" >&2
      echo "Available models:" >&2
      curl -s http://localhost:11434/api/tags | python3 -c "import sys,json; [print(m['name']) for m in json.load(sys.stdin).get('models',[])]" >&2
      echo "" >&2
      echo "Pull model with: ollama pull $AI_MODEL" >&2
    fi
  fi
  
  return 0
}

# Extract fixture inventory from QLC+ workspace XML
# Uses the .qxf-aware Python parser when available so the AI gets the
# authoritative per-channel layout (name, role, preset, group, colour).
function ai_extract_fixtures() {
  local workspace_file="$1"

  if [[ ! -f "$workspace_file" ]]; then
    echo "Error: Workspace file not found: $workspace_file" >&2
    return 1
  fi

  local script_dir
  script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  local extract_py="${script_dir}/extract_fixtures.py"

  if [[ -f "$extract_py" ]]; then
    if python3 "$extract_py" "$workspace_file"; then
      return 0
    fi
    echo "Warning: extract_fixtures.py failed, falling back to inline extractor" >&2
  fi

  # Fallback: legacy heuristic inline extractor (kept for safety when the
  # Python parser is missing — e.g. on a remote that doesn't have the new
  # control-server/ tree).
  python3 -c "
import sys, json
import xml.etree.ElementTree as ET

workspace = sys.argv[1]

def get_text(el, tag):
    child = el.find(tag)
    return child.text.strip() if child is not None and child.text else ''

def determine_capabilities(model, channels):
    ch = int(channels) if channels else 0
    if any(x in model for x in ['Moving', 'Spot', 'Wash']):
        return ['rgb', 'dimmer', 'pan_tilt', 'gobo', 'color_wheel']
    if 'Pro W' in model:
        return ['warm_cool_amber', 'dimmer']
    if 'Pro H' in model or ch >= 5:
        return ['rgb', 'amber', 'white', 'dimmer']
    if 'RGB' in model or 'Par' in model or ch >= 3:
        return ['rgb', 'dimmer']
    return ['dimmer']

try:
    tree = ET.parse(workspace)
    root = tree.getroot()
    ns_prefix = ''
    if root.tag.startswith('{'):
        ns_prefix = root.tag[:root.tag.index('}')+1]

    fixtures = []
    for fix in root.iter(ns_prefix + 'Fixture'):
        fid_el = fix.find(ns_prefix + 'ID')
        if fid_el is None:
            continue
        fid      = int(fid_el.text.strip())
        mfr      = get_text(fix, ns_prefix + 'Manufacturer')
        model    = get_text(fix, ns_prefix + 'Model')
        mode     = get_text(fix, ns_prefix + 'Mode')
        name     = get_text(fix, ns_prefix + 'Name')
        universe = int(get_text(fix, ns_prefix + 'Universe') or '0')
        address  = int(get_text(fix, ns_prefix + 'Address') or '0')
        channels = int(get_text(fix, ns_prefix + 'Channels') or '0')
        fixtures.append({
            'id': fid, 'name': name, 'manufacturer': mfr,
            'model': model, 'mode': mode, 'universe': universe,
            'address': address, 'channels': channels,
            'capabilities': determine_capabilities(model, channels),
            'channel_info': []
        })
    print(json.dumps({'fixtures': fixtures}))
except Exception as e:
    import sys as _sys
    _sys.stderr.write('Error parsing workspace: ' + str(e) + '\n')
    print(json.dumps({'fixtures': []}))
" "$workspace_file"
}

function ai_determine_capabilities() {
  local manufacturer="$1"
  local model="$2"
  local mode="$3"
  local channels="$4"
  
  local caps='["dimmer"]'
  
  # Check for RGB/RGBW based on model and channel count
  if [[ "$model" =~ "RGB" ]] || [[ "$model" =~ "Par" ]] || [[ "$channels" -ge 3 ]]; then
    caps='["rgb","dimmer"]'
  fi
  
  # Check for RGBWA (Amber/White)
  if [[ "$model" =~ "Pro H" ]] || [[ "$channels" -ge 5 ]]; then
    caps='["rgb","amber","white","dimmer"]'
  fi
  
  # Check for moving head capabilities
  if [[ "$model" =~ "Moving" ]] || [[ "$model" =~ "Spot" ]] || [[ "$model" =~ "Wash" ]]; then
    caps='["rgb","dimmer","pan_tilt","gobo","color_wheel"]'
  fi
  
  echo "$caps"
}

# Build channel map for fixture
function ai_build_channel_map() {
  local manufacturer="$1"
  local model="$2"
  local mode="$3"
  local channels="$4"
  
  # Default RGB Par mapping
  local channel_map='{}'
  
  # Chauvet SlimPAR 56 (3-Ch mode)
  if [[ "$model" == "SlimPAR 56" ]] && [[ "$mode" == "3-Ch" ]]; then
    channel_map='{"1":"Red","2":"Green","3":"Blue"}'
  fi
  
  # Chauvet SlimPAR Pro H USB (7 Channel mode)
  if [[ "$model" == "SlimPAR Pro H USB" ]] && [[ "$mode" == "7 Channel" ]]; then
    channel_map='{"1":"Dimmer","2":"Red","3":"Green","4":"Blue","5":"Color Macros","6":"Amber","7":"Strobe"}'
  fi
  
  echo "$channel_map"
}

# Generate a scene for a fixture inventory (JSON). scene_gen.py asks the
# control server on this machine, so the same AI providers answer, and calls
# the provider in .env when there is no server. Exit status 3: no AI set up.
function ai_scene_from_fixtures() {
  local description="$1"
  local style="$2"
  local fixtures_json="$3"

  printf '%s' "$fixtures_json" | python3 "$AI_SCENE_GEN" --description "$description" --style "$style"
}

# Main scene generation function
function ai_generate_scene() {
  local description="$1"
  local style="${2:-$AI_SCENE_STYLE}"
  local workspace_file="${3:-}"

  echo "Generating scene: ${description}" >&2
  echo "Style: ${style}" >&2

  # Pull workspace if not provided
  if [[ -z "$workspace_file" ]]; then
    workspace_file=$(mktemp /tmp/qlc-workspace-XXXXXX.qxw)
    echo "Pulling current workspace..." >&2
    source "${SCRIPT_DIR}/scripts/lib/qlc.sh"
    qlc_pull_workspace "$workspace_file" >/dev/null || return 1
  fi

  # Extract fixture inventory
  echo "Analyzing fixtures..." >&2
  local fixtures_json
  fixtures_json=$(ai_extract_fixtures "$workspace_file") || return 1

  ai_scene_from_fixtures "$description" "$style" "$fixtures_json"
}

# Generate multiple scene variations
function ai_generate_variations() {
  local description="$1"
  local style="$2"
  local fixtures_json="$3"
  local count="${4:-3}"
  local use_mock="${5:-false}"
  
  local variations=()
  
  for i in $(seq 1 "$count"); do
    echo "Generating variation $i of $count..." >&2
    
    # Add variation hint to description
    local varied_description="$description"
    case $i in
      1) varied_description="$description (variation: more intense)" ;;
      2) varied_description="$description (variation: softer, more subtle)" ;;
      3) varied_description="$description (variation: different color balance)" ;;
    esac
    
    local scene_xml
    if [[ "$use_mock" != true ]]; then
      local status=0
      scene_xml=$(ai_scene_from_fixtures "$varied_description" "$style" "$fixtures_json") || status=$?
      if [[ $status -eq 3 ]]; then
        echo "Note: no AI is set up, using mock generation" >&2
        use_mock=true
      elif [[ $status -ne 0 ]]; then
        return 1
      fi
    fi
    if [[ "$use_mock" == true ]]; then
      scene_xml=$(ai_generate_mock_scene "$varied_description" "$style" "$fixtures_json")
    fi
    
    variations+=("$scene_xml")
  done
  
  # Return variations as JSON array
  local json_output='{"variations":['
  local first=true
  for var in "${variations[@]}"; do
    if [[ "$first" == true ]]; then
      first=false
    else
      json_output+=","
    fi
    json_output+=$(echo "$var" | _json_encode)
  done
  json_output+=']}'
  
  echo "$json_output"
}

# Export functions
export -f _json_encode
export -f _json_check
export -f ai_validate_config
export -f ai_extract_fixtures
export -f ai_determine_capabilities
export -f ai_build_channel_map
export -f ai_scene_from_fixtures
export -f ai_generate_scene
export -f ai_generate_variations
