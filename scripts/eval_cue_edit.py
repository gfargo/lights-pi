#!/usr/bin/env python3
"""Compare models on Ask AI cue edits.

Sends the same edit requests to a running control server once per model
(POST /api/cue_lists/<list>/cues/<n>/suggest_edit with "model") and prints
how long each took, how many rounds, whether it came back with a valid
cue, and what it proposed. Nothing is applied to the cue list, but models
asked for something new do save palettes and effects: run it against a
mock rig (MOCK_DMX=1) or delete them afterwards.

    python scripts/eval_cue_edit.py --list "Shadow World" \\
        --models gpt-6-luna,gpt-6.1-terra --cases cases.json

cases.json: [{"cue": 3, "prompt": "colder and sudden", "source": "any"}, ...]
(cue counts from 1 in time order). Without --cases a few built-in requests
run against cue 2. Set LIGHTS_PASSWORD if the server has one. Standard
library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CASES = [
    {"cue": 2, "prompt": "make it colder, icy blue", "source": "existing"},
    {"cue": 2, "prompt": "a deep red, sudden, for a hit", "source": "any"},
    {"cue": 2, "prompt": "slow warm amber that drifts", "source": "new"},
    {"cue": 2, "prompt": "fade in over the build instead of snapping", "source": "any"},
]


def post(base: str, path: str, body: dict, timeout: float) -> tuple[int, dict]:
    req = urllib.request.Request(base.rstrip("/") + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    if os.getenv("LIGHTS_PASSWORD"):
        req.add_header("Authorization", "Bearer " + os.environ["LIGHTS_PASSWORD"])
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {"error": str(e)}


def describe(body: dict) -> str:
    if not body.get("success"):
        return "ERROR: " + str(body.get("error", ""))[:80]
    parts = [f"{c['label']} {c['before'] or '—'}→{c['after'] or '—'}" for c in body.get("changes", [])]
    made = [f"+{c['kind']} {c['name']}" for c in body.get("created", [])]
    return "; ".join(parts + made) or "(no change)"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", default=os.getenv("LIGHTS_URL", "http://localhost:5000"))
    ap.add_argument("--list", required=True, help="cue list name or id")
    ap.add_argument("--models", required=True, help="comma-separated model IDs")
    ap.add_argument("--cases", help="JSON file of {cue, prompt, source}")
    ap.add_argument("--repeat", type=int, default=1, help="runs per case and model")
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--json", help="also write every result to this file")
    args = ap.parse_args(argv)

    cases = json.load(open(args.cases)) if args.cases else DEFAULT_CASES
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    rows, raw = [], []
    for case in cases:
        path = f"/api/cue_lists/{urllib.parse.quote(str(args.list), safe='')}/cues/{int(case['cue']) - 1}/suggest_edit"
        for model in models:
            for _ in range(args.repeat):
                started = time.monotonic()
                status, body = post(args.server, path, {"prompt": case["prompt"], "source": case.get("source", "any"),
                                                        "model": model}, args.timeout)
                wall = int((time.monotonic() - started) * 1000)
                raw.append({"case": case, "model": model, "status": status, "wall_ms": wall, "response": body})
                rows.append((case["prompt"][:34], case.get("source", "any"), model,
                             "ok" if body.get("success") else f"fail {status}",
                             f"{body.get('elapsed_ms', wall) / 1000:.1f}s", str(body.get("rounds", "-")),
                             describe(body)))
                print(f"  {model:<18} {rows[-1][3]:<9} {rows[-1][4]:>6}  {case['prompt'][:40]}", file=sys.stderr)

    head = ("request", "source", "model", "result", "time", "rounds", "proposal")
    print("| " + " | ".join(head) + " |")
    print("|" + "|".join("---" for _ in head) + "|")
    for r in rows:
        print("| " + " | ".join(x.replace("|", "/") for x in r) + " |")
    print()
    for model in models:
        mine = [x for x in raw if x["model"] == model]
        ok = [x for x in mine if x["response"].get("success")]
        times = sorted(x["response"].get("elapsed_ms", x["wall_ms"]) for x in ok)
        median = times[len(times) // 2] / 1000 if times else 0
        rounds = sum(x["response"].get("rounds", 0) for x in ok) / len(ok) if ok else 0
        print(f"{model}: {len(ok)}/{len(mine)} valid, median {median:.1f}s, {rounds:.1f} rounds on average")
    if args.json:
        with open(args.json, "w") as f:
            json.dump(raw, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
