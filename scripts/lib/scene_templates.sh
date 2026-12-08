#!/usr/bin/env bash
# Scene Templates Library
# Pre-defined templates for common lighting scenarios. The DMX values live in
# control-server/scene_templates.py, which the control server uses too.

set -euo pipefail

SCENE_TEMPLATES_PY="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/control-server/scene_templates.py"
export SCENE_TEMPLATES_PY

# List all available templates
function template_list() {
  cat <<'LIST'
Available Scene Templates:

  youtube-studio    Bright neutral white for video recording
  party             Vibrant alternating colors with fast transitions
  ambient           Soft warm glow at low intensity
  spotlight         Single fixture at full, others off
  work-light        Bright neutral white for task lighting
  warm-white        Warm white (2700K-3000K color temperature)
  cool-white        Cool white (5000K-6500K color temperature)

Usage:
  ./lightsctl.sh generate-from-template <template-name> [options]
  
Options:
  --preview                   Show generated XML without deploying
  --add-to-workspace          Add to current workspace and deploy
  --output <file>             Save scene XML to file
  --workspace <file>          Use specific workspace file

Examples:
  ./lightsctl.sh generate-from-template youtube-studio --preview
  ./lightsctl.sh generate-from-template party --add-to-workspace
  ./lightsctl.sh generate-from-template warm-white --output scenes/warm.xml
LIST
}

# Generate scene from template
function template_generate() {
  local template_name="$1"
  local fixtures_json="$2"

  case "$template_name" in
    youtube-studio|party|ambient|spotlight|work-light|warm-white|cool-white)
      printf '%s' "$fixtures_json" | python3 "$SCENE_TEMPLATES_PY" --template "$template_name"
      ;;
    *)
      echo "Error: Unknown template: $template_name" >&2
      echo "" >&2
      template_list >&2
      return 1
      ;;
  esac
}

# Export functions
export -f template_list
export -f template_generate
