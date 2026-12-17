"""Local Codex app-server transport. No browser receives account credentials.

One client owns one child; closing it never touches desktop Codex or Claude.
RPC responses are read independently of callbacks, so event handlers can make
requests without deadlocking the stdout reader. No network listener is opened.

A session's app-server normally runs under an agent host (panes/agenthost.py,
panes/_agent/keeper.py), so a server restart leaves it running: the client is
then handed the host's Proxy as its process, and a client for a restarted
server is `attached` to one that was initialized already.
"""
import atexit
import itertools
import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path

import core
from panes import agenthost
from panes._agent import deaths
from panes._live import keep, once


def _mtime(p):
    try: return p.stat().st_mtime
    except OSError: return -1


def find_cli():
    override = os.environ.get("WB_CODEX_CLI")
    if override and Path(override).is_file():
        return override
    cli = shutil.which("codex")
    if os.name == "nt":
        roots = [Path(cli).parent] if cli else []
        roots.append(Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "npm")
        for root in roots:
            package = root / "node_modules/@openai/codex/node_modules/@openai"
            binaries = list(package.glob("codex-win32-*/vendor/*/bin/codex.exe"))
            if binaries:
                return str(max(binaries, key=_mtime))
    if cli:
        return cli
    base = Path.home() / "AppData/Local/OpenAI/Codex/bin"
    candidates = list(base.rglob("codex.exe")) if base.exists() else []
    return str(max(candidates, key=_mtime)) if candidates else None


def app_server_argv():
    cli = find_cli()
    if not cli:
        raise RuntimeError("Codex is not installed on the Workbench host")
    return [cli, "-c", "windows.sandbox=unelevated", "app-server", "--listen", "stdio://"]


class Client:
    reconnect = None        # a session's fn(proxy) -> new Proxy or None (agenthost.follow)

    def __init__(self, callback=None, cwd=None, proc=None, attached=False, spawn=None, env=None):
        """`spawn(argv)`: start the app-server under an agent host and return its
        Proxy, or None to start it here (`env` is added to this one's environment). `proc`: a host's Proxy already running
        it. `attached`: a previous server initialized that one, and one stdio
        connection is initialized once for the app-server's life."""
        self.callback = callback
        self.pending = {}
        self.lock = threading.RLock()
        # An attached app-server may still answer the previous server's
        # requests (replayed after the restart). Ids from a clock-based base
        # never meet those, and stay inside a 32-bit integer.
        self.ids = itertools.count((int(time.time()) % 2_000_000) * 1000 + 1 if attached else 1)
        self.events = queue.Queue()
        self.closed = False
        if proc is None:
            argv = app_server_argv()
            proc = spawn(argv) if spawn else None
        if proc is None:
            si = None
            if os.name == "nt":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
                si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
            proc = subprocess.Popen(
                argv, cwd=str(cwd or core.WS), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                startupinfo=si, env={**os.environ, **env} if env else None,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.proc = proc
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._dispatch, daemon=True).start()
        threading.Thread(target=self._stderr, daemon=True).start()
        if attached:
            return
        try:
            self.call("initialize", {"clientInfo": {"name": "workbench",
                      "title": "Workbench", "version": "0.1.0"},
                      "capabilities": {"experimentalApi": True}}, timeout=30)
            self.write({"method": "initialized", "params": {}})
        except Exception:
            self.close()
            raise

    def write(self, obj):
        with self.lock:
            if self.closed or self.proc.poll() is not None:
                raise RuntimeError("Codex connection closed")
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def call(self, method, params=None, timeout=40):
        rid = next(self.ids)
        q = queue.Queue(maxsize=1)
        with self.lock:
            self.pending[rid] = q
        try:
            self.write({"id": rid, "method": method, "params": params or {}})
            try:
                reply = q.get(timeout=timeout)
            except queue.Empty:
                raise RuntimeError("Codex timed out: " + method) from None
            if "error" in reply:
                err = reply["error"]
                raise RuntimeError(str((err.get("message") if isinstance(err, dict) else err) or "Codex request failed"))
            return reply.get("result") or {}
        finally:
            with self.lock:
                self.pending.pop(rid, None)

    def reply(self, rid, result):
        self.write({"id": rid, "result": result})

    def _read(self):
        try:
            for line, frame in agenthost.follow(self):
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):   # `5` or `null` is JSON too; never a reason to drop the connection
                    continue
                if "method" not in msg and "id" in msg:
                    with self.lock:
                        q = self.pending.get(msg["id"])
                    if q:
                        try:
                            q.put_nowait(msg)
                        except queue.Full:
                            pass
                else:
                    if frame:
                        msg["_hs"] = frame      # the host frame, for the session's log
                    self.events.put(msg)
        finally:
            with self.lock:
                for q in self.pending.values():
                    try:
                        q.put_nowait({"error": {"message": "Codex process disconnected"}})
                    except queue.Full:
                        pass
            self.events.put({"method": "workbench/disconnected", "params": {}})
            self.events.put(None)

    def _dispatch(self):
        while True:
            msg = self.events.get()
            if msg is None:
                return
            try:
                if self.callback:
                    self.callback(msg)
                elif "id" in msg:
                    self.write({"id": msg["id"], "error": {
                        "code": -32601, "message": "No interactive session attached"}})
            except Exception:
                # A failed presentation callback must not strand the protocol.
                if "id" in msg:
                    try:
                        self.write({"id": msg["id"], "error": {
                            "code": -32603, "message": "Workbench could not handle this request"}})
                    except Exception:
                        pass

    def _stderr(self):
        # Drain diagnostics so the pipe never fills. The last lines, with
        # anything credential-shaped blanked, are kept for the exit record
        # (panes/_agent/deaths.py); nothing else shows them.
        for _ in deaths.keep_err(self.proc, self.proc.stderr):
            pass

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            kept = getattr(self.proc, "keeper", False) is True
            if not kept:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
        if kept:
            # its host ends the app-server tree, reports the exit, then goes
            self.proc.kill()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                pass
            if self.proc.poll() is None:
                self.proc.hard_kill()
            return
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try: self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired: pass


# the meter client is a live codex process; the rest is shared with sessions
_meter_client = keep(globals(), "_meter_client", lambda: None)
_meter_lock = keep(globals(), "_meter_lock", threading.RLock)
_cached = keep(globals(), "_cached", dict)
_models = keep(globals(), "_models", list)
_models_lock = keep(globals(), "_models_lock", threading.Lock)   # the paged model/list, not _meter_lock: usage() never waits on it


def meter_client():
    global _meter_client
    with _meter_lock:       # archive() calls this outside usage()'s lock: two callers started two app-servers
        if _meter_client is None or _meter_client.closed or _meter_client.proc.poll() is not None:
            if _meter_client is not None:
                _meter_client.close()
            _meter_client = Client()
        return _meter_client


def model_catalogue():
    global _models
    # Account refresh must never block snapshots of an already configured pane.
    if _models:
        return list(_models)
    with _models_lock:
        if _models:
            return list(_models)
        c = meter_client()
        cursor, seen, rows = None, set(), []
        while True:
            p = {"limit": 100}
            if cursor:
                p["cursor"] = cursor
            d = c.call("model/list", p)
            rows.extend(d.get("data") or [])
            cursor = d.get("nextCursor")
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
        _models = [{"value": "openai:" + m["model"], "model": m["model"],
                    "provider": "openai", "displayName": m.get("displayName") or m["model"],
                    "description": "", "supportsEffort": bool(m.get("supportedReasoningEfforts")),
                    "supportedEffortLevels": [e["reasoningEffort"] for e in (m.get("supportedReasoningEfforts") or [])
                                              if isinstance(e, dict) and e.get("reasoningEffort")],
                    "defaultEffort": m.get("defaultReasoningEffort"), "isDefault": bool(m.get("isDefault")),
                    "inputModalities": m.get("inputModalities") or ["text", "image"]}
                   for m in rows if isinstance(m, dict) and m.get("model") and not m.get("hidden")]
        return list(_models)


def cached_models():
    return list(_models)


# The meter read (account/rateLimits/read) fails on some plans (ChatGPT Go, 11-10:
# "failed to fetch codex rate limits" every minute). It was switched off outright
# that day (The owner: "turn it off"). Now a failing read backs off (5 min, doubling,
# up to one retry a day), shows one quiet "unavailable" state with no `error`
# (the detail goes to the log and `detail`), and recovers by itself when a read
# succeeds. WB_CODEX_METER=0 turns the meter off entirely.
METER_ON = os.environ.get("WB_CODEX_METER", "1") != "0"
BACKOFF_FIRST_S, BACKOFF_MAX_S = 300, 86400
_fails = keep(globals(), "_fails", lambda: {"n": 0, "next": 0.0, "last": ""})
_read_lock = keep(globals(), "_read_lock", threading.Lock)
_usage_lock = keep(globals(), "_usage_lock", threading.Lock)
_refreshing = keep(globals(), "_refreshing", lambda: {"thread": None})   # the one off-request refresh, under _usage_lock
_log = logging.getLogger("openai_bridge")


def _unavailable(now, windows=(), reading_at=None):
    return {"at": now, "now": now, "ok": True, "stale": bool(windows), "unavailable": True,
            "reading_at": reading_at, "detail": _fails["last"], "windows": list(windows)}


def usage(force=False, wait=False):
    if not METER_ON:
        return {"at": time.time(), "now": time.time(), "ok": True, "stale": False,
                "off": True, "windows": []}
    with _usage_lock:
        now = time.time()
        if _cached and now - _cached.get("at", 0) < (5 if force else 60):
            busy = _refreshing["thread"] is not None
            return dict(_cached, now=now, busy=busy, refreshing=busy)
        if _fails["n"] and now < _fails["next"] and not force:
            return dict(_cached or _unavailable(now), now=now, busy=False, refreshing=False)
        if not wait:
            if _refreshing["thread"] is None:
                _refreshing["thread"] = threading.Thread(target=_refresh, args=(force,), name="openai-meter", daemon=True)
                _refreshing["thread"].start()
            if _cached:
                return dict(_cached, now=now, stale=True, busy=True, refreshing=True)
            return {"at": 0, "now": now, "ok": True, "stale": True, "refreshing": True, "busy": True, "windows": []}
    return _read(force)


def _refresh(force=False):
    try:
        _read(force)
    except Exception:
        _log.debug("codex meter refresh failed", exc_info=True)
    finally:
        with _usage_lock:
            _refreshing["thread"] = None


def _read(force):
    """The two Codex calls. Serialised by _read_lock, not _meter_lock, so a slow read never holds up a request."""
    global _cached
    with _read_lock:
        now = time.time()
        if _cached and now - _cached.get("at", 0) < (5 if force else 60):   # another read just landed
            return dict(_cached, now=now)
        if _fails["n"] and now < _fails["next"] and not force:
            return dict(_cached or _unavailable(now), now=now)
        try:
            c = meter_client()
            acct = c.call("account/read").get("account") or {}
            if acct.get("type") != "chatgpt":
                raise RuntimeError("Sign in to Codex with ChatGPT on this host")
            result = c.call("account/rateLimits/read")
            raw_b = result.get("rateLimitsByLimitId")
            buckets = raw_b if isinstance(raw_b, dict) and raw_b else {"codex": result.get("rateLimits")}
            windows = []
            for key, bucket in buckets.items():
                if not isinstance(bucket, dict):
                    continue
                for slot in ("primary", "secondary"):
                    w = bucket.get(slot)
                    if not isinstance(w, dict) or not isinstance(w.get("usedPercent"), (int, float)):
                        continue
                    mins = w.get("windowDurationMins")
                    mins_ok = isinstance(mins, (int, float)) and not isinstance(mins, bool) and mins > 0
                    label = "session" if mins == 300 else "week" if mins == 10080 else str(mins or "?") + "m"
                    if len(buckets) > 1:
                        label = (bucket.get("limitName") or key) + " · " + label
                    windows.append({"id": key + ":" + slot, "label": label,
                                    "pct": max(0, min(100, w["usedPercent"])),
                                    "window_s": mins * 60 if mins_ok else None,
                                    "resets_at": w.get("resetsAt")})
            # Inferred token ceilings, the way panes/quota.py does for Anthropic:
            # record this reading, then fit the cap from the run of them. Never
            # let a cap failure break the live meter.
            try:
                from panes import openai_usage as U
                U.record_samples(windows, now)
                caps = U.infer_caps(windows, now)
                for w in windows:
                    w["cap"] = caps.get(w["id"])
            except Exception:
                pass
            with _usage_lock:
                if _fails["n"]:
                    _log.info("codex meter read works again after %d failure(s)", _fails["n"])
                _fails.update(n=0, next=0.0, last="")
                _cached = {"at": now, "now": now, "ok": True, "stale": False,
                           "plan": acct.get("planType"), "windows": windows}
                return dict(_cached)
        except Exception as e:
            with _usage_lock:
                previous = _cached
                _fails["n"] += 1
                _fails["last"] = str(e)
                _fails["next"] = now + min(BACKOFF_FIRST_S * 2 ** (_fails["n"] - 1), BACKOFF_MAX_S)
                _log.debug("codex meter read failed (%d in a row, next try in %ds): %s",
                           _fails["n"], _fails["next"] - now, e)
                _cached = _unavailable(now, previous.get("windows", []),
                                       previous.get("reading_at") or previous.get("at"))
                return dict(_cached)


def _shutdown():
    if _meter_client: _meter_client.close()


once(globals(), "_ATEXIT", lambda: atexit.register(_shutdown))
ROUTES = {"/api/openai_bridge/usage": lambda q: usage(q.get("refresh", ["0"])[0] == "1")}
