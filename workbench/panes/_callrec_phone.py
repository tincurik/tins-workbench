"""The phone side of the call recorder: audio the phone's own mic recorded (app tools/callrec_phone, a foreground service, so it keeps going with
the screen off and the app closed) arrives here in pieces and lands as one WAV beside the PC's recordings. Not a pane: panes/callrec.py routes to it.

"record calls ... if I'm talking to somebody important on the phone or in the room and mobile should have the same optionality";
"when the app is closed and stuff, think about like real world use cases".

The phone's contract (one JSON POST per piece, X-Workbench: 1, the remote cookie, over Tailscale):

    POST /api/callrec/phone/chunk  {sid, t0, kind, off, pcm, final?, bat?, device?, queued?}
        sid     a random id the phone makes when the switch goes on (8-40 chars [A-Za-z0-9_-])
        t0      epoch seconds when the recording began (names the file; a retry or a second piece never renames it)
        kind    room (the room, or a phone call on speaker) | call
        off     sample offset of this piece in the recording, 16 kHz mono s16 (the phone counts samples, not pieces)
        pcm     base64 of the s16 little-endian samples
        final   true on the last piece (may carry no samples): the recording is over
    POST /api/callrec/phone/beat   {sid, t0, kind, queued?, bat?, device?}   "still recording": keeps the panel's REC lit when no piece has come
                                                                                (the phone is offline, or a piece is still filling)
Both answer {ok, sid, stamp, have}: have is the samples the server holds from 0, so a phone that lost its queue knows where to resume.

A piece is written AT its offset, so the upload is idempotent: a retry writes the same bytes to the same place, an out-of-order piece fills its own
hole, a restart of the server forgets nothing (phone.json keeps the ranges held). The WAV header is rewritten after every piece, so the file opens
and plays while it grows. Nothing is lost when the network drops: the phone keeps its pieces on its own storage until a reply says they are held.

Files: raw/<stamp>-phone.wav, 0600, beside the PC's pair (never in git, never sent anywhere); phone.json holds the sessions. A recording under
MIN_KEEP_S that ends is deleted (a blip, same rule as the PC). The transcript reads only what is held contiguously from the start (watermark()):
a late piece for a hole is read when it arrives; a hole that nothing fills for HOLE_S is skipped so one lost piece cannot stall the rest.
"""
import base64
import binascii
import json
import math
import os
import re
import struct
import sys
import threading
import time
from pathlib import Path

import core
from panes._live import keep

_TOOLS = str(Path(__file__).resolve().parents[2] / "tools")
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)
import callrec as CR     # noqa: E402

RATE, HEADER = 16000, 44
SID = re.compile(r"^[A-Za-z0-9_-]{8,40}$")
KINDS = ("room", "call")
MAX_PIECE_BYTES = 4_000_000          # about two minutes of audio; the phone sends 30 s pieces
MAX_OFF = RATE * 3600 * 12           # no recording of 12 hours or more
LIVE_S = 75                          # a piece or beat this recent: the phone is recording
HOLE_S = 120                         # a hole nothing fills for this long is skipped by the transcript
MIN_KEEP_S = CR.MIN_KEEP_S
KEEP_SESSIONS = 60

_lock = keep(globals(), "_lock", threading.Lock)


def _path():
    return CR.TRAIN / "phone.json"


# ── the app itself: the phone installs it from here, behind the remote cookie ─────────────────────────────

APK_NAME = "callrec.apk"
APK_MIME = "application/vnd.android.package-archive"


def apk_path():
    """The signed APK tools/callrec_phone/build.py made (0700 folder outside the repo). WB_CALLREC_APK points a test at another file.
    It holds the Workbench cookie, so it is served only through the Workbench's own door (remote cookie), never from a public path."""
    from pathlib import Path
    return Path(os.environ.get("WB_CALLREC_APK") or Path.home() / ".local/share/workbench/callrec-phone" / APK_NAME)


def apk():
    """(code, ctype, bytes, headers) for GET /api/callrec/phone/app.apk: the browser downloads it and Android offers the install."""
    try:
        raw = apk_path().read_bytes()
    except OSError:
        return 404, "text/plain; charset=utf-8", b"The phone app is not built yet (python tools/callrec_phone/build.py).", None
    if raw[:2] != b"PK":
        return 404, "text/plain; charset=utf-8", b"The phone app file is not an APK.", None
    return 200, APK_MIME, raw, {"Content-Disposition": f'attachment; filename="{APK_NAME}"', "Cache-Control": "no-store"}


def _load():
    try:
        v = json.loads(_path().read_text(encoding="utf-8"))
        return v if isinstance(v, dict) and isinstance(v.get("sessions"), dict) else {"sessions": {}}
    except (OSError, ValueError):
        return {"sessions": {}}


def _save(d):
    ss = d["sessions"]
    if len(ss) > KEEP_SESSIONS:                              # the oldest sessions' bookkeeping goes; their files stay under the folder cap
        for sid in sorted(ss, key=lambda k: ss[k].get("t0", 0))[:len(ss) - KEEP_SESSIONS]:
            ss.pop(sid)
    CR._write_json(_path(), d)


def _merge(ranges, a, b):
    out, placed = [], False
    for x, y in sorted(ranges + [[a, b]]):
        if out and x <= out[-1][1]:
            out[-1][1] = max(out[-1][1], y)
        else:
            out.append([x, y])
    return out


def _header(n_samples):
    n = n_samples * 2
    return (b"RIFF" + struct.pack("<I", 36 + n) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16) + b"data" + struct.pack("<I", n))


def _file(s):
    return CR.RAW / f"{s['stamp']}-phone.wav"


def _new(d, sid, t0, kind, now):
    CR.RAW.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(CR.TRAIN, 0o700)
    os.chmod(CR.RAW, 0o700)
    stamp = CR.unique_stamp(t0 if 0 < t0 < now + 86400 else now, kinds=("phone",))     # reserves raw/<stamp>-phone.wav, exclusive and 0600
    with open(CR.RAW / f"{stamp}-phone.wav", "r+b") as f:
        f.write(_header(0))
    s = d["sessions"][sid] = {"stamp": stamp, "t0": t0 if t0 > 0 else now, "kind": kind, "have": [], "first": now, "last": now,
                              "final": False, "read": False, "device": "", "bat": None, "queued": 0}
    try:
        CR.prune([x["stamp"] for x in d["sessions"].values() if not x.get("final")])
    except OSError:
        pass
    return s


def _touch(s, body, now):
    s["last"] = now
    if isinstance(body.get("bat"), int) and 0 <= body["bat"] <= 100:
        s["bat"] = body["bat"]
    if isinstance(body.get("queued"), int) and 0 <= body["queued"] < 10 ** 6:
        s["queued"] = body["queued"]
    if isinstance(body.get("device"), str):
        s["device"] = re.sub(r"[^\w .()+-]", "", body["device"])[:40]


def _check(body):
    sid = body.get("sid")
    if not isinstance(sid, str) or not SID.match(sid):
        return None, {"error": "sid is 8-40 characters of A-Za-z0-9_-"}
    kind = body.get("kind") if body.get("kind") in KINDS else "room"
    try:
        t0 = float(body.get("t0") or 0)
    except (TypeError, ValueError):
        t0 = 0.0
    if not math.isfinite(t0):                      # "Infinity" / "NaN" parse as floats and would be stored in the json
        t0 = 0.0
    return (sid, kind, t0), None


def _reply(sid, s):
    return {"ok": True, "sid": sid, "stamp": s["stamp"], "have": s["have"][0][1] if s["have"] and s["have"][0][0] == 0 else 0}


def beat(body, now=None):
    now = time.time() if now is None else now
    ck, err = _check(body or {})
    if err:
        return err
    sid, kind, t0 = ck
    with _lock:
        d = _load()
        s = d["sessions"].get(sid) or _new(d, sid, t0, kind, now)
        _touch(s, body, now)
        _save(d)
        return _reply(sid, s)


def put(body, now=None):
    """One piece. Returns {ok, sid, stamp, have} or {error}."""
    now = time.time() if now is None else now
    ck, err = _check(body or {})
    if err:
        return err
    sid, kind, t0 = ck
    try:
        off = int(body.get("off"))
    except (TypeError, ValueError, OverflowError):      # the server's JSON takes Infinity
        return {"error": "off is the sample offset, a whole number"}
    if not 0 <= off <= MAX_OFF:
        return {"error": "off out of range"}
    try:
        raw = base64.b64decode(body.get("pcm") or "", validate=True)
    except (binascii.Error, ValueError):
        return {"error": "pcm is base64 of s16le samples"}
    if len(raw) > MAX_PIECE_BYTES:
        return {"error": f"a piece is at most {MAX_PIECE_BYTES} bytes"}
    raw = raw[:len(raw) // 2 * 2]
    n = len(raw) // 2
    with _lock:
        d = _load()
        s = d["sessions"].get(sid) or _new(d, sid, t0, kind, now)
        _touch(s, body, now)
        p = _file(s)
        if n:
            try:
                fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
                with os.fdopen(fd, "r+b") as f:
                    f.seek(HEADER + off * 2)
                    f.write(raw)
                    s["have"] = _merge(s["have"], off, off + n)
                    total = max(b for _, b in s["have"])
                    f.seek(0)
                    f.write(_header(total))
            except OSError as e:
                return {"error": f"cannot write: {e}"}
        if body.get("final") is True:
            s["final"] = True
            s["end"] = max([b for _, b in s["have"]] + [off + n])
            if s["end"] / RATE < MIN_KEEP_S:                 # a blip: not kept
                p.unlink(missing_ok=True)
                tr = CR.RAW / f"{s['stamp']}-transcript.jsonl"
                tr.unlink(missing_ok=True)
                s["gone"] = True
        _save(d)
        return _reply(sid, s)


# ── what the transcript may read, and what the panel shows ───────────────────

def sessions():
    with _lock:
        return _load()["sessions"]


def seconds(s):
    return (max((b for _, b in s["have"]), default=0)) / RATE


def watermark(s, now=None):
    """Samples held contiguously from the start of the first range: what the transcript may read. A hole that nothing has filled for HOLE_S is
    skipped: the transcript runs on to the end of the data."""
    now = time.time() if now is None else now
    h = s.get("have") or []
    if not h:
        return 0
    if len(h) > 1 and now - s.get("last", now) > HOLE_S:
        return h[-1][1]
    return h[0][1]


def base(s):
    """Sample where the data begins (a server that lost its state meets a session that is already under way)."""
    h = s.get("have") or []
    return h[0][0] if h else 0


def live(s, now=None):
    now = time.time() if now is None else now
    return not s.get("final") and not s.get("gone") and now - s.get("last", 0) <= LIVE_S


def mark_read(sid):
    with _lock:
        d = _load()
        if sid in d["sessions"]:
            d["sessions"][sid]["read"] = True
            _save(d)


def current(now=None):
    """The newest session that is recording now, or None: (sid, session)."""
    now = time.time() if now is None else now
    ss = sessions()
    live_ss = [(sid, s) for sid, s in ss.items() if live(s, now)]
    return max(live_ss, key=lambda x: x[1].get("first", 0)) if live_ss else None


def info(now=None):
    """The panel's phone block: {seen, recording, stamp, secs, kind, bat, queued, device, last_ago}. seen: the app has talked to us once."""
    now = time.time() if now is None else now
    ss = {k: v for k, v in sessions().items() if not v.get("gone")}
    cur = current(now)
    last = max(ss.values(), key=lambda x: x.get("last", 0)) if ss else None
    s = cur[1] if cur else last
    has_apk = apk_path().is_file()
    if not s:
        return {"seen": False, "recording": False, "apk": has_apk}
    return {"seen": True, "apk": has_apk, "recording": bool(cur), "stamp": s["stamp"], "kind": s.get("kind"), "secs": round(seconds(s)), "bat": s.get("bat"),
            "queued": s.get("queued", 0), "device": s.get("device", ""), "last_ago": round(now - s.get("last", now))}
