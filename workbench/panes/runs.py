"""Runs — what is happening, and what happened.

ONE pane, because a run has one lifecycle: it starts reporting, it runs, it may
stall, it finishes, it lands in the ledger, and later it earns a verdict. That
lifecycle used to be cut in half across two panes ("Live" and "Runs") whose
names said nothing about which half you were looking at, and they overlapped on
exactly the confusing part — a finished run was in both. The join between the
halves is (run id, attempt id), with an empty attempt for legacy records:
dashboard/progress.py writes dashboard/status/<run>.json while the run is alive
and, on the finishing report(), appends ONE line with the same id to
<project>/registry/runs.jsonl. So the card you watch and the ledger row you
later answer are the same run, and they should be the same thing on screen.

Two sources with very different costs, so two routes:

  /api/runs/state   the status directory (79 small files), polled every 2s.
                    Ephemeral: who is running, who stalled, what finished
                    today. Collected WORKSPACE-WIDE.
  /api/runs/list    the append-only ledger of the CURRENT project. Permanent:
                    question, verdict, artifact receipts, sha, duration. Fetched on
                    demand, and re-fetched only when `state` reports the file
                    changed (mtime+size) — so the expensive half never rides
                    along with the 2s poll.

The scope mismatch is deliberate, not an accident of merging. The pane is
project-scoped because a ledger belongs to a project, but ACTIVE runs are
gathered across the whole workspace: a run that is burning this machine's CPU
matters to you whichever project it is filed under, and the alternative (a
geoai run invisible while you read my-project) is the failure the old workspace-
scoped Live pane was protecting against. FINISHED runs from another project are
*not* paraded here — they belong to that project's ledger — they are only
counted, with one click to go and read them there.

Heartbeat age, process identity and reported outcome are independent facts.
The age windows and recent-window ETA match dashboard/server.py; that module
is not imported because it binds a port at import time.
"""
import json
import math
import os
import re
import threading
import time
from pathlib import Path

import core
from dashboard import progress
from tools import remote_progress
from panes._live import keep

PANE = {"id": "runs", "hideFromNav": True, "title": "Runs", "order": 15, "scope": "project",
        "hint": "Live progress and the experiment ledger — one run lifecycle"}

# ── live half ─────────────────────────────────────────────────────────
STATUS_DIR = core.WS / "dashboard" / "status"
STALE_S = 600             # unfinished card with no update for 10 min -> flagged
KEEP_FINISHED_S = 86400   # a finished card counts as "today" for a day
# A run whose process is gone (exited, or silent and not confirmed alive) leaves "active" an hour after its last
# report: its card never gets an outcome, so without this it read as current for weeks ("theres always a
# shit ton of stale runs and that never gets fixed"; 60 such cards, 1-18 days old). It is listed under `lost` for a day.
GONE_S = 3600
# gpuq's card for a job still waiting in Slurm says so in its detail (tools/gpuq/gpuq.py report_job): "pending: <Reason>"
_GPUQ_RE = re.compile(r"^gpuq-(\d+)$")

# ── ledger half ───────────────────────────────────────────────────────
LEDGER_REL = "registry/runs.jsonl"
MAX_ARTIFACTS = 24        # per run, shipped to the browser
MAX_DAYS = 370            # activity strip window
DEFAULT_LIMIT = 150

# ETA state, kept per server process exactly like the dashboard keeps it: the
# rate is measured over a recent window because stages differ in per-unit cost
# and a whole-history slope misleads right after a stage change.
# Kept across a hot reload, or a save of this file would restart every ETA window.
_hist = keep(globals(), "_hist", dict)               # run id -> [(t, done), ...]
_last_total = keep(globals(), "_last_total", dict)   # run id -> the total we last saw (a change resets the window)
_first_seen = keep(globals(), "_first_seen", dict)   # run id -> t; elapsed fallback for cards without "started"
_parsed = keep(globals(), "_parsed", dict)           # card path -> ((mtime_ns, size), typed card); _cards re-reads changed files only
_ledgers = keep(globals(), "_ledgers", dict)         # ledger path -> (stamp, merged runs); _runs
_project = {}                                        # "memo" -> (project ids, {run id: its project}), for the settled cards
_jobs = keep(globals(), "_jobs", dict)               # (pid, birth) -> the Slurm job id in that process's environment, or ""
_shared = keep(globals(), "_shared", dict)           # project -> (t, _state result); every agent pane's glance reads one
_shared_lock = keep(globals(), "_shared_lock", threading.Lock)       # held by the one caller rebuilding it
_lineage = keep(globals(), "_lineage", dict)         # "stamp" -> children.json (mtime_ns, size); "sid"/"key" -> its entries


# ── live: status cards ────────────────────────────────────────────────
def _eta(run_id, done, total, finished):
    if finished:
        _hist.pop(run_id, None)
        _last_total.pop(run_id, None)
        return None
    h = _hist.setdefault(run_id, [])
    if h and (done < h[-1][1] or _last_total.get(run_id) != total):
        h.clear()                      # rerun or stage/total change -> reset
    _last_total[run_id] = total
    if not h or done != h[-1][1]:
        h.append((time.time(), done))
        del h[:-60]
    if len(h) < 2:
        return None
    # rate measured up to NOW, not to the last update: a burst (a resumed run
    # skipping work already on disk) followed by silence otherwise kept saying
    # "13s left" indefinitely (user, 2026-10-01); now the estimate grows
    # while nothing arrives
    (t0, d0), (t1, d1) = h[max(0, len(h) - 10)], h[-1]
    now = time.time()
    if now - t0 < 5 or d1 <= d0:
        return None
    rate = (d1 - d0) / (now - t0)
    return max(0, round((total - d1) / rate))


def _project_ids():
    """Project ids longest-first, so 'my-project-x' beats a shorter prefix."""
    ids = [p["id"] for p in core.projects(archived=True) if p["id"] != "workspace"]
    return sorted(ids, key=len, reverse=True)


def _project_of(run_id, pids):
    """Run ids are namespaced ('my-project-varqtl'): the longest project id that is the id or ends at one of its dashes."""
    parts = str(run_id or "").split("-")
    for i in range(len(parts), 0, -1):
        if (p := "-".join(parts[:i])) in pids:
            return p
    return None


def _home(proj, pid):
    """Does a run attributed to `proj` belong to the project being viewed?

    An unattributed run ('tier2-pls' names no project) is filed under the
    workspace rather than shown in every project — otherwise six stray cards
    would sit in my-project's record claiming to be my-project's.
    """
    return proj == pid or (proj is None and pid == "workspace")


def _num(v, default):
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    return v if ok else default


def _key(r):
    return (r.get("remote_host_id") or "", r.get("run"), r.get("attempt_id") or "")


def _hidden_key(r):
    if r.get("remote_host_id"):
        return "remote:" + remote_progress._digest(*_key(r))
    return r.get("run")


def _card_project(r, pids):
    if r.get("remote_host_id"):
        return None if r["remote_project"] == "workspace" else r["remote_project"]
    return _project_of(r["run"], pids)


def _queued(r):
    return bool(_GPUQ_RE.match(str(r.get("run") or ""))) and str(r.get("detail") or "").startswith("pending")


def _slurm_job(r):
    """The Slurm job a run's own reporter runs inside: its card's `slurm_job`, else SLURM_JOB_ID from that process's
    environment (Linux /proc, same user). Cached per process identity; "" when there is none or it cannot be read."""
    if r.get("slurm_job"):
        return str(r["slurm_job"])
    pid, birth = r.get("pid"), r.get("process_started")
    if not isinstance(pid, int) or r.get("remote_host_id") or not os.path.isdir("/proc"):
        return ""
    k = (pid, birth)
    if k not in _jobs:
        job = ""
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                for kv in f.read().split(b"\0"):
                    if kv.startswith(b"SLURM_JOB_ID="):
                        job = kv[13:].decode("ascii", "replace")
                        break
        except OSError:
            return ""              # gone or denied: not cached, the next poll asks again
        if len(_jobs) > 2000:
            _jobs.clear()
        _jobs[k] = job
        return job                 # not _jobs[k]: another poll thread may clear it in between
    return _jobs.get(k, "")


def _status(r, now):
    outcome = r.get("outcome")
    if not isinstance(outcome, str):
        outcome = None
    terminal = bool(r.get("finished")) or outcome in progress.OUTCOMES
    heartbeat = "stale" if now - (r.get("updated") or 0) > STALE_S else "fresh"
    # pid_state: the first reporter only (Stop follows _stop_target). proc: anything
    # of the run alive, so a launcher that exited early is not "exited".
    pid_state = progress.process_state(r)
    proc, basis = (pid_state, "") if terminal else progress.liveness_evidence(r, now)
    if terminal:
        outcome = outcome if outcome in progress.OUTCOMES else "unknown"
        state = outcome if outcome != "unknown" else "finished_unknown"
        reason = r.get("reason") or ("outcome not reported" if outcome == "unknown" else "")
    elif r.get("remote_host_id") and not r.get("remote_contact", {}).get("connected"):
        state, reason = "disconnected", "host disconnected; showing last received progress"
        heartbeat = "unverified"
    elif proc in ("exited", "reused"):
        state, reason = "exited", "no process of this run alive; outcome not reported"
        if proc == "reused":
            reason = "PID reused; original process exited; outcome not reported"
    elif heartbeat == "stale":
        state = "stale"
        reason = "no heartbeat for 10+ min; " + (
            "no process seen; within this run's usual gap" if basis == "recent" else {
                "alive": "process still alive", "remote": "process on another host",
            }.get(proc, "process identity unavailable"))
    elif proc == "alive" and _queued(r):
        # the gpuq watcher's heartbeat is alive, the job is not: it waits in Slurm (held, a dependency, resources).
        # Four such jobs read as running beside the two that ran (28-10), one held for three days.
        state, reason = "queued", "waiting in fleetd: " + str(r.get("detail") or "")[len("pending:"):].strip()
    elif proc == "alive":
        state, reason = "running", {
            "descendant": "launcher exited; its child process is alive",
            "recent": "reporter exited; waiting %ds for the next report" % progress.grace_window(r),
        }.get(basis, "")
    elif r.get("remote_host_id"):
        state, reason = "reporting", "remote heartbeat received; process not probed"
    else:
        state = "unverified"
        reason = "heartbeat received; " + ("process on another host" if proc == "remote"
                                            else "process identity unavailable")
    return {"attempt_id": r.get("attempt_id") or "", "state": state,
            "remote_host_id": r.get("remote_host_id") or "",
            "receipt_url": r.get("receipt_url") or "",
            "reason": reason, "outcome": outcome if terminal else None,
            "finished": terminal, "heartbeat": heartbeat, "process_state": proc,
            "pid_state": pid_state}


def _settled(r, now):
    """Finished more than a day ago: only counted."""
    return (max(0, now - (r.get("updated") or 0)) > KEEP_FINISHED_S
            and bool(r.get("finished") or isinstance(r.get("outcome"), str) and r["outcome"] in progress.OUTCOMES))


def _cards(now=None, settled=None):
    """Every status card on disk, parsed. Unreadable/partial files are skipped
    rather than fatal — progress.py writes atomically but AV can still hold a
    file open mid-replace, and one bad card must not blank the pane.

    The numbers are typed here, once, because any script can write a card: a
    string done/started or a list run id raised TypeError in _state and the
    whole route returned 500, taking Home's live strip down to its fallback.

    With a `settled` list the cards settled at `now` go there instead, uncopied: read them, never change them."""
    out, seen = [], set()
    try:
        with os.scandir(str(STATUS_DIR)) as it:
            ents = sorted((e for e in it if e.name.endswith(".json")), key=lambda e: e.name)
    except OSError:
        ents = []
    # 3,000+ cards and most never change again: a file is parsed again only when its mtime or size moved
    # ("runs dropdown in agent panes is turbo laggy")
    for e in ents:
        p = e.path
        try:
            st = e.stat()
        except OSError:
            continue
        stamp = (st.st_mtime_ns, st.st_size)
        seen.add(p)
        hit = _parsed.get(p)
        if hit is None or hit[0] != stamp:
            try:
                with open(p, encoding="utf-8") as f:
                    r = json.load(f)
            except (OSError, ValueError):
                _parsed.pop(p, None)
                continue
            if not isinstance(r, dict):
                _parsed.pop(p, None)
                continue
            run = r.get("run")
            r["run"] = str(run) if isinstance(run, (str, int)) and run != "" else os.path.basename(p)[:-5]
            if not isinstance(r.get("attempt_id"), str):
                r["attempt_id"] = ""
            for k, default in (("done", 0), ("total", 0), ("updated", 0), ("started", None)):
                r[k] = _num(r.get(k), default)
            hit = _parsed[p] = (stamp, r)
        if settled is not None and not hit[1].get("remote_host_id") and _settled(hit[1], now):
            settled.append(hit[1])
        else:
            out.append(dict(hit[1]))
    for gone in [k for k in list(_parsed) if k not in seen]:     # list(): a C-level copy; another caller adds and drops cards meanwhile
        _parsed.pop(gone, None)
    return out + remote_progress.cached_cards(STATUS_DIR)


def _stamp(path):
    """Cheap change detector for the ledger. The 2s poll returns this; the
    browser re-fetches the (much more expensive) ledger only when it moves."""
    try:
        st = path.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


def _ledger_stamp(path):
    # Local verdicts and newly received remote completions both refresh the list.
    return _stamp(path) + "|" + "|".join(
        p.name + ":" + _stamp(p) for p in sorted((STATUS_DIR / ".remote").glob("*.json")))


# ── hiding a run (2026-09-01) ─────────────────────────────────────────────
# The ledger is append-only and never rewritten, so "x this run" is a
# per-project list of run ids the pane leaves out — registry/runs.hidden.json.
# A status card of a run that is finished or stalled is deleted with it: that
# card is exactly the thing "taking up space". A card that is still updating is
# left alone; hiding a live run would hide a real process.
HIDDEN_REL = "registry/runs.hidden.json"
_RUN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,120}$")


def _hidden(pid):
    try:
        path = core.safe(core.proot(pid), HIDDEN_REL)
        return set(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):     # TypeError: valid JSON that is not a list of ids (null, [[...]])
        return set()


def _add_hidden(pid, key):
    """Add one id to the project's hidden list: a locked read-modify-write and an atomic swap, so two clicks at once keep both."""
    path = core.safe(core.proot(pid), HIDDEN_REL)
    with progress.jsonledger.lock_for(path), progress.jsonledger._file_lock(path):
        hid = _hidden(pid)
        hid.add(key)
        progress._write_card(str(path), sorted(hid))
    return hid


def _hide(q, body):
    body = body or {}
    pid = q.get("project", ["workspace"])[0]
    run = str((body or {}).get("run") or "")
    if body.get("remote_host_id"):
        matches = [r for r in remote_progress.cached_cards(STATUS_DIR)
                   if _key(r) == _key(body)]
        if not matches:
            return {"error": "unknown remote receipt"}
        hid = _add_hidden(pid, _hidden_key(matches[0]))
        return {"ok": True, "hidden": len(hid), "card_removed": False}
    if not _RUN_RE.match(run):
        return {"error": "bad run id"}
    hid = _add_hidden(pid, run)
    card = os.path.join(str(STATUS_DIR), run + ".json")
    removed = False
    if os.path.isfile(card):
        try:
            with open(card, encoding="utf-8") as f:
                r = json.load(f)
            r = r if isinstance(r, dict) else {}          # any script writes cards: typed as _cards types them
            age = time.time() - _num(r.get("updated"), 0)
            if r.get("finished") or age > STALE_S:
                os.remove(card)
                removed = True
        except (OSError, ValueError):
            pass
    return {"ok": True, "hidden": len(hid), "card_removed": removed}


def _state(q):
    pid = q.get("project", ["workspace"])[0]
    now = time.time()
    pids = _project_ids()
    hid = _hidden(pid)
    settled = []         # most of the files: their copies and second look were half of this route (6,420 cards, 01-12)
    cards = [c for c in _cards(now, settled) if _hidden_key(c) not in hid]
    settled = [c for c in settled if c["run"] not in hid]

    active, recent, lost = [], [], []
    groups = {}          # project id ("" = unfiled) -> counts
    group = lambda proj: groups.setdefault(proj or "", {"project": proj, "live": 0, "queued": 0, "disconnected": 0,
                                                        "stalled": 0, "exited": 0, "unverified": 0, "lost": 0,
                                                        "today": 0, "cards": 0})
    # A gpuq job whose own process reports (inside the job, fresh heartbeat) is that card: the gpuq card beside it
    # counted the same work twice (gpuq-466 and my-project-zoo-ens-a, 28-10). Read from the reporter's environment.
    inside = {}
    for r in cards:
        if (not r.get("finished") and r.get("outcome") not in progress.OUTCOMES and not _GPUQ_RE.match(r["run"])
                and now - (r.get("updated") or 0) <= STALE_S):
            job = _slurm_job(r)
            if job:
                inside.setdefault(job, r["run"])
    memo = _project.get("memo")
    if memo is None or memo[0] != pids:
        memo = _project["memo"] = (pids, {})
    known = memo[1]
    rated = {k[1] for k in [*_hist, *_last_total]}       # runs with a rate history to drop
    for r in settled:
        run = r["run"]
        if run not in known:
            known[run] = _project_of(run, pids)
        group(known[run])["cards"] += 1
        if run in rated:
            _eta(_key(r), 0, 1, True)
    for r in cards:
        updated = r.get("updated", 0) or 0
        age = max(0, now - updated)
        if _settled(r, now):                             # another host's
            group(_card_project(r, pids))["cards"] += 1
            _eta(_key(r), 0, 1, True)
            continue
        status = _status(r, now)
        finished = status["finished"]
        key = _key(r)
        started = r.get("started") or _first_seen.setdefault(
            key, updated or now)
        elapsed = max(0.0, (updated if finished else now) - started)
        proj = _card_project(r, pids)
        g = group(proj)
        g["cards"] += 1

        if finished:
            _eta(key, 0, 1, True)          # drop any rate history
            if age <= KEEP_FINISHED_S:
                g["today"] += 1
                recent.append({
                    **status,
                    "run": r["run"], "project": proj,
                    "title": r.get("title", r["run"]),
                    "name": plain_name(r.get("title", r["run"]), r.get("purpose"), proj),
                    "purpose": r.get("purpose", ""),
                    "detail": r.get("detail", ""),
                    "updated": updated, "age": round(age),
                    "elapsed_s": round(elapsed) if r.get("started") and not r.get("remote") else None,
                    "done": r.get("done", 0), "total": r.get("total", 0),
                    "sid": str(r.get("sid") or ""),
                })
            continue

        if age > GONE_S and (status["state"] == "exited"
                             or (status["state"] == "stale" and status["process_state"] != "alive")):
            g["lost"] += 1
            _eta(key, 0, 1, True)
            if age <= KEEP_FINISHED_S:
                lost.append({**status, "run": r["run"], "project": proj, "title": r.get("title", r["run"]),
                             "name": plain_name(r.get("title", r["run"]), r.get("purpose"), proj),
                             "detail": r.get("detail", ""), "purpose": r.get("purpose", ""), "updated": updated,
                             "age": round(age), "done": r.get("done", 0), "total": r.get("total", 0),
                             "sid": str(r.get("sid") or "")})
            continue
        job = _GPUQ_RE.match(r["run"])
        if job and job.group(1) in inside and status["state"] == "running":
            g["cards"] -= 1                # folded into the job's own card
            continue

        # Heartbeat age is not proof of exit or failure.
        stalled = status["state"] == "stale"
        bucket = {"running": "live", "reporting": "live", "stale": "stalled"}.get(status["state"], status["state"])
        g[bucket] += 1
        eta = (_eta(key, r.get("done", 0), r.get("total", 1) or 1, False)
               if status["state"] == "running" else None)
        card = {
            **status,
            "run": r["run"], "title": r.get("title", r["run"]),
            "name": plain_name(r.get("title", r["run"]), r.get("purpose"), proj),
            "done": r.get("done", 0), "total": r.get("total", 0),
            "detail": r.get("detail", ""), "purpose": r.get("purpose", ""),
            "finished": False, "project": proj,
            "home": _home(proj, pid),
            "started": r.get("started"), "updated": updated,
            "age": round(age), "stalled": stalled, "eta_s": eta,
            "elapsed_s": None if r.get("remote") else round(elapsed),
            "sid": str(r.get("sid") or ""),     # the agent session that launched it
            # only a run that named its own process can be stopped from here,
            # and never one reporting from inside the server (a Model fit).
            # The pid Stop would end: a launcher that exited hands it to
            # the newest live reporter or child (_stop_target).
            "pid": _stop_pid(r),
        }
        if job:
            card["slurm_job"] = job.group(1)
        elif _slurm_job(r) in inside:
            card["slurm_job"] = _slurm_job(r)
        # total estimate: elapsed + rate-based ETA, with a fraction-based
        # fallback once enough of the run is behind us to trust the fraction
        if eta is not None:
            card["est_total_s"] = round(elapsed + eta)
        else:
            frac = (r.get("done", 0) or 0) / ((r.get("total", 1) or 1))
            card["est_total_s"] = (round(elapsed / frac)
                                   if frac > 0.02 and status["state"] == "running" else None)
        active.append(card)

    # Stalled first, then most recently heard from. A stall is the one thing
    # here that wants attention now; everything else is just news.
    active.sort(key=lambda r: (not r["stalled"], -r["updated"]))
    recent.sort(key=lambda r: -r["updated"])
    lost.sort(key=lambda r: -r["updated"])

    here = groups.get(pid if pid != "workspace" else "",
                      {"project": None, "live": 0, "stalled": 0,
                       "today": 0, "cards": 0})
    elsewhere = [g for k, g in groups.items() if not _home(g["project"], pid)]
    elsewhere.sort(key=lambda g: (-(g["live"] + g["stalled"]), -g["today"],
                                  str(g["project"])))

    path = core.safe(core.proot(pid), LEDGER_REL)
    return {
        "now": now,
        "project": pid,
        "active": active,
        "recent": recent,
        "lost": lost,
        "counts": {
            "live": sum(1 for r in active if r["state"] in ("running", "reporting")),
            "queued": sum(1 for r in active if r["state"] == "queued"),
            "lost": len(lost),
            "disconnected": sum(1 for r in active if r["state"] == "disconnected"),
            "exited": sum(1 for r in active if r["state"] == "exited"),
            "unverified": sum(1 for r in active if r["state"] == "unverified"),
            "stalled": sum(1 for r in active if r["stalled"]),
            "today": len(recent),
            "cards": len(cards) + len(settled),
            "here_live": here["live"], "here_stalled": here["stalled"],
        },
        "elsewhere": elsewhere,
        "remote_hosts": [remote_progress.host_status(h, now)
                         for h in remote_progress.read_cache(STATUS_DIR)],
        "ledger": {"rel": LEDGER_REL, "exists": path.exists(),
                   "stamp": _ledger_stamp(path)},
        "stale_s": STALE_S,
        "keep_finished_s": KEEP_FINISHED_S,
        "status_dir": str(STATUS_DIR),
    }


_SLUGGY = re.compile(r"^(gpuq[ -]?\d+\b|\S*[-_]\S*$)")


def plain_name(title, purpose="", project=""):
    """What a person reads for a run: its title when that is words, else the purpose ("gpuq 504 zoo-posthoc-save-gpu"
    -> "my-project zoo post-hoc Grelet + drift: save fold-ALL GPU models"), led by the project when the purpose
    does not name it. The id and slug stay in the tooltip ("i have 0 info from gpuq numbers")."""
    t, p = (title or "").strip(), (purpose or "").strip()
    if t and not _SLUGGY.match(t):
        return t
    if not p:
        return t
    p = re.split(r"(?<=[a-z0-9\)])\.\s", p, maxsplit=1)[0].rstrip(".")
    if len(p) > 90:
        p = p[:89].rsplit(" ", 1)[0] + "…"
    if project and project != "workspace" and project.lower() not in p.lower():
        p = project + ": " + p
    return p


# ── glance: one agent pane's runs, for the Runs button in its head ──────
GLANCE_TTL = 2.0          # s; ten panes polling every 5 s share one _state
_GLANCE_KEYS = ("run", "attempt_id", "title", "name", "ident", "state", "reason", "outcome", "done", "total", "detail", "purpose",
                "project", "updated", "age", "elapsed_s", "eta_s", "est_total_s", "sid", "slurm_job", "stalled",
                "process_state")


GLANCE_FAIL_S = 3600      # a failed run stays in the dropdown this long, with its "!", so a failure is not missed
CHILDREN = Path.home() / ".claude" / "workbench-agent" / "children.json"   # worker pane -> its parent (delegate.py)


def _same(a, b):
    """Session ids match; gpuq's fleet log keeps 8 characters of one."""
    return bool(a and b) and (a == b or (len(b) >= 8 and a.startswith(b)) or (len(a) >= 8 and b.startswith(a)))


def _links():
    """children.json as two lookups, child session id and child pane key -> (parent sid, parent key). The request thread only reads the
    last maps: the 7.6 MB parse (195-233 ms of CPU, 01-12; glance cpu p90 went 3-6 ms -> 234-256 ms while workers ran) is redone by
    _refresh_links in the runs-shared rebuild. Only the first caller ever, with no maps yet, parses here."""
    if "stamp" not in _lineage:
        _refresh_links()
    return _lineage.get("sid", {}), _lineage.get("key", {})


def _refresh_links():
    """Rebuild the lineage maps when children.json or its archive moved; 6 MB at 28-10, so never on every poll."""
    try:
        from panes.child_agents import _archive
        stamp = _archive().stamp(CHILDREN)               # the live file and its archive: a run of a settled worker still finds its parent
        CHILDREN.stat()
    except OSError:
        _lineage.update(stamp=None, sid={}, key={})
        return
    if _lineage.get("stamp") == stamp:
        return
    by_sid, by_key = {}, {}
    try:
        from panes.child_agents import history
        kids = history(CHILDREN)
    except (OSError, ValueError):
        kids = {}
    for c in kids.values() if isinstance(kids, dict) else ():
        if not isinstance(c, dict):
            continue
        up = (str(c.get("parent_sid") or ""), str(c.get("parent_key") or ""))
        if c.get("child_sid"):
            by_sid[str(c["child_sid"])] = up
        if c.get("child_key"):
            by_key[str(c["child_key"])] = up
    _lineage.update(stamp=stamp, sid=by_sid, key=by_key)


def _chain(run_sid):
    """The run's session and every pane above it: a worker's run, or a worker of a worker's, is its parent's too
    ("the my-project orchestrator is the front facing pane for the current computation running but its
    showing as elsewhere, this is wrong bcs its his experiment but done through a worker")."""
    by_sid, by_key = _links()
    sids, keys = {run_sid}, set()
    up = by_sid.get(run_sid) or next((v for k, v in by_sid.items() if _same(k, run_sid)), None) if run_sid else None
    for _ in range(16):
        if not up:
            break
        psid, pkey = up
        if (psid in sids and psid) or (pkey in keys and pkey):
            break
        if psid:
            sids.add(psid)
        if pkey:
            keys.add(pkey)
        up = by_key.get(pkey) or by_sid.get(psid)
    return sids, keys


def _mine(r, sid, key=""):
    """A run belongs to the pane whose session launched it, and to every pane above that one."""
    s = r.get("sid") or ""
    if not s or not (sid or key):
        return False
    if _same(sid, s):
        return True
    sids, keys = _chain(s)
    return (key and key in keys) or any(_same(sid, x) for x in sids if x)


def shared_state(now=None):
    """_state of every project, from the 2 s cache every agent pane's glance and the Agents page read.

    Two things made this the server's biggest cost on 17-11 (22:24-23:03, 1041 glance calls = 1987 of 4845 handler seconds, 41%, 1.9 s each):
    the cache was stamped with the time the request ARRIVED, so a rebuild that took 1.9 s left it valid for 0.1 s and the next poll rebuilt it
    again; and every poll that found it stale rebuilt it itself, side by side. Now the stamp is the time the rebuild FINISHED, and one caller
    rebuilds while the others get the last answer at once (the first ever caller waits).
    v2 wave 5 (24-11, click lag): no request rebuilds once there is an answer. The poll that finds it old gets it at once and the
    rebuild (115 ms of CPU over 6,193 cards, measured 24-11) runs in a daemon thread: a click fans out ten polls at once, and the
    one that drew the rebuild was what the pane waited on."""
    now = time.time() if now is None else now
    t, d = _shared.get("workspace", (0, None))
    if d is not None and now - t <= GLANCE_TTL:
        return d
    if not _shared_lock.acquire(blocking=d is None):
        return d                                         # a rebuild is running: this poll is not worth a second one
    if d is not None:
        threading.Thread(target=_rebuild_shared, args=(now, True), daemon=True, name="runs-shared").start()
        return d
    try:
        return _rebuild_shared(now)
    finally:
        _shared_lock.release()


def _rebuild_shared(now, release=False):
    try:
        t2, d2 = _shared.get("workspace", (0, None))
        if d2 is not None and now - t2 <= GLANCE_TTL:    # it finished while this call waited for the lock
            return d2
        d = _state({"project": ["workspace"]})
        _shared["workspace"] = (max(now, time.time()), d)
        _refresh_links()                                 # here, not in _glance: the lineage parse stays off the request thread
        return d
    except Exception:                                    # noqa: BLE001 - the background rebuild keeps the last answer
        if not release:
            raise
        return d2
    finally:
        if release:
            _shared_lock.release()


def _glance(q):
    """What the Runs button and its dropdown draw: this pane's running and queued runs (its workers' too), a failed or
    dead one for an hour, then the rest of the machine's live ones. Completed runs are not listed ("i dont
    really wanna see all the completed runs its noise"); the ledger has them. A few KB from a 2 s shared cache."""
    sid, key = q.get("sid", [""])[0], q.get("key", [""])[0]
    now = time.time()
    d = shared_state(now)
    slim = lambda r, kind: dict({k: r.get(k) for k in _GLANCE_KEYS}, kind=kind,
                                ident=r.get("title") if r.get("title") != r.get("name") else "")
    live = [r for r in d["active"] if r["state"] not in ("exited",)]
    own = {id(r): _mine(r, sid, key) for r in d["active"] + d["recent"]}
    mine = ([slim(r, "live") for r in live if own[id(r)]]
            + [slim(r, "exited") for r in d["active"] if r["state"] == "exited" and own[id(r)]]
            + [slim(r, "done") for r in d["recent"]
               if own[id(r)] and r.get("outcome") == "failure" and r.get("age", 0) <= GLANCE_FAIL_S])
    other = [slim(r, "live") for r in live if not own[id(r)]]
    count = lambda rows, *st: sum(1 for r in rows if r["kind"] == "live" and r["state"] in st)
    return {"now": now, "sid": sid, "key": key, "mine": mine, "other": other,
            "counts": {"mine_running": count(mine, "running", "reporting"), "mine_queued": count(mine, "queued"),
                       "mine_stale": count(mine, "stale", "unverified", "disconnected"),
                       "running": d["counts"]["live"], "queued": d["counts"]["queued"],
                       "stale": d["counts"]["stalled"], "lost": d["counts"]["lost"]}}


# ── ledger ────────────────────────────────────────────────────────────
def _ledger(pid):
    """(project root, ledger path). Even our own constant goes through safe()
    so the pane cannot be the one exception that walks out of the project."""
    root = core.proot(pid)
    return root, core.safe(root, LEDGER_REL)


def _runs(path):
    """_merge(_read(path)) once per (mtime, size), not ~60 ms per list call on a 5 MB ledger; callers never change the rows."""
    stamp, hit = _stamp(path), _ledgers.get(str(path))
    if hit is None or hit[0] != stamp:
        hit = _ledgers[str(path)] = (stamp, _merge(_read(path)))
    return list(hit[1])


def _read(path):
    """Raw records, in file order. A malformed line is skipped, never fatal —
    the ledger is append-only from several writers and one bad line must not
    hide the other hundred."""
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get("run") and isinstance(r["run"], (str, int)):
                out.append(_typed(r))
    return out


def _typed(r):
    """One ledger row with the types the list relies on, as _cards types a card: any script appends here, and one row with a
    list for an id, a word for `seconds` or a dict of artifacts raised TypeError and the whole ledger answered 500."""
    r["run"] = str(r["run"])
    if "attempt_id" in r and not isinstance(r["attempt_id"], str):
        r["attempt_id"] = str(r["attempt_id"]) if isinstance(r["attempt_id"], int) else ""
    if "seconds" in r:
        s = r["seconds"]
        try:
            s = float(s) if isinstance(s, str) else s           # "16.7" from a shell script is still 16.7 s
        except ValueError:
            s = None
        r["seconds"] = _num(s, None)
    for k in ("artifacts", "artifact_manifest", "argv"):
        if k in r and not isinstance(r[k], list):
            r[k] = [r[k]] if isinstance(r[k], str) and r[k] else []
    for k in ("ts", "title", "purpose", "script", "sha", "reason", "outcome", "source", "remote_host_id"):
        if r.get(k) is not None and not isinstance(r[k], str):
            r[k] = json.dumps(r[k]) if isinstance(r[k], (list, dict)) else str(r[k])
    return r


def _merge(recs):
    """Later records REFINE earlier ones for the same run attempt.

    Identical semantics to projects/my-project/tools/pg.py runs(): merge field
    by field, newest non-empty wins — a `pg verdict` record carries only
    {ts, run, verdict}, so a naive overwrite would erase the run's script,
    purpose and artifacts. `ts` is the RUN's time and is never overwritten by
    a verdict's, or the ledger orders itself by when conclusions were typed up
    rather than by when the work happened.
    """
    merged, latest = {}, {}
    for r in recs:
        key = _key(r)
        # Old CLI verdicts name only the human run: refine the latest attempt
        # seen at that point in the log, never every rerun with that name.
        is_verdict = r.get("source") == "verdict" or (
            r.get("verdict") and not any(k in r for k in ("title", "script", "outcome")))
        if "attempt_id" not in r and is_verdict:
            key = latest.get(r["run"], key)
        cur = merged.setdefault(key, {})
        if not is_verdict:
            latest[r["run"]] = key
        for k, v in r.items():
            if k == "ts" and "ts" in cur:
                continue
            if v not in ("", None, [], {}) or k not in cur:
                cur[k] = v
    return sorted(merged.values(), key=lambda r: str(r.get("ts") or ""))


def _unrecorded(cards, pid, pids, known):
    """Finished status cards this project owns that never reached the ledger.

    A run that happened and left no record is exactly the gap the ledger exists
    to close, so it is listed (flagged, unanswerable) rather than dropped. In
    practice these are runs from before the ledger existed, or scripts launched
    from outside any project tree.
    """
    out = []
    for r in cards:
        if r.get("remote_host_id"):
            continue
        if _key(r) in known or not r.get("finished"):
            continue
        if not _home(_card_project(r, pids), pid):
            continue
        updated = r.get("updated", 0) or 0
        started = r.get("started")
        out.append({
            "attempt_id": r.get("attempt_id") or "",
            "outcome": r.get("outcome") or "unknown", "reason": r.get("reason") or "",
            "run": r["run"],
            "ts": (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(updated))
                   if updated else ""),
            "title": r.get("title") or r["run"],
            "purpose": r.get("purpose") or "",
            "seconds": (round(max(0.0, updated - started), 1)
                        if started and updated else None),
            "verdict": "", "artifacts": [], "source": "card-only",
        })
    return out


def _day(r):
    return str(r.get("ts") or "")[:10]


def _days(runs):
    """Dense runs-per-day series over the recorded period (empty days kept, so
    the gaps in the work are visible)."""
    from datetime import date, timedelta
    ds = [d for d in (_day(r) for r in runs) if len(d) == 10 and d[4] == "-"]
    if not ds:
        return [], "", ""
    counts = {}
    for d in ds:
        counts[d] = counts.get(d, 0) + 1
    first, last = min(ds), max(ds)
    try:
        lo, hi = date.fromisoformat(first), date.fromisoformat(last)
    except ValueError:
        return ([{"day": d, "n": counts[d]} for d in sorted(counts)], first, last)
    if (hi - lo).days + 1 > MAX_DAYS:
        lo = hi - timedelta(days=MAX_DAYS - 1)
    out, d = [], lo
    while d <= hi:
        k = d.isoformat()
        out.append({"day": k, "n": counts.get(k, 0)})
        d += timedelta(days=1)
    return out, first, last


def _match(r, needle):
    if not needle:
        return True
    hay = " ".join(str(r.get(k) or "") for k in
                   ("run", "title", "purpose", "script", "verdict", "sha"))
    hay += " " + " ".join(
        str(a.get("path", "")) if isinstance(a, dict) else str(a)
        for a in (r.get("artifacts") or []))
    return needle in hay.lower()


def _view(root, r, live_ids):
    """Trim one merged record for the wire. Artifact paths come out of a data
    file, so every one of them goes through safe() before we admit it exists."""
    arts = []
    refs = r.get("artifact_manifest") or r.get("artifacts") or []
    for raw in refs[:MAX_ARTIFACTS]:
        if r.get("remote_host_id"):
            ref = (raw.get("path") or raw.get("uri") or "artifact manifest") if isinstance(raw, dict) else raw
            ref = str(ref)
            arts.append({"path": ref, "name": ref.replace("\\", "/").rsplit("/", 1)[-1],
                         "exists": False, "remote": True, "receipt_url": r.get("receipt_url") or ""})
            continue
        if isinstance(raw, dict):
            a = dict(raw)
            rel = str(a.get("path") or "")
        else:
            # Before explicit receipts every artifact was inferred from its
            # mtime. Preserve that provenance when reading old ledger rows.
            a, rel = {"provenance": "inferred"}, str(raw)
        if not rel:
            continue
        try:
            p = core.safe(root, rel)
        except (ValueError, OSError):
            continue
        provenance = (str(a.get("provenance") or "inferred").lower()
                      if isinstance(a, dict) else "inferred")
        if provenance not in ("explicit", "inferred"):
            provenance = "inferred"
        name = Path(rel).name + (" · inferred" if provenance == "inferred" else "")
        arts.append({
            "path": rel, "name": name, "exists": p.exists(),
            "provenance": provenance,
            "size": (a.get("size") if isinstance(a.get("size"), int)
                     and not isinstance(a.get("size"), bool) else None),
            "sha256": str(a.get("sha256") or ""),
            "role": str(a.get("role") or ""),
            "step": str(a.get("step") or ""),
        })
    return {
        "run": r.get("run", ""),
        "attempt_id": r.get("attempt_id") or "",
        "remote_host_id": r.get("remote_host_id") or "",
        "receipt_url": r.get("receipt_url") or "",
        "outcome": r.get("outcome") or "unknown",
        "reason": r.get("reason") or "",
        "ts": str(r.get("ts") or ""),
        "day": _day(r),
        "title": r.get("title") or "",
        "name": plain_name(r.get("title") or "", r.get("purpose") or "", r.get("project") or ""),
        "purpose": r.get("purpose") or "",
        "script": r.get("script") or "",
        "argv": [str(a) for a in (r.get("argv") or [])][:20],
        "sha": r.get("sha") or "",
        "dirty": bool(r.get("dirty")),
        "seconds": r.get("seconds"),
        "verdict": str(r.get("verdict") or "").strip(),
        "artifacts": arts,
        "n_artifacts": len(refs),
        "source": r.get("source") or "",
        # the join, resolved server-side so the row can say so even before the
        # first poll lands: this run still has a status card from today
        "carded": _key(r) in live_ids,
    }


def _flag(q, key):
    return (q.get(key, ["0"])[0] or "0").lower() not in ("0", "false", "")


def _list(q):
    """The ledger, faceted. Filtering and paging are server-side on purpose:
    the browser never has to hold a ledger it did not ask for, however long
    this file grows."""
    pid = q.get("project", ["workspace"])[0]
    root, path = _ledger(pid)
    pids = _project_ids()
    cards = _cards()
    now = time.time()
    fresh_ids = {_key(r) for r in cards
                 if r.get("finished") and now - (r.get("updated") or 0) <= KEEP_FINISHED_S}

    runs = _runs(path) if path.exists() else []
    for card in cards:
        if card.get("remote_host_id") and card.get("finished") and _home(_card_project(card, pids), pid):
            runs.append(dict(card, ts=time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(card["updated"])),
                             seconds=None, script="", argv=[], verdict="",
                             artifacts=card.get("artifact_manifest") or card.get("artifacts") or []))
    hid = _hidden(pid)
    if hid:
        runs = [r for r in runs if _hidden_key(r) not in hid]
        cards = [c for c in cards if _hidden_key(c) not in hid]
    n_ledger = len(runs)
    extra = _unrecorded(cards, pid, pids, {_key(r) for r in runs})
    runs = sorted(runs + extra, key=lambda r: str(r.get("ts") or ""))

    days, first, last = _days(runs)
    total = len(runs)
    with_verdict = sum(1 for r in runs if str(r.get("verdict") or "").strip())

    needle = (q.get("q", [""])[0] or "").strip().lower()
    verdict = (q.get("verdict", ["any"])[0] or "any").lower()
    day = (q.get("day", [""])[0] or "")[:10]
    # A RANGE, not just a day: "last week" and "since tuesday" are the two most
    # natural things to ask for and a single-day filter cannot express either.
    since = (q.get("since", [""])[0] or "")[:10]
    until = (q.get("until", [""])[0] or "")[:10]
    sort = (q.get("sort", ["recent"])[0] or "recent").lower()

    sel = [r for r in runs if _match(r, needle)]
    if verdict == "yes":
        sel = [r for r in sel if str(r.get("verdict") or "").strip()]
    elif verdict == "no":
        sel = [r for r in sel if not str(r.get("verdict") or "").strip()]
    if day:
        sel = [r for r in sel if _day(r) == day]
    if since:
        sel = [r for r in sel if _day(r) >= since]
    if until:
        sel = [r for r in sel if _day(r) <= until]
    if _flag(q, "fresh"):
        sel = [r for r in sel if _key(r) in fresh_ids]
    if _flag(q, "unrecorded"):
        sel = [r for r in sel if r.get("source") == "card-only"]
    matched = len(sel)

    if sort == "longest":
        # duration facet: a flat list, longest first. Runs with no recorded
        # duration sort last rather than reading as instant.
        sel.sort(key=lambda r: -(r.get("seconds") or -1))
    else:
        sel.reverse()                              # newest first

    try:
        limit = max(1, min(2000, int(q.get("limit", [DEFAULT_LIMIT])[0])))
    except (TypeError, ValueError):
        limit = DEFAULT_LIMIT
    page = sel[:limit]

    return {"available": path.exists() or bool(runs), "ledger": LEDGER_REL, "project": pid,
            "runs": [_view(root, r, fresh_ids) for r in page],
            "total": total, "n_ledger": n_ledger, "n_unrecorded": len(extra),
            "matched": matched, "shown": len(page), "limit": limit,
            "with_verdict": with_verdict, "sort": sort, "day": day,
            "since": since, "until": until,
            "days": days, "first": first, "last": last,
            "max_day": max([d["n"] for d in days], default=0),
            "max_seconds": max([r.get("seconds") or 0 for r in page], default=0),
            "stamp": _ledger_stamp(path)}


def _verdict(q, body):
    """Record a verdict by APPENDING one line. Nothing here ever rewrites the
    ledger — it is the record of what happened, and a rewrite could lose a
    record written by a run in flight. The appended record carries only
    {ts, run, verdict, source}; _merge() folds it onto the run without
    touching the run's own ts, script, purpose or artifacts."""
    if body.get("remote_host_id"):
        return {"error": "remote receipts are read-only; record the verdict on the source host"}
    pid = q.get("project", ["workspace"])[0]
    root, path = _ledger(pid)
    if not path.exists():
        return {"error": f"no ledger at {LEDGER_REL} in {pid}"}
    run = str(body.get("run") or "").strip()
    text = " ".join(str(body.get("verdict") or "").split())
    if not run:
        return {"error": "no run id"}
    if not text:
        return {"error": "verdict is empty"}
    with progress.jsonledger.lock_for(path), progress.jsonledger._file_lock(path):
        records = _merge(_read(path))
        attempt = body.get("attempt_id")
        matches = [r for r in records if r["run"] == run
                   and (attempt is None or (r.get("attempt_id") or "") == attempt)]
        if not matches:
            return {"error": f"unknown run attempt: {run}"}
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "run": run,
               "attempt_id": matches[-1].get("attempt_id") or "",
               "verdict": text, "source": "verdict"}
        raw = path.read_bytes()
        lead = "" if (not raw or raw.endswith(b"\n")) else "\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(lead + json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return {"ok": True, "run": run, "verdict": text, "ts": rec["ts"],
            "stamp": _ledger_stamp(path)}


# ── reachable by sentence ─────────────────────────────────────────────
# See PANE_CONTRACT.md. panes/ask.py collects this; nothing central lists it.
ASK = {
    "what": "experiment runs — what is running now, and the ledger of what has "
            "run: each run's question, script, duration, artifacts and verdict",
    "filters": {
        "status": {"type": "enum", "values": ["any", "answered", "unanswered"],
                   "what": "a run is answered once a verdict is written on it; "
                           "'open', 'no verdict', 'unresolved' all mean unanswered"},
        "q": {"type": "text",
              "what": "free text, matched against run id, title, the run's "
                      "question, script path, verdict text and artifact names"},
        "since": {"type": "date", "what": "on or after this day (inclusive)"},
        "until": {"type": "date", "what": "on or before this day (inclusive)"},
        "day": {"type": "date", "what": "one single day"},
        "sort": {"type": "enum", "values": ["recent", "longest"],
                 "what": "recent = newest first (default); longest = by duration"},
        "live": {"type": "bool",
                 "what": "only runs still running or finished in the last 24h"},
        "unrecorded": {"type": "bool",
                       "what": "finished but never written to the ledger"},
    },
    "examples": ["unanswered runs", "pls runs from last week",
                 "what is running right now", "longest runs this month"],
    "shots": [
        '"unanswered runs" -> {"pane":"runs","filters":{"status":"unanswered"},'
        '"say":"unanswered runs"}',
        '"pls runs from last week" -> {"pane":"runs","filters":{"q":"pls",'
        '"since":"<today minus 7 days>"},"say":"pls runs, last 7 days"}',
        '"what is running right now" -> {"pane":"runs","filters":{"live":true},'
        '"say":"live runs"}',
        '"the runs that beat baseline" -> {"pane":"runs","filters":'
        '{"status":"answered","q":"baseline"},"say":"answered runs, baseline"}',
        '"how long did the tabpfn runs take" -> {"pane":"runs","filters":'
        '{"q":"tabpfn","sort":"longest"},"say":"tabpfn runs by duration"}',
    ],
}

_STOP = {"the", "and", "for", "with", "that", "this", "does", "not", "run",
         "runs", "from", "into", "its", "are", "was", "still", "same", "under",
         "any", "all", "one", "two", "new", "old", "get", "got", "has", "have",
         "which", "what", "when", "why", "how", "anything", "our", "their",
         "than", "then", "more", "less", "only", "just", "even", "over", "out"}


def ask_vocab(pid):
    """The words this project's ledger actually uses.

    A schema alone is not enough to resolve "the pls runs" or "the tabpfn arm":
    the model has to know those words exist here. They come out of the data, so
    they cannot rot.
    """
    root, path = _ledger(pid)
    if not path.exists():
        return {"notes": [f"{pid} has no ledger yet — navigating there is all "
                          f"that is possible"]}
    runs = _runs(path)
    days = sorted({_day(r) for r in runs if _day(r)})
    counts = {}
    for r in runs[-120:]:
        hay = " ".join(str(r.get(k) or "") for k in ("run", "title", "script", "purpose"))
        for w in re.findall(r"[a-zA-Z][a-zA-Z0-9_+-]{2,}", hay.lower()):
            if w in _STOP or w == pid or len(w) > 22:
                continue
            counts[w] = counts.get(w, 0) + 1
    top = [w for w, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:30]]
    n_open = sum(1 for r in runs if not str(r.get("verdict") or "").strip())
    notes = [f"{len(runs)} runs in the ledger, {n_open} unanswered" +
             (f"; days with runs {days[0]} .. {days[-1]}" if days else "")]
    if top:
        notes.append("words that occur in this project's run ids, titles, "
                     "scripts and questions: " + ", ".join(top))
    return {"notes": notes}


def _proc_line(pid):
    """The command line of a live pid, or None. Uses psutil with PowerShell fallback."""
    try:
        import psutil
        p = psutil.Process(int(pid))
        return " ".join(p.cmdline() or []) or None
    except Exception:
        pass
    import subprocess
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}')"
             ".CommandLine"],
            capture_output=True, text=True, timeout=15, startupinfo=si,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
    except Exception:
        return None
    return out or None


def _is_workbench_server(line):
    """The rule handover.py uses: the workbench is a bare `server.py`, or one
    with workbench in its path. The dashboard's server.py is not."""
    for arg in line.split():
        arg = arg.strip('"').lower()
        if arg.endswith("server.py"):
            return arg == "server.py" or "workbench" in arg
    return False


def _in_server(pid):
    """A card written from inside this process: a Model-pane fit runs as a
    thread here, so its pid IS the Workbench server."""
    return pid == os.getpid()


def _stop_pid(r):
    if not isinstance(r.get("pid"), int):
        return None
    target = _stop_target(r)
    return target[0] if target and not _in_server(target[0]) else None


def _stop_target(rec):
    """(pid, birth) of the process Stop ends, or None.

    The card's pid is the first reporter, often a launcher that started the
    worker and exited (2026-10-06): the run kept reporting and the card
    offered no Stop. So: the first reporter while it lives, else the newest
    reporter still alive, else the newest live child of a reporter that
    exited (Windows keeps an orphan's parent pid; the rule is
    progress._live_descendant's). Owners never count: the agent session
    above a `python -c` report is not the run, and stopping the run must
    not end the agent."""
    if progress.process_state(rec) == "alive":
        return rec.get("pid"), rec.get("process_started")
    own = [(rec.get("pid"), rec.get("process_started"))] + [
        tuple(x[:2]) for x in rec.get("reporters") or () if isinstance(x, list) and len(x) >= 2]
    own = [(p, b) for p, b in own if isinstance(p, int) and not isinstance(p, bool) and p > 0
           and isinstance(b, (int, float))]
    alive = lambda p, b: progress.process_state(dict(rec, pid=p, process_started=b)) == "alive"
    for pid, birth in reversed(own[1:]):
        if alive(pid, birth):
            return pid, birth
    for child, born in progress._descendants(rec, own):   # owners never count; newest first; POSIX adds the env-marked orphans
        if alive(child, born):
            return child, born
    return None


def _stop(q, body):
    """POST — stop a run by its own reported pid.

    Guarded three ways before anything is killed, because this ends somebody's
    work: the pid must come from a status file we can read, the process must
    still be alive, and its command line must be a python process running
    inside this workspace. A run that reports no pid (an older harness, a
    wrapper) simply cannot be stopped from here and says so.

    A kill costs one stage, not a session — every long run in this workspace
    is checkpointed and resumable by convention (CLAUDE.md).
    """
    b = body or {}
    if b.get("remote_host_id") or b.get("remote"):
        return {"error": "remote runs cannot be stopped from this host"}
    run = str(b.get("run") or "").strip()
    if not run or "/" in run or "\\" in run or ".." in run:
        return {"error": "which run?"}
    path = STATUS_DIR / f"{run}.json"
    if not path.is_file():
        return {"error": f"no status file for {run}"}
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {"error": f"unreadable status file: {e}"}
    if not isinstance(rec, dict):
        return {"error": "unreadable status file: not a card"}
    if rec.get("finished"):
        return {"error": "that run has already finished"}
    if (b.get("attempt_id") or "") != (rec.get("attempt_id") if isinstance(rec.get("attempt_id"), str) else ""):   # "" for a card that names none, as _cards gives the page
        return {"error": "run attempt changed; refresh before stopping"}
    if not isinstance(rec.get("pid"), int):
        return {"error": "this run did not report a pid — it was started by an "
                         "older harness, so it has to be stopped where it runs"}
    target = _stop_target(rec)
    if not target:
        return {"error": "cannot confirm this run's host and process birth identity"}
    pid, birth = target
    proc = dict(rec, pid=pid, process_started=birth)
    # taskkill /T below takes the whole tree, so the server itself must never
    # pass: it would end every hosted agent with it
    if _in_server(pid):
        return {"error": "this run lives inside the Workbench server, so stopping "
                         "it here would stop the server; cancel it from its own pane"}
    line = _proc_line(pid)
    if not line:
        return {"error": f"pid {pid} is not running any more"}
    low = line.lower()
    if "python" not in low or str(core.WS).lower().replace("\\", "/") not in low.replace("\\", "/"):
        return {"error": f"pid {pid} does not look like a run of this workspace, "
                         f"refusing to kill it: {line[:120]}"}
    if _is_workbench_server(line):
        return {"error": f"pid {pid} is a Workbench server, refusing to kill it"}
    if progress.process_state(proc) != "alive":
        return {"error": "run process changed before stop"}
    import subprocess
    try:
        if os.name == "nt":
            result = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                    capture_output=True, text=True, timeout=20,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:                           # POSIX: the same tree kill, with psutil (nothing to spawn)
            from panes import _workers
            result = subprocess.CompletedProcess([], 0 if _workers.kill_tree(pid) else 1)
    except Exception as e:
        import errlog                   # handled, but still a failure for Ops > Errors
        errlog.record("/api/runs/stop", e)
        return {"error": f"could not stop it: {e}"}
    if result.returncode or progress.process_state(proc) not in ("exited", "reused"):
        return {"error": "stop was not confirmed; no cancellation recorded"}
    rec["finished"] = True
    rec["outcome"] = "cancelled"
    rec["reason"] = "stopped from the runs pane"
    rec["detail"] = "stopped from the runs pane"
    rec["updated"] = rec["stopped"] = time.time()
    try:
        progress._publish(rec)
    except Exception as e:
        import errlog
        errlog.record("/api/runs/stop", e)
        return {"error": f"process stopped, but cancellation could not be saved: {e}"}
    return {"ok": True, "run": run, "pid": pid}


def _remote_receipt(q):
    """Download cached metadata only; never resolve or open a remote artifact path."""
    host = q.get("host", [""])[0]
    key = q.get("receipt", [""])[0]
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        return {"error": "invalid receipt id"}
    try:
        path = remote_progress.cache_path(STATUS_DIR, host)
        state = json.loads(path.read_text(encoding="utf-8"))
        entry = state["cards"][key]
    except (ValueError, OSError, KeyError):
        return {"error": "remote receipt not found"}
    return {"host_id": host, "source": state["source"], **entry,
            "artifact_contents_copied": False}


ROUTES = {"/api/runs/state": _state,
          "/api/runs/glance": _glance,
          "/api/runs/remote-receipt": _remote_receipt,
          "/api/runs/stop": _stop,
          "/api/runs/list": _list,
          "/api/runs/verdict": _verdict,
          "/api/runs/hide": _hide}
