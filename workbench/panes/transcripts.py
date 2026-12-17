# -*- coding: utf-8 -*-
"""transcripts - every session transcript sorted into the category it belongs to.

Claude Code files a transcript under a slug of its working directory and a random
session id, so finding "the session that taught unit 1" was a heuristic hunt. This
keeps one index and one tree instead (user ask, 2026-09-03: "project transcripts and
study transcripts, sorted by course and unit"):

    transcripts/study/<course>/unit-NN-<slug>/<date>-<sid8>.jsonl  + .md
    transcripts/study/<course>/author/<date>-<sid8>.jsonl          + .md
    transcripts/study/untagged/<date>-<sid8>.jsonl                 + .md
    transcripts/projects/<project>/<date>-<sid8>.jsonl             + .md

The .jsonl is a hard link to Claude's own file (same bytes, survives Claude's
retention purge, sees appends), gitignored because a session is megabytes. The .md
is the readable dialogue-only render (tools/archive_conversations.py), committed.
The index is registry/transcripts.jsonl, one row per session; tags set by hand
survive every sync, everything else is re-derived.

Gemini Workbench logs and local history snapshots are normalized into retained
JSONL exports (not hard links). Their IDs are google-<sid> / local-<sid>; tools
stay structured in JSONL, while Markdown and full-text search contain dialogue.
Old pane sidecars without cwd are filed under outside until explicitly tagged.

    python workbench/panes/transcripts.py sync                     # sort everything (autosync runs this)
    python workbench/panes/transcripts.py tag --course course-stats --unit 2 --slug named-distributions
        # tags THIS session (CLAUDE_CODE_SESSION_ID); --sid <prefix> for another; --role author
    python workbench/panes/transcripts.py find --course course-stats --unit 1   # newest first
    python workbench/panes/transcripts.py list [--study] [--project my-project]
    python workbench/panes/transcripts.py find --query "retrieval of past conversations"
    python workbench/panes/transcripts.py find --query "words" --read-only --json   # writes nothing
    python workbench/panes/transcripts.py index                    # warm one bounded search-index batch
    python workbench/panes/transcripts.py index --all              # until nothing is pending (autosync runs this)
    python workbench/panes/transcripts.py pane <wb-key | name>     # ANOTHER PANE's last messages + its files, <1 s,
                                                                   # any provider (pane_transcript.py); --path, -n 30
    python workbench/panes/transcripts.py panes                    # recent panes: key, provider, name

Script sessions whose every user turn is a canned prompt or a machine ping (eval graders: "Grade a
candidate answer"; "# Task:" reviewer briefs; wake pings) get `headless` (the kind: grader, task, wake)
in their index row; find/list skip them unless --include-headless. A resumed Claude
session repeats its history under the same uuids; tools/session_records.py reads each uuid once.

find/list --query also search exported dialogue, returning dated passages with
speaker and exact file/turn citations. Text is a literal, case-insensitive
substring (punctuation included). --json preserves the structured evidence.
Each use indexes up to 256 changed exports / 32 MiB and reads the rest of the
changed exports directly (one more such batch); --read-only (or env
WB_TRANSCRIPTS_READONLY=1) only reads. Raw Claude sessions and Codex rollouts
newer than their export are streamed too (source "raw"), so today's messages
are found before the nightly sync archives them. The JSON "search" object
reports coverage: indexed, pending, unsearched, raw_sessions_scanned,
newest_covered. SQLite FTS5 trigram is used when available.

A study session is one whose agent took the teacher or course-author skill, or whose
user turns carry the Board block; its course and unit are read from the tag call or,
failing that, from what the session mentions most.
"""
import argparse
import json
import os
import re
import shutil
import sys
import time
import warnings
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
import atomic                                                  # noqa: E402
import core                                                    # noqa: E402
from panes import providers                                    # noqa: E402

sys.path.insert(0, str(_HERE.parents[1] / "tools"))
import archive_conversations as archive                        # noqa: E402  the md renderer
import session_records as records
import injected_text as IT                                    # noqa: E402  one reader of the owner's words for all

PROJECTS = Path.home() / ".claude" / "projects"
TREE = core.WS / "transcripts"
INDEX = core.WS / "registry" / "transcripts.jsonl"
# A session that touched ~/private (Gmail export, flight claims, a saved password; "make sure we aren't leaking
# any of my personal info in the GitHub syncs") stays on this machine: render, raw link and index row go to gitignored
# places, so autosync never pushes them, the miners that walk transcripts/ never see them and no excerpt goes to Gemini.
# Sticky: once private, always private. `tag <sid> --private` marks one by hand.
PRIVATE_MARK = re.compile(r"(?:~|\$HOME|/home/[^/\s\"\\]+)/private/")
_SLUG = re.sub(r"[^A-Za-z0-9]", "-", str(core.WS)).lower()


_CLEAN_RE = tuple(re.compile(p, f) for p, f in (
    (r"<(?:CONTEXT_SUMMARY|system-reminder|environment_context|user_instructions|recommended_plugins)>.*?</(?:CONTEXT_SUMMARY|system-reminder|environment_context|user_instructions|recommended_plugins)>", re.S),
    (r"\[Workbench session\][^\n]+\n*", 0), (r"--- the table, since you last spoke[^\n]*---\n*", 0),
    (r"\[Board\][^\n]*\n*", 0), (r"<command-name>[^\n]*</command-name>", 0),
))


def clean_prompt_text(text):
    if not text: return ""
    for rx in _CLEAN_RE: text = rx.sub("", text)
    return text.strip()


# Headless sessions: a script's one-shot call to a model, or a worker/pane that only ever heard machine pings, not a
# conversation with the owner. Every user turn of the session opens with one of these, so miners and recall can skip it
# (2026-10-19: 846 "Grade a candidate answer" files filled whole mining shards, with zero the owner turns; the same day
# `# Task:` reviewer briefs and wake pings were added). A session is headless when EVERY turn matches some opener;
# its kind is the first turn's. One turn of the owner's own words keeps the session out. A wake ping is a harness or agent
# timer line: idle wake-ups, cburn/burn supervisor wakes, run completions and attention notices, watchers, GPU
# watchdog, task notifications. "[Loop]" and "[Kept conclusions]" are not on the list: they carry the owner's own words.
_WAKE = (r"\[(?:Idle wake-up\b|cburn wake\b|Burn supervisor wake\]|Overnight heartbeat\]|Run completion\]|"
         r"Run attention\]|Experiment verdict\]|gpu watchdog\]|adsb check\]|watch\]|Telescope\]|\d+-min [^\]]*check)"
         r"|<task-notification>")
HEADLESS_OPENERS = (("grader", re.compile(r"^\s*Grade a candidate answer against a reference\b")),
                    ("task", re.compile(r"^\s*# Task:")),
                    ("wake", re.compile(r"^\s*(?:" + _WAKE + ")")))


def headless_kind(user_texts):
    """"grader", "task" or "wake" when every user turn is a script prompt or a machine ping, else "" (a session with
    no turns is not one)."""
    cleaned = [IT.strip_injected(clean_prompt_text(t)) for t in user_texts]
    cleaned = [t for t in cleaned if t.strip()]
    if not cleaned:
        return ""
    kinds = [next((name for name, rx in HEADLESS_OPENERS if rx.match(t)), "") for t in cleaned]
    return kinds[0] if all(kinds) else ""


def _raw_headless(path):
    """headless_kind of a raw session the index has not seen, read only up to its first turn that is not a script
    prompt or machine ping (the first turn, when the owner is in it)."""
    texts = []
    try:
        for record in records.records(path):
            msg = record.get("message") or {}
            if record.get("type") != "user" or msg.get("role") != "user":
                continue
            content = msg.get("content")
            blocks = ([content] if isinstance(content, str) else
                      [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                      if isinstance(content, list) else [])
            for t in blocks:
                if IT.strip_injected(clean_prompt_text(t)).strip() and not headless_kind([t]):
                    return ""
                texts.append(t)
    except (OSError, ValueError):
        return ""
    return headless_kind(texts)


def derive_metadata(user_texts, kind="project", course="", unit=0, project="workspace"):
    cleaned_turns = [cl for raw in user_texts if (cl := clean_prompt_text(raw))]
    if not cleaned_turns:
        return {"title": "(empty session)", "topic": "empty", "topics": ["empty"]}
    for t in cleaned_turns:
        if m := re.search(r"\[Reading Bridge\]\s*The user is reading\s+([^\n.]+)", t):
            return {"title": f"Reading {m.group(1).strip().replace('-', ' ').title()}", "topic": "study", "topics": ["study", "reading"]}
    for t in cleaned_turns:
        if m := re.search(r"THE QUESTION ON THE TABLE:\s*([^\n]+)", t):
            q = m.group(1).strip()
            return {"title": q[:72] + "..." if len(q) > 75 else q, "topic": "discuss", "topics": ["discuss"]}
        for needle, title, topics in (
            ("Good morning everyone, call me the owner", "Company morning meeting", ["discuss", "meeting"]),
            ("Say your name and one word: ready", "Table check: ready", ["discuss"]),
            ("Introduce yourself in one sentence", "Table check: introductions", ["discuss"]),
        ):
            if needle in t: return {"title": title, "topic": "discuss", "topics": topics}
    for t in cleaned_turns:
        if m := re.search(r"You are teaching\s+([^\n,]+)", t):
            return {"title": f"Teaching {m.group(1).strip()}", "topic": "study", "topics": ["study", "teacher"]}
    for t in cleaned_turns:
        if "playbook-sync maintainer" in t or "Playbook/knowledge-tracker maintenance" in t:
            return {"title": "Playbook maintenance", "topic": "maintenance", "topics": ["maintenance", "playbook"]}
    for t in cleaned_turns:
        if re.match(r"^(?:reply with(?: (?:the single word|exactly))?:?\s*ok(?:\.?\s*no tools)?|say ok|ok)\.?$", t.strip(), re.I):
            return {"title": "Connectivity check (ok)", "topic": "probe", "topics": ["probe", "test"]}
    first_line = re.sub(r"\s+", " ", cleaned_turns[0].splitlines()[0].strip().lstrip("#*- ").strip())
    if len(first_line) > 75: first_line = first_line[:72] + "..."
    low = first_line.lower()
    if any(w in low for w in ("cuml", "vae", "dae", "autoencoder", "kaggle", "distribution", "probability", "loss", "gradient", "model", "dataset", "book says")):
        topic = "ml"
    elif any(w in low for w in ("workbench", "pane", "composer", "discuss", "board", "rehearse", "server", "port", "handover", "todo")):
        topic = "workbench"
    elif "handoff" in low: topic = "handoff"
    elif kind == "study": topic = "study"
    elif project and project != "workspace": topic = project
    else: topic = "workspace"
    return {"title": first_line or "(unnamed session)", "topic": topic, "topics": [topic]}


def _names_private(record):
    """Did an agent or the owner name that path in this record? A path in a tool's output, an injected attachment or a logged API
    request does not count: long sessions carry those as context, and 3 of 4 marked that way never used the files (01-11),
    which cost 221 of the owner's corrections from the feedback corpus. Another provider's record shape: any mention counts."""
    if not providers.get_adapter(record.get("provider", "anthropic")).caps.supports_strict_private_scan and PRIVATE_MARK.search(json.dumps(record, ensure_ascii=False)):
        return True
    if record.get("type") not in ("user", "assistant"):
        return False
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(PRIVATE_MARK.search(content))
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        said = b.get("text") if b.get("type") == "text" else b.get("input") if b.get("type") == "tool_use" else None
        if said and PRIVATE_MARK.search(said if isinstance(said, str) else json.dumps(said, ensure_ascii=False)):
            return True
    return False


def _private_index():
    return INDEX.with_name("transcripts-private.jsonl")     # gitignored; beside INDEX so a test's patched INDEX moves it too


def _private_tree():
    return TREE.parent / ".workbench" / "transcripts-private"


def _rows():
    out = {}
    for f in (INDEX, _private_index()):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for ln in text.splitlines():
            if ln.strip():
                try:
                    r = json.loads(ln)
                    if isinstance(r, dict) and isinstance(r.get("sid"), str) and r["sid"]:
                        out[r["sid"]] = r
                except ValueError:
                    continue
    return out


def _write(rows):
    INDEX.parent.mkdir(exist_ok=True)
    order = sorted(rows.values(), key=lambda r: (r.get("date", ""), r["sid"]))
    # atomic: a write cut short (disk full, a kill) left a truncated index, and the next sync wrote the loss back
    atomic.write_text(INDEX, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in order if not r.get("private")))
    private = [r for r in order if r.get("private")]
    if private or _private_index().exists():
        atomic.write_text(_private_index(), "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in private))


_IN_WS = {}                 # rollout path -> its session_meta cwd is inside the workspace
ROOTS = []                  # more workspaces whose sessions count here (the burn twin adds the real one)


_WIN_WS = re.compile(r"^[A-Za-z]:[\\/]+Users[\\/]+[^\\/]+[\\/]+Desktop[\\/]+fun(?=[\\/]|-|$)", re.I)


_DRIVE = re.compile(r"^([A-Za-z]):[\\/]+")


def _local(cwd):
    r"""A cwd recorded on the Windows laptop, spelled as this host spells it. Transcripts and Codex rollouts carry the
    path of the machine that wrote them; on Linux C:\Users\x\Desktop\fun\projects\airline is /home/<user>/fun/projects/airline
    (a sibling like ...\fun-burn follows the same prefix). Windows hosts return the path untouched."""
    if os.name == "nt" or not cwd:
        return cwd
    m = _WIN_WS.match(cwd)
    if m:
        return str(core.WS) + cwd[m.end():].replace("\\", "/")
    d = _DRIVE.match(cwd)
    # any other Windows path: an absolute path that is nowhere under the workspace (a relative one would resolve into it)
    return "/windows-host/" + d.group(1) + "/" + cwd[d.end():].replace("\\", "/") if d else cwd


def _in_ws(cwd):
    """True if a Codex rollout's cwd is this workspace, a ROOTS one, or a sibling checkout of either (fun-burn beside
    fun). Claude sessions in a sibling already count through the slug prefix in sources(); Codex ones did not, so the
    overnight burn's 252 Codex workers (52.7 agent-hours, 2026-10-04) were missing from the hours."""
    p = Path(_local(cwd)).resolve()
    for r in [core.WS.resolve(), *ROOTS]:
        try:
            p.relative_to(r)
            return True
        except ValueError:
            pass
        if str(p).lower().startswith(str(r).lower() + "-"):
            return True
    return False


def _rollout_in_ws(f):
    # A rollout's first line is written once, so its verdict is kept:
    # re-reading and resolving it was 80% of every Time pane request.
    ok = _IN_WS.get(str(f))
    if ok is None:
        first = ""
        try:
            with f.open(encoding="utf-8", errors="replace") as stream:
                first = next(stream)
            head = json.loads(first)
            meta = head.get("payload") if isinstance(head, dict) else None
            ok = isinstance(meta, dict) and isinstance(meta.get("cwd"), str) and _in_ws(meta["cwd"])
        except (ValueError, KeyError, TypeError, AttributeError):
            ok = False
        except (OSError, StopIteration):
            ok, first = False, ""       # unreadable right now: ask again
        if first.endswith("\n"):        # a line still being written is asked again
            _IN_WS[str(f)] = ok
    return ok


def sources():
    """Native sessions in this workspace plus retained Workbench histories."""
    for d in sorted(PROJECTS.iterdir()) if PROJECTS.is_dir() else []:
        low = d.name.lower()
        if d.is_dir() and (low == _SLUG or low.startswith(_SLUG + "-")):
            for f in sorted(d.glob("*.jsonl")):
                yield f
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    ws = core.WS.resolve()
    for base in (codex / "sessions", codex / "archived_sessions"):
        for f in sorted(base.rglob("rollout-*.jsonl")) if base.is_dir() else []:
            if _rollout_in_ws(f):
                yield f
    state = Path(core.HOST["paths"]["agent_state"] or Path.home() / ".claude" / "workbench-agent")
    for f in [*sorted(state.glob("*.jsonl")), *sorted((state / "local").glob("*.json"))]:
        meta = records.workbench_meta(f)
        if not meta:
            continue
        if meta.get("cwd"):
            try:
                Path(_local(meta["cwd"])).resolve().relative_to(ws)
            except (ValueError, OSError):
                continue
        # Gemini's older sidecars have no cwd. Keep that absence explicit rather
        # than infer a project from the prompt, model, or arbitrary pane key.
        yield f


def _project_of(cwd):
    cwd = _local(cwd)
    try:
        rel = Path(cwd).resolve().relative_to(core.WS.resolve()).as_posix()
    except (ValueError, OSError):
        return Path(cwd).name or "outside"
    if rel in ("", "."):
        return "workspace"
    parts = rel.split("/")
    return parts[1] if parts[0] in ("projects", "competitions") and len(parts) > 1 else parts[0]


def inspect(path, normalized=None):
    """Derive the auto fields of one transcript: dates, cwd, turns, study markers, title, topic."""
    first = last = cwd = None
    users = boards = 0
    text_bits = []
    user_texts = []
    provider = "anthropic"
    private = False
    for record in records.records(path) if normalized is None else normalized:
        provider = record.get("provider", provider)
        ln = json.dumps(record, ensure_ascii=False)
        private = private or _names_private(record)
        if record.get("board"):
            boards += 1
        if record.get("workbench_role") in ("teacher", "rehearse", "course-author"):
            text_bits.append("author" if record["workbench_role"] == "course-author" else "teacher")
        # some writers pretty-print (`"cwd": "`), so every key match tolerates a space
        if '"cwd"' in ln and cwd is None:
            m = re.search(r'"cwd":\s*"((?:[^"\\]|\\.)*)"', ln)
            if m:
                try:
                    cwd = json.loads('"' + m.group(1) + '"')
                except ValueError:
                    pass
        m = re.search(r'"timestamp":\s*"(\d{4}-\d\d-\d\dT[\d:.]+Z)"', ln)
        wb_export = providers.get_adapter(provider).caps.uses_workbench_transcript_export
        if m:
            if wb_export:
                first = min(first or m.group(1), m.group(1))
                last = max(last or m.group(1), m.group(1))
            else:
                first = first or m.group(1)
                last = m.group(1)
        if wb_export and record.get("type") not in ("user", "assistant", "metadata"):
            continue
        if record.get("type") == "user" and (record.get("message") or {}).get("role") == "user":
            users += 1
            if '"[Board]' in ln:
                boards += 1
            msg = record.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                        user_texts.append(b["text"])
            elif isinstance(content, str) and content.strip():
                user_texts.append(content)
        # the skill was LOADED (the harness's own line), not merely read or discussed
        if "Base directory for this skill:" in ln:
            if "skills\\\\teacher" in ln or "skills/teacher" in ln:
                text_bits.append("teacher")
            if "skills\\\\course-author" in ln or "skills/course-author" in ln:
                text_bits.append("author")
        for m in re.finditer(r"course-[a-z][a-z-]*", ln):
            text_bits.append("c:" + m.group(0))
        for m in re.finditer(r"(?:--unit |Unit )(\d{1,2})\b", ln):
            text_bits.append("u:" + m.group(1))
    c = Counter(text_bits)
    role = "teacher" if c["teacher"] else "author" if c["author"] else ""
    study = bool(role) or boards >= 5
    courses = Counter({k[2:]: v for k, v in c.items() if k.startswith("c:")})
    units = Counter({k[2:]: v for k, v in c.items() if k.startswith("u:")})
    kind = "study" if study else "project"
    course = courses.most_common(1)[0][0] if courses and study else ""
    unit = int(units.most_common(1)[0][0]) if units and study else 0
    project = _project_of(cwd) if cwd else "outside"
    meta = derive_metadata(user_texts, kind=kind, course=course, unit=unit, project=project)
    headless = headless_kind(user_texts)
    return {"provider": provider, "date": (first or "")[:10], "last": (last or "")[:16].replace("T", " "),
            "turns": users, "cwd": cwd or "", "private": private,
            "auto": {"kind": kind, "role": role,
                     "project": project,
                     "course": course,
                     "unit": unit,
                     "title": meta["title"],
                     "topic": meta["topic"],
                     "topics": meta["topics"],
                     "heuristic": True,
                     **({"headless": headless} if headless else {})}}


def _dest_dir(r):
    tree = _private_tree() if r.get("private") else TREE
    if r.get("kind") == "study":
        course = r.get("course") or ""
        if not course:
            return tree / "study" / "untagged"
        if r.get("role") == "author" or not r.get("unit"):
            return tree / "study" / course / ("author" if r.get("role") == "author" else "untagged")
        return tree / "study" / course / f"unit-{int(r['unit']):02d}-{r.get('slug') or 'unit'}"
    return tree / "projects" / (r.get("project") or "workspace")


def _link(src, dst):
    try:
        if dst.stat().st_size == src.stat().st_size:
            return
        dst.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _render_workbench(r, normalized):
    label = providers.get_adapter(r["provider"]).transcript_speaker
    lines = [f"# Session {r.get('date') or 'unknown-date'} ({r['sid']})", "",
             f"Archived from {r['provider']} Workbench history — dialogue only; "
             "tool activity omitted; secrets redacted.", ""]
    for row in normalized:
        role = row.get("type")
        if role not in ("user", "assistant"):
            continue
        content = (row.get("message") or {}).get("content")
        parts = ([content] if isinstance(content, str) else
                 [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
                 if isinstance(content, list) else [])
        if role == "user":
            parts = [archive.clean_user_text(t) for t in parts]
        text = "\n\n".join(t for t in parts if t)
        for attachment in row.get("attachments") or []:
            if isinstance(attachment, dict):
                name = attachment.get("name") or attachment.get("path") or attachment.get("type") or "image"
                text += f"\n\n[Attachment: {name}]"
        if not text.strip():
            continue
        ts = str(row.get("timestamp") or "")
        stamp = f" · {ts[11:16]}" if len(ts) >= 16 else ""
        lines += [f"## {'User' if role == 'user' else label}{stamp}", "", archive.redact(text.strip()), ""]
    return "\n".join(lines)


def _write_changed(path, text):
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except (OSError, UnicodeDecodeError):
        pass
    atomic.write_text(path, text)


def _workbench_sid(src, meta, rows):
    sid = records.source_id(meta)
    for r in rows.values():
        if r.get("provider") != meta["provider"]:
            continue
        if sid in r.get("native_ids", []):
            return r["sid"]
        if (meta.get("cid") and r.get("provisional_id") and str(src) in r.get("sources", [])
                and r.get("path")):
            kept = core.safe(core.WS, r["path"])
            if not kept.is_file():
                continue
            # A pane can be reused for a NEW chat. A shared event, not just the
            # filename, must witness the provisional -> native ID transition.
            old = {e["eventId"].split("/", 1)[1] for e in records.records(kept)
                   if e.get("type") == "user" and e.get("eventId")}
            if any(e["eventId"].split("/", 1)[1] in old for e in records.records(src)
                   if e.get("type") == "user" and e.get("eventId")):
                return r["sid"]
    return sid


def place(r, src, normalized=None):
    """Put the session's jsonl link and md render where its row says; move if it changed."""
    d = _dest_dir(r)
    d.mkdir(parents=True, exist_ok=True)
    p_caps = providers.get_adapter(r.get("provider") or "anthropic").caps
    # Codex uses time-ordered UUIDs: distinct sessions often share the first 8 digits.
    suffix = r['sid'] if p_caps.supports_full_sid_filename else r['sid'][:8]
    if r['sid'].startswith(('anthropic-', 'openai-')):
        suffix = r['sid']
    # Provider conversation IDs are metadata, never trusted path components.
    suffix = re.sub(r"[^A-Za-z0-9_.-]", "_", suffix)
    stem = f"{r.get('date') or 'unknown-date'}-{suffix}"
    old = r.get("path")
    if old and core.safe(core.WS, old) != d / (stem + ".jsonl"):
        old = str(old).lstrip("/\\")                      # core.WS / "/etc/x" is "/etc/x": delete only inside the workspace, as safe() reads it
        for ext in (".jsonl", ".md"):
            (core.WS / (old[:-6] + ext if old.endswith(".jsonl") else old)).unlink(missing_ok=True)
        sub = core.WS / (old[:-6] + ".subagents")
        if sub.is_dir():
            shutil.rmtree(sub, ignore_errors=True)
        try:
            (core.WS / old).parent.rmdir()          # only if nothing else lives there
        except OSError:
            pass
    if p_caps.uses_workbench_transcript_export:
        if normalized is None:
            normalized = list(records.records(src))
        _write_changed(d / (stem + ".jsonl"), "".join(json.dumps(row, ensure_ascii=False) + "\n"
                                                    for row in normalized))
        _write_changed(d / (stem + ".md"), _render_workbench(r, normalized))
        r["path"] = (d / (stem + ".jsonl")).relative_to(core.WS).as_posix()
        r.setdefault("src", str(src))
        return
    _link(src, d / (stem + ".jsonl"))
    subs = src.parent / src.stem / "subagents"
    if subs.is_dir():
        sd = d / (stem + ".subagents")
        sd.mkdir(exist_ok=True)
        for f in subs.glob("*.jsonl"):
            _link(f, sd / f.name)
    name, md = archive.render(str(src))
    # Unchanged renders keep their file, so the search index does not re-read them nightly.
    _write_changed(d / (stem + ".md"), md or f"# Session {r.get('date') or 'unknown-date'} ({r['sid'][:8]})\n\n*(Empty session)*\n")
    r["path"] = (d / (stem + ".jsonl")).relative_to(core.WS).as_posix()
    r["src"] = str(src)


def sync(verbose=True, provider=None):
    rows = _rows()
    seen = set()
    grouped = {}
    owners = {sid: r.get("provider", "anthropic") for sid, r in rows.items()}
    for src in sources():
        meta = records.workbench_meta(src)
        source_provider = meta.get("provider") or ("openai" if src.name.startswith("rollout-") else "anthropic")
        if provider and source_provider != provider:
            continue
        sid = _workbench_sid(src, meta, rows) if meta else records.session_id(src)
        if sid in owners and owners[sid] != source_provider:
            # Keep an existing legacy key; disambiguate only an actual UUID
            # collision, not every historical Claude/Codex registry entry.
            sid = source_provider + "-" + sid
        owners[sid] = source_provider
        grouped.setdefault(sid, []).append(src)
    for sid, paths in grouped.items():
        src = paths[-1]
        seen.add(sid)
        r = rows.get(sid) or {"sid": sid, "tags": []}
        normalized = None
        meta = records.workbench_meta(src)
        if meta:
            streams = []
            if r.get("path"):
                kept = core.safe(core.WS, r["path"])
                if kept.is_file():
                    streams.append(records.records(kept))
            streams.extend(records.rekey(records.records(p), sid) for p in paths)
            normalized = list(records.merge_records(streams))
            r["source_id"] = sid
            r["sources"] = sorted(set(r.get("sources", []) + [str(p) for p in paths]))
            r["src"] = str(src)
            r["native_ids"] = sorted(set(r.get("native_ids", []) + [records.session_id(p) for p in paths]))
            r["provisional_id"] = providers.get_adapter(meta["provider"]).caps.supports_provisional_id and not meta.get("cid")
        info = inspect(src, normalized)
        r.pop("gone", None)
        r.update({k: info[k] for k in ("date", "last", "turns", "cwd", "provider")})
        if info["private"]:
            r["private"] = True
        for k, v in info["auto"].items():
            if k not in r.get("tags", []):
                r[k] = v
        if "headless" not in info["auto"]:
            r.pop("headless", None)
        place(r, src, normalized)
        rows[sid] = r
    for sid, r in rows.items():
        if sid not in seen and r.get("src") and not any(Path(p).exists() for p in r.get("sources", [r["src"]])):
            r["gone"] = True                      # Claude purged it; our link still holds the bytes
        # Enrich any session that does not have title/topic yet
        if "title" not in r or "topic" not in r:
            md_path = core.WS / (r.get("path", "").replace(".jsonl", ".md"))
            user_texts = []
            if md_path.is_file():
                text = md_path.read_text(encoding="utf-8", errors="replace")
                user_texts = re.findall(r"## User(?: · \d\d:\d\d)?\n\n(.*?)(?=\n## |\Z)", text, re.S)
            meta = derive_metadata(user_texts, kind=r.get("kind", "project"), course=r.get("course", ""), unit=r.get("unit", 0), project=r.get("project", "workspace"))
            if "title" not in r.get("tags", []):
                r["title"] = meta["title"]
            if "topic" not in r.get("tags", []):
                r["topic"] = meta["topic"]
            if "topics" not in r.get("tags", []):
                r["topics"] = meta["topics"]
            r.setdefault("heuristic", True)
    from panes.conversation_labels import apply as apply_ai_labels
    for row in rows.values():
        apply_ai_labels(row)
    _write(rows)
    if verbose:
        st = [r for r in rows.values() if r.get("kind") == "study"]
        by = Counter(r.get("project") for r in rows.values() if r.get("kind") != "study")
        by_topic = Counter(r.get("topic") for r in rows.values() if r.get("topic"))
        print(f"{len(rows)} sessions: {len(st)} study, " + ", ".join(f"{v} {k}" for k, v in by.most_common()))
        print("  topics: " + ", ".join(f"{v} {k}" for k, v in by_topic.most_common(6)))
    return rows


def tag(sid, **kv):
    rows = _rows()
    full = [s for s in rows if s.startswith(sid)]
    if not full:
        src = [f for f in sources() if records.session_id(f).startswith(sid)]
        if not src:
            raise SystemExit(f"no session {sid}; run sync first or check CLAUDE_CODE_SESSION_ID")
        rows = sync(verbose=False)
        full = [s for s in rows if s.startswith(sid)]
    if len(full) > 1:
        raise SystemExit(f"ambiguous sid prefix {sid}: {full}")
    r = rows[full[0]]
    if kv.get("course") or kv.get("unit") or kv.get("role") in ("teacher", "author"):
        kv.setdefault("kind", "study")
    if kv.get("kind") == "project":                 # a project session has no course or unit
        kv.update(course="", unit=0, slug="", role="")
    if "topics" in kv and isinstance(kv["topics"], str):
        kv["topics"] = [t.strip() for t in kv["topics"].split(",") if t.strip()]
    if "topic" in kv and "topics" not in kv:
        kv["topics"] = [kv["topic"]]
    for k, v in kv.items():
        if v is None:
            continue
        r[k] = v
        if k in ("title", "topic", "topics"):
            r["heuristic"] = False
        if k not in r.setdefault("tags", []):
            r["tags"].append(k)
    src = Path(r.get("src") or "")
    if providers.get_adapter(r.get("provider")).caps.uses_workbench_transcript_export and r.get("path"):
        kept = core.safe(core.WS, r["path"])
        if kept.is_file():
            place(r, src, list(records.records(kept)))
    elif src.is_file():
        place(r, src)
    _write(rows)
    return r


# Today's conversations: the archive export is written by sync (nightly), but the
# raw session keeps growing. find --query also streams raw Claude sessions and
# Codex rollouts newer than their export, never writing, within this budget.
READ_ONLY_ENV = "WB_TRANSCRIPTS_READONLY"
RAW_MAX_FILES = 256
RAW_MAX_BYTES = 256 * 1024 * 1024
_RAW_BLOCK = 4 * 1024 * 1024


def _env_read_only():
    return os.environ.get(READ_ONLY_ENV, "").strip().lower() not in ("", "0", "false", "no")


def _utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _raw_candidates(rows, out, new_sessions):
    """(mtime, path, row, since) for raw sessions holding dialogue its export lacks.

    A registered session qualifies when its raw file was written after the last
    minute its export covers (registry `last`), or its export is missing; it is
    then scanned from that minute. Unregistered Claude sessions under this
    workspace's slugs, and Codex rollouts dated since the registry's newest
    session, are scanned whole when new_sessions is true.
    """
    known, out_sids, cands = set(), {r["sid"] for r in out}, []
    for r in rows.values():
        known.update(Path(s).name.lower() for s in [r.get("src"), *r.get("sources", [])] if s)
        if r["sid"] not in out_sids or not providers.get_adapter(r.get("provider", "anthropic")).caps.supports_raw_transcript_scan or not r.get("src"):
            continue
        try:
            st = Path(r["src"]).stat()
        except OSError:
            continue
        last = r.get("last") or ""
        if len(last) >= 16 and _utc(st.st_mtime)[:16] <= last[:16].replace(" ", "T"):
            continue                                # nothing written since the export
        exported = r.get("path") and (core.WS / r["path"]).with_suffix(".md").is_file()
        since = f"{last[:10]}T{last[11:16]}:00" if len(last) >= 16 and exported else ""
        cands.append((st.st_mtime, Path(r["src"]), r, since))
    if new_sessions:
        slugs = {re.sub(r"[^A-Za-z0-9]", "-", str(p)).lower() for p in [core.WS, *ROOTS]}
        found = []
        for d in PROJECTS.iterdir() if PROJECTS.is_dir() else []:
            low = d.name.lower()
            if d.is_dir() and any(low == s or low.startswith(s + "-") for s in slugs):
                found += [f for f in d.glob("*.jsonl") if f.name.lower() not in known]
        horizon = max((r.get("last") or "" for r in rows.values()), default="")[:10]
        codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        if horizon and codex.is_dir():
            try:
                day, today = datetime.fromisoformat(horizon) - timedelta(days=1), datetime.now() + timedelta(days=1)
            except ValueError:
                day, today = datetime.now() + timedelta(days=2), datetime.now()
            while day <= today:
                folder = codex / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
                found += [f for f in folder.glob("rollout-*.jsonl")
                          if f.name.lower() not in known and _rollout_in_ws(f)]
                day += timedelta(days=1)
        for f in found:
            try:
                cands.append((f.stat().st_mtime, f, None, ""))
            except OSError:
                continue
    return sorted(cands, key=lambda c: c[0], reverse=True)


def _offset_since(stream, size, since):
    """A line start at or before the first record stamped `since` (minus ten minutes).

    Sessions are append-only, so stamps rise through the file: bisect on byte
    offsets and read only the tail. The margin absorbs small reordering.
    """
    try:
        target = (datetime.fromisoformat(since) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return 0
    lo, hi = 0, size
    while hi - lo > _RAW_BLOCK:
        mid = (lo + hi) // 2
        stream.seek(mid)
        stream.readline()
        stamp = None
        for _ in range(64):
            line = stream.readline()
            if not line:
                break
            try:
                stamp = (json.loads(line).get("timestamp") or "")[:19] or None
            except (ValueError, AttributeError, TypeError):
                stamp = None
            if stamp:
                break
        if stamp and stamp < target:
            lo = mid
        else:
            hi = mid
    return lo


def _raw_turns(record):
    """Dialogue texts of one raw record, the way archive_conversations renders them."""
    if record.get("isSidechain") or record.get("type") not in ("user", "assistant"):
        return
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}] if record["type"] == "user" else []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if not isinstance(text, str):          # a null "text" crashed recall._raw and the whole recall.py run
            continue
        text = archive.clean_user_text(text) if record["type"] == "user" else text.strip()
        if text:
            yield ("User" if record["type"] == "user"
                   else providers.get_adapter(record.get("provider") or "anthropic").transcript_speaker), archive.redact(text)


def scan_raw(path, query, since="", *, limit=200):
    """Stream one raw session for dialogue containing query, stamped since or later.

    Returns (hits, bytes read, cwd). Blocks are prefiltered on the JSON-escaped,
    lowercased needle at C speed; only candidate lines are parsed. Writes nothing.
    """
    from panes.transcript_search import _excerpt
    folded = query.casefold()
    needle = json.dumps(folded, ensure_ascii=False)[1:-1]
    ascii_query = needle.isascii()
    escaped = json.dumps(folded)[1:-1]
    want = needle.encode() if ascii_query else needle
    alt = escaped.encode() if ascii_query else escaped
    hits, cwd, read = [], "", 0
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        start = _offset_since(stream, size, since) if since else 0
        stream.seek(start)
        if start:
            start += len(stream.readline())
        else:
            first = stream.readline()
            stream.seek(0)
            try:
                head = json.loads(first)
                cwd = head.get("cwd") or (head.get("payload") or {}).get("cwd") or ""
            except (ValueError, AttributeError):
                pass
        pos = start
        while len(hits) < limit:
            block = stream.read(_RAW_BLOCK)
            if not block:
                break
            block += stream.readline()
            read += len(block)
            probe = block.lower() if ascii_query else block.decode("utf-8", "replace").casefold()
            if want not in probe and (alt == want or alt not in probe):
                pos += len(block)
                continue
            offset = pos
            for line in block.splitlines(keepends=True):
                here, offset = offset, offset + len(line)
                low = line.lower() if ascii_query else line.decode("utf-8", "replace").casefold()
                if want not in low and (alt == want or alt not in low):
                    continue
                try:
                    record = records.normalize(json.loads(line))
                except ValueError:
                    continue
                stamp = str((record or {}).get("timestamp") or "")
                if not record or (since and stamp[:19] < since):
                    continue
                for speaker, text in _raw_turns(record):
                    if folded in text.casefold():
                        hits.append((here, speaker, stamp, text, record.get("cwd") or ""))
                        break
            pos += len(block)
    if not hits:
        return [], read, cwd
    # Line numbers only for files with hits: count newlines up to each offset.
    out, counted, line_no = [], 0, 1
    with path.open("rb") as stream:
        for here, speaker, stamp, text, rec_cwd in hits:
            while counted < here:
                chunk = stream.read(min(_RAW_BLOCK, here - counted))
                if not chunk:
                    break
                line_no += chunk.count(b"\n")
                counted += len(chunk)
            snippet, matched, _, match_start = _excerpt(text, folded)
            # The matched line (within the excerpt): an export holding it holds the hit.
            right = snippet.find("\n", match_start)
            context = snippet[snippet.rfind("\n", 0, match_start) + 1:right if right >= 0 else None].strip()
            out.append(dict(speaker=speaker, timestamp=stamp, line=line_no, excerpt=snippet,
                            matched_text=matched, match_start=match_start, context=context))
            cwd = cwd or rec_cwd
    return out, read, cwd


def _raw_search(query, rows, out, status, *, new_sessions=True, limit=200, include_headless=False):
    """Raw-session passages keyed by sid, plus rows for sessions not yet registered (headless ones, e.g. graders,
    only with include_headless, as find() does for registered rows)."""
    matches, extra = {}, []
    status.update(raw_sessions_scanned=0, raw_bytes_read=0, raw_sessions_over_budget=0,
                  raw_new_sessions=0, raw_newest="", raw_headless_skipped=0)
    total = 0
    for mtime, path, row, since in _raw_candidates(rows, out, new_sessions):
        status["raw_new_sessions"] += row is None
        # A tail scan (since set) reads only what the export lacks; a new
        # session is read whole, so its size must fit the remaining budget.
        if (status["raw_sessions_scanned"] >= RAW_MAX_FILES or total >= limit
                or status["raw_bytes_read"] >= RAW_MAX_BYTES):
            status["raw_sessions_over_budget"] += 1
            continue
        try:
            if not since and status["raw_bytes_read"] + path.stat().st_size > RAW_MAX_BYTES:
                status["raw_sessions_over_budget"] += 1
                continue
            found, read, cwd = scan_raw(path, query, since, limit=limit - total)
        except OSError:
            status["raw_sessions_over_budget"] += 1
            continue
        status["raw_sessions_scanned"] += 1
        status["raw_bytes_read"] += read
        status["raw_newest"] = max(status["raw_newest"], _utc(mtime))
        if since and found and found[0]["timestamp"][:16] <= since[:16]:
            # The export's last minute: drop what the export already holds.
            try:
                kept = (core.WS / row["path"]).with_suffix(".md").read_text(encoding="utf-8", errors="replace") if row.get("path") else ""
            except OSError:
                kept = ""
            found = [h for h in found if h["timestamp"][:16] > since[:16] or h["context"] not in kept]
        if not found:
            continue
        if row is None and not include_headless and _raw_headless(path):
            status["raw_headless_skipped"] += 1
            continue
        if row is None:
            proj = _project_of(cwd) if cwd else "outside"
            row = {"sid": records.session_id(path), "date": found[0]["timestamp"][:10],
                   "last": found[-1]["timestamp"][:16].replace("T", " "), "kind": "project",
                   "project": proj, "title": "(not archived yet)", "topic": "", "turns": 0,
                   "provider": "openai" if path.name.startswith("rollout-") else "anthropic",
                   "path": str(path), "source": "raw"}
            extra.append(row)
        for hit in found:
            date, clock = hit["timestamp"][:10], hit["timestamp"][11:16]
            target = path.as_posix() + f":{hit['line']}"
            matches.setdefault(row["sid"], []).append(dict(
                sid=row["sid"], date=date, project=row.get("project", ""), speaker=hit["speaker"],
                time=clock, timestamp=hit["timestamp"], turn=None, path=str(path), line=hit["line"],
                turn_line=hit["line"], anchor=target, citation=f"[{date} {clock}](<{target}>)",
                excerpt=hit["excerpt"], matched_text=hit["matched_text"], match_start=hit["match_start"],
                source="raw", evidence=f"Raw session ({date} {clock} UTC), newer than its archive; not a current fact."))
            total += 1
    status["raw_passages"] = total
    return matches, extra


def find(course=None, unit=None, project=None, kind=None, slug=None, topic=None, query=None,
         *, search_status=None, read_only=None, raw=True, include_headless=False):
    """Newest sessions first; query adds historical body evidence to each row.

    Existing metadata substring matches and filters retain their meaning. Body
    results are capped at 200 passages from exports plus 200 from raw sessions.
    Pass a dict as search_status to inspect coverage even when no rows match;
    otherwise partial coverage warns. Headless script sessions (row "headless", e.g. eval
    graders) are left out unless include_headless. read_only (default: env
    WB_TRANSCRIPTS_READONLY) opens the index read-only and never indexes: exports
    it cannot serve are read directly, bounded. raw=False skips raw sessions.
    """
    rows = _rows()
    out = [r for r in rows.values()
           if (not course or r.get("course") == course)
           and (not unit or (str(r.get("unit") or 0).isdigit() and int(r.get("unit") or 0) == int(unit)))
           and (not project or r.get("project") == project)
           and (not kind or r.get("kind") == kind)
           and (not slug or r.get("slug") == slug)
           and (not topic or r.get("topic") == topic or topic in (r.get("topics") or ()))
           and (include_headless or not r.get("headless"))]
    out = sorted(out, key=lambda r: r.get("last", ""), reverse=True)
    if not query:
        return out
    from panes.transcript_search import SearchIndex, MAX_MATCHES, validate_query
    validate_query(query)
    read_only = _env_read_only() if read_only is None else read_only
    with SearchIndex(core.WS, read_only=read_only) as index:
        if read_only:
            status, fresh, stale = index.plan(rows.values())
        else:
            status, fresh, stale = index.refresh_or_plan(rows.values())
        hits = index.search(query, out, only=fresh)
        direct, scanned, size = index.scan(query, out, stale, limit=MAX_MATCHES - len(hits))
    hits += direct
    status.update(read_only=read_only, scanned_direct=len(scanned), direct_bytes=size,
                  unsearched=status["pending"] - len(scanned))
    status["complete"] = not (status["unsearched"] or status["skipped"] or status["errors"])
    raw_hits, extra = {}, []
    if raw:
        raw_hits, extra = _raw_search(query, rows, out, status,
                                      new_sessions=not (course or unit or slug or topic or kind == "study"),
                                      include_headless=include_headless)
        if project:
            extra = [r for r in extra if r["project"] == project]
        status["complete"] = status["complete"] and not status["raw_sessions_over_budget"]
    scanned = set(scanned)
    covered = [r.get("last", "") for r in rows.values()
               if (p := index.export_path(r)) and (p in fresh or p in scanned)]
    newest = max(covered, default="").replace(" ", "T")
    status["newest_covered"] = max(newest, status.get("raw_newest", "")[:16])
    status["passage_limit"] = MAX_MATCHES
    status["passage_limit_reached"] = len(hits) == MAX_MATCHES or status.get("raw_passages", 0) >= MAX_MATCHES
    if search_status is not None:
        search_status.update(status)
    elif not status["complete"]:
        warnings.warn(_search_notice(status), RuntimeWarning, stacklevel=2)
    if search_status is None and status["passage_limit_reached"]:
        warnings.warn("Showing the first 200 matching passages; narrow the query or filters for more.",
                      RuntimeWarning, stacklevel=2)
    matches = {}
    for hit in hits:
        matches.setdefault(hit["sid"], []).append(hit)
    for sid, extra_hits in raw_hits.items():
        matches.setdefault(sid, []).extend(extra_hits)
    found = [dict(row, matches=matches[row["sid"]], metadata_match=False)
             for row in sorted(extra, key=lambda r: r["last"], reverse=True)]
    for row in out:
        metadata = query.lower() in f"{row.get('title') or ''} {row.get('topic') or ''}".lower()
        if metadata or row["sid"] in matches:
            found.append(dict(row, matches=matches.get(row["sid"], []), metadata_match=metadata))
    return found


def _search_notice(status):
    raw = (f", {status['raw_sessions_over_budget']} raw sessions over budget"
           if status.get("raw_sessions_over_budget") else "")
    return (f"Transcript search coverage: {status.get('unsearched', status['pending'])} exports unsearched "
            f"({status['pending']} not indexed), "
            f"{status['skipped']} skipped (8 MiB / 20,000-turn export limit), "
            f"{status['errors']} unreadable{raw}. Run transcripts.py index --all for pending exports.")


def index_all(report=None, *, max_files=None):
    """Refresh bounded batches until nothing is pending.

    Each batch commits on its own, so a kill loses at most the batch in flight
    and the next run resumes. Reports progress when more than one batch is needed.
    Stops after three batches in a row that index nothing (files changing underneath).
    """
    from panes.transcript_search import SearchIndex, MAX_BATCH_FILES, IndexFull
    rows = list(_rows().values())
    started, batches, stalled, total = time.time(), 0, 0, None
    batch = dict(max_files=max_files) if max_files else {}
    title, purpose = "Transcript search index", "Index every archived conversation so find --query sees all of them."
    with SearchIndex(core.WS) as index:
        while True:
            try:
                stats = index.refresh(rows, **batch)
            except IndexFull:                         # at MAX_DB_BYTES: stop with a failure, the index keeps serving (Q2-24)
                stats, _, _ = index.plan(rows)
                stats["index_full"] = True
                if report:
                    report("transcript-index", title, (total or 0) - stats["pending"], total or stats["pending"],
                           detail="index at its size cap", purpose=purpose, outcome="failure",
                           reason="the index reached MAX_DB_BYTES (transcript_search.py)")
                break
            batches += 1
            if total is None:
                total = stats["updated"] + stats["pending"]
            stalled = 0 if stats["updated"] else stalled + 1
            done = not stats["pending"] or stalled >= 3
            if report and total > (max_files or MAX_BATCH_FILES):
                report("transcript-index", title, total - stats["pending"], total,
                       detail=f"{batches} batches, {stats['pending']} pending", purpose=purpose,
                       outcome=None if not done else "success" if not stats["pending"] else "failure",
                       reason="" if not stats["pending"] or not done else "files kept changing while being read")
            if done:
                break
    stats.update(batches=batches, total=total, seconds=round(time.time() - started, 2))
    return stats


def _print_found(rows, status, as_json=False):
    if as_json:
        print(json.dumps({"rows": rows, "search": status}, ensure_ascii=False))
    else:
        for row in rows:
            print(_fmt(row))
            for hit in row.get("matches", []):
                where = f"turn {hit['turn']}" if hit.get("source") != "raw" else f"raw line {hit['line']}"
                print(f"  {hit['evidence']} {hit['project']} / {hit['speaker']} {hit['time']} / {where}")
                print(f"  {hit['anchor']}  {hit['citation']}")
                print("  " + hit["excerpt"].strip().replace("\n", "\n  "))
    if status and not status["complete"]:
        print(_search_notice(status), file=sys.stderr)
    if status.get("passage_limit_reached"):
        print("Showing the first 200 matching passages; narrow the query or filters for more.", file=sys.stderr)


def _fmt(r):
    where = (f"{r.get('course')} unit {r.get('unit')} {r.get('slug') or ''}".strip() if r.get("kind") == "study"
             else r.get("project", ""))
    top = f"[{r.get('topic', '')}]" if r.get("topic") else ""
    tit = r.get("title") or ""
    if len(tit) > 34:
        tit = tit[:31] + "..."
    return f"{r['sid'][:8]}  {r.get('date', '')}  {r.get('kind', ''):7s} {where:30s} {top:13s} {tit:34s} {r.get('turns', 0):4d} turns  {r.get('path', '')}"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync", help="sort every transcript and rebuild the index").add_argument("--provider", choices=("openai", "anthropic", "google", "local"))
    q = sub.add_parser("index", help="refresh one bounded full-text batch; prints JSON coverage")
    q.add_argument("--all", action="store_true", help="repeat batches until nothing is pending (resumable)")
    q.add_argument("--batch", type=int, help="exports per batch (default 256)")
    q = sub.add_parser("tag", help="tag a session (default: this one)")
    q.add_argument("--sid", default=os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
    q.add_argument("--course"); q.add_argument("--unit", type=int); q.add_argument("--slug")
    q.add_argument("--role", choices=("teacher", "author", "")); q.add_argument("--project")
    q.add_argument("--kind", choices=("study", "project"))
    q.add_argument("--title"); q.add_argument("--topic")
    q.add_argument("--private", action="store_true", help="keep this session on this machine: no push, no miners, no Gemini")
    q = sub.add_parser("find", help="sessions matching, newest first")
    q.add_argument("--course"); q.add_argument("--unit", type=int); q.add_argument("--project")
    q.add_argument("--kind", choices=("study", "project")); q.add_argument("--slug"); q.add_argument("--topic"); q.add_argument("--query")
    q = sub.add_parser("list", help="every session")
    q.add_argument("--study", action="store_true"); q.add_argument("--project"); q.add_argument("--topic"); q.add_argument("--query")
    q = sub.add_parser("pane", help="another pane's last messages and transcript paths, by key, name or sid (<1 s, any provider)")
    q.add_argument("ref", help="pane key (wb-...), a name/title substring, or a session id prefix")
    q.add_argument("-n", type=int, default=12, help="messages to show (default 12)")
    q.add_argument("--chars", type=int, default=1500, help="cut each message here; 0 = whole messages")
    q.add_argument("--path", action="store_true", help="print only the file the messages come from")
    q = sub.add_parser("panes", help="the newest panes: key, provider, model, name")
    q.add_argument("-n", type=int, default=20); q.add_argument("--workers", action="store_true", help="include worker panes")
    for name in ("find", "list", "pane", "panes"):
        sub.choices[name].add_argument("--json", action="store_true")
    for q in (sub.choices["find"], sub.choices["list"]):
        q.add_argument("--read-only", action="store_true",
                       help=f"never write the index (also env {READ_ONLY_ENV}=1); unindexed exports are read directly")
        q.add_argument("--no-raw", action="store_true", help="skip raw sessions newer than their archive")
        q.add_argument("--include-headless", action="store_true",
                       help="also list script sessions (eval graders), skipped by default")
    a = ap.parse_args()
    if a.cmd in ("sync", "index", "tag") and _env_read_only():
        raise SystemExit(f"{READ_ONLY_ENV} is set: {a.cmd} would write; refusing")
    if a.cmd == "pane":
        from panes import pane_transcript as PT
        info = PT.lookup(a.ref, n=max(1, a.n))
        if info is None:
            raise SystemExit(f"no pane matches {a.ref!r}; `transcripts.py panes` lists the recent ones")
        print((info["source"] or info["native"] or info["events"] or "") if a.path
              else json.dumps(info, ensure_ascii=False, indent=1) if a.json else PT.show(info, a.chars))
    elif a.cmd == "panes":
        from panes import pane_transcript as PT
        rows = PT.recent(a.n, a.workers)
        if a.json:
            print(json.dumps([{"key": k, "updated": t, "provider": m.get("provider") or "anthropic", "model": m.get("model"),
                               "name": m.get("name"), "title": m.get("title"), "sid": m.get("sid")} for t, k, m in rows],
                             ensure_ascii=False, indent=1))
        for t, k, m in ([] if a.json else rows):
            print(f"{PT._when(t)}  {k:24s} {(m.get('provider') or 'anthropic'):9s} {str(m.get('model') or '')[:22]:22s} "
                  f"{(m.get('name') or m.get('title') or '')[:70]}")
    elif a.cmd == "sync":
        sync(provider=a.provider)
    elif a.cmd == "index" and a.all:
        report = None
        try:
            sys.path.insert(0, str(_HERE.parents[1]))
            from dashboard.progress import report
        except ImportError:
            pass
        print(json.dumps(index_all(report, max_files=a.batch)))
    elif a.cmd == "index":
        from panes.transcript_search import SearchIndex
        with SearchIndex(core.WS) as index:
            print(json.dumps(index.refresh(_rows().values(), **({"max_files": a.batch} if a.batch else {}))))
    elif a.cmd == "tag":
        if not a.sid:
            raise SystemExit("pass --sid; neither CODEX_THREAD_ID nor CLAUDE_CODE_SESSION_ID is set")
        r = tag(a.sid, course=a.course, unit=a.unit, slug=a.slug, role=a.role or None,
                project=a.project, kind=a.kind, title=a.title, topic=a.topic, private=a.private or None)
        print(_fmt(r))
    elif a.cmd in ("find", "list"):
        status = {}
        rows = find(course=getattr(a, "course", None), unit=getattr(a, "unit", None), project=a.project,
                    kind=("study" if a.study else None) if a.cmd == "list" else a.kind,
                    slug=getattr(a, "slug", None), topic=a.topic, query=a.query, search_status=status,
                    read_only=a.read_only or None, raw=not a.no_raw, include_headless=a.include_headless)
        _print_found(rows, status, a.json)


if __name__ == "__main__":
    main()
