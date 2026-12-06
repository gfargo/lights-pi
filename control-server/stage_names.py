"""Stage names: the order and short labels the Stage plan gives fixtures.

The physical left-to-right order on a light bar rarely matches the QLC+
fixture numbers, so every fixture list in the UI follows the Stage plan
instead, and each fixture may carry a short stage label ("L1", "Stage left
wash") shown before its QLC+ name. QLC+ ids and names never change.

Labels live in stage_layout.json next to the positions:
    {"room": {...}, "positions": {...}, "labels": {"<fixture_id>": "L1"}}

Pure helpers, no Flask or file access.
"""

from __future__ import annotations

import effects

LABEL_MAX = 24


def clean_labels(raw) -> dict:
    """Labels keyed by fixture id string: trimmed, inner whitespace collapsed,
    at most LABEL_MAX characters. Empty or non-string labels are dropped."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for fid, label in raw.items():
        if not isinstance(label, str):
            continue
        text = " ".join(label.split())[:LABEL_MAX].strip()
        if text:
            out[str(fid)] = text
    return out


def stage_ordered(fixtures: list, layout: dict | None) -> list:
    """Copies of *fixtures* left to right on the Stage plan (unplaced ones
    after, in the order given), each with "stage_label" ("" when none)."""
    layout = layout if isinstance(layout, dict) else {}
    positions = layout.get("positions") if isinstance(layout.get("positions"), dict) else {}
    labels = clean_labels(layout.get("labels"))
    ordered = effects.order_fixtures(list(fixtures or []), positions, "stage", False)
    return [{**f, "stage_label": labels.get(str(f["id"]), "")} for f in ordered]


def with_labels(fixtures: list, layout: dict | None) -> list:
    """Copies of *fixtures* in the order given, each with "stage_label"."""
    labels = clean_labels((layout or {}).get("labels") if isinstance(layout, dict) else None)
    return [{**f, "stage_label": labels.get(str(f["id"]), "")} for f in fixtures or []]

