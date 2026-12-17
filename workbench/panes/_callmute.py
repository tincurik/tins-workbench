"""Hide the owner's push-to-talk from the call ("I need to set the mouse button that we use for push to talk here as push
to mute so that <contact> doesn't hear me talking to you").

While ptt.js records a dictation, Discord's own capture stream(s) are muted in PipeWire (`wpctl set-mute`, a per-stream mute: the
TONOR clean source, the dictation copy `tonor_clean_ptt` and every other app are untouched, so dictation still records).

Nothing is tied to a device (The owner: "i bet there will be issues with your approach when my mic switches"): each press and each beat
(15 s) reads PipeWire live and mutes the streams that are Discord's *then* (application WEBRTC VoiceEngine / binary Discord). A mic
switch, a Discord restart or a new call is a different stream at the next read; we unmute exactly the ones we muted. No Discord
stream: nothing happens.

Safety: the call mic must never stay muted. A hold unmutes SAFETY_S after its last beat (a closed tab stops beating), no hold lasts
past MAX_S, release/cancel unmutes at once, and what we muted is written to .workbench/callmute.json so the server's next start
unmutes a stream a dead process left muted (recover()).

ptt.js calls POST /api/stt/hold {id, on, talk}: talk true = the button is down / recording (press and every beat), talk false or
on false = released. panes/stt.py routes it here.
"""
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import atomic
from panes._live import keep, once

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SAFETY_S = float(os.environ.get("WB_CALLMUTE_SAFETY_S") or 60)
MAX_S = 190                                   # ptt.js records at most 3 min
STATE = Path(__file__).resolve().parents[2] / ".workbench" / "callmute.json"
# Discord's voice engine registers as "WEBRTC VoiceEngine" with the binary "Discord" (panes/_openmic_call.py label_of), media name
# recStream. The official client's other capture streams are never the mic: Go Live's sound is `discord_capture` / "game capture"
# (the server 20-11, blind review: a press muted it and the viewers of the owner's stream lost its sound). Third-party clients (Electron) have
# no voice-engine name, so their capture streams count unless they look like screen-share audio.
DISCORD_BINARIES = ("discord", "discordcanary", "discordptb")
OTHER_CLIENTS = ("vesktop", "webcord", "legcord")
DISCORD_APPS = ("webrtc voiceengine",)
SCREEN_AUDIO = ("discord_capture", "game capture", "screen", "venmic", "vencord")

_lock = keep(globals(), "_lock", threading.RLock)
# pages: id -> [first, last]; muted: node id -> serial (ours to unmute); pre: nodes already muted when the hold began (The owner's own);
# dirty: a stream of ours vanished still muted, so WirePlumber (which saves a stream's last mute by app name and restores it on the
# next stream) may hand Discord's next stream a mute nobody asked for.
_S = keep(globals(), "_S", lambda: {"pages": {}, "muted": {}, "timer": None, "pre": None, "dirty": None, "healer": None})
_S.setdefault("healer", None)
HEAL_S = 3


def _run(argv, timeout=4):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None


def pw_dump():
    r = _run(["pw-dump"])
    try:
        return json.loads(r.stdout) if r and r.returncode == 0 else None
    except ValueError:
        return None


def _props(o):
    return (o.get("info") or {}).get("props") or {}


def _is_muted(o):
    for p in ((o.get("info") or {}).get("params") or {}).get("Props") or []:
        if isinstance(p, dict) and "mute" in p:
            return bool(p["mute"])
    return False


def discord_inputs(dump):
    """[(node id, object.serial, already muted)] of Discord's capture streams (Stream/Input/Audio) now. Discord's *playback* stream
    (what the owner hears) is Stream/Output/Audio and is never touched."""
    out = []
    for o in dump or []:
        if not str(o.get("type", "")).endswith("Node"):
            continue
        p = _props(o)
        if p.get("media.class") != "Stream/Input/Audio":
            continue
        if is_voice(p):
            out.append((o["id"], p.get("object.serial"), _is_muted(o)))
    return out


def is_voice(p):
    """Is this capture stream Discord's mic (not its Go Live / screen-share sound)?"""
    binary = str(p.get("application.process.binary") or "").strip().lower()
    app = str(p.get("application.name") or "").strip().lower()
    names = " ".join(str(p.get(k) or "").lower() for k in ("application.name", "node.name", "media.name"))
    if any(w in names for w in SCREEN_AUDIO):
        return False
    return app in DISCORD_APPS or binary in OTHER_CLIENTS


def _set_mute(node, on):
    r = _run(["wpctl", "set-mute", str(node), "1" if on else "0"])
    return bool(r and r.returncode == 0)


def _dirty():
    """Loaded from the state file once (a server restart keeps it)."""
    if _S["dirty"] is None:
        try:
            _S["dirty"] = bool(json.loads(STATE.read_text(encoding="utf-8")).get("dirty"))
        except (OSError, ValueError, AttributeError):
            _S["dirty"] = False
    return _S["dirty"]


def _save():
    try:
        if _S["muted"] or _S["dirty"]:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_text(STATE, json.dumps({"muted": {str(k): v for k, v in _S["muted"].items()}, "dirty": bool(_S["dirty"]), "at": time.time()}))
        elif STATE.exists():
            STATE.unlink()
    except OSError:
        pass


def _apply(dump=None):
    """Mute every Discord capture stream not yet muted by us. A stream already muted when the hold began is the owner's own and is left alone,
    left muted on release; one that turns up muted later, or after a stream of ours vanished muted, is WirePlumber's restore of our
    mute (a mic switch mid-press), and is ours to unmute."""
    dump = dump if dump is not None else pw_dump()
    if dump is None:
        return
    now = discord_inputs(dump)
    if _S["pre"] is None:                     # the first press of this hold
        _S["pre"] = set() if _dirty() else {n for n, _s, m in now if m}
    live = {n: s for n, s, _m in now}
    # PipeWire reuses a freed node id at once, so a stream is the same only if its object.serial is too
    for gone in [n for n, s in _S["muted"].items() if n not in live or live[n] != s]:
        del _S["muted"][gone]                 # that stream is gone (mic switch, Discord restart): nothing left to unmute
        _S["dirty"] = True
    for node, serial, was in now:
        if node in _S["muted"] or node in _S["pre"]:
            continue
        if was or _set_mute(node, True):
            _S["muted"][node] = serial
    _save()


def from_pc(ip):
    """A press from the owner's PC: a browser on this machine (loopback or one of its own addresses). His phone, his laptop and a guest
    reach the server from their own addresses and never mute the call; no address (a server before the hold route carried one)
    mutes nothing."""
    ip = str(ip or "").removeprefix("::ffff:")
    if not ip:
        return False
    if ip.startswith("127.") or ip == "::1":
        return True
    try:
        import psutil
        return ip in {a.address.split("%")[0] for rows in psutil.net_if_addrs().values() for a in rows}
    except Exception:                         # noqa: BLE001 - unknown is not his PC
        return False


def _free_restored(pre=frozenset()):
    """Unmute every Discord capture stream that is muted now and not the owner's own (`pre`): WirePlumber's restore of our mute on a stream
    that replaced ours (a mic switch between two beats, a new call after one ended mid-press). True when a live Discord stream is left
    unmuted, so WirePlumber has saved "unmuted" under its key again."""
    live = discord_inputs(pw_dump())
    ok = bool(live)
    for node, _serial, muted in live:
        if muted and node not in pre and not _set_mute(node, False):
            ok = False
    return ok


def _release_all():
    """Unmute what we muted, and any Discord capture stream WirePlumber handed our mute to since the last beat. A stream that is gone
    (mic switch, call ended) just fails to answer; then the healer frees the next one when it appears."""
    for node in list(_S["muted"]):
        if not _set_mute(node, False):
            _S["dirty"] = True                # it vanished while muted
        del _S["muted"][node]
    if _S["dirty"] and _free_restored(_S["pre"] or frozenset()):
        _S["dirty"] = False
    _S["pre"] = None
    _save()
    _heal_later()


def _heal_later():
    """While dirty with no hold, check every HEAL_S for Discord's next capture stream and free it (The owner joins the next call unmuted
    without another press)."""
    if not _S["dirty"] or _S["pages"] or (_S["healer"] and _S["healer"].is_alive()):
        return
    def loop():
        while True:
            time.sleep(HEAL_S)
            with _lock:
                if not _S["dirty"] or _S["pages"]:
                    return
                if _free_restored():
                    _S["dirty"] = False
                    _save()
                    return
    _S["healer"] = threading.Thread(target=loop, daemon=True, name="callmute-heal")
    _S["healer"].start()


def _arm(now=None):
    t = _S["timer"]
    if t:
        t.cancel()
    now = now or time.time()
    first = min((f for f, _ in _S["pages"].values()), default=now)
    wait = min(SAFETY_S, max(0.0, MAX_S - (now - first)))
    _S["timer"] = threading.Timer(wait, expire)
    _S["timer"].daemon = True
    _S["timer"].start()


def expire(now=None):
    """The safety net: drop every hold that stopped beating (or ran past MAX_S); unmute when none is left."""
    now = now or time.time()
    with _lock:
        for pid, (first, last) in list(_S["pages"].items()):
            if now - last >= SAFETY_S - 0.01 or now - first >= MAX_S:
                del _S["pages"][pid]
        if not _S["pages"]:
            _release_all()
            t = _S["timer"]
            if t:
                t.cancel()
                _S["timer"] = None
        else:
            _arm(now)


def talking(pid, on, now=None):
    """The page `pid` has its button down (on) or let go. Returns the node ids muted now."""
    now = now or time.time()
    with _lock:
        if on:
            row = _S["pages"].setdefault(pid, [now, now])
            row[1] = now
            _apply()
            _arm(now)
        else:
            _S["pages"].pop(pid, None)
            if not _S["pages"]:
                _release_all()
                t = _S["timer"]
                if t:
                    t.cancel()
                    _S["timer"] = None
        return sorted(_S["muted"])


def recover():
    """At server start (panes/stt.py imports this module when the server loads its panes): a state file means a dead process left
    Discord's mic muted. Unmute every Discord capture stream that is muted now: the one it muted, or its replacement when Discord
    restarted meanwhile (WirePlumber restores a stream's last mute by app name). No Discord stream now: the healer waits for it.
    A hold that began meanwhile owns the state; its release does the same."""
    with _lock:
        if _S["pages"]:
            return
        try:
            old = json.loads(STATE.read_text(encoding="utf-8")).get("muted") or {}
        except (OSError, ValueError, AttributeError):
            return
        if old or _dirty():
            _S["muted"] = {}
            _S["dirty"] = not _free_restored()
            _save()
            _heal_later()
            return
        try:
            STATE.unlink()
        except OSError:
            pass


# One-off repair (20-11): before is_voice() a press also muted Go Live's sound, and WirePlumber saved that mute under
# application.name discord_capture, so every later Go Live starts silent for its viewers. Until UNSTICK_UNTIL, the first muted
# discord_capture stream seen is unmuted once (WirePlumber then saves "unmuted"); a marker file makes it once for good.
UNSTICK_UNTIL = 1795734000                    # 2026-11-27 00:00 CET
UNSTICK_MARK = STATE.parent / "callmute-capture-freed.json"
UNSTICK_S = 20


def unstick_capture(dump=None, now=None):
    """Unmute a muted Go Live capture stream once. True when done (or nothing left to do)."""
    if (now or time.time()) > UNSTICK_UNTIL or UNSTICK_MARK.exists():
        return True
    dump = dump if dump is not None else pw_dump()
    hit = [o["id"] for o in dump or [] if str(o.get("type", "")).endswith("Node") and _props(o).get("media.class") == "Stream/Input/Audio"
           and str(_props(o).get("application.name") or "").lower() == "discord_capture" and _is_muted(o)]
    if not hit:
        return False
    for node in hit:
        _set_mute(node, False)
    try:
        UNSTICK_MARK.parent.mkdir(parents=True, exist_ok=True)
        UNSTICK_MARK.write_text(json.dumps({"at": time.time(), "nodes": hit}), encoding="utf-8")
    except OSError:
        pass
    return True


def _unstick_loop():
    while not unstick_capture():
        time.sleep(UNSTICK_S)


once(globals(), "_recovered", lambda: threading.Thread(target=recover, daemon=True, name="callmute-recover").start())
def _is_server():
    """Only the Workbench server repairs the owner's session; a test or tool that imports this module never touches it."""
    import sys
    main = Path(getattr(sys.modules.get("__main__"), "__file__", "") or "")
    return main.name == "server.py" and main.resolve().parent == Path(__file__).resolve().parent.parent


if _is_server():
    once(globals(), "_unstuck", lambda: threading.Thread(target=_unstick_loop, daemon=True, name="callmute-unstick").start())
