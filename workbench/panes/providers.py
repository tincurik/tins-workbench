"""Unified ProviderAdapter contract & registry for all Workbench agent providers.
Every non-adapter module in `workbench/` routes through `get_adapter(provider)` and `adapter.caps`.
"""
from dataclasses import dataclass
import importlib, json, os, re, shutil, subprocess, sys, threading, time
from pathlib import Path
from panes._live import keep

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
def _mod(name): return importlib.import_module("panes." + name)
def _opt(args, *flags):
    for i, a in enumerate(args):
        for fl in flags:
            if a == fl and i + 1 < len(args): return args[i + 1]
            if a.startswith(fl + "="): return a.split("=", 1)[1]
    return ""
def _codex_c(args, key):
    for i, a in enumerate(args):
        v = args[i + 1] if a in ("-c", "--config") and i + 1 < len(args) else ""
        if v.startswith(key + "="): return v.split("=", 1)[1].strip("'\"")
    return ""
def _jlines(text): return (json.loads(line) for line in text.splitlines() if line.strip())
def _reserve_hit(provider, pct, res, cap, now, **extra):
    return {"provider": provider, "pct": float(pct), "reset": float(res), "cap": cap, **extra} if pct is not None and float(pct) >= cap and res and res > now else None


def _fmt_reset_in(resets_at, now):
    if not resets_at:
        return ""
    h = max(0.0, (float(resets_at) - float(now)) / 3600.0)
    if h >= 24:
        return f"{h / 24:.1f}d"
    if h >= 1:
        return f"{h:.1f}h"
    return f"{max(1, round(h * 60))}m"


def _fmt_burn(rate):
    if rate is None:
        return ""
    r = float(rate)
    if r <= 0:
        return "0%/h"
    return f"{r:.1f}%/h" if r < 10 else f"{r:.0f}%/h"


_TIMEOUT_RE = re.compile(r"timeout|timed out|cascade|disconnected|hung|zombie|401|403|429|503|unreach|overloaded", re.I)
_PING_CACHE = {}
_PLAN_LOCK = threading.Lock()
PROVIDERS_CFG = Path.home() / ".workbench" / "providers.json"
_PLAN_OVR_CACHE = {"sig": None, "data": {}}


def _f(v, d=0.0):
    try:
        return d if isinstance(v, bool) or v is None else float(v)
    except (TypeError, ValueError):
        return d


def _safe_mtime(p):
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _sessions_items():
    mod = sys.modules.get("panes.agent")
    if mod is None:
        return []
    lock = getattr(mod, "_SLOCK", None)
    if lock is not None:
        with lock:
            return list((getattr(mod, "_SESSIONS", None) or {}).items())
    return list((getattr(mod, "_SESSIONS", None) or {}).items())


def _health_row(provider, label, status, plan, now, *, pct_used=None, pct_5h=None, pct_wk=None,
                res_at=None, res_5h_at=None, res_wk_at=None, burn_rate="", err="",
                live_panes=0, stuck=None, last_ping=None, active=None):
    rnd = lambda x: round(float(x), 1) if x is not None else None
    return {
        "provider": provider, "label": label, "status": status, "plan": plan,
        "pct_used": rnd(pct_used), "pct_5h": rnd(pct_5h), "pct_week": rnd(pct_wk),
        "reset_in": _fmt_reset_in(res_at, now), "reset_at": res_at,
        "reset_5h": _fmt_reset_in(res_5h_at, now), "reset_5h_at": res_5h_at,
        "reset_week": _fmt_reset_in(res_wk_at, now), "reset_week_at": res_wk_at,
        "burn_rate": burn_rate, "last_error": err if status != "healthy" else "",
        "active": (status in ("healthy", "stale", "timeout") or live_panes > 0) if active is None else bool(active),
        "live_panes": live_panes, "stuck_sessions": stuck if stuck is not None else [], "last_ping": last_ping,
    }


def _plan_override(provider):
    """Read optional user-corrected plan label (e.g. 'Claude Pro' when CLI creds cache stale 'max_20x')."""
    try:
        st = PROVIDERS_CFG.stat()
        sig = (str(PROVIDERS_CFG), st.st_mtime_ns, st.st_size)
    except OSError:
        return ""
    with _PLAN_LOCK:
        if _PLAN_OVR_CACHE["sig"] != sig:
            try:
                raw = json.loads(PROVIDERS_CFG.read_text(encoding="utf-8"))
                _PLAN_OVR_CACHE.update(sig=sig, data=(raw.get("plan_overrides") or {}) if isinstance(raw, dict) else {})
            except (OSError, ValueError):
                _PLAN_OVR_CACHE.update(sig=sig, data={})
        return str(_PLAN_OVR_CACHE["data"].get(provider) or "").strip()


def _stuck_sessions_for(provider, now):
    """Return hung/timed-out/errored sessions belonging to `provider` without blocking."""
    items = _sessions_items()
    if not items:
        return []
    retry_map = {}
    try:
        ar = _mod("apiretry")
        retry_map = ar._load() if hasattr(ar, "_load") else {}
    except Exception:
        retry_map = {}
    out = []
    for k, s in items:
        if getattr(s, "provider", "anthropic") != provider or getattr(s, "ghost", False):
            continue
        busy = bool(getattr(s, "busy", False) or getattr(s, "in_flight", False))
        started = _f(getattr(s, "started_turn", 0))
        evs = list(getattr(s, "events", None) or ())
        last_ev = evs[-1] if evs and isinstance(evs[-1], dict) else {}
        last_t = _f(last_ev.get("t")) or started
        last_txt = str(last_ev.get("text") or last_ev.get("summary") or "")
        death = getattr(s, "death", None)
        ar_row = retry_map.get(k)
        reason = ""
        if isinstance(ar_row, dict):
            reason = str(ar_row.get("label") or ar_row.get("error") or "retrying after API error")[:120]
        elif busy and started and (now - started) > 300 and (now - last_t) > 180:
            reason = f"silent for {int((now - last_t) // 60)}m during turn"
        elif last_ev.get("kind") in ("error", "death") and _TIMEOUT_RE.search(last_txt):
            reason = last_txt[:120]
        elif death and not busy:
            reason = f"process died (exit {death.get('code', '?')})" if isinstance(death, dict) else "process died"
        if reason:
            out.append({
                "key": k,
                "name": str(getattr(s, "name", "") or getattr(s, "title", "") or k)[:60],
                "project": str(getattr(s, "pid", "") or "workspace"),
                "state": "timeout" if "timeout" in reason.lower() or "silent" in reason.lower() else "error",
                "elapsed_s": int(max(0, now - (started or last_t))) if (started or last_t) else 0,
                "error": reason,
                "url": f"/#{getattr(s, 'pid', None) or 'workspace'}/agent?ch={k}",
            })
    return out


def _live_pane_count(provider):
    return sum(1 for _, s in _sessions_items()
               if getattr(s, "provider", "anthropic") == provider and not getattr(s, "ghost", False)
               and not getattr(s, "retired", False))


def _clear_apiretry_for(provider):
    """Clear stale apiretry backoff entries for sessions of `provider`. Returns count cleared."""
    cleared = 0
    try:
        ar = _mod("apiretry")
        mod = sys.modules.get("panes.agent")
        sessions = getattr(mod, "_SESSIONS", {}) if mod else {}
        with ar._L:
            data = ar._load()
            drop = [k for k in list(data) if getattr(sessions.get(k), "provider", provider) == provider]
            for k in drop:
                data.pop(k, None)
                cleared += 1
            if cleared:
                ar._save(data)
    except Exception:
        pass
    return cleared

_CAP_GROUPS = {
    "has_cli": ("supports_delegation", "supports_deliver_now", "supports_discuss_seat", "supports_provider_health"),
    "local_http": ("supports_bench_cwd", "supports_local_memqueue_gate"),
    "supports_reader_visual": ("supports_raw_transcript_scan",),
    "supports_keeper": ("supports_guest", "supports_default_autocompact", "supports_routing_log"),
    "supports_context_window": ("uses_native_autocompact_metric",),
    "supports_precold_warm": ("supports_idle_exit", "requires_tool_name_for_phase", "supports_provisional_id",
                              "supports_account_scoped_models", "supports_effort_per_model_check", "supports_implicit_cache_ttl",
                              "archives_meta_sidecar"),
    "uses_native_snapshot": ("uses_effort_from_model", "supports_tok_rate", "supports_full_sid_filename"),
    "supports_credits_carry": ("supports_artifacts", "supports_laptop_host", "supports_cloud_route", "supports_surface_trim",
                               "supports_tool_set", "supports_ai_title", "supports_replay_page", "supports_claude_cost",
                               "supports_native_turn_cap", "supports_meter_reset", "supports_prelimit", "supports_precold_claude",
                               "supports_cli_session_registry", "supports_speed_tail", "supports_direct_ensure", "supports_older_tag",
                               "supports_catalogue_modes", "supports_strict_private_scan", "supports_harness_switch_msg",
                               "supports_model_allowlist_caps", "supports_thinking_toggle"),
}
_CAP_ALIASES = {alias: target for target, names in _CAP_GROUPS.items() for alias in names}


@dataclass(frozen=True)
class ProviderCaps:
    supports_images: bool = True; supports_priority: bool = False; has_cli: bool = True
    supports_credits_carry: bool = False; supports_laptop_route: bool = False; supports_thinking_deltas: bool = True; native_resume: bool = True
    local_http: bool = False; supports_memory_dir: bool = True; supports_reader_visual: bool = False
    supports_keeper: bool = False; supports_context_window: bool = False; supports_precold_warm: bool = False
    supports_rate_limit_hold: bool = False; supports_stop_grace: bool = True; uses_native_snapshot: bool = True
    uses_workbench_transcript_export: bool = False; permission_msg_limit: int = 400; model_id_limit: int = 80
    @property
    def supports_ledger_note_hide(self): return not self.local_http
    def __getattr__(self, name):
        if name in _CAP_ALIASES: return getattr(self, _CAP_ALIASES[name])
        raise AttributeError(f"ProviderCaps has no attribute {name!r}")


class ProviderAdapter:
    """Uniform provider contract and safe fallback for unknown/future providers."""
    name, display_name, cli_label, transcript_speaker = "generic", "Agent", "agent", "Assistant"
    caps = ProviderCaps(has_cli=False, native_resume=False)
    default_models = {}
    _session_mod = _bridge_mod = _health_fn = _study_fn = _ghost_fn = None
    _supports_archive = _past_takes_auto = False
    _discuss_modes = ("bypassPermissions", "bypassPermissions")
    _policy_paths = ()

    def __init__(self, name=None):
        if name is not None:
            self.name = str(name)
            self.display_name = self.name.title() if self.name else "Agent"
            self.cli_label = self.name or "agent"

    def default_model(self, role="worker", fallback=""): return self.default_models.get(role) or self.default_models.get("default") or fallback
    @staticmethod
    def infer_provider_from_model(model): return infer_provider_from_model(model)
    def transcript_path(self, sid, cwd=None, home=None): return None
    def _history_dir(self): return None
    def owns_transcript(self, pid, sid):
        try: d = self._history_dir(); return bool(d and (d / f"{sid}.json").exists())
        except Exception: return False
    def wipe_ghost(self, sid="", cid=""):
        if sid and self._ghost_fn:
            g = _mod("ghost")
            for p in getattr(g, self._ghost_fn)(sid): g._rm(p)
    def native_policy_sources(self, home): return [Path(home) / p for p in self._policy_paths]
    def discuss_mode(self, work): return self._discuss_modes[1 if work else 0]
    def guest_cli(self, guest_claude, guest_agy): return guest_agy if self.caps.supports_precold_warm else guest_claude
    def cache_ttl_default(self, model, usage=None): return None
    def resolve_seat_model(self, model): return model
    def meter_reset(self): return None
    def window_reset(self): return None
    def model_retired_match(self, current, shown): return False
    def allow_unlisted_discuss_model(self, model): return False
    def finish_stop(self, session, req): session._finish("interrupted")
    def resume_after_stop(self, session): session._schedule()
    def session_class(self): return getattr(_mod(self._session_mod or "agent"), "Session")
    def cli_candidates(self): return [_mod(self._bridge_mod).find_cli()] if self._bridge_mod else []
    def usage_bar(self, frm=None, to=None, n=18): return {"provider": self.name, "bins": [0.0] * n, "rate": 0.0, "burn_5h": None}
    def resolve_worker_model_effort(self, args, routed, state, me): return args.model or state.get("model") or me.get("model"), args.effort
    def normalize_laptop_model(self, model): return model
    def cli_health(self, session=None):
        if self._health_fn:
            from panes._agent import clicheck as CC
            return getattr(CC, self._health_fn)()
        return {"cli": None, "cli_missing": True, "cli_why": f"Unknown provider {self.name!r}.", "cli_tried": [], "cli_updating": False}
    def model_catalogue(self):
        try: return _mod(self._bridge_mod).model_catalogue() if self._bridge_mod else []
        except Exception: return []
    def past_sessions(self, cwd, *, auto=False, stats=None):
        if not self._session_mod: return []
        try:
            fn = _mod(self._session_mod).past
            return list(fn(cwd, auto=auto, stats=stats) if self._past_takes_auto else fn(cwd))
        except Exception: return []
    def resume_session(self, key, pid, sid, fork=False):
        if not self._session_mod: return {"error": f"provider {self.name!r} does not support resume"}
        A = _mod("agent")
        s = A._swap(key, lambda old: _mod(self._session_mod).resume(key, pid, sid, fork))
        return {"ok": True, **A._catalogue(s), **s.snapshot()}
    def archive_session(self, cwd, sid):
        if not self._supports_archive or not self._session_mod: return False
        _mod(self._session_mod).archive(cwd, sid); return True
    def parse_cli_model_effort(self, args):
        args = list(args); once = "-p" in args or "--print" in args or "--prompt" in args
        return {"model": _opt(args, "--model", "-m")[:60], "effort": _opt(args, "--effort")[:12],
                "sid": _opt(args, "--session-id", "--resume", "-r")[:64], "once": once, "how": "-p" if once else ""}
    def handoff_args(self, sid, cwd=None, log=None):
        p = self.transcript_path(sid, cwd) if sid else None
        if p is None and log and Path(log).is_file(): p = Path(log)
        return {"session_file": p, "read_jsonl_gists": bool(self.caps.supports_replay_page and p and p.suffix == ".jsonl"), "display_name": self.display_name}
    def extract_result(self, event_or_stdout, *, seat=None, exit_code=0, session_evidence=None):
        if isinstance(event_or_stdout, dict):
            ev = event_or_stdout; text = ev.get("result") or ev.get("response") or ev.get("text") or ""
            if isinstance(text, dict): text = text.get("response") or text.get("text") or ""
            return {"text": str(text), "usage": ev.get("usage") or {}, "is_error": bool(ev.get("is_error") or ev.get("error")),
                    "session_id": ev.get("session_id") or ev.get("conversation_id") or ev.get("thread_id")}
        return {"result": "", "session_id": None, "models": set(), "usage": {}, "errors": [f"unsupported headless output for provider {self.name}"], "complete": False}
    def compact_spec(self, session):
        from panes._agent import compact as C
        return C._off("Auto-compact is not configured for this provider.")
    def headless_cmd(self, prompt, model, effort, *, cwd=None, turns=40, cli=None):
        raise RuntimeError(f"{self.name} provider has no headless command")
    def run_headless(self, prompt, model, effort, *, max_turns=60, writable=False,
                     run_id=None, tools="Bash", timeout=1800, include_thinking=False, extra_args=()):
        if not self._study_fn: raise RuntimeError(f"{self.name} provider cannot run headless study tasks")
        return getattr(_mod("study_model"), self._study_fn)(prompt, model, effort, **({"writable": True, "run_id": run_id, "timeout": timeout} if writable else {}))
    def revive_session(self, session):
        was = bool(session.proc and session.proc.poll() is None); session.ensure()
        return not was and bool(session.proc and session.proc.poll() is None)
    def deliver_now(self, session):
        if not self.caps.supports_deliver_now: return "unsupported"
        if not session.pending: return "nothing queued"
        if not session.in_flight: session._schedule(); return "sent"
        session._deliver_now = True; return session.interrupt()
    def handover_processes(self, table, sid, meta, codex_fn):
        return [p for p in table if sid and sid in (p.get("CommandLine") or "") and (p.get("Name") or "").lower() in ("cmd.exe", "claude.exe", "agy.exe")]
    def weekly_reserve_bucket(self, model=None): return self.name
    def weekly_reserve_status(self, cap, now, *, ms=None, model=None): return None
    def interrupt_session(self, session, wait=3.0): hasattr(session, "interrupt") and session.interrupt()
    def short_model_label(self, model=""):
        m = str(model or "").lower()
        for tok, lbl in (("neon", "Neon"), ("opus", "Opus"), ("sonnet", "Sonnet"), ("haiku", "Haiku"),
                         ("fable", "Fable"), ("luna", "Luna"), ("qwen", "Qwen"), ("local", "Local")):
            if tok in m:
                return lbl
        return self.display_name
    def health_snapshot(self, now=None):
        now = time.time() if now is None else float(now)
        return _health_row(self.name, self.display_name, "offline", "", now, active=False,
                           live_panes=_live_pane_count(self.name), stuck=_stuck_sessions_for(self.name, now),
                           last_ping=_PING_CACHE.get(self.name))
    def ping(self):
        res = {"ok": False, "provider": self.name, "status": "offline", "latency_ms": 0, "error": "unsupported", "at": time.time()}
        _PING_CACHE[self.name] = res
        return res
    def heal(self):
        cleared = _clear_apiretry_for(self.name)
        return {"ok": True, "provider": self.name, "cleared_backoffs": cleared, "actions": [f"cleared {cleared} retry backoff(s)"]}


class AnthropicAdapter(ProviderAdapter):
    name, display_name, cli_label, transcript_speaker = "anthropic", "Claude", "claude", "Claude"
    default_models = {"author": "opus", "cardcheck": "sonnet", "proof": "fable", "radar_ask": "opus", "default": "opus"}
    _policy_paths, _ghost_fn = (".claude/CLAUDE.md",), "_claude_files"
    caps = ProviderCaps(supports_priority=True, supports_credits_carry=True, supports_laptop_route=True, supports_reader_visual=True, supports_keeper=True, uses_native_snapshot=False)

    def transcript_path(self, sid, cwd=None, home=None):
        if not sid or not _SID_RE.fullmatch(str(sid)): return None
        projects = Path(home or Path.home()) / ".claude" / "projects"
        for d in {re.sub(r"[^A-Za-z0-9]", "-", str(c)) for c in (cwd, Path(__file__).resolve().parents[2], os.getcwd()) if c}:
            if (projects / d / f"{sid}.jsonl").is_file(): return projects / d / f"{sid}.jsonl"
        hits = list(projects.glob(f"*/{sid}.jsonl"))
        return max(hits, key=_safe_mtime) if hits else None
    def handoff_args(self, sid, cwd=None, log=None):
        f = _mod("agent").transcript_path(cwd, sid) if sid else None
        p = Path(f) if f else (Path(log) if log and Path(log).is_file() else None)
        return {"session_file": p, "read_jsonl_gists": bool(p and p.suffix == ".jsonl"), "display_name": self.display_name}
    def cli_candidates(self): return [shutil.which("claude"), str(Path.home() / "AppData/Roaming/npm/claude.cmd"), str(Path.home() / ".local/bin/claude")]
    def cli_health(self, session=None):
        from panes._agent import clicheck as CC
        return CC._guest(session) if session is not None and getattr(session, "guest", None) else CC._claude()
    def model_catalogue(self):
        A = _mod("agent"); from panes._agent import localclaude
        return A._models_out(A._CAPS.get("models")) or localclaude.with_row([{"value": m, "displayName": m} for m in A.MODELS if m != "default"])
    def past_sessions(self, cwd, *, auto=False, stats=None): return list(_mod("agent")._past(cwd, limit=150 if auto else 40, auto=auto, stats=stats))
    def compact_spec(self, session):
        from panes._agent import compact as C, localclaude
        if localclaude.is_local(session.model): return C._local_range(C.local_base(), "CLAUDE_CODE_AUTO_COMPACT_WINDOW, on the process's next start")
        win = session.window() or 200_000
        d = C.default_for(session.model, self.name, session=session)
        return C._range(C.MIN_CLOUD, win, min(d, win) if d else None, "claude --autocompact, on the process's next start")
    def meter_reset(self): from panes._agent import routes; return routes._full_meter()
    def window_reset(self): from panes._agent import routes; return routes._provider_window_reset("anthropic")
    def resolve_worker_model_effort(self, args, routed, state, me): return routed["model"], routed["effort"] or state.get("effort")
    def revive_session(self, session): return bool(session.ensure())
    def headless_cmd(self, prompt, model, effort, *, cwd=None, turns=40, cli=None):
        argv = [cli or _mod("agent").find_cli(), "-p", "--model", model, "--effort", effort, "--max-turns", str(turns),
                "--permission-mode", "bypassPermissions", "--output-format", "json"] + _mod("roles").cli_args("worker")
        return {"argv": argv, "stdin": prompt.encode("utf-8"), "shell": False, "native_turn_cap": True}
    def extract_result(self, event_or_stdout, *, seat=None, exit_code=0, session_evidence=None):
        if isinstance(event_or_stdout, dict): return super().extract_result(event_or_stdout)
        obj = json.loads(event_or_stdout); mu = obj.get("modelUsage") or {}
        if not isinstance(mu, dict): raise ValueError("modelUsage is not an object")
        complete = obj.get("subtype") == "success" and not obj.get("is_error")
        return {"result": obj.get("result") or "", "session_id": obj.get("session_id"), "usage": obj.get("usage") or {},
                "modelUsage": mu, "models": set(mu) | ({obj["model"]} if obj.get("model") else set()),
                "num_turns": obj.get("num_turns"), "cost_usd": obj.get("total_cost_usd"), "complete": complete,
                "errors": [] if complete else [str(obj.get("subtype") or "missing success result")], "check_model_usage": True}
    def run_headless(self, prompt, model, effort, *, max_turns=60, writable=False,
                     run_id=None, tools="Bash", timeout=1800, include_thinking=False, extra_args=()):
        import core
        progress = None
        if run_id:
            try: from dashboard import progress as progress; progress.report(run_id, "author: unit rewrite", 0, 1, "claude -p running", False, "Rewrite one course unit grounded in the books, obeying RULES.md")
            except Exception: progress = None
        try: claude_bin = _mod("agent").find_cli() or "claude"
        except Exception: claude_bin = "claude"
        cmd = [claude_bin, "-p", "--model", model, "--effort", effort, "--output-format", "json", "--tools", tools,
               "--max-turns", str(max_turns), "--no-session-persistence"] + (list(extra_args) if extra_args else _mod("roles").cli_args("headless"))
        t0 = time.time()
        r = subprocess.run(cmd, input=prompt.encode("utf-8"), capture_output=True, timeout=timeout,
                           shell=(os.name == "nt" and claude_bin.lower().endswith((".cmd", ".bat", ".ps1"))), cwd=str(core.WS), creationflags=NO_WINDOW)
        out = r.stdout.decode("utf-8", "replace")
        try:
            d = json.loads(out)
            if not isinstance(d, dict):
                raise ValueError("not a JSON object")
        except ValueError:
            if progress: progress.report(run_id, "author: unit rewrite", 1, 1, "no JSON back", True)
            raise SystemExit(f"claude did not return JSON (exit {r.returncode}):\n{out[:2000]}\n{r.stderr.decode('utf-8', 'replace')[:2000]}")
        u, cc = d.get("usage") or {}, (d.get("usage") or {}).get("cache_creation") or {}
        meter = {"model": model, "effort": effort, "turns": d.get("num_turns"), "fresh_in": u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0),
                 "cache_1h": cc.get("ephemeral_1h_input_tokens"), "cache_5m": cc.get("ephemeral_5m_input_tokens"),
                 "cache_read": u.get("cache_read_input_tokens", 0), "out": u.get("output_tokens", 0),
                 "list_usd": round(d.get("total_cost_usd") or 0, 3), "seconds": int(time.time() - t0),
                 "error": r.returncode != 0 or d.get("is_error") or d.get("subtype") not in (None, "success")}
        if include_thinking: meter["thinking"] = (u.get("output_tokens_details") or {}).get("thinking_tokens", 0)
        if progress: progress.report(run_id, "author: unit rewrite", 1, 1, f"{meter['turns']} turns, {meter['seconds']} s", True)
        return d.get("result") or "", meter
    def usage_bar(self, frm=None, to=None, n=18):
        hb, to = _mod("headbar"), to or time.time()
        bins = hb.burn_bins(frm if frm is not None else to - n * hb.BIN, to, n=n)
        return {"provider": "anthropic", "bins": bins, "rate": sum(bins[-hb.BURN_NOW_BINS:]) / hb.BURN_NOW_BINS, "burn_5h": None}
    def finish_stop(self, session, req):
        session._result(req.get("result") or {"subtype": "interrupted", "duration_ms": int((time.time() - (session.started_turn or time.time())) * 1000)})
        session._resume_after_stop()
    def resume_after_stop(self, session):
        try: session.ensure(); session._drain()
        except Exception as exc: session._put({"kind": "error", "text": f"Follow-up remains queued: {exc}"})
    def deliver_now(self, session):
        if not session.pending: return "nothing queued"
        if not session.in_flight: session.ensure(); session._drain(); return "sent"
        session._deliver_now = True; return session._request_stop(lambda: session.control("interrupt", wait=12))
    def weekly_reserve_status(self, cap, now, *, ms=None, model=None):
        from panes._agent import prelimit
        for m in (ms if ms is not None else prelimit.meters(now)) or []:
            if m.get("name") == "week": return _reserve_hit("anthropic", m.get("pct"), m.get("reset"), cap, now)
        return None
    def interrupt_session(self, session, wait=3.0):
        session.control("interrupt", wait=wait) if hasattr(session, "control") else super().interrupt_session(session, wait)
    def health_snapshot(self, now=None):
        now = time.time() if now is None else float(now)
        stuck = _stuck_sessions_for("anthropic", now)
        live_panes = _live_pane_count("anthropic")
        lim, burn_s, err, plan = {}, "", "", ""
        try:
            Q = _mod("quota")
            lim = Q._http_limits(False) or {}
            plan_raw = str(lim.get("plan") or "")
            tier_raw = str(lim.get("tier") or "")
            ovr = _plan_override("anthropic")
            plan = ovr or ("Claude Pro" if "pro" in (plan_raw + " " + tier_raw).lower() else ("Max 20x" if "20x" in tier_raw.lower() else (plan_raw.title() if plan_raw else "Claude")))
            if lim.get("error"):
                err = str(lim.get("error"))[:140]
            elif isinstance(lim.get("stale"), str):
                err = str(lim.get("stale"))[:140]
            wk, ss = lim.get("week") or {}, lim.get("session") or {}
            pct_5h = ss.get("pct")
            pct_wk = wk.get("pct")
            pct_used = pct_wk if pct_wk is not None else pct_5h
            res_5h_at = ss.get("resets_at")
            res_wk_at = wk.get("resets_at")
            res_at = (res_wk_at if pct_wk is not None else res_5h_at)
            try:
                bar = self.usage_bar(to=now)
                if bar and bar.get("rate") is not None:
                    burn_s = _fmt_burn(bar["rate"])
            except Exception:
                pass
        except Exception as e:
            pct_used = pct_5h = pct_wk = res_at = res_5h_at = res_wk_at = None
            err = str(e)[:120]
        if not err and stuck:
            err = stuck[0]["error"]
        lp = _PING_CACHE.get("anthropic")
        if err and any(t in err.lower() for t in ("401", "expired", "not signed", "login", "auth")):
            status = "auth_needed"
        elif stuck and any(x["state"] == "timeout" for x in stuck):
            status = "timeout"
        elif lim.get("error") and pct_used is None:
            status = "offline" if not (lp and lp.get("ok")) else "stale"
        elif lim.get("stale") or lim.get("pending") or err:
            status = "stale"
        elif pct_used is not None or (lp and lp.get("ok")):
            status = "healthy"
        else:
            status = "offline"
        return _health_row("anthropic", plan or "Claude", status, plan, now, pct_used=pct_used, pct_5h=pct_5h, pct_wk=pct_wk,
                           res_at=res_at, res_5h_at=res_5h_at, res_wk_at=res_wk_at, burn_rate=burn_s, err=err,
                           live_panes=live_panes, stuck=stuck, last_ping=lp)
    def ping(self):
        t0 = time.perf_counter()
        Q = _mod("quota")
        auth = Q._run_auth_status()
        ms = round((time.perf_counter() - t0) * 1000)
        ok = bool(auth.get("ok"))
        if ok:
            Q._refresh_limits(force=True)
        res = {"ok": ok, "provider": "anthropic", "status": "healthy" if ok else "auth_needed",
               "plan": _plan_override("anthropic") or auth.get("plan") or "", "email": auth.get("email") or "",
               "error": "" if ok else str(auth.get("error") or "not signed in")[:140],
               "latency_ms": ms, "at": time.time()}
        _PING_CACHE["anthropic"] = res
        return res
    def heal(self):
        actions = []
        cleared = _clear_apiretry_for("anthropic")
        if cleared:
            actions.append(f"cleared {cleared} retry backoff(s)")
        Q = _mod("quota")
        Q.reset_plan_cache()
        actions.append("cleared stale plan & meter cache")
        Q._refresh_limits(force=True)
        actions.append("triggered fresh usage refresh")
        return {"ok": True, "provider": "anthropic", "cleared_backoffs": cleared, "actions": actions}


class GoogleAdapter(ProviderAdapter):
    name, display_name, cli_label, transcript_speaker = "google", "Gemini", "antigravity", "Gemini"
    default_models = {"author": "gemini-4-neon", "cardcheck": "gemini-4-neon", "proof": "gemini-4-neon",
                      "radar_ask": "google:gemini-4-neon", "default": "google:gemini-4-neon"}
    _session_mod, _bridge_mod, _health_fn, _study_fn, _past_takes_auto = "gemini_session", "gemini_bridge", "_agy", "run_google", True
    _discuss_modes, _policy_paths = ("plan", "bypassPermissions"), (".gemini/GEMINI.md", ".gemini/AGENTS.md")
    caps = ProviderCaps(supports_laptop_route=True, supports_keeper=True, supports_precold_warm=True, supports_rate_limit_hold=True,
                        supports_stop_grace=False, uses_workbench_transcript_export=True)

    def resolve_worker_model_effort(self, args, routed, state, me):
        m = args.model or state.get("model") or me.get("model") or self.default_models["default"]
        return (m if str(m).startswith("google:") else f"google:{m}"), args.effort

    def transcript_path(self, sid, cwd=None, home=None):
        if not sid or not _SID_RE.fullmatch(str(sid)): return None
        logs = Path(home or Path.home()) / ".gemini" / "antigravity-cli" / "brain" / sid / ".system_generated" / "logs"
        return next((logs / n for n in ("transcript_full.jsonl", "transcript.jsonl") if (logs / n).is_file()), None)
    def owns_transcript(self, pid, sid):
        try:
            G = _mod("gemini_session")
            return bool(G.pane_of(sid) or G.archived_of(sid) or G.cid_in_profile(sid))
        except Exception:
            return False
    def resume_session(self, key, pid, sid, fork=False):
        A, G = _mod("agent"), _mod("gemini_session")
        if fork: return {"error": "Antigravity cannot fork a conversation; open it instead"}
        src = G.pane_of(sid)
        if src == key: s = A._get(pid, key); return {"ok": True, **A._catalogue(s), **s.snapshot()}
        if src:
            o = A._SESSIONS.get(src)
            try: m = json.loads((A.STATE_DIR / f"{src}.meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError): m = {}
            name = (getattr(o, "name", "") or getattr(o, "title", "") or m.get("name") or m.get("title") or "untitled")[:60]
            return {"ok": True, "open_in": src, "project": getattr(o, "pid", None) or m.get("project") or pid, "name": name}
        if not (G.archived_of(sid) or G.cid_in_profile(sid) or self.transcript_path(sid)):
            return {"error": "no Workbench pane holds this Gemini conversation any more"}
        s = A._swap(key, lambda old: G.resume(key, pid, sid, old=old))
        return {"ok": True, **A._catalogue(s), **s.snapshot()}
    def wipe_ghost(self, sid="", cid=""):
        if cid or sid: _mod("ghost")._agy_wipe(str(cid or sid))
    def compact_spec(self, session):
        from panes._agent import compact as C
        win = _mod("gemini_bridge").model_window(session.model)
        d = C.default_for(session.model, self.name, session=session)
        return C._range(C.MIN_CLOUD, win, min(d, win) if d else None, "the Workbench sends agy /compact after a turn that ends past it")
    def cache_ttl_default(self, model, usage=None): return _mod("agentstream")._agy_default_ttl(model)
    def allow_unlisted_discuss_model(self, model): return bool(_mod("agent")._model_allowed("google", model) and "@" not in model)
    def headless_cmd(self, prompt, model, effort, *, cwd=None, turns=40, cli=None):
        argv = [cli or _mod("gemini_bridge").find_cli(), "--print=", "--input-format", "stream-json",
                "--output-format", "stream-json", "--model", model, "--effort", effort, "--mode", "accept-edits"]
        return {"argv": argv, "stdin": (json.dumps({"event": "user", "message": {"content": prompt}}) + "\n").encode("utf-8"), "shell": False, "native_turn_cap": False}
    def extract_result(self, event_or_stdout, *, seat=None, exit_code=0, session_evidence=None):
        if isinstance(event_or_stdout, dict): return super().extract_result(event_or_stdout)
        models, messages, usage, errors, sid, complete = set(), [], {}, [], None, False
        for obj in _jlines(event_or_stdout):
            if obj.get("event") == "init":
                info = obj.get("init") or {}; sid = obj.get("conversation_id")
                if info.get("model"): models.add(info["model"])
            elif obj.get("event") == "result":
                info = obj.get("result") or {}; complete = info.get("status") == "SUCCESS"
                messages, sid, usage = [info.get("response") or ""], info.get("conversation_id") or sid, info.get("usage") or {}
                if not complete: errors.append(str(info.get("error") or "turn failed"))
        return {"result": "\n\n".join(messages), "session_id": sid, "usage": usage, "models": models, "complete": complete, "errors": errors}
    def usage_bar(self, frm=None, to=None, n=18):
        hb, to = _mod("headbar"), to or time.time(); frm = frm if frm is not None else to - n * hb.BIN
        bins = hb.gemini_burn_bins(frm, to, n=n, bucket="weekly")
        bin_rate = sum(bins[-hb.BURN_NOW_BINS:]) / hb.BURN_NOW_BINS
        meter_wk = hb.gemini_recent_meter_rate(to=to, bucket="weekly")
        burn_5h = hb.gemini_recent_meter_rate(to=to, bucket="5h")
        rate = meter_wk if meter_wk is not None else bin_rate
        return {"provider": "google", "bins": bins, "rate": rate, "burn_5h": burn_5h}
    def resolve_worker_model_effort(self, args, routed, state, me):
        return (args.model or routed.get("gemini_model") or state.get("model") or me.get("model") or "google:gemini-4-neon",
                args.effort or routed.get("gemini_effort") or state.get("effort") or "high")
    def normalize_laptop_model(self, model):
        m = str(model or "").strip()
        return m if not m or m.startswith("google:") else "google:" + (m.split(":", 1)[1] if ":" in m else m)
    def finish_stop(self, session, req):
        if req.get("result"): session._usage(req["result"].get("usage"))
        session._acp_sid = session._acp_model = session._acp_mode = ""
        session._active_argv = session._prompt_rid = None
        session._finish("interrupted")
    def model_retired_match(self, current, shown):
        try: slug, acct = _mod("gemini_bridge").parse_model(current); return acct is None and any(m.get("model") == slug for m in shown)
        except Exception: return False
    def _is_third_party_model(self, model): return any(t in str(model or "").lower() for t in ("claude", "opus", "sonnet", "haiku", "gpt"))
    def weekly_reserve_bucket(self, model=None): return "google-3p" if self._is_third_party_model(model) else "google"
    def weekly_reserve_status(self, cap, now, *, ms=None, model=None):
        GU = _mod("gemini_usage")
        if self._is_third_party_model(model):
            q = GU.quota() or {}
            for g in (q.get("groups") or []) if q.get("ok") else ():
                if str(g.get("name") or "").lower().startswith("claude") or "gpt" in str(g.get("name") or "").lower():
                    for b in g.get("buckets") or []:
                        if b.get("window") == "weekly": return _reserve_hit("google", b.get("used_pct"), b.get("resets_at"), cap, now, bucket="claude")
            return None
        b = GU.bar(now=now) or {}; wk = b.get("week") or {}
        return _reserve_hit("google", wk.get("used_pct"), wk.get("resets_at"), cap, now) if b.get("ok") and not wk.get("rolled") else None
    def health_snapshot(self, now=None):
        now = time.time() if now is None else float(now)
        stuck = _stuck_sessions_for("google", now)
        live_panes = _live_pane_count("google")
        pct_5h = pct_wk = pct_used = res_at = res_5h_at = res_wk_at = None
        burn_s = err = ""
        stale = False
        tok_ok = (Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").exists()
        try:
            GU = _mod("gemini_usage")
            b = GU.bar(now=now) or {}
            five, wk = b.get("five") or {}, b.get("week") or {}
            if not five.get("rolled") and five.get("used_pct") is not None:
                pct_5h = float(five["used_pct"])
            if not wk.get("rolled") and wk.get("used_pct") is not None:
                pct_wk = float(wk["used_pct"])
            pct_used = pct_5h if pct_5h is not None else pct_wk
            res_5h_at = five.get("resets_at") if not five.get("rolled") else None
            res_wk_at = wk.get("resets_at") if not wk.get("rolled") else None
            res_at = (res_5h_at if pct_5h is not None else res_wk_at)
            stale = bool(b.get("stale"))
            if b.get("error"):
                err = str(b["error"])[:140]
            try:
                ub = self.usage_bar(to=now)
                if ub and ub.get("rate") is not None:
                    burn_s = _fmt_burn(ub["rate"])
            except Exception:
                pass
        except Exception as e:
            err = str(e)[:120]
        if not err and stuck:
            err = stuck[0]["error"]
        lp = _PING_CACHE.get("google")
        if not tok_ok and pct_used is None:
            status = "auth_needed"
            err = err or "agy OAuth token missing"
        elif stuck and any(x["state"] == "timeout" for x in stuck):
            status = "timeout"
        elif err and any(t in err.lower() for t in ("timeout", "timed out", "cascade")):
            status = "timeout"
        elif stale or err:
            status = "stale"
        elif pct_used is not None or (lp and lp.get("ok")) or tok_ok:
            status = "healthy"
        else:
            status = "offline"
        return _health_row("google", "Gemini / agy", status, "Antigravity", now, pct_used=pct_used, pct_5h=pct_5h, pct_wk=pct_wk,
                           res_at=res_at, res_5h_at=res_5h_at, res_wk_at=res_wk_at, burn_rate=burn_s, err=err,
                           live_panes=live_panes, stuck=stuck, last_ping=lp)
    def ping(self):
        t0 = time.perf_counter()
        GU = _mod("gemini_usage")
        groups, err = GU._fetch_quota()
        ms = round((time.perf_counter() - t0) * 1000)
        ok = bool(groups) and not err
        if ok:
            now = time.time()
            GU._Q.update(data={"t": now, "groups": groups, "acct": GU._ACCT.get("last")},
                         tried=now, error=None, fails=0, next=0.0, loaded=True)
            try:
                import atomic
                GU.QUOTA.parent.mkdir(parents=True, exist_ok=True)
                atomic.write_text(GU.QUOTA, json.dumps(GU._Q["data"]))
            except Exception:
                pass
        status = "healthy" if ok else ("timeout" if "timeout" in str(err or "").lower() else "auth_needed" if "sign" in str(err or "").lower() else "stale")
        res = {"ok": ok, "provider": "google", "status": status, "error": "" if ok else str(err or "ping failed")[:140],
               "latency_ms": ms, "at": time.time()}
        _PING_CACHE["google"] = res
        return res
    def _reap_zombie_agy(self, now):
        """Safely terminate hung/zombie `agy` child processes without touching healthy active sessions."""
        killed = 0
        try:
            import psutil
        except ImportError:
            return 0
        mod = sys.modules.get("panes.agent")
        active_pids = set()
        if mod is not None:
            for s in list((getattr(mod, "_SESSIONS", None) or {}).values()):
                if getattr(s, "provider", "") != "google":
                    continue
                proc = getattr(s, "proc", None)
                for attr in ("pid", "cli_pid"):
                    pid = getattr(proc, attr, None) if proc is not None else None
                    if pid:
                        active_pids.add(int(pid))
        my_pid = os.getpid()
        for proc in psutil.process_iter(["pid", "ppid", "name", "cmdline", "status", "create_time"]):
            try:
                pid = proc.info["pid"]
                ppid = proc.info.get("ppid")
                if pid == my_pid or pid in active_pids or (ppid and int(ppid) in active_pids):
                    continue
                name = str(proc.info.get("name") or "").lower()
                cmd = " ".join(proc.info.get("cmdline") or [])
                if not (name in ("agy", "agy.exe") or "/agy " in cmd or cmd.startswith("agy ")):
                    continue
                age = now - float(proc.info.get("create_time") or now)
                is_zombie = proc.info.get("status") == psutil.STATUS_ZOMBIE
                is_hung_usage = ("/usage" in cmd and age > 60)
                is_hung_print = ("--print" in cmd and age > 600)
                is_hung_acp = (" acp" in cmd and "--stdio" in cmd and age > 600)
                if is_zombie or is_hung_usage or is_hung_print or is_hung_acp:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except psutil.TimeoutExpired:
                        proc.kill()
                    killed += 1
            except Exception:
                continue
        return killed
    def heal(self):
        now = time.time()
        actions = []
        killed = self._reap_zombie_agy(now)
        if killed:
            actions.append(f"reaped {killed} hung agy process(es)")
        cleared = _clear_apiretry_for("google")
        if cleared:
            actions.append(f"cleared {cleared} retry backoff(s)")
        GU = _mod("gemini_usage")
        GU._Q.update(error=None, fails=0, next=0.0, tried=0.0)
        actions.append("cleared agy quota backoff")
        tok_path = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        try:
            auth_ok = tok_path.is_file() and tok_path.stat().st_size > 0
        except OSError:
            auth_ok = False
        actions.append("auth token readable" if auth_ok else "auth token missing")
        try:
            GU.quota(force=True, wait=False)
            actions.append("triggered background /usage refresh")
        except Exception:
            pass
        return {"ok": True, "provider": "google", "killed_zombies": killed, "cleared_backoffs": cleared,
                "auth_ok": auth_ok, "actions": actions}


class OpenAIAdapter(ProviderAdapter):
    name, display_name, cli_label, transcript_speaker = "openai", "Codex", "codex", "Codex"
    default_models = {"author": "gpt-6-luna", "cardcheck": "gpt-6-luna", "proof": "gpt-6-luna",
                      "radar_ask": "openai:gpt-6-luna", "default": "gpt-6-luna"}
    _session_mod, _bridge_mod, _health_fn, _study_fn, _ghost_fn, _supports_archive = "openai_session", "openai_bridge", "_codex", "run", "_codex_files", True
    _discuss_modes = ("plan", "dontAsk")
    caps = ProviderCaps(supports_reader_visual=True, supports_context_window=True, supports_rate_limit_hold=True, permission_msg_limit=32000)

    def _history_dir(self): return _mod("openai_session").HISTORY
    def transcript_path(self, sid, cwd=None, home=None):
        if not sid or not _SID_RE.fullmatch(str(sid)): return None
        codex = Path(os.environ.get("CODEX_HOME") or Path(home or Path.home()) / ".codex")
        for base in ("sessions", "archived_sessions"):
            hits = sorted((codex / base).glob(f"*/*/*/rollout-*{sid}.jsonl")) or sorted((codex / base).glob(f"rollout-*{sid}.jsonl"))
            if hits: return hits[-1]
        return None
    def handoff_args(self, sid, cwd=None, log=None):
        p = None
        if sid:
            try: f = self._history_dir() / f"{sid}.json"; p = f if f.is_file() else None
            except Exception: pass
        if p is None and log and Path(log).is_file(): p = Path(log)
        return {"session_file": p, "read_jsonl_gists": False, "display_name": self.display_name}
    def parse_cli_model_effort(self, args):
        args = list(args)
        model, effort, sid = _opt(args, "--model", "-m") or _codex_c(args, "model"), _opt(args, "--effort") or _codex_c(args, "model_reasoning_effort"), _opt(args, "--session-id", "--resume", "-r")
        words, sub = [a for a in args if not a.startswith("-")], next((a for a in args if a in ("exec", "e", "app-server", "proto", "mcp", "resume")), "")
        if sub in ("exec", "e") and "resume" in words[:3]:
            j = args.index("resume"); sid = sid or (args[j + 1] if j + 1 < len(args) and not args[j + 1].startswith("-") else "")
        return {"model": model[:60], "effort": effort[:12], "sid": sid[:64], "once": sub in ("exec", "e", "app-server", "proto"),
                "how": "app-server" if sub == "app-server" else ("exec" if sub in ("exec", "e") else sub)}
    def compact_spec(self, session):
        from panes._agent import compact as C
        lim = _mod("openai_session").context_limits(session.model)
        if not lim: return C._off("Codex has not told this model's context size yet; send a message first.")
        ceiling = int((session.context_config().get("model_context_window") or lim["default"]) * lim["percent"] / 100 * 0.9)
        return C._range(C.MIN_CLOUD, ceiling, ceiling, "model_auto_compact_token_limit, the next turn (restarts the process)")
    def native_policy_sources(self, home): return [Path(os.environ.get("CODEX_HOME") or Path(home) / ".codex") / "AGENTS.md"]
    def handover_processes(self, table, sid, meta, codex_fn): return codex_fn(table, set((meta or {}).get("pids") or []))
    def headless_cmd(self, prompt, model, effort, *, cwd=None, turns=40, cli=None):
        argv = (_mod("codexcli").argv(cwd, model=model, sandbox="workspace-write") if cli is None
                else [cli, "exec", "--json", "--skip-git-repo-check", "-C", cwd, "--model", model, "-s", "workspace-write", "-"])
        argv[-1:-1] = ["-c", "model_reasoning_effort=" + json.dumps(effort), "-c", 'approval_policy="never"']
        return {"argv": argv, "stdin": prompt.encode("utf-8"), "shell": False, "native_turn_cap": False}
    def extract_result(self, event_or_stdout, *, seat=None, exit_code=0, session_evidence=None):
        if isinstance(event_or_stdout, dict): return super().extract_result(event_or_stdout)
        models, messages, seen, usage, errors, sid, complete = set(), [], set(), {}, [], None, False
        for obj in _jlines(event_or_stdout):
            kind = obj.get("type")
            if kind == "thread.started": sid = obj.get("thread_id")
            elif kind == "item.completed" and (obj.get("item") or {}).get("type") == "agent_message":
                item = obj["item"]; ident = item.get("id")
                if ident is None or ident not in seen: messages.append(item.get("text") or "")
                seen.add(ident)
            elif kind == "turn.completed": complete, usage = True, obj.get("usage") or {}
            elif kind == "turn.failed": errors.append(str(obj.get("error") or "turn failed"))
            if obj.get("model"): models.add(obj["model"])
        return {"result": "\n\n".join(messages), "session_id": sid, "usage": usage, "models": models, "complete": complete, "errors": errors}
    def health_snapshot(self, now=None):
        now = time.time() if now is None else float(now)
        stuck = _stuck_sessions_for("openai", now)
        live_panes = _live_pane_count("openai")
        auth_ok = (Path.home() / ".codex" / "auth.json").exists()
        pct_used = pct_5h = pct_wk = res_at = res_5h_at = res_wk_at = None
        plan, err, stale = "Codex Go", "", False
        try:
            OB = _mod("openai_bridge")
            u = dict(OB._cached) if isinstance(OB._cached, dict) and OB._cached else {}
            if u.get("plan"):
                plan = f"Codex {str(u['plan']).title()}"
            wins = [w for w in (u.get("windows") or []) if isinstance(w, dict) and "spark" not in str(w.get("label") or "").lower()]
            for w in wins:
                if w.get("pct") is None:
                    continue
                lbl = str(w.get("label") or "").lower()
                if "session" in lbl and pct_5h is None:
                    pct_5h = _f(w["pct"])
                    res_5h_at = w.get("resets_at")
                    res_at = res_at or res_5h_at
                elif "week" in lbl and pct_wk is None:
                    pct_wk = _f(w["pct"])
                    res_wk_at = w.get("resets_at")
                    res_at = res_wk_at
            first_pct = _f(wins[0]["pct"]) if wins and wins[0].get("pct") is not None else None
            pct_used = pct_wk if pct_wk is not None else (pct_5h if pct_5h is not None else first_pct)
            if wins and res_at is None:
                res_at = wins[0].get("resets_at")
            stale = bool(u.get("stale"))
            if u.get("detail"):
                err = str(u["detail"])[:140]
        except Exception as e:
            err = str(e)[:120]
        if not err and stuck:
            err = stuck[0]["error"]
        lp = _PING_CACHE.get("openai")
        if not auth_ok:
            status = "auth_needed"
            err = err or "Codex not signed in (~/.codex/auth.json missing)"
        elif stuck and any(x["state"] == "timeout" for x in stuck):
            status = "timeout"
        elif err and any(t in err.lower() for t in ("sign in", "401", "auth")):
            status = "auth_needed"
        elif stale or err:
            status = "stale"
        elif pct_used is not None or (lp and lp.get("ok")) or auth_ok:
            status = "healthy"
        else:
            status = "offline"
        return _health_row("openai", plan, status, plan, now, pct_used=pct_used, pct_5h=pct_5h, pct_wk=pct_wk,
                           res_at=res_at, res_5h_at=res_5h_at, res_wk_at=res_wk_at, err=err,
                           live_panes=live_panes, stuck=stuck, last_ping=lp)
    def ping(self):
        t0 = time.perf_counter()
        cands = self.cli_candidates()
        cli = cands[0] if cands else None
        auth_ok = (Path.home() / ".codex" / "auth.json").exists()
        ok, err, plan = False, "", ""
        if not cli:
            err = "codex CLI not found"
        elif not auth_ok:
            err = "codex auth.json missing"
        else:
            try:
                OB = _mod("openai_bridge")
                OB._fails.update(n=0, next=0.0, last="")
                u = OB.usage(force=True, wait=True)
                plan = str(u.get("plan") or "")
                ok = not u.get("unavailable") or auth_ok
                err = str(u.get("detail") or "") if not ok else ""
            except Exception as e:
                err = str(e)[:140]
        ms = round((time.perf_counter() - t0) * 1000)
        res = {"ok": ok, "provider": "openai", "status": "healthy" if ok else ("auth_needed" if not auth_ok else "stale"),
               "plan": plan, "error": err[:140], "latency_ms": ms, "at": time.time()}
        _PING_CACHE["openai"] = res
        return res
    def heal(self):
        actions = []
        cleared = _clear_apiretry_for("openai")
        if cleared:
            actions.append(f"cleared {cleared} retry backoff(s)")
        OB = _mod("openai_bridge")
        with OB._meter_lock:
            if OB._meter_client is not None:
                try:
                    OB._meter_client.close()
                except Exception:
                    pass
                OB._meter_client = None
                actions.append("reset stuck codex bridge client")
        OB._fails.update(n=0, next=0.0, last="")
        OB._cached.clear()
        actions.append("cleared codex usage backoff")
        try:
            OB.usage(force=True, wait=False)
            actions.append("triggered background usage refresh")
        except Exception:
            pass
        return {"ok": True, "provider": "openai", "cleared_backoffs": cleared, "actions": actions}


_LOCAL_GATE_CACHE = {"at": 0.0, "data": None}


def _probe_local_gate(now, ttl=3.0):
    if _LOCAL_GATE_CACHE["data"] is not None and (now - _LOCAL_GATE_CACHE["at"]) < ttl:
        return _LOCAL_GATE_CACHE["data"]
    import urllib.request
    data = {}
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/__gate/status", timeout=0.25) as r:
            if r.status == 200:
                parsed = json.loads(r.read().decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    data = parsed
    except Exception:
        data = {}
    _LOCAL_GATE_CACHE.update(at=now, data=data)
    return data


class LocalAdapter(ProviderAdapter):
    name, display_name, cli_label, transcript_speaker = "local", "Local", "local", "Assistant"
    default_models = {"default": "local-model"}
    _session_mod, _supports_archive = "local_session", True
    caps = ProviderCaps(supports_images=False, has_cli=False, local_http=True, supports_thinking_deltas=False,
                        native_resume=False, supports_memory_dir=False, uses_workbench_transcript_export=True, model_id_limit=262)

    def _history_dir(self): return _mod("local_session").history_dir()
    def cli_health(self, session=None): return {"cli": "local HTTP", "cli_missing": False, "cli_why": "", "cli_tried": [], "cli_updating": False}
    def model_catalogue(self):
        try: h = _mod("local_harness"); return h.tag(_mod("local_bridge").model_catalogue()) + h.rows()
        except Exception: return []
    def wipe_ghost(self, sid="", cid=""):
        if sid: _mod("ghost")._rm(self._history_dir() / f"{sid}.json")
    def compact_spec(self, session):
        from panes._agent import compact as C
        hid = session.harness()
        if hid in ("opencode", "pi"):
            how = "compaction.reserved = window − threshold, the next turn" if hid == "opencode" else "compaction.reserveTokens = window − threshold, the next turn"
            return C._local_range(C.local_base() - _mod("local_harness").OUTPUT, how)
        return C._off(C.WHY_BARE)
    def resolve_seat_model(self, model):
        try: import host_config
        except ImportError: from workbench import host_config
        return host_config.load()["local"]["model"]
    def headless_cmd(self, prompt, model, effort, *, cwd=None, turns=40, cli=None):
        argv = [sys.executable, str(Path(__file__).resolve().parents[1] / "local_worker.py"), "--model", model, "--cwd", cwd, "--turns", str(turns), "--mode", "acceptEdits"]
        return {"argv": argv, "stdin": prompt.encode("utf-8"), "shell": False, "native_turn_cap": False}
    def extract_result(self, event_or_stdout, *, seat=None, exit_code=0, session_evidence=None):
        if isinstance(event_or_stdout, dict): return super().extract_result(event_or_stdout)
        obj = json.loads(event_or_stdout); models, errors = set(obj.get("observed_models") or []), list(obj.get("errors") or [])
        if seat and any(m != seat.model for m in models): errors.append("local server reported a different model")
        return {"result": obj.get("result") or "", "session_id": None, "usage": obj.get("usage") or {}, "models": models, "complete": obj.get("status") == "ok", "errors": errors}
    def health_snapshot(self, now=None):
        now = time.time() if now is None else float(now)
        stuck = _stuck_sessions_for("local", now)
        live_panes = _live_pane_count("local")
        lp = _PING_CACHE.get("local")
        status = "healthy" if (lp and lp.get("ok")) else "offline"
        plan, err = "Local GPU", ""
        gate = _probe_local_gate(now)
        if gate:
            if gate.get("loaded"):
                status, plan = "healthy", "Local GPU (loaded)"
            elif gate.get("loading"):
                status, plan = "healthy", "Local GPU (loading)"
            elif gate.get("unit") or gate.get("port"):
                status, plan = "healthy", "Local GPU (on-demand)"
            if gate.get("last_error"):
                err = str(gate["last_error"])[:120]
        else:
            try:
                ls = _mod("local_speed")
                st = ls._last if isinstance(getattr(ls, "_last", None), dict) else {}
                if st.get("up"):
                    status = "healthy"
                elif st.get("idle"):
                    status, plan = "healthy", "Local GPU (on-demand)"
                elif st.get("blocked"):
                    status, err = "stale", str(st["blocked"])[:120]
            except Exception:
                pass
        if not err and lp and not lp.get("ok") and lp.get("error"):
            err = lp["error"]
        return _health_row("local", "Local", status, plan, now, err=err,
                           active=(status == "healthy" or live_panes > 0),
                           live_panes=live_panes, stuck=stuck, last_ping=lp)
    def ping(self):
        import urllib.request
        t0 = time.perf_counter()
        ok, err = False, ""
        try:
            with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=3) as r:
                ok = r.status == 200
        except Exception as e:
            err = str(e)[:120]
        ms = round((time.perf_counter() - t0) * 1000)
        res = {"ok": ok, "provider": "local", "status": "healthy" if ok else "offline",
               "error": "" if ok else err, "latency_ms": ms, "at": time.time()}
        _PING_CACHE["local"] = res
        return res
    def heal(self):
        cleared = _clear_apiretry_for("local")
        p = self.ping()
        return {"ok": True, "provider": "local", "cleared_backoffs": cleared,
                "actions": ([f"cleared {cleared} retry backoff(s)"] if cleared else []) + [f"local health: {p['status']}"]}


_REGISTRY = {"anthropic": AnthropicAdapter(), "openai": OpenAIAdapter(), "google": GoogleAdapter(), "local": LocalAdapter()}
PROVIDERS, _PREFIXES, _TRANSCRIPT_ORDER = tuple(_REGISTRY), (("openai:", "openai"), ("google:", "google"), ("local:", "local")), ("local", "openai", "google")
def register_adapter(adapter): _REGISTRY[adapter.name] = adapter; return adapter
def is_known(provider): return str(provider or "") in _REGISTRY
def get_adapter(provider): return _REGISTRY.get(str(provider or "")) or ProviderAdapter(name=str(provider or "") or "unknown")
def all_adapters(): return tuple(_REGISTRY.values())
def infer_provider_from_model(model): return next((p for pref, p in _PREFIXES if str(model or "").startswith(pref)), "anthropic")
def provider_of_transcript(pid, sid): return next((n for n in _TRANSCRIPT_ORDER if _REGISTRY[n].owns_transcript(pid, sid)), "anthropic")


INSTALL_HINT = {"anthropic": "Not installed: npm i -g @anthropic-ai/claude-code, then run `claude` once to sign in.",
                "openai": "Not installed: npm i -g @openai/codex, then run `codex login` once.",
                "google": "Not installed: install the Antigravity CLI, then run `agy` once to sign in."}
_CLI_SEEN = keep(globals(), "_CLI_SEEN", dict)          # provider -> (checked at, installed): health_all stays fast


def _cli_installed(a, now):
    at, yes = _CLI_SEEN.get(a.name, (0.0, True))
    if now - at > 60:
        try: yes = bool(_mod("agent").find_cli() if a.name == "anthropic" else any(p and Path(p).is_file() for p in (
                 _mod("gemini_bridge").cli_candidates() if a.name == "google" else a.cli_candidates())))
        except Exception: yes = True                         # unknown is not "missing"
        _CLI_SEEN[a.name] = (now, yes)
    return yes


def health_all(now=None):
    """Unified non-blocking <5ms SWR health snapshot across every registered provider. A CLI that is not installed is a
    grey not_installed row with one install line, not a red auth error (audit 17-12 P1-7)."""
    now = time.time() if now is None else float(now)
    order = ("google", "anthropic", "openai", "local")
    ordered = [_REGISTRY[k] for k in order if k in _REGISTRY] + [a for k, a in _REGISTRY.items() if k not in order]
    rows = [a.health_snapshot(now) if a.name not in INSTALL_HINT or _cli_installed(a, now) else
            dict(_health_row(a.name, a.display_name, "not_installed", "", now, err=INSTALL_HINT[a.name], active=False), state="not_installed")
            for a in ordered]
    stuck = [dict(s, provider=r["provider"], provider_label=r["label"]) for r in rows for s in r.get("stuck_sessions") or []]
    return {"ok": True, "now": round(now, 1), "providers": rows, "stuck_sessions": stuck}


def heal_session(key):
    """Cleanly recover a single stuck/timed-out chat session so the owner can message it immediately."""
    key = str(key or "").strip()
    if not key:
        return {"ok": False, "error": "missing session key"}
    try:
        ar = _mod("apiretry")
        with ar._L:
            d = ar._load()
            if d.pop(key, None) is not None:
                ar._save(d)
    except Exception:
        pass
    mod = sys.modules.get("panes.agent")
    s = (getattr(mod, "_SESSIONS", None) or {}).get(key) if mod else None
    if s is None:
        return {"ok": False, "key": key, "error": f"session {key} not found"}
    adapter = get_adapter(getattr(s, "provider", "anthropic"))
    try:
        adapter.interrupt_session(s, wait=2.0)
    except Exception:
        pass
    proc = getattr(s, "proc", None)
    if proc is not None and callable(getattr(proc, "poll", None)) and proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass
    for attr, val in (("in_flight", False), ("busy", False), ("starting", False), ("_launching", False),
                      ("death", None), ("limit", None)):
        if hasattr(s, attr):
            try:
                setattr(s, attr, val)
            except Exception:
                pass
    if hasattr(s, "ready") and hasattr(s.ready, "clear"):
        try:
            s.ready.clear()
        except Exception:
            pass
    if hasattr(s, "_put") and callable(s._put):
        try:
            s._put({"kind": "notice", "text": "Session healed — ready for your next message."})
        except Exception:
            pass
    try:
        _mod("pulse").bump("agents")
    except Exception:
        pass
    return {"ok": True, "key": key, "provider": getattr(s, "provider", "anthropic"), "healed": True}


def _route_health(q):
    return health_all()


def _route_action(name, act):
    def _fn(q, body):
        if not is_known(name):
            return {"ok": False, "error": f"unknown provider {name!r}"}
        ad = get_adapter(name)
        return {**getattr(ad, act)(), "health": ad.health_snapshot()}
    return _fn


def _route_session_heal(q, body):
    b = body if isinstance(body, dict) else {}
    return heal_session(b.get("key") or (q.get("key") or [""])[0])


_DYN_PROV_RE = re.compile(r"^/api/providers/([a-z0-9_-]+)/(ping|heal)$")
_DYN_SESS_RE = re.compile(r"^/api/providers/session/([A-Za-z0-9_-]+)/heal$")


def resolve_route(path):
    """Dynamic route matcher for /api/providers/<name>/<ping|heal> and /api/providers/session/<key>/heal."""
    m = _DYN_SESS_RE.fullmatch(str(path or ""))
    if m:
        key = m.group(1)
        return lambda q, body: heal_session(key)
    m = _DYN_PROV_RE.fullmatch(str(path or ""))
    return _route_action(m.group(1), m.group(2)) if m else None


_LIGHTS_LOCK = keep(globals(), "_LIGHTS_LOCK", threading.Lock)
_LIGHTS_RUN_LOCK = keep(globals(), "_LIGHTS_RUN_LOCK", threading.Lock)
_LIGHTS_STATE = keep(globals(), "_LIGHTS_STATE", lambda: {"state": "", "pending": False, "at": 0.0, "error": ""})
_LIGHTS_SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "lights" / "lights.py"
_USB_BUS = Path("/sys/bus/usb/devices")
_KB_VID, _KB_PID = "1a2c", "6e81"


def _run_desk_lights(state):
    err = ""
    with _LIGHTS_RUN_LOCK:
        try:
            r = subprocess.run([sys.executable, str(_LIGHTS_SCRIPT), state], capture_output=True, text=True, timeout=65, creationflags=NO_WINDOW)
            if r.returncode != 0:
                err = (r.stderr or r.stdout or f"exit {r.returncode}").strip()[:140]
        except Exception as e:
            err = str(e)[:140]
    with _LIGHTS_LOCK:
        if _LIGHTS_STATE.get("state") == state:
            _LIGHTS_STATE.update(state=state, pending=False, at=time.time(), error=err)


def desk_lights_state():
    """Current KB+M lights state ('on'|'off'|'') without spawning sudo; None when tools/lights/lights.py is absent."""
    if not _LIGHTS_SCRIPT.is_file():
        return None
    with _LIGHTS_LOCK:
        if _LIGHTS_STATE.get("pending") and _LIGHTS_STATE.get("state") in ("on", "off"):
            return _LIGHTS_STATE["state"]
        fallback = _LIGHTS_STATE.get("state") or ""
    try:
        for d in _USB_BUS.iterdir():
            try:
                if (d / "idVendor").read_text().strip() == _KB_VID and (d / "idProduct").read_text().strip() == _KB_PID:
                    return "off" if (d / "power" / "control").read_text().strip() == "auto" else "on"
            except OSError:
                pass
    except OSError:
        pass
    return fallback


def desk_lights(state):
    """Non-blocking toggle for the owner's keyboard + mouse lights via tools/lights/lights.py."""
    s = str(state or "").strip().lower()
    if s not in ("on", "off"):
        return {"ok": False, "error": "state must be 'on' or 'off'"}
    with _LIGHTS_LOCK:
        _LIGHTS_STATE.update(state=s, pending=True, at=time.time(), error="")
    threading.Thread(target=_run_desk_lights, args=(s,), daemon=True, name=f"desk-lights-{s}").start()
    return {"ok": True, "state": s, "queued": True}


def _route_desk_lights(q, body):
    b = body if isinstance(body, dict) else {}
    return desk_lights(b.get("state") or (q.get("state") or [""])[0])


ROUTES = {
    "/api/providers/health": _route_health,
    "/api/providers/session/heal": _route_session_heal,
    "/api/desk/lights": _route_desk_lights,
    **{f"/api/providers/{n}/ping": _route_action(n, "ping") for n in PROVIDERS},
    **{f"/api/providers/{n}/heal": _route_action(n, "heal") for n in PROVIDERS},
}
