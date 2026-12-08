#!/usr/bin/env python3
"""Extract enriched fixture inventory from a QLC+ workspace.

Emits JSON suitable for an AI scene-generation prompt. The extraction itself
is scene_gen.inventory() in control-server/, which the server uses too.

Usage:
    python3 extract_fixtures.py /path/to/workspace.qxw
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent  # scripts/lib -> repo root
sys.path.insert(0, str(_REPO_ROOT / "control-server"))

import scene_gen  # noqa: E402


def extract(workspace_path: Path) -> dict:
    if not workspace_path.exists():
        raise FileNotFoundError(workspace_path)
    return scene_gen.inventory(workspace_path)


def main(argv: list) -> int:
    if len(argv) != 2:
        sys.stderr.write("Usage: extract_fixtures.py <workspace.qxw>\n")
        return 2
    try:
        result = extract(Path(argv[1]))
    except FileNotFoundError as e:
        sys.stderr.write(f"Error: workspace not found: {e}\n")
        return 1
    except Exception as e:
        sys.stderr.write(f"Error parsing workspace: {e}\n")
        print(json.dumps({"fixtures": []}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
