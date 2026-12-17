"""Hours — how much of each day went to study, rehearsal, projects and the rest.

The user asked (2026-09-05) for a per-day time tracker "counted by mainly agent
chat activity maybe clicks etc a bit too", shown beside the courses and in ops,
and then for the breakdowns: hours on record in total, per class, per course
(on the course's own row) and per project, "like the hours spent on steam
games" — targets to set and break. Nothing is typed in; everything is read
from what the machine already keeps:

  * every session transcript under ~/.claude/projects for this workspace (plus
    the hard links transcripts.py kept for purged ones): the timestamp of each
    human turn, and which skill the session loaded, so a turn is classed
      rehearse   the rehearse skill was loaded
      study      the teacher or course-author skill, or a Board-connected session
      projects   the session worked on a project or competition — the paths it
                 touched, not its working directory: the user runs most project
                 sessions from the repo root, so cwd alone filed the biggest
                 my-project session on record (5,753 turns, 4,346 mentions of
                 projects/my-project) under misc (user, 2026-09-05: "misc is
                 wrongly counted i know i spent much more time on my-project")
      misc       everything else (the workbench, the workspace itself)
  * the usage collector's own log (workbench/usage/<day>.jsonl): a flush with
    clicks or pointer heat is a minute the user was on a pane. Reader minutes
    are study; agent-pane minutes take the class of the chat block they touch;
    the rest is misc. They only fill minutes the chats do not already cover.
  * the local model server's request log (journalctl, unit fleet-local-model): benchmarks, replays and queue jobs on
    the local model leave no transcript here, so each minute gets one agent per request the server held at once,
    less the local panes already counted, in the Time view's "local" row (The owner, 2026-10-09).

A minute between two human turns of one session counts when the turns are
within GAP_MIN of each other, or within THINK_MIN when the silence ends in a
worked message (THINK_CHARS or longer) or the mouse moved during it: read from
three transcripts on 2026-09-05, a 5-17 min silence in a study session ends in
a worked answer nearly every time, a 6-11 min one in a project session in a
substantive question, and only past ~18 min does "hello" or a new topic follow.
The last turn of a block gets TAIL_MIN for reading the reply. Any minute the
mouse or keyboard was alive counts too, with MOUSE_TAIL_MIN after it. Away from
the PC is therefore never counted, which is the whole point: "when the mouse
isnt active i aint there" (user, 2026-09-05).

A course's hours are the minutes of the sessions registry/transcripts.jsonl
tags with that course, the teaching ones (authoring is the agent writing, and
is counted under study but not under the course). A project's hours are the
minutes of sessions run inside it.

Transcripts total half a gigabyte, so each file is scanned once and its turns
kept in workbench/.hours-cache.json (gitignored) with the byte offset reached;
an appended file is read from where the last scan stopped.

What the machine cannot see is logged by hand, once, in a sentence: an hour
with <contact> in the room on my-project, a paper read on the sofa. Those go to
registry/hours.jsonl (committed) and fill minutes nothing else claimed:

    python workbench/panes/hours.py log 60 projects --project myproject --note "data QC"
    python workbench/panes/hours.py log 45 study --course course-stats --end 14:30
    python workbench/panes/hours.py [--days 14]        # the same tables, in the terminal
"""
import bisect
import calendar
import io
import json
import re
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
import atomic                                                  # noqa: E402
import core                                                    # noqa: E402

GAP_MIN = 8           # two turns this close count end to end, whatever follows
THINK_MIN = 18        # up to here a silence counts in full IF it ends in a worked message (or the mouse moved)
THINK_CHARS = 120     # ...a worked message being at least this long
TAIL_MIN = 2          # reading the last reply of a block
MOUSE_TAIL_MIN = 2    # a minute with the mouse alive counts, and this many after it
CATS = ("study", "rehearse", "projects", "misc")
SKILL_CAT = {"rehearse": "rehearse", "teacher": "study", "course-author": "study"}
CACHE = core.WS / "workbench" / ".hours-cache.json"
USAGE = core.WS / "workbench" / "usage"
REG = core.WS / "registry" / "transcripts.jsonl"
MANUAL = core.WS / "registry" / "hours.jsonl"
BOOK = core.WS / "study" / "book"
VERSION = 7                   # v5: each session also keeps the minutes its agent was busy; v7: and whether it ran on the local model
# Agent time (The owner, 2026-10-04): "why optimise for my hours in the time of agents, what's important is that my agents
# are grinding and churning ... each agent active for 1 hour is +1 hour per each agent". A session's agent is busy
# from a prompt through every event that follows within AGENT_GAP_MIN of the previous one (a reply, a tool call, its
# result). A minute counts once per busy agent, or once if only the owner is there: two agents for an hour = 2 h.
AGENT_GAP_MIN = 10            # longer than a foreground tool call; past it the agent is waiting, not working
PROJECT_MIN_HITS = 20         # fewer path mentions than this is a passing grep, not the session's subject
UNIT_MIN_HITS = 5             # the same for a worker in its own worktree, which names its one project less often
OTHER = "other"               # the Time view's one row for work no project owns (its units listed inside it)
REPO_WORK = ("workbench", "workspace", "local")        # the repo's own work and the local model's agents, listed beside the projects
NOT_PROJECTS = ("workspace", "outside", "workbench")   # sessions of the repo itself: class misc
PROJECT_SHARE = 0.6           # ...and one project must own this much of them

_TS = re.compile(r'"timestamp":\s*"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)')
_PID = re.compile(r'"promptId":\s*"([^"]+)"')
_CWD = re.compile(r'"cwd":\s*"((?:[^"\\]|\\.)*)"')
_SKILL = re.compile(r"Base directory for this skill:[^\n]{0,200}?skills[\\/]+([a-z-]+)")
_LEN = re.compile(r'"(?:content|text)":\s*"((?:[^"\\]|\\.)*)"')      # the typed message, first string
_PROJ = re.compile(r"(?:projects|competitions|archive)[\\/]+([a-z0-9_-]+)")
# Local model agents ("i want local agents to be counted aswell including in benchmarks"). A local
# pane's chat is already a session here; benchmarks, replays, Telescope pilots and queue jobs run in sandboxes with a
# fake HOME and leave none. Every one of them talks to the local model server, and the server logs each request it
# finishes with its duration, so its log is the one source that sees them all, future runs included.
LOCAL = "local"                                       # their row in the Time view, and their sid
LOCAL_UNIT = "fleet-local-model"                      # the systemd user unit serving 127.0.0.1:8080
LOCAL_CACHE = core.WS / "workbench" / ".hours-local.json"
LOCAL_FRESH_S = 20
_REQ = re.compile(r"req#\d+ done \|.*?\| total ([\d.]+) ?(ms|s) \|"           # NInfer
                  r"|print_timing: id\s+\d+ \| task \d+ \|\s+total time =\s*([\d.]+) ms")   # llama-server (to 10-08)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _known_projects():
    """The project, competition and archived directories that actually exist.

    An archived project (archive/README.md) has left the picker but not the
    record: its old competitions/<name> paths still appear in the transcripts,
    so it keeps every hour and dollar it ever earned."""
    out = set()
    for d in ("projects", "competitions", "archive"):   # archived work keeps its hours
        try:
            out |= {x.name for x in (core.WS / d).iterdir() if x.is_dir()}
        except OSError:
            pass
    return out


def _epoch_min(y, mo, d, h, mi, s):
    """UTC fields (a transcript stamp) -> epoch minutes."""
    return calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(s))) // 60


def _tr():
    try:
        from panes import transcripts as tr
    except ImportError:
        import transcripts as tr
    return tr


# ── transcripts ─────────────────────────────────────────────────────────────

def _load_cache():
    try:
        d = json.loads(CACHE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and d.get("v") == VERSION and isinstance(d.get("files"), dict):
            d["files"] = {k: e for k, e in d["files"].items() if isinstance(e, dict)}      # a dropped one is scanned again
            return d
    except (OSError, ValueError): pass
    return {"v": VERSION, "files": {}}


def _save_cache(c):
    try: atomic.write_text(CACHE, json.dumps(c))     # a tmp per writer: the days and totals refreshes save at once, and one shared .tmp tore the file
    except OSError: pass


def _unjson(s):
    """The value of a captured JSON string, or its literal text when that is not
    valid JSON.

    Sessions written by the sdk-cli entrypoint store Windows paths unescaped —
    "cwd":"C:\\Users\\<user>\\..." with single backslashes, which is not JSON, so
    json.loads rejects \\U as an escape. Nine transcripts are like that. Parsing
    one used to raise straight out of the scan and leave every hours bar empty
    (2026-09-26): a malformed transcript must cost its own cwd, nothing more."""
    try:
        return json.loads('"' + s + '"')
    except ValueError:
        return s.replace("\\\\", "\\")


def _scan(path, ent):
    """Continue scanning one transcript from where the cache stopped."""
    st = path.stat()
    if ent.get("size") == st.st_size and ent.get("mtime") == st.st_mtime_ns:
        return ent, False
    if (not ent or st.st_size < ent.get("off", 0)
            or not all(k in ent for k in ("off", "cwd", "boards", "skill", "pid", "turns", "paths"))):
        ent = {"off": 0, "cwd": "", "boards": 0, "skill": "", "pid": "", "turns": [], "paths": {}}
    with io.open(path, "rb") as f:
        f.seek(ent["off"])
        for raw in f:
            if not raw.endswith(b"\n"):
                break                                   # a partial line: read it next time
            ent["off"] += len(raw)
            ln = raw.decode("utf-8", "ignore")
            if '"session_meta"' in ln[:160]:
                ent["native_codex"] = True
            if ent.get("native_codex"):
                try:
                    record = _tr().records.normalize(json.loads(ln))
                except ValueError:
                    continue
                if record is None:
                    # a tool call, its output, a token count: not a message, but the agent at work. Without these
                    # a Codex run's long tool stretches read as idle gaps (measured 2026-10-04: messages are 7% of
                    # a rollout's lines)
                    t = _TS.search(ln)
                    if t:
                        _busy(ent, _epoch_min(*t.groups()), False)
                    continue
                if record.get("board"):
                    ent["boards"] += 1
                if record.get("workbench_role") in SKILL_CAT:
                    ent["skill"] = record["workbench_role"]
                ln = json.dumps(record, ensure_ascii=False)
            if "projects" in ln or "competitions" in ln:
                # what this session actually worked on, whatever directory it ran in
                for m in _PROJ.finditer(ln):
                    ent["paths"][m.group(1)] = ent["paths"].get(m.group(1), 0) + 1
            if not ent.get("local") and '"model":"local-model"' in ln and '"type":"assistant"' in ln:
                ent["local"] = True                     # a local pane: the server's log sees it too
            if not ent["cwd"] and '"cwd"' in ln:
                m = _CWD.search(ln)
                if m:
                    ent["cwd"] = _unjson(m.group(1))
            if "Base directory for this skill:" in ln:
                m = _SKILL.search(ln)
                if m and m.group(1) in SKILL_CAT:
                    ent["skill"] = m.group(1)
                    pm = _PID.search(ln)               # the skill rides on the turn that invoked it
                    if ent["turns"] and pm and pm.group(1) == ent["pid"]:
                        ent["turns"][-1][1] = SKILL_CAT[ent["skill"]]
            t = _TS.search(ln)
            human = _prompt(ln, ent)
            if t:
                _busy(ent, _epoch_min(*t.groups()), human)
            if not human or not t:
                continue
            lm = _LEN.search(ln)
            ent["turns"].append([_epoch_min(*t.groups()), SKILL_CAT.get(ent["skill"]),
                                 len(lm.group(1)) if lm else 0])
    ent["size"], ent["mtime"] = st.st_size, st.st_mtime_ns
    return ent, True


def _prompt(ln, ent):
    """True if this transcript line is a prompt the owner typed (it moves ent's prompt id and counts Board blocks)."""
    if '"type":"user"' not in ln and '"type": "user"' not in ln:
        return False
    if '"isSidechain":true' in ln or '"isMeta":true' in ln:
        return False
    if '"content":"<task-notification>' in ln or '"content":"<local-command' in ln:
        return False                                    # the harness talking, not the user
    if '"[Board]' in ln:
        ent["boards"] += 1
    m = _PID.search(ln)
    pid = m.group(1) if m else ""
    if pid and pid == ent["pid"]:
        return False                                    # tool results and injected blocks of the same prompt
    if not pid and '"content":"' not in ln.replace(" ", ""):
        return False                                    # a tool-result entry without a prompt id
    ent["pid"] = pid
    return True


def _busy(ent, t, human):
    """Add an event at minute t to the session's busy intervals [start, end). A prompt only marks where the agent
    starts; any other event within AGENT_GAP_MIN of the one before makes the minutes between them busy."""
    last = ent.get("last")
    ent["last"] = t
    if human or last is None or not 0 <= t - last <= AGENT_GAP_MIN:
        return
    busy = ent.setdefault("busy", [])
    if busy and busy[-1][1] >= last:
        busy[-1][1] = max(busy[-1][1], t + 1)
    else:
        busy.append([last, t + 1])


def _inside(cwd):
    """cwd is in this workspace or one transcripts.ROOTS adds, not merely a sibling checkout of it."""
    try:
        p = Path(cwd).resolve()
    except (OSError, ValueError):
        return False
    for r in [core.WS.resolve(), *getattr(_tr(), "ROOTS", [])]:
        try:
            p.relative_to(r)
            return True
        except ValueError:
            continue
    return False


def _repo_name():
    """The main checkout's directory name ("fun"), also when this one is a git worktree with another name (the nightly
    suite's ~/scratch/suite-nightly): its .git file points into <main>/.git/worktrees/<name>."""
    try:
        g = core.WS / ".git"
        if g.is_file():
            line = g.read_text(encoding="utf-8").strip()
            if line.startswith("gitdir:"):
                d = Path(line[7:].strip())
                if d.parent.name == "worktrees" and d.parent.parent.name == ".git":
                    return d.parent.parent.parent.name
    except OSError:
        pass
    return core.WS.name


def _checkout(cwd):
    """cwd is inside a sibling checkout of this repo (fun-burn, fun-dispatch...), from this host or the one that
    wrote the transcript (a Windows path)."""
    name = _repo_name()
    return any(part.startswith(name + "-") for part in re.split(r"[\\/]+", cwd or ""))


def project_label(name):
    """A working-directory name as the project it belongs to: a real project, else workbench or workspace.
    For spend whose session the Time tab does not know (a probe, a seat, a maintenance run)."""
    at, known = _known_memo
    if known is None or time.time() - at > 30:
        known = _known_projects()
        _known_memo[:] = [time.time(), known]
    if name in known or name == "workbench":
        return name
    lead = (name or "").split("-")[0]
    return lead if lead in known else "workspace"


_known_memo = [0.0, None]


def _registry():
    rows = {}
    try: lines = REG.read_text(encoding="utf-8").splitlines()
    except OSError: return rows
    for ln in lines:
        try: r = json.loads(ln); rows[r["sid"]] = r
        except (ValueError, KeyError, TypeError): continue     # [1], 1, null: valid JSON, not a row
    return rows


def _files():
    """sid -> path, for every live transcript and every kept link of a purged one."""
    out = {}
    for p in _tr().sources():
        out[_tr().records.session_id(p)] = p
    for sid, r in _registry().items():
        if sid not in out and r.get("path"):
            p = core.WS / r["path"]
            if p.is_file():
                out[sid] = p
    return out


# Courses, Recap and the header all call sessions(), which stats every transcript
# (~1-2 s). One answer is shared for SESSIONS_FRESH_S; callers only read it.
SESSIONS_FRESH_S = 20
_sessions_memo = [0.0, None]


def sessions():
    """Every session on this machine: {sid, project, course, turns: [(epoch_min, cat)]}."""
    at, val = _sessions_memo
    if val is not None and time.time() - at < SESSIONS_FRESH_S:
        return val
    val = _sessions()
    _sessions_memo[:] = [time.time(), val]
    return val


def _sessions():
    cache = _load_cache()
    files = _files()
    reg = _registry()
    known = _known_projects()
    dirty = False
    out = []
    for sid, p in files.items():
        key = str(p)
        try:
            ent, changed = _scan(p, cache["files"].get(key) or {})
        except OSError:
            continue                # purged between the listing and the scan: it costs its own row, not every bar
        cache["files"][key] = ent
        dirty |= changed
        r = reg.get(sid) or {}
        proj = r.get("project") or (_tr()._project_of(ent["cwd"]) if ent["cwd"] else "workspace")
        if not r.get("project") and ent["cwd"] and not _inside(ent["cwd"]):
            proj = "outside"        # a sibling checkout's worktree (fun-burn/wt/phone-voice) is not a project here
        unit = proj
        # The registry names a session's project by its working directory, so a delegated worker or burn unit run in
        # its own worktree (fun-burn/c2/wt/audit-1, fun-burn/mine/mine-12) arrived as a project called "audit-1"
        # ("we have too many projects at like 10 min thats not a project"). Only a directory that
        # exists under projects/, competitions/ or archive/ is a project; the rest is attributed by what it touched.
        named = proj in known or proj in NOT_PROJECTS
        if r.get("kind") == "study" or ent["boards"] >= 5:
            default = "study"
        else:
            default = "misc" if proj in NOT_PROJECTS else "projects"
            # A session run from the repo root is still project work if that is
            # what it touched. Only when one real project clearly owns the
            # paths — a passing grep must not move a whole session. A worker
            # in its own worktree is judged by a lower bar: it works on one
            # thing, and a short unit may only name it a few times.
            hits = {k: v for k, v in (ent.get("paths") or {}).items() if k in known}
            if hits:
                top, n = max(hits.items(), key=lambda kv: kv[1])
                if n >= (PROJECT_MIN_HITS if named else UNIT_MIN_HITS) and n >= PROJECT_SHARE * sum(hits.values()):
                    proj, default = top, "projects"
            if not named and proj == unit:
                # The unit's name may start with its project (telescope-dev). Otherwise a worktree of this repo
                # (fun-burn/..., fun-dispatch) is the workbench's own work, and the rest has no project and shares
                # one row.
                lead = unit.split("-")[0]
                if lead in known:
                    proj, default = lead, "projects"
                elif r.get("topic") == "workbench" or _checkout(r.get("cwd") or ent["cwd"]):
                    proj, default = "workbench", "misc"
                else:
                    proj = OTHER
        out.append({"sid": sid, "project": proj, "unit": unit, "cat": default,
                    "course": r.get("course") or "" if r.get("role") != "author" else "",
                    "turns": sorted((m, c or default, ln) for m, c, ln in ent["turns"]),
                    "busy": ent.get("busy") or [],
                    "local": bool(ent.get("local")) or p.parent.name == "local"})
    for key in list(cache["files"]):
        if not Path(key).exists():
            cache["files"].pop(key)
            dirty = True
    if dirty:
        _save_cache(cache)
    return out


# ── logged by hand ──────────────────────────────────────────────────────────

def manual():
    """[{id, start, end (epoch min), cat, project, course, note}] from registry/hours.jsonl."""
    out = []
    try: lines = MANUAL.read_text(encoding="utf-8").splitlines()
    except OSError: return out
    for ln in lines:
        try:
            r = json.loads(ln)
            if (isinstance(r, dict) and r.get("cat") in CATS
                    and all(isinstance(r.get(k), (int, float)) and not isinstance(r.get(k), bool) for k in ("start", "end"))
                    and r["end"] > r["start"]):
                r["start"], r["end"], r["id"] = int(r["start"]), int(r["end"]), str(r.get("id") or f"m{int(r['start'])}")
                out.append(r)
        except (ValueError, OverflowError): continue                    # NaN, Infinity
    return out


def session_labels():
    """{sid: (label, cat)} — what a session was FOR, in the words the Time tab uses.

    The Usage tab used to bucket spend by the working directory, which put 134
    of 179 transcripts in one pile called "fun" (user, 2026-09-05: "you need to
    break down the per project better now that we have study, rehearsal etc").
    A session is labelled by its class instead: its course when it has one, the
    project it ran in, else the class itself.
    """
    out = {}
    for s in sessions():
        # the class the session mostly WAS: a rehearsal is a Board session whose
        # turns carry the rehearse skill, so the session default alone would file
        # every one of them under study
        cats = {}
        for _m, c, _l in s["turns"]:
            cats[c] = cats.get(c, 0) + 1
        cat = max(cats, key=cats.get) if cats else (s.get("cat") or "misc")
        if cat == "rehearse":
            label = "rehearsal"
        elif cat == "study":
            label = s["course"] or "study"
        elif cat == "projects":
            label = s["project"] or "projects"
        else:
            label = s["project"] if s["project"] not in ("", "outside") else "misc"
        out[s["sid"]] = (label, cat)
    return out


# ── the usage collector's log: minutes on a pane ────────────────────────────

_USAGE_MEMO, _USAGE_LOCK = {}, threading.Lock()


def pane_minutes():
    """{epoch_min: pane} for every minute a flush carried clicks or pointer heat."""
    out, seen = {}, set()
    if not USAGE.is_dir():
        return out
    for f in sorted(USAGE.glob("????-??-??.jsonl")):
        seen.add(f.name)
        try:
            st = f.stat(); sig = (st.st_size, st.st_mtime_ns)
            with _USAGE_LOCK: hit = _USAGE_MEMO.get(f.name)
            if not hit or hit[0] != sig:
                rows = {}
                with io.open(f, encoding="utf-8", errors="ignore") as fh:
                    for ln in fh:
                        try: r = json.loads(ln)
                        except ValueError: continue
                        if not isinstance(r, dict) or not (r.get("ctl") or r.get("heat")): continue
                        heat = [h for h in r["heat"] if isinstance(h, dict)] if isinstance(r.get("heat"), list) else []
                        ctl = [c for c in r["ctl"] if isinstance(c, dict)] if isinstance(r.get("ctl"), list) else []
                        pane = (max(heat, key=lambda h: len(h.get("cells") or []) if isinstance(h.get("cells"), list) else 0).get("pane", "")
                                if heat else ctl[0].get("pane", "") if ctl else "")
                        ms = r.get("recv_ms", 0)
                        if isinstance(ms, (int, float)) and not isinstance(ms, bool):
                            rows[int(ms // 60000)] = pane
                hit = (sig, rows)
                with _USAGE_LOCK: _USAGE_MEMO[f.name] = hit
            out.update(hit[1])
        except OSError: continue
    with _USAGE_LOCK:
        for k in [k for k in _USAGE_MEMO if k not in seen]: _USAGE_MEMO.pop(k, None)
    return out


# ── the timeline: every counted minute, with its class and its session ──────

def timeline(lo=0, hi=None, sess=None):
    """{epoch_min: (cat, sid)} over [lo, hi). `sess` is sessions() if the
    caller already has it.

    Chat blocks first: two turns within GAP_MIN count end to end, the last turn
    of a block gets TAIL_MIN. Then the mouse: every minute the collector saw a
    click, a key or the pointer move counts, plus MOUSE_TAIL_MIN after it, in
    the class of the nearest chat block (within GAP_MIN), else reader = study,
    anything else = misc. "when the mouse isnt active i aint there" (user,
    2026-09-05): a 9-minute phone call with three glances at the chat counts
    the glances and their tails, not the call.
    """
    # never past this minute: a block's reading tail would otherwise spill into
    # the future and the day table would read a minute or two above the truth
    hi = min(hi if hi is not None else 1 << 62, int(time.time() // 60) + 1)
    pm = pane_minutes()
    mins, since = {}, {}
    for s in (sessions() if sess is None else sess):
        tt = s["turns"]
        for i, (t, cat, _) in enumerate(tt):
            nxt, nlen = (tt[i + 1][0], tt[i + 1][2]) if i + 1 < len(tt) else (None, 0)
            gap = nxt - t if nxt is not None else None
            if gap is not None and (gap <= GAP_MIN or (gap <= THINK_MIN and (
                    nlen >= THINK_CHARS or any(k in pm for k in range(t + 1, nxt))))):
                end = nxt                                   # a thinking silence, judged by how it ended
            else:
                end = t + TAIL_MIN
            for m in range(max(t, lo), min(end, hi)):
                # Two chats can be open at once — a rehearsal here, my-project in
                # the next window — and a minute belongs to ONE of them. Give it
                # to whichever the user typed in most recently; before this it
                # went to whichever session the loop happened to reach last,
                # which is dict order, not attention (found 2026-09-05, live:
                # 45 of the last 60 minutes had been handed to the other window).
                d = m - t
                if d < since.get(m, 1 << 30):
                    since[m], mins[m] = d, (cat, s["sid"])
    chat = dict(mins)
    for m0, pane in sorted(pm.items()):
        pane = str(pane or "").split("/")[0]          # "board/book" -> "board"
        for m in range(m0, m0 + MOUSE_TAIL_MIN + 1):
            if m < lo or m >= hi or m in mins:
                continue
            near = [chat[k] for d in range(GAP_MIN + 1) for k in (m - d, m + d) if k in chat]
            if near:
                mins[m] = near[0]
            elif pane == "reader":
                mins[m] = ("study", "")
            else:
                mins[m] = ("misc", "")
    for r in manual():
        for m in range(max(r["start"], lo), min(r["end"], hi)):
            if m not in mins:
                mins[m] = (r["cat"], "manual:" + r["id"])
    return mins


def credits(lo=0, hi=None, sess=None):
    """{epoch_min: [(cat, sid), ...]} over [lo, hi): one entry per agent busy in that minute, in the class of the
    session's latest prompt, or timeline()'s single entry when only the owner was there. A minute's length is its credit."""
    hi = min(hi if hi is not None else 1 << 62, int(time.time() // 60) + 1)
    sess = sessions() if sess is None else sess
    out = {}
    for s in sess:
        starts = [m for m, _, _ in s["turns"]]
        for a, b in s.get("busy") or []:
            i = bisect.bisect_right(starts, a) - 1
            cat = s["turns"][i][1] if i >= 0 else s["cat"]
            for m in range(max(a, lo), min(b, hi)):
                out.setdefault(m, []).append((cat, s["sid"]))
    # Local model agents the sessions above do not hold: the server's agents in a minute, less the local panes
    # already counted in it.
    seen = {}
    for s in sess:
        if s.get("local"):
            for a, b in s.get("busy") or []:
                for m in range(max(a, lo), min(b, hi)):
                    seen[m] = seen.get(m, 0) + 1
    for m, n in local_agents().items():
        if lo <= m < hi and n > seen.get(m, 0):
            out.setdefault(m, []).extend([("misc", LOCAL)] * (n - seen.get(m, 0)))
    for m, v in timeline(lo, hi, sess).items():
        if m not in out:
            out[m] = [v]
    return out


_local_memo = [0.0, None]


def local_requests():
    """[[start_s, end_s], ...] for every request the local model server finished, read from its journal once and
    kept in LOCAL_CACHE (gitignored) with the journal cursor reached, so a rotated journal loses nothing counted."""
    try:
        c = json.loads(LOCAL_CACHE.read_text(encoding="utf-8"))
        if not (isinstance(c, dict) and isinstance(c.get("reqs"), list) and "cursor" in c):
            raise ValueError("not the cache")
    except (OSError, ValueError):
        c = {"cursor": "", "reqs": []}
    cmd = ["journalctl", "--user", "-u", LOCAL_UNIT, "-o", "short-unix", "--no-pager", "--show-cursor", "-q"]
    if c["cursor"]:
        cmd += ["--after-cursor", c["cursor"]]
    try:
        txt = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60,
                             creationflags=NO_WINDOW).stdout
    except Exception:                                 # no journalctl (Windows), it hung, or a sandbox refused it:
        return c["reqs"]                              # what is kept still counts; the header must never fail on this
    new = _parse_requests(txt)
    cur = re.search(r"^-- cursor: (\S+)", txt, re.M)
    if cur:
        c["cursor"] = cur.group(1)
        c["reqs"] += new
        try:
            atomic.write_text(LOCAL_CACHE, json.dumps(c))
        except OSError:
            pass
    return c["reqs"]


def _parse_requests(txt):
    """journalctl -o short-unix lines -> [[start_s, end_s]]: a request ends when its line is logged."""
    out = []
    for ln in txt.splitlines():
        m = _REQ.search(ln)
        if not m:
            continue
        try:
            end = float(ln.split(" ", 1)[0])
            dur = float(m.group(1)) * (1 if m.group(2) == "s" else 0.001) if m.group(1) else float(m.group(3)) / 1000
        except ValueError:
            continue
        out.append([round(end - dur, 1), round(end, 1)])
    return out


def local_agents(reqs=None):
    """{epoch_min: agents}: in each minute the most requests the local model server held at once, one per agent (an
    agent's requests follow each other, so only parallel agents overlap). Its tool calls between requests are agent
    work too: a lull of up to AGENT_GAP_MIN minutes between two busy minutes keeps the smaller of their counts, as a
    session's busy time does."""
    if reqs is None:
        at, val = _local_memo
        if val is not None and time.time() - at < LOCAL_FRESH_S:
            return val
    ev = []
    for a, b in (local_requests() if reqs is None else reqs):
        if b > a:
            ev += [(a, 1), (b, -1)]
    ev.sort()
    mx, n = {}, 0
    for i, (t, d) in enumerate(ev):
        n += d
        if n > 0 and i + 1 < len(ev):
            for m in range(int(t // 60), int((ev[i + 1][0] - 1e-6) // 60) + 1):
                if n > mx.get(m, 0):
                    mx[m] = n
    keys = sorted(mx)
    for a, b in zip(keys, keys[1:]):
        if 1 < b - a <= AGENT_GAP_MIN:
            for m in range(a + 1, b):
                mx[m] = min(mx[a], mx[b])
    if reqs is None:
        _local_memo[:] = [time.time(), mx]
    return mx


def _local_day_start(d):
    return int(datetime(d.year, d.month, d.day).timestamp() // 60)


def _course_titles():
    out = {}
    try:
        from panes import book as booklib
    except ImportError:
        import book as booklib
    for f in BOOK.glob("course-*.md"):
        try:
            meta, body = booklib._split(f.read_bytes().decode("utf-8", "replace"))
        except Exception:
            continue
        if meta.get("kind") == "course":
            h = booklib.H1.search(body)
            out[f.stem] = h.group(1) if h else f.stem
    return out


def totals(today=None):
    """Hours on record: all time / last 7 days / today per class, per course, per project."""
    today = today or date.today()
    listed = sessions()                 # one scan: it is most of this call's cost
    mins = credits(sess=listed)
    sess = {s["sid"]: s for s in listed}
    for r in manual():
        sess["manual:" + r["id"]] = {"project": r.get("project") or "", "course": r.get("course") or ""}
    sess[LOCAL] = {"project": LOCAL, "course": ""}
    t0 = _local_day_start(today)
    # "this week" is the week to date, Monday first — the same week the Time
    # tab's week bars use.
    w0 = _local_day_start(today - timedelta(days=today.weekday()))
    span = {"all": {c: 0 for c in CATS}, "week": {c: 0 for c in CATS}, "today": {c: 0 for c in CATS}}
    local = {"all": 0, "week": 0, "today": 0}   # of span: the local model's agents the server log adds
    by_course, by_project, by_day = {}, {}, {}
    by_unit = {}                            # OTHER's members: the worker or unit names that no project owns
    by_week = {}                            # Monday's local day start -> minutes credited that week
    for m, here in mins.items():
        dt = datetime.fromtimestamp(m * 60)
        n = len(here)
        wk = _local_day_start(dt.date() - timedelta(days=dt.weekday()))
        by_week[wk] = by_week.get(wk, 0) + n
        day = (m - t0) // 1440                                    # local day, 0 = today
        by_day[day] = by_day.get(day, 0) + n
        for cat, sid in here:
            span["all"][cat] += 1
            if m >= w0:
                span["week"][cat] += 1
            if m >= t0:
                span["today"][cat] += 1
            if sid == LOCAL:
                local["all"] += 1
                local["week"] += m >= w0
                local["today"] += m >= t0
            s = sess.get(sid)
            if s and s["course"]:
                by_course[s["course"]] = by_course.get(s["course"], 0) + 1
            if s and s["project"] and (cat == "projects" or s["project"] in REPO_WORK and cat == "misc"):
                by_project[s["project"]] = by_project.get(s["project"], 0) + 1
                if s["project"] == OTHER:
                    by_unit[s.get("unit") or "?"] = by_unit.get(s.get("unit") or "?", 0) + 1
    titles = _course_titles()
    first = min(mins) if mins else None

    return {"today": today.isoformat(),
            "weeks": [{"start": datetime.fromtimestamp(k * 60).date().isoformat(), "minutes": v}
                      for k, v in sorted(by_week.items())[-8:]],
            "week_start": (today - timedelta(days=today.weekday())).isoformat(),
            "since": datetime.fromtimestamp(first * 60).date().isoformat() if first else "",
            "days_active": len(by_day),
            "best_day": max(by_day.values()) if by_day else 0,
            "span": {k: {**v, "total": sum(v.values())} for k, v in span.items()},
            "local": local,
            "courses": [{"slug": k, "title": titles[k], "minutes": v}          # a course page, not a stray tag
                        for k, v in sorted(by_course.items(), key=lambda kv: -kv[1]) if k in titles],
            "projects": [{"project": k, "minutes": v}
                         for k, v in sorted(by_project.items(), key=lambda kv: -kv[1]) if k != OTHER]
                        + ([{"project": OTHER, "minutes": by_project[OTHER], "other": True,
                             "units": [{"name": k, "minutes": v}
                                       for k, v in sorted(by_unit.items(), key=lambda kv: -kv[1])]}]
                           if OTHER in by_project else [])}


def course_minutes():
    """{course slug: minutes}, for the course row."""
    return {c["slug"]: c["minutes"] for c in _answer("totals", totals)["courses"]}


# Answer at once, refresh behind (the header bars "took like fucking ages" after a restart).
# A full answer costs ~1 s warm and minutes on a cold cache, and the header polls it every minute, so the last
# answer is served immediately and recomputed on a background thread once it is SWR_FRESH_S old. It is also kept
# on disk, so a server restart starts from the previous answer instead of a blank header.
SWR_FRESH_S = 60
SWR_FILE = core.WS / "workbench" / ".hours-answers.json"
_swr, _swr_busy, _swr_lock = {}, set(), threading.Lock()


def _swr_load():
    try:
        d = json.loads(SWR_FILE.read_text(encoding="utf-8"))
        if d.get("v") == VERSION:
            for k, v in (d.get("answers") or {}).items():
                if isinstance(v, dict): _swr.setdefault(k, (0.0, v))     # age 0: stale at once, refreshed on first ask
    except (OSError, ValueError, AttributeError): pass


def _swr_save():
    try:
        with _swr_lock: body = json.dumps({"v": VERSION, "answers": {k: v for k, (_, v) in _swr.items()}})
        atomic.write_text(SWR_FILE, body)
    except OSError: pass


def _swr_fill(key, fn):
    try:
        val = fn()
        with _swr_lock:
            _swr[key] = (time.time(), val)
        _swr_save()
    finally:
        with _swr_lock:
            _swr_busy.discard(key)


def _answer(key, fn):
    """fn()'s last value at once (recomputed behind when stale); computed inline only the very first time."""
    today = date.today().isoformat()
    with _swr_lock:
        if not _swr:
            _swr_load()
        at, val = _swr.get(key, (0.0, None))
        if val is not None and (val.get("today") if isinstance(val, dict) else today) != today:
            val = None                                           # yesterday's "today" is wrong, not just old
        if val is not None and time.time() - at > SWR_FRESH_S and key not in _swr_busy:
            _swr_busy.add(key)
            try: threading.Thread(target=_swr_fill, args=(key, fn), daemon=True, name="hours-" + key).start()
            except BaseException: _swr_busy.discard(key); raise
    if val is not None:
        return val
    val = fn()
    with _swr_lock:
        _swr[key] = (time.time(), val)
    _swr_save()
    return val
