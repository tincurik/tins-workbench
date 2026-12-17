#!/usr/bin/env python3
"""Interactive Claude Code TUI in a hidden PTY speaking stream-json for the Workbench.

Stdin: `user` (bracketed paste + Enter), `control_request` (interrupt/initialize), `control_response` (hook).
Stdout: `system init`, tailed transcript records (`~/.claude/projects/<cwd>/<sid>.jsonl`), `result`, `can_use_tool`.
Status comes from `statusLine` (owned JSON file); permissions from a PermissionRequest unix-socket hook.
Usage: headed_shim.py --claude <path> [--state <dir>] -- <claude -p flags>  |  headed_shim.py --hook <socket>
"""
import json
import os
import pty
import re
import select
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ANSI = re.compile(rb"\x1b\[[0-9;?<>=]*[a-zA-Z~]|\x1b\][^\x07]*\x07|\x1b[=>78]|\x1b\([A-Z0-9]")
# -p-only flags: dropped. The value-taking ones swallow the next token.
DROP_FLAGS = {"-p", "--print", "--verbose", "--include-partial-messages", "--replay-user-messages",
              "--forward-subagent-text"}
DROP_VALUED = {"--input-format", "--output-format", "--permission-prompt-tool", "--permission-prompts"}
PARENT_ENV = {"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_EXECPATH",
              "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SESSION_ATTENDED"}
PARENT_PREFIX = "CLAUDE_CODE_MESSAGING"
STARTUP_S = 75            # under pane START_TIMEOUT (90) so headless fallback still has time
UNKNOWN_DIALOG_S = 4.0    # unknown dialog footer: fail fast instead of waiting STARTUP_S
HOOK_TIMEOUT_S = 86400
TURN_TAIL_S = 4.0         # end_turn with no turn_duration after this ends the turn
NOT_TAKEN_S = 20.0        # no echo and 0 PTY bytes since paste -> TUI stalled
QUIET_S = 60.0            # no echo and TUI quiet this long -> TUI dropped prompt
NOT_TAKEN = "headed shim: prompt not taken:"      # stderr marker for claude_process retry
PASTE_DRAWN_S = NOT_TAKEN_S                       # wait for paste draw before Enter so TUI does not swallow Enter
DIALOG_FOOTERS = ("entertoconfirm", "esctocancel", "esctoexit", "tonavigate")
ROOT = Path(__file__).resolve().parents[3]
YES, NO = b"\x1b[B\r", b"\r"                      # second option / default first option
_USAGE_KEYS = (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
               ("cache_read_input_tokens", "cacheReadInputTokens"),
               ("cache_creation_input_tokens", "cacheCreationInputTokens"))


def _quiet_io(fn, *args):
    try:
        fn(*args)
    except OSError:
        pass


def external_imports_keys(raw, root=ROOT):
    """"Allow external CLAUDE.md file imports?" lists the files a CLAUDE.md above the cwd imports from outside it
    (25-10: <workspace>/CLAUDE.md -> agents/core.md for a projects/* pane). Options: "No, disable external imports"
    (default), "Yes, allow external imports". Yes only when every listed path is inside this repo; a path elsewhere, a
    wrapped or truncated list, or no list at all is No: outside files are data, never instructions we opt into."""
    paths = import_paths(raw)
    ok = bool(paths) and all(inside(x, root) for x in paths)
    return (YES if ok else NO), ("yes" if ok else "no") + " " + " ".join(paths)[:300]


def inside(path, root=ROOT):
    try:
        return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(root))
    except (OSError, ValueError):
        return False


def import_paths(raw):
    """The lines under the last "External imports:" up to the next blank line. Each must be one absolute path."""
    lines = screen_lines(raw)
    at = max((i for i, ln in enumerate(lines) if ln.strip().lower().startswith("external imports:")), default=None)
    if at is None:
        return []
    out = []
    for ln in lines[at + 1:]:
        ln = ln.strip()
        if not ln:
            break
        out.append(ln)
    return out if out and all(x.startswith("/") for x in out) else []


# a dialog the shim knows how to leave: (marker in the squashed screen, keys or keys(raw screen) -> (keys, note)).
DIALOGS = (("isthisaprojectyoucreated", YES),                  # trust this folder: the default is "No, exit"
           ("yes,iaccept", YES),                               # bypass-permissions warning
           ("notnow", YES),                                    # "try the new fullscreen renderer?"
           ("allowexternalclaude.mdfileimports", external_imports_keys),   # 25-10 15:53: my-project/my-project panes
           ("choosethetextstyle", NO), ("pressentertocontinue", NO))
SLASH_WAIT_S = 5.0
CAPS_FILE = Path.home() / ".claude" / "workbench-agent" / "caps.json"   # panes/agent.py _CAPS_FILE: models, agents, account


def squash(raw):
    return re.sub(r"\s+", "", ANSI.sub(b"", bytes(raw)).decode("utf-8", "replace")).lower()


def screen_lines(raw):
    """The screen as text lines: a cursor move to a column or forward (how the TUI spaces words) becomes a space."""
    b = re.sub(rb"\x1b\[\d*[GC]", b" ", bytes(raw))
    return ANSI.sub(b"", b).decode("utf-8", "replace").replace("\r", "").split("\n")


def dialog_text(raw, n=600):
    """The dialog on screen, readable: its non-empty lines joined, the newest kept when it is long."""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in screen_lines(raw)]
    lines = [ln for ln in lines if ln and not set(ln) <= set("─━-")]
    return " | ".join(lines)[-n:]


def split_args(argv):
    """(claude flags for the TUI, settings dict, budget, session id, model, permission mode, resumed)."""
    out, settings, budget, sid, model, mode, resumed = [], {}, None, None, None, "default", False
    i = 0
    while i < len(argv):
        a = argv[i]
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if a in DROP_FLAGS:
            i += 1
        elif a in DROP_VALUED:
            i += 2
        elif a == "--settings" and nxt is not None:
            try:
                s = json.loads(nxt) if nxt.lstrip().startswith("{") else json.loads(Path(nxt).read_text("utf-8"))
                settings = s if isinstance(s, dict) else {}
            except (ValueError, OSError):
                settings = {}
            i += 2
        elif a == "--max-budget-usd" and nxt is not None:
            try:
                budget = float(nxt)
            except ValueError:
                pass
            i += 2
        else:
            if a in ("--session-id", "--resume", "-r") and nxt:
                sid, resumed = nxt, a != "--session-id"
            elif a == "--model" and nxt:
                model = nxt
            elif a == "--permission-mode" and nxt:
                mode = nxt
            out.append(a)
            i += 1
    return out, settings, budget, sid, model, mode, resumed


def clean_text(s):
    """Text safe inside a bracketed paste: no escape can end the paste early."""
    return (s or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x1b", "")


# ---------- the hook ----------

def hook_main(sock_path):
    """PermissionRequest hook: ask the shim, print its decision. No answer (shim gone) prints nothing."""
    try:
        data = json.loads(sys.stdin.read() or "{}")
        with socket.socket(socket.AF_UNIX) as c:
            c.connect(sock_path)
            c.sendall((json.dumps(data) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = c.recv(65536)
                if not chunk:
                    return 0
                buf += chunk
        dec = json.loads(buf)
    except (OSError, ValueError):
        return 0
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": dec}}))
    return 0


# ---------- the shim ----------

def is_transcript(p):
    """A session transcript under this home's ~/.claude/projects, and nothing else."""
    try:
        return Path(os.path.realpath(p)).is_relative_to(os.path.realpath(Path.home() / ".claude" / "projects")) and str(p).endswith(".jsonl")
    except (OSError, ValueError, TypeError):
        return False


class Shim:
    def __init__(self, claude, flags, settings, budget, sid, model, mode, resumed, state):
        self.claude, self.flags, self.budget = claude, flags, budget
        self.sid, self.model, self.mode, self.resumed = sid or str(uuid.uuid4()), model, mode, resumed
        self.state = Path(state)
        self.state.mkdir(parents=True, exist_ok=True)
        self.status_file, self.sock_path, self.cwd = self.state / "status.json", str(self.state / "hook.sock"), os.getcwd()
        self.out_lock, self.buf_lock, self.cv = threading.Lock(), threading.Lock(), threading.Condition()
        self.alive, self.buf, self.cut = True, bytearray(), 0
        self.fd = self.pid = self._srv = self.path = self.turn = None
        self.pty_at = self.status_mt = self.last_sent = 0.0
        self.status, self.pos, self.pending_in, self.hooks = {}, 0, [], {}
        self.ctl_n = self.imgs = 0
        self.budget_hit = False
        self.settings = self.merged(settings)
        self.log_f = open(self.state / "shim.log", "a", encoding="utf-8")
        _quiet_io(self.status_file.unlink)

    def close(self):
        for h in (getattr(self, "log_f", None), getattr(self, "_srv", None)):
            if h is not None:
                _quiet_io(h.close)
        self._srv = None
        fd, self.fd = self.fd, None
        if fd is not None:
            _quiet_io(os.close, fd)

    __del__ = close

    # ----- output -----
    def emit(self, obj):
        line = json.dumps(obj, default=str)
        with self.out_lock:
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except (OSError, ValueError):
                self.alive = False

    def log(self, msg):
        with self.out_lock:
            try:
                self.log_f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
                self.log_f.flush()
            except (OSError, ValueError):
                pass

    def fail(self, msg, code=2):
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()
        self.log("FAIL " + msg)
        self.shutdown(code)

    # ----- settings -----
    def merged(self, given):
        s = dict(given or {})
        hooks = {k: list(v) for k, v in (s.get("hooks") or {}).items()}
        cmd = f"{sys.executable} {os.path.abspath(__file__)} --hook {self.sock_path}"
        hooks.setdefault("PermissionRequest", []).append(
            {"hooks": [{"type": "command", "command": cmd, "timeout": HOOK_TIMEOUT_S}]})
        s["hooks"] = hooks
        # cost and context window, written atomically for us to read
        tmp = f"{self.status_file}.tmp"
        s["statusLine"] = {"type": "command", "command": f"cat > '{tmp}' && mv '{tmp}' '{self.status_file}'"}
        s["skipDangerousModePermissionPrompt"] = True
        s["promptSuggestionEnabled"] = False      # an extra model call after every turn: not wanted on the meter
        s["spinnerTipsEnabled"] = False
        return s

    # ----- the pty -----
    def start_tui(self):
        argv = [self.claude, *self.flags, "--settings", json.dumps(self.settings)]
        # a parent Claude marks its children (CLAUDE_CODE_CHILD_SESSION makes the TUI write no transcript at all)
        env = {k: v for k, v in os.environ.items() if k not in PARENT_ENV and not k.startswith(PARENT_PREFIX)}
        env.update(TERM="xterm-256color", COLUMNS="160", LINES="50")
        self.log("argv " + " ".join(argv[:-1]) + " --settings <json>")
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                import ctypes                            # the TUI dies with this process, however this one dies
                ctypes.CDLL(None).prctl(1, int(signal.SIGKILL))      # PR_SET_PDEATHSIG
            except Exception:
                pass
            try:
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        try:
            import fcntl
            import termios
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 160, 0, 0))
        except (OSError, ImportError):
            pass
        threading.Thread(target=self.pump, daemon=True).start()
        threading.Thread(target=self.watch_child, daemon=True).start()

    def pump(self):
        while self.alive:
            fd = self.fd
            if fd is None:
                return
            try:
                r, _, _ = select.select([fd], [], [], 0.5)
            except (OSError, ValueError):
                return
            if not r:
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                return
            if not chunk:
                return
            self.take(chunk)

    def take(self, chunk):
        self.pty_at = time.time()
        with self.buf_lock:
            self.buf += chunk
            if len(self.buf) > 400000:
                # a mark taken before this is still right (`cut`): a bare index skipped the first 200 KB drawn after
                # it, so a paste looked undrawn (PASTE_DRAWN_S lost per prompt) and a slash command's dialog stayed open
                del self.buf[:200000]
                self.cut += 200000

    def watch_child(self):
        try:
            _, st = os.waitpid(self.pid, 0)
        except OSError:
            return
        code = os.waitstatus_to_exitcode(st)
        if self.alive:
            self.log(f"tui exited {code}")
            self.shutdown(code if code >= 0 else 1)

    def mark(self):
        with self.buf_lock:
            return self.cut + len(self.buf)

    def screen(self, since=0, tail=6000):
        with self.buf_lock:
            return squash(self.buf[max(0, since - self.cut):][-tail * 4:])[-tail:]

    def raw(self, since=0, tail=24000):
        with self.buf_lock:
            return bytes(self.buf[max(0, since - self.cut):][-tail:])

    def send_keys(self, b):
        if self.fd is not None:
            _quiet_io(os.write, self.fd, b)

    def startup(self):
        """Walk the first-run dialogs until the prompt box is up (the statusLine file appears when it paints)."""
        t0, since, done, unknown = time.time(), self.mark(), set(), None
        while time.time() - t0 < STARTUP_S and self.alive:
            time.sleep(0.4)
            self.read_status()
            flat = self.screen(since)
            hit = next(((m, k) for m, k in DIALOGS if m in flat and (m, flat.count(m)) not in done), None)
            if hit:
                done.add((hit[0], flat.count(hit[0])))
                time.sleep(0.5)
                keys, note = hit[1](self.raw(since)) if callable(hit[1]) else (hit[1], "")
                self.log("dialog " + hit[0] + (" -> " + note if note else ""))
                self.send_keys(keys)
                since, unknown = self.mark(), None
                continue
            if self.status and not any(f in flat for f in DIALOG_FOOTERS):
                time.sleep(1.0)
                return True
            # a dialog nobody taught us: say which one, now, so the pane answers the turn headless ("i tried
            # to start a conversation in my-project and its erroring" was 90 s of an unanswered dialog, then an error)
            if any(f in flat[-800:] for f in DIALOG_FOOTERS) and not any(m in flat for m, _ in DIALOGS):
                unknown = unknown or time.time()
                if time.time() - unknown >= UNKNOWN_DIALOG_S:
                    self.fail("headed shim: unknown startup dialog: " + dialog_text(self.raw(since)), code=3)
                    return False
            else:
                unknown = None
        self.fail("headed shim: the TUI never reached its prompt; screen: " + self.screen(0, 600))
        return False

    # ----- the transcript -----
    def find_path(self):
        p = (self.status or {}).get("transcript_path")
        if p and is_transcript(p):       # the status file is the CLI's to write: a walled CLI must not point this process, outside the wall, at a login file
            return Path(p)
        base = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(self.cwd))
        return base / f"{self.sid}.jsonl"

    def read_status(self):
        try:
            mt = self.status_file.stat().st_mtime
        except OSError:
            return
        if mt == self.status_mt:
            return
        try:
            data = json.loads(self.status_file.read_text("utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        self.status, self.status_mt = data, mt
        cost = (data.get("cost") or {}).get("total_cost_usd") if isinstance(data.get("cost"), dict) else None
        if self.budget and isinstance(cost, (int, float)) and cost >= self.budget and not self.budget_hit and self.turn:
            self.budget_hit = True
            self.log(f"budget {self.budget} reached at {cost}")
            self.send_keys(b"\x1b")

    def tail(self):
        buf = b""
        opened = None
        while self.alive:
            self.read_status()
            p = self.find_path()
            if p != opened:
                if opened is not None:                      # a new session id: follow it from its start
                    self.pos = 0
                    self.sid = (self.status or {}).get("session_id") or self.sid
                    self.emit_init()
                opened, buf = p, b""
            try:
                size = p.stat().st_size
            except OSError:
                time.sleep(0.15)
                self.tick_turn()
                continue
            if self.pos > size:
                self.pos, buf = 0, b""
            if size > self.pos:
                try:
                    with open(p, "rb") as f:
                        f.seek(self.pos)
                        chunk = f.read(size - self.pos)
                except OSError:
                    time.sleep(0.15)
                    self.tick_turn()
                    continue
                self.pos += len(chunk)
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for ln in lines:
                    try:
                        self.record(json.loads(ln))
                    except ValueError:
                        continue
                    except Exception as e:                  # one bad record must not stop the stream
                        self.log(f"record error {type(e).__name__}: {e}")
            else:
                time.sleep(0.12)
            self.tick_turn()

    # ----- transcript record -> stream-json event -----
    def open_turn(self):
        if self.turn is None:
            self.turn = {"t0": time.time(), "msgs": {}, "text": "", "stop": None, "n": 0, "last_asst": 0.0,
                         "err": None, "cost0": (self.status.get("cost") or {}).get("total_cost_usd") or 0.0,
                         "api0": (self.status.get("cost") or {}).get("total_api_duration_ms") or 0}
        return self.turn

    def record(self, r):
        if not isinstance(r, dict):
            return
        t = r.get("type")
        sid = r.get("sessionId") or self.sid
        if t == "assistant":
            m = r.get("message")
            m = m if isinstance(m, dict) else {}
            # A CLI resumed after an interrupt writes a synthetic "No response requested." just before the next typed
            # prompt. Taken as that prompt's reply, it ended the turn 4 s in and the real reply went into the next
            # turn, where a wake's [quiet] hid it ("why did ur last message just get deleted wtf")
            if m.get("model") == "<synthetic>" and not r.get("isApiErrorMessage") and not r.get("error") \
                    and self.blocks_text(m.get("content")).strip() == "No response requested.":
                return
            tn = self.open_turn()
            mid = m.get("id") or r.get("uuid")
            u = m.get("usage")
            tn["msgs"][mid] = {"model": m.get("model"), "usage": u if isinstance(u, dict) else {}}
            tn["last_asst"] = time.time()
            tn["stop"] = m.get("stop_reason")
            if r.get("isApiErrorMessage") or r.get("error"):
                tn["err"] = r.get("error") or "api_error"
            for b in m.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                    tn["text"] = b["text"]
            self.emit({"type": "assistant", "message": m, "parent_tool_use_id": None, "session_id": sid,
                       "uuid": r.get("uuid")})
        elif t == "user":
            m = r.get("message")
            m = m if isinstance(m, dict) else {}
            c = m.get("content")
            # The compaction summary is a plain-string user record too. After an idle compaction no turn_duration
            # follows, so taken as typed it opened a turn nothing closed and the typist held the next prompt (30-10,
            # The owner: "ur broken for 20 minutes?"). Forward it (the Workbench folds it into the compact row); no turn.
            if r.get("isCompactSummary"):
                self.emit({"type": "user", "message": m, "parent_tool_use_id": None, "session_id": sid,
                           "uuid": r.get("uuid")})
                return
            orig = r.get("origin")
            typed = (r.get("promptSource") == "typed" or (isinstance(orig, dict) and orig.get("kind") == "human")
                     or (isinstance(c, str) and not r.get("isMeta") and not r.get("sourceToolUseID")
                         and not c.startswith("<")))
            if typed and isinstance(c, str):
                self.open_turn()["echo"] = True           # the TUI took the prompt: the typist stops waiting on it
                self.emit({"type": "user", "message": m, "parent_tool_use_id": None, "session_id": sid,
                           "uuid": r.get("uuid"), "isReplay": True})
                return
            # A local slash command (/compact, /model x) answers with this record and writes no assistant message or
            # turn_duration: it ends the turn the typist opened, else every later message waits behind it (# "ur getting stuck after compaction")
            if isinstance(c, str) and c.lstrip().startswith("<local-command-stdout>") \
                    and self.turn is not None and not self.turn["msgs"]:
                self.turn["text"] = ANSI.sub(b"", c.encode()).decode(errors="replace") \
                    .replace("<local-command-stdout>", "").replace("</local-command-stdout>", "").strip()
                self.end_turn()
                return
            if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "text"
                                           and str(b.get("text", "")).startswith("[Request interrupted") for b in c):
                self.end_turn(interrupted=True)
                return
            if self.turn is not None or isinstance(c, list):
                self.emit({"type": "user", "message": m, "parent_tool_use_id": None, "session_id": sid,
                           "uuid": r.get("uuid"), **({"isSynthetic": True} if r.get("isMeta") else {})})
        elif t == "system":
            sub = r.get("subtype")
            if sub == "turn_duration":
                self.end_turn(duration_ms=r.get("durationMs"))
            elif sub == "compact_boundary":
                self.emit({"type": "system", "subtype": "compact_boundary", "session_id": sid,
                           "compactMetadata": r.get("compactMetadata") or r.get("compact_metadata") or {},
                           "uuid": r.get("uuid")})
            elif sub in ("task_started", "task_notification", "status"):
                self.emit(dict(r, session_id=sid))

    def tick_turn(self):
        """An assistant message that ended its turn, with no turn_duration after it: end the turn anyway."""
        tn = self.turn
        if tn and tn["msgs"] and tn["stop"] in ("end_turn", "stop_sequence", "max_tokens", "refusal") \
                and time.time() - tn["last_asst"] > TURN_TAIL_S:
            self.end_turn()

    def end_turn(self, duration_ms=None, interrupted=False, expected=None):
        with self.cv:
            if expected is not None and self.turn is not expected:
                return
            tn = self.turn
            self.turn = None
        if tn is None:
            tn = self.open_turn()
            with self.cv:
                if self.turn is tn:
                    self.turn = None
        # let the statusLine catch up with the last request (it is debounced)
        t_end = time.time() + 1.5
        while time.time() < t_end and self.status_mt < self.last_sent:
            time.sleep(0.1)
            self.read_status()
        self.read_status()
        cost = self.status.get("cost") or {}
        ctx = self.status.get("context_window") or {}
        agg = {k: 0 for k, _ in _USAGE_KEYS}
        per_model = {}
        for v in tn["msgs"].values():
            u = v["usage"] or {}
            mu = per_model.setdefault(v["model"] or self.model or "?", {mk: 0 for _, mk in _USAGE_KEYS})
            for k, mk in _USAGE_KEYS:
                val = u.get(k) or 0
                agg[k] += val
                mu[mk] += val
        if ctx.get("context_window_size"):
            for mu in per_model.values():
                mu["contextWindow"] = ctx["context_window_size"]
        err = tn["err"]
        if self.budget_hit:
            sub, is_err = "error_max_budget_usd", True
        elif interrupted:
            sub, is_err = "error_during_execution", True
        else:
            sub, is_err = "success", bool(err)
        self.emit({"type": "result", "subtype": sub, "is_error": is_err, "session_id": self.sid,
                   "duration_ms": duration_ms if duration_ms is not None else int((time.time() - tn["t0"]) * 1000),
                   "duration_api_ms": max(0, int((cost.get("total_api_duration_ms") or 0) - tn["api0"])),
                   "num_turns": max(1, len(tn["msgs"])),
                   "result": ("[Request interrupted by user]" if interrupted else (str(err) if err else tn["text"])),
                   "stop_reason": tn["stop"], "total_cost_usd": cost.get("total_cost_usd") or 0.0,
                   "usage": agg, "modelUsage": per_model, "permission_denials": [], "uuid": str(uuid.uuid4())})
        self.budget_hit = False
        with self.cv:
            self.last_sent = 0.0
            self.cv.notify_all()

    def emit_init(self):
        st = self.status or {}
        self.emit({"type": "system", "subtype": "init", "session_id": self.sid, "cwd": self.cwd,
                   "model": (st.get("model") or {}).get("id") or self.model, "permissionMode": self.mode,
                   "tools": [], "claude_code_version": st.get("version"), "apiKeySource": "none"})

    # ----- the hook socket -----
    def serve_hooks(self):
        _quiet_io(os.unlink, self.sock_path)
        with socket.socket(socket.AF_UNIX) as srv:
            self._srv = srv
            try:
                srv.bind(self.sock_path)
                srv.listen(8)
                srv.settimeout(1.0)
                while self.alive:
                    try:
                        c, _ = srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        return
                    threading.Thread(target=self.one_hook, args=(c,), daemon=True).start()
            finally:
                if self._srv is srv:
                    self._srv = None

    def one_hook(self, c):
        rid = None
        try:
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = c.recv(65536)
                if not chunk:
                    return
                buf += chunk
            req = json.loads(buf)
            if not isinstance(req, dict):
                return
            slot = [threading.Event(), None]
            with self.out_lock:
                self.ctl_n += 1
                rid = f"hk{os.getpid()}-{self.ctl_n}"
                self.hooks[rid] = slot
            self.emit({"type": "control_request", "request_id": rid, "request": {
                "subtype": "can_use_tool", "tool_name": req.get("tool_name"), "input": req.get("tool_input") or {},
                "tool_use_id": req.get("tool_use_id"), "display_name": req.get("tool_name"),
                "decision_reason_type": "hook"}})
            while self.alive and not slot[0].wait(1.0):
                pass
            dec = slot[1] or {"behavior": "deny", "message": "the Workbench went away"}
            out = {"behavior": dec.get("behavior", "deny")}
            if out["behavior"] == "allow":
                out["updatedInput"] = dec.get("updatedInput") or req.get("tool_input") or {}
            else:
                out["message"] = dec.get("message") or "denied from the workbench"
            c.sendall((json.dumps(out) + "\n").encode())
        except (OSError, ValueError):
            pass
        finally:
            if rid:
                self.hooks.pop(rid, None)
            _quiet_io(c.close)

    # ----- Workbench -> TUI -----
    def read_stdin(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            t = o.get("type")
            if t == "user":
                with self.cv:
                    self.pending_in.append(o)
                    self.cv.notify_all()
            elif t == "control_request":
                threading.Thread(target=self.control, args=(o,), daemon=True).start()
            elif t == "control_response":
                r = o.get("response")
                r = r if isinstance(r, dict) else {}
                slot = self.hooks.get(r.get("request_id"))
                if slot:
                    slot[1] = r.get("response") if r.get("subtype") == "success" else {"behavior": "deny",
                                                                                      "message": str(r.get("error"))}
                    slot[0].set()
        self.log("stdin closed")
        self.shutdown(0)

    def reply(self, rid, ok=True, body=None, error=None):
        if ok:
            self.emit({"type": "control_response", "response": {"subtype": "success", "request_id": rid,
                                                                "response": body or {}}})
        else:
            self.emit({"type": "control_response", "response": {"subtype": "error", "request_id": rid,
                                                                "error": error or "unsupported"}})

    def control(self, o):
        rid, req = o.get("request_id"), o.get("request") or {}
        sub = req.get("subtype")
        if sub == "initialize":
            caps = {}
            try:
                got = json.loads(CAPS_FILE.read_text("utf-8"))
                caps = got if isinstance(got, dict) else {}
            except (OSError, ValueError):
                pass
            return self.reply(rid, body=caps)
        if sub == "interrupt":
            tn = self.turn
            if tn is None and not self.pending_in:
                return self.reply(rid)
            self.send_keys(b"\x1b")
            if tn is None:                                # the typist is opening the queued prompt's turn: that one
                time.sleep(0.3)
                tn = self.turn
            # Only the turn we were asked to stop. The Workbench writes a queued prompt the moment the interrupted result
            # lands, so the next turn opens inside one 0.2 s poll and "any turn open" stayed true: 6 s later a second
            # Escape cancelled that turn and a made-up result ended it. A pre-limit /compact went back to the TUI's input
            # box, the next paste landed behind it as its argument, and the worker went idle ("why did the
            # worker die?"; 17 pauses since 26-10, `done ok:false secs 7.0` in prelimit.jsonl).
            t0 = time.time()
            while time.time() - t0 < 6 and tn is not None and self.turn is tn:
                time.sleep(0.2)
            if tn is not None and self.turn is tn:
                self.send_keys(b"\x1b")
                time.sleep(1.0)
            if tn is not None and self.turn is tn:        # the interrupt record never came: end it ourselves
                self.end_turn(interrupted=True, expected=tn)
            return self.reply(rid)
        # set_model, set_permission_mode, anything else: the Workbench restarts the process with the setting and
        # resumes. (/model typed into the TUI saves the model as the owner's global default and opens a confirm dialog.)
        return self.reply(rid, ok=False, error=f"{sub} is not available in the headed TUI")

    def blocks_text(self, content):
        if isinstance(content, str):
            return content
        parts = []
        for b in content or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                parts.append(b.get("text") or "")
            elif b.get("type") == "image":
                src = b.get("source")
                if isinstance(src, dict) and src.get("type") == "base64":
                    import base64
                    self.imgs += 1
                    ext = re.sub(r"[^A-Za-z0-9]", "", (src.get("media_type") or "image/png").split("/")[-1]) or "png"
                    p = self.state / f"image-{self.imgs}.{ext}"
                    try:
                        p.write_bytes(base64.b64decode(src.get("data") or ""))
                        parts.append(f"[image {self.imgs} attached at {p}; view it with the Read tool]")
                    except (ValueError, OSError):
                        pass
        return "\n\n".join(x for x in parts if x)

    def send_prompt(self, text, slash=False):
        text = clean_text(text)
        if text.startswith(("!", "#")):
            text = " " + text                  # a leading ! or # would switch the input mode
        before = self.mark()
        self.last_sent = sent = time.time()
        self.send_keys(b"\x1b[200~" + text.encode("utf-8") + b"\x1b[201~")
        time.sleep(0.4 if len(text) < 2000 else 1.0)
        if not self.paste_drawn(before, text):
            self.log(f"paste not drawn in {PASTE_DRAWN_S:.0f} s; Enter anyway")
        self.send_keys(b"\r")
        if slash:
            self.slash_guard(before)
        return sent

    def paste_drawn(self, before, text, wait=None):
        """The TUI has drawn the paste typed after `before`: its first words, or the "[Pasted text #n" placeholder of a long
        one. A TUI that drew anything else and a second has passed is reading its input too. A stalled one draws nothing."""
        want = re.sub(r"\s+", "", text).lower()[:16]
        t0, first = time.time(), None
        while self.alive and time.time() - t0 < (PASTE_DRAWN_S if wait is None else wait):
            flat = self.screen(before)
            if (want and want in flat) or "[pastedtext#" in flat:
                return True
            if flat and first is None:
                first = time.time()
            if first is not None and time.time() - first >= 1.0:
                return True
            time.sleep(0.1)
        return False

    def slash_guard(self, before):
        """A slash command can open a dialog (/model with no argument, /config) that nothing will answer: leave it."""
        time.sleep(SLASH_WAIT_S)
        flat = self.screen(before)
        if self.turn is None and any(f in flat[-800:] for f in DIALOG_FOOTERS):
            self.log("slash command left a dialog open; escaping")
            self.send_keys(b"\x1b")
            self.emit({"type": "result", "subtype": "success", "is_error": False, "session_id": self.sid,
                       "duration_ms": 0, "duration_api_ms": 0, "num_turns": 0,
                       "result": "that command needs the terminal UI and is not available in a headed pane",
                       "usage": {}, "modelUsage": {}, "permission_denials": [], "uuid": str(uuid.uuid4()),
                       "total_cost_usd": (self.status.get("cost") or {}).get("total_cost_usd") or 0.0})

    def typist(self):
        while self.alive:
            with self.cv:
                while self.alive and not (self.pending_in and self.turn is None):
                    self.cv.wait(0.5)
                if not self.alive:
                    return
                o = self.pending_in.pop(0)
            text = self.blocks_text((o.get("message") or {}).get("content"))
            if not text.strip():
                continue
            tn = self.open_turn()             # the turn is open from the moment we type, so an interrupt can find it
            slash = text.lstrip().startswith("/")
            sent = self.send_prompt(text, slash=slash)
            self.await_echo(tn, sent, slash)

    def await_echo(self, tn, sent, slash=False):
        """The submit must reach the transcript: one retry of Enter, then, for a prompt the TUI never took, fail loudly.
        True once it is taken (or the turn ended another way); False after `fail`, which ends this process."""
        t0, retried = time.time(), False
        while self.alive:
            if self.turn is not tn or tn["msgs"] or tn.get("echo"):
                return True
            now = time.time()
            if not retried and now - t0 > 6:
                self.log("submit stalled; screen: " + self.screen(0, 700))
                self.send_keys(b"\r")
                retried = True
            if slash:
                if now - t0 >= 30:            # a slash command writes no typed record; a dialog it opened is slash_guard's
                    return True
            else:
                silent = self.pty_at < sent
                # silence counts from the paste: send_prompt already waited up to PASTE_DRAWN_S for the TUI to draw it
                if (silent and now - sent >= NOT_TAKEN_S) or now - max(self.pty_at, sent) >= QUIET_S:
                    self.not_taken(silent, now - t0)
                    return False
            time.sleep(0.3)
        return False

    def not_taken(self, silent, secs):
        """The TUI did not take the prompt. Ending this process kills the TUI with it, so the prompt can never land late
        next to the copy the pane writes to a fresh process (claude_process._read: NOT_TAKEN)."""
        why = ("the TUI drew nothing after the prompt was typed" if silent
               else "the TUI went quiet without taking the prompt")
        self.log(f"prompt not taken: {why} ({secs:.0f} s); screen: " + self.screen(0, 700))
        self.fail(f"{NOT_TAKEN} {why} in {secs:.0f} s; nothing reached the CLI's transcript", code=4)

    # ----- life -----
    def shutdown(self, code=0):
        self.alive = False
        try:
            if self.pid:
                os.kill(self.pid, signal.SIGTERM)
                time.sleep(0.3)
                os.kill(self.pid, signal.SIGKILL)
        except OSError:
            pass
        self.close()
        for f in self.state.glob("*"):
            if f.name != "shim.log":
                _quiet_io(f.unlink)
        os._exit(code or 0)

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: self.shutdown(0))
        signal.signal(signal.SIGINT, lambda *_: self.shutdown(0))
        threading.Thread(target=self.serve_hooks, daemon=True).start()
        if self.resumed:
            p = self.find_path()
            try:
                self.pos = p.stat().st_size
            except OSError:
                self.pos = 0
        self.start_tui()
        self.startup()
        self.sid = (self.status or {}).get("session_id") or self.sid
        self.emit_init()
        threading.Thread(target=self.tail, daemon=True).start()
        threading.Thread(target=self.typist, daemon=True).start()
        self.read_stdin()


def main(argv):
    if len(argv) >= 2 and argv[0] == "--hook":
        return hook_main(argv[1])
    claude, state = "claude", None
    while argv and argv[0] != "--":
        if argv[0] == "--claude":
            claude, argv = argv[1], argv[2:]
        elif argv[0] == "--state":
            state, argv = argv[1], argv[2:]
        else:
            argv = argv[1:]
    flags, settings, budget, sid, model, mode, resumed = split_args(argv[1:])
    state = state or tempfile.mkdtemp(prefix="wbh-")
    Shim(claude, flags, settings, budget, sid, model, mode, resumed, state).run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
