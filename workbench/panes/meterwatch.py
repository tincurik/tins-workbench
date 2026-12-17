"""The Usage pane's Meter card: has Anthropic changed what a percent costs? (22-10-2026)

`tools/meterwatch/meterwatch.py run` (daily timer `fleet-meterwatch`) fits the meter's exchange rate and writes
~/.claude/workbench-agent/meterwatch/latest.json; this serves a trimmed copy. Reading a file only: the fitting is
the daily task's job, never a request's. Docs: tools/meterwatch/README.md.
"""
import json
import os
import time
from pathlib import Path

LATEST = Path(os.environ.get("WB_METERWATCH_HOME") or Path.home() / ".claude" / "workbench-agent" / "meterwatch") / "latest.json"
STALE_S = 36 * 3600


def latest():
    try:
        d = json.loads(LATEST.read_text(encoding="utf-8"))
        if not isinstance(d, dict): raise ValueError("not an object")
    except (OSError, ValueError):
        return {"ok": False, "why": "no run yet: .venv/bin/python tools/meterwatch/meterwatch.py run"}
    meters = {}
    for m, r in (d.get("meters") if isinstance(d.get("meters"), dict) else {}).items():
        if not isinstance(r, dict): continue
        if r.get("error"): meters[m] = {"error": r["error"]}; continue
        meters[m] = {k: r.get(k) for k in ("span", "r2", "series", "steps", "headline", "unexplained", "naive_vs_structured", "resets")}
        u = r.get("unexplained")
        meters[m]["unexplained"] = {k: v for k, v in u.items() if k != "intervals"} if isinstance(u, dict) else {}
    ex, gen = d.get("external") if isinstance(d.get("external"), dict) else None, d.get("generated")
    try: stale = time.time() - float(gen or 0) > STALE_S
    except (TypeError, ValueError): stale = True
    return {"ok": True, "generated": gen, "stale": stale,
            "coverage_from": d.get("coverage_from"), "verdict": d.get("verdict"), "meters": meters,
            "sampling": d.get("sampling"), "confirmed": d.get("confirmed") or [],
            "external": {k: ex.get(k) for k in ("status", "releases", "radar", "docs", "errors", "near_steps")} if ex else None}


ROUTES = {"/api/meterwatch/latest": lambda q: latest()}
