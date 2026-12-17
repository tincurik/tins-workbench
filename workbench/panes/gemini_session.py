"""Antigravity (`agy`) implementation of the Agent pane's session interface.

Subclasses the Claude base Session; queueing, Board/Reader injection, persistence
and snapshot shape are inherited. Default transport is native ACP (`agy acp --stdio`,
JSON-RPC 2.0 via `gemini_bridge.AcpClient`); `WB_AGY_TRANSPORT=stream-json` keeps
the legacy `--print=` stream-json `Client` as an emergency rollback.
"""
import base64
import json
import mimetypes
import os
import re
import threading
import time
from pathlib import Path

import core
from jsonindex import JsonIndex
from panes import agent as A
from panes import gemini_bridge as B
from panes import shellwake
from panes._agent import compact as C
from panes._agent import deaths
from panes._live import keep

PRINT_TIMEOUT = "30m"
MODES = ("bypassPermissions", "acceptEdits", "plan")
COMPACT_FLOOR = 13_000
HELD_AFTER = 5.0
HELD_POLL = 2.0
def _wb_default_mode():
    """Standalone: the permission mode new panes and workers start in (host.config.json agent.default_mode)."""
    try:
        import host_config
        return host_config.agent_default_mode()
    except Exception:  # noqa: BLE001
        return "acceptEdits"

DEFAULT_MODEL = "google:gemini-4-neon"
DEFAULT_EFFORT = "high"
GEMINI_HOME = None             # optional test override; None -> Path.home() / ".gemini"
def _gemini_home():
    return Path(GEMINI_HOME) if GEMINI_HOME is not None else (Path.home() / ".gemini")
def _native_skill_names(cwd):
    try:
        dirs = (Path(cwd).resolve(), *Path(cwd).resolve().parents)
        return frozenset(f.parent.name for d in dirs if (d / ".agents/skills").is_dir() for f in (d / ".agents/skills").glob("*/SKILL.md"))
    except OSError:
        return frozenset()
def _native_agents_has_server_policy(cwd):
    try:
        for d in (Path(cwd).resolve(), *Path(cwd).resolve().parents):
            p = d / "AGENTS.md"
            if p.is_file() and all(k in p.read_text(encoding="utf-8", errors="ignore")[:2500] for k in ("WB_AUTORELOAD", "handover.py")):
                return True
    except OSError:
        pass
    return False
def guest_app_data_dir(gid):
    slug = re.sub(r"[^a-z0-9_-]", "", str(gid or "").lower())
    return f"antigravity-cli-{slug}" if slug else ""
def cid_in_profile(cid, app_data_dir=None, gemini_home=None):
    cid = str(cid or "").strip()
    if not cid: return False
    base = (Path(gemini_home) if gemini_home is not None else _gemini_home()) / (app_data_dir or "antigravity-cli")
    if (base / "brain" / cid).exists():
        return True
    conv = base / "conversations"
    if (conv / f"{cid}.db").exists() or (conv / cid).exists():
        return True
    try: return conv.is_dir() and any(conv.glob(f"{cid}*"))
    except OSError: return False
def transcript_path(cid, app_data_dir=None):
    return _gemini_home() / (app_data_dir or "antigravity-cli") / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
def shots_text(shots):
    """Pasted images as file paths for legacy stream-json transport (refuses image blocks)."""
    files = [f for s in shots or () if s.get("file") and not s.get("reader_page")
             for f in (A.SHOT_DIR / s["file"],) if f.is_file()]
    if not files: return None
    rows = "\n".join(f"- {f}" for f in files)
    return (f"[Attached images] This message comes with {len(files)} image(s), saved on this machine at:\n{rows}\n"
            "Open each with your file viewing tool before you answer; the message text alone does not show them.")
def acp_image_blocks(shots, visual_path=None):
    """Encode pasted Workbench shots (and optional reader visual PNG) as native ACP image blocks."""
    items = [(A.SHOT_DIR / s["file"], s.get("media_type")) for s in shots or ()
             if s.get("file") and not s.get("reader_page")]
    if visual_path:
        items.append((Path(visual_path), None))
    blocks = []
    for p, mime in items:
        if not p.is_file(): continue
        try: data = base64.b64encode(p.read_bytes()).decode("ascii")
        except OSError: continue
        blocks.append({"type": "image", "data": data,
                       "mimeType": mime or mimetypes.guess_type(str(p))[0] or "image/png"})
    return blocks
def _acp_chunk_text(u):
    c = u.get("content")
    if isinstance(c, dict): return str(c.get("text") or "")
    if isinstance(c, list): return "".join(str(x.get("text") or "") for x in c if isinstance(x, dict))
    return str(u.get("text") or "")
def _degenerate_tail(buf):
    return (len(buf) >= 256 and not buf[-256:].strip("\r\n\t \u200b")) or (len(buf) >= 512 and len(set(buf[-512:])) == 1)
_STALE_EXECUTOR_RE = re.compile(
    r"^\u26a0\ufe0f?\s*(?:failed to construct executor:[^\n]*|agent executor error\b[^\n]*unknown model key\b[^\n]*model not found[^\n]*)\Z",
    re.IGNORECASE,
)
def _is_stale_executor_error(text):
    return bool(text and _STALE_EXECUTOR_RE.match(str(text).strip()))
def _acp_tool_output(u):
    parts = [p for item in (u.get("content") or ()) if isinstance(item, dict)
             for p in (str((item.get("content") if isinstance(item.get("content"), dict) else item).get("text") or ""),) if p]
    if parts: return "\n".join(parts)
    raw = u.get("rawOutput")
    return str(raw.get("output") or raw.get("error") or json.dumps(raw, ensure_ascii=False)) if isinstance(raw, dict) else str(raw or "")
def _int_of(d, *keys):
    for k in keys:
        if k in d and d[k] is not None:
            try: return int(d[k])
            except (TypeError, ValueError): return 0
    return 0
def _pick_acp_option(opts, behavior, always=False):
    want = (("allow_always", "allow_once") if always else ("allow_once", "allow_always")) if behavior == "allow" else (
        ("reject_always", "reject_once") if always else ("reject_once", "reject_always"))
    opt = next((o["optionId"] for k in want for o in opts if o.get("kind") == k), None)
    if opt: return opt
    tok = "allow" if behavior == "allow" else ("deny" if any("deny" in str(o.get("optionId", "")) for o in opts) else "reject")
    return next((o["optionId"] for o in opts if tok in str(o.get("optionId", "")).lower()), opts[0]["optionId"] if opts else behavior)
def turn_spend(start, now):
    return {} if start is None else {k: (v - start.get(k, 0)) if v >= start.get(k, 0) else v for k, v in (now or {}).items()}
class Session(A.Session):
    provider = "google"
    cid = ""
    client = _active_argv = _turn_usage = _cum = _cache_last = _cache_first = None
    _launching = _intentional_close = _emitted_text = _turn_known = _compacting = _warming = False
    _client_generation = _turn_serial = 0
    _preamble_due = None
    active_profile_dir = _profile_continuity_note = ""
    profile_switch = _held_pos = _compact_id = _prompt_rid = _acp_turn_spend = None
    _step_hi = _last_ckpt_step = -1
    _step_at = _held_final_at = 0.0
    _held_shown = _held_texts = _acp_tools_seen = frozenset()
    _acp_sid = _acp_model = _acp_mode = _acp_text_buf = _acp_think_buf = ""
    _stale_retry_count = 0
    _stale_retry_pending = _turn_had_preamble = False
    _turn_shots = ()
    cwd_dir = property(lambda self: str(self.cwd), lambda self, _v: None)
    def __init__(self, key, pid, cwd, name=None):
        super().__init__(key, pid, cwd, name)
        self.provider = "google"
        self.model, self.mode, self.effort = DEFAULT_MODEL, _wb_default_mode(), DEFAULT_EFFORT
        self.ctx_window, self.ctx_meas = B.model_window(self.model), True
        self.cache_ttl = self._agy_ttl()
        self._blocks, self._acp_tools_seen, self._acp_tools_done, self._acp_tool_order, self._acp_tool_seq = {}, set(), set(), {}, 0
        self._acp_cancel_rid = self._acp_cancel_done = None
        self._preamble_due = True
        self._META = tuple(dict.fromkeys((*A.Session._META, "provider", "cid", "board", "_preamble_due",
                                          "cwd_dir", "guest", "active_profile_dir", "profile_switch")))
    @property
    def busy(self):
        return self.in_flight or self._launching or bool(self.pending)
    @property
    def starting(self):
        return self._launching or (bool(self.pending) and not self.ready.is_set())
    def _model_row(self):
        return B.model_row_for(self.model)
    def _effort(self, row=None):
        row = self._model_row() if row is None else row
        if not row.get("supportsEffort"): return None
        levels = row.get("supportedEffortLevels") or list(B.EFFORTS)
        return self.effort if self.effort in levels else (row.get("defaultEffort") or levels[-1])
    def catalogue(self):
        rows = B.model_catalogue()
        if not self._shows_neon_accounts():
            out, seen = [], False
            for r in rows:
                if r.get("model") == B.NEON_BASE and B.model_account(r.get("value")):
                    if not seen:
                        seen = True
                        base = B.model_row_for(f"google:{B.NEON_BASE}")
                        if base:
                            out.append(base)
                else:
                    out.append(r)
            rows = out
        return {"models": rows, "tools": self.tools[:200], "agents": []}
    def window(self):
        return self.ctx_window or B.model_window(self.model)
    def _agy_ttl(self, u=None):
        model = B.model_slug(self.live_model or self.model)
        try:
            from panes._agent import precold
            return precold.agy_ttl(model)
        except Exception:
            try:
                return A._cache_ttl(u or {}, provider="google", model=model) or getattr(A, "AGY_CACHE_TTL", 300)
            except TypeError:
                return getattr(A, "AGY_CACHE_TTL", 300)
    def _rules_text(self):
        try:
            from panes import roles
            rules = roles.instructions(roles.of_session(self), self.cwd, native_global_md=_gemini_home() / "GEMINI.md")
            skills = roles.skills_index(exclude=_native_skill_names(self.cwd))
        except Exception:
            return None
        parts = []
        if rules:
            parts.append("[Workbench rules] The instruction files a Claude pane in your place loads; they bind you the same way.\n\n" + rules)
        if skills:
            parts.append("[Workbench skills] When a task matches one, read that SKILL.md first and follow it (where it names a "
                         "Claude tool, use your own equivalent):\n" + skills)
        return "\n\n".join(parts) or None
    def snapshot(self):
        d, row = super().snapshot(), self._model_row()
        acct = self._effective_neon_account() if self._shows_neon_accounts() else None
        d.update(provider="google", modes=list(MODES), efforts=row.get("supportedEffortLevels", []),
                 effort_default=row.get("defaultEffort") or None, ctx_window=self.window(),
                 context_window=self.window(), cost=None, cost_partial=False,
                 account={"type": "google", "plan": "Google AI (agy sign-in)"},
                 **({"gemini_account": acct} if acct else {}),
                 cache_at=self.cache_at, cache_ttl=self.cache_ttl or self._agy_ttl(), cache_est=True,
                 cache_last=dict(self._cache_last or {}),
                 capabilities={"prune": False, "thinkingToggle": False,
                               "thinkingWhy": "Antigravity models always reason (the lowest Effort is Low, where a model has one). Use Effort to shorten it.",
                               "toolRules": False, "budget": False})
        return d
    def _usage_meta(self):
        wname, proj = "", str(getattr(self, "pid", "") or "workspace")
        try:
            from panes import delegation
            d = (delegation.record_of(self.key) or {}).get("delegate") or {}
            wname, proj = str(d.get("name") or ""), str(d.get("project") or proj)
        except Exception: pass
        if not wname: wname = str(getattr(self, "name", "") or getattr(self, "title", "") or "")
        if proj == "workspace":
            try:
                import guests
                proj = str((guests.load().get("pane_tags") or {}).get(self.key) or proj)
            except Exception: pass
        return wname[:80], proj[:60]
    def _effective_guest(self):
        gid = getattr(self, "guest", None)
        if gid: return gid
        try:
            import guests
            owner = guests.owner_of(self.key)
            if owner: self.guest = owner; return owner
        except Exception: pass
        return None
    def _guest_boxed(self, gid=None, strict=False):
        gid = gid if gid is not None else self._effective_guest()
        if not gid: return False
        try:
            from panes import guestwall
            return bool(guestwall.box_enabled(gid))
        except Exception as e:
            if strict: raise RuntimeError(f"refusing to spawn guest {gid!r} Gemini session: guestwall check failed ({e})") from e
            return False
    def _guest_lent(self, gid=None):
        gid = gid if gid is not None else self._effective_guest()
        if not gid: return False
        try:
            import guests
            return bool(guests.gemini_lend_active(gid))
        except Exception: return False
    def _shows_neon_accounts(self):
        gid = self._effective_guest()
        try:
            import guestctx
            req = guestctx.current()
        except Exception: req = None
        return gid in (None, "", "guest") and req in (None, "", "guest")
    def _effective_neon_account(self):
        slug, acct = B.parse_model(self.model)
        if slug != B.NEON_BASE: return None
        if acct:
            return acct
        gid = self._effective_guest()
        if gid == "guest":
            return "default" if (not self._guest_boxed(gid) and self._guest_lent(gid)) else "guest"
        return "default" if not gid else None
    def _check_account_allowed(self, acct, strict=False):
        if acct is None: return
        err_cls = RuntimeError if strict else ValueError
        if acct not in B._NEON_ACCOUNT_MAP:
            raise err_cls(f"unknown Gemini account {acct!r}")
        gid = self._effective_guest()
        try:
            import guestctx
            req = guestctx.current()
        except Exception:
            req = None
        if gid:
            if self._guest_boxed(gid, strict=True):
                if acct == "default":
                    raise err_cls("Neon the owner is not available on a boxed guest pane")
                if acct == "guest" and gid != "guest":
                    raise err_cls(f"guest {gid!r} cannot select Neon the guest")
                return
            app_dir = guest_app_data_dir(gid)
            if not app_dir or app_dir == "antigravity-cli":
                raise RuntimeError(f"refusing to spawn unboxed guest {gid!r} Gemini session without isolated --app_data_dir")
            if acct == "guest" and gid != "guest":
                raise err_cls(f"guest {gid!r} cannot select Neon the guest")
            if acct == "default" and not self._guest_lent(gid):
                raise err_cls("Neon the owner requires an active host Gemini lend grant from the owner")
            return
        if req and req != "guest" and acct == "guest":
            raise err_cls(f"guest {req!r} cannot select Neon the guest")
    def _guest_app_dir(self):
        gid, acct = self._effective_guest(), B.model_account(self.model)
        if acct is not None:
            self._check_account_allowed(acct, strict=True)
            return None if (gid and self._guest_boxed(gid, strict=True)) else B.account_app_data_dir(acct)
        if not gid or self._guest_boxed(gid, strict=True): return None
        app_dir = guest_app_data_dir(gid)
        if not app_dir or app_dir == "antigravity-cli":
            raise RuntimeError(f"refusing to spawn unboxed guest {gid!r} Gemini session without isolated --app_data_dir")
        return None if self._guest_lent(gid) else app_dir
    def _running_app_dir(self):
        if getattr(self, "_active_argv", None) is not None:
            if "--app_data_dir" in self._active_argv:
                k = self._active_argv.index("--app_data_dir")
                return self._active_argv[k + 1] if k + 1 < len(self._active_argv) else None
            return None
        return self._guest_app_dir()
    def _resolvable_cid(self, gid, app_dir, boxed=False):
        if not self.cid or boxed:
            return self.cid
        target_dir = app_dir or "antigravity-cli"
        if cid_in_profile(self.cid, target_dir):
            return self.cid
        prev_dir = getattr(self, "active_profile_dir", "")
        if prev_dir and prev_dir != target_dir:
            return ""
        other_dir = guest_app_data_dir(gid or "guest") if target_dir == "antigravity-cli" else "antigravity-cli"
        if other_dir and cid_in_profile(self.cid, other_dir):
            return ""
        return self.cid if (prev_dir == target_dir or (not gid and target_dir == "antigravity-cli")) else ""
    def _build_profile_continuity_note(self, from_profile, to_profile, prior_cid):
        lines = [f"[Workbench profile continuity] Continuing guest pane {self.key} cleanly on profile {to_profile} "
                 f"(switched from {from_profile}, prior conversation {prior_cid}; started a fresh Antigravity conversation in {to_profile})."]
        excerpts = [f"{'User' if ev['kind'] == 'user' else 'Assistant'}: {str(ev.get('text') or '').strip()[:400]}"
                    for ev in list(getattr(self, "events", ()) or ())[-24:]
                    if isinstance(ev, dict) and ev.get("kind") in ("user", "text") and str(ev.get("text") or "").strip()]
        if excerpts:
            lines.append("Recent pane context before profile switch:\n" + "\n".join(excerpts[-6:])[:2000])
        return "\n\n".join(lines)
    def _is_non_owner_account(self):
        acct = B.model_account(self.model)
        if acct and acct != "default":
            return True
        try: return bool(self._guest_app_dir())
        except Exception: return False
    def _effective_model_effort(self):
        slug, effort = B.model_slug(self.model), self._effort()
        if self._is_non_owner_account(): return slug, effort
        try:
            from panes import project_choke as PC
            return PC.effective_model_effort(self.key, slug, effort, is_worker=PC.is_worker_pane(self.key), title=self.name or self.title, project=self.pid, session=self)
        except Exception: return slug, effort

    # ---- command line --------------------------------------------------
    def argv(self, resume=False, fork=False):
        cli = B.find_cli()
        if not cli:
            raise RuntimeError(B.LOCKED if B.login_locked() else B.SETUP)
        gid, app_dir = self._effective_guest(), self._guest_app_dir()
        boxed = self._guest_boxed(gid, strict=True) if gid else False
        use_acp = B.transport_mode() == "acp"
        a = [cli, *(["acp", "--stdio"] if use_acp else []), *(["--app_data_dir", app_dir] if app_dir else [])]
        if use_acp:
            if self.mode == "bypassPermissions":
                a += ["--dangerously-skip-permissions"]
            for d in self.add_dirs:
                a += ["--add-dir", d]
        else:
            slug, effort = self._effective_model_effort()
            a += ["--print=", "--print-timeout", PRINT_TIMEOUT, "--input-format", "stream-json",
                  "--output-format", "stream-json", "--model", slug]
            if effort:
                a += ["--effort", effort]
            mode_flags = {"bypassPermissions": ["--dangerously-skip-permissions"],
                          "plan": ["--mode", "plan"], "acceptEdits": ["--mode", "accept-edits"]}
            a += mode_flags.get(self.mode, [])
            for d in self.add_dirs:
                a += ["--add-dir", d]
            if self.mode != "bypassPermissions" and str(A.SHOT_DIR) not in self.add_dirs:
                a += ["--add-dir", str(A.SHOT_DIR)]
            resume_cid = self._resolvable_cid(gid, app_dir, boxed=boxed)
            if resume_cid:
                a += ["--conversation", resume_cid]
        if gid:
            try:
                from panes import guestwall
                if boxed:
                    a = guestwall.wrap(self, a)
                elif self._guest_lent(gid) and app_dir is None:
                    if "--app_data_dir" in a:
                        raise RuntimeError(f"unexpected --app_data_dir on lent host Gemini session for {gid!r}")
                elif not app_dir or "--app_data_dir" not in a or a[a.index("--app_data_dir") + 1] != app_dir:
                    raise RuntimeError(f"refusing to spawn unboxed guest {gid!r} Gemini session without --app_data_dir {app_dir}")
            except RuntimeError:
                raise
            except Exception as e:
                raise RuntimeError(f"refusing to spawn guest {gid!r} Gemini session: isolation check failed ({e})") from e
        return a
    def _relaunch(self, argv):
        if self._active_argv is None:
            return True
        if "acp" in (argv or ()) and "--print=" not in (argv or ()):
            return list(self._active_argv) != list(argv)
        def split(a):
            a = list(a or [])
            if "--conversation" not in a:
                return None, a
            k = a.index("--conversation")
            return (a[k + 1] if k + 1 < len(a) else ""), a[:k] + a[k + 2:]
        was, old = split(self._active_argv)
        now, new = split(argv)
        return old != new or (was is not None and was != now)

    # ---- process lifecycle --------------------------------------------
    def ensure(self, fork=False):
        with self.life:
            return self._ensure(fork)
    def _ensure(self, fork=False):
        if self._completion_transport(): return False
        if self.retired:
            raise RuntimeError("this session has ended")
        argv = self.argv()
        if self.client and (self.client.proc.poll() is not None or self._relaunch(argv)):
            launching = self._launching
            self._kill()
            self._launching = launching
        if self.client and self.client.proc.poll() is None:
            if getattr(self.client, "is_acp", False) is True:
                self._acp_prepare(self.client)
            return
        gid, app_dir = self._effective_guest(), self._guest_app_dir()
        boxed = self._guest_boxed(gid, strict=True) if gid else False
        if not boxed:
            target_dir = app_dir or "antigravity-cli"
            if self.cid and not self._resolvable_cid(gid, app_dir, boxed=False):
                prior_cid = self.cid
                from_dir = getattr(self, "active_profile_dir", "") or (
                    guest_app_data_dir(gid or "guest") if target_dir == "antigravity-cli" else "antigravity-cli")
                self.profile_switch = {"at": round(time.time(), 3), "from_profile": from_dir,
                                       "to_profile": target_dir, "prior_cid": prior_cid}
                self._profile_continuity_note = self._build_profile_continuity_note(from_dir, target_dir, prior_cid)
                self.cid, self._preamble_due = "", True
            self.active_profile_dir = target_dir
        self.ready.clear()
        self._preference_boundary("resume" if self.cid else "start")
        env = shellwake.spawn_env(self, "ANTIGRAVITY_CONVERSATION_ID")
        if app_dir:
            if "--app_data_dir" not in argv or argv[argv.index("--app_data_dir") + 1] != app_dir:
                raise RuntimeError(f"refusing to launch Gemini session without --app_data_dir {app_dir}")
            env = {**(env or {}), "AGY_TOKEN_FILE": str(_gemini_home() / app_dir / "antigravity-oauth-token")}
        else:
            if gid and not boxed and not self._guest_lent(gid):
                raise RuntimeError(f"refusing to launch unboxed guest {gid!r} Gemini session without active host lend or --app_data_dir")
            if env and "AGY_TOKEN_FILE" in env:
                env = {k: v for k, v in env.items() if k != "AGY_TOKEN_FILE"}
        if not gid and app_dir:
            try: self.save_meta()
            except Exception: pass
        B.ensure_hooks()
        self._acp_sid = self._acp_model = self._acp_mode = ""
        self._prompt_rid = None
        c = self._connect(argv, spawn=lambda a: A._keeper_spawn(self, a, env=env, console="hidden"), env=env)
        if getattr(c, "is_acp", False) is True:
            try:
                c.initialize()
                self._acp_prepare(c)
            except Exception:
                self._kill()
                raise
        self.restart_why, self.hibernated = [], False
        self._put({"kind": "proc", "text": "session process started", "argv": [str(x) for x in argv],
                   "resumed": bool(self.cid), "keeper": A._is_keeper(c.proc), "keeper_error": self.keeper_error})
        self.save_meta()
    def _acp_session_lost(self):
        if not (self.last and self.last.get("is_error")): return False
        for ev in reversed(list(self.events)[-6:]):
            if ev.get("kind") == "error":
                return "session not found" in str(ev.get("text") or "").lower()
            if ev.get("kind") == "user":
                break
        return False
    def _acp_prepare(self, client):
        """Ensure an active ACP session (new or resumed) and sync model/effort/mode."""
        if self._acp_session_lost():
            self._acp_sid = self._acp_model = self._acp_mode = ""
        loaded = getattr(client, "_acp_sid", None)
        if not self._acp_sid or (self.cid and self._acp_sid != self.cid) or (loaded is not None and loaded != self._acp_sid):
            res = client.resume_session(self.cid, self.cwd) if self.cid else client.new_session(self.cwd)
            sid = str(res.get("sessionId") or self.cid or "")
            if not sid:
                raise RuntimeError("Antigravity ACP did not return a sessionId")
            self._acp_sid = client._acp_sid = sid
            self._note_cid(sid)
            if (res.get("models") or {}).get("currentModelId"):
                self._acp_model = self.live_model = str(res["models"]["currentModelId"])
            if (res.get("modes") or {}).get("currentModeId"):
                self._acp_mode = str(res["modes"]["currentModeId"])
        slug, effort = self._effective_model_effort()
        want_model = B.acp_model_id(slug, effort)
        if want_model and self._acp_model != want_model:
            client.set_model(self._acp_sid, slug, effort)
            self._acp_model = self.live_model = want_model
        want_mode = B.acp_mode_id(self.mode)
        if self._acp_mode != want_mode:
            client.set_mode(self._acp_sid, self.mode)
            self._acp_mode = want_mode
        self.ready.set()
    def _connect(self, argv, proc=None, spawn=None, env=None, attached=False):
        self._intentional_close, self.death = False, None
        self._cum = {} if proc is None else None
        self._client_generation += 1
        generation = self._client_generation
        use_acp = "acp" in (argv or ()) and "--print=" not in (argv or ())
        def callback(event):
            frame = event.pop("_hs", None)
            with self.life:
                if generation == self._client_generation and not self.retired:
                    self._hs, self._hs_thread = frame, threading.get_ident()
                    try:
                        (self._handle_acp if use_acp else self._handle)(event)
                    finally:
                        self._hs = None
        def exited(why):
            if not self._stopping_turn():
                deaths.err_tail(c.proc).done.wait(1)
            with self.life:
                if generation != self._client_generation or self._intentional_close or self.retired: return
                if self._stopping_turn():
                    self._stop_request["done"].set()
                    return
                p = c.proc
                rec = deaths.unasked(self, p)
                if self.busy:
                    if rec and deaths.turn_limit(deaths.err_tail(p).lines):
                        self._finish("interrupted")
                    else:
                        his = ""
                        if self.current:
                            from . import prompt_from
                            m = prompt_from._from_text(self.current)
                            his = m.get("shown") or self.current if m.get("by") not in prompt_from.MACHINE else ""
                        self._put({"kind": "error", "text": why, **({"unsent": his} if his else {})})
                        self._finish("failed")
                self.ready.clear()
                if rec:
                    threading.Thread(target=deaths.bridge_died, args=(self, p, rec), daemon=True).start()
        def notice(text):
            with self.life:
                if generation == self._client_generation and not self.retired:
                    if not (text or "").strip().startswith(("Antigravity CLI", "Loaded ", "Logging to", "Checking for updates")):
                        self._put({"kind": "stderr", "text": text})
        cls = B.AcpClient if use_acp else B.Client
        kw = {"attached": attached} if use_acp else {}
        c = cls(argv, self.cwd, callback, exited, notice, proc=proc, spawn=spawn, env=env, **kw)
        if use_acp and not attached:
            c._acp_sid = ""
        c.reconnect = lambda p: A._keeper_reconnect(self, p)
        self.client, self.proc, self._active_argv = c, c.proc, argv
        self.procs.append(c.proc)
        A._register(c.proc, self.key)
        c.start()
        if not use_acp or attached:
            self.ready.set()
        return c
    def _host_record(self, p):
        rec = super()._host_record(p)
        if getattr(self.client, "is_acp", False) is True:
            rec.update(acp_sid=self._acp_sid, acp_model=self._acp_model, acp_mode=self._acp_mode,
                       prompt_rid=self._prompt_rid, perms=self.perms)
        return rec
    def _reattach(self, entry, since, meta):
        try:
            proc = A._keeper_attach(self.key, entry, since)
        except Exception as e:
            self._put({"kind": "notice", "ephemeral": True,
                       "text": f"could not reattach to the running Antigravity process: {e}"}, persist=False)
            return False
        h = meta.get("host") or {}
        with self.life:
            self._connect([str(a) for a in entry.get("argv") or []], proc, attached=True)
            if getattr(self.client, "is_acp", False) is True:
                self._acp_sid = self.client._acp_sid = str(h.get("acp_sid") or self.cid or "")
                self._acp_model, self._acp_mode = str(h.get("acp_model") or ""), str(h.get("acp_mode") or "")
                self._prompt_rid = h.get("prompt_rid")
                self.perms.update(h.get("perms") or {})
            self.pending.extend((str(t), list(ss or [])) for t, ss in h.get("pending") or [])
            user = A._keeper_dangling(self.events)
            if user is not None:
                self._begin_turn()
                self.in_flight, self.current = True, str(user.get("text") or "")
                self.started_turn = float(user.get("t") or time.time())
                self._blocks, self._turn_usage = {}, None
                rows = list(self.events)
                self._emitted_text = any(ev.get("kind") == "text" for ev in rows[rows.index(user):])
            self.hibernated, self.active = False, time.time()
        self._put({"kind": "proc", "ephemeral": True,
                   "text": f"server restarted; reattached to the running Antigravity process (pid {proc.cli_pid}). Nothing was interrupted or resumed."},
                  persist=False)
        if proc.gap:
            self._put({"kind": "notice", "ephemeral": True,
                       "text": "some output from while the server was down was too old to replay here"}, persist=False)
        return True

    # ---- sending -------------------------------------------------------
    def send(self, prompt, shots=None):
        with self.life:
            if self.retired:
                raise RuntimeError("this session has ended")
            if len(self.pending) >= A.MAX_QUEUE:
                raise RuntimeError("the message queue is full")
            if not self._is_non_owner_account():
                try:
                    from panes import project_choke as PC
                    if PC.is_owner_direct(self, prompt): self._choke_hold_until, ch = 0.0, None
                    else: ch = PC.choke_for(self.key, title=self.name or self.title, project=self.pid)
                except Exception: ch = None
                if ch:
                    if ch["gear"] == "red":      # raised, never dropped: his composer shows it unsent, a completion stays in its outbox
                        raise ValueError(PC.block_notice(ch))
                    cd, last_t, now_t = ch.get("turn_cooldown_orange_s") or 0, getattr(self, "_choke_turn_at", 0.0), time.time()
                    hold = last_t + cd - now_t if ch["gear"] == "orange" and cd > 0 and last_t and not str(prompt or "").lstrip().startswith("/") else 0
                    if hold > 0:                 # queued, never dropped: _schedule holds it until the cooldown ends
                        self._choke_hold_until = now_t + hold
                        self._put({"kind": "notice", "text": f"Project choke (ORANGE) cooldown for {ch['rule_name']}: queued, sends in {max(1, round(hold))}s ({ch['reason']})."})
                        t = threading.Timer(hold + 0.05, self._schedule, kwargs={"locked": False}); t.daemon = True; t.start()
                    self._choke_turn_at = now_t + max(0.0, hold)
            if not self.in_flight:
                from . import memqueue
                if memqueue.hold(self, prompt, shots):
                    return
            self.pending.append((prompt, list(shots or [])))
            if not self.in_flight and C._is_worker(self) and not str(prompt or "").lstrip().startswith("/"):
                self._maybe_auto_compact(prompt=prompt)
            if self.in_flight and getattr(self.client, "is_acp", False) is True and getattr(self, "_held_final_at", 0.0):
                self._release_held_acp("(background task stopped for new message)")
                return
            if not self.in_flight:
                self.stopped_by_user = False
            elif A._is_keeper(self.proc):
                self.save_meta()
            self.active = self.touched = time.time()
            if not self.title:
                self.title = A._title(prompt) or "screenshot"
            self._schedule()
    def _schedule(self, locked=True):
        if not locked:
            with self.life: return self._schedule()
        if self.in_flight or self._launching or not self.pending or self.retired or (
                getattr(self, "_choke_hold_until", 0) > time.time()
                and not getattr(self, "_stale_retry_pending", False)
                and not self.pending[0][0].lstrip().startswith("/")):
            return
        self._launching, self.started_turn = True, time.time()
        threading.Thread(target=self._dispatch_turn, daemon=True).start()
        self.bump()
    def _compose_message(self, prompt, all_shots, reader_requested, is_acp):
        once, preamble = (not self.cid or self._preamble_due is True), []
        if once:
            from panes.agent_policy import SERVER_PERMISSION, QUIET_TURN_RULE
            from panes import delegation as _del
            pol = [] if _native_agents_has_server_policy(self.cwd) else ["[Workbench server policy] " + SERVER_PERMISSION]
            if not _del.is_review_session(self):
                pol.append(QUIET_TURN_RULE)
            if pol:
                preamble.append("\n".join(pol))
            if not self.ghost:
                preamble.append(self._rules_text())
        try:
            from panes import delegation
            preamble.append(delegation.at_spawn(self) if once else delegation.catch_up(self))
        except Exception:
            pass
        preamble.append(self._preference_text(prompt))
        if not prompt.lstrip().startswith("/"):
            self._resolve_pending_checkpoint()
            preamble.append(self._kept_text())
        preamble.append(self._ledger_text())
        if self.board:
            preamble.append(self._board_text())
        if self.bridge:
            preamble.append(self._bridge_text())
        visual = self._bridge_visual(reader_requested)
        if visual:
            preamble.append(visual["text"])
        if self.ghost and once:
            from panes import ghost
            preamble.append(ghost.SYSTEM)
        preamble.append(f"[Workbench session] provider=google; session_id={self.cid or '(pending)'}; pane_key={self.key}.")
        if getattr(self, "_profile_continuity_note", ""):
            preamble.append(self._profile_continuity_note)
        note, images = self._queue_note(), (None if is_acp else shots_text(all_shots))
        return "\n\n".join([p for p in preamble if p] + [n for n in (note, images, prompt) if n]), visual
    def _dispatch_turn(self):
        prompt, serial = "", None
        try:
            self.ensure()
            cev = getattr(self, "_acp_cancel_done", None)
            if cev is not None:
                cev.wait(2.0)
            with self.life:
                self._completion_transport()
                retrying = bool(getattr(self, "_stale_retry_pending", False))
                self._stale_retry_pending = False
                if self.retired or self.stopped_by_user:
                    self._launching = self.stopped_by_user = False
                    self.bump()
                    return
                if not self.pending:
                    self._launching = False
                    self.bump()
                    return
                if retrying:
                    parts = [self.pending.popleft()]
                else:
                    self._stale_retry_count = 0
                    slash = [t.lstrip().startswith("/") for t, _ in self.pending]      # a slash command goes alone, as turns._drain
                    parts = [self.pending.popleft() for _ in range(1 if slash[0] else next((i for i, x in enumerate(slash) if x), len(slash)))]
                from panes._agent import precold as P
                if any(p[0].strip() == P.AGY_WARMUP for p in parts):
                    real_parts = [p for p in parts if p[0].strip() != P.AGY_WARMUP]
                    if real_parts:
                        parts = real_parts
                        self._quiet_sends = [q for q in (getattr(self, "_quiet_sends", ()) or ()) if q != P.AGY_WARMUP]
                        warm = False
                    else:
                        warm = bool(self.cid)
                else:
                    warm = False
                compact = not warm and parts[0][0].strip().startswith("/compact") and bool(self.cid)
                prompt = "\n\n".join(t for t, _ in parts if t.strip())
                all_shots = [s for _, shots in parts for s in shots]
                client = self.client
                is_acp = getattr(client, "is_acp", False) is True
                if compact or warm:
                    message, visual, sent_once = prompt.strip(), None, False
                else:
                    message, visual = self._compose_message(prompt, all_shots, any(s.get("reader_page") for s in all_shots), is_acp)
                    sent_once = True
                if not retrying:
                    self._put({"kind": "user", "text": prompt, "model": self.model, "mode": self.mode, "joined": len(parts),
                               "shots": [{k: v for k, v in s.items() if k != "file"} for s in all_shots if not s.get("reader_page")]})
                self.in_flight, self._launching = True, False
                self._begin_turn()
                serial, self.current = self._turn_serial, prompt
                self._turn_shots = list(all_shots)
                self._turn_had_preamble = bool(sent_once and (not self.cid or self._preamble_due is True))
                self._blocks, self._emitted_text = {}, False
                self._turn_known, self._turn_usage = self._cum is not None, dict(self._cum or {})
                self._compacting, self._warming, self._cache_first = compact, warm, None
                self._acp_text_buf = self._acp_think_buf = ""
                self._acp_tools_seen, self._acp_tools_done, self._acp_tool_order, self._acp_tool_seq, self._acp_turn_spend = set(), set(), {}, 0, None
                self._held_shown, self._held_texts, self._held_pos, self._held_final_at = set(), set(), self._transcript_size(), 0.0
                self._step_at = time.time()
                self.save_meta()
                if is_acp:
                    blocks = [] if (compact or warm) else acp_image_blocks(
                        all_shots, visual_path=(visual.get("path") if isinstance(visual, dict) else None))
                    if message:
                        blocks.append({"type": "text", "text": message})
                    self._prompt_rid = client.send_prompt(self._acp_sid, blocks)
                else:
                    client.write(message)
                threading.Thread(target=self._watch_held, args=(serial,), daemon=True).start()
                if sent_once:
                    self._preamble_due, self._profile_continuity_note = False, ""
                self._completion_dispatched()
        except Exception as e:
            with self.life:
                if self.retired or (serial is not None and serial != self._turn_serial):
                    return
                if self._stopping_turn():
                    self._stop_failed(self._stop_request, str(e))
                    self._stop_request["done"].set()
                    return
                if self.pending:
                    prompt = "\n\n".join([prompt] * bool(prompt) + [t for t, _ in self.pending])
                    self.pending.clear()
                self._stale_retry_pending = False
                if self.client:
                    self.kill()
                self._launching = self.in_flight = False
                self._put({"kind": "error", "text": str(e), "unsent": prompt})
                self._finish("failed")
    def _drop_mismatched_client(self):
        """Kill an idle client whose profile/argv no longer matches current settings or lend grant."""
        proc = getattr(self.client, "proc", None)
        if self.busy or proc is None or proc.poll() is not None:
            return False
        if not self._effective_guest():
            try:
                if self._running_app_dir() == self._guest_app_dir():
                    return False
            except Exception:
                return False
            self._kill()
            return True
        try:
            if not self._relaunch(self.argv()):
                return False
        except Exception:
            if not (self._running_app_dir() in (None, "", "antigravity-cli") and not self._guest_lent()):
                return False
        self._kill()
        return True
    def _maybe_auto_compact(self, *, defer_worker=False, prompt=None):
        limit = C.effective(self)
        if not (limit and self.ctx_used >= limit and self.cid and not self.ctx_est) or any(t.lstrip().startswith("/compact") for t, _ in self.pending):
            return False
        if prompt is not None and str(prompt).strip() == __import__("panes._agent.precold", fromlist=["AGY_WARMUP"]).AGY_WARMUP:
            return False
        if defer_worker and C._is_worker(self) and not any(not t.lstrip().startswith("/") for t, _ in self.pending):
            return False
        self._put({"kind": "notice", "text": f"Auto-compacting: context {self.ctx_used:,} of the {limit:,} limit."})
        self.pending.appendleft(("/compact", []))
        return True
    def _finish(self, status):
        with self.life:
            if not (self.in_flight or self._launching):
                return
            self.dur_ms += int(max(0, time.time() - (self.started_turn or time.time())) * 1000)
            self.turns += 1
            self.in_flight = self._launching = self.interrupting = self.stopped_by_user = False
            self.current = self._prompt_rid = None
            self._turn_shots, self._turn_had_preamble = (), False
            if status in ("completed", "interrupted"):
                self._stale_retry_count = 0
            self.live.clear()
            self.live_think.clear()
            self._active_tools.clear(); self._acp_tool_order.clear()
            getattr(self, "_active_tool_names", {}).clear()
            self.active = time.time()
            ev = {"kind": "result", "is_error": status == "failed", "provider": "google",
                  "model": B.model_slug(self.model), "ctx_used": self.ctx_used, "ctx_window": self.window(),
                  "interrupted": status == "interrupted", "turns": self.turns,
                  "duration_ms": int((time.time() - (self.started_turn or time.time())) * 1000)}
            if self._acp_turn_spend is not None:
                spent, self._acp_turn_spend = dict(self._acp_turn_spend), None
            else:
                spent = turn_spend(self._turn_usage if self._turn_known else None, self._cum)
            self._turn_known, self._turn_usage = False, None
            for k in ("tok_in", "tok_out", "cache_read", "cache_write", "reasoning_out"):
                ev[k] = spent.get(k, 0)
                self.tok[k] = self.tok.get(k, 0) + spent.get(k, 0)
            if self._cache_first is not None:
                ev["first_in"], ev["first_cr"] = self._cache_first["in"], self._cache_first["cr"]
            self._cache_first = None
            self.last = ev
            self._put(ev)
            if status == "completed" and any(spent.values()):
                self._record_usage(spent)
            was_compact, self._compacting = self._compacting, False
            was_warm, self._warming = self._warming, False
            if status == "completed" and not was_compact and any(spent.values()):
                if not self.cache_at or self.cache_at < (self.started_turn or 0):
                    self.cache_at, self.cache_ttl = time.time(), self._agy_ttl(spent)
            if status == "completed" and was_compact:
                if not self._compact_id and not self.ctx_est:
                    pre = int(self.ctx_used or 0)
                    post = int(spent.get("tok_out") or 0)
                    self.ctx_used = post + COMPACT_FLOOR
                    cid = "cmp-%d" % self.total
                    self._put({"kind": "compact", "id": cid, "pre": pre, "post": post, "ctx_after": self.ctx_used})
                    self._compact_id = cid
                self.ctx_est = self._preamble_due = True
                if not self.keep_pending:
                    self._keep_boundary(self._compact_id)
                self._compact_id = None
                self._resolve_pending_checkpoint()
            elif status == "completed":
                self._resolve_pending_checkpoint()
                if not was_warm:
                    self._maybe_auto_compact(defer_worker=True)
            if not self.pending and self.client:
                self._drop_mismatched_client()
            self.save_meta()
            self._schedule()
    def _record_usage(self, spent):
        try:
            from panes import gemini_usage
            gid, boxed = self._effective_guest(), self._guest_boxed()
            ran_dir = self._running_app_dir()
            if gid and not boxed:
                acct, app_dir, lent_to = ("default", "antigravity-cli", str(gid)) if ran_dir in (None, "antigravity-cli") else (str(gid), ran_dir, None)
            elif gid:
                acct, app_dir, lent_to = str(gid), guest_app_data_dir(gid) or "antigravity-cli", None
            elif ran_dir and ran_dir != "antigravity-cli":
                acct, app_dir, lent_to = ran_dir.removeprefix("antigravity-cli-") or "default", ran_dir, None
            else:
                acct, app_dir, lent_to = "default", "antigravity-cli", None
            wname, proj = self._usage_meta()
            slug = B.model_slug(self.model)
            try:
                gemini_usage.record(slug, spent, pane_key=self.key, worker_name=wname, project=proj,
                                    account=acct, app_data_dir=app_dir or "antigravity-cli",
                                    **({"lent_to": lent_to} if lent_to else {}))
            except TypeError:
                if not gid:
                    gemini_usage.record(slug, spent)
        except Exception:
            pass
    def _note_cid(self, cid):
        if cid:
            self.cid = self.sid = cid
            if not self._guest_boxed():
                try: self.active_profile_dir = self._running_app_dir() or "antigravity-cli"
                except Exception: pass

    # ---- ACP event handling --------------------------------------------
    def _flush_acp(self, which):
        if which == "think":
            text, self._acp_think_buf, self.live_think[""] = self._acp_think_buf.strip(), "", ""
            if text:
                self._put({"kind": "thinking", "text": text[:A.MAX_TEXT]})
        else:
            text, self._acp_text_buf, self.live[""] = self._acp_text_buf.strip(), "", ""
            if text and text not in (self._held_texts or ()):
                self._put({"kind": "text", "text": A.clip_text(text)})
                self._emitted_text = True
    def _note_speed(self, kind, event):
        if self.in_flight:
            try:
                from panes import model_speed
                model_speed.note_agy(self, kind, event)
            except Exception:
                pass
    def _acp_usage_dict(self, u):
        if not isinstance(u, dict):
            return None
        return {
            "tok_in": _int_of(u, "inputTokens", "input_tokens"),
            "tok_out": _int_of(u, "outputTokens", "output_tokens"),
            "cache_read": _int_of(u, "cachedReadTokens", "cache_read_tokens"),
            "cache_write": _int_of(u, "cachedWriteTokens", "cache_write_tokens"),
            "reasoning_out": _int_of(u, "thoughtTokens", "thinking_tokens"),
        }
    def _handle_acp(self, msg):
        if "id" in msg and "method" in msg:
            rid, method, p = msg["id"], msg.get("method") or "", msg.get("params") or {}
            if method == "session/request_permission":
                tc, opts = p.get("toolCall") or {}, p.get("options") or []
                if self.mode == "bypassPermissions" and self.client:
                    self.client.reply(rid, {"outcome": {"outcome": "selected", "optionId": _pick_acp_option(opts, "allow")}})
                    return
                key, tool = str(rid), str(tc.get("name") or tc.get("kind") or "Tool")
                self.perms[key] = {"id": key, "rid": rid, "tool": tool, "options": opts, "acp": True}
                self._put({"kind": "permission", "id": key, "tool": tool,
                           "allow_session": any(o.get("kind") == "allow_always" for o in opts),
                           "input": json.dumps(tc.get("rawInput") or tc.get("args") or {}, ensure_ascii=False),
                           "summary": str(tc.get("title") or tool)[:400]})
                if A._is_keeper(self.proc):
                    self.save_meta()
            elif self.client:
                self.client.reply_error(rid, -32601, f"Unsupported ACP request: {method}")
            return
        if "id" in msg and "method" not in msg:
            rid, res = msg["id"], msg.get("result") or {}
            if rid is not None and rid == getattr(self, "_acp_cancel_rid", None):
                ev = getattr(self, "_acp_cancel_done", None)
                self._acp_cancel_rid = self._acp_cancel_done = None
                if ev is not None: ev.set()
                return
            if not (rid == self._prompt_rid or (self._prompt_rid is None and self.in_flight and ("stopReason" in res or "error" in msg))):
                return
            self._prompt_rid = None
            spent = self._acp_usage_dict(res.get("usage"))
            if self._stopping_turn():
                if spent:
                    self._acp_turn_spend = spent
                self._stop_ack(completed=True)
                return
            if not self.in_flight:
                return
            self._flush_acp("think")
            stale_err = self._acp_text_buf.strip() if _is_stale_executor_error(self._acp_text_buf) else ""
            if stale_err:
                self._acp_text_buf = self.live[""] = ""
                self._handle_stale_acp_executor(stale_err)
                return
            self._flush_acp("text")
            if "error" in msg:
                err = msg["error"]
                err_txt = str((err.get("message") if isinstance(err, dict) else err) or "Antigravity turn failed")
                if "session not found" in err_txt.lower():
                    self._acp_sid = self._acp_model = self._acp_mode = ""
                    if self.client is not None:
                        self.client._acp_sid = ""
                self._note_speed("result", {"event": "result", "result": {"status": "ERROR"}})
                self._put({"kind": "error", "text": err_txt})
                self._finish("failed")
                return
            if spent:
                self._acp_turn_spend = spent
                self._cache_last = {"in": spent["tok_in"], "cr": spent["cache_read"], "cw": spent["cache_write"], "out": spent["tok_out"]}
                if self._cache_first is None:
                    self._cache_first = {"in": spent["tok_in"], "cr": spent["cache_read"]}
                self.cache_at, self.cache_ttl = time.time(), self._agy_ttl(spent)
                self._note_speed("step_update", {"event": "step_update", "step_update": {
                    "step_type": "agent_response", "state": "DONE", "usage": {
                        "input_tokens": spent["tok_in"], "output_tokens": spent["tok_out"],
                        "thinking_tokens": spent["reasoning_out"], "cache_read_tokens": spent["cache_read"]}}})
            self._note_speed("result", {"event": "result", "result": {"status": "SUCCESS"}})
            self._finish("interrupted" if (str(res.get("stopReason") or "") == "cancelled" or self.interrupting) else "completed")
            return
        if msg.get("method") != "session/update":
            return
        p = msg.get("params") or {}
        if p.get("sessionId") and self._acp_sid and p["sessionId"] != self._acp_sid:
            return
        u = p.get("update") or {}
        ut = u.get("sessionUpdate") or ""
        if ut == "usage_update":
            used, size = int(u.get("used") or 0), int(u.get("size") or 0)
            if size > 0:
                self.ctx_window = size
            if used > 0 and not self._compacting:
                self.ctx_used, self.ctx_meas, self.ctx_est = used, True, False
                self.cache_at, self.cache_ttl = time.time(), self._agy_ttl()
            elif used > 0:
                self.cache_at, self.cache_ttl = time.time(), self._agy_ttl()
            self.bump()
        elif ut == "session_info_update" and u.get("title") and not self.title:
            self.title = str(u["title"])[:80]
        elif ut == "current_mode_update" and u.get("currentModeId"):
            self._acp_mode = str(u["currentModeId"])
        elif self._stopping_turn() or not self.in_flight:
            return
        elif ut == "agent_thought_chunk":
            self._step_at = time.time()
            delta = _acp_chunk_text(u)
            if delta:
                self.live_think[""] = self.live_think.get("", "") + delta
                self._acp_think_buf += delta
                if _degenerate_tail(self._acp_think_buf): return self._abort_degenerate_acp("think")
                self._note_speed("step_update", {"event": "step_update", "step_update": {"step_type": "thinking", "state": "ACTIVE", "text_delta": delta}})
                self.bump()
        elif ut == "agent_message_chunk":
            self._step_at = time.time()
            if self._acp_think_buf:
                self._flush_acp("think")
            delta = _acp_chunk_text(u)
            if delta:
                self.live[""] = self.live.get("", "") + delta
                self._acp_text_buf += delta
                if _degenerate_tail(self._acp_text_buf): return self._abort_degenerate_acp("text")
                self._note_speed("step_update", {"event": "step_update", "step_update": {"step_type": "agent_response", "state": "ACTIVE", "text_delta": delta}})
                self.bump()
        elif ut in ("tool_call", "tool_call_update"):
            self._step_at = time.time()
            tid, name, status = str(u.get("toolCallId") or ""), str(u.get("name") or u.get("kind") or "tool"), str(u.get("status") or "").lower()
            if tid and tid not in self._acp_tools_seen:
                self._flush_acp("think")
                self._flush_acp("text")
                self._acp_tools_seen.add(tid)
                self._acp_tool_seq = getattr(self, "_acp_tool_seq", 0) + 1
                self._acp_tool_order[tid] = self._acp_tool_seq
                self._active_tools.add(tid)
                if hasattr(self, "_active_tool_names"):
                    self._active_tool_names[tid] = name.replace("_", " ").strip()[:40]
                self._put({"kind": "tool", "id": tid, "name": name, "input": u.get("rawInput") or u.get("args") or {},
                           "summary": str(u.get("title") or name)[:200]})
                self._note_speed("step_update", {"event": "step_update", "step_update": {"step_type": name, "state": "ACTIVE"}})
            if status in ("completed", "failed", "error", "cancelled", "denied"):
                done_set = self._acp_tools_done if isinstance(getattr(self, "_acp_tools_done", None), set) else None
                if tid and done_set is not None:
                    if tid in done_set:
                        self.bump(); return
                    done_set.add(tid)
                self._active_tools.discard(tid); self._acp_tool_order.pop(tid, None)
                if hasattr(self, "_active_tool_names"):
                    self._active_tool_names.pop(tid, None)
                self._put({"kind": "tool_result", "id": tid, "text": A.clip_text(_acp_tool_output(u)), "is_error": status in ("failed", "error")})
                self._note_speed("step_update", {"event": "step_update", "step_update": {"step_type": name, "state": "DONE"}})
            self.bump()

    # ---- legacy stream-json event handling -----------------------------
    def _handle(self, event):
        kind = event.get("event")
        if kind in ("step_update", "result"):
            self._note_speed(kind, event)
        if self._stopping_turn() and kind != "init":
            if kind == "result":
                self._stop_request["result"] = event.get("result") or {}
                self._note_cid(self._stop_request["result"].get("conversation_id") or self.cid)
                self._stop_ack(completed=True)
            return
        if kind in ("result", "step_update") and not self.in_flight:
            return
        if kind == "init":
            info = event.get("init") or {}
            self._note_cid(event.get("conversation_id") or self.cid)
            self.live_model, self.tools = info.get("model") or self.live_model, list(info.get("tools") or [])[:200]
            self.ready.set()
            self.bump()
        elif kind == "step_update":
            self._step(event.get("step_update") or {})
        elif kind == "result":
            r = event.get("result") or {}
            self._note_cid(r.get("conversation_id") or self.cid)
            self._usage(r.get("usage"))
            if self._blocks:
                rem = "".join(self._blocks.values()).strip()
                self._blocks.clear()
                self.live[""] = ""
                if rem:
                    self._put({"kind": "text", "text": A.clip_text(rem)})
                    self._emitted_text = True
            elif r.get("response") and not self._emitted_text and str(r.get("response") or "").strip():
                self._put({"kind": "text", "text": A.clip_text(str(r["response"]).strip())})
                self._emitted_text = True
            if r.get("status") == "ERROR":
                self._put({"kind": "error", "text": r.get("error") or "Antigravity turn failed"})
                self._finish("failed")
            else:
                self._finish("interrupted" if self.interrupting else "completed")
    def _step(self, su):
        stype, state, idx = su.get("step_type") or "", su.get("state"), su.get("step_index")
        if stype not in ("user_input", "agent_response"):
            if state == "DONE":
                self._active_tools.discard(str(idx))
                getattr(self, "_active_tool_names", {}).pop(str(idx), None)
            else:
                self._active_tools.add(str(idx))
                if (hasattr(self, "_active_tool_names") and stype not in ("checkpoint", "system_message")
                        and "thinking" not in stype and "reasoning" not in stype):
                    self._active_tool_names[str(idx)] = stype.replace("_", " ").strip()[:40]
        delta, self._step_at = su.get("text_delta") or "", time.time()
        if isinstance(idx, int):
            self._step_hi = max(self._step_hi, idx)
        self._request_usage(stype, su.get("usage"), done=(state == "DONE"))
        if stype == "checkpoint":
            if state == "DONE":
                self._on_checkpoint(su)
            self.bump()
        elif stype in ("user_input", "system_message"): return
        elif idx in self._held_shown: self._blocks.pop(idx, None); self.bump()
        elif stype == "agent_response":
            if delta and self.live_think.get(""): self.live_think[""] = ""
            self.live[""] = self.live.get("", "") + delta
            self._blocks[idx] = self._blocks.get(idx, "") + delta
            if state == "DONE":
                text, self.live[""] = self._blocks.pop(idx, "").strip(), ""
                if text: self._put({"kind": "text", "text": A.clip_text(text)}); self._emitted_text = True
            self.bump()
        elif "thinking" in stype or "reasoning" in stype:
            t_delta = delta or su.get("thinking_delta") or su.get("thought_delta") or ""
            if not t_delta:
                full, prev = str(su.get("text") or su.get("thinking") or su.get("thought") or ""), self._blocks.get(idx, "")
                t_delta = full[len(prev):] if (full and full.startswith(prev)) else (full if (full and not prev) else "")
            if t_delta:
                self.live_think[""] = self.live_think.get("", "") + t_delta
                self._blocks[idx] = self._blocks.get(idx, "") + t_delta
            if state == "DONE":
                text, self.live_think[""] = self._blocks.pop(idx, "").strip(), ""
                if text: self._put({"kind": "thinking", "text": text[:A.MAX_TEXT]})
            self.bump()
        elif state == "DONE":
            label, summary = stype.replace("_", " ").strip() or "step", (su.get("text") or delta or "").strip()
            self._put({"kind": "notice", "text": (label + (": " + summary if summary else ""))[:600]})
        else: self.bump()
    def _transcript_size(self):
        try: return transcript_path(self.cid, self._running_app_dir()).stat().st_size if self.cid else 0
        except OSError: return 0
    def _cli_has_children(self):
        pid = getattr(self.proc, "cli_pid", None) or getattr(self.proc, "pid", None)
        if not pid: return True
        try: import psutil; from panes._procs import owned_descendants; return bool(owned_descendants(psutil.Process(int(pid))))
        except Exception: return False
    def _release_held_acp(self, reason):
        for tid in list(self._active_tools):
            self._active_tools.discard(tid); self._acp_tool_order.pop(tid, None)
            getattr(self, "_active_tool_names", {}).pop(tid, None)
            self._put({"kind": "tool_result", "id": tid, "text": reason, "is_error": False})
        if self.client and self._acp_sid:
            self._acp_cancel_rid, self._acp_cancel_done = self._prompt_rid, threading.Event()
            try: self.client.cancel(self._acp_sid)
            except Exception: self._acp_cancel_rid = self._acp_cancel_done = None
        self._held_final_at = 0.0; self._finish("completed")
    def _abort_degenerate_acp(self, which):
        attr = "_acp_think_buf" if which == "think" else "_acp_text_buf"
        buf = getattr(self, attr, "")
        setattr(self, attr, buf.rstrip("\r\n\t \u200b" + (buf[-1] if buf else "")))
        self._flush_acp(which)
        if self.client and self._acp_sid:
            self._acp_cancel_rid, self._acp_cancel_done = self._prompt_rid, threading.Event()
            try: self.client.cancel(self._acp_sid)
            except Exception: self._acp_cancel_rid = self._acp_cancel_done = None
        self._put({"kind": "notice", "text": "Stopped runaway Gemini repetition loop (saved quota and unblocked chat)."})
        self._finish("interrupted")
    def _handle_stale_acp_executor(self, err_text):
        retry_prompt = self.current
        retry_shots = list(getattr(self, "_turn_shots", ()) or ())
        had_preamble = bool(getattr(self, "_turn_had_preamble", False))
        can_retry = (not self.interrupting and not self.retired
                     and getattr(self, "_stale_retry_count", 0) < 1
                     and retry_prompt is not None and bool(retry_prompt or retry_shots))
        self._kill()
        self.live.clear(); self.live_think.clear()
        self._acp_turn_spend = self._cache_first = None
        self._compacting = self._warming = False
        self._turn_shots, self._turn_had_preamble = (), False
        if can_retry:
            self.current = None
            if had_preamble:
                self._preamble_due = True
            self._stale_retry_count = getattr(self, "_stale_retry_count", 0) + 1
            self._stale_retry_pending = True
            self.pending.appendleft((retry_prompt, retry_shots))
            self._put({"kind": "notice", "text": "Recycled stale Antigravity ACP subprocess after executor error; retrying once."})
            self.save_meta()
            self._schedule()
            return
        self.in_flight = True
        self._note_speed("result", {"event": "result", "result": {"status": "ERROR"}})
        self._put({"kind": "error", "text": err_text})
        self._finish("failed")
    def _held_answers(self):
        now = time.time()
        is_acp = getattr(self.client, "is_acp", False) is True
        idle_stall = is_acp and not self._active_tools and now - self._step_at >= 180.0
        if not self.in_flight or self._held_pos is None or not self.cid or (not self._active_tools and not idle_stall) or now - self._step_at < HELD_AFTER: return
        try:
            with open(transcript_path(self.cid, self._running_app_dir()), "rb") as f:
                if self._held_pos > os.fstat(f.fileno()).st_size: self._held_pos = 0
                f.seek(self._held_pos); chunk = f.read()
        except OSError: chunk = b""
        end = chunk.rfind(b"\n") + 1
        self._held_pos += end
        for line in chunk[:end].splitlines():
            try: row = json.loads(line)
            except ValueError: continue
            idx, text = row.get("step_index"), str(row.get("content") or "").strip()
            if (row.get("type") == "PLANNER_RESPONSE" and row.get("status") == "DONE" and text
                    and isinstance(idx, int) and (is_acp or idx > self._step_hi) and idx not in self._held_shown):
                self._held_shown.add(idx)
                if isinstance(self._held_texts, set): self._held_texts.add(text)
                if is_acp and self._acp_think_buf: self._flush_acp("think")
                if is_acp: self._acp_text_buf = self.live[""] = ""
                self._put({"kind": "text", "text": A.clip_text(text)}); self._emitted_text = True
                if is_acp and not row.get("tool_calls"): self._held_final_at = now
        if not (is_acp and self._held_final_at): return
        if self.pending: return self._release_held_acp("(background task stopped for new message)")
        quiet = min(now - self._held_final_at, now - self._step_at)
        abandoned = all(self._acp_tool_order.get(t, 0) < self._acp_tool_seq for t in self._active_tools)
        if quiet >= 10.0 and not self._cli_has_children(): self._release_held_acp("(background task exited)")
        elif quiet >= 10.0 and abandoned: self._release_held_acp("(background task abandoned after reply)")
        elif quiet >= 30.0: self._release_held_acp("(background task stopped after reply)")
    def _watch_held(self, serial):
        while True:
            time.sleep(HELD_POLL)
            with self.life:
                if self.retired or serial != self._turn_serial or not self.in_flight: return
                try: self._held_answers()
                except Exception: pass
    def _usage(self, u):
        if isinstance(u, dict):
            self._cum = {"tok_in": _int_of(u, "input_tokens"), "tok_out": _int_of(u, "output_tokens"),
                         "reasoning_out": _int_of(u, "thinking_tokens"),
                         "cache_read": _int_of(u, "cache_read_tokens"), "cache_write": 0}
            self.bump()
    def _request_usage(self, stype, u, done=False):
        if not isinstance(u, dict): return
        if stype == "checkpoint":
            pre, post = int(self.ctx_used or 0), _int_of(u, "output_tokens")
            self.ctx_used, self.ctx_est, self._preamble_due = post + COMPACT_FLOOR, True, True
            if done and post:
                cid = "cmp-%d" % self.total
                self._put({"kind": "compact", "id": cid, "pre": pre, "post": post, "ctx_after": self.ctx_used})
                self._compact_id = cid
        else:
            ti, cr, to = _int_of(u, "input_tokens"), _int_of(u, "cache_read_tokens"), _int_of(u, "output_tokens")
            if ti + cr + to:
                self.ctx_used, self.ctx_meas, self.ctx_est = ti + cr + to, True, False
                self.cache_at, self.cache_ttl = time.time(), self._agy_ttl(u)
                self._cache_last = {"in": ti, "cr": cr, "cw": 0, "out": to}
                if self._cache_first is None: self._cache_first = {"in": ti, "cr": cr}
        self.bump()
    def _checkpoint_rows(self):
        if not self.cid: return []
        try: app_dir = self._running_app_dir()
        except Exception: app_dir = None
        out = []
        try:
            with open(transcript_path(self.cid, app_dir), "rb") as f:
                for raw in f:
                    if b'"CHECKPOINT"' not in raw: continue
                    try: row = json.loads(raw)
                    except ValueError: continue
                    txt = str(row.get("content") or "").strip() if isinstance(row, dict) else ""
                    if txt and row.get("type") == "CHECKPOINT": out.append((row.get("step_index"), txt))
        except OSError: pass
        return out
    def _checkpoint_summary(self, su=None, step_index=None):
        if isinstance(su, dict) and (su.get("text") or su.get("text_delta") or "").strip():
            idx = su.get("step_index")
            return (su.get("text") or su.get("text_delta") or "").strip(), idx if isinstance(idx, int) else None
        idx = step_index if isinstance(step_index, int) else (
            su.get("step_index") if isinstance(su, dict) and isinstance(su.get("step_index"), int) else None)
        rows = self._checkpoint_rows()
        if idx is not None:
            return next(((text, ridx) for ridx, text in reversed(rows) if ridx == idx), (None, None))
        return next(((text, ridx) for ridx, text in reversed(rows)
                     if isinstance(ridx, int) and ridx > self._last_ckpt_step), (None, None))
    def _apply_checkpoint_summary(self, summary, cid=None, step_index=None):
        if not summary:
            return False
        if isinstance(step_index, int):
            self._last_ckpt_step = max(self._last_ckpt_step, step_index)
        if cid:
            self._put({"kind": "compact_text", "id": cid, "text": summary[:A.MAX_TEXT]})
        self._keep_summary(summary)
        return True
    def _on_checkpoint(self, su):
        self._preamble_due = self.ctx_est = True
        cid, self._compact_id = self._compact_id, None
        self._keep_boundary(cid)
        idx = su.get("step_index") if isinstance(su, dict) else None
        if isinstance(idx, int):
            self.keep_pending["step_index"] = idx
        else:
            self.keep_pending.pop("step_index", None)
        summary, found_idx = self._checkpoint_summary(su, step_index=idx)
        if not self._apply_checkpoint_summary(summary, cid=cid, step_index=found_idx if isinstance(found_idx, int) else idx):
            self.save_meta()
    def _resolve_pending_checkpoint(self):
        k = self.keep_pending
        if k and k.get("open"):
            summary, found_idx = self._checkpoint_summary(step_index=k.get("step_index"))
            self._apply_checkpoint_summary(summary, cid=k.get("id"),
                                           step_index=found_idx if isinstance(found_idx, int) else k.get("step_index"))
    def _drift_seed(self, summary):
        from panes._agent import keeps
        led, target = None, (summary or "").strip()
        for _idx, text in self._checkpoint_rows():
            if text != target:
                led = keeps.ledger(text, led)
        return led

    # ---- controls ------------------------------------------------------
    def _send_acp_cancel(self, client, sid):
        client.cancel(sid)
        req = self._stopping_turn()
        if req:
            req["done"].wait(2.5)
        return {"ok": True}
    def interrupt(self):
        with self.life:
            send = None
            if getattr(self.client, "is_acp", False) is True and self._acp_sid:
                c, sid = self.client, self._acp_sid
                send = lambda: self._send_acp_cancel(c, sid)
            how = self._request_stop(send)
        self._wait_idle_block()
        return how
    def answer(self, rid, behavior, always=False, message=""):
        with self.life:
            req = self.perms.pop(str(rid), None)
            if not req or not req.get("acp") or not self.client:
                return False
            self.client.reply(req["rid"], {"outcome": {"outcome": "selected",
                                                       "optionId": _pick_acp_option(req.get("options") or [], behavior, always)}})
            self._put({"kind": "permission_done", "id": str(rid), "tool": req.get("tool"), "behavior": behavior})
            return True
    def prune(self, rows):
        raise ValueError("Selective context removal is unavailable for Antigravity")
    def set_model(self, model):
        choices = {m["value"]: m for m in B.model_catalogue()}
        row = choices.get(model)
        if row is None and model == f"google:{B.NEON_BASE}" and any(m.get("model") == B.NEON_BASE for m in choices.values()):
            row = B.model_row_for(model)
        if row is None:
            raise ValueError("Open a new conversation to change providers")
        self._check_account_allowed(B.model_account(model), strict=False)
        self.model, self.ctx_window = model, B.model_window(model)
        if not row.get("supportsEffort"):
            self.effort = None
        elif self.effort not in row["supportedEffortLevels"]:
            self.effort = row.get("defaultEffort") or row["supportedEffortLevels"][-1]
        if "model" not in self.restart_why:
            self.restart_why.append("model")
        if getattr(self, "client", None) is not None and hasattr(self, "life"):
            with self.life:
                self._drop_mismatched_client()
        return "next"
    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError("unsupported Antigravity permission mode")
        self.mode = mode
        if "permission mode" not in self.restart_why:
            self.restart_why.append("permission mode")
        return "next"
    def set_restartable(self, **kw):
        for k, v in kw.items():
            if k == "effort":
                row = self._model_row()
                if v and not row.get("supportsEffort"):
                    raise ValueError("this model has no effort control")
                if v and v not in row.get("supportedEffortLevels", []):
                    raise ValueError("unsupported effort for this model")
                v = v or self._effort(row)
                if self.effort != v:
                    self.effort = v
                    if "effort" not in self.restart_why:
                        self.restart_why.append("effort")
            elif k == "add_dirs":
                if self.add_dirs != v:
                    self.add_dirs = v
                    if "workspace directories" not in self.restart_why:
                        self.restart_why.append("workspace directories")
            elif k == "autocompact":
                try: self.autocompact = C.check(self, v)
                except ValueError: pass
            elif v not in (None, "", [], False):
                raise ValueError(k + " is not supported by the Antigravity adapter")
        return list(self.restart_why)
    def kill(self):
        with self.life:
            self._kill()
    def _kill(self):
        self._client_generation += 1
        self._intentional_close = True
        if self.client:
            if getattr(self.client, "is_acp", False) is True and self._acp_sid and not self.in_flight:
                self.client.close_session(self._acp_sid)
            self.client.close()
        self.client = self.proc = self._active_argv = self._prompt_rid = None
        self._acp_sid = self._acp_model = self._acp_mode = ""
        self.ready.clear()
        self.in_flight = self._launching = self.interrupting = False
        self._active_tools.clear(); self._acp_tool_order.clear()
        getattr(self, "_active_tool_names", {}).clear()
    def sync_profile_if_idle(self):
        with self.life:
            if not self._drop_mismatched_client():
                return False
            self.save_meta()
            return True
    def hibernate(self):
        with self.life:              # as claude_process.hibernate: only a live, idle process; True when it stopped one
            if self.retired or self.hibernated or self.busy or self.perms or not (self.proc and self.proc.poll() is None): return False
            self.save_meta(); self.kill(); self.hibernated = True
            return True
    def close(self):
        with self.life:
            self.retired = True
            self._stale_retry_pending = False
            self.pending.clear()
            self.save_meta()
            self.kill()

# ---- the conversation picker's Gemini rows ----------------------------------
_PAST_INDEX = keep(globals(), "_PAST_INDEX_V3", lambda: JsonIndex((".meta.json", ".meta.json.bak"), (
    "key", "provider", "sid", "cid", "name", "title", "model", "effort", "mode", "cwd_dir", "project",
    "ghost", "guest", "archived", "archive_ts", "active_profile_dir"), project=lambda p: _meta_row(p)))
_BAK_META_RE = re.compile(r"^(.+)\.(\d+)\.meta\.json\.bak$")
_WORKER_TITLE = "worker:"
def _meta_row(path):
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict) or raw.get("provider") != "google" or raw.get("ghost"):
        return None
    out = {k: raw[k] for k in ("provider", "sid", "cid", "name", "title", "model", "effort", "mode",
                               "cwd_dir", "project", "guest", "active_profile_dir") if k in raw}
    name = os.path.basename(path)
    m = _BAK_META_RE.match(name)
    if m:
        out["key"], out["archived"], out["archive_ts"] = m.group(1), True, m.group(2)
    elif name.endswith(".meta.json"):
        out["key"], out["archived"] = name[:-len(".meta.json")], False
    else:
        return None
    return out
def _worker_keys():
    try: recs = A._children().children(slim=True)
    except Exception: return set()
    return {str(r.get("child_key")) for r in (recs.values() if isinstance(recs, dict) else recs) if r.get("delegate") and r.get("child_key")}
def _rows(cwd=None, include_archived=True):
    target, resolved, ws = (Path(cwd).resolve() if cwd is not None else None), {}, Path(core.WS).resolve()
    projs = ws / "projects" if target == ws else None
    for _mtime, r in _PAST_INDEX.read(A.STATE_DIR):
        if not include_archived and r.get("archived"): continue
        sid = str(r.get("sid") or r.get("cid") or "")
        if not r.get("key") or not sid: continue
        if target is not None:
            d = r.get("cwd_dir") or str(core.WS)
            p = resolved.setdefault(d, Path(d).resolve())
            if p != target and not (projs and not r.get("guest") and projs in p.parents): continue
        yield r["key"], dict(r, sid=sid)
def _row_paths(key, r=None):
    if r and r.get("archived"):
        ts = str(r.get("archive_ts") or "")
        mp = A.STATE_DIR / f"{key}.{ts}.meta.json.bak" if ts else None
        lp = A.STATE_DIR / f"{key}.{ts}.jsonl.bak" if ts else None
        return (lp if lp and lp.is_file() else None), (mp if mp and mp.is_file() else None)
    return A.STATE_DIR / f"{key}.jsonl", A.STATE_DIR / f"{key}.meta.json"
def _log_mtime(key, r=None):
    for p in _row_paths(key, r):
        if p is None: continue
        try: return p.stat().st_mtime
        except OSError: continue
    return 0.0
def pane_of(sid):
    best = max(((_log_mtime(key, r), key) for key, r in _rows(include_archived=False) if r["sid"] == sid), default=None)
    return best[1] if best else None
def archived_of(sid):
    best = None
    for key, r in _rows(include_archived=True):
        if r["sid"] != sid or not r.get("archived"): continue
        mt = _log_mtime(key, r)
        if best is None or mt > best[0]:
            lp, mp = _row_paths(key, r)
            best = (mt, {"key": key, "row": r, "log_path": lp, "meta_path": mp, "mtime": mt})
    return best[1] if best else None
def log_path_of(sid):
    live = pane_of(sid)
    if live:
        p = A.STATE_DIR / f"{live}.jsonl"
        if p.is_file(): return p
    arch = archived_of(sid)
    return arch["log_path"] if arch and arch.get("log_path") and arch["log_path"].is_file() else None
def past(cwd, auto=False, stats=None):
    stars, workers, newest, hidden = A._stars(), _worker_keys(), {}, 0
    for key, r in _rows(cwd, include_archived=True):
        title, sid = str(r.get("name") or r.get("title") or ""), r["sid"]
        worker = key in workers or title.lower().startswith(_WORKER_TITLE)
        if worker and not auto and sid not in stars:
            hidden += 1
            continue
        archived = bool(r.get("archived"))
        row = {"id": sid, "key": key, "title": title or "Gemini", "first": "", "name": r.get("name") or "",
               "model": r.get("model"), "mtime": _log_mtime(key, r), "provider": "google", "starred": sid in stars,
               **({"named": True} if r.get("name") else {}), **({"auto": True} if worker else {}),
               **({"archived": True} if archived else {})}
        prev = newest.get(sid)
        if prev is None or (prev.get("archived") and not archived) or (
                bool(prev.get("archived")) == archived and row["mtime"] > prev["mtime"]):
            newest[sid] = row
    if stats is not None:
        stats["hidden"] = stats.get("hidden", 0) + hidden
    return sorted(newest.values(), key=lambda r: r["mtime"], reverse=True)[:150 if auto else 40]
def resume(key, pid, sid, old=None):
    """Restore a closed/archived Gemini conversation into pane `key`."""
    from panes import prompt_from
    from panes._agent import routes
    arch = archived_of(sid)
    full_meta = {}
    if arch and arch.get("meta_path") and arch["meta_path"].is_file():
        try:
            raw = json.loads(arch["meta_path"].read_text(encoding="utf-8"))
            if isinstance(raw, dict): full_meta = raw
        except (OSError, ValueError):
            pass
    if old is not None and not getattr(old, "ghost", False):
        routes._archive_pane_files(
            old.key, old.log, old.meta,
            keep_meta=(getattr(old, "provider", "") == "google"
                       and bool(getattr(old, "sid", "") or getattr(old, "cid", ""))),
        )
    res_pid, res_cwd = pid, core.proot(pid)
    arch_cwd = full_meta.get("cwd_dir") or ((arch or {}).get("row") or {}).get("cwd_dir")
    arch_proj = full_meta.get("project") or ((arch or {}).get("row") or {}).get("project")
    if pid == "workspace" and arch_proj and arch_proj != "workspace" and arch_cwd:
        md = Path(arch_cwd)
        if md.is_dir() and (Path(core.WS).resolve() / "projects") in md.resolve().parents:
            res_pid, res_cwd = arch_proj, md
    s = Session(key, res_pid, res_cwd)
    if old is not None and getattr(old, "provider", "") == "google":
        for k in A._KEEP:
            setattr(s, k, getattr(old, k))
    for k in s._META:
        if k in ("provider", "ghost", "cwd_dir"): continue
        if k in full_meta and full_meta[k] is not None:
            setattr(s, k, full_meta[k])
    s.sid = s.cid = sid
    s._preamble_due = False
    lp = arch.get("log_path") if arch else None
    lines = []
    if lp and lp.is_file():
        try:
            raw_bytes = lp.read_bytes()
            if s.log is not None:
                s.log.write_bytes(raw_bytes)
            lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
    for ln in lines[-A.RESTORE:]:
        try: ev = json.loads(ln)
        except ValueError: continue
        if not isinstance(ev, dict) or ev.get("ephemeral") or ev.get("kind") == "restored":
            continue
        if ev.get("kind") == "notice" and str(ev.get("text", "")).startswith("transcript restored from disk"):
            continue
        ev = prompt_from.restored(s, ev) if ev.get("kind") in ("user", "notice") else ev
        ev["i"] = s.total
        s.total += 1
        s.events.append(ev)
    if not s.title:
        for ev in s.events:
            if ev.get("kind") == "user" and ev.get("text"):
                s.title = A._title(str(ev["text"]))
                break
    s._put({"kind": "notice", "ephemeral": True,
            "text": f"resumed Antigravity session {sid[:8]}" + (
                f" · {len(s.events)} event(s) restored" if s.events else " — the model still has this conversation's context")},
           persist=False)
    s.save_meta()
    return s
