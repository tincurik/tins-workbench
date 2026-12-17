"""OpenAI Codex as a second agent backend.

The user, 2026-09-06: "make it compatible that i use openai agents aswell
urgently". This is the half that does not touch the agent pane: find the CLI,
say honestly whether it can run, spawn a turn, and translate what it emits into
the event vocabulary the pane already renders. Wiring a cell's backend switch to
it is the next step and needs a server restart; this module does not, because a
`panes/` module with ROUTES and no PANE is a service, and hot reload mounts one.

HOW CODEX DIFFERS FROM CLAUDE, WHICH IS THE WHOLE DESIGN PROBLEM
---------------------------------------------------------------
`claude -p --input-format stream-json` is a LONG-LIVED process: one child holds
the conversation, turns are written to its stdin, and the pane's Session owns it
for hours. `codex exec` is not that. It takes ONE prompt, runs to completion and
exits; the conversation lives in a thread id on disk, and the next turn is a new
process with `codex exec resume <thread>`. So a codex cell is process-per-turn,
and the things Session does between turns — hibernate, idle reap, "is it still
alive" — have no meaning here. That is a simplification, not a limitation: there
is no orphan to leak and no session lock to break.

Consequences worth knowing before relying on it:
  · no permission prompts. Codex gates tools with a SANDBOX chosen at spawn
    (read-only / workspace-write / danger-full-access), not with a per-call
    question, so there is nothing to answer mid-turn and BYPASS is a spawn flag.
  · no token-level streaming of assistant text. Events arrive per ITEM, so text
    lands in paragraphs rather than a character at a time.
  · interrupting a turn means killing the process, and the thread keeps
    whatever it had committed.

WHAT IS OBSERVED HERE AND WHAT IS INFERRED
------------------------------------------
Observed on this machine against codex-cli 0.153.4 (unauthenticated, so the
turn failed — which still exercised the envelope):

    {"type":"thread.started","thread_id":"01a0754e-..."}
    {"type":"turn.started"}
    {"type":"error","message":"Reconnecting... 2/5 (unexpected status 401 ...)"}
    {"type":"item.completed","item":{"id":"item_0","type":"error","message":"..."}}
    {"type":"turn.failed","error":{"message":"unexpected status 401 ..."}}

So the ENVELOPE is certain: a `type` at top level, items carried under `item`
with their own `type`, failures under `error.message`. The item TYPES for real
work (agent_message, reasoning, command_execution, file_change) are inferred
from the shape of `item.completed` and are handled by name where known and by
fallback where not — an unknown item becomes a visible notice carrying its own
payload rather than being dropped. That fallback is the honest part: this
adapter will meet item types it has never seen, and the user should see them.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

# `codex exec -s`. workspace-write is the sensible default for an agent asked to
# do work; danger-full-access is the equivalent of the Claude pane's
# bypassPermissions and is what the "no prompts" mode means here.
SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
DEFAULT_SANDBOX = "workspace-write"
MAX_TEXT = 24000
_CLI = {"checked": False, "path": None, "tried": []}


def find_cli():
    """The codex executable, or None. A hit is cached like the claude one; a miss is looked up again next time (an
    update in progress or an install after start, 18-11-2026)."""
    if _CLI["checked"] and _CLI["path"] and Path(_CLI["path"]).exists():
        return _CLI["path"]
    tried, found = [], shutil.which("codex")
    tried.append(f"PATH: {found or 'not on PATH'}")
    if os.name == "nt":
        roots = [Path(found).parent] if found else []
        roots.append(Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "npm")
        for root in roots:
            package = root / "node_modules/@openai/codex/node_modules/@openai"
            binaries = list(package.glob("codex-win32-*/vendor/*/bin/codex.exe"))
            if binaries:
                found = str(max(binaries, key=lambda p: p.stat().st_mtime))
                tried.append(f"native: {found}")
                break
    if not found:
        # npm's global bin is not on PATH for a service started from the
        # Startup folder, which is exactly how this server comes up.
        for c in (Path(os.environ.get("APPDATA", "")) / "npm" / "codex.cmd",
                  Path(os.environ.get("APPDATA", "")) / "npm" / "codex",
                  Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd"):
            tried.append(str(c))
            if c.exists():
                found = str(c)
                break
    _CLI.update(checked=True, path=found, tried=tried)
    return found


def _run(args, timeout=60):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace",
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.SubprocessError) as e:
        return f"error: {e}"


def status(fresh=False):
    """Can a codex turn actually run right now, and if not, what is missing?

    Deliberately blunt about the answer. An agent backend that silently cannot
    authenticate looks identical to one that is merely slow, and the user should
    never have to guess which they are watching.
    """
    if fresh:
        _CLI["checked"] = False
    cli = find_cli()
    if not cli:
        return {"installed": False, "logged_in": False, "ready": False,
                "why": "codex is not installed. `npm i -g @openai/codex`",
                "tried": _CLI["tried"]}
    ver = _run([cli, "--version"], timeout=45).strip().splitlines()
    ver = ver[-1].strip() if ver else "?"
    out = _run([cli, "login", "status"], timeout=45)
    low = out.lower()
    logged = "not logged in" not in low and "logged in" in low
    key = bool(os.environ.get("OPENAI_API_KEY"))
    return {"installed": True, "version": ver, "logged_in": logged,
            "api_key_env": key, "ready": bool(logged or key),
            "cli": cli,
            "why": "" if (logged or key) else
                   "codex is installed but not authenticated. Run `codex login` "
                   "in a terminal (it opens a browser and uses your ChatGPT "
                   "subscription), or set OPENAI_API_KEY. Neither can be done "
                   "from here — login needs a browser you are sitting in front of."}


def argv(cwd, thread=None, model=None, sandbox=DEFAULT_SANDBOX, bypass=False):
    """The command line for ONE turn. The prompt goes on stdin, never argv.

    Same rule as the Claude pane: a prompt on a command line ends up in the
    process table, in logs, and in any crash report that scrapes one.
    """
    cli = find_cli()
    if not cli:
        raise RuntimeError("codex CLI not found; checked " + " | ".join(_CLI["tried"]))
    a = [cli, "exec", "--json", "--skip-git-repo-check", "-C", str(cwd)]
    if thread:
        # `resume` is a subcommand of exec, and it takes the thread id.
        a = [cli, "exec", "resume", str(thread),
             "--json", "--skip-git-repo-check", "-C", str(cwd)]
    if model:
        a += ["--model", model]
    if bypass:
        # The sandbox flag and this one are mutually exclusive: this IS the
        # "no prompts" setting, and it says so in its own name.
        a += ["--dangerously-bypass-approvals-and-sandbox"]
    elif sandbox in SANDBOXES:
        a += ["-s", sandbox]
    a += ["-"]                       # read the prompt from stdin
    return a


# ── translating codex events into the pane's vocabulary ────────────────────
# The pane renders: init, user, text, thinking, tool, tool_result, result,
# error, notice, stopped, proc, stderr. Everything below lands on one of those.

def _clip_text(text, limit=MAX_TEXT):
    """Clip a long text block keeping head + tail so trailing [done] ticks and Verdict lines survive."""
    text = str(text or "")
    if len(text) <= limit:
        return text
    sep = "\n...[truncated]...\n"
    if limit <= len(sep):
        return text[:limit]
    tail = min(7500, (limit - len(sep)) // 3)
    head = limit - len(sep) - tail
    return text[:head] + sep + (text[-tail:] if tail else "")


def _text_of(item):
    for k in ("text", "message", "content", "summary"):
        v = item.get(k)
        if isinstance(v, str) and v:
            return _clip_text(v)
        if isinstance(v, list):                 # [{type:'text',text:'...'}]
            parts = [str(p.get("text") or "") for p in v if isinstance(p, dict)]
            if any(parts):
                return _clip_text("".join(parts))
    return ""


def normalise(obj, state=None):
    """One codex event -> zero or more pane events.

    `state` is a dict the caller keeps across a turn, so a tool item that
    arrives as started-then-completed is rendered once and then resolved.
    """
    if not isinstance(obj, dict):
        return []
    state = state if state is not None else {}
    t = str(obj.get("type") or "")
    out = []

    if t == "thread.started":
        state["thread"] = obj.get("thread_id")
        out.append({"kind": "init", "session_id": obj.get("thread_id"),
                    "backend": "codex", "cwd": state.get("cwd", ""),
                    "model": state.get("model") or "codex"})
    elif t == "turn.started":
        state["t0"] = time.time()
    elif t in ("turn.completed", "turn.finished"):
        u = obj.get("usage")
        u = u if isinstance(u, dict) else {}
        out.append({"kind": "result", "backend": "codex",
                    "dur_ms": int((time.time() - state.get("t0", time.time())) * 1000),
                    "tok": {"in": u.get("input_tokens") or 0,
                            "out": u.get("output_tokens") or 0,
                            "cache_read": u.get("cached_input_tokens") or 0}})
    elif t == "turn.failed":
        msg = ((obj.get("error") or {}).get("message")
               if isinstance(obj.get("error"), dict) else obj.get("error"))
        out.append({"kind": "error", "text": str(msg or "the turn failed")[:MAX_TEXT]})
        out.append({"kind": "result", "backend": "codex", "failed": True})
    elif t == "error":
        # Codex emits retry chatter as `error` too ("Reconnecting... 2/5").
        # That is progress, not failure, and calling it an error trains the
        # user to ignore the word.
        msg = str(obj.get("message") or "")
        kind = "notice" if msg.startswith("Reconnecting") else "error"
        out.append({"kind": kind, "text": msg[:MAX_TEXT]})
    elif t.startswith("item."):
        item = obj.get("item")
        out += _item(t, item if isinstance(item, dict) else {}, state)
    elif t:
        out.append({"kind": "notice", "text": f"codex: {t}",
                    "raw": json.dumps(obj)[:2000]})
    return out


def _item(t, item, state):
    """An item event. Unknown types are SHOWN, never swallowed."""
    it = str(item.get("type") or "")
    iid = str(item.get("id") or "")
    done = t == "item.completed"

    if it in ("agent_message", "assistant_message", "message"):
        return [{"kind": "text", "text": _text_of(item)}] if done else []
    if it in ("reasoning", "thinking"):
        return [{"kind": "thinking", "text": _text_of(item)}] if done else []
    if it in ("command_execution", "local_shell_call", "shell"):
        cmd = item.get("command") or item.get("input") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        if not done:
            return [{"kind": "tool", "id": iid, "name": "Bash",
                     "summary": str(cmd)[:200], "input": json.dumps({"command": cmd})}]
        return [{"kind": "tool_result", "id": iid,
                 "is_error": bool(item.get("exit_code")),
                 "text": _text_of(item) or str(item.get("output") or "")[:MAX_TEXT]}]
    if it in ("file_change", "patch_apply", "apply_patch"):
        ch = item.get("changes") or item.get("files") or []
        names = [c.get("path", "?") if isinstance(c, dict) else str(c) for c in ch] \
            if isinstance(ch, list) else []
        if not done:
            return [{"kind": "tool", "id": iid, "name": "Edit",
                     "summary": ", ".join(names)[:200] or "file change",
                     "input": json.dumps(item)[:MAX_TEXT]}]
        return [{"kind": "tool_result", "id": iid, "is_error": False,
                 "text": ", ".join(names) or "applied"}]
    if it in ("mcp_tool_call", "tool_call", "function_call"):
        name = str(item.get("name") or item.get("tool") or "tool")
        if not done:
            return [{"kind": "tool", "id": iid, "name": name,
                     "summary": _text_of(item)[:200],
                     "input": json.dumps(item.get("arguments") or item)[:MAX_TEXT]}]
        return [{"kind": "tool_result", "id": iid, "is_error": False,
                 "text": _text_of(item)}]
    if it == "error":
        return [{"kind": "error", "text": _text_of(item)}] if done else []
    if it in ("todo_list", "plan"):
        return [{"kind": "notice", "text": _text_of(item) or "plan updated"}] if done else []
    if not done:
        return []
    # Never drop something just because this adapter has not met it yet.
    return [{"kind": "notice", "text": f"codex item: {it or 'unknown'}",
             "raw": json.dumps(item)[:2000]}]


def run(prompt, cwd, thread=None, model=None, sandbox=DEFAULT_SANDBOX,
        bypass=False, on_event=None, timeout=1800):
    """One turn, start to finish. Yields nothing; calls `on_event` per event.

    Returns {"thread": id, "ok": bool, "events": n, "text": final assistant text}.
    """
    st = {"cwd": str(cwd), "model": model, "thread": thread}
    args = argv(cwd, thread=thread, model=model, sandbox=sandbox, bypass=bypass)
    if __package__ != "panes":                                       # CLI use, as a script
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from panes import agentbox
    p = agentbox.popen(args, "codex", cwd=str(cwd), stdin=subprocess.PIPE,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, encoding="utf-8", errors="replace", bufsize=1)
    try:
        p.stdin.write(prompt)
    except OSError:
        pass
    finally:
        try: p.stdin.close()
        except OSError: pass
    # The deadline is a timer, not a check between stdout lines: a codex that went silent blocked `for line in p.stdout`
    # forever, and stderr is drained on its own thread, or a codex writing over the pipe buffer there blocked, fell
    # silent on stdout and hung the same way (bughunt Q3-27, 01-11; callers are unattended: burn, kernel harness, seats).
    err = []

    def drain():
        try:
            for ln in p.stderr:
                err.append(ln)
                del err[:-40]
        except (OSError, ValueError):
            pass
    drainer = threading.Thread(target=drain, daemon=True)
    drainer.start()
    timed_out = threading.Event()

    def _stop(wait_s=5):
        try: p.kill()
        except OSError: pass
        try: p.wait(timeout=wait_s)
        except subprocess.TimeoutExpired: pass

    def expire():
        timed_out.set()
        try: p.kill()
        except OSError: pass
    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    n, ok, texts = 0, True, []
    end = time.time() + timeout
    try:
        for line in p.stdout:
            line = line.strip()
            if not line or not line.startswith("{"):
                continue                     # codex logs to stdout too; skip non-JSON
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            for ev in normalise(obj, st):
                n += 1
                if ev["kind"] == "error":
                    ok = False
                if ev["kind"] == "text":
                    texts.append(ev.get("text", ""))
                if on_event:
                    on_event(ev)
            if time.time() > end:
                p.kill()
                ok = False
                break
    except BaseException:                # on_event raised: the child must not outlive the turn
        _stop()
        raise
    else:
        try:
            p.wait(timeout=20)
        except subprocess.TimeoutExpired:
            _stop()
            ok = False
    finally:
        timer.cancel()
        drainer.join(5)                  # its last line lands only at EOF, after codex exits (suite-nightly 26-11)
        for pipe in (p.stdout, p.stderr):
            close = getattr(pipe, "close", None)
            if close:
                try: close()
                except OSError: pass
    return {"thread": st.get("thread"), "ok": ok and not timed_out.is_set() and p.returncode == 0,
            "events": n, "text": "\n".join(texts).strip(), "code": p.returncode,
            "timed_out": timed_out.is_set(), "stderr": "".join(err)[-2000:]}


# ── the service ────────────────────────────────────────────────────────────
# ROUTES and no PANE: a service, per PANE_CONTRACT.md. Read-only, so the pane
# and the CLI can both ask "can this run yet" without starting anything.

def _status(q):
    return status(fresh=bool(q.get("fresh")))


ROUTES = {"/api/codex/status": _status}
