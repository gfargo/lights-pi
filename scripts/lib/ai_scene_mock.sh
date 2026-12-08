#!/usr/bin/env bash
# Mock AI scene generation for testing without API keys. The mock itself is in
# control-server/scene_templates.py, which the control server uses too.

set -euo pipefail

SCENE_TEMPLATES_PY="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/control-server/scene_templates.py"
export SCENE_TEMPLATES_PY

# Generate a mock scene based on description and style
function ai_generate_mock_scene() {
  local description="$1"
  local style="${2:-complete}"
  local fixtures_json="$3"

  printf '%s' "$fixtures_json" | python3 "$SCENE_TEMPLATES_PY" --mock="$description" --style="$style"
}

# Export functions
export -f ai_generate_mock_scene
