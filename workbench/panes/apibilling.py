"""Claude panes and workers on the owner's prepaid API credits when the subscription runs out (23-10-2026).

The owner: "i have some api credits on claude we gotta use like 300$ of them ... hook it up so we can use it here since im about
to run out of usage ... i dont wanna pay for credits when we run out and definitely dont do that, just trying to use the
api credits they gave me".

HOW IT WORKS
  Billing is chosen per CLI process, at spawn (panes/_agent/claude_process.py `_start_process` -> `decide`). 'sub' (the
  default) runs on the claude.ai login as always; 'api' runs the same CLI with the key from settings.apiKeyHelper on that one process.
  Claude Code docs (code.claude.com/docs/en/iam, "Authentication precedence", read 23-10-2026): "In non-interactive mode
  (-p), the key is always used when present", over a subscription login; checked on CLI 2.1.309 with a fake key (401
  "Invalid API key", not a subscription answer). Nothing is set globally: the owner's own terminal sessions and every 'sub'
  pane never see the key (the spawn strips an inherited ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN, agenthost.child_env).
  The key is never in the process's environment: the CLI asks workbench/apikey_helper.py for it (settings.apiKeyHelper,
  set in claude_process), so its Bash tool, hooks and MCP servers cannot see it and the permission mode stays as asked.
  (Until 23-10 it was ANTHROPIC_API_KEY plus CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1, which forces the default permission
  mode: every API pane prompted on reads outside the repo.)

  Which mode: a per-session choice (`sessions` in the state file: the page, `delegate.py start --billing api`, or this
  module's CLI) wins; with none, 'api' only when `auto` is on AND the subscription is out (the 5-hour meter at the
  worker-hold line or its limit hit, or the weekly meter at WEEKLY_FULL). Auto is OFF until the owner turns it on, after he
  has seen api mode work. When a session hits its sub limit and auto is on, it is restarted on api at its next turn (a
  delegated worker gets a "continue" armed at once); an auto-api session goes back to the sub once it has room again.

THE KEY never enters the repo, a log, a transcript, the agent host's spec file or a tool call: it lives in KEY_FILE
  (mode 600, its directory 700), typed by the owner into this module's page (/api/apibilling/page; a same-origin browser POST,
  never a chat message). The agent host gets the file's PATH (WB_APIKEY_FILE) and reads it at spawn. Guards: the agent
  hook refuses any tool call that names KEY_FILE or reads /proc/*/environ; tools/vault.py match/redact treats an
  Anthropic key pattern as a vault value, so the hook, the runtime gate, fleetlog, the transcript exporter and the
  pre-commit hook refuse or redact it.

DON'T PAY (the hard rule), four locks:
  1. The owner confirms on the page that auto-reload is OFF in the console (we cannot read it through the API); api mode is
     refused until he has, and the confirmation is recorded with its time.
  2. A local ledger (LEDGER): every api-mode result's cost, the larger of the CLI's own total_cost_usd delta and tokens
     x list price (PRICE, the claude-api skill's table cached 06-10-2026, 1-hour cache writes at 2x input). At the cap
     (default $290 of the $300 credit) api mode is exhausted: no api spawn, and running api sessions move back to the
     sub at their next turn (kill switch on the page does the same at once).
  3. Each api process carries --max-budget-usd = what is left under the cap at its start, so one runaway process
     cannot pass it alone (several at once can overlap by what each was given; lock 2 stops them at their next turn).
  4. A credit/billing/auth error from the API marks api mode exhausted; the session that hit it moves to the sub and a
     worker's continue goes out at once (on_stop; 24-10 three workers sat on "Credit balance is too low" until resumed
     by hand). Where the sub is out too, that continue meets the sub limit and waits for its reset as any limit does.
     Prepaid credits with auto-reload off cannot charge a card: the API refuses at a zero balance.

    python workbench/panes/apibilling.py status
    python workbench/panes/apibilling.py session <pane key> api|sub|auto
    python workbench/panes/apibilling.py stop            # kill switch: exhaust api mode now
"""
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

HOME = Path(os.environ.get("WB_APIBILL_HOME") or Path.home() / ".claude" / "workbench-agent" / "apibilling")
KEY_FILE = Path(os.environ.get("WB_APIBILL_KEY") or Path.home() / ".config" / "anthropic-credits" / "api_key")
STATE = HOME / "state.json"
LEDGER = HOME / "ledger.jsonl"
CONSOLE = {"keys": "https://platform.claude.com/settings/keys",
           "billing": "https://platform.claude.com/settings/billing",
           "limits": "https://platform.claude.com/settings/limits"}
DEFAULTS = {"credit_usd": 100.0, "cap_usd": 100.0, "auto": False, "autoreload_off": None, "exhausted": None,
            "sessions": {}}
KEY_RE = re.compile(r"^sk-ant-(?:api\d\d|usr\d{0,2})-[A-Za-z0-9_\-]{20,}$")   # console keys: api03, and the newer usr form (23-10)
WEEKLY_FULL = 98.0       # weekly meter % that counts as "out"
FIVE_H_FULL = 95.0       # 5-hour meter % when pace.json has no worker_hold_pct
FRONT_FULL = 100.0       # 5-hour meter % that counts as "out" for a pane the owner talks to (no hold line for him)
# $/MTok (input, cache read, output) at list price; cache writes are 1.25x (5 min) / 2x (1 h) input. Haiku 5.5 at its
# >100K-prompt price, so the ledger never under-counts. The CLI's own figure is used when it is higher.
PRICE = {"fable": (10.0, 0.25, 50.0), "mythos": (10.0, 0.25, 50.0), "opus": (4.0, 0.20, 20.0),
         "sonnet": (2.0, 0.20, 10.0), "haiku": (0.50, 0.05, 2.50)}
PRICE_DEFAULT = PRICE["fable"]
BILLING_ERR = re.compile(r"credit balance|insufficient[_ ]?(?:credit|funds|balance)|purchase credits|billing|"
                         r"payment required|invalid (?:x-)?api[ _-]?key|authentication_error|fix external api key|"
                         r"api key (?:is )?(?:invalid|disabled|revoked)|spend limit|usage limit for this (?:org|workspace)",
                         re.I)
_L = threading.Lock()
_SPENT = {"sig": None, "usd": 0.0, "by": {}}


# ── storage ─────────────────────────────────────────────────────────────

def _e(usd):
    from panes.realcost import real_text
    return real_text(usd)


def _write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")     # its own file per call: threads shared `.tmp<pid>` (one os.replace took the other's)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def state():
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    out = {**DEFAULTS, **(d if isinstance(d, dict) else {})}
    sess = out.get("sessions")
    out["sessions"] = dict(sess) if isinstance(sess, dict) else {}
    return out


def _update(fn):
    with _L:
        st = state()
        fn(st)
        _write(STATE, json.dumps(st, indent=1), 0o644)
        return st


def key():
    """The saved key, or "" (missing, unreadable or not an Anthropic API key)."""
    try:
        k = KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return k if KEY_RE.match(k) else ""


def save_key(text):
    k = str(text or "").strip()
    if not KEY_RE.match(k):
        raise ValueError("that is not an Anthropic API key (sk-ant-api03-... or sk-ant-usr-...)")
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(KEY_FILE.parent, 0o700)
    with _L:                                # _update's lock: two saves do not interleave (_update itself takes _L, so it runs after)
        _write(KEY_FILE, k + "\n", 0o600)
    _update(lambda st: st.update(exhausted=None) if (st.get("exhausted") or {}).get("why") == "auth" else None)


# ── the ledger ──────────────────────────────────────────────────────────

def price(model):
    m = str(model or "").lower()
    for k, v in PRICE.items():
        if k in m:
            return v
    return PRICE_DEFAULT


def token_cost(model, usage):
    """Dollars for one result's usage at list price (5-minute vs 1-hour cache writes from usage.cache_creation)."""
    u = usage or {}
    pin, pcr, pout = price(model)
    cw = u.get("cache_creation_input_tokens") or 0
    cw1h = ((u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0) if isinstance(u.get("cache_creation"), dict) else 0
    cw1h = min(cw1h, cw)
    return ((u.get("input_tokens") or 0) * pin + (cw - cw1h) * pin * 1.25 + cw1h * pin * 2.0
            + (u.get("cache_read_input_tokens") or 0) * pcr + (u.get("output_tokens") or 0) * pout) / 1e6


def spent():
    """(total $, {session key: $}) from the ledger; re-read only when it changed."""
    try:
        st = LEDGER.stat()
        sig = (str(LEDGER), st.st_size, st.st_mtime_ns)
    except OSError:
        return 0.0, {}
    with _L:
        if _SPENT["sig"] != sig:
            usd, by = 0.0, {}
            try:
                with open(LEDGER, encoding="utf-8") as f:
                    for ln in f:
                        try:
                            r = json.loads(ln)
                            c = float(r.get("usd") or 0)
                            if not math.isfinite(c):
                                continue
                            k = r.get("key") or "?"
                            hash(k)                                      # a list/dict key is no session: skip the row
                        except (ValueError, TypeError, AttributeError):
                            continue
                        usd += c
                        by[k] = by.get(k, 0.0) + c
            except OSError:
                return 0.0, {}
            _SPENT.update(sig=sig, usd=usd, by=by)
        return _SPENT["usd"], dict(_SPENT["by"])


def left(st=None):
    st = st or state()
    try: cap = float(st["cap_usd"])
    except (TypeError, ValueError): cap = 0.0
    return max(0.0, (cap if math.isfinite(cap) else 0.0) - spent()[0])


def record(key_, title, model, cli_usd, usage, now=None):
    # The CLI's own figure is what the console bills (23-10: a Haiku check cost $0.0018 by the CLI, $0.009 by list price
    # on cache writes, which would have stopped panes at ~$20 of the $100). The estimate only when the CLI gives none.
    usd = float(cli_usd) if cli_usd else token_cost(model, usage)
    row = {"t": round(now or time.time(), 1), "key": key_, "title": str(title or "")[:60], "model": model,
           "usd": round(usd, 6), "cli_usd": round(float(cli_usd or 0), 6),
           "tokens": {k: (usage or {}).get(k) or 0 for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                                            "cache_creation_input_tokens")}}
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with _L, open(LEDGER, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return usd


def exhaust(why, text=""):
    _update(lambda st: st.update(exhausted={"t": round(time.time(), 1), "why": why, "text": str(text)[:200]}))


# ── the decision ────────────────────────────────────────────────────────

def allowed(st=None):
    """(ok, reason): may an api-mode process start now?"""
    st = st or state()
    if not key():
        return False, "no API key saved (the page: /api/apibilling/page)"
    if not st.get("autoreload_off"):
        return False, "The owner has not confirmed auto-reload is off in the console"
    if st.get("exhausted"):
        why = st["exhausted"].get("why") if isinstance(st["exhausted"], dict) else st["exhausted"]
        return False, f"api mode exhausted ({why}); reset on the page"
    if left(st) <= 0:          # the full balance ("use up the whole limit"); running processes finish
        return False, f"cap reached: {_e(spent()[0])} of {_e(st['cap_usd'])}"
    return True, f"{_e(left(st))} left under the {_e(st['cap_usd'])} cap"


def _hold_line():
    try:
        from panes._agent import prelimit
        return prelimit.hold_pct() or FIVE_H_FULL
    except Exception:
        return FIVE_H_FULL


def _meters(now):
    """The pacer's reading of the subscription meters: s / w (5-hour / weekly %), sr (5-hour reset)."""
    try:
        from panes._agent import pacer
        return pacer.reading(now) or {}
    except Exception:
        return {}


def _front(s):
    """A pane the owner talks to (not a delegated worker). such a pane is never on api while the subscription
    has room: the worker hold line does not count for it, only a real limit or a full meter."""
    if s is None:
        return False
    try:
        from panes import delegation
        return not delegation.is_worker(getattr(s, "key", ""))
    except Exception:
        return False


def sub_out(s=None, now=None):
    """Why the subscription counts as out now, or None: this session's limit is still ahead, or the meters say so."""
    now = time.time() if now is None else now
    front = _front(s)
    lim = getattr(s, "limit", None) if s is not None else None
    if isinstance(lim, dict) and (lim.get("reset") or now + 1) > now and not (front and lim.get("hold")):
        return "this session hit its subscription limit" if not lim.get("hold") else "held at the 5-hour line"
    r = _meters(now)
    meter = None
    if r.get("s") is not None and float(r["s"]) >= (FRONT_FULL if front else _hold_line()) and (r.get("sr") or 0) > now:
        meter = f"5-hour meter at {float(r['s']):.0f}%"
    elif r.get("w") is not None and float(r["w"]) >= WEEKLY_FULL:
        meter = f"weekly meter at {float(r['w']):.0f}%"
    # its limit's reset, kept past the api turn that cleared it; a readable meter with room overrules it (23-10: a
    # wrong credits_until kept two panes on api after the 17:20 reset)
    if (getattr(s, "credits_until", None) or 0) > now and (meter or r.get("s") is None):
        return "this session's subscription limit has not reset yet"
    return meter


def choice(key_):
    return state()["sessions"].get(key_) or "auto"


def _claude_account(s):
    if getattr(s, "guest", None):             # a guest's work never spends the owner's API credits (guest_policy strips `billing`; auto, the sweep and move_now did not ask)
        return False
    try:
        from panes._agent import localclaude
        if localclaude.is_local(getattr(s, "model", "")):
            return False
    except Exception:
        pass
    from . import providers
    return providers.get_adapter(getattr(s, "provider", "anthropic")).caps.supports_credits_carry


def decide(s, now=None):
    """('api' | 'sub', why) for the process about to start for session `s`."""
    if not _claude_account(s):
        return "sub", "not a Claude account session"
    st = state()
    c = st["sessions"].get(getattr(s, "key", "")) or "auto"
    if c == "sub":
        return "sub", "set to sub"
    if c == "api":
        why = "set to api"
    else:
        out = sub_out(s, now) if st.get("auto") else None
        if not out:
            return "sub", "subscription" if st.get("auto") else "subscription (auto-switch off)"
        why = "auto: " + out
    ok, reason = allowed(st)
    return ("api", f"{why}; {reason}") if ok else ("sub", f"api refused: {reason}")


HELPER = Path(__file__).resolve().parent.parent / "apikey_helper.py"


def helper_cmd():
    """settings.apiKeyHelper for an api process: the CLI asks this for the key, so the key is never in the process's
    environment (nor a Bash child's) and the host spec holds only this command. 23-10: the key used to ride
    ANTHROPIC_API_KEY with CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1 to keep it out of Bash, and that variable forces the
    permission mode to default: API panes prompted on every Read outside the repo."""
    import shlex
    return " ".join(shlex.quote(str(x)) for x in (sys.executable, HELPER, KEY_FILE))


def spawn_env(mode):
    """What the CLI process gets on top of the server's environment (agenthost.child_env strips any inherited key). An
    api process takes its key through helper_cmd() in its settings, never through the environment."""
    if mode != "api":
        return {"WB_BILLING": "sub"}
    if not key():
        raise RuntimeError("api billing asked for, but no API key is saved")
    return {"WB_BILLING": "api"}


def budget_cap():
    """--max-budget-usd for a new api process: what is left under the cap (the CLI stops the process there)."""
    return round(max(0.01, left()), 2)


# ── hooks from the session ──────────────────────────────────────────────

def on_result(s, o, turn_cost):
    """A result event of a process; records api spend and enforces the cap / billing errors. Never raises."""
    try:
        if getattr(s, "billing", "sub") != "api":
            return
        model = ", ".join((o.get("modelUsage") or {}).keys()) or getattr(s, "live_model", "") or getattr(s, "model", "")
        record(getattr(s, "key", "?"), getattr(s, "name", "") or getattr(s, "title", ""), model, turn_cost, o.get("usage"))
        text = str(o.get("result") or "")
        if o.get("is_error") and (BILLING_ERR.search(text) or o.get("api_error_status") in (401, 402, 403)):
            exhaust("auth" if re.search(r"api[ _-]?key|authentication|401", text, re.I) else "billing", text)
        ok, why = allowed()
        if not ok:
            _to_sub(s, f"API credits stopped: {why}")
        elif o.get("subtype") == "error_max_budget_usd":
            _to_sub(s, "this process reached the budget it was started with", quiet=True)   # respawn: a fresh budget
        elif choice(getattr(s, "key", "")) == "auto" and not state().get("auto"):
            _to_sub(s, "auto-switch is off", quiet=True)
        elif choice(getattr(s, "key", "")) == "auto" and not sub_out(s):
            _to_sub(s, "the subscription has room again", quiet=True)
    except Exception:
        pass


def _to_sub(s, why, quiet=False):
    rw = getattr(s, "restart_why", None)
    if isinstance(rw, list) and "billing" not in rw:
        rw.append("billing")
        if not quiet:
            s._put({"kind": "notice", "text": f"{why}; the next turn runs on the subscription"})


def on_limit(s):
    """The session hit its subscription limit. With auto on and api allowed: restart it on api at its next turn, and
    return True for a delegated worker, whose continue the caller then arms at once. Never raises."""
    try:
        st = state()
        if not st.get("auto") or choice(getattr(s, "key", "")) == "sub" or not _claude_account(s):
            return False
        ok, why = allowed(st)
        if not ok:
            return False
        s.credits_until = float((getattr(s, "limit", None) or {}).get("reset") or _meters(time.time()).get("sr")
                                or time.time() + 3600)
        rw = getattr(s, "restart_why", None)
        if getattr(s, "billing", "sub") == "api":
            return False                      # already on credits: the cap and billing errors are on_result's
        if isinstance(rw, list) and "billing" not in rw:
            rw.append("billing")
            s._put({"kind": "notice", "text": f"subscription limit: the next turn runs on API credits ({why})"})
        from panes import delegation
        return bool(delegation.is_worker(s.key))
    except Exception:
        return False


CREDIT_CONTINUE = ("continue: your last turn stopped on '{text}' (The owner's API credits ran out, not a usage limit). This "
                   "turn runs on the subscription; pick up where you were.")
CREDIT_SETTLE_S = 30     # the continue fires this long after the stop, once the error result has closed the turn


def on_stop(s, text, now=None):
    """A turn of a session on API credits stopped on a credit, billing or key error: the CLI's synthetic "Credit balance
    is too low", or the error result that carries it. Marks api mode exhausted, moves the session to the subscription at
    its next turn and, for a delegated worker (or a session with a continue already armed), arms that next turn for
    now. True when it armed one. A session on the subscription is left alone (a continue there could only loop; the
    watcher's `credit-stop` pages on it). Never raises.

    24-10 13:17-14:53: three workers on the owner's API credits stopped on "Credit balance is too low" (the credits ran out)
    and sat until the orchestrator sent each a "continue" by hand: on_result marked the restart, but nothing sent the
    turn that would apply it, and agentresume does not read the message as a limit (no reset follows it). Two of the
    stops came on turns the Workbench never sent through ensure(): the CLI's own background-task notification and a
    completion wake, which uses the live process as it is."""
    try:
        text = str(text or "")
        if getattr(s, "billing", "sub") != "api" or not BILLING_ERR.search(text):
            return False
        if not state().get("exhausted"):
            exhaust("auth" if re.search(r"api[ _-]?key|authentication|401", text, re.I) else "billing", text)
        _to_sub(s, f"API credits stopped: {text[:80]}")
        from panes import agentresume, delegation
        key_ = getattr(s, "key", "")
        if not (delegation.is_worker(key_) or agentresume.get(key_)):
            return False                      # The owner's pane: its next message runs on the subscription
        now = time.time() if now is None else now
        agentresume.arm(key_, getattr(s, "pid", None), getattr(s, "cwd", ""),
                        now + CREDIT_SETTLE_S - agentresume.BUFFER,
                        prompt=CREDIT_CONTINUE.format(text=text.strip()[:80]), now=now)
        return True
    except Exception:
        return False


SWEEP_S = 30
_SWEPT = {"t": 0.0}


def _armed_at(key_):
    """When an armed continue for `key_` fires (0: none armed). A `watching` entry is the pane's sticky "continue at
    reset" toggle waiting for the next window, not a limit: 0. 23-10: counting it moved two sessions with room onto
    api at 17:29 (the front pane among them)."""
    try:
        from panes import agentresume
        e = agentresume.get(key_) or {}
        return 0.0 if e.get("fired") or e.get("watching") else float(e.get("at") or 0)
    except Exception:
        return 0.0


def waiting(s, now=None):
    """Is `s` parked behind its subscription limit (a limit with a reset ahead, or a continue armed for later), on the
    subscription, idle, and not already moved onto api?"""
    now = now or time.time()
    if getattr(s, "billing", "sub") == "api" or getattr(s, "busy", False) or not _claude_account(s) \
            or choice(getattr(s, "key", "")) == "sub":
        return False
    reset = float((getattr(s, "limit", None) or {}).get("reset") or 0)
    # a continue armed for later without a live limit record (a pre-limit hold, or a server restart lost the record)
    # counts only while the meters say the subscription is out
    later = _armed_at(s.key) > now + 60 and reset <= now and sub_out(None, now) is not None
    if not (reset > now or later):
        return False
    if _front(s) and not sub_out(s, now):
        return False
    moved = float(getattr(s, "credits_until", 0) or 0) > now and "billing" in (getattr(s, "restart_why", None) or [])
    return not moved or later


def sweep(now=None, sessions=None):
    """Move every session waiting on a subscription limit onto api, when auto is on and api is allowed. 23-10: auto was
    switched back on at ~15:00 and the workers already limited sat until the 17:20 reset, because a session moves only
    when it hits its limit. Runs from the server tick every SWEEP_S and at once when the page, a saved key or a cleared
    stop re-enables api. A delegated worker (or any session with a continue armed) gets its continue armed for now.
    Returns the moved keys."""
    now = now or time.time()
    st = state()
    if not st.get("auto") or not allowed(st)[0]:
        return []
    if sessions is None:
        sessions = _live()
    moved = []
    for s in sessions:
        try:
            if not waiting(s, now):
                continue
            armed = _armed_at(s.key) > now + 60
            if on_limit(s) or armed:
                from panes import agentresume
                agentresume.arm(s.key, s.pid, s.cwd, now - agentresume.BUFFER)
            moved.append(s.key)
        except Exception:
            continue
    return moved


def _live():
    from panes import agent as A
    with A._SLOCK:
        return list(A._SESSIONS.values())


def settle(now=None, sessions=None):
    """Every session on api by auto whose decision now says sub (the subscription has room again, auto went off, the
    credits stopped) goes back to the subscription at its next turn. Returns the keys. "i dont want to
    notice that ur on api instead of subscription"."""
    now = now or time.time()
    back = []
    for s in (_live() if sessions is None else sessions):
        try:
            if getattr(s, "billing", "sub") != "api" or choice(getattr(s, "key", "")) != "auto" \
                    or "billing" in (getattr(s, "restart_why", None) or []):
                continue
            if decide(s, now)[0] == "sub":
                _to_sub(s, "back on the subscription", quiet=True)
                back.append(s.key)
        except Exception:
            continue
    return back


def billing_of(argv):
    """Who pays for a CLI from its argv: "api" when its --settings carry the apiKeyHelper, else "sub"."""
    for a in argv or []:
        a = str(a)
        if a.startswith("{") and '"apiKeyHelper"' in a:
            return "api"
    return "sub"


def proc_billing(p):
    """billing_of a live process: an agent host's entry argv, or a direct child's args."""
    entry = getattr(p, "entry", None)
    return billing_of(entry.get("argv") if isinstance(entry, dict) else getattr(p, "args", None))


def move_now(s, now=None):
    """The mirror of settle: a session whose live process runs on the subscription while the decision now says api (auto
    on, api allowed, the meter past this session's line: the hold line for a worker, 100% for a pane the owner talks to)
    restarts on api at its next turn. True when it is marked (or already was). 23-10 18:40: with the hold line at 85% and
    the meter at 90%, two workers kept running turns on the subscription, because billing was decided only when a
    process started and nothing moved a live one before a real limit. Called from tick, from ensure() before each turn
    (panes/_agent/claude_process.py) and from the pre-limit hold (panes/_agent/prelimit.py). Never raises."""
    try:
        if getattr(s, "billing", "sub") == "api" or not _claude_account(s) or choice(getattr(s, "key", "")) == "sub":
            return False
        rw = getattr(s, "restart_why", None)
        if not isinstance(rw, list):
            return False
        p = getattr(s, "proc", None)
        live = p is not None and p.poll() is None
        if live and proc_billing(p) == "api":  # already on api, only labelled sub (reattached before 23-10 19:00)
            s.billing = "api"
            return False
        if "billing" in rw:
            return True
        if not live:
            return False                      # no live process: its next start decides anyway
        if not state().get("auto"):
            return False
        mode, why = decide(s, now)
        if mode != "api":
            return False
        rw.append("billing")
        s._put({"kind": "notice", "text": f"the next turn runs on API credits ({why})"})
        return True
    except Exception:
        return False


def move(now=None, sessions=None):
    """move_now for every live session. Returns the keys marked."""
    return [s.key for s in (_live() if sessions is None else sessions) if move_now(s, now)]


def sub_past_line(now=None, sessions=None):
    """Live delegated workers on a subscription process, mid-turn, that the decision now puts on api and nothing has
    marked to move (watcher `worker-on-sub-past-line`). Empty while move_now works."""
    now = now or time.time()
    out = []
    for s in (_live() if sessions is None else sessions):
        try:
            p = getattr(s, "proc", None)
            if getattr(s, "billing", "sub") != "sub" or _front(s) or p is None or p.poll() is not None \
                    or not (getattr(s, "busy", False) or getattr(s, "in_flight", False)) \
                    or "billing" in (getattr(s, "restart_why", None) or []) or getattr(s, "limit", None) \
                    or choice(s.key) == "sub" or not state().get("auto") or proc_billing(p) == "api":
                continue
            mode, why = decide(s, now)
            if mode == "api":
                out.append({"key": s.key, "why": why})
        except Exception:
            continue
    return out


def mislabelled(sessions=None):
    """Live sessions whose billing label disagrees with the process that runs them (watcher `worker-on-sub-past-line`).
    Empty while _reattach and move_now relabel."""
    out = []
    for s in (_live() if sessions is None else sessions):
        try:
            p = getattr(s, "proc", None)
            if p is not None and p.poll() is None and proc_billing(p) != getattr(s, "billing", "sub"):
                out.append({"key": s.key, "label": getattr(s, "billing", "sub"), "process": proc_billing(p)})
        except Exception:
            continue
    return out


def on_api(now=None, sessions=None):
    """The live sessions on api now, for the status route and the watcher (`front-pane-on-api`)."""
    now = now or time.time()
    out = []
    for s in (_live() if sessions is None else sessions):
        if getattr(s, "billing", "sub") == "api" and getattr(s, "proc", None) is not None:
            out.append({"key": s.key, "front": _front(s), "choice": choice(s.key), "sub_out": sub_out(s, now),
                        "switching": "billing" in (getattr(s, "restart_why", None) or [])})
    return out


def tick(now=None):
    """The server's 2-second tick (completion_outbox.tick): a settle, a move and a sweep every SWEEP_S."""
    now = now or time.time()
    if now - _SWEPT["t"] < SWEEP_S:
        return []
    _SWEPT["t"] = now
    release(now)
    settle(now)
    move(now)
    return sweep(now)


def parked(now=None, sessions=None):
    """Live sessions on API credits that still sit behind the subscription meter: held at the 5-hour line, marked
    limited with a reset ahead, or with a continue armed for later (watcher `api-session-parked`). The meter neither
    bills nor stops them, so this stays empty while prelimit and release work. A session already switching back to the
    subscription, and the pane's sticky "continue at reset" toggle, do not count. 23-10 20:36-20:58: two api workers
    held by prelimit until the 22:19 reset, read "limited", resumed by hand."""
    now = now or time.time()
    out = []
    for s in (_live() if sessions is None else sessions):
        try:
            if getattr(s, "billing", "sub") != "api" or "billing" in (getattr(s, "restart_why", None) or []):
                continue
            lim = getattr(s, "limit", None) if isinstance(getattr(s, "limit", None), dict) else {}
            e = {}
            try:
                from panes import agentresume
                e = agentresume.get(s.key) or {}
            except Exception:
                pass
            later = not (e.get("fired") or e.get("watching") or e.get("sticky")) and float(e.get("at") or 0) > now + 60
            if lim.get("hold"):
                why = "held"
            elif lim and float(lim.get("reset") or 0) > now:
                why = "limited"
            elif later:
                why = "armed"
            else:
                continue
            since = float(lim.get("t") or 0) if why != "armed" else float(e.get("armed") or 0)
            out.append({"key": s.key, "why": why, "since": since or now, "reset": lim.get("reset") or e.get("reset")})
        except Exception:
            continue
    return out


def release(now=None, sessions=None):
    """Free every api session that parked() finds held or with a continue armed for a reset: its hold is cleared and
    its continue goes out now (agentresume). One marked limited by a limit text is left to the watcher: an API spend
    limit is on_result's to handle, not a reason to retry. Returns the keys freed. Runs from tick, whatever auto says."""
    now = now or time.time()
    live = _live() if sessions is None else sessions
    by_key = {getattr(s, "key", None): s for s in live}
    freed = []
    for r in parked(now, live):
        if r["why"] not in ("held", "armed"):
            continue
        s = by_key.get(r["key"])
        try:
            from panes import agentresume
            from panes._agent import prelimit
            with getattr(s, "life", threading.RLock()):
                e = agentresume.get(s.key) or {}
                prompt = prelimit.API_CONTINUE if r["why"] == "held" else (e.get("prompt") or agentresume.PROMPT)
                if r["why"] == "held":
                    s.limit = None
                    try:
                        s.save_meta()
                    except Exception:
                        pass
                agentresume.arm(s.key, s.pid, s.cwd, now - agentresume.BUFFER, prompt=prompt, now=now)
            freed.append(s.key)
        except Exception:
            continue
    return freed


# ── status, routes, page ────────────────────────────────────────────────

def status():
    from panes.realcost import USD_PER_EUR
    st = state()
    usd, by = spent()
    ok, why = allowed(st)
    return {"key_saved": bool(key()), "auto": bool(st["auto"]), "credit_usd": float(st["credit_usd"]),
            "usd_per_eur": USD_PER_EUR, "cap_usd": float(st["cap_usd"]), "spent_usd": round(usd, 4), "left_usd": round(left(st), 4),
            "autoreload_off": st.get("autoreload_off"), "exhausted": st.get("exhausted"),
            "sessions": st["sessions"], "by_session": {k: round(v, 4) for k, v in sorted(by.items(), key=lambda x: -x[1])[:20]},
            "api_ok": ok, "why": why, "sub_out": sub_out(), "console": CONSOLE,
            "pinned_sub": sorted(k for k, m in st["sessions"].items() if m == "sub"), "on_api": _safe(on_api),
            "sub_past_line": _safe(sub_past_line), "mislabelled": _safe(mislabelled), "parked": _safe(parked)}


def _safe(fn):
    try:
        return fn()
    except Exception:
        return []


def _route_key(q, body):
    if not (body or {}).get("_ui"):
        return {"error": "the key is saved from the Workbench page only"}
    try:
        save_key((body or {}).get("key"))
    except ValueError as e:
        return {"error": str(e)}
    return {"ok": True, "moved": _safe(sweep), **status()}


def set_settings(b, ui):
    """Settings from the page. Anything that can spend (auto on, a higher cap or credit, the auto-reload confirmation,
    clearing an exhaustion) needs the page itself (`ui`); the safe direction (auto off, a lower cap, the kill switch) not."""
    st = state()
    for k in ("cap_usd", "credit_usd"):
        if k in b and not math.isfinite(float(b[k])):
            raise ValueError(f"{k} must be a finite number")
    need_ui = ("auto" in b and bool(b["auto"]) and not st["auto"]) or "autoreload_off" in b or b.get("clear_exhausted") \
        or ("cap_usd" in b and float(b["cap_usd"]) > float(st["cap_usd"])) or "credit_usd" in b
    if need_ui and not ui:
        raise PermissionError("only the owner, on the Workbench page, can loosen the API-credit settings")

    def fn(s):
        if "auto" in b:
            s["auto"] = bool(b["auto"])
        if "credit_usd" in b:
            s["credit_usd"] = max(0.0, float(b["credit_usd"]))
        if "cap_usd" in b:
            s["cap_usd"] = max(0.0, float(b["cap_usd"]))
        s["cap_usd"] = min(float(s["cap_usd"]), float(s["credit_usd"]))
        if "autoreload_off" in b:
            s["autoreload_off"] = {"t": round(time.time(), 1), "via": "page"} if b["autoreload_off"] else None
        if b.get("clear_exhausted"):
            s["exhausted"] = None
        if b.get("stop"):
            s["exhausted"] = {"t": round(time.time(), 1), "why": "stopped", "text": "kill switch"}
    return _update(fn)


def set_session(key_, mode, worker=False):
    """Pin a session to api or sub, or back to auto. Only a delegated worker may be pinned to api (`worker`: delegate.py
    says so for the child it is creating, before the registry knows it). never pin a pane he talks to."""
    if mode not in ("api", "sub", "auto"):
        raise ValueError("mode is api, sub or auto")
    if mode == "api" and not worker:
        from panes import delegation
        if not delegation.is_worker(key_):
            raise ValueError("only a delegated worker can be pinned to api; a pane the owner talks to stays on auto")

    def fn(st):
        if mode == "auto":
            st["sessions"].pop(key_, None)
        else:
            st["sessions"][key_] = mode
    _update(fn)
    _restart_live(key_)
    return choice(key_)


def _restart_live(key_):
    """A live session's next turn starts a process with the new billing."""
    try:
        for s in _live():
            if getattr(s, "key", None) == key_ and isinstance(getattr(s, "restart_why", None), list) \
                    and "billing" not in s.restart_why:
                s.restart_why.append("billing")
    except Exception:
        pass


def _route_settings(q, body):
    b = dict(body or {})
    try:
        set_settings(b, ui=b.pop("_ui", False) is True)
    except (PermissionError, ValueError, TypeError) as e:
        return {"error": str(e)}
    if b.get("stop"):
        for k in state()["sessions"]:
            _restart_live(k)
    return {"ok": True, "moved": _safe(sweep), **status()}


def _route_sweep(q, body):
    """The watcher's fix for api-idle-while-waiting and front-pane-on-api: move the waiting sessions onto api and the
    ones that no longer need it back to the subscription, now."""
    return {"ok": True, "moved": _safe(sweep) + _safe(move), "back": _safe(settle), "freed": _safe(release)}


def _route_session(q, body):
    b = body or {}
    try:
        return {"ok": True, "key": b.get("key"), "mode": set_session(str(b.get("key") or ""), str(b.get("mode") or ""),
                                                                     worker=b.get("worker") is True)}
    except ValueError as e:
        return {"error": str(e)}


def _route_page(q):
    return (200, "text/html; charset=utf-8", _themed(PAGE).encode("utf-8"))


def _themed(page):
    """The light/dark switch every page the owner reopens carries (tools/themeswitch.py)."""
    tools = str(Path(__file__).resolve().parents[2] / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    import themeswitch
    return themeswitch.inject(page)


PAGE = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>API credits</title>
<style>:root{--bg:#f7f7f5;--ink:#1d1f23;--field:#fff;--edge:#b9bcc2;--ok:#17703c;--bad:#b3261e;--link:#1a5fb4;--muted:#5f6368}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#16181d;--ink:#e6e6e6;--field:#22252c;--edge:#444;--ok:#6c6;--bad:#e66;--link:#7ab;--muted:#999}}
:root[data-theme=dark]{--bg:#16181d;--ink:#e6e6e6;--field:#22252c;--edge:#444;--ok:#6c6;--bad:#e66;--link:#7ab;--muted:#999}
body{font:14px system-ui;background:var(--bg);color:var(--ink);max-width:640px;margin:24px auto;padding:0 16px}
h1{font-size:20px;margin:0}.top{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:0 0 18px}
.big{font-size:28px;font-weight:600}.ok{color:var(--ok)}.bad{color:var(--bad)}.row{margin:14px 0}
input[type=password],input[type=number]{background:var(--field);color:var(--ink);border:1px solid var(--edge);border-radius:6px;padding:6px 8px}
button:not(.tsw){background:#2d6cdf;color:#fff;border:0;border-radius:6px;padding:7px 12px;cursor:pointer}button.stop{background:#b33}
a{color:var(--link)}.muted{color:var(--muted);font-size:12px}table{border-collapse:collapse}td{padding:2px 10px 2px 0}</style></head><body>
<div class=top><h1>Claude API credits</h1><!--tsw:btn--><!--/tsw:btn--></div>
<div class=row><span class=big id=left>…</span> <span id=of class=muted></span></div>
<div class=row id=state></div>
<div class=row><b>1. Key</b> <span id=keyst></span><br>
<span class=muted>Create one at <a target=_blank href="https://platform.claude.com/settings/keys">console › API keys</a>, paste it here. It is stored in a file only the spawn reads; it never goes through a chat.</span><br>
<input type=password id=key size=40 autocomplete=off placeholder="sk-ant-api03-…"> <button onclick=saveKey()>Save key</button></div>
<div class=row><b>2. Auto-reload off</b> <span id=arst></span><br>
<span class=muted>Check <a target=_blank href="https://platform.claude.com/settings/billing">console › Billing</a>: auto-reload must be OFF, so the credits can run out but never charge your card.</span><br>
<label><input type=checkbox id=ar onchange="set({autoreload_off:this.checked})"> I checked: auto-reload is off</label></div>
<div class=row><b>3. Limits</b><br>credit $<input type=number id=credit style=width:80px onchange="set({credit_usd:+this.value})">
cap $<input type=number id=cap style=width:80px onchange="set({cap_usd:+this.value})"> <span class=muted>api mode stops at the cap</span></div>
<div class=row><b>4. Auto-switch</b><br><label><input type=checkbox id=auto onchange="set({auto:this.checked})"> when the subscription is out, new and limited Claude sessions run on these credits</label></div>
<div class=row><button class=stop onclick="set({stop:true})">Stop API use now</button> <button onclick="set({clear_exhausted:true})">Re-enable</button></div>
<div class=row id=by></div>
<script>
const H={'Content-Type':'application/json','X-Workbench':'1'};
function paint(s){if(s.error){alert(s.error);return load()}
 const eur=v=>'€'+(v/s.usd_per_eur).toFixed(2);left.textContent=eur(s.left_usd)+' left';left.className='big '+(s.api_ok?'ok':'bad');
 of.textContent='spent '+eur(s.spent_usd)+' of the '+eur(s.cap_usd)+' cap ('+eur(s.credit_usd)+' credit)';
 state.innerHTML=(s.api_ok?'<span class=ok>API mode available</span>':'<span class=bad>API mode off: '+s.why+'</span>')+(s.sub_out?' · subscription: '+s.sub_out:'');
 keyst.innerHTML=s.key_saved?'<span class=ok>saved</span>':'<span class=bad>none</span>';
 arst.innerHTML=s.autoreload_off?'<span class=ok>confirmed '+new Date(s.autoreload_off.t*1000).toLocaleString('en-GB')+'</span>':'<span class=bad>not confirmed</span>';
 ar.checked=!!s.autoreload_off;auto.checked=s.auto;credit.value=s.credit_usd;cap.value=s.cap_usd;
 const rows=Object.entries(s.by_session||{});by.innerHTML=rows.length?'<b>Spend by session</b><table>'+rows.map(([k,v])=>'<tr><td>'+k+'</td><td>€'+(v/s.usd_per_eur).toFixed(2)+'</td><td>'+(s.sessions[k]||'auto')+'</td></tr>').join('')+'</table>':''}
function load(){fetch('/api/apibilling/status').then(r=>r.json()).then(paint)}
function set(b){fetch('/api/apibilling/settings',{method:'POST',headers:H,body:JSON.stringify(b)}).then(r=>r.json()).then(paint)}
function saveKey(){const v=key.value.trim();key.value='';fetch('/api/apibilling/key',{method:'POST',headers:H,body:JSON.stringify({key:v})}).then(r=>r.json()).then(paint)}
load();setInterval(load,15000)
</script></body></html>"""

ROUTES = {
    "/api/apibilling/status": lambda q: status(),
    "/api/apibilling/page": _route_page,
    "/api/apibilling/key": _route_key,
    "/api/apibilling/settings": _route_settings,
    "/api/apibilling/session": _route_session,
    "/api/apibilling/sweep": _route_sweep,
}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="apibilling.py", description="Claude panes and workers on the owner's prepaid API credits.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p = sub.add_parser("session", help="billing for one pane: api, sub or auto")
    p.add_argument("key")
    p.add_argument("mode", choices=("api", "sub", "auto"))
    sub.add_parser("stop", help="kill switch: no api spawn until the owner re-enables it on the page")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        s = status()
        s.pop("console", None)
        print(json.dumps(s, indent=1))
    elif a.cmd == "session":
        server = os.environ.get("WB_SERVER")
        if server:                       # through the server, so a live session restarts on the new billing
            import urllib.request
            req = urllib.request.Request(server.rstrip("/") + "/api/apibilling/session", method="POST",
                                         data=json.dumps({"key": a.key, "mode": a.mode}).encode(),
                                         headers={"Content-Type": "application/json", "X-Workbench": "1"})
            with urllib.request.urlopen(req, timeout=10) as r:
                print(r.read().decode())
        else:
            print(json.dumps({"ok": True, "key": a.key, "mode": set_session(a.key, a.mode)}))
    elif a.cmd == "stop":
        set_settings({"stop": True}, ui=False)
        print("api mode stopped")
    sys.exit(0)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    main()
