"""The plan meters, read once: GET /api/oauth/usage with the CLI's own token.

Its own module so a reader needs nothing else: the maintenance worker calls
fetch_limits() every minute, and it restarts for every file it has loaded
(tools/selfreload.py). Loading panes/quota.py there made each Usage or provider
pane edit restart the worker. This imports no other pane; quota.py calls it.
"""
import json
import logging
import os
import atomic
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

CREDS = Path.home() / ".claude" / ".credentials.json"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CREDIT_KEY = "iguana_necktie"          # the endpoint's name for the $250 cloud-session credit (seen 23-10-2026)

# One reading shared by every process (24-10-2026). The server, the maintenance worker, the watcher, cloudrun, delegate
# and the burns each asked the endpoint on their own, about 2.7 calls a minute together, and it answered HTTP 429 to all
# but the first: `cloudrun.py status` could not read the cloud credit at all. Every good read is written here (raw JSON);
# a reader takes it while it is younger than SHARED_TTL_S instead of asking again, and `usage_raw(stale_ok=...)` falls
# back to it when the endpoint refuses.
RAW_CACHE = Path(os.environ.get("WB_USAGE_CACHE") or Path.home() / ".claude" / "workbench-agent" / "usage-raw.json")
SHARED_TTL_S = 90          # 50 until 25-10: about 78 reads an hour between the processes still drew 429s

# A failing read (HTTP 429 from asking every minute, an outage, an expired token) backs off like the Codex meter
# (panes/openai_bridge.py): the endpoint is not asked again until the back-off is over, and the answer in between is the
# same {"error": ...} without a network call. Shorter than Codex's (1 min, doubling, up to 10 min) because the pacer
# and the dispatch gates read this meter and should see it again soon. The first good read clears it; `force` (a
# manual refresh) asks anyway. Per process: the server, the maintenance worker and each tool back off on their own.
BACKOFF_FIRST_S, BACKOFF_MAX_S, AUTH_BACKOFF_S = 60, 600, 3600
_fails = {"n": 0, "next": 0.0, "last": ""}
_log = logging.getLogger("meter")

# The back-off is shared too (25-10-2026). From 06:43 to past 09:50 on 25-10 the endpoint answered HTTP 429 with
# "Retry-After: 120" to every read, and the meter showed the 03:20-08:19 window as current at "0.0h" left. Each process
# backed off on its own, and the watcher and meterwatch are new processes every run, so five callers (server, cburn,
# its twin, watcher tick, meterwatch) kept asking about 78 times an hour and the endpoint never saw its two quiet
# minutes. Now a refused read is written here with the server's Retry-After, and no process asks before it is over;
# the first one past it claims the next probe so they do not all ask at once.
# Both files sit next to RAW_CACHE unless set (None = beside it, read at call time): a test that patches RAW_CACHE gets
# its own back-off and samples, never the live ones (a test's fake 429 held the live meter for a minute on 25-10).
BACKOFF_FILE = Path(os.environ["WB_USAGE_BACKOFF"]) if os.environ.get("WB_USAGE_BACKOFF") else None
PROBE_CLAIM_S = 20

# Every good network read is a meter sample, written here by whichever process made it (25-10-2026). The samples were
# written only by the server when a page polled the header bars, so with no page open, or with the server answering
# from the shared reading, the history had hours-long holes. One row per change, or every SAMPLE_EVERY regardless.
SAMPLES = Path(os.environ["WB_QUOTA_SAMPLES"]) if os.environ.get("WB_QUOTA_SAMPLES") else None
SAMPLE_EVERY = 300.0

# A reading dated ahead of the real clock is a test's, never the meter's (02-11-2026). At 22:32 test_signoff's global
# patch of time.time (1.8e9, January 2027) was on while the delegation_view warm thread, started by another test module's
# import, read the real endpoint: usage-raw.json and quota-samples.jsonl got t = 1.8e9. Every reader then took the
# "fresh" 39% for 26 minutes and append_sample refused each newer row as older than the last. Nothing stores or trusts
# such a date now.
FUTURE_SLACK_S = 60
BACKOFF_MAX_AHEAD_S = 86400    # a Retry-After is minutes; a back-off further off than this came from a fake clock


def from_future(t, slack=FUTURE_SLACK_S):
    """True when epoch `t` is ahead of the real clock. datetime.now() is C: a test's patch of time.time cannot move it."""
    try:
        return float(t) > datetime.now().timestamp() + slack
    except (TypeError, ValueError):
        return False


def _iso_to_epoch(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def backoff_path():
    return BACKOFF_FILE or RAW_CACHE.with_name("usage-backoff.json")


def samples_path():
    return SAMPLES or RAW_CACHE.with_name("quota-samples.jsonl")


def _creds_fp():
    """Cheap fingerprint of CREDS on disk ([mtime_ns, size]) to detect token refresh without exposing secrets."""
    try:
        st = CREDS.stat()
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return None


def shared_backoff(now=None):
    """{"until", "n", "error", "at"} while the shared back-off is on, else None."""
    try:
        d = json.loads(backoff_path().read_text(encoding="utf-8"))
        now = time.time() if now is None else now
        until = float(d["until"])
        if from_future(until, BACKOFF_MAX_AHEAD_S):
            return None
        if d.get("code") == 401 and d.get("creds_fp"):
            cur_fp = _creds_fp()
            if cur_fp is not None and cur_fp != d["creds_fp"]:
                return None
            until = max(until, float(d.get("at") or 0) + AUTH_BACKOFF_S)
            if from_future(until, BACKOFF_MAX_AHEAD_S):
                return None
        if until > now:
            return dict(d, until=until)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _write_backoff(d):
    if from_future(d.get("until"), BACKOFF_MAX_AHEAD_S):
        return
    try:
        backoff_path().parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(backoff_path(), json.dumps(d))
    except OSError:
        pass


def _last_backoff():
    try:
        d = json.loads(backoff_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _claim_probe(now):
    """Past the back-off: this process asks; the others wait PROBE_CLAIM_S for its answer."""
    d = _last_backoff()
    if d.get("n"):
        _write_backoff(dict(d, until=now + PROBE_CLAIM_S, probe=os.getpid()))


def _note_refusal(error, retry_after, now, code=None):
    d = _last_backoff()
    n = int(d.get("n") or 0) + 1
    wait = max(float(retry_after or 0), min(BACKOFF_FIRST_S * 2 ** (n - 1), BACKOFF_MAX_S))
    row = {"until": now + wait, "n": n, "error": error, "at": now, "since": d.get("since") or now}
    if code == 401:
        fp = _creds_fp()
        row["code"] = 401
        if fp is not None:
            row["creds_fp"] = fp
    _write_backoff(row)
    return now + wait


def _clear_backoff():
    try: backoff_path().unlink(missing_ok=True)
    except OSError: pass


def _retry_after(e):
    try:
        return float((e.headers or {}).get("Retry-After") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _ask(tok, timeout=15):
    """One network read: (raw, None) or (None, (error text, Retry-After s)). Writes the shared back-off either way."""
    now = time.time()
    _claim_probe(now)
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": "Bearer " + tok, "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "claude-code/workbench"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = json.loads(r.read().decode("utf-8"))
        if not isinstance(raw, dict): raise ValueError("non-object usage response")
    except urllib.error.HTTPError as e:
        err = "OAuth token expired — run any claude command and it refreshes" if e.code == 401 else f"usage endpoint answered HTTP {e.code}"
        try: _note_refusal(err, _retry_after(e), now, code=e.code)
        finally: e.close()
        return None, err
    except (urllib.error.URLError, OSError, ValueError) as e:
        err = f"usage endpoint unreachable: {e}"
        _note_refusal(err, 0, now)
        return None, err
    _clear_backoff()
    return raw, None


def sample_row(lim):
    """The quota-samples.jsonl row for one parsed reading."""
    row = {"t": round(lim["fetched"]), "s": lim["session"]["pct"], "w": lim["week"]["pct"],
           "sr": lim["session"]["resets_at"], "wr": lim["week"]["resets_at"]}
    # per-model weekly meters, by display name — they get inferred caps too
    sc = {x["name"]: x["pct"] for x in (lim.get("scoped") or []) if x.get("pct") is not None}
    if sc:
        row["sc"] = sc
    cc = (lim.get("cloud_credit") or {}).get("used")
    if cc is not None:
        row["cc"] = round(float(cc), 4)    # cloud-session credit used, $ (watcher check cloud-credit pairs it with s/w)
    return row


def _last_sample():
    try:
        with open(samples_path(), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 1024))
            for line in reversed(f.read().splitlines()):
                try:
                    row = json.loads(line.decode("utf-8").strip("\x00"))
                except ValueError:
                    continue
                if isinstance(row, dict) and not from_future(row.get("t")):
                    return row
    except OSError:
        pass
    return None


def append_sample(lim):
    """Append a reading when it changed, or every SAMPLE_EVERY regardless; the row, or None when nothing was written."""
    if not lim or lim.get("error") or lim.get("stale") or not lim.get("fetched") or from_future(lim["fetched"]):
        return None
    row = sample_row(lim)
    last = _last_sample()
    if last and last.get("s") == row["s"] and last.get("w") == row["w"] \
            and (last.get("sc") or {}) == (row.get("sc") or {}) and last.get("cc") == row.get("cc") \
            and row["t"] - last.get("t", 0) < SAMPLE_EVERY:
        return None
    if last and row["t"] <= last.get("t", 0):
        return None
    try:
        samples_path().parent.mkdir(parents=True, exist_ok=True)
        with open(samples_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        return None
    return row


def fetch_limits(force=False):
    now = time.time()
    if _fails["n"] and now < _fails["next"] and not force:
        return {"error": _fails["last"], "backoff_until": _fails["next"]}
    sb = None if force else shared_backoff(now)
    if sb:
        return {"error": sb.get("error") or "usage endpoint backing off", "backoff_until": float(sb["until"])}
    out = _fetch_limits(shared=not force)
    if "error" in out and out.get("network"):
        _fails["n"] += 1
        _fails["last"] = out["error"]
        _fails["next"] = now + min(BACKOFF_FIRST_S * 2 ** (_fails["n"] - 1), BACKOFF_MAX_S)
        _log.debug("anthropic meter read failed (%d in a row, next try in %ds): %s",
                   _fails["n"], _fails["next"] - now, out["error"])
        out.pop("network")
    elif "error" not in out:
        if _fails["n"]:
            _log.info("anthropic meter read works again after %d failure(s)", _fails["n"])
        _fails.update(n=0, next=0.0, last="")
    return out


def _read_creds(strict=False):
    try: raw = json.loads(CREDS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        if strict: raise
        return None
    return raw.get("claudeAiOauth") if isinstance(raw, dict) and isinstance(raw.get("claudeAiOauth"), dict) else {}


def _fetch_limits(shared=True):
    creds = _read_creds()
    if creds is None:
        return {"error": "no CLI credentials at ~/.claude/.credentials.json"}
    tok = creds.get("accessToken")
    if not tok:
        return {"error": "the CLI is not signed in (no OAuth token)"}
    raw, at, plan_sig = _cached_raw_with_plan(SHARED_TTL_S) if shared else (None, None, None)     # a manual refresh asks the endpoint itself
    cur_sig = _creds_plan_sig(creds)
    if raw is not None and plan_sig is not None and any(plan_sig) and any(cur_sig) and plan_sig != cur_sig:
        invalidate_plan_cache()
        raw, at = None, None
    if raw is None:
        raw, err = _ask(tok)
        if raw is None:
            return {"error": err, "network": True}
        at = time.time()
        _store_raw(raw, at, plan_sig=cur_sig)
        out = _parse(raw, creds, at)
        append_sample(out)
        return out
    return _parse(raw, creds, at)


def _parse(raw, creds, at):
    out = {"plan": creds.get("subscriptionType"), "tier": creds.get("rateLimitTier"),
           "fetched": at, "scoped": []}
    fh, sd = raw.get("five_hour") or {}, raw.get("seven_day") or {}
    out["session"] = {"pct": fh.get("utilization"), "resets_at": _iso_to_epoch(fh.get("resets_at")),
                      "window_s": 5 * 3600}
    out["week"] = {"pct": sd.get("utilization"), "resets_at": _iso_to_epoch(sd.get("resets_at")),
                   "window_s": 7 * 86400}
    for lim in raw.get("limits") or []:
        if lim.get("kind") == "weekly_scoped":
            sc = (lim.get("scope") or {}).get("model") or {}
            out["scoped"].append({"name": sc.get("display_name") or sc.get("id") or "model",
                                  "pct": lim.get("percent"), "resets_at": _iso_to_epoch(lim.get("resets_at")),
                                  "severity": lim.get("severity")})
    ex = raw.get("extra_usage") or {}
    out["extra"] = {"enabled": ex.get("is_enabled"), "used": ex.get("used_credits"),
                    "limit": ex.get("monthly_limit"), "currency": ex.get("currency")}
    cc = raw.get(CREDIT_KEY) or {}
    if cc.get("used_dollars") is not None:
        out["cloud_credit"] = {"used": cc.get("used_dollars"), "limit": cc.get("limit_dollars"),
                               "remaining": cc.get("remaining_dollars"), "expires": _iso_to_epoch(cc.get("resets_at"))}
    return out


def _creds_plan_sig(creds=None):
    """(subscriptionType, rateLimitTier) tuple from live CLI credentials."""
    creds = _read_creds() or {} if creds is None else creds
    return (str(creds.get("subscriptionType") or ""), str(creds.get("rateLimitTier") or ""))


def invalidate_plan_cache():
    """Clear stale raw meter cache & backoff when subscription plan/tier changes (e.g., Max -> Claude Pro)."""
    _fails.update(n=0, next=0.0, last="")
    _clear_backoff()
    for p in (RAW_CACHE, RAW_CACHE.with_name("quota-caps.json")):
        try: p.unlink(missing_ok=True)
        except OSError: pass


def _store_raw(raw, at, plan_sig=None):
    if from_future(at):
        return
    try:
        RAW_CACHE.parent.mkdir(parents=True, exist_ok=True)
        sig = list(plan_sig) if plan_sig is not None else list(_creds_plan_sig())
        atomic.write_text(RAW_CACHE, json.dumps({"t": at, "raw": raw, "plan_sig": sig}))
    except OSError:
        pass


def _cached_raw_with_plan(max_age_s):
    try:
        d = json.loads(RAW_CACHE.read_text(encoding="utf-8"))
        at = float(d["t"])
        if (max_age_s is None or time.time() - at <= max_age_s) and isinstance(d.get("raw"), dict) and not from_future(at):
            ps = d.get("plan_sig")
            sig = tuple(ps[:2]) if isinstance(ps, list) and len(ps) >= 2 else None
            return d["raw"], at, sig
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None, None, None


def cached_raw(max_age_s):
    """(raw, fetched epoch) of the last good read by any process, or (None, None) when there is none that young.
    Pass max_age_s=None to accept any non-future cached reading (disk fallback when live fetches are backing off)."""
    raw, at, sig = _cached_raw_with_plan(max_age_s)
    cur_sig = _creds_plan_sig()
    if raw is not None and sig is not None and any(sig) and any(cur_sig) and sig != cur_sig:
        invalidate_plan_cache()
        return None, None
    return raw, at


def cached_limits(max_age_s=None):
    """(parsed limits dict, fetched epoch) from RAW_CACHE without touching the network, or (None, None)."""
    raw, at = cached_raw(max_age_s)
    if raw is None:
        return None, None
    return _parse(raw, _read_creds() or {}, at), at


def usage_raw(fresh_s=SHARED_TTL_S, stale_ok_s=0, timeout=15):
    """(raw, fetched epoch): the shared reading when younger than `fresh_s`, else one network read (stored for the
    others); when the endpoint refuses, the shared reading up to `stale_ok_s` old. Raises when there is neither."""
    raw, at = cached_raw(fresh_s)
    if raw is not None:
        return raw, at
    creds = _read_creds(strict=True)
    tok = creds.get("accessToken")
    if not tok:
        raise RuntimeError("the CLI is not signed in")
    sb = shared_backoff()
    raw, err = (None, sb.get("error") or "backing off") if sb else _ask(tok, timeout=timeout)
    if raw is None:
        raw, at = cached_raw(stale_ok_s) if stale_ok_s else (None, None)
        if raw is None:
            raise RuntimeError(f"usage endpoint: {err}; no shared reading under {stale_ok_s / 60:.0f} min old")
        return raw, at
    at = time.time()
    _store_raw(raw, at)
    append_sample(_parse(raw, creds, at))
    return raw, at
