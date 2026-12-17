"""The action log: what the owner did in the Workbench and what happened to it, per event, with times and in order ("detailed logging of everything").

Two day files in `<log dir>/actions/`, the log dir of errlog.py (`<checkout>/.workbench/logs`, gitignored, so a scratch server writes into its own checkout):

    YYYY-MM-DD.jsonl       his actions (rows from static/actions.js, through panes/actions.py) and each message's hops (`msg`)
    req-YYYY-MM-DD.jsonl   every HTTP request that reached the server, one compact row each; a POST also gets a row before its body is read

Every message has one id, `mid`, from the browser's click to the CLI's echo and the end of the turn. `tools/actions.py` is the lookup.

    msg hops   click, sent, answer, shown, painted, reply-shown, left-page (browser); received, refused, queued, accepted, held-memory, dispatched, echoed, resent, first-output, turn-end, failed, dropped (server);
               and a comment on a page (panes/annotate.py): comment, comment-held, comment-left, comment-read, comment-sent, comment-failed
    timings    ("like my actions with timings etc etc like super detailed"). Every row has `ts`, on our clock, to the ms. A browser row adds `bt` (its own clock), `up` (ms since its page opened), `lag_ms` (how
               long it waited to reach us) and, for an input, `input_ms` (the event to its handler). A request row has `ms`, `read_ms` (its upload), `route_ms`, `cpu_ms` (its own CPU: `ms` minus it is waiting on the GIL, a lock or disk) and `out` (bytes). `effect` is what an action caused:
               `paint_ms`, `first_req_ms`, `answered_ms`, how many requests. `fetch` is every request seen from the browser: `wait_ms`, `ttfb_ms`, `ms`, `bytes`. `page-load`, `pane-drawn`, `longtask`, `slow-event` are
               load and render times. `actions.py trace` prints each hop's gap and a `timing:` line.

Costs nothing at the call: a call puts a row on a queue and returns, a writer thread appends. Nothing here raises, and a full disk loses rows, never a click or a send.

Never in a row: request bodies, cookies, headers, the remote door's token. A body gives its field names and only the values of the fields in BODY_KEEP; a query loses SECRET_NAME. /api/vault/ gives
neither. A row with free text goes through errlog's secrets and tools/fleetlog.redact (The owner's vault values) in the writer thread.

What it costs, measured 05-11 on a scratch server (probe_action_log.py, WB_PROBE_SIZE and WB_PROBE_CPU; `python tools/actions.py size` for the real days):
    CPU        a request 16 us at the call and 5 us in the writer; a browser row 50 us in the writer: 12 ms a minute per open tab, 0.02% of a core. In the page 0.4 ms of main thread per second per tab
               (2.8 with the log, 2.4 without, two runs each), a click's row 0.03 ms, a send's 0.2 ms. CPU is free.
    Disk       is not, raw: one idle pane on screen writes 87 KB a minute (334 rows; half are the polls' own `fetch` rows), 125 MB a day if it stays open. Three such tabs are 375 MB a day, 135 GB a year, on a disk with 574 GB
               free. So a day file is gzipped once it is two days old (11 times smaller here): 34 MB a day, 12 GB a year; ten tabs open day and night 40 GB a year. Nothing is deleted.
"""
import json
import math
import os
import queue
import re
import secrets as _secrets
import sys
import threading
import time
from datetime import datetime, timedelta
import gzip
from pathlib import Path
import shutil
from urllib.parse import parse_qsl, urlencode

import errlog

if str(errlog.ROOT / "tools") not in sys.path:
    sys.path.append(str(errlog.ROOT / "tools"))    # fleetlog, for the owner's vault values

TEXT_MAX = 4000             # a message's words in a row; longer ones say their length in `chars`
FIELD_MAX = 300
QUERY_MAX = 200
QUEUE_MAX = 200_000         # a writer stuck on a dead disk stops growing here
SECRET_NAME = re.compile(r"^(t|token|csrf|secret|password|passwd|pwd|auth|authorization|cookie|api_?key|apikey|code|otp|value|session_?token)$", re.I)
URL_QUERY_SECRET = re.compile(r"([?&](?:t|token|csrf|secret|password|passwd|pwd|auth|authorization|cookie|api_?key|apikey|code|otp|value|session_?token)=)[^&#\s\"']*", re.I)
BROWSER_RESERVED = frozenset({"ev", "ts", "ct", "user", "device", "who", "src", "not_page", "door", "ip"})
GUEST_ID = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")
PASSIVE_EVS = frozenset({"fetch", "effect", "longtask", "slow-event"})
GUEST_PASSIVE_DAY_BYTES = 16 << 20  # 16 MB/day soft cap for passive fetch / 200-GET polls per guest stream
GUEST_MAX_DAY_BYTES = 64 << 20      # 64 MB/day hard cap per guest stream: interactive clicks/errors/POSTs/4xx/5xx keep recording all day
GUEST_RETAIN_DAYS = 30              # compressed guest files older than 30 days are pruned; the owner's files stay forever
_DATE_IN_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl")
VAULT_PATH = "/api/vault/"
PRIVATE_PATHS = ("/api/vault/", "/api/chat/")      # what two people write to each other (panes/chat.py) never reaches the log
# A body field's value is kept only under one of these names: an unknown field says its name and nothing else, so a route that takes a secret under a new name cannot leak it.
BODY_KEEP = {"key", "id", "mid", "target", "behavior", "action", "act", "op", "on", "item", "model", "mode", "what", "name", "task", "worker", "child", "parent_key", "pane", "project",
             "kind", "rel", "path", "href", "tid", "thread", "provider", "ghost", "always", "quiet", "priority", "keep_report", "review_again", "verdict", "row", "page", "state", "why_not",
             "text", "words", "note", "comment", "reason", "why", "title", "message", "owner_line", "reply_to", "how", "phase"}      # a send's `prompt` is in its `msg` row, once
# What a live secret looks like: a key he pastes into a message stays out of the log. The same list as tools/githooks/exfil_guard.py (test_actionlog holds them together).
SECRET_SHAPE = re.compile(
    r"sk-ant-[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9]{32,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|hf_[A-Za-z0-9]{30,}|"
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|xox[abprs]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{10,}|\b[0-9a-f]{32}:[0-9a-f]{32,}\b")
OUT_KEEP = ("ok", "how", "status", "sent", "saved", "state", "reason", "why", "done", "note_to")
_ID = re.compile(r"^[\w.:-]{4,64}$")
PHONE = re.compile(r"Android|iPhone|iPad|Mobile", re.I)
BROWSER = re.compile(r"Mozilla|Chrome|Safari|Firefox", re.I)

_Q = queue.SimpleQueue()
_LOCAL = threading.local()
_THREAD = [None]
_START = threading.Lock()
_STATS = {"rows": 0, "bytes": 0, "lost": 0, "writes": 0, "cpu_s": 0.0}
_BUSY = [False]             # the writer holds a batch it took off the queue
_PACKED = [None]            # the day this server last looked for old files to compress
PLAIN_DAYS = 2              # today and yesterday stay plain, for tail and grep


def folder():
    return Path(os.environ.get("WB_ACTIONS_DIR") or errlog.log_dir() / "actions")


def new_id(prefix="s"):
    return f"{prefix}-{_secrets.token_hex(6)}"


def clean_id(value):
    """A client's id, or None: it goes into every row of a trail, so only a short plain word."""
    return value if isinstance(value, str) and _ID.match(value) else None


def current():
    """The action behind the request this thread is serving, so a send a route makes on his behalf carries it (panes/child_agents.py)."""
    return getattr(_LOCAL, "aid", None)


def tie(aid):
    """This request now belongs to `aid`: a program's send has no id until the route makes one, and its request row should carry it."""
    _LOCAL.aid = clean_id(aid)
    _LOCAL.sent = None


def claim(mid=None):
    """The id of one thing he or a program sent: its own, or the action behind this request, or a new one. An id goes to one send only: a thread that sends twice (annotate._reach going down its owners, mate.sweep, a
    timer) sends two messages, and with one id a refusal by the first would read as the end of the one the second took."""
    cur = current()
    aid = clean_id(mid) or (cur if cur != getattr(_LOCAL, "sent", None) else None) or new_id()
    _LOCAL.aid = _LOCAL.sent = aid
    return aid


def stats():
    return dict(_STATS, queued=_Q.qsize())


def sanitize_text(text):
    """Strip sensitive query parameter values and live secret shapes from free text or URLs."""
    if not isinstance(text, str) or not text:
        return text
    out = URL_QUERY_SECRET.sub(r"\1[redacted]", text)
    return SECRET_SHAPE.sub("[redacted]", out)


# ── the writer ──────────────────────────────────────────────────────────────
def _scrub(row):
    """Free text only: a plain request row has none, so the redaction costs a poll nothing."""
    try:
        text = json.dumps(row, ensure_ascii=False)
        clean = SECRET_SHAPE.sub("[redacted]", URL_QUERY_SECRET.sub(r"\1[redacted]", errlog._scrub(text, ())))
        if clean != text:
            row = json.loads(clean)
        import fleetlog
        return fleetlog.redact(row)
    except Exception:                                   # noqa: BLE001 - a row that cannot be checked is dropped: its text might hold what the check is for
        return {k: v for k, v in row.items() if k not in ("text", "label", "words", "body", "reply", "why", "err", "q", "url", "where", "href")} | {"unchecked": True}


def _guest_id(row):
    u = row.get("user")
    return u if isinstance(u, str) and u != "tin" and GUEST_ID.match(u) else None


def _targets(row):
    """((rel_path, guest_capped), ...): guest browser/usage rows go strictly to guests/<gid>/; guest HTTP `req` rows
    go to both req-<day>.jsonl (for existing server request readers) and guests/<gid>/req-<day>.jsonl (fast per-user lookup)."""
    try: day = time.strftime("%Y-%m-%d", time.localtime(row.get("ts") or time.time()))
    except (OSError, OverflowError, TypeError, ValueError): day = time.strftime("%Y-%m-%d")
    gid, ev = _guest_id(row), row.get("ev")
    if gid:
        if ev == "req": return ((f"req-{day}.jsonl", False), (f"guests/{gid}/req-{day}.jsonl", True))
        return ((f"guests/{gid}/{'usage-' if ev == 'usage' else ''}{day}.jsonl", True),)
    return ((("req-" if ev == "req" else "") + day + ".jsonl", False),)


def _a_test_with_no_folder_of_its_own():
    """A test run from the live checkout goes through the real routes: its fake messages must not read back as his (the same guard as fleetlog's, for the same reason). Asked in the writer, so a request never pays for it."""
    if os.environ.get("WB_ACTIONS_DIR") or os.environ.get("WB_LOG_DIR"):
        return False
    try:
        import fleetlog
        return fleetlog._under_test()
    except Exception:                                   # noqa: BLE001
        return False


def _is_passive(row):
    """High-volume background poll/timing noise that should shed first under guest daily caps."""
    ev = row.get("ev")
    if ev in PASSIVE_EVS:
        return True
    if ev == "req":
        return row.get("m") in ("GET", "HEAD") and (row.get("st") or 0) < 400 and not row.get("err")
    return False


def _write(rows):
    if _a_test_with_no_folder_of_its_own():
        return
    started = time.thread_time()
    by_file = {}
    for row in rows:
        try:
            if row.pop("_text", False):
                row = _scrub(row)
            passive = _is_passive(row)
            encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=str)
            for target in _targets(row):
                by_file.setdefault(target, []).append((encoded, passive))
        except Exception:                               # noqa: BLE001
            _STATS["lost"] += 1
    base = folder()
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        _STATS["lost"] += len(rows)
        return
    for (name, capped), entries in by_file.items():
        try:
            target = base / name
            if capped:
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    cur = target.stat().st_size
                except OSError:
                    cur = 0
                kept = []
                for encoded, passive in entries:
                    limit = GUEST_PASSIVE_DAY_BYTES if passive else GUEST_MAX_DAY_BYTES
                    nbytes = len(encoded.encode("utf-8", "replace")) + 1
                    if cur + nbytes > limit:
                        _STATS["lost"] += 1
                        continue
                    kept.append(encoded)
                    cur += nbytes
                if not kept:
                    continue
                lines = kept
            else:
                lines = [encoded for encoded, _ in entries]
            data = ("\n".join(lines) + "\n").encode("utf-8", "replace")
            # One os.write on O_APPEND: two writers (a server and its replacement in a self-restart) never split a row.
            fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                mv = memoryview(data)
                while mv:
                    mv = mv[os.write(fd, mv):]
            finally:
                os.close(fd)
            _STATS["rows"] += len(lines)
            _STATS["bytes"] += len(data)
            _STATS["writes"] += 1
        except OSError:
            _STATS["lost"] += len(entries)
    _STATS["cpu_s"] += time.thread_time() - started


def _pack_one(path):
    """One old day file into `<name>.gz`. The rename comes first: a late row (a dead tab's queue, sent days on) starts a new plain file, which a later pack appends as one more gzip member. Readers read all three names."""
    hold = path.with_name(path.name + ".packing")
    try:
        if time.time() - hold.stat().st_mtime < 3600:   # another server has it, or one died at it within the hour
            return
    except FileNotFoundError:
        os.rename(path, hold)                           # of two servers in a self-restart, only one wins this
        os.utime(hold)
    tmp = path.with_name(f"{path.name}.gz.{os.getpid()}.tmp")
    try:
        with open(hold, "rb") as src, os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as raw, gzip.GzipFile(path.name, "wb", 6, raw, mtime=0) as out:
            shutil.copyfileobj(src, out, 1 << 20)       # zlib lets go of the GIL for each chunk: a request never waits on this
        gz = path.with_name(path.name + ".gz")
        if gz.exists():
            with open(tmp, "rb") as src, open(gz, "ab") as out:
                shutil.copyfileobj(src, out, 1 << 20)
        else:
            os.rename(tmp, gz)
        hold.unlink()
    finally:
        try: tmp.unlink()
        except OSError: pass


def _file_day(name):
    m = _DATE_IN_NAME.search(name)
    return m.group(1) if m else None


def _pack_dir(directory, cut, retain_cut=None):
    for path in sorted(list(directory.glob("*.jsonl")) + [p.with_suffix("") for p in directory.glob("*.jsonl.packing")]):   # _pack_one itself leaves a hold under an hour old
        try:
            day = _file_day(path.name)
            if day and day < cut:
                _pack_one(path)
        except Exception:                               # noqa: BLE001 - it stays as it is, and readable, until the next try
            pass
    if retain_cut:
        for path in sorted(directory.glob("*.jsonl*")):
            try:
                day = _file_day(path.name)
                if day and day < retain_cut and path.is_file():
                    path.unlink()
            except OSError:
                pass


def _pack_old(base, today):
    """Every day file from before yesterday. The owner's rows stay readable and are never deleted (arithmetic in this module's docstring).
    Guest telemetry files in guests/<gid>/ are compressed after PLAIN_DAYS and pruned after GUEST_RETAIN_DAYS."""
    dt = datetime.strptime(today, "%Y-%m-%d")
    cut = (dt - timedelta(days=PLAIN_DAYS)).strftime("%Y-%m-%d")
    retain_cut = (dt - timedelta(days=GUEST_RETAIN_DAYS)).strftime("%Y-%m-%d")
    _pack_dir(base, cut)
    guests_dir = base / "guests"
    if guests_dir.is_dir():
        for gdir in sorted(guests_dir.iterdir()):
            if gdir.is_dir():
                _pack_dir(gdir, cut, retain_cut=retain_cut)


def _pack_when_the_day_turns():
    today = time.strftime("%Y-%m-%d")
    if _PACKED[0] != today:
        _PACKED[0] = today
        threading.Thread(target=_pack_old, args=(folder(), today), daemon=True, name="actionlog-pack").start()


def _loop():
    while True:
        rows = [_Q.get()]
        _BUSY[0] = True
        try:
            while len(rows) < 2000:
                rows.append(_Q.get_nowait())
        except queue.Empty:
            pass
        try:
            _write(rows)
            _pack_when_the_day_turns()
        except Exception:                               # noqa: BLE001
            _STATS["lost"] += len(rows)
        _BUSY[0] = False


def _put(row):
    try:
        if _Q.qsize() >= QUEUE_MAX:
            _STATS["lost"] += 1
            return
        _Q.put(row)
        if _THREAD[0] is None or not _THREAD[0].is_alive():
            with _START:
                if _THREAD[0] is None or not _THREAD[0].is_alive():
                    _THREAD[0] = threading.Thread(target=_loop, daemon=True, name="actionlog")
                    _THREAD[0].start()
    except Exception:                                   # noqa: BLE001
        _STATS["lost"] += 1


def flush(seconds=5):
    """Wait until what is queued has been written. For a test and for a server about to exit; never on a request."""
    end = time.time() + seconds
    while time.time() < end:
        if _Q.empty() and not _BUSY[0]:
            time.sleep(0.02)                            # the moment between the writer taking a row and saying so
            if _Q.empty() and not _BUSY[0]:
                return True
        time.sleep(0.01)
    return False


# ── rows ────────────────────────────────────────────────────────────────────
def act(ev, ts=None, **fields):
    """A row in the action file: something he did or something that happened to it."""
    _put({"ts": round(ts or time.time(), 3), "ev": str(ev), **{k: v for k, v in fields.items() if v is not None}, "_text": True})


def msg(mid, hop, ts=None, **fields):
    """A hop of a message. `text` is cut to TEXT_MAX and says its full length."""
    text = fields.get("text")
    if isinstance(text, str) and len(text) > TEXT_MAX:
        fields["text"], fields["chars"] = text[:TEXT_MAX], len(text)
    act("msg", ts=ts, mid=mid, hop=hop, **fields)


def device(headers):
    """phone, desktop or script, by what the client says it is. Its address and door are in the row too: `script` is a program on this machine (delegate.py, a hook)."""
    ua = (headers.get("User-Agent") if headers else None) or ""
    if PHONE.search(ua):
        return "phone"
    return "desktop" if BROWSER.search(ua) else "script"


def query(path, raw):
    if path.startswith(VAULT_PATH) or not raw:
        return None
    try:
        pairs = [(k, v[:80]) for k, v in parse_qsl(raw, keep_blank_values=True) if not SECRET_NAME.match(k)]
    except ValueError:
        return None
    return SECRET_SHAPE.sub("[redacted]", urlencode(pairs))[:QUERY_MAX] or None


def body_fields(path, body):
    """What a request's body may say in a row: BODY_KEEP values, cut, and the names of the rest."""
    if not isinstance(body, dict) or path.startswith(PRIVATE_PATHS):
        return None, None
    keep, names = {}, []
    for k, v in body.items():
        if k.startswith("_") or SECRET_NAME.match(k):
            continue
        if k in BODY_KEEP and isinstance(v, (str, int, float, bool)):
            keep[k] = v[:TEXT_MAX] if isinstance(v, str) else v
        else:
            names.append(k)
    return keep or None, names or None


def _parts(h):
    """The (path, raw query) of a handler's request line; a line that did not parse has neither."""
    raw = str(getattr(h, "path", "") or "")
    path, _, q = raw.partition("?")
    return path[:200], q


def _base(h):
    path, q = _parts(h)
    row = {"ts": round(getattr(h, "_act_t", None) or time.time(), 3), "ev": "req", "m": getattr(h, "command", None) or "?", "p": path}
    q = query(path, q)
    if q:
        row["q"] = q
    try:
        row["ip"] = h.client_address[0]
        row["door"] = getattr(h.remote, "door", None) or ("remote" if h.remote.enabled else "local")
    except Exception:                                   # noqa: BLE001
        pass
    headers = getattr(h, "headers", None)
    if headers is not None:
        row["dev"] = device(headers)
    if getattr(h, "_act_user", None):
        row["user"] = h._act_user
    if getattr(h, "_act_device", None):
        row["device"] = h._act_device
    if getattr(h, "_act_who", None):
        row["who"] = h._act_who                         # who sent it and from which device (sender.py): `The owner · phone`, `the guest · phone`
    aid = (clean_id(headers.get("X-WB-Aid")) if headers is not None else None) or current()
    if aid:
        row["aid"] = aid
    return row


def begin(h):
    """The request line has been read. A POST says so now, before its body: a stalled upload leaves this row and no other."""
    try:
        h._act_t = time.time()
        h._act_clock = time.perf_counter()
        h._act_cpu = time.thread_time()             # this request's own CPU: wall `ms` minus it is what it waited for (the GIL, a lock, disk)
        h._act_status = h._act_body = h._act_names = h._act_out = h._act_err = h._act_read_ms = h._act_route_ms = h._act_bytes = h._act_who = h._act_user = h._act_device = None
        headers = getattr(h, "headers", None)
        tie(headers.get("X-WB-Aid") if headers is not None else None)
        if getattr(h, "command", "") == "POST":
            row = _base(h)
            row["phase"] = "in"
            try:
                row["len"] = int((headers.get("Content-Length") if headers is not None else 0) or 0)
            except (TypeError, ValueError):
                row["len"] = 0
            _put(row)
    except Exception:                                   # noqa: BLE001
        pass


def body_read(h):
    """The whole body is in: how long the upload took, apart from what the route took."""
    try:
        h._act_read_ms = round((time.perf_counter() - h._act_clock) * 1000, 1)
    except Exception:                                   # noqa: BLE001
        pass


def stream_open(h):
    """A held stream's row comes when it ends, hours later: this one says when it began."""
    try:
        row = _base(h)
        row["phase"] = "stream"
        _put(row)
    except Exception:                                   # noqa: BLE001
        pass


def end(h, error=None):
    """The request is over: one row, with its status, how long it took and what the route answered. Called once per request by server.H.handle_one_request."""
    try:
        if not getattr(h, "_act_t", None):
            return
        row = _base(h)
        row["st"] = h._act_status
        row["ms"] = round((time.perf_counter() - h._act_clock) * 1000, 1)
        if getattr(h, "_act_cpu", None) is not None:
            row["cpu_ms"] = round((time.thread_time() - h._act_cpu) * 1000, 1)
        for k, v in (("read_ms", h._act_read_ms), ("route_ms", h._act_route_ms), ("out", h._act_bytes)):
            if v is not None:
                row[k] = v
        if h._act_body:
            row["body"] = h._act_body
            row["_text"] = True
        if h._act_names:
            row["fields"] = h._act_names
        out = h._act_out
        if isinstance(out, dict):
            if out.get("error"):
                row["err"] = str(out["error"])[:FIELD_MAX]
                row["_text"] = True
            elif row["m"] == "POST":
                said = {k: out[k] for k in OUT_KEEP if isinstance(out.get(k), (str, int, float, bool))}
                if said or not out:                     # a POST answered with nothing at all is a fact: `{}`
                    row["res"] = said
                    row["_text"] = True
        if error is not None:
            row["err"] = f"{type(error).__name__}: {error}"[:FIELD_MAX]
            row["_text"] = True
        _put(row)
    except Exception:                                   # noqa: BLE001
        pass
    finally:
        h._act_t = None
        _LOCAL.aid = None


def clean_browser_row(row, base, skew):
    """A row a browser sent: plain values, cut, sanitized, with the server's time for it. Nothing here trusts the browser for identity or more than a log: `ui` says whether the page's own origin sent it."""
    row = row if isinstance(row, dict) else {}
    out = {}
    for k, v in list(row.items())[:32]:
        if not isinstance(k, str) or SECRET_NAME.match(k) or k in BROWSER_RESERVED:
            continue
        if isinstance(v, str):
            out[k[:32]] = sanitize_text(v)[:TEXT_MAX if k == "text" else FIELD_MAX]
        elif isinstance(v, (int, float, bool)) or v is None:
            out[k[:32]] = v
        elif isinstance(v, list):
            out[k[:32]] = [sanitize_text(x)[:FIELD_MAX] if isinstance(x, str) else x for x in v[:16] if isinstance(x, (str, int, float, bool))]
    raw_ct = row.get("ct")
    ct = raw_ct if isinstance(raw_ct, (int, float)) and not isinstance(raw_ct, bool) and math.isfinite(raw_ct) else None
    try:
        ts = (ct / 1000 + skew) if ct else time.time()
    except TypeError:
        ct, ts = None, time.time()
    if not math.isfinite(ts):                           # JSON from a script may say NaN or Infinity (a clock, or its window's skew)
        ct, ts = None, time.time()
    if ct:
        out["bt"] = int(ct)                             # the browser's own clock, to the ms; `ts` is that clock moved onto ours
        out["lag_ms"] = max(0, round((time.time() - ts) * 1000))   # how long the row waited in the browser before it reached us
    clean_base = {k: (sanitize_text(v)[:FIELD_MAX] if isinstance(v, str) else v) for k, v in (base or {}).items()}
    merged = {**clean_base, **out}
    for rk in ("user", "device", "who", "src", "not_page", "door", "ip"):
        if rk in clean_base:
            merged[rk] = clean_base[rk]
    return ts, str(row.get("ev") or "?")[:32], merged
