"""Text-to-speech service — the agent pane's read-aloud (static/voice.js) in a human-sounding voice.

Kokoro-82M runs in a child process (panes/_tts_worker.py) for the same reason Whisper does: native code that crashes
must not take the server and every hosted agent with it. Started on first use, restarted if it died, stopped after
IDLE_S unused so its memory goes back. The browser asks one chunk at a time (a sentence or three) and plays it while the
next is made; if this service is down the pane falls back to the browser's own voice.

Voice (The owner, 2026-10-04): male, neutral American accent, somewhat deep, "Jarvis-like". VOICE is the default; a request
may name any Kokoro voice or a blend "am_michael:60,am_onyx:40". ROUTES and no PANE: a service, not a pane.
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import stt
from ._live import keep, once

HERE = Path(__file__).resolve().parent
WORKER = HERE / "_tts_worker.py"
VOICE = os.environ.get("WB_TTS_VOICE", "am_michael:60,am_onyx:40")
SPEED = os.environ.get("WB_TTS_SPEED", "auto")   # "auto": per-sentence pace, see _tts_worker.pace
IDLE_S = int(os.environ.get("WB_TTS_IDLE_S") or 20 * 60)
LOAD_S = 60
CHUNK_S = 60
MAX_TEXT = 2000

_lock = keep(globals(), "_lock", threading.Lock)   # one chunk at a time; the worker is single-threaded
_W = keep(globals(), "_W", lambda: {"proc": None, "used": 0.0, "seq": 0, "load": None, "voices": [], "code": None})   # the worker process outlives a reload
_REAL = (subprocess.Popen,)


def _code():
    try:
        return WORKER.stat().st_mtime
    except OSError:
        return None


def _start():
    code = _code()
    proc = subprocess.Popen(
        [sys.executable, str(WORKER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    line = stt._readline(proc, LOAD_S)
    try:
        hello = json.loads(line) if line else {}
    except ValueError:
        hello = {}
    if not isinstance(hello, dict) or not hello.get("ready"):
        stt._kill(proc)
        raise RuntimeError("voice worker did not start (is kokoro-onnx installed and ~/.cache/kokoro filled?)")
    _W.update(proc=proc, load=hello.get("load"), voices=hello.get("voices") or [], code=code)
    return proc


def _worker():
    p = _W["proc"]
    code = _code()
    if isinstance(p, _REAL) and p.poll() is None and code is not None and _W.get("code") != code:
        stt._close_proc(p)
        _W["proc"] = p = None
    return _start() if p is None or p.poll() is not None else p


def _reap_once(now=None):
    with _lock:
        p = _W["proc"]
        if p is None or p.poll() is not None or (now or time.time()) - _W["used"] <= IDLE_S:
            return False
        stt._close_proc(p)
        _W["proc"] = None
        return True


def _reaper():
    while True:
        time.sleep(min(60, max(1, IDLE_S // 2)))
        _reap_once()


def _ensure_reaper():
    once(globals(), "_REAPING", lambda: threading.Thread(target=_reaper, daemon=True, name="tts-reaper").start())


def speak(q, body):
    _ensure_reaper()
    """POST /api/tts/speak {text, voice?, speed?} -> {wav: base64, secs, audio}."""
    b = body if isinstance(body, dict) else {}
    text = str(b.get("text") or "").strip()
    if not text:
        return {"error": "no text"}
    if len(text) > MAX_TEXT:
        return {"error": "chunk too long"}
    with _lock:
        t_req = time.perf_counter()
        cold = _W["proc"] is None or _W["proc"].poll() is not None
        _W["used"] = time.time()
        for attempt in (1, 2):                  # a dead worker gets one restart
            try:
                p = _worker()
            except RuntimeError as e:
                return {"error": str(e)}
            _W["seq"] += 1
            rid = _W["seq"]
            try:
                p.stdin.write(json.dumps({"id": rid, "text": text, "voice": b.get("voice") or VOICE,
                                          "speed": b.get("speed") or SPEED}) + "\n")
                p.stdin.flush()
            except (OSError, ValueError):
                stt._kill(p)
                _W["proc"] = None
                continue
            line = stt._readline(p, CHUNK_S)
            if line is None:
                stt._kill(p)
                _W["proc"] = None
                if attempt == 2:
                    return {"error": "voice worker stopped responding"}
                continue
            try:
                res = json.loads(line)
            except ValueError:
                res = None
            if not isinstance(res, dict) or res.get("id") != rid:
                stt._kill(p)                        # a stray stdout line: a fresh worker, or every later chunk reads the one before
                _W["proc"] = None
                if attempt == 2:
                    return {"error": "voice worker out of step; retry"}
                continue
            _W["used"] = time.time()
            out = {k: res[k] for k in ("wav", "secs", "synth_ms", "audio", "error") if k in res}
            out["tts_ms"] = round((time.perf_counter() - t_req) * 1000.0, 1)
            if cold:
                out["cold"] = True
            return out
        return {"error": "voice worker unavailable"}


def warm(q, body):
    """POST /api/tts/warm — load the model now (read-aloud switched on), so the first reply speaks without the wait."""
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
    return {"running": p is not None and p.poll() is None, "load": _W["load"], "voice": VOICE,
            "voices": _W["voices"], "idle": round(time.time() - _W["used"]) if _W["used"] else None}


ROUTES = {"/api/tts/speak": speak, "/api/tts/warm": warm, "/api/tts/status": status}
