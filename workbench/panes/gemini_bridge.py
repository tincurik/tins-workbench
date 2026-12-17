"""Antigravity CLI (`agy`) transport for the Agent pane's Google seats.

Default transport is native ACP (`agy acp --stdio`, JSON-RPC 2.0 via `AcpClient`);
`WB_AGY_TRANSPORT=stream-json` selects legacy `--print=` stream-json (`Client`).
"""
import itertools
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path

import atomic
from panes import agenthost
from panes._agent import deaths
from panes._live import keep

RELOAD_SAFE = True
EFFORTS = ["low", "medium", "high", "xhigh"]
SETUP = ("Install the Antigravity CLI (Windows: winget install Google.AntigravityCLI; macOS and Linux: the installer from "
         "antigravity.google/download, with `agy` on PATH or in ~/.local/bin), run "
         "`agy` once and sign in with your Google AI Pro account. Workbench finds it automatically.")
LOGIN_TARGET = "gemini:antigravity"
LOCKED = ("Antigravity's saved login is unreadable from the Workbench server until you log in "
          "to Windows. Log in, then send again.")

NEON_BASE = "gemini-4-neon"
NEON_ACCOUNTS = (
    ("default", "Gemini 4 Neon", "antigravity-cli"),
)
_NEON_ACCOUNT_MAP = {acct: (label, app_dir) for acct, label, app_dir in NEON_ACCOUNTS}


def neon_accounts():
    """The per-account Neon rows only where the second login exists (~/.gemini/antigravity-cli-guest) or WB_NEON_ACCOUNTS=1;
    elsewhere one plain "Gemini 4 Neon" (a stranger was shown Neon the guest / Neon the owner, audit 17-12). WB_NEON_ACCOUNTS=0 forces one."""
    on = os.environ.get("WB_NEON_ACCOUNTS")
    if on is None:
        on = "1" if (Path(os.environ.get("GEMINI_HOME") or Path.home() / ".gemini") / "antigravity-cli-guest").is_dir() else "0"
    return NEON_ACCOUNTS if on != "0" else ()
_APPROVED = {
    "gemini-3.8-flash": {"display": "Gemini 3.8 Flash", "effort": False, "window": 1_048_576},
    "gemini-4-neon": {"display": "Gemini 4 Neon", "effort": True, "window": 1_048_576,
                      "efforts": ["low", "medium", "high", "xhigh"]},
    "gemini-4-carbon": {"display": "Gemini 4 Carbon", "effort": True, "window": 1_048_576,
                        "efforts": ["low", "medium", "high"]},
    "claude-opus-5-5": {"display": "Opus 5.5 (Gem)", "effort": True, "window": 200_000,
                        "efforts": ["low", "medium", "high"]},
}


def _levels(meta):
    return list(meta.get("efforts") or EFFORTS) if meta.get("effort") else []


def parse_model(value):
    raw = str(value or "").removeprefix("google:")
    if "@" in raw:
        slug, acct = raw.split("@", 1)
        acct = acct.strip().lower()
        if slug == NEON_BASE and acct in _NEON_ACCOUNT_MAP:
            return slug, acct
    return raw, None


def model_slug(value): return parse_model(value)[0]
def model_account(value): return parse_model(value)[1]
def account_app_data_dir(account): return "antigravity-cli-guest" if account == "guest" else None
def model_window(value): return _APPROVED.get(model_slug(value), {}).get("window", 1_048_576)


def _neon_account_row(base_row, account):
    label, app_dir = _NEON_ACCOUNT_MAP[account]
    return {**base_row, "value": f"google:{NEON_BASE}@{account}", "model": NEON_BASE,
            "displayName": label, "description": f"{label} · Antigravity CLI",
            "account": account, "app_data_dir": app_dir}


def _viewer_sees_neon_accounts(viewer=None):
    if viewer is None:
        try:
            import guestctx
            viewer = guestctx.current()
        except Exception:
            viewer = None
    return viewer in (None, "", "guest")


def expand_account_rows(rows, include_accounts=True):
    if not include_accounts or not neon_accounts():
        return [dict(r) for r in rows]
    out = []
    for r in rows:
        if r.get("model") == NEON_BASE and r.get("value") == f"google:{NEON_BASE}":
            out.extend(_neon_account_row(r, acct) for acct, _, _ in neon_accounts())
        else:
            out.append(dict(r))
    return out


def model_row_for(value):
    slug, acct = parse_model(value)
    row = next((m for m in cached_models() if m["model"] == slug), None)
    if not row:
        if _live or slug not in _APPROVED:
            return {}
        meta = _APPROVED[slug]
        row = model_row(slug, meta["display"], meta["effort"], meta["window"], _levels(meta))
    return _neon_account_row(row, acct) if acct else dict(row)


def _homes():
    out = [Path.home()]
    try:
        import pwd
        out.append(Path(pwd.getpwuid(os.getuid()).pw_dir))
    except (ImportError, KeyError, OSError):
        pass
    return list(dict.fromkeys(out))


def cli_candidates():
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    winget = list((local / "Microsoft/WinGet/Packages").glob("Google.AntigravityCLI_*/agy.exe"))
    out = [os.environ.get("WB_AGY_CLI"), *(str(p) for p in winget), str(local / "agy/bin/agy.exe")]
    out += [str(h / ".local/bin/agy") for h in _homes()]
    which = shutil.which("agy")
    if which:
        out.append(which)
    out += ["/usr/local/bin/agy", "/usr/bin/agy"]
    return list(dict.fromkeys(p for p in out if p))


def _in_session_zero():
    if os.name != "nt":
        return False
    import ctypes
    sid = ctypes.c_ulong()
    return bool(ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))) and sid.value == 0


def _login_readable():
    import ctypes
    adv, cred = ctypes.WinDLL("advapi32"), ctypes.c_void_p()
    if not adv.CredReadW(LOGIN_TARGET, 1, 0, ctypes.byref(cred)):
        return False
    adv.CredFree(cred)
    return True


def login_locked():
    return _in_session_zero() and not os.environ.get("WB_AGY_ALLOW_SESSION0") and not _login_readable()


def find_cli():
    if login_locked(): return None
    for p in cli_candidates():
        try:
            if p and Path(p).is_file(): return str(Path(p).resolve())
        except OSError: continue
    return None


def default_effort(levels):
    """`high`, else the top level below xhigh: a picker never lands on xhigh by itself (Neon is high only)."""
    levels = list(levels or [])
    calm = [e for e in levels if e not in ("xhigh", "max")]
    return "high" if "high" in levels else (calm[-1] if calm else (levels[-1] if levels else None))


def model_row(slug, display, effort, window=1_048_576, levels=None):
    levels = (list(levels) if levels else [e for e in EFFORTS if e != "xhigh"]) if effort else []
    return {"value": "google:" + slug, "model": slug, "provider": "google",
            "displayName": display, "description": display + " · Antigravity CLI",
            "supportsEffort": effort, "supportedEffortLevels": levels,
            "defaultEffort": default_effort(levels),
            "inputModalities": ["text"],
            "context_window": window, "max_context_window": window}


HOOKS_FILE = Path.home() / ".gemini" / "config" / "hooks.json"
NO_SUBAGENTS = "workbench-no-subagents"
_HELD = "agy holds this turn open until it ends, and the messages queued for you wait behind it. "
_DENY = {
    "invoke_subagent": ("Workbench panes only allow read-only `research` agy subagents (unbounded write/build subagents are banned): "
                        + _HELD + "Use `TypeName=\"research\"` for quick lookups, or start a Workbench worker with "
                        "python workbench/delegate.py start --brief-file <file>."),
    "schedule": ("Workbench panes cannot use agy's schedule: " + _HELD + "For a wake later, run "
                 "python workbench/bg.py --log <file> -- sleep <seconds> (or the watch script) from a command: the "
                 "Workbench wakes this pane when it ends, and the turn ends now."),
}


def no_subagents_hook():
    from panes import shellwake
    allow = shlex.quote(json.dumps({"decision": "allow"}))
    groups = []
    for tool, why in _DENY.items():
        deny = shlex.quote(json.dumps({"decision": "deny", "reason": why}))
        if tool == "invoke_subagent":
            cmd = (f'if [ -n "${shellwake.KEY}" ]; then inp=$(cat); '
                   f'if [ "${{WB_ROLE:-}}" != "worker" ] && printf %s "$inp" | grep -qiE \'"TypeName"[[:space:]]*:[[:space:]]*"research"\'; '
                   f'then printf %s {allow}; else printf %s {deny}; fi; else printf %s {allow}; fi')
        else:
            cmd = f'if [ -n "${shellwake.KEY}" ]; then printf %s {deny}; else printf %s {allow}; fi'
        groups.append({"matcher": tool, "hooks": [{"command": cmd, "timeout": 10}]})
    return {"PreToolUse": groups}


def ensure_hooks(path=None):
    """Put the no-subagents hook into agy's hooks file, keeping every other entry."""
    if os.name == "nt":
        return False
    path, want = Path(path or HOOKS_FILE), no_subagents_hook()
    try:
        hooks = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    except (OSError, ValueError):
        return False
    if not isinstance(hooks, dict):
        return False
    if hooks.get(NO_SUBAGENTS) == want:
        return True
    hooks[NO_SUBAGENTS] = want
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(path, json.dumps(hooks, indent=2))
        return True
    except OSError:
        return False


def _defaults():
    return [model_row(slug, m["display"], m["effort"], m["window"], _levels(m)) for slug, m in _APPROVED.items()]


_reloaded = "_models" in globals()
_models = keep(globals(), "_models", _defaults)
_approved_seats = keep(globals(), "_approved_seats", lambda: None if _reloaded else tuple(_APPROVED))
_checked = keep(globals(), "_checked", float)
_live = keep(globals(), "_live", bool)
_checking = keep(globals(), "_checking", bool)
_lock = keep(globals(), "_lock", threading.Lock)


def _hidden_startup():
    """Windows launch settings giving agy and its child tree an invisible console."""
    if os.name != "nt":
        return None, 0
    si = subprocess.STARTUPINFO()
    si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
    si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
    # console-ok: deliberately hidden; descendants inherit it instead of flashing one.
    return si, getattr(subprocess, "CREATE_NEW_CONSOLE", 0)


def model_catalogue():
    """The approved rows, refreshed off `agy models` without blocking a snapshot."""
    global _checking, _checked, _models, _approved_seats, _live
    cli = find_cli()
    with _lock:
        seats = tuple(_APPROVED)
        if _approved_seats != seats or {r["model"] for r in _models} - set(_APPROVED):
            _models, _checked, _approved_seats, _live = _defaults(), 0.0, seats, False
        if cli and not _checking and time.monotonic() - _checked > 3600.0:
            _checking = True
            threading.Thread(target=_refresh, args=(cli,), daemon=True).start()
        rows = [dict(r) for r in _models]
    return expand_account_rows(rows, include_accounts=_viewer_sees_neon_accounts())


def cached_models():
    with _lock:
        return [dict(r) for r in _models]


def _refresh(cli):
    global _models, _checking, _checked, _live
    try:
        si, flags = _hidden_startup()
        r = subprocess.run([cli, "models"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=20,
                           startupinfo=si,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | flags)
        seen = {}
        for line in re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", r.stdout).splitlines():
            m = re.match(r"\s*([\w.\-]+)\s+(.+?)\s*$", line)
            if m:
                seen.setdefault(m.group(1), m.group(2).strip())
        if r.returncode == 0 and seen:
            rows = []
            for base, meta in _APPROVED.items():
                efforts = [e for e in (_levels(meta) or EFFORTS) if (base + "-" + e) in seen]
                if base not in seen and not efforts:
                    continue
                row = model_row(base, meta["display"], meta["effort"], meta["window"], _levels(meta))
                if meta["effort"] and efforts:
                    row["supportedEffortLevels"] = efforts
                    row["defaultEffort"] = default_effort(efforts)
                rows.append(row)
            if rows:
                with _lock:
                    _models, _live = rows, True
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        with _lock:
            _checking, _checked = False, time.monotonic()


def transport_mode():
    """Active Antigravity transport: 'acp' (default) or 'stream-json' rollback."""
    raw = (os.environ.get("WB_AGY_TRANSPORT") or "").strip().lower()
    if raw in ("stream-json", "stream_json", "print", "legacy"):
        return "stream-json"
    if raw == "acp":
        return "acp"
    return "stream-json" if os.environ.get("WB_SCRATCH_FAKE_AGY") else "acp"


def acp_model_id(slug, effort=None):
    slug = model_slug(slug)
    return f"{slug}-{effort}" if effort and not slug.endswith("-" + effort) else slug


def acp_mode_id(mode): return {"plan": "plan", "acceptEdits": "accept-edits"}.get(mode, "default")


class Client:
    """Base `agy` subprocess transport (legacy stream-json `--print=` mode)."""
    is_acp = False
    reconnect = None

    def __init__(self, argv, cwd, callback, exited, notice, proc=None, spawn=None, env=None):
        self.callback, self.exited, self.notice = callback, exited, notice
        self.closed, self.errors = False, []
        if proc is None and spawn is not None:
            proc = spawn(argv)
        if proc is not None:
            self.proc = proc
            return
        si, flags = _hidden_startup()
        self.proc = subprocess.Popen(
            argv, cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            bufsize=1, startupinfo=si, env={**os.environ, **env} if env else None,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | flags)

    def start(self):
        threading.Thread(target=self._stderr, daemon=True).start()
        threading.Thread(target=self._read, daemon=True).start()

    def write(self, text):
        self.proc.stdin.write(json.dumps({"event": "user", "message": {"content": text}}) + "\n")
        self.proc.stdin.flush()

    def _stderr(self):
        for line in deaths.keep_err(self.proc, self.proc.stderr):
            line = line.strip()
            if line and not self.closed:
                self.errors = (self.errors + [line])[-12:]
                self.notice(line[:2000])

    def _iter_json(self):
        for line, frame in agenthost.follow(self):
            if self.closed:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.notice(line[:2000])
                continue
            if isinstance(msg, dict):
                yield msg, frame

    def _read(self):
        try:
            for event, frame in self._iter_json():
                if frame:
                    event["_hs"] = frame
                try:
                    self.callback(event)
                except Exception as exc:
                    self.notice(f"Workbench skipped an Antigravity event: {type(exc).__name__}: {exc}"[:2000])
            if not self.closed:
                self.exited("Antigravity CLI exited. " + "\n".join(self.errors)[-3000:])
        except Exception as exc:
            if not self.closed:
                self.exited(str(exc))

    def close(self):
        self.closed = True
        from panes import agent
        agent._kill_tree(self.proc)


class AcpClient(Client):
    """Thread-safe JSON-RPC 2.0 client over `agy acp --stdio`."""
    is_acp = True

    def __init__(self, argv, cwd, callback, exited, notice, proc=None, spawn=None, env=None, attached=False):
        super().__init__(argv, cwd, callback, exited, notice, proc=proc, spawn=spawn, env=env)
        self.capabilities, self._lock, self._pending, self._events = {}, threading.RLock(), {}, queue.Queue()
        self._ids = itertools.count((int(time.time()) % 2_000_000) * 1000 + 1 if attached else 1)

    def start(self):
        super().start()
        threading.Thread(target=self._dispatch, daemon=True).start()

    def write_rpc(self, obj):
        with self._lock:
            if self.closed or self.proc.poll() is not None:
                raise RuntimeError("Antigravity ACP connection closed")
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def call(self, method, params=None, timeout=45):
        rid, q = next(self._ids), queue.Queue(maxsize=1)
        with self._lock:
            self._pending[rid] = q
        try:
            self.write_rpc({"jsonrpc": "2.0", "id": rid, "method": method,
                            **({"params": params} if params is not None else {})})
            try:
                reply = q.get(timeout=timeout)
            except queue.Empty:
                raise RuntimeError(f"Antigravity ACP timed out: {method}") from None
            if "error" in reply:
                err = reply["error"]
                raise RuntimeError(str((err.get("message") if isinstance(err, dict) else err) or f"ACP failed: {method}"))
            return reply.get("result") or {}
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def notify(self, method, params=None):
        self.write_rpc({"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})})

    def reply(self, rid, result): self.write_rpc({"jsonrpc": "2.0", "id": rid, "result": result})
    def reply_error(self, rid, code, message): self.write_rpc({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})
    def cancel(self, session_id): self.notify("session/cancel", {"sessionId": str(session_id)})
    def set_mode(self, session_id, mode, timeout=15):
        return self.call("session/set_mode", {"sessionId": str(session_id), "modeId": acp_mode_id(mode)}, timeout=timeout)

    def initialize(self, timeout=20):
        res = self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {},
                                       "clientInfo": {"name": "workbench", "version": "0.1.0"}}, timeout=timeout)
        self.capabilities = (res.get("agentCapabilities") if isinstance(res, dict) else None) or {}
        return res

    def new_session(self, cwd, mcp_servers=(), meta=None, timeout=30):
        return self.call("session/new", {"cwd": str(cwd), "mcpServers": list(mcp_servers),
                                         **({"_meta": meta} if meta else {})}, timeout=timeout)

    def resume_session(self, session_id, cwd, mcp_servers=(), timeout=30):
        params = {"sessionId": str(session_id), "cwd": str(cwd), "mcpServers": list(mcp_servers)}
        try:
            return self.call("session/resume", params, timeout=timeout)
        except RuntimeError as exc:
            if "not found" in str(exc).lower() or "method" in str(exc).lower():
                return self.call("session/load", params, timeout=timeout)
            raise

    def set_model(self, session_id, slug, effort=None, timeout=15):
        sid = str(session_id)
        try:
            return self.call("session/set_model", {"sessionId": sid, "modelId": acp_model_id(slug, effort)}, timeout=timeout)
        except RuntimeError:
            self.call("session/set_config_option", {"sessionId": sid, "configId": "model", "value": model_slug(slug)}, timeout=timeout)
            if effort:
                return self.call("session/set_config_option", {"sessionId": sid, "configId": "thought_level", "value": effort}, timeout=timeout)
            return {}

    def send_prompt(self, session_id, prompt_blocks):
        rid = next(self._ids)
        self.write_rpc({"jsonrpc": "2.0", "id": rid, "method": "session/prompt",
                        "params": {"sessionId": str(session_id), "prompt": list(prompt_blocks)}})
        return rid

    def close_session(self, session_id):
        try:
            self.call("session/close", {"sessionId": str(session_id)}, timeout=3)
        except Exception:
            pass

    def _fail_pending(self, msg):
        with self._lock:
            for q in self._pending.values():
                try:
                    q.put_nowait({"error": {"message": msg}})
                except queue.Full:
                    pass

    def _read(self):
        exit_msg = None
        try:
            for msg, frame in self._iter_json():
                if "id" in msg and "method" not in msg:
                    with self._lock:
                        q = self._pending.get(msg["id"])
                    if q is not None:
                        try:
                            q.put_nowait(msg)
                        except queue.Full:
                            pass
                        continue
                if frame:
                    msg["_hs"] = frame
                self._events.put(msg)
            if not self.closed:
                exit_msg = "Antigravity ACP exited. " + "\n".join(self.errors)[-3000:]
        except Exception as exc:
            if not self.closed:
                exit_msg = str(exc)
        finally:
            self._fail_pending(exit_msg or "Antigravity ACP disconnected")
            if exit_msg is not None:
                self._events.put({"_acp_exit": exit_msg})
            self._events.put(None)

    def _dispatch(self):
        while (msg := self._events.get()) is not None:
            if "_acp_exit" in msg:
                if not self.closed:
                    self.exited(msg["_acp_exit"])
                continue
            try:
                self.callback(msg)
            except Exception as exc:
                if "id" in msg and "method" in msg:
                    try:
                        self.reply_error(msg["id"], -32603, f"Workbench error: {type(exc).__name__}")
                    except Exception:
                        pass
                else:
                    self.notice(f"Workbench skipped an Antigravity ACP event: {type(exc).__name__}: {exc}"[:2000])

    def close(self):
        self.closed = True
        self._fail_pending("Antigravity ACP connection closed")
        self._events.put(None)
        super().close()
