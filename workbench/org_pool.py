"""Unified org usage ledger (~/.workbench/org_usage.jsonl) and fast <2 ms RAM meter cache (Wave W9)."""
from __future__ import annotations

from datetime import datetime
import json, os, subprocess, threading, time
from pathlib import Path
from typing import Any

ORG_USAGE_FILE = Path(os.environ.get("WB_ORG_USAGE_FILE") or (Path.home() / ".workbench" / "org_usage.jsonl"))
DEFAULT_WEEK_CAP_PCT, NEAR_RATIO, WEEK_S, DEFAULT_METER_TTL_S = 25.0, 0.8, 7 * 86400, 60.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_LEDGER_LOCK = threading.Lock()
_MEMO: dict[tuple[str, str, float], tuple[int, dict[str, float]]] = {}


def _iso_epoch(raw: str | None) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        ts = datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    return None if ts <= 86400 else ts


def _norm_window(label: str) -> str:
    low = str(label or "").lower()
    if any(t in low for t in ("five", "5h", "5-hour", "5 hour")):
        return "5h"
    if any(t in low for t in ("week", "7d", "7-day")):
        return "weekly"
    return low.strip() or "unknown"


def parse_agy_usage_json(raw: str | dict[str, Any]) -> dict[str, Any]:
    """Parse `agy usage --json` TSV `response` rows + optional `command.data.groups` into 5h/weekly pools."""
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
    else:
        payload = raw if isinstance(raw, dict) else {}
    if not isinstance(payload, dict):
        payload = {}
    groups_map: dict[str, dict[str, Any]] = {}
    for line in str(payload.get("response") or "").splitlines():
        parts = [c.strip() for c in line.split("\t")]
        if len(parts) < 3 or not parts[0] or not parts[2].endswith("%"):
            continue
        try:
            rem_pct = float(parts[2][:-1].strip())
        except ValueError:
            continue
        reset_iso = parts[3] if len(parts) >= 4 else ""
        grp = groups_map.setdefault(parts[0], {"name": parts[0], "buckets": []})
        grp["buckets"].append({
            "name": parts[1], "window": _norm_window(parts[1]),
            "remaining_pct": round(rem_pct, 2), "used_pct": round(max(0.0, min(100.0, 100.0 - rem_pct)), 2),
            "resets_at": _iso_epoch(reset_iso), "reset_iso": reset_iso or None,
        })
    for g in ((payload.get("command") or {}).get("data") or {}).get("groups") or []:
        if not isinstance(g, dict) or not g.get("name"):
            continue
        grp = groups_map.setdefault(str(g["name"]), {"name": str(g["name"]), "buckets": []})
        by_win = {b["window"]: b for b in grp["buckets"]}
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            win, frac, res_at = _norm_window(b.get("window") or b.get("name") or ""), b.get("remaining_fraction"), _iso_epoch(b.get("reset_time"))
            rem = max(0.0, min(100.0, float(frac) * 100.0)) if frac is not None else None
            used = round(max(0.0, min(100.0, 100.0 - rem)), 2) if rem is not None else None
            if win in by_win:
                if used is not None:
                    by_win[win].update(used_pct=used, remaining_pct=round(rem, 2))
                if res_at is not None:
                    by_win[win]["resets_at"] = res_at
            elif used is not None:
                entry = {"name": str(b.get("name") or win), "window": win, "remaining_pct": round(rem, 2),
                         "used_pct": used, "resets_at": res_at, "reset_iso": b.get("reset_time")}
                grp["buckets"].append(entry)
                by_win[win] = entry
    groups = [g for g in groups_map.values() if g.get("buckets")]
    pools = {
        g["name"]: {("five" if b["window"] == "5h" else ("week" if b["window"] == "weekly" else b["window"])):
                    {"used_pct": b["used_pct"], "remaining_pct": b["remaining_pct"], "resets_at": b["resets_at"]}
                    for b in g["buckets"]}
        for g in groups
    }
    prim = next((g for g in groups if g["name"].lower().startswith("gemini")), groups[0] if groups else None)
    pp = pools.get(prim["name"], {}) if prim else {}
    return {"ok": bool(groups), "groups": groups, "pools": pools, "five": pp.get("five"), "week": pp.get("week")}


class MeterCache:
    """Thread-safe RAM cache for native CLI meter readings (<2 ms reads)."""

    def __init__(self, ttl_s: float = DEFAULT_METER_TTL_S) -> None:
        self.ttl_s, self._lock, self._entries = float(ttl_s), threading.Lock(), {}

    def put(self, key: str, data: dict[str, Any], now: float | None = None, error: str | None = None) -> dict[str, Any]:
        rec = {"t": time.time() if now is None else float(now), "data": dict(data), "error": error}
        with self._lock:
            self._entries[key] = rec
        return rec

    def get(self, key: str, now: float | None = None, ttl_s: float | None = None) -> dict[str, Any] | None:
        now = time.time() if now is None else float(now)
        ttl = self.ttl_s if ttl_s is None else float(ttl_s)
        with self._lock:
            rec = self._entries.get(key)
            if rec is None:
                return None
            age = max(0.0, now - rec["t"])
            out = dict(rec["data"], t=rec["t"], age=round(age, 3), stale=age > ttl or bool(rec.get("error")))
            if rec.get("error"):
                out["error"] = rec["error"]
            return out

    def snapshot(self, now: float | None = None) -> dict[str, dict[str, Any]]:
        now = time.time() if now is None else float(now)
        with self._lock:
            keys = list(self._entries)
        return {k: v for k in keys if (v := self.get(k, now=now)) is not None}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


CACHE = MeterCache()


def fetch_agy_meter(
    account_id: str = "default", *, app_data_dir: str | Path | None = None, agy_bin: str = "agy",
    timeout_s: float = 20.0, cache: MeterCache | None = None, runner=None, now: float | None = None,
) -> dict[str, Any]:
    """Run `agy usage --json` (never touching OAuth proxies) and populate the RAM meter cache."""
    argv = [agy_bin] + (["--app_data_dir", str(app_data_dir)] if app_data_dir else []) + ["usage", "--json"]
    env, ts = dict(os.environ, BROWSER="/bin/true"), (time.time() if now is None else float(now))
    target, key = (CACHE if cache is None else cache), f"agy:{account_id}"
    try:
        if runner is not None:
            raw = runner(argv, env, timeout_s)
        else:
            res = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                 env=env, stdin=subprocess.DEVNULL, timeout=timeout_s, creationflags=_NO_WINDOW)
            if res.returncode != 0 and not res.stdout.strip():
                raise RuntimeError((res.stderr or f"exit {res.returncode}").strip()[:180])
            raw = res.stdout
        parsed = parse_agy_usage_json(raw)
        if not parsed["ok"]:
            raise ValueError("empty agy usage output")
        target.put(key, parsed, now=ts)
        return target.get(key, now=ts) or parsed
    except Exception as exc:  # noqa: BLE001
        err, cached = f"{type(exc).__name__}: {exc}", target.get(key, now=ts)
        if cached is not None:
            return dict(cached, error=err, stale=True)
        return {"ok": False, "error": err, "groups": [], "pools": {}, "five": None, "week": None}


def record_usage(
    org_user: str, project_id: str, account_id: str, provider: str, *,
    in_tok: int = 0, cache_read_tok: int = 0, out_tok: int = 0, meter_pct_delta: float = 0.0,
    model: str = "", units: float = 0.0, status: int = 200, refused: bool = False,
    ts: float | None = None, path: Path | None = None,
) -> dict[str, Any]:
    """Append one usage row to ~/.workbench/org_usage.jsonl."""
    p = Path(path) if path is not None else ORG_USAGE_FILE
    row = {
        "ts": round(time.time() if ts is None else float(ts), 3), "org_user": str(org_user or "unknown"),
        "project_id": str(project_id or "workspace"), "account_id": str(account_id or "default"),
        "provider": str(provider or "unknown").lower(), "in_tok": max(0, int(in_tok or 0)),
        "cache_read_tok": max(0, int(cache_read_tok or 0)), "out_tok": max(0, int(out_tok or 0)),
        "meter_pct_delta": round(float(meter_pct_delta or 0.0), 4), "units": round(float(units or 0.0), 4),
        "model": str(model or ""), "status": int(status),
    }
    if refused:
        row["refused"] = True
    p.parent.mkdir(parents=True, exist_ok=True)
    with _LEDGER_LOCK, open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    return row


def user_week_totals(org_user: str, start: float, path: Path | None = None) -> dict[str, float]:
    """Return {pct, units, in_tok, cache_read_tok, out_tok, rows} for `org_user` since `start`."""
    p = Path(path) if path is not None else ORG_USAGE_FILE
    empty = {"pct": 0.0, "units": 0.0, "in_tok": 0.0, "cache_read_tok": 0.0, "out_tok": 0.0, "rows": 0.0}
    try:
        size = p.stat().st_size
    except OSError:
        return empty
    mkey = (str(p), str(org_user), float(start))
    with _LEDGER_LOCK:
        hit = _MEMO.get(mkey)
        if hit and hit[0] == size:
            return dict(hit[1])
    tot = dict(empty)
    try:
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("refused") or r.get("org_user") != org_user or float(r.get("ts") or 0) < start:
                    continue
                tot["pct"] += float(r.get("meter_pct_delta") or 0.0)
                tot["units"] += float(r.get("units") or 0.0)
                tot["in_tok"] += float(r.get("in_tok") or 0.0)
                tot["cache_read_tok"] += float(r.get("cache_read_tok") or 0.0)
                tot["out_tok"] += float(r.get("out_tok") or 0.0)
                tot["rows"] += 1.0
    except OSError:
        return tot
    with _LEDGER_LOCK:
        _MEMO[mkey] = (size, dict(tot))
    return tot


def fair_share_view(
    org_user: str, *, cap_pct: float | None = DEFAULT_WEEK_CAP_PCT, start: float | None = None,
    resets_at: float | None = None, units_per_pct: float | None = None, now: float | None = None, path: Path | None = None,
) -> dict[str, Any]:
    """Compute a user's weekly fair-share state (`ok | near | full | off`)."""
    now = time.time() if now is None else float(now)
    reset = float(resets_at) if resets_at is not None else (now + WEEK_S)
    wk_start = float(start) if start is not None else (reset - WEEK_S)
    tot = user_week_totals(org_user, wk_start, path=path)
    used = tot["pct"] if (tot["pct"] > 0.0 or not units_per_pct or units_per_pct <= 0) else (tot["units"] / float(units_per_pct))
    resets_in_s, resets_str = max(0, int(reset - now)), time.strftime("%d-%m %H:%M", time.localtime(reset))
    if cap_pct is None:
        state, left, line = "off", None, f"{used:.1f}% used this week (no cap; resets {resets_str})"
    else:
        left = max(0.0, float(cap_pct) - used)
        state = "full" if used >= float(cap_pct) else ("near" if used >= NEAR_RATIO * float(cap_pct) else "ok")
        line = f"{used:.1f}% / {float(cap_pct):.1f}% of weekly share used ({left:.1f}% left; resets {resets_str})"
    return {"org_user": org_user, "used_pct": round(used, 2), "cap_pct": cap_pct,
            "left_pct": None if left is None else round(left, 2), "state": state, "resets_at": reset,
            "resets_in_s": resets_in_s, "resets_str": resets_str, "week_started": wk_start, "status_line": line}


def org_summary(since: float | None = None, path: Path | None = None) -> dict[str, Any]:
    """Aggregate org usage by user and project since `since` (default: last 7d)."""
    p = Path(path) if path is not None else ORG_USAGE_FILE
    cutoff, by_user, by_project = ((time.time() - WEEK_S) if since is None else float(since)), {}, {}
    try:
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("refused") or float(r.get("ts") or 0) < cutoff:
                    continue
                for bucket, key in ((by_user, r.get("org_user") or "unknown"), (by_project, r.get("project_id") or "workspace")):
                    b = bucket.setdefault(str(key), {"pct": 0.0, "units": 0.0, "in_tok": 0, "cache_read_tok": 0, "out_tok": 0, "rows": 0})
                    b["pct"] = round(b["pct"] + float(r.get("meter_pct_delta") or 0.0), 4)
                    b["units"] = round(b["units"] + float(r.get("units") or 0.0), 4)
                    b["in_tok"] += int(r.get("in_tok") or 0)
                    b["cache_read_tok"] += int(r.get("cache_read_tok") or 0)
                    b["out_tok"] += int(r.get("out_tok") or 0)
                    b["rows"] += 1
    except OSError:
        pass
    return {"since": cutoff, "by_user": by_user, "by_project": by_project}
