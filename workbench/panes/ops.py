"""Ops — every live agent this workbench holds, what it is doing, what it costs.

Replaces the Usage tab (VISION.md §4: "idc about my own usage"). The data is
panes/agent.py's own session table; this module only reshapes it. Machines
across the tailnet come later, in the same table.
"""
import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

PANE = {"id": "ops", "title": "Ops", "order": 90, "scope": "workspace",
        "hint": "Live agents — running, idle, cost"}


def _agents(q):
    import panes.agent as agent
    import core
    rows = agent._live_list() if not agent.DISABLED else []
    now = time.time()
    from panes import signoff
    monitor = agent._children()
    with monitor.lock:
        for r in rows:
            r["idle_s"] = round(now - (r.get("touched") or r.get("created") or now))
            rec = monitor.records.get(r.get("key"))
            r["signoff"] = signoff.shown(rec, monitor.records) if rec else None
    return {"agents": rows, "machine": core.HOST["name"], "now": now,
            "host": core.host_config.public(core.HOST),
            "can_restart": os.name == "nt",   # the restart button is the Windows handover; systemd/launchd own it elsewhere
            "token": agent.TOKEN,          # same-origin only; writes need it
            "disabled": agent.DISABLED or None,
            # what workbench/models.allow.json keeps out of every picker, so a
            # model a CLI update brings is noticed rather than offered
            "models_hidden": agent._models_hidden(),
            "others": _others(agent, now)}


# ── other agent processes (2026-10-05) ────────────────────────────────────
# Every claude / codex / agy CLI on the machine that this server does not
# host: headless workers, another Workbench's sessions, terminals. The scan is
# panes/_workers.py, on a background thread; this reads its last result.
_TITLES = {}                  # session id -> (read at, label); bounded pure cache
_RUNS = {"at": 0.0, "by_sid": {}}
_CACHE_LOCK = threading.Lock()
_MAX_TITLES = 256


def _hosted(agent):
    """(pids, session ids) of everything this server holds: each session's
    CLI or agent host, and the process table it registered."""
    pids, sids = set(), set()
    for s in list(agent._SESSIONS.values()):
        if getattr(s, "sid", None):
            sids.add(str(s.sid))
        p = getattr(s, "proc", None)
        for x in (getattr(p, "pid", None), getattr(p, "cli_pid", None)):
            if x:
                pids.add(int(x))
    with agent._PLOCK:
        pids |= set(agent._PROCS)
    return pids, sids


def _title(agent, sid, cwd):
    """The conversation's title or first words, from its transcript when it is
    readable. Kept a minute: a live worker's file changes every turn."""
    now = time.time()
    with _CACHE_LOCK:
        hit = _TITLES.get(sid)
        if hit and now - hit[0] < 60:
            return hit[1]
    label = ""
    try:
        for d in agent._proj_dirs(cwd) if cwd else []:
            f = d / f"{sid}.jsonl"
            if f.is_file():
                got = agent._describe(f)
                label = got.get("title") if got.get("title") != f.stem[:8] else got.get("first", "")
                break
    except (OSError, ValueError):
        label = ""
    val = str(label or "")[:120]
    with _CACHE_LOCK:
        if len(_TITLES) >= _MAX_TITLES:
            for k in [k for k, v in _TITLES.items() if now - v[0] >= 60]:
                _TITLES.pop(k, None)
            if len(_TITLES) >= _MAX_TITLES:
                _TITLES.clear()
        _TITLES[sid] = (now, val)
    return val


def _runs_by_sid():
    """session id -> its newest run card, from cards touched in the last day.
    The status folder holds ~900 cards; this stats them and reads the few
    that are fresh, every 15 s at most."""
    now = time.time()
    with _CACHE_LOCK:
        if now - _RUNS["at"] < 15:
            return _RUNS["by_sid"]
    out = {}
    cards = []
    try:
        from panes import runs
        with os.scandir(runs.STATUS_DIR) as it:
            for e in it:
                if not e.name.endswith(".json"):
                    continue
                try:
                    if now - e.stat().st_mtime < 86400:
                        cards.append(Path(e.path))
                except OSError:
                    continue
    except (ImportError, OSError):
        pass
    for f in cards:
        try:
            c = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(c, dict):
            continue
        sid = str(c.get("sid") or "")
        u = c.get("updated")
        upd = float(u) if isinstance(u, (int, float)) and not isinstance(u, bool) and math.isfinite(u) else 0.0
        if sid and (sid not in out or upd > out[sid]["updated"]):
            out[sid] = {"run": str(c.get("run") or f.stem), "title": str(c.get("title") or f.stem)[:80],
                        "updated": upd, "finished": bool(c.get("finished"))}
    with _CACHE_LOCK:
        _RUNS["at"], _RUNS["by_sid"] = now, out
    return out


def _others(agent, now):
    from panes import _workers
    from . import providers
    rows, age, ms, err = _workers.latest(home=agent._CLI_SESSIONS.parents[1])
    if rows is None:
        return {"rows": None, "scanning": not err, "error": err}
    pids, sids = _hosted(agent)
    rows = _workers.classify(rows, os.getpid(), pids, sids)
    runs = _runs_by_sid() if any(r["sid"] for r in rows) else {}
    out = []
    for r in rows:
        if r["kind"] == "here":
            continue
        w = r["where"] or {}
        where = ""
        if w:
            where = (f":{w['port']} " if w.get("port") else "") + Path(w.get("checkout") or "").name + \
                ("" if w.get("what") == "server" else " · agent host")
        title = _title(agent, r["sid"], r["cwd"]) if r["sid"] and providers.get_adapter(r["provider"]).caps.supports_ai_title else ""
        out.append({"pid": r["pid"], "started": r["started"], "age_s": round(now - r["started"]),
                    "provider": r["provider"], "kind": r["kind"], "how": r["how"],
                    "model": r["model"], "effort": r["effort"], "sid": r["sid"],
                    "label": title or r["name"] or Path(r["cwd"]).name or r["image"],
                    "unit": Path(r["cwd"]).name if r["cwd"] else "",
                    "cwd": r["cwd"], "launcher": r["launcher"], "agent_key": r.get("agent_key") or "",
                    "via": r["via"], "via_kind": r.get("via_kind", ""), "where": where,
                    "cpu": r["cpu"], "rss": r["rss"], "members": r["members"],
                    "status": r["status"], "run": runs.get(r["sid"]) if r["sid"] else None,
                    # this server's own sessions are filtered above; another user's are never offered
                    "stoppable": r["mine"]})
    order = {"headless": 0, "elsewhere": 1, "terminal": 2}
    out.sort(key=lambda x: (order.get(x["kind"], 3), -x["started"]))
    n = {k: sum(1 for r in rows if r["kind"] == k) for k in ("here", "headless", "elsewhere", "terminal")}
    return {"rows": out, "counts": n, "scan_ms": ms, "age_s": round(age, 1), "error": err}


def _auth_body(body):
    import panes.agent as agent
    b = body if isinstance(body, dict) else {}
    if not agent._authed(b):
        return agent, None, agent._forbid("this request did not come from the workbench page")
    return agent, b, None


def _stop_worker(q, body):
    """Stop one process from "Other agent processes", and everything under it."""
    import psutil
    from panes import _workers
    agent, b, denied = _auth_body(body)
    if denied:
        return denied
    raw_pid, raw_st = b.get("pid"), b.get("started")
    try:
        if isinstance(raw_pid, bool) or isinstance(raw_st, bool):
            raise TypeError("bool")
        pid, started = int(raw_pid), float(raw_st)
        if pid <= 0 or not math.isfinite(started):
            raise ValueError("range")
    except (TypeError, ValueError):
        return {"error": "pid and started are required"}
    try:
        proc = psutil.Process(pid)
        alive = abs(proc.create_time() - started) < 1.0 and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        alive = False
    except psutil.Error as e:
        return {"error": f"pid {pid}: {type(e).__name__}"}
    if not alive:
        _workers.invalidate(pid)
        return {"ok": True, "gone": True, "message": f"pid {pid} had already ended; nothing to stop"}
    pids, sids = _hosted(agent)
    rows = _workers.classify(_workers.scan(agent._CLI_SESSIONS.parents[1]), os.getpid(), pids, sids)
    row = next((r for r in rows if r["pid"] == pid and abs(r["started"] - started) < 1.0), None)
    if row is None:
        return {"error": f"pid {pid} is not an agent process any more; nothing stopped"}
    if row["kind"] == "here":
        return {"error": "that one is a session of this server: stop it from its pane"}
    if not row["mine"]:
        return {"error": f"pid {pid} belongs to another user; not stopped"}
    ok = _workers.kill_tree(pid)
    _workers.invalidate(pid if ok else None)
    if not ok:
        return {"error": f"pid {pid} did not exit after taskkill"}
    return {"ok": True, "stopped": pid, "processes": row["members"],
            "message": f"stopped pid {pid} and {row['members'] - 1} under it"}


def _forget(agent, key, s):
    """Take one session off the server. A dead process is just dropped; a
    session that never had a turn takes its empty transcript and sidecar with
    it; one with turns keeps them, so the picker can still resume it."""
    with agent._SWAP:
        with agent._SLOCK:
            agent._SESSIONS.pop(key, None)
    try:
        s.close()
    except Exception:
        pass
    if not s.turns:
        for f in (s.log, s.meta):
            try:
                if f and f.exists():
                    f.unlink()
            except OSError:
                pass


def _drop(q, body):
    """x on one card."""
    agent, b, denied = _auth_body(body)
    if denied:
        return denied
    key = str(b.get("key") or "")
    s = agent._SESSIONS.get(key)
    if s is None:
        return {"error": "no such session"}
    if s.busy:
        return {"error": "that session is mid-turn — interrupt it first"}
    _forget(agent, key, s)
    return {"ok": True, **_agents(q)}


def _sweep(q, body):
    """Dump every session whose process is gone."""
    agent, _b, denied = _auth_body(body)
    if denied:
        return denied
    gone = []
    for key, s in list(agent._SESSIONS.items()):
        p = s.proc
        if s.busy or (p and p.poll() is None):
            continue
        _forget(agent, key, s)
        gone.append(key)
    return {"ok": True, "dropped": gone, **_agents(q)}


def _restart(q, body):
    """The restart button (Ops > Agents, 2026-09-07): Windows handover.py --all."""
    agent, b, denied = _auth_body(body)
    if denied:
        return denied
    if True:                            # standalone: no handover script ships
        return {"error": "restart is not available in the standalone Workbench; on Linux the service manager owns the server "
                         "(code changes apply by themselves, see autoreload)"}
    raw_port = b.get("port")
    try:
        port = 0 if isinstance(raw_port, bool) else int(raw_port or 0)
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        return {"error": "port missing: the page must say which door it is on"}
    rows = agent._live_list() if not agent.DISABLED else []
    plan = {"sessions": len(rows), "mid_turn": sum(1 for r in rows if r.get("running")),
            "keys": [r["key"] for r in rows]}
    script = Path(__file__).resolve().parent.parent / "handover.py"
    args = [sys.executable, str(script), "--all", "--port", str(port), "--delay", "1"]
    plan["command"] = " ".join(args)
    if b.get("dry"):
        return {"ok": True, "dry": True, **plan}
    # detached, breakaway: it must survive the server it is about to kill
    flags = 0x00000008 | 0x00000200 | 0x01000000 | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(args, cwd=str(script.parent), creationflags=flags,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except OSError as e:
        import errlog                   # handled, but still a failure for Ops > Errors
        errlog.record("/api/ops/restart", e)
        return {"error": f"could not start the handover: {e}"}
    return {"ok": True, **plan}


def _remote():
    """The Remote that fronts the PHONE door.

    server.py is run as a script, so its module is `__main__`; a plain
    `import server` here would build a SECOND copy of it whose REMOTE is the
    disabled default, and the QR would come back saying remote mode is off
    while the phone door is serving happily. Ask the module that is actually
    running instead.
    """
    for name in ("__main__", "server"):
        m = sys.modules.get(name)
        if m is not None and getattr(m, "REMOTE", None) is not None:
            return m.REMOTE
    return None


def _phone(q, body):
    """The phone link, as a QR (first URL is the configured origin). Not the agent token: --remote without --remote-agent issues
    none, so the phone got a 403 (audit 17-12 P1-9). A POST route is GUARDED (X-Workbench + same Origin) and the remote door
    already demanded its cookie, which is what the page that asks holds."""
    rem = _remote()
    if rem is None or not getattr(rem, "enabled", False):
        return {"error": "remote mode is off — this server was started without "
                         "--remote, so there is no phone door to point at"}
    urls = rem.urls()
    if not urls:
        return {"error": "remote mode is on but no reachable address was found"}
    url = urls[0]
    # how long the login cookie lasts, from where remote_access sets it, so the card's words follow the code
    cookie_s = getattr(sys.modules.get(type(rem).__module__), "COOKIE_MAX_AGE", None)
    # A QR wants a light background and a quiet border to scan; this one is
    # deliberately NOT themed, in either colour scheme, for that reason.
    import qr_lite                      # our own (03-11): segno was a stranger's package inside this server for one picture
    picture = qr_lite.svg(url, scale=4, border=2, dark="#000000", light="#ffffff")
    return {"ok": True, "url": url, "urls": urls,
            "svg": picture,
            "tls": bool(getattr(rem, "tls", False)), "cookie_s": cookie_s}


def _errors(q):
    """Ops > Errors: the newest 50 error groups the server recorded, newest
    first, read from <checkout>/.workbench/logs/errors.jsonl (errlog.py), so a
    restart does not empty it. `log` is where the full tracebacks are."""
    import errlog
    from . import _fixwatch
    rows, kinds = errlog.recent(50), _fixwatch.state().get("kinds") or {}
    for g in rows:                     # what the fixer (tools/fixer.py) did about it
        g["fixer"] = _fixwatch.status_of(g, kinds)
    return {"errors": rows, "log": str(errlog.log_dir() / "server.log"),
            "fixer": _fixwatch.enabled(), "now": time.time()}


def _watcher(q):
    """Ops > Watch: the watcher's last view (tools/watcher, fleet-watcher.timer every minute). Read from its
    view.json, never imported: an import would put tools/watcher under the server's autoreload restart set."""
    p = Path(__file__).resolve().parents[2] / ".workbench" / "watcher" / "view.json"
    try:
        v = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"rows": [], "last_tick": None, "stale": True, "missing": True, "now": time.time()}
    now = time.time()
    last = v.get("last_tick") if isinstance(v, dict) else None
    if not isinstance(v, dict) or (last is not None and (not isinstance(last, (int, float)) or isinstance(last, bool) or not math.isfinite(last))):
        return {"rows": [], "last_tick": None, "stale": True, "missing": True, "now": now}
    v["now"] = now
    v["stale"] = not last or now - last > 300
    return v


def _fleetlog(q):
    """Ops > Log: who/what used which resource (tools/fleetlog.py, rows in .workbench/logs/fleet). Runs
    `fleetlog.py who --json` as a child, never imported: an import would put tools/ under the server's
    autoreload restart set. Query: resource (gpu,llm,net,slurm,unit,mem), since (00:30 | 2h | 23-10 00:30),
    service."""
    import re
    def arg(k, pat, default=""):
        v = str((q.get(k) or [default])[0] or default).strip()
        return v if re.fullmatch(pat, v) else default
    resource = arg("resource", r"[a-z,]{0,30}")
    since = arg("since", r"[0-9A-Za-z:\- ]{1,20}", "2h")
    service = arg("service", r"[A-Za-z0-9_.\-]{0,40}")
    script = Path(__file__).resolve().parents[2] / "tools" / "fleetlog.py"
    cmd = [sys.executable, str(script), "who", "--json", "--since", since, "--limit", "400"]
    if resource:
        cmd += ["--resource", resource]
    if service:
        cmd += ["--service", service]
    t0 = time.time()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rows = json.loads(r.stdout or "[]") if r.returncode == 0 else []
        if not isinstance(rows, list):
            rows = []
        err = "" if r.returncode == 0 else (r.stderr or "").strip()[-300:]
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        rows, err = [], str(e)[:300]
    return {"rows": rows[-400:], "error": err, "seconds": round(time.time() - t0, 2), "now": time.time()}


def _mem(q):
    """The server's own footprint, glibc's heap count and the last malloc_trim (panes/_memtrim.py)."""
    return _memtrim.report()


from . import _memtrim  # noqa: E402 - the keeper that hands freed heap back (17-11-2026)
_memtrim.start()

ROUTES = {"/api/ops/agents": _agents,
          "/api/ops/mem": _mem,
          "/api/ops/errors": _errors,
          "/api/ops/fleetlog": _fleetlog,
          "/api/ops/watcher": _watcher,
          "/api/ops/phone": _phone,
          "/api/ops/restart": _restart,
          "/api/ops/drop": _drop,
          "/api/ops/sweep": _sweep,
          "/api/ops/workers/stop": _stop_worker}
