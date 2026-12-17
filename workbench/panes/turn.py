"""Turn-taking service — tells hands-free conversation (static/ptt.js) when the owner has finished talking.

Before this, hands-free stopped after 1.4 s under a loudness threshold, so a thinking pause sent half a sentence. Now the
browser streams its microphone here in fifth-of-a-second pieces while it listens; panes/_turn_worker.py runs Silero VAD
on every 32 ms and asks Smart Turn v3.2 at each pause whether the sentence is over ("so it doesn't
interrupt me when I'm speaking"). If this service is down the browser falls back to the old loudness rule.

The worker lives in its own process (native ONNX code), started on first use, restarted if it died, stopped after IDLE_S.
ROUTES and no PANE: a service, not a pane.
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from panes._live import keep

HERE = Path(__file__).resolve().parent
WORKER = HERE / "_turn_worker.py"
IDLE_S = int(os.environ.get("WB_TURN_IDLE_S", 20 * 60))
LOAD_S = 30
STEP_S = 10
MAX_B64 = 400_000          # about 9 s of 16 kHz audio in one piece; the browser sends 0.2 s

_lock = keep(globals(), "_lock", threading.Lock)   # the worker answers one piece at a time
_W = keep(globals(), "_W", lambda: {"proc": None, "used": 0.0, "seq": 0, "load": None})   # the worker process outlives a reload
_REAPING = keep(globals(), "_REAPING", lambda: [False])


def _readline(proc, timeout):
    box = []
    def read():
        try: box.append(proc.stdout.readline())
        except (OSError, ValueError): pass
    t = threading.Thread(target=read, daemon=True)
    t.start(); t.join(timeout)
    return box[0] if box and box[0] else None


def _close_pipes(proc):
    for s in (proc.stdin, proc.stdout):
        try: s and s.close()
        except Exception: pass


def _kill(proc):
    try: proc.kill()
    except Exception: pass
    _close_pipes(proc)
    try: proc.wait(timeout=2)
    except Exception: pass


def _drop(proc, msg):
    _kill(proc); _W["proc"] = None; return {"error": msg}


def _start():
    proc = subprocess.Popen(
        [sys.executable, str(WORKER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    line = _readline(proc, LOAD_S)
    try: hello = json.loads(line) if line else {}
    except ValueError: hello = {}
    if not isinstance(hello, dict) or not hello.get("ready"):
        _kill(proc)
        raise RuntimeError("turn worker did not start (is ~/.cache/smart-turn/smart-turn-v3.2-cpu.onnx there?)")
    _W.update(proc=proc, load=hello.get("load"))
    return proc


def _worker():
    p = _W["proc"]
    if p is None or p.poll() is not None:
        if p is not None:
            _kill(p); _W["proc"] = None
        p = _start()
    return p


def _reap_once(now=None):
    with _lock:
        p = _W["proc"]
        if p is None: return False
        if p.poll() is not None:
            _kill(p); _W["proc"] = None; return False
        if (now or time.time()) - _W["used"] <= IDLE_S: return False
        _W["proc"] = None
    try: p.stdin.close(); p.wait(timeout=2)      # EOF: the worker exits cleanly
    except Exception: _kill(p)
    finally: _close_pipes(p)
    return True


def _reaper():
    while True:
        time.sleep(min(60, max(1, IDLE_S // 2)))
        _reap_once()


def _ensure_reaper():
    with _lock:
        if _REAPING[0]: return
        _REAPING[0] = True
    try: threading.Thread(target=_reaper, daemon=True, name="turn-reaper").start()
    except BaseException:
        with _lock: _REAPING[0] = False
        raise


def feed(q, body):
    _ensure_reaper()
    """POST /api/turn/feed {sid, pcm: base64 16-bit 16 kHz mono, reset?} -> {heard, silence, prob, done, why}."""
    b = body if isinstance(body, dict) else {}
    pcm = str(b.get("pcm") or "")
    if len(pcm) > MAX_B64:
        return {"error": "piece too long"}
    with _lock:
        _W["used"] = time.time()
        try:
            p = _worker()
        except (RuntimeError, OSError) as e:
            return {"error": str(e)}
        _W["seq"] += 1
        rid = _W["seq"]
        try:
            p.stdin.write(json.dumps({"id": rid, "sid": str(b.get("sid") or "")[:64], "pcm": pcm,
                                      "reset": bool(b.get("reset"))}) + "\n")
            p.stdin.flush()
        except (OSError, ValueError):
            return _drop(p, "turn worker unavailable")
        line = _readline(p, STEP_S)
        if line is None:
            return _drop(p, "turn worker stopped responding")
        try: res = json.loads(line)
        except ValueError: res = None           # a stray stdout line from a library
        if not isinstance(res, dict) or res.get("id") != rid:
            return _drop(p, "turn worker out of step")   # out of step: a fresh worker is cheaper than resyncing
        res.pop("id", None)
        return res


def warm(q, body):
    """POST /api/turn/warm — load the models when hands-free listening starts."""
    _ensure_reaper()
    def go():
        with _lock:
            _W["used"] = time.time()
            try:
                _worker()
            except Exception:
                pass
    threading.Thread(target=go, daemon=True).start()
    return {"ok": True}


def status(q):
    p = _W["proc"]
    return {"running": p is not None and p.poll() is None, "load": _W["load"],
            "idle": round(time.time() - _W["used"]) if _W["used"] else None}


ROUTES = {"/api/turn/feed": feed, "/api/turn/warm": warm, "/api/turn/status": status}
