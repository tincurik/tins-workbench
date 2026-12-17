"""The latest token-efficiency audit for the Usage pane's Efficiency card (The owner, 2026-10-07).

`tools/token_audit_daily.py` writes analysis/token-audit/latest.json every morning (measured waste, what the run
changed, the letters it posted, its own cost); this serves a trimmed copy. Reading a file only: the measuring is
the daily task's job, never a request's.
"""
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LATEST = ROOT / "analysis" / "token-audit" / "latest.json"
LEDGER = ROOT / "analysis" / "token-audit" / "ledger.jsonl"


def _own(week_usd):
    try:
        text = LEDGER.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    rows = []
    for x in text.splitlines():           # one torn line used to hide the whole ledger
        try:
            r = json.loads(x)
        except ValueError:
            continue
        if isinstance(r, dict):
            rows.append(r)
    wk = [r for r in rows if r.get("t", 0) > time.time() - 7 * 86400]
    usd = sum(r.get("model_usd", 0) for r in wk)
    return {"runs": len(rows), "week_usd": round(usd, 3), "week_pct": round(100 * usd / week_usd, 4) if week_usd else None,
            "last_usd": rows[-1].get("model_usd", 0) if rows else 0}


def _precold(week_usd):
    """Pre-cold compactions over the last 7 days, read live from the ledger (panes/_agent/precold.py writes it)."""
    import sys
    from . import precold_ledger as PL
    agent = sys.modules.get("panes.agent")
    try:
        now = time.time()
        s = PL.summary(PL.path(getattr(agent, "STATE_DIR", None)), now - 7 * 86400, now, week_usd)
        return {**s, "line": PL.line(s)}
    except Exception as e:
        return {"line": f"Pre-cold compaction: ledger unreadable ({type(e).__name__})"}


def latest():
    try:
        d = json.loads(LATEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "why": "no audit has run yet: python tools/token_audit_daily.py"}
    s = d.get("summary") or {}
    keep = ("id", "title", "usd", "pct", "pct_tok", "prev_pct", "n", "assume", "fix")
    return {"ok": True, "generated": d.get("generated"), "headline": d.get("headline"), "hold": d.get("hold"),
            "days": s.get("days"), "total": s.get("total"), "cap": s.get("cap"),
            "findings": [{**{k: f.get(k) for k in keep}, "top": [{k: v for k, v in r.items() if k in
                          ("name", "kind", "file", "usd", "model", "calls", "target")} for r in (f.get("top") or [])[:3]]}
                         for f in (s.get("findings") or [])[:9]],
            "routing": {k: v for k, v in (s.get("routing") or {}).items() if k != "rows"} or None,
            "applied": d.get("applied") or [], "letters": d.get("letters") or [],
            "own": _own((s.get("cap") or {}).get("usd")), "precold": _precold((s.get("cap") or {}).get("usd"))}


def _route(q):
    return latest()


ROUTES = {"/api/efficiency/latest": _route}
