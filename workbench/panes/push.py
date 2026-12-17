"""Web Push to the owner's phone: one notify() that every source calls ("make it so workbench on phone
can be used for notifications and messages from u to me ... go home check ur gpus alert").

  notify(title, body, url, priority, source, key)   -> {"status": "sent|deduped|present|held|rate_limited|off|...", ...}

priority  "urgent"  the GPU watchdog: bypasses quiet hours, the hourly cap and "the page is open"; still deduped
                    by key (a flapping alert says it once per DEDUP_URGENT_S)
          "normal"  everything else: respects quiet hours (held, then ONE digest when they end), at most HOUR_CAP an
                    hour, skipped for a device whose Workbench page is on screen (a heartbeat from push.js), and a
                    repeat of the same key within DEDUP_S is dropped
          "low"     as normal, delivered without a buzz
Sources: "agent" (a reply to the owner: the agent wrote @user),
"permission" (an agent waits for his approval), "letter" (workbench/letters.py), "gpu" (tools/gpu_watchdog), "other"
(radar tips and releases, the watcher pages that need him), "ops" (agent-facing alerts: watcher checks about agent
behaviour, job failures; logged with status "ops", never sent unless he ticks it in More > Alerts).

NOISE RULES ("im being spammed by redundant notifications on mobile"). "other" has its own caps
(OTHER_HOUR_CAP, OTHER_DAY_CAP) so it can no longer use up the budget his replies and letters share (HOUR_CAP, DAY_CAP:
on 24-25 10 forty "other" sends filled the day cap and his replies were rate limited). A second "other" push of one
family (the title before ":", e.g. "Watcher", "Radar tip") within COALESCE_S of the last one is queued (status
"coalesced") and goes out as ONE push when the window ends (flush_coalesced). An "other" push over its cap is queued
the same way and goes out once the cap has room (his own pushes too since 01-12, as one digest): until 25-10 it was dropped, and the day cap, still counting the 25
sends made under the old rules, dropped every watcher page from 13:09 on (16:08: ten outbound-gate pages, none sent). log.jsonl rows carry `http`, the push
service's status per device, and `error` for a failed send.

HOW IT REACHES THE PHONE. The page (static/push.js) registers static/sw.js and a PushSubscription; the subscription is
stored here. A send is RFC 8291 aes128gcm + RFC 8292 VAPID, built on `cryptography` alone (no pywebpush), POSTed to
the push service the browser named (Google's for Chrome on Android). The phone wakes the service worker even with the
tab closed; tapping the notification opens `url` (push.js `open`). A dead subscription (404/410) is dropped.

STORE under $WB_PUSH_HOME (default ~/.claude/workbench-agent/push/, outside every repo, shared by checkouts and by the
watchdog process): vapid.pem (the private key, mode 600, made on first use), subs.jsonl, state.jsonl (settings, the
letters already announced), log.jsonl (every decision, the rate limiter's memory), held.jsonl (quiet-hours queue).
Any process may call notify(): the CLI `workbench/notify.py` and tools/gpu_watchdog do, with no server running.

ntfy (tools/gpu_watchdog/escalate.py) stays for the dead-man switch and the heartbeat (the server down = nothing else can
speak) and as the fallback when no phone is subscribed; the watchdog's ladder events go to both.
ROUTES and no PANE: a service, not a pane. Unit tests: test/test_push.py.
"""
import base64
import hashlib
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:                # so `python notify.py` and the watchdog can import this
    sys.path.insert(0, str(_HERE.parent))
from jsonledger import read_all, mutate as _mutate     # noqa: E402
try:
    from ._live import keep, once
except ImportError:                                    # imported as a plain module
    from panes._live import keep, once

DEDUP_S = 300             # the same key, normal: dropped for this long
DEDUP_URGENT_S = 600      # the same key, urgent (a flapping alert says it once)
HOUR_CAP = 24             # normal pushes an hour to the owner: agent replies, letters, permission asks (raised 08-12 so chats don't queue stale)
DAY_CAP = 120
OTHER_HOUR_CAP = 3        # "other" (radar, watcher pages that need him): its own budget, never his replies'
OTHER_DAY_CAP = 12
COALESCE_S = 600          # "other": a family's pushes within this of its last one go out as one
URGENT_HOUR_CAP = 12
GROUP_GAP_S = {"agent": 45}   # per chat: a chatty agent is one push per this many seconds
PRESENT_S = 45            # a page heartbeat this fresh = the phone is looking at the Workbench
HELD_MAX = 50
LOG_KEEP_S = 3 * 86400
LOG_MAX = 400
RETRY_S = 300             # a push or digest the push service could not take (no network, 429, 5xx) waits in its queue this long
TTL = {"urgent": 1800, "normal": 300, "low": 300}
URGENCY = {"urgent": "high", "normal": "high", "low": "low"}
SOURCES = ("agent", "permission", "letter", "gpu", "other", "ops")
OWNER_KEY = ("agent", "permission", "letter", "chat", "ping")      # what he relies on (with gpu, which is urgent)
PERSON = ("ping",)           # a person pinging him on purpose (the friends chat's ping, panes/chat.py; "the guest can ping me"): it passes his master switch, which he turned
                             # off on 28-10 against agent noise, weeks before people could ping; his sleep, the caps and the dedup still hold
def _host_push_contact():
    """Standalone: the VAPID contact (host.config.json push.contact, a mailto: or https: URL). Push stays off while unset."""
    try:
        import host_config
        c = str(((host_config.load().get("push") or {}).get("contact")) or "").strip()
    except Exception:  # noqa: BLE001
        c = ""
    return c if c.startswith(("mailto:", "https://")) else ""


DEFAULTS = {"enabled": True, "sources": {**{k: True for k in SOURCES}, "ops": False},
            "quiet": {"on": True, "start": "23:00", "end": "08:00"},   # start/end unused since 25-10 (tools/sleep.py)
            "contact": _host_push_contact()}
CONTACT_RE = re.compile(r"mailto:[^@\s]+@[^@\s]+\.[^@\s]+|https://[^\s/]+\.[^\s]+")    # what Apple's push service takes as VAPID `sub`
TEXT_MAX = 240

clock = time.time         # tests replace it
_opener = urllib.request.urlopen

_LOCK = keep(globals(), "_LOCK", threading.RLock)
_PRESENT = keep(globals(), "_PRESENT", dict)        # subscription id -> last visible heartbeat
_REPLY = keep(globals(), "_REPLY", dict)            # session key -> last top-level text of the turn
_TURN = keep(globals(), "_TURN", dict)              # session key -> when the owner's turn started
_VAPID = keep(globals(), "_VAPID", dict)
_RETRY = keep(globals(), "_RETRY", dict)            # queue file -> not before


# ── store ───────────────────────────────────────────────────────────────────

def home():
    return Path(os.environ.get("WB_PUSH_HOME") or Path.home() / ".claude/workbench-agent/push")


def _file(name):
    return home() / name


def _cut(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s):
    s = str(s or "")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sub_id(endpoint):
    return hashlib.sha1(str(endpoint).encode()).hexdigest()[:16]


def subs():
    return read_all(_file("subs.jsonl"))


def settings():
    it = next((x for x in read_all(_file("state.jsonl")) if x.get("id") == "settings"), {})
    out = json.loads(json.dumps(DEFAULTS))
    try:                                                  # host config push.contact before the built-in one
        import core
        out["contact"] = core.HOST["push"]["contact"] or out["contact"]
    except Exception:                                     # noqa: BLE001 - a plain import (notify.py, the watchdog)
        pass
    for k in ("enabled", "contact"):
        if k in it: out[k] = it[k]
    if isinstance(it.get("sources"), dict):
        out["sources"].update({k: bool(v) for k, v in it["sources"].items() if k in SOURCES})
    q = it.get("quiet") if isinstance(it.get("quiet"), dict) else {}
    out["quiet"].update({k: q[k] for k in ("on", "start", "end") if k in q})
    return out


def save_settings(patch):
    if not isinstance(patch, dict): raise ValueError("settings must be an object")
    cur = settings()
    if "enabled" in patch: cur["enabled"] = bool(patch["enabled"])
    for k, v in (patch.get("sources") if isinstance(patch.get("sources"), dict) else {}).items():
        if k in SOURCES: cur["sources"][k] = bool(v)
    q = patch.get("quiet") if isinstance(patch.get("quiet"), dict) else {}
    if "on" in q: cur["quiet"]["on"] = bool(q["on"])
    for k in ("start", "end"):
        if k in q:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(q[k])): raise ValueError(f"quiet {k} must be HH:MM")
            cur["quiet"][k] = str(q[k])
    return _mutate(_file("state.jsonl"), lambda items: ([x for x in items if x.get("id") != "settings"] + [{"id": "settings", **cur}], cur))


PINGS = ("agent", "permission")      # what reaches him from a pane: kept for good in pings.jsonl, since log.jsonl keeps LOG_KEEP_S (mate_measure.attention)


def _log(entry):
    now = clock()
    if entry.get("source") in PINGS and not entry.get("guest"):      # a guest's pane pings the guest
        try:
            with open(_file("pings.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({k: entry.get(k) for k in ("id", "t", "source", "group", "status")}) + "\n")
        except OSError:
            pass

    def add(items):
        items = [x for x in items if now - x.get("t", 0) < LOG_KEEP_S]
        cut = max(0, len(items) - (LOG_MAX - 1))            # the day caps count the sent rows: no amount of other rows pushes one out
        return [x for x in items[:cut] if x.get("status") == "sent" and now - x.get("t", 0) < 86400] + items[cut:] + [entry], entry
    return _mutate(_file("log.jsonl"), add)


def log(n=20):
    return read_all(_file("log.jsonl"))[-n:]


def _recent(span, owner=None, now=None):
    """The last `span` seconds of the log for one person's devices (a guest id, None = the owner): a guest's pushes are no part of the owner's caps, gaps or health."""
    now = clock() if now is None else now
    return [x for x in read_all(_file("log.jsonl")) if now - x.get("t", 0) < span and x.get("guest") == owner]


def _new_id():
    return "%x%s" % (int(clock() * 1000), os.urandom(2).hex())


# ── crypto: RFC 8291 (aes128gcm) and RFC 8292 (VAPID) ────────────────────────

def _crypto():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return hashes, serialization, ec, decode_dss_signature, AESGCM, HKDF


def vapid_key():
    """(private key object, public key as base64url of the 65-byte point). Made on first use, kept at mode 600."""
    _, ser, ec, *_ = _crypto()
    pem = _file("vapid.pem")
    with _LOCK:
        got = _VAPID.get(str(pem))
        if got:
            return got
        if not pem.exists():
            pem.parent.mkdir(parents=True, exist_ok=True)
            key = ec.generate_private_key(ec.SECP256R1())
            data = key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
            tmp = pem.with_name(f".vapid.{os.getpid()}.{threading.get_ident()}.tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                try: f = os.fdopen(fd, "wb")
                except Exception: os.close(fd); raise
                with f: f.write(data)
                try: os.link(tmp, pem)                    # atomic, and loses cleanly to a racing process
                except FileExistsError: pass
            finally: tmp.unlink(missing_ok=True)
        key = ser.load_pem_private_key(pem.read_bytes(), None)
        pub = b64u(key.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint))
        _VAPID[str(pem)] = (key, pub)
        return _VAPID[str(pem)]


def vapid_header(endpoint, now=None):
    hashes, _, ec, dss, *_ = _crypto()
    key, pub = vapid_key()
    u = urllib.parse.urlsplit(endpoint)
    sub = str(settings()["contact"] or "")
    if not CONTACT_RE.fullmatch(sub):                     # e.g. a scrubbed mailto:localhost@local: Apple rejects it, so say why instead
        raise ValueError(f"push needs a contact: set push.contact in host.config.json (an email or https URL), not {sub!r}")
    claims = {"aud": f"{u.scheme}://{u.netloc}", "exp": int(now or clock()) + 12 * 3600, "sub": sub}
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(claims, separators=(",", ":")).encode())
    r, s = dss(key.sign(f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256())))
    sig = b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={head}.{body}.{sig}, k={pub}"


def encrypt(plain, p256dh, auth, salt=None, eph=None):
    """The aes128gcm body for one push message (RFC 8291 §3). `salt`/`eph` are only for the RFC's test vector."""
    hashes, ser, ec, _, AESGCM, HKDF = _crypto()
    ua_pub = unb64u(p256dh)
    eph = eph or ec.generate_private_key(ec.SECP256R1())
    as_pub = eph.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)
    shared = eph.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub))
    ikm = HKDF(hashes.SHA256(), 32, unb64u(auth), b"WebPush: info\0" + ua_pub + as_pub).derive(shared)
    salt = salt or os.urandom(16)
    cek = HKDF(hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\0").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\0").derive(ikm)
    data = AESGCM(cek).encrypt(nonce, plain + b"\x02", None)      # one record, delimiter 0x02, no padding
    return salt + (4096).to_bytes(4, "big") + bytes([len(as_pub)]) + as_pub + data


def decrypt(body, ua_priv, auth):
    """The receiving side (RFC 8291 §4), for tests: what the phone's browser does."""
    hashes, ser, ec, _, AESGCM, HKDF = _crypto()
    salt, idlen = body[:16], body[20]
    as_pub, data = body[21:21 + idlen], body[21 + idlen:]
    ua_pub = ua_priv.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)
    shared = ua_priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub))
    ikm = HKDF(hashes.SHA256(), 32, unb64u(auth), b"WebPush: info\0" + ua_pub + as_pub).derive(shared)
    cek = HKDF(hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\0").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\0").derive(ikm)
    plain = AESGCM(cek).decrypt(nonce, data, None)
    return plain[:plain.rindex(b"\x02")]


def _safe_endpoint(url):
    """A push endpoint is a public https URL; the server POSTs to it, so it must not be an address on this machine."""
    u = urllib.parse.urlsplit(str(url or ""))
    local_ok = os.environ.get("WB_PUSH_ALLOW_LOCAL") == "1"      # the probe's mock push service only
    host = (u.hostname or "").lower()
    if u.scheme == "https" or (local_ok and u.scheme == "http"):
        if local_ok:
            return True
        private = (not host or host == "localhost" or host.endswith((".local", ".internal", ".localhost"))
                   or re.fullmatch(r"[\d.]+|[0-9a-f:]+", host) is not None)
        return not private
    return False


def _test_run():
    """Is this process a test run? Not `"unittest" in sys.modules`: a library the server imports later loads unittest
    too, and from then on every push the server sent (agent replies, letters, digests) was refused with code 0
    (24-25 10: 31 replies to the owner failed while the watcher's and radar's own processes got through)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    main = Path(getattr(sys.modules.get("__main__"), "__file__", "") or "")
    if main.name.startswith(("test_", "probe_")) or main.name in ("pytest", "py.test", "suite_nightly.py"):
        return True
    if main.parent.name in ("unittest", "pytest", "_pytest"):
        return True
    f = sys._getframe(1)
    while f is not None:                                   # a TestCase is running this call (an in-process runner)
        if f.f_code.co_filename.replace("\\", "/").endswith("unittest/case.py"):
            return True
        f = f.f_back
    return False


def send_one(sub, payload, priority="normal", topic=None):
    """POST one encrypted message. -> (http status, 0 for no answer, -1 for not sent; text). 201 = accepted by the push service."""
    sink = os.environ.get("WB_PUSH_SINK")
    if not sink and not settings().get("contact"):
        return -1, "push is off: set push.contact in workbench/host.config.json"
    if not sink and _test_run() and not os.environ.get("WB_PUSH_HOME"):
        return -1, "refused: a test run with the live store (set WB_PUSH_HOME or WB_PUSH_SINK)"   # never the owner's phone
    body = encrypt(json.dumps(payload, separators=(",", ":")).encode("utf-8"), sub["p256dh"], sub["auth"])
    h = {"Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
         "TTL": str(TTL.get(priority, 3600)), "Urgency": URGENCY.get(priority, "normal"),
         "Authorization": vapid_header(sub["endpoint"])}
    if topic:
        h["Topic"] = re.sub(r"[^A-Za-z0-9_-]", "", topic)[:32]
    if sink:      # tests only (the scratch harness sets it): the request is recorded, never sent
        with open(sink, "a", encoding="utf-8") as f:
            f.write(json.dumps({"url": sub["endpoint"], "headers": h, "body": b64u(body)}) + "\n")
        return (410, "gone") if "/gone/" in sub["endpoint"] else (201, "")
    req = urllib.request.Request(sub["endpoint"], data=body, method="POST", headers=h)
    try:
        with _opener(req, timeout=10) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        try: return e.code, _cut(e.read().decode("utf-8", "replace") if hasattr(e, "read") else "", 120)
        finally: e.close()
    except (OSError, http.client.HTTPException, ValueError) as e:
        return 0, _cut(e, 120)


# ── the one function ──────────────────────────────────────────────────────────

_SLEEP = []


def sleep_state():
    """tools/sleep.py, loaded by path (stdlib only): the owner's bed/awake word is the one source of quiet hours."""
    with _LOCK:
        if not _SLEEP:
            import importlib.util
            spec = importlib.util.spec_from_file_location("_owner_sleep", _HERE.parents[1] / "tools" / "sleep.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _SLEEP.append(mod)
        return _SLEEP[0]


def in_quiet(s, now=None):
    """Quiet hours = from when the owner says he is going to bed to when he says he is awake (tools/sleep.py, 25-10-2026), not a
    clock window; `now` is accepted for old callers and ignored. settings quiet.on is the master switch; start/end are
    kept in the store but no longer read. An unreadable sleep file counts as awake: it must not hold his alerts."""
    if not s["quiet"].get("on"):
        return False
    return bool(sleep_state().asleep())


def notify(title, body="", url="/", priority="normal", source="other", key=None, group=None, force=False, only=None, guest=None):
    """Push to the owner's phone(s). Never raises. `force` skips every rule (the Send test button); `only` limits it to
    one subscription id. `group` is the per-source unit the gap applies to (an agent's chat key). `guest`: the guest id
    whose devices hear it (the friends chat, panes/chat.py: a message for the guest); None = the owner's devices."""
    try:
        return _notify(title, body, url, priority, source, key, group, force, only, guest)
    except Exception as e:                                 # a failed alert path must not break the caller
        return {"status": "error", "error": f"{type(e).__name__}: {e}"}


def _owner_of(group):
    """The guest whose pane this notification is about (its key is the pane's key in `group`), else None: the owner's devices. A guest's devices only ever hear his own panes."""
    try:
        import guests
        return guests.owner_of(group) if group else None
    except Exception:                                      # noqa: BLE001
        return None


def _notify(title, body, url, priority, source, key, group, force, only, guest=None):
    now = clock()
    priority = priority if priority in TTL else "normal"
    urgent = priority == "urgent"
    title, body = _cut(title, 80) or "Workbench", _cut(body, TEXT_MAX)
    key = key or hashlib.sha1(f"{source}|{title}|{body}".encode()).hexdigest()[:16]
    entry = {"id": _new_id(), "t": round(now, 2), "key": key, "source": source, "priority": priority,
             "title": title, "body": _cut(body, 100), "group": group or "", "url": url}

    def done(status, **kw):
        entry.update(status=status, **kw)
        if status not in ("no_subscribers",) or urgent:
            _log(entry)
        return dict(entry)

    st = settings()
    owner = guest or _owner_of(group)
    if owner:
        entry["guest"] = owner
    targets = [x for x in subs() if only in (None, x["id"]) and x.get("guest") == owner]
    if not targets:
        return done("no_subscribers")
    if owner and not force:
        # a guest's own pane (panes/guestdoor.py): his devices only, and none of the owner's rules (his quiet hours, caps, coalescing, held digest are the owner's); duplicates and a device already on the page still stay quiet
        if any(x["key"] == key and x["status"] == "sent" for x in _recent(DEDUP_S, owner, now)):
            return done("deduped")
        targets = [x for x in targets if now - _PRESENT.get(x["id"], 0) > PRESENT_S]
        return _deliver(done, targets, title, body, url, priority, key, group=group) if targets else done("present")
    if not force:
        if source == "ops" and not urgent and not st["sources"].get("ops"):
            return done("ops")                             # Ops > Errors / Watch has it; his phone does not
        if (not st["enabled"] and source not in PERSON) or (not urgent and not st["sources"].get(source, True)):
            return done("off")
        recent = _recent(86400, None, now)
        window = DEDUP_URGENT_S if urgent else DEDUP_S
        if any(x["key"] == key and x["status"] in ("sent", "held", "coalesced") and now - x["t"] < window for x in recent):
            return done("deduped")
        gap = GROUP_GAP_S.get(source, 0)
        if gap and group and any(x["group"] == group and x["status"] == "sent" and now - x["t"] < gap
                                 for x in recent):
            return done("rate_limited", why="chat gap")
        if not urgent:
            targets = [x for x in targets if now - _PRESENT.get(x["id"], 0) > PRESENT_S]
            if not targets:
                return done("present")
            if in_quiet(st, now):
                _hold(entry, body)
                return done("held")
            fam = family(title)
            if source not in OWNER_KEY and any(x["status"] == "sent" and family(x["title"]) == fam
                                         and x["source"] not in OWNER_KEY and now - x["t"] < COALESCE_S for x in recent):
                _coalesce(entry, body, fam)
                return done("coalesced", family=fam)
            if _over_cap(source, recent, now):    # queued, not dropped: one push for it once the cap has room (flush_coalesced)
                _coalesce(entry, body, fam)       # his too: 28-29-11 the cap dropped 65 of 104, 53 of them agent replies
                return done("coalesced", family=fam, why="cap")
        elif len([x for x in recent if x["status"] == "sent" and x["priority"] == "urgent"
                  and now - x["t"] < 3600]) >= URGENT_HOUR_CAP:
            return done("rate_limited", why="urgent hourly cap")
        if not urgent:                                     # say what the limiter swallowed since the last push
            n = 0
            for x in recent:                               # in log order: those after the last push that went out
                if (x["source"] in OWNER_KEY) != (source in OWNER_KEY):
                    continue
                n = 0 if x["status"] == "sent" else n + (x["status"] == "rate_limited")
            if n:
                body = _cut(body, TEXT_MAX - 30) + f" (+{n} more held back)"
    r = _deliver(done, targets, title, body, url, priority, key, group=group)
    if not (force or urgent or key.startswith("coalesced:")) and _unreached(r):      # a digest goes back by _back; an urgent one is news for now, and its caller
        _coalesce(entry, body, family(title))                                        # (the GPU watchdog) falls back to ntfy on "failed"
        _RETRY["coalesce.jsonl"] = clock() + RETRY_S
    return r


def _deliver(done, targets, title, body, url, priority, key, group=None):
    # a letter waits for the owner's answer: its notification stays on screen until clicked or dismissed
    payload = {"title": title, "body": body, "url": url, "tag": (group or key)[:32], "urgent": priority == "urgent",
               "sticky": priority == "urgent" or key.startswith("letter:"), "t": round(clock(), 1)}
    ok = bad = 0
    gone, codes, errs = [], [], []
    topic = hashlib.sha1((group or key).encode()).hexdigest()[:24]
    for sub in targets:
        try:
            code, why = send_one(sub, payload, priority, topic=topic)
        except Exception as e:                             # noqa: BLE001 - one subscription we cannot encrypt for: the other devices still hear it
            code, why = -1, f"{type(e).__name__}: {e}"
        codes.append(code)
        if code in (200, 201, 202):
            ok += 1
        else:
            bad += 1
            errs.append(_cut(f"{code} {why}", 120))
            if code in (404, 410):
                gone.append(sub["id"])
        _touch(sub["id"], code, why)
    if gone:
        _mutate(_file("subs.jsonl"), lambda items: ([x for x in items if x["id"] not in gone], None))
    extra = {"error": "; ".join(errs)} if errs else {}
    return done("sent" if ok else "failed", ok=ok, failed=bad, dropped=len(gone), http=codes, **extra)


def _touch(sid, code, why):
    def put(items):
        for x in items:
            if x["id"] == sid:
                if 200 <= code < 300:
                    x["last_ok"], x["fails"], x["last_error"] = round(clock(), 1), 0, ""
                else:
                    x["fails"], x["last_error"] = x.get("fails", 0) + 1, f"{code} {why}".strip()
        return items, None
    _mutate(_file("subs.jsonl"), put)


def _hold(entry, body):
    item = {"id": entry["id"], "t": entry["t"], "title": entry["title"], "body": body, "url": entry["url"],
            "source": entry["source"]}
    _mutate(_file("held.jsonl"), lambda items: (items[-(HELD_MAX - 1):] + [item], None))


def family(title):
    """The unit "other" pushes are merged by: the title before its first ':' ("Watcher", "Radar tip")."""
    return str(title or "").split(":", 1)[0].strip()[:40]


def _over_cap(source, recent, now):
    """Has `source`'s budget (his, or "other"'s) no room left in the hour or the day?"""
    mine = source in OWNER_KEY
    sent = [x for x in recent if x["status"] == "sent" and x["priority"] != "urgent" and (x["source"] in OWNER_KEY) == mine]
    hour, day = (HOUR_CAP, DAY_CAP) if mine else (OTHER_HOUR_CAP, OTHER_DAY_CAP)
    return len([x for x in sent if now - x["t"] < 3600]) >= hour or len(sent) >= day


def _coalesce(entry, body, fam):
    item = {"id": entry["id"], "t": entry["t"], "title": entry["title"], "body": body, "url": entry["url"],
            "source": entry["source"], "family": fam}
    _mutate(_file("coalesce.jsonl"), lambda items: (items[-(HELD_MAX - 1):] + [item], None))


def _unreached(r):
    """Did this push never get to the push service (no network, 429, 5xx)? A 410 or 413 is its answer, for good."""
    return r.get("status") == "failed" and any(c in (0, 429) or c >= 500 for c in r.get("http") or ())


def _back(name, taken, r):
    """Put a digest's messages back in queue file `name` when the push never reached the push service: they were taken out before the send."""
    if _unreached(r):
        _mutate(_file(name), lambda items: ((taken + items)[-HELD_MAX:], None))
        _RETRY[name] = clock() + RETRY_S
    return r


def flush_coalesced():
    """Each family whose window since its last push has ended: ONE push for what queued behind it. -> [results]"""
    items = read_all(_file("coalesce.jsonl"))
    if not items or clock() < _RETRY.get("coalesce.jsonl", 0):
        return []
    now = clock()
    recent = _recent(86400, None, now)
    last = {family(x["title"]): x["t"] for x in recent if x["status"] == "sent" and x["source"] not in OWNER_KEY}
    # his queued pushes (over his cap) are one bucket that waits only for room; "other" waits per family window too
    due = {_bucket(x) for x in items if (x["source"] in OWNER_KEY or now - last.get(x["family"], 0) >= COALESCE_S)
           and not _over_cap(x["source"], recent, now)}
    if not due:
        return []
    taken = _mutate(_file("coalesce.jsonl"), lambda its: ([x for x in its if _bucket(x) not in due],
                                                          [x for x in its if _bucket(x) in due]))
    out = []
    for fam in sorted({_bucket(x) for x in taken or []}):
        group = [x for x in taken if _bucket(x) == fam]
        if len(group) == 1:
            h = group[0]
            title, body = h["title"], h["body"]
        elif not fam:
            title, body = f"{len(group)} held by the hourly cap", "; ".join(_cut(h["title"], 40) for h in group)
        else:
            heads = [_cut(h["title"].split(":", 1)[-1], 60) for h in group]
            title, body = f"{fam}: {len(group)} more", "; ".join(heads)
        url = group[0]["url"] if len({h["url"] for h in group}) == 1 else "/"
        # his digest carries no group: the per-chat gap must not swallow it after it left the queue
        out.append(_back("coalesce.jsonl", group, notify(title, body, url, "normal", group[0]["source"], key=f"coalesced:{group[-1]['id']}",
                                                         group="coalesced" if fam else None)))
    return out


def _bucket(x):
    return "" if x["source"] in OWNER_KEY else x["family"]


def flush_held():
    """Quiet hours are over: one digest for everything held. Returns the notify() result, or None."""
    st = settings()
    if in_quiet(st) or clock() < _RETRY.get("held.jsonl", 0) or not read_all(_file("held.jsonl")):
        return None
    taken = _mutate(_file("held.jsonl"), lambda items: ([], items))
    if not taken:
        return None
    if len(taken) == 1:
        h = taken[0]
        return _back("held.jsonl", taken, notify(h["title"], h["body"], h["url"], "normal", h["source"], key="held:" + h["id"], force=True))
    names = "; ".join(_cut(h["title"], 40) for h in taken[:3]) + (" …" if len(taken) > 3 else "")
    url = taken[0]["url"] if len({h["url"] for h in taken}) == 1 else "/"
    return _back("held.jsonl", taken, notify(f"{len(taken)} while you were away", names, url, "normal", "other",
                                             key="digest:" + taken[-1]["id"], force=True))


# ── health: the watcher's push-health check ───────────────────────────────────────

HEALTH_WINDOW_S = 6 * 3600
UNDELIVERED_SHARE = 0.25  # of his pushes (sent + failed + rate limited) in the window, from at least UNDELIVERED_MIN
UNDELIVERED_MIN = 3
NOISE_HOUR = 10           # non-the owner pushes asked for in an hour (sent, coalesced, limited, held): a source is spamming


def health(now=None):
    """[(key, text)] for the watcher (tools/watcher `push-health`, to Ops): his replies, letters and permission asks that
    did not reach the phone, and noise pressure. 24-25 10: 31 of his replies failed and 17 were rate limited behind
    noise for a day, and nobody noticed until he said "im being spammed"."""
    now = clock() if now is None else now
    rows = _recent(HEALTH_WINDOW_S, None, now)
    out = []
    tin = [x for x in rows if x.get("source") in OWNER_KEY and x.get("status") in ("sent", "failed", "rate_limited")]
    failed = [x for x in tin if x["status"] == "failed"]
    limited = [x for x in tin if x["status"] == "rate_limited"]
    if len(tin) >= UNDELIVERED_MIN and (len(failed) + len(limited)) / len(tin) > UNDELIVERED_SHARE:
        err = next((x.get("error") or (f"http {x['http']}" if x.get("http") else "") for x in reversed(failed)), "")
        out.append(("tin-undelivered", f"{len(failed) + len(limited)} of {len(tin)} pushes to the owner in "
                    f"{HEALTH_WINDOW_S // 3600} h did not reach his phone ({len(failed)} failed, {len(limited)} rate "
                    f"limited)" + (f"; last error: {_cut(err, 100)}" if err else "") + ". Log: push/log.jsonl"))
    noise = [x for x in rows if now - x["t"] < 3600 and x.get("source") not in OWNER_KEY + ("gpu", "ops")
             and x.get("status") in ("sent", "coalesced", "rate_limited", "held")]
    if len(noise) > NOISE_HOUR:
        fams = {}
        for x in noise:
            fams[family(x["title"])] = fams.get(family(x["title"]), 0) + 1
        top = ", ".join(f"{k} {v}" for k, v in sorted(fams.items(), key=lambda kv: -kv[1])[:3])
        out.append(("noise", f"{len(noise)} non-the owner pushes asked for in the last hour (over {NOISE_HOUR}): {top}. "
                    "Route agent-facing ones to source \"ops\" or batch them"))
    return out


# ── subscriptions ───────────────────────────────────────────────────────────────

def subscribe(sub, label="", ua=""):
    sub = sub if isinstance(sub, dict) else {}
    ep = str(sub.get("endpoint") or "")
    keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
    if not _safe_endpoint(ep) or not isinstance(keys.get("p256dh"), str) or not keys["p256dh"] or not isinstance(keys.get("auth"), str) or not keys["auth"]:
        raise ValueError("not a usable push subscription")
    it = {"id": sub_id(ep), "endpoint": ep, "p256dh": keys["p256dh"], "auth": keys["auth"],
          "label": _cut(label, 40) or "phone", "ua": _cut(ua, 160), "created": round(clock(), 1),
          "last_ok": 0, "fails": 0, "last_error": ""}
    if _asker():                                           # a device registered through the guest door is his: it gets his panes' notifications, never the owner's
        it["guest"] = _asker()

    def put(items):
        mine = [x for x in items if x.get("guest") == it.get("guest")]
        old = next((x for x in mine if x["id"] == it["id"]), None)
        if old:
            it["created"], it["last_ok"] = old.get("created", it["created"]), old.get("last_ok", 0)
        others = [x for x in items if x.get("guest") != it.get("guest")]
        return others + [x for x in mine if x["id"] != it["id"]][-9:] + [it], it      # ten devices at most per person: a guest's never push the owner's phone out
    return _mutate(_file("subs.jsonl"), put)


def _asker():
    """The guest id of the request in this thread (workbench/guestctx.py), None for the owner's own doors."""
    try:
        import guestctx
        return guestctx.current()
    except Exception:                                      # noqa: BLE001
        return None


def unsubscribe(endpoint):
    sid, who = sub_id(endpoint), _asker()
    with _LOCK: _PRESENT.pop(sid, None)
    return _mutate(_file("subs.jsonl"), lambda items: ([x for x in items if x.get("id") != sid or x.get("guest") != who], len(items)))


def presence(endpoint, visible):
    sid, now = sub_id(endpoint), clock()
    with _LOCK:
        if visible:
            if len(_PRESENT) >= 256:
                for k in [k for k, t in _PRESENT.items() if now - t > PRESENT_S]: del _PRESENT[k]
                if len(_PRESENT) >= 256: _PRESENT.clear()
            _PRESENT[sid] = now
        else: _PRESENT.pop(sid, None)
    return sid


def _public_sub(x):
    return {k: x.get(k) for k in ("id", "label", "created", "last_ok", "fails", "last_error")}


# ── routes ──────────────────────────────────────────────────────────────────────

def _config(q):
    try:
        _crypto()
    except ImportError:                                   # a 500 made the bell look broken; push.js hides it on available: false
        return {"available": False, "error": "push needs: pip install cryptography"}
    now = clock()
    with _LOCK: present = [sid for sid, t in _PRESENT.items() if now - t <= PRESENT_S]
    return {"vapid": vapid_key()[1], "settings": settings(), "quiet_now": in_quiet(settings()),
            "subs": [_public_sub(x) for x in subs() if x.get("guest") == _asker()], "log": log(12) if not _asker() else [], "limits": {"hour": HOUR_CAP, "day": DAY_CAP},
            "held": len(read_all(_file("held.jsonl"))), "present": present}


def _post(fn):
    def route(q, body):
        try: return fn(body if isinstance(body, dict) else {})
        except ValueError as e: return {"error": str(e)}
    return route


def _route_subscribe(b):
    return {"ok": True, "sub": _public_sub(subscribe(b.get("subscription"), b.get("label"), b.get("ua")))}


def _route_test(b):
    ep = b.get("endpoint")
    r = notify("Workbench test", "If you can read this, push works. Tap to open the Workbench.", "/",
               "normal", "other", key="test:" + _new_id(), force=True, only=sub_id(ep) if ep else None)
    return {"ok": r.get("status") == "sent", "result": r}


ROUTES = {
    "/api/push/config": _config,
    "/api/push/subscribe": _post(_route_subscribe),
    "/api/push/unsubscribe": _post(lambda b: {"ok": True, "removed": unsubscribe(b.get("endpoint")) is not None}),
    "/api/push/presence": _post(lambda b: {"ok": True, "id": presence(b.get("endpoint"), bool(b.get("visible", True)))}),
    "/api/push/settings": _post(lambda b: {"ok": True, "settings": save_settings(b)}),
    "/api/push/test": _post(_route_test),
}


# ── source: agent chats ──────────────────────────────────────────────────────────

_GIST = re.compile(r"^[ \t]*(?:\*\*Gist(?::\*\*|\*\*:)|Gist:)[ \t]*(.*)$", re.M)


def _gist(text):
    """The reply's Gist line when it has one, else its first words, as plain text."""
    text = str(text or "")
    last = None
    for last in _GIST.finditer(text):
        pass
    t = (last.group(1) if last and last.group(1).strip() else text)
    t = re.sub(r"```.*?(?:```|$)", " ", t, flags=re.S)
    t = re.sub(r"[*_`#>]+|\[([^\]]*)\]\([^)]*\)", lambda m: m.group(1) or "", t)
    return _cut(t, 200)


def _on_event(s, ev):
    """session.LISTENERS hook, on the session's own thread: quick, never raises."""
    try:
        kind = ev.get("kind")
        if kind not in ("user", "text", "result", "permission") or ev.get("parent") or ev.get("ephemeral"):
            return
        key = s.key
        if kind == "user":
            _REPLY.pop(key, None)
            if len(_TURN) >= 256: _TURN.pop(next(iter(_TURN)))
            _TURN[key] = clock()
            return
        if kind == "text":
            if len(_REPLY) >= 256 and key not in _REPLY: _REPLY.pop(next(iter(_REPLY)))
            _REPLY[key] = str(ev.get("text") or "")
            return
        from . import delegation
        if not delegation.surface(s):                      # a child pane or a seat: its parent reports
            return
        if kind == "permission":
            what = _cut(ev.get("display") or ev.get("tool") or "a tool", 40)
            _async(f"{_name(s)} needs approval", _cut(f"{what}: {ev.get('summary') or ''}", 160),
                   _chat_url(s), "permission", key=f"perm:{key}:{ev.get('id')}", group=key)
            return
        if ev.get("interrupted"):
            return
        # @user in code (inline or fenced) names the rule, not him; each part alone, so one's fence cannot close the other's
        mentioned = _mentions(_REPLY.get(key, "")) or _mentions(ev.get("text"))
        # Only @user pushes a reply; the long-turn push went ("stop the countless notifications to my
        # phone about nothing i just got a notification for an agent completing a task").
        if getattr(s, "quiet", False) or not mentioned:
            return
        if ev.get("is_error"):
            _async(f"{_name(s)}: the turn failed", _cut(ev.get("text"), 160), _chat_url(s), "agent",
                   key=f"err:{key}:{int(clock())}", group=key)
            return
        text = _REPLY.get(key, "")
        _async(_name(s), _gist(text) or "Finished.", _chat_url(s), "agent",
               key=f"reply:{key}:{hashlib.sha1(text.encode()).hexdigest()[:8]}", group=key)
    except Exception:
        pass


def _HEED():
    from ._agent.session import HEED_RE
    return HEED_RE


def _mentions(text):
    from ._agent.mention import strip_code          # no imports there: loading the session from here was circular (Q3-29)
    return bool(_HEED().search(strip_code(text)))


def _name(s):
    t = _cut(getattr(s, "name", "") or getattr(s, "title", "") or "", 60)
    return t or f"Chat in {getattr(s, 'pid', 'workspace')}"


def _chat_url(s):
    return "/?" + urllib.parse.urlencode({"chat": s.key, "project": getattr(s, "pid", "") or ""})


def _async(title, body, url, source, key, group=None):
    threading.Thread(target=notify, args=(title, body, url, "normal", source, key, group), daemon=True,
                     name="push-notify").start()


def _register():
    from ._agent import session as _session
    _session.LISTENERS["push"] = _on_event


# ── source: letters (the CLI writes the file itself, so the server watches it) ────────────

_WATCH = keep(globals(), "_WATCH", lambda: {"sig": "unset"})


def watch_letters():
    from . import letters as L
    if not L.ON:
        return                                            # letters off (28-10): no ping
    sig = L._sig()
    if sig == _WATCH["sig"]:
        return
    _WATCH["sig"] = sig
    state = {x["id"]: x for x in read_all(_file("state.jsonl")) if x.get("id")}
    seen = state.get("letters_seen")
    now_open = [x for x in L.letters("open")]
    ids = {x["id"] for x in now_open}
    if seen is None:                                      # first run: what is already there is not news
        _mutate(_file("state.jsonl"), lambda items: (items + [{"id": "letters_seen", "ids": sorted(ids)}], None))
        return
    new = [x for x in now_open if x["id"] not in set(seen.get("ids", []))]
    if not new and ids == set(seen.get("ids", [])):
        return
    _mutate(_file("state.jsonl"), lambda items: (
        [x for x in items if x.get("id") != "letters_seen"] + [{"id": "letters_seen", "ids": sorted(ids)[-300:]}], None))
    for it in new:
        if clock() - (it.get("created") or 0) > 86400:
            continue
        body = it["text"] + (f" — otherwise: {it['default']}" if it.get("default") else "")
        notify(f"Letter from {it.get('from') or 'an agent'}", body, "/?letters=1", "normal", "letter",
               key="letter:" + it["id"])


def tick():
    for fn in (watch_letters, flush_held, flush_coalesced):
        try:
            fn()
        except Exception:
            pass


def _loop():
    while True:
        time.sleep(1.5)
        tick()                                            # looked up each pass: a reload takes effect


def _start():
    threading.Thread(target=_loop, daemon=True, name="push-tick").start()


def _in_server():
    """Only the Workbench server hosts the listener and the tick thread: the watchdog and the CLI import this
    module to call notify() and must not announce letters a second time."""
    main_file = getattr(sys.modules.get("__main__"), "__file__", "") or ""
    return Path(main_file).name in ("server.py", "scratch_server.py") and os.environ.get("WB_PUSH_NO_THREADS") != "1"


if _in_server():
    try:
        _register()
    except Exception:
        pass
    once(globals(), "_started", _start)


# ── CLI: python workbench/notify.py ───────────────────────────────────────────────────

def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(prog="notify.py", description="Push a message to the owner's phone.")
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("send", help="notify(); prints the decision")
    s.add_argument("--title", required=True)
    s.add_argument("--body", default="")
    s.add_argument("--url", default="/")
    s.add_argument("--priority", default="normal", choices=sorted(TTL))
    s.add_argument("--source", default="other", choices=SOURCES)
    s.add_argument("--key", default=None)
    s.add_argument("--force", action="store_true", help="skip dedup, caps, quiet hours (a test)")
    sp.add_parser("status", help="subscriptions, settings, the last decisions")
    sp.add_parser("test", help="send the test message to every subscription")
    a = p.parse_args(argv)
    if a.cmd == "send":
        r = notify(a.title, a.body, a.url, a.priority, a.source, a.key, force=a.force)
    elif a.cmd == "test":
        r = _route_test({})
    else:
        r = _config({})
    print(json.dumps(r, indent=2, default=str))
    return 0 if r.get("status", "sent") in ("sent", "deduped", "held", "present", "off") else 1
