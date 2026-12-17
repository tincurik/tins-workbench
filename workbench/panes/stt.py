"""Speech-to-text service — push-to-talk into the agent pane (static/ptt.js).

Hold mouse button 4, talk, release: the browser records the clip, posts it
here, the local Whisper worker (panes/_stt_worker.py) transcribes it, and the
pane sends the text. Nothing leaves this machine.

Why a child process and not an import: Whisper is native code, and a native
crash takes the whole process with it — here that would be the server and
every agent it hosts. The worker is started on first use, restarted if it has
died, and kept loaded (or stopped after the idle minutes the owner picks, so its
~1 GB goes back to the machine: DEFAULTS below). A server restart drops the
worker's stdin; it exits on EOF.

Language (open mic in another language): a request may carry lang "en" (the default), "hr" or "auto". English
runs on the English model (large-v3-turbo since 17-11) with the vocabulary hint and stt_fixes.txt; anything else on a multilingual model that the worker loads
the first time and keeps, with neither hint nor fixes (both are English).

ROUTES and no PANE: a service, not a pane (server.load_panes). Both routes
take (q, body), so they sit behind the cross-site guard like every POST.
"""
import base64
import contextlib
import json
import os
import atomic
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from panes._live import keep, once
try:
    from panes import _callmute  # noqa: F401 - imported with the panes at server start, so its recover() frees a mute a dead server left
except Exception:                                   # noqa: BLE001 - no call mute never costs dictation
    pass

HERE = Path(__file__).resolve().parent
WORKER = HERE / "_stt_worker.py"
VOCAB = HERE.parent / "stt_vocab.txt"
LOAD_S = 120              # first start: model load from the local cache
CLIP_S = 300              # one transcription; matches ptt.js 5 min fetch abort timeout
MAX_B64 = 48 << 20        # ~36 MB of audio: over an hour of opus

_lock = keep(globals(), "_lock", threading.Lock)  # one clip at a time; the worker is single-threaded
_W = keep(globals(), "_W", lambda: {"proc": None, "used": 0.0, "seq": 0, "load": None})   # the worker process outlives a reload

# Keep Whisper loaded (The owner, 2026-10-06): after 20 idle minutes the worker used to stop, and the next dictation
# waited ~8 s for a ~10 s reload. Kept loaded by default: the worker holds ~1 GB of the 15.4 GB RAM, and its VRAM
# is already left free by every GPU run (_stt_worker.py VRAM_FILE). Off, it stops after idle_min unused. Set from
# the agent pane's / menu (menus.js, Voice) through /api/stt/settings, saved per checkout beside the logs, and
# read on every reaper pass, so a change applies without a restart. WB_STT_IDLE_S (seconds) overrides both.
DEFAULTS = {"keep": True, "idle_min": 20}
IDLE_MAX_MIN = 24 * 60
REAP_TICK_S = 30          # a changed setting lands within this
_cfg_lock = keep(globals(), "_cfg_lock", threading.Lock)


def _settings_path():
    import errlog
    return errlog.ROOT / ".workbench" / "stt.json"


def _minutes(v):
    """Whole minutes in range, or None."""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= IDLE_MAX_MIN:
        return v
    return None


def settings_now():
    """{keep, idle_min}: the saved setting, the default for anything missing or malformed."""
    try:
        saved = json.loads(_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    saved = saved if isinstance(saved, dict) else {}
    out = dict(DEFAULTS)
    if isinstance(saved.get("keep"), bool):
        out["keep"] = saved["keep"]
    if (m := _minutes(saved.get("idle_min"))) is not None:
        out["idle_min"] = m
    return out


def _env_idle_s():
    try:
        return max(1, int(os.environ["WB_STT_IDLE_S"]))
    except (KeyError, ValueError):
        return None


def _idle_s():
    """Seconds unused before the reaper stops the worker; None while it is kept loaded."""
    if (env := _env_idle_s()):
        return env
    cfg = settings_now()
    return None if cfg["keep"] else cfg["idle_min"] * 60


def _readline(proc, timeout):
    """One stdout line, or None if the worker is silent past `timeout`."""
    box = []
    def _rd():
        with contextlib.suppress(OSError, ValueError):
            box.append(proc.stdout.readline())
    t = threading.Thread(target=_rd, daemon=True)
    t.start()
    t.join(timeout)
    return box[0] if box and box[0] else None


def _kill(proc):
    for fn in (lambda: proc.kill(), lambda: proc.stdin.close(), lambda: proc.stdout.close(), lambda: proc.wait(timeout=2)):
        with contextlib.suppress(Exception):
            fn()


def _close_proc(proc):
    try:
        proc.stdin.close()                      # EOF: the worker exits cleanly
        if hasattr(proc, "wait"):
            proc.wait(timeout=5)
        if getattr(proc, "stdout", None):
            proc.stdout.close()
    except Exception:
        _kill(proc)


def _start():
    _W["starting"] = time.time()            # status() says loading
    try:
        return _spawn()
    finally:
        _W["starting"] = None


def _code():
    """The worker file's mtime: a running worker started from older code is replaced (_refresh_once)."""
    try:
        return WORKER.stat().st_mtime
    except OSError:
        return None


def _spawn():
    code = _code()
    proc = subprocess.Popen(
        [sys.executable, str(WORKER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    line = _readline(proc, LOAD_S)
    try:
        hello = json.loads(line) if line else {}
    except ValueError:
        hello = {}
    if not isinstance(hello, dict) or not hello.get("ready"):
        _kill(proc)
        _append({"what": "worker", "why": "start failed"})
        raise RuntimeError("speech worker did not start (is faster-whisper installed "
                           "and the model cached?)")
    _W.update(proc=proc, load=hello.get("load"), device=hello.get("device"), code=code)
    _append({"what": "worker", "why": "start", "load": hello.get("load")})
    return proc


def _worker():
    p = _W["proc"]
    if p is None or p.poll() is not None:
        p = _start()
    return p


def _reap_once(now=None):
    """Stop the worker if it has sat unused past _idle_s(), never while it is kept loaded. True if it stopped one."""
    if _refresh_once(now):  # here, not in _reaper: a reload keeps the old loop running, which calls this
        return False
    after = _idle_s()
    if after is None:
        return False
    with _lock:
        p = _W["proc"]
        if p is None or p.poll() is not None:
            return False
        if (now or time.time()) - _W["used"] <= after:
            return False
        _close_proc(p)
        _W["proc"] = None
        _append({"what": "worker", "why": "idle"})
        return True


REFRESH_QUIET_S = 10      # a worker used this recently is left alone; the owner may be dictating
_REAL = (subprocess.Popen,)  # only a worker this module started is replaced; a test's stand-in never is


def _refresh_once(now=None):
    """Replace a running worker whose code (_stt_worker.py) changed since it started, while it is quiet, so a worker
    change goes live by itself like every other save; a kept-loaded worker otherwise ran the old code until the
    server restarted. One the server reloaded from before this check (no `code`) counts as changed. Never waits on
    a clip in flight. True if it replaced one."""
    p, code = _W["proc"], _code()
    if not isinstance(p, _REAL) or p.poll() is not None or code is None or _W.get("code") == code:
        return False
    if (now or time.time()) - _W["used"] < REFRESH_QUIET_S or not _lock.acquire(blocking=False):
        return False
    try:
        if _W["proc"] is not p:
            return False
        _close_proc(p)
        _W["proc"] = None
        _append({"what": "worker", "why": "code changed"})
        try:
            _start()
        except Exception:                       # logged by _spawn; the next clip starts one
            pass
        return True
    finally:
        _lock.release()


def _tick():
    """Seconds to the reaper's next pass: half the idle limit, at most REAP_TICK_S."""
    after = _idle_s()
    return REAP_TICK_S if after is None else min(REAP_TICK_S, max(1, after // 2))


def _reaper():
    while True:
        time.sleep(_tick())
        _reap_once()


def _ensure_reaper():
    once(globals(), "_REAPING", lambda: threading.Thread(target=_reaper, daemon=True, name="stt-reaper").start())


def _prompt():
    """The vocabulary hint: words Whisper would otherwise mishear."""
    try:
        words = [w.strip() for w in VOCAB.read_text(encoding="utf-8").splitlines()
                 if w.strip() and not w.lstrip().startswith("#")]
    except OSError:
        return ""
    return ", ".join(words)[:800]


def warm(q, body):
    _ensure_reaper()
    """POST /api/stt/warm — start the worker now (called on button press), so
    the model is loading while the user is still talking. -> {ok, cold, load}:
    cold when it has to start, load = its last start in seconds (ptt.js says so)."""
    p = _W["proc"]
    cold = p is None or p.poll() is not None
    preload((body if isinstance(body, dict) else {}).get("lang"))
    def go():
        with _lock:
            _W["used"] = time.time()
            try:
                _worker()
            except Exception:
                pass
    threading.Thread(target=go, daemon=True).start()
    return {"ok": True, "cold": cold, "load": _W["load"]}


# The clip's container, from the recorder's mime ("audio/webm;codecs=opus"):
# pocket mode sends WAV, Safari records MP4. keep() files the clip under this suffix.
_SUFFIXES = (("wav", ".wav"), ("mp4", ".m4a"), ("m4a", ".m4a"), ("aac", ".m4a"),
             ("ogg", ".ogg"), ("mpeg", ".mp3"), ("mp3", ".mp3"), ("webm", ".webm"))


LANGS = ("en", "hr", "auto")


def lang_of(v):
    """A request's language choice, 'en' for anything unknown."""
    v = str(v or "en").lower()
    return v if v in LANGS else "en"


def preload(lang):
    """Load the model `lang` needs in the worker now, in the background, so the first clip in it does not wait for the load.
    English is always loaded, so it is a no-op."""
    lang = lang_of(lang)
    if lang == "en":
        return

    def go():
        with _lock:
            _W["used"] = time.time()
            try:
                p = _worker()
                _W["seq"] += 1
                p.stdin.write(json.dumps({"id": _W["seq"], "preload": True, "lang": lang}) + "\n")
                p.stdin.flush()
                if _readline(p, LOAD_S) is None:
                    _kill(p)
                    _W["proc"] = None
            except Exception:
                pass
            _W["used"] = time.time()
    threading.Thread(target=go, daemon=True, name="stt-preload").start()


def _suffix(mime):
    kind = (mime or "").split(";")[0].strip().lower()
    return next((ext for key, ext in _SUFFIXES if key in kind), ".webm")


# A dictation holds the server's self-restart (The owner, 2026-10-10, his dictation cut off by a hot reload: "hot reloads
# are queued until my speech to text is done hearing my voice"). ptt.js beats /api/stt/hold every HOLD_BEAT 15 s
# while it records or transcribes; autoreload.restart() waits while dictating() is non-zero and lands right after.
# A page that stops beating (closed tab, crashed browser) lets go after HOLD_TTL_S; no hold outlives HOLD_MAX_S
# (60 min ceiling; HOLD_TTL_S heartbeat still releases dead tabs promptly).
HOLD_TTL_S = float(os.environ.get("WB_STT_HOLD_TTL_S") or 60)
HOLD_MAX_S = 3600
_holds = keep(globals(), "_holds", dict)               # page id -> [first beat, last beat]
_hold_lock = keep(globals(), "_hold_lock", threading.Lock)
_running = keep(globals(), "_running", lambda: {"n": 0})   # transcriptions inside transcribe() right now


def hold(q, body):
    """POST /api/stt/hold {id, on, talk} -> {ok, dictating, muted}: a page recording or transcribing push-to-talk (on), or done.
    talk: its button is down (recording), so Discord's mic is muted meanwhile (panes/_callmute.py)."""
    b = body if isinstance(body, dict) else {}
    pid = str(b.get("id") or "")[:40]
    if not pid:
        return {"error": "id is required"}
    now = time.time()
    with _hold_lock:
        if b.get("on"):
            _holds.setdefault(pid, [now, now])[1] = now
        else:
            _holds.pop(pid, None)
    muted = []
    try:
        from panes import _callmute
        import guestctx
        talk = bool(b.get("on") and b.get("talk")) and _callmute.from_pc(b.get("_ip")) and not guestctx.current()     # his phone, laptop or a guest (whose door is a loopback proxy): never the call
        muted = _callmute.talking(pid, talk)
    except Exception:                               # the call mute never costs a dictation its hold
        pass
    return {"ok": True, "dictating": dictating(), "muted": len(muted)}


def dictating(now=None):
    """Dictations a server restart would cut off: pages still beating, plus transcriptions running here."""
    now = now or time.time()
    with _hold_lock:
        for pid, (first, last) in list(_holds.items()):
            if now - last > HOLD_TTL_S or now - first > HOLD_MAX_S:
                del _holds[pid]
        return len(_holds) + _running["n"]


def transcribe(q, body):
    """POST /api/stt/transcribe {audio: base64, mime} -> {text, secs, audio, words, voice, tail?}: seconds of audio,
    where the last word ended and where speech last was heard (_stt_worker.py); ptt.js puts them in its note."""
    with _hold_lock:
        _running["n"] += 1
    try:
        return _transcribe(body)
    finally:
        with _hold_lock:
            _running["n"] -= 1


def _transcribe(body):
    """body {audio, mime, corpus?, vocab?, lang?}. corpus False (open mic, panes/openmic.py: other people's voices): the clip is never
    copied to the voice corpus, and a worker still running older code that would ignore the flag is replaced first.
    vocab False: no vocabulary hint. The owner's words are for the owner's dictation; in a stranger's talk Whisper writes them where nobody said them."""
    b = body if isinstance(body, dict) else {}
    b64 = b.get("audio") or ""
    private = b.get("corpus") is False
    if not b64:
        return {"error": "no audio"}
    if not isinstance(b64, str):
        return {"error": "bad audio"}
    if len(b64) > MAX_B64:
        return {"error": "clip too long"}
    try:
        raw = base64.b64decode(b64)
    except ValueError:                      # binascii.Error, or non-ASCII text
        return {"error": "bad audio"}
    if not raw:                             # nothing but non-base64 characters ("@@"), which b64decode drops
        return {"error": "bad audio"}
    f = tempfile.NamedTemporaryFile(prefix="wb-stt-", suffix=_suffix(b.get("mime")),
                                    delete=False)
    try:
        with f:
            f.write(raw)
        with _lock:
            t_req = time.perf_counter()
            _W["used"] = time.time()
            if private and isinstance(_W["proc"], _REAL) and _W.get("code") != _code():
                _kill(_W["proc"])
                _W["proc"] = None
                _append({"what": "worker", "why": "code changed"})
            cold = _W["proc"] is None or _W["proc"].poll() is not None
            for attempt in (1, 2):              # a dead worker gets one restart
                p = _worker()
                _W["seq"] += 1
                rid = _W["seq"]
                try:
                    p.stdin.write(json.dumps({"id": rid, "path": f.name, "prompt": "" if b.get("vocab") is False else _prompt(),
                                              "lang": lang_of(b.get("lang")), "ctx": str(b.get("ctx") or "ptt")[:60],
                                              **({"corpus": False} if private else {})}) + "\n")
                    p.stdin.flush()
                except (OSError, ValueError):
                    _kill(p)
                    _W["proc"] = None
                    _append({"what": "worker", "why": "dead"})
                    continue
                end, res, line = time.time() + CLIP_S, {}, None
                while res.get("id") != rid:     # an earlier request's reply or a stray line is skipped, never taken for this clip's
                    line = _readline(p, max(0.0, end - time.time()))
                    if line is None:
                        break
                    try:
                        res = json.loads(line)
                    except ValueError:
                        res = {}
                    res = res if isinstance(res, dict) else {}
                if line is None:                # hung or crashed mid-clip
                    _kill(p)
                    _W["proc"] = None
                    _append({"what": "worker", "why": "hung"})
                    if attempt == 2:
                        return {"error": "speech worker stopped responding"}
                    continue
                _W["used"] = time.time()
                if res.get("device"):           # the GPU path falls back to the CPU and stays there
                    _W["device"] = res["device"]
                out = {k: res[k] for k in ("text", "secs", "audio", "words", "voice", "tail", "lang", "error", "decode_ms", "transcribe_ms") if k in res}
                out["stt_ms"] = round((time.perf_counter() - t_req) * 1000.0, 1)
                if cold:
                    out["cold"] = True
                return out
            return {"error": "speech worker unavailable"}
    finally:
        try:
            Path(f.name).unlink()
        except OSError:
            pass


def _rss_mb(pid):
    try:
        import psutil
        return round(psutil.Process(pid).memory_info().rss / 2**20)
    except Exception:
        return None


def _device_now(p):
    """The device the worker says it is on now. It moves from the CPU to a card in the background, between clips, so the last reply may be older
    (17-11 23:50: status said cpu for a worker holding 1.2 GB of the card); the worker keeps its own answer in a file named for its pid."""
    try:
        d = json.loads((Path(tempfile.gettempdir()) / f"wb_stt_device_{p.pid}.json").read_text(encoding="utf-8")).get("device")
    except (OSError, ValueError, AttributeError, TypeError):
        d = None
    if d:
        _W["device"] = d
    return d or _W.get("device")


def status(q):
    """GET /api/stt/status — is the worker up (loading while it starts), how long did it take to load, and clips:
    transcriptions asked for since the server started (each worker retry counts one more). Beside it the
    keep-loaded setting (keep, idle_min; stop_after in seconds, None = never; env when WB_STT_IDLE_S overrides it),
    and for a running worker its device and the RAM it holds (mb)."""
    p = _W["proc"]
    running = p is not None and p.poll() is None
    out = {"running": running, "loading": bool(_W.get("starting")) and not running, "load": _W["load"],
           "idle": round(time.time() - _W["used"]) if _W["used"] else None, "clips": _W["seq"],
           **settings_now(), "stop_after": _idle_s(), "env": _env_idle_s() is not None}
    if running:
        out.update(device=_device_now(p), mb=_rss_mb(p.pid))
    return out


def settings(q, body):
    """POST /api/stt/settings {keep?: bool, idle_min?: whole minutes} -> status(). The reaper reads it on its next
    pass; a worker already idle past a new limit stops then."""
    b = body if isinstance(body, dict) else {}
    with _cfg_lock:
        cfg = settings_now()
        if "keep" in b:
            if not isinstance(b["keep"], bool):
                return {"error": "keep is true or false"}
            cfg["keep"] = b["keep"]
        if "idle_min" in b:
            if (m := _minutes(b["idle_min"])) is None:
                return {"error": f"idle_min is whole minutes, 1 to {IDLE_MAX_MIN}"}
            cfg["idle_min"] = m
        path = _settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(path, json.dumps(cfg))
    _append({"what": "worker", "why": "kept loaded" if cfg["keep"] else f"idle stop {cfg['idle_min']} min"})
    return status(q)


# What became of each dictation (ptt.js note), so "which ones got cancelled?" is answered from a file: the owner asked
# on 2026-10-06 and nothing had kept them. One JSON line per clip beside server.log, the worker's starts and stops
# among them (a cold start is a ~10 s wait); no words, ~1 MB then rotated.
# audio/words/voice (ms) and tail: where Whisper's words stopped against where the speech did (ptt.js heard()).
# lead: ms from the press to the mic's first sound (ptt.js awake(); a waking Bluetooth headset is the long one).
# resent: times the clip went again because the server dropped it mid-request (a restart; ptt.js stop()).
# peak: the meter's loudest moment, RMS x 1000 (ptt.js meter(); under 6 is a silent mic and never sent).
# trigger/gaps/move/seen: why a starved note moved the mic (ptt.js starved(): gaps|zeros, the reads, which move, what each probe heard).
# tries: opens the mic took, when more than one (ptt.js mic() retries a failed open; 'failed' notes say why).
NOTE_KEYS = {"what": str, "why": str, "how": str, "mic": (bool, str), "clip": int, "held": int, "ms": int,
             "chars": int, "away": bool, "phase": str, "flights": int, "focus": str,
             "audio": int, "words": int, "voice": int, "tail": bool, "lead": int, "resent": int, "peak": int,
             "tries": int, "zeros": int, "ticks": int, "track": str, "ctx": str, "to": str, "tried": int,
             "trigger": str, "gaps": int, "move": int, "seen": str, "src": str, "pieces": int,
             "lang": str, "device": str}
NOTE_MAX = 1 << 20
_note_lock = keep(globals(), "_note_lock", threading.Lock)


def _note_path():
    import errlog
    return errlog.log_dir() / "ptt.jsonl"


def _append(row):
    try:
        path = _note_path()
        with _note_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > NOTE_MAX:
                path.replace(path.with_name("ptt.jsonl.1"))
            with path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), **row}) + "\n")
    except OSError:
        pass


def note(q, body):
    """POST /api/stt/note {what: sent|cancelled|dropped|left|silent|empty|failed, why, how, clip, ms, ...} -> {ok}.
    The server cannot name the window that took the focus: it runs in session 0, the desktop in session 1. The
    page says whether it was another window or a frame of its own (focus)."""
    b = body if isinstance(body, dict) else {}
    row = {}
    for k, kind in NOTE_KEYS.items():
        v = b.get(k)
        if isinstance(v, float) and kind is int:
            v = round(v)
        if isinstance(v, kind) and v not in ("", None):
            row[k] = v[:80] if isinstance(v, str) else v
    if "what" not in row:
        return {"error": "what is required"}
    _append(row)
    return {"ok": True}


def callvoice(q, body):
    """POST /api/stt/callvoice {held_ms, since_ms, lang} -> {text, source: "call", from, pieces, of, score} or {error}: a guest whose phone mic is held by
    the call (all zeros) gets his dictation cut from the call audio on the server instead (panes/_stt_call.py)."""
    from panes import _stt_call
    try:
        import guestctx
        gid = guestctx.current()
    except ImportError:                             # a checkout without the guest door: nobody is a guest
        gid = None
    # {probe: true}: may this page wait on the call at all? ptt.js asks when its mic reads only zeros: a guest keeps
    # talking (his words come from the call at release), anyone else is stopped at once (The owner's 109 s into a dead mic, 20-11).
    if isinstance(body, dict) and body.get("probe"):
        return {"guest": bool(gid)}
    with _hold_lock:
        _running["n"] += 1
    try:
        out = _stt_call.dictate(body, gid)
    finally:
        with _hold_lock:
            _running["n"] -= 1
    _append({"what": "call", "why": out.get("error") or "", "how": "tap", "src": (out.get("from") or "")[:40], "chars": len(out.get("text") or ""),
             "pieces": out.get("pieces") or 0})
    return out


ROUTES = {"/api/stt/callvoice": callvoice, "/api/stt/transcribe": transcribe, "/api/stt/warm": warm,
          "/api/stt/status": status, "/api/stt/note": note, "/api/stt/settings": settings,
          "/api/stt/hold": hold}
