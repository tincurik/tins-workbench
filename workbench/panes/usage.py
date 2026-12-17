"""Usage — UI telemetry collection service (workbench/static/usage.js).

workbench/static/usage.js watches pane visits, control clicks, pointer heat, and
activity heartbeats, and POSTs periodic aggregated batches to /api/usage/flush.
Storage is append-only daily JSONL at workbench/usage/<YYYY-MM-DD>.jsonl (gitignored),
capped at MAX_DAY_BYTES/day and rotated to usage/archive/ after MAX_RETAIN_DAYS.
"""
import json
import threading
import time

import core

CFG_PATH = core.WS / "workbench" / "usage.config.json"
LOG_DIR = core.WS / "workbench" / "usage"

DEFAULTS = {"enabled": True, "log_ask_text": False}

# ── caps, stated once and enforced below ───────────────────────────────
MAX_DAY_BYTES = 5 << 20      # 5 MB/day file; a flush that would exceed it is
                              # refused rather than silently truncated on read
MAX_RETAIN_DAYS = 30         # older day-files move to usage/archive/ and are kept
                              # (02-11-2026): the live glob stays at 150 MB at
                              # worst; the archive grows about 170 MB a year
ROTATE_EVERY_S = 3600.0      # how often the retention sweep actually runs
MAX_ROWS_PER_LIST = 500      # per flush body, per event type — a client bug
                              # sending a huge batch cannot blow up one line
MAX_HEAT_PANES_PER_FLUSH = 40
MAX_ASK_TEXTS_PER_FLUSH = 20
ASK_TEXT_CHARS = 400


# ── config: same shape/merge/caching pattern as home.config.json ───────
def _merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(base.get(k), dict) and isinstance(v, dict) else v
    return out


_CFG_MEMO = {}


def cfg():
    try:
        st = CFG_PATH.stat().st_mtime_ns
    except OSError:
        st = 0
    hit = _CFG_MEMO.get("cfg")
    if hit and hit[0] == st:
        return hit[1]
    user = {}
    if st:
        try:
            raw = json.loads(CFG_PATH.read_text(encoding="utf-8"))
            user = raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            user = {}
    out = _merge(DEFAULTS, user)
    _CFG_MEMO["cfg"] = (st, out)
    return out


def _write_default_config():
    if CFG_PATH.exists():
        return
    body = dict(DEFAULTS)
    body["_readme"] = (
        "Controls workbench/static/usage.js, the pane-usage collector behind "
        "the Usage pane (see DESIGN.md section 4: a control must earn its "
        "place — this turns that into a measurement, see PANE_CONTRACT.md "
        "for what the collector does and does not send). "
        "enabled:false stops the collector from posting anything at all, "
        "from the next page load in every open window — this module also "
        "refuses a flush server-side as a second line of defence. "
        "log_ask_text is opt-in and OFF by default: when true, the literal "
        "text typed into the ask bar is also recorded, to help tune "
        "retrieval later. Every other field, composer and filter box is "
        "never logged beyond \"it was used\" — never what was typed. "
        "Nothing this collects ever leaves this machine.")
    try:
        CFG_PATH.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


_write_default_config()


# ── the log directory: create, rotate, cap ──────────────────────────────
def _day_path(ts=None):
    return LOG_DIR / (time.strftime("%Y-%m-%d", time.localtime(ts or time.time())) + ".jsonl")


_last_rotate = [0.0]
_FLUSH_LOCK = threading.Lock()


def _rotate():
    """Move day-files older than MAX_RETAIN_DAYS to usage/archive/, out of the
    report's and the Time pane's glob. Nothing is deleted; a name already in the
    archive stays put. Throttled to once an hour so a burst of flushes does not
    stat the whole directory every time."""
    now = time.time()
    if now - _last_rotate[0] < ROTATE_EVERY_S:
        return
    _last_rotate[0] = now
    cutoff = now - MAX_RETAIN_DAYS * 86400
    archive = LOG_DIR / "archive"
    try:
        for f in LOG_DIR.glob("*.jsonl"):
            try:
                if f.stat().st_mtime < cutoff and not (archive / f.name).exists():
                    archive.mkdir(exist_ok=True)
                    f.rename(archive / f.name)
            except OSError:
                continue
    except OSError:
        pass


def _flush(q, body):
    """POST (q, body) — a mutating route; the shell guards it by arity (any
    two-parameter handler is treated as a POST route, see server.py
    load_panes()) before this ever runs.
    """
    if not cfg().get("enabled", True):
        return {"ok": False, "reason": "usage collection is disabled in "
                "workbench/usage.config.json"}
    if not isinstance(body, dict):
        return {"ok": False, "reason": "bad body"}

    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return {"ok": False, "reason": f"could not create usage/: {e}"}
    _rotate()

    path = _day_path()
    try: cur = path.stat().st_size
    except OSError: cur = 0
    if cur >= MAX_DAY_BYTES:
        return {"ok": False,
                "reason": f"today's usage log is at its {MAX_DAY_BYTES >> 20} MB cap"}

    def clip(key, cap):
        v = body.get(key)
        return v[:cap] if isinstance(v, list) else []

    rec = {
        "recv_ms": round(time.time() * 1000),
        "session": str(body.get("session") or "")[:64],
        "window": str(body.get("window") or "")[:32],
        "ctl": clip("ctl", MAX_ROWS_PER_LIST),
        "seen": clip("seen", MAX_ROWS_PER_LIST),
        "visits": clip("visits", MAX_ROWS_PER_LIST),
        "heat": clip("heat", MAX_HEAT_PANES_PER_FLUSH),
        # activity heartbeats: one counter per pane per minute, no key or field
        # identity and no content — see usage.js. They exist so panes/hours.py
        # can tell "typing for 15 minutes" from "away from the machine".
        "beats": clip("beats", MAX_ROWS_PER_LIST),
    }
    # The one opt-in exception, re-checked here so a page that was left open
    # across a config edit cannot keep sending text the user just turned off.
    if cfg().get("log_ask_text") and isinstance(body.get("ask_text"), list):
        texts = [str(t)[:ASK_TEXT_CHARS] for t in body["ask_text"]
                 if str(t).strip()][:MAX_ASK_TEXTS_PER_FLUSH]
        if texts:
            rec["ask_text"] = texts

    try:
        with _FLUSH_LOCK, open(path, "a", encoding="utf-8") as f:
            f.write(core.dumps(rec).decode("utf-8") + "\n")
    except OSError as e:
        return {"ok": False, "reason": f"write failed: {e}"}
    return {"ok": True}


def _config(q):
    c = cfg()
    return {"enabled": bool(c.get("enabled", True)),
            "log_ask_text": bool(c.get("log_ask_text", False))}


ROUTES = {
    "/api/usage/config": _config,
    "/api/usage/flush": _flush,
}
