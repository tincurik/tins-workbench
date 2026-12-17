"""Lean worker completion, mechanical `Check:` runner, and opt-in blind-review hook."""
import hashlib, json, os, re, subprocess, sys, threading, time
from pathlib import Path
from .delegation import ASK_RULE
from ._agent.mention import OWNER, for_owner
from ._live import keep

ROOT, WORKBENCH = Path(__file__).resolve().parents[2], Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

WAKE_GAP, MAX_SENDS, MAX_ERROR_SENDS, MAX_ROUNDS, MAX_REVIEWS, ASK_VERDICT = 120, 3, 3, 2, 4, 3
JOB_WAIT, LIMIT_WAIT, WAKE_PACE, OWNER_HERE, SETTLE, SEND_CHARS = 2 * 3600, 6 * 3600, 30, 1800, 1.0, 3500
REVIEW_PREFIX = "blind review: "
OPEN = ("send", "job", "gates", "verifying", "wait_review", "review", "limited")
QUESTION_RE = re.compile(rf"^\W*QUESTION FOR (?:{OWNER})\s*:\s*(.+)$", re.I | re.M)       # OWNER_KEY, USER or the host config owner
OWNERS_CALL_RE = re.compile(r"^(?!\W*My calls?\b).*\bTin['\u2019]?s calls?\b.*$", re.I | re.M)
ANY_TICK_RE = re.compile(r"^\W*(?:\d+[.)]\s*)?\[(?:open|why-not)\].*$", re.I | re.M)
LOOP_TALK_RE = re.compile(r"^\s*(?:You stopped|Your |A blind review|Autoreload holds|You died|The usage limit|The Workbench shows|\[margin comment\])")
HALT_RE = re.compile(r"\bpause\b|\bstop the compute\b|\bstop (?:everything|all work|work|now)\b|(?<!not )\bwait(?::| until\b| for (?:me|my)\b)|\bhold (?:off|on)\b", re.I)
WAITS_ON_SENDER_RE = re.compile(r"\bwait(?:s|ing)?\s+(?:on|for)\s+(?:you\b|your\b|the front pane\b|the sender\b)|\buntil you\b", re.I)
SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_PANE_ID_RE = re.compile(r"\b(?:wb|child|cid|sid|run|pane)-[0-9a-z]+\b", re.I)
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
QUESTION_HOW = ("A decision only the owner can make: one line `QUESTION FOR USER: <the question>; RECOMMEND: <what you would do>; DEFAULT: <yes|no|what you go on with>` "
                "(a pick: `<the question> [a | b]; RECOMMEND: ...; DEFAULT: ...`), then go on with the default.")
QUESTION_HOW = for_owner(QUESTION_HOW)
WORKER_LINE = ("\n[Worker loop] Your stop runs Check/gates and blind review when requested, sending gaps back. "
               "`[open]` = fixable by you (sent back once); `[why-not] <item>: <reason>` = waits on the owner/other/merge/hardware/out-of-scope (review judges). "
               "If sender owes the next step, say `waiting on you` and stop. " + QUESTION_HOW)
RULE = (
    "[Delegation ON] Think/read directly; delegate code/UI edits, builds, crawls, or >60 s checks on turn 1 "
    "(`delegate.py start --name <n> --brief-file <f> --worktree`). Report raw primary evidence (`Check:`, SHA, diff) directly; "
    "forward the owner's answers via `delegate.py send`; nothing the owner needs: `[quiet]`.\n- " + ASK_RULE
)
REVIEW_BAR = "Sort every finding. IMPACTFUL: misses its goal, breaks main, or is a bug with real impact (fails review). MINOR: unlikely edge case, style/naming, or coverage nit — list as `MINOR: <where, what>` and ship."

_BUSY = keep(globals(), "_BUSY", threading.Lock)
_PACE = keep(globals(), "_PACE", lambda: {"wake": 0.0})
_VERIFYING = keep(globals(), "_VERIFYING", dict)
_VERIFY_L = keep(globals(), "_VERIFY_L", threading.Lock)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
def rule(): return RULE
def any_on(): return True
def _git(cwd, *args, timeout=20):
    try: return subprocess.run(["git", "-C", str(cwd or ROOT), *args], capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError): return None
def _state_dir():
    A = sys.modules.get(__name__.rsplit(".", 1)[0] + ".agent")
    if A is not None and getattr(A, "STATE_DIR", None): return Path(A.STATE_DIR)
    try:
        import core
        return Path(core.HOST["paths"]["agent_state"])
    except Exception: return Path.home() / ".claude" / "workbench-agent"
def on(pane):
    if not pane: return False
    if sys.modules.get(__name__.rsplit(".", 1)[0] + ".agent") is None: return True
    try:
        from . import delegation
        r = delegation.record_of(pane)
        return not (r and r.get("delegate"))
    except Exception: return False
def _log(r, event, why="", now=None, **more):
    d = r.get("delegate") or {}
    row = {"t": round(time.time() if now is None else now, 1), "pane": r.get("parent_key"), "key": r.get("child_key"), "name": d.get("name"), "event": event, "why": str(why)[:300], **more}
    try:
        with open(_state_dir() / "first-mate-log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError: pass
def log_rows(since=0):
    try: lines = (_state_dir() / "first-mate-log.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError: return []
    out = []
    for ln in lines:
        try:
            row = json.loads(ln)
            t = row.get("t", 0) if isinstance(row, dict) else None
            if isinstance(t, (int, float)) and not isinstance(t, bool) and t >= since:
                out.append(row)
        except (ValueError, TypeError):
            pass
    return out
def is_review(r):
    d = r.get("delegate") or {}
    return bool(d.get("mate_of")) or (bool(d.get("serves")) and str(d.get("name") or "").startswith(REVIEW_PREFIX))
def reads_stop(r): return on(r.get("parent_key")) and (is_review(r) or not ((r.get("delegate") or {}).get("serves")))
def _set(monitor, r, state, now, **fields):
    d = r["delegate"] = dict(r.get("delegate") or {})
    m = {**(d.get("mate") or {}), "state": state, "at": now, **fields}
    d["mate"] = m
    if monitor is not None: monitor.note(r["child_key"], mate=m)
    return m
def _owner_is_here(key, now):
    try:
        from . import human
        return bool(human.typed(key, now - OWNER_HERE))
    except Exception: return False
def _events_of(child):
    try: return list(child.events) if child is not None else []
    except (AttributeError, TypeError): return []
def _last_ask(events): return next((i for i in range(len(events) - 1, -1, -1) if events[i].get("kind") == "user" and not LOOP_TALK_RE.match(str(events[i].get("text") or ""))), -1)
def _job_since(was, ids, now): return was["job_since"] if was.get("job_since") and set(ids) & set(was.get("job_ids") or ()) else now
def _on_an_order(events):
    i = _last_ask(events)
    return i >= 0 and any(e.get("kind") == "user" for e in events[:i]) and bool(HALT_RE.search(str(events[i].get("text") or "")[:200]))
def _asked_since_report(events, report):
    head, ask = str(report).strip()[:80], _last_ask(events)
    return ask >= 0 and bool(head) and not any(e.get("kind") in ("text", "result") and head in str(e.get("text") or "") for e in events[ask + 1:])
def _says_it_waits(report):
    from . import signoff
    text = str(report)
    lines = [g.group(0) for g in ANY_TICK_RE.finditer(text)] if signoff.has_ticks(text) else text.splitlines()
    return next((ln.strip() for ln in lines if WAITS_ON_SENDER_RE.search(ln)), "")
def question_of(report):
    got = QUESTION_RE.search(str(report or "")) or OWNERS_CALL_RE.search(str(report or ""))
    return (got.group(1).strip() if got and got.lastindex else got.group(0).strip(" *-#")) if got else ""
def _consecutive_errors(child):
    n = 0
    for ev in reversed(_events_of(child)):
        if not (ev.get("ephemeral") or ev.get("parent")) and ev.get("kind") == "result":
            if ev.get("is_error") and not ev.get("interrupted"): n += 1
            else: break
    return n
def _say(key, project, text):
    from . import agent as A, brief_schema
    d = (A._children().get(key) or {}).get("delegate") or {}
    try:
        tail = brief_schema.send_tail(d.get("not_yours")) or ""
    except Exception:
        tail = ""
    got = A._send({"project": [project], "key": [key]}, {"token": A.TOKEN, "priority": True, "prompt": text + tail, "_program": True})
    if isinstance(got, dict) and got.get("memory_wait"):
        return True, "memory wait"
    return (False, str(got["error"])[:200]) if isinstance(got, dict) and got.get("error") else ((False, str(got)[:200]) if isinstance(got, tuple) else (True, ""))
def _mail(r, kind, text, outcome="unknown", now=None, tag=None, scope=None, once=False):
    from .completion_outbox import Outbox
    d = r.get("delegate") or {}
    if once:
        tag = f"{tag or kind}-{hashlib.sha256(str(text).encode()).hexdigest()[:16]}"
    Outbox().enqueue(project=r["project"], parent_key=r["parent_key"], parent_sid=r.get("parent_sid") or "",
                     attempt_id=f"{scope or r['child_key']}:mate:{tag or d.get('reported') or (d.get('mate') or {}).get('at')}:{kind}",
                     outcome=outcome, summary=text, source="delegate:" + (scope or r["child_key"]), wake=True)
    _log(r, "mail-" + kind, text[:200], now=now)
def _report(r):
    from . import agent as A, delegation
    with A._SLOCK:
        child = A._SESSIONS.get(r["child_key"])
    raw = str(r.get("last_text") or ""); raw = str((r.get("delegate") or {}).get("report_text") or raw) if delegation.QUIET.match(raw) else raw
    return (delegation.real_report(child, raw) if child is not None else raw), child
def _commit_exists(sha, cwd):
    for where in dict.fromkeys((str(cwd), str(ROOT))):
        got = _git(where, "cat-file", "-t", sha)
        if got is not None and got.returncode == 0:
            return got.stdout.strip() == "commit"
    return False
def commits_named(report, cwd): return {s for s in dict.fromkeys(SHA_RE.findall(_UUID_RE.sub(" ", _PANE_ID_RE.sub(" ", str(report))))) if _commit_exists(s, cwd)}
def commits_since_ask(child):
    from . import delegation
    events = _events_of(child)
    return list(dict.fromkeys(m.group(1) for e in events[_last_ask(events) + 1:] if e.get("kind") == "tool_result" for m in delegation.COMMIT_RE.finditer(str(e.get("text") or ""))))
def commits_of(report, child, named=None): return (commits_named(report, getattr(child, "cwd", None) or ROOT) if named is None else set(named)) | set(commits_since_ask(child))
def own_commits(r, report=None, child=None):
    if report is None:
        report, child = _report(r)
    return commits_of(report, child)
def check_dir(report, cwd, r=None):
    wt = ((r or {}).get("delegate") or {}).get("worktree")         # a --worktree worker: its checkout, never main
    if wt and Path(wt).is_dir(): return wt
    if Path(cwd).resolve() != ROOT.resolve(): return cwd
    got = _git(ROOT, "worktree", "list", "--porcelain")
    if got is None:
        return cwd
    hits, path = set(), None
    for line in (got.stdout or "").splitlines():
        if line.startswith("worktree "):
            path = line[9:]
        elif line.startswith("branch refs/heads/") and path and Path(path).resolve() != ROOT.resolve() and Path(path).is_dir() and re.search(r"(?<![\w./-])" + re.escape(line[18:]) + r"(?![\w/-])", str(report)):
            hits.add(path)
    return hits.pop() if len(hits) == 1 else cwd
def _primary_evidence(r, report=None, child=None):
    if report is None:
        report, child = _report(r)
    d, lines = r.get("delegate") or {}, []
    v = d.get("verified") or {}
    if v and v.get("cmd"):
        lines.append(f"Check: {'PASSED' if v.get('ok') else 'FAILED'} (rc {v.get('rc')}, {v.get('secs')}s) `{v.get('cmd')}`")
        if str(v.get("out") or "").strip():
            lines.append("Check output tail:\n" + str(v["out"]).strip()[-400:])
    shas = sorted(own_commits(r, report, child))
    if shas:
        lines.append("Commits: " + ", ".join(shas[:6]))
        got = _git(getattr(child, "cwd", None) or ROOT, "show", "--stat", "--format=", shas[-1], timeout=15)
        if got and got.returncode == 0 and (got.stdout or "").strip():
            lines.append("Diff stat (" + shas[-1][:9] + "):\n" + "\n".join(got.stdout.strip().splitlines()[:20]))
    if str(report or "").strip():
        lines.append(f"Final message (`delegate.py read {r['child_key']}`):\n{str(report).strip()[:2500]}")
    return "\n\n".join(lines)
def _finish_mail(r, kind, now, how, outcome="success"):
    report, child = _report(r)
    name = (r.get("delegate") or {}).get("name") or r["child_key"]
    _mail(r, kind, f'WORKER FINISHED ({how}): "{name}" ({r["child_key"]})\n\n{_primary_evidence(r, report, child)}', outcome=outcome, now=now, tag=kind, once=True)
    if kind == "cleared": _kb_record(r, how)
def _kb_record(r, how):
    """A cleared worker on a project with a KB.md: one run row in its kb/experiments.jsonl and a kb_epoch bump, so every pane's
    next turn sees it (tools/kb.py). Never fails the mail."""
    d = r.get("delegate") or {}
    slug = d.get("project") or r.get("project")
    if not re.fullmatch(r"[a-z0-9_-]+", str(slug or "")) or not (ROOT / "projects" / slug / "KB.md").is_file(): return
    try:
        import kb
        sha = ",".join(sorted(own_commits(r)))[:80] or None
        (f := ROOT / "projects" / slug / "kb" / "experiments.jsonl").parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"exp_id": "worker:" + r["child_key"], "slug": slug, "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": "worker", "git_sha": sha,
                                 "verdict": "CLEARED", "hypothesis": str(d.get("name") or "")[:120], "interpretation": str(how)[:200], "is_best": False}) + "\n")
        kb.bump(f"worker cleared on {slug}: {d.get('name')} ({how})", root=ROOT)
        kb.sync_kb(slug, root=ROOT)
    except Exception as e: print(f"[mate] kb record {r.get('child_key')}: {e}")
def verdict_of(text):
    from . import signoff
    got = signoff.verdict_of(text)
    return "" if not got else ("pass" if got in (signoff.CLEAN_VERDICT, "pass", "clean") else "fail")
def _guest_of_worker(r):
    try:
        import guests
        d = r.get("delegate") or {}
        return d.get("guest") or guests.owner_of(r.get("child_key")) or guests.owner_of(r.get("parent_key")) or None
    except Exception:
        return None
def _diff_stats(r, report=None, child=None):
    if report is None: report, child = _report(r)
    shas = sorted(own_commits(r, report, child))[-20:]
    if not shas: return {}
    got = _git(check_dir(report, getattr(child, "cwd", None) or ROOT, r), "show", "--numstat", "--summary", "--format=", *shas, timeout=15)
    if not got or got.returncode != 0: return {}
    files, deleted = {}, []
    for ln in (got.stdout or "").splitlines():
        if "\t" in ln:
            parts = ln.split("\t")
            if len(parts) == 3:
                a, b, f = parts
                files[f] = files.get(f, 0) + (int(a) if a.isdigit() else 0) + (int(b) if b.isdigit() else 0)
        elif ln.startswith(" delete mode "): deleted.append(ln.split(None, 3)[-1].strip())
        elif ln.startswith(" rename "): deleted.append(ln[8:].split("=>", 1)[0].strip().strip("{"))
    return {"files": files, "deleted": deleted}
def _review_why(r, report=None, child=None):
    from . import task
    d = r.get("delegate") or {}
    if str(d.get("care") or "").lower() == "standard": return ""
    try:
        from . import project_choke as PC
        ch = PC.choke_for(r.get("parent_key"), project=d.get("project") or r.get("project"))
        if ch and ch["gear"] in ("orange", "red"): return ""
    except Exception: pass
    early = task.review_reason(d)
    return early or task.review_reason(d, _diff_stats(r, report, child))
def _review_model_args(r=None, why=""):
    try:
        from . import project_choke as PC
        ch = PC.choke_for((r or {}).get("parent_key"), project=((r or {}).get("delegate") or {}).get("project") or (r or {}).get("project"))
        if ch:
            if ch["gear"] in ("orange", "red"): return ""
            if ch["ringfence_scarce"] or ch["gear"] in ("green", "yellow"):
                eff = "medium" if ch["gear"] == "green" else "low"
                return ["--model", "google:gemini-4-neon", "--effort", eff, "--why", f"project-choke review (Neon {eff}; scarce ring-fenced)"]
    except Exception: pass
    try:
        from . import provider_status, providers
        provs = provider_status.snapshot().get("providers") or {}
        ok = lambda p: (provs.get(p) or {}).get("status") in ("active", "stale")
        g_3p_ok = ok("google") and providers.get_adapter("google").weekly_reserve_status(90, time.time(), model="google:claude-opus-5-5") is None
        w_mod = str(((r or {}).get("delegate") or {}).get("model") or "").lower()
        opus_built = any(t in w_mod for t in ("opus", "claude"))
        why_l = str(why or "").lower()
        high_stakes = "care=careful" in why_l or "core/security" in why_l or str(((r or {}).get("delegate") or {}).get("care") or "").lower() == "careful"
        neon_cands = [
            ("google3p", ["--model", "google:claude-opus-5-5", "--effort", "high", "--why", "cross-model blind review (Opus 5.5 on Neon)"]),
            ("anthropic", ["--model", "opus", "--effort", "high", "--why", "cross-model blind review (Opus 5.5 on Neon)"]),
            ("google", ["--model", "google:gemini-4-neon", "--effort", "high", "--why", "frontier blind review (Neon)"]),
        ]
        if not high_stakes:
            neon_cands[1], neon_cands[2] = neon_cands[2], neon_cands[1]
        cands = (
            [("google", ["--model", "google:gemini-4-neon", "--effort", "high", "--why", "cross-model blind review (Neon on Opus)"]),
             ("google3p", ["--model", "google:claude-opus-5-5", "--effort", "high", "--why", "frontier blind review (Opus 5.5 via agy)"]),
             ("anthropic", ["--model", "opus", "--effort", "high", "--why", "frontier blind review (Opus 5.5)"])]
            if opus_built else neon_cands
        )
        for tag, args in cands:
            if (tag == "google3p" and g_3p_ok) or (tag != "google3p" and ok(tag)): return args
    except Exception:
        pass
    return []
def _start_cmd(r, model_args=None):
    gid = _guest_of_worker(r)
    margs = _review_model_args(r) if model_args is None else model_args
    return [sys.executable, str(WORKBENCH / "delegate.py"), "--parent", r["parent_key"], "--project", r["project"], "start",
            "--name", (REVIEW_PREFIX + str(r["delegate"].get("name") or r["child_key"]))[:80], "--serves", r["child_key"],
            "--kind", "review", "--care", "standard", *(margs if isinstance(margs, list) else []), *(["--guest", gid] if gid else []), "--local", "--brief-file", "-"]
def _review_brief(r, report, child, why=""):
    from . import signoff
    d = r["delegate"]
    return "\n".join([f"# Blind review: {d.get('name')}", "Judge the work, not the worker; do not read its transcript; change no code.",
                      *([f"Trigger: {why}"] if why else []),
                      "Verify against REAL behavior, not mocked unit tests alone: grep all callers for deleted/renamed symbols, inspect silent except-blocks & live imports; check whether the diff weakened, skipped, or deleted existing tests, gates, or ratchets vs `main` (loosening a check to pass is IMPACTFUL); for UI/CSS/JS inspect a real Chromium screenshot (Playwright) for clipping/overlap; for ML/quant check leakage, units, and eval alignment.",
                      "## What was asked", _asked(r)[:12000], "## What landed",
                      "Commits: " + (", ".join(sorted(own_commits(r, report, child))) or "none named"), f"Worker pane: {r['child_key']}",
                      REVIEW_BAR, f"End with one line `Verdict: {signoff.CLEAN_VERDICT}` or `Verdict: <the impactful problem>`."])
def _asked(r):
    """The worker's whole brief: its first message on disk (the registry keeps 600 chars), else the registry's."""
    try:
        with open(_state_dir() / f"{r['child_key']}.jsonl", encoding="utf-8", errors="replace") as f:
            for _, ln in zip(range(50), f):
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("kind") == "user":
                    return str(e.get("text") or "")
    except OSError:
        pass
    return str((r.get("delegate") or {}).get("brief") or "")
def _send_later(monitor, r, kind, text, why, now, **fields):
    _set(monitor, r, "send", now, kind=kind, text=text[:SEND_CHARS + 400], why=str(why)[:200], **fields)
    _log(r, "send-" + kind, why, now=now)
def take(r, ev, child, facts, monitor=None, now=None):
    if not on(r.get("parent_key")): return False
    now, status = time.time() if now is None else now, ev["status"]
    if is_review(r): return True
    if (r.get("delegate") or {}).get("serves"): return False
    if status == "limited":
        _set(monitor, r, "limited", now, why="usage limit")
        return True
    was, consec_err = (r.get("delegate") or {}).get("mate") or {}, _consecutive_errors(child)
    if status in ("idle", "stalled", "dead") and (consec_err or facts.get("is_error")):
        errs = max(int(was.get("error_sends") or 0), consec_err - 1 if consec_err else 0)
        if errs >= MAX_ERROR_SENDS:
            _set(monitor, r, "stuck", now, why=f"stopped after {errs} consecutive errors")
            _finish_mail(r, "stuck", now, f"stuck after {errs} errors", outcome="failure")
            return True
        _send_later(monitor, r, "wake", f"Your last turn ended with an error ({status}). Carry on with the task.", status, now, error_sends=errs + 1)
        return True
    if status in ("stalled", "dead"):
        _send_later(monitor, r, "wake", f"The Workbench shows you as {status}. Carry on with the task.", status, now)
        return True
    if status != "idle": return False
    report, events = str(facts.get("report") or ""), _events_of(child)
    if facts.get("held"):
        _send_later(monitor, r, "back", f"Autoreload holds your changes back: {facts['held']}. Fix them and report again.", "held files", now)
        return True
    if _on_an_order(events) or (_says_it_waits(report) and not commits_of(report, child)):
        _set(monitor, r, "paused", now, why="waiting on sender")
        return False
    if facts.get("still"):
        jids = list(facts.get("job_ids") or ())
        _set(monitor, r, "job", now, why="left running", left="; ".join(facts.get("left") or ())[:300], job_ids=jids, job_since=_job_since(was, jids, now))
        return True
    if (q := question_of(report)):
        _set(monitor, r, "asked", now, why=q[:200])
        return False
    _set(monitor, r, "gates", now, report=facts.get("key"), clean_at=now, stop_at=now, sends=0, helper=None, rounds=int(was.get("rounds") or 0))
    return True
def _do_send(monitor, r, m, now):
    if now - _PACE["wake"] < WAKE_PACE: return
    sends = int(m.get("sends") or 0)
    if sends >= MAX_SENDS:
        _set(monitor, r, "stuck", now, why=f"no progress after {sends} sends")
        _finish_mail(r, "stuck", now, f"stuck after {sends} sends", outcome="failure")
        return
    ok, why = _say(r["child_key"], r["project"], m.get("text") or "Carry on with the task.")
    if ok:
        _PACE["wake"] = now
        _set(monitor, r, "back", now, sends=sends + 1)
    else:
        _set(monitor, r, "stuck", now, why=f"send failed: {why}")
        _finish_mail(r, "stuck", now, f"send failed: {why}", outcome="failure")
def _gates(monitor, r, m, now):
    from . import task
    d = r["delegate"]
    if task.check_of(d): _verify(monitor, r, m, now)
    elif (why := _review_why(r)): _start_review(monitor, r, m, now, why=why)
    else:
        _set(monitor, r, "cleared", now, why="auto-skipped review")
        _finish_mail(r, "cleared", now, "auto-skipped review", outcome="success")
def _verify(monitor, r, m, now):
    from . import task
    d, key, v = r["delegate"], r["child_key"], (r["delegate"].get("verified") or {})
    since = max(float(m.get("stop_at") or 0), float(m.get("clean_at") or m.get("at") or 0))
    if v and float(v.get("at") or 0) - float(v.get("secs") or 0) >= since and not (_VERIFYING.get(key) and _VERIFYING[key].is_alive()):
        _VERIFYING.pop(key, None)
        if not v.get("ok"):           # counted across stops (take() keeps it): the 2nd failed Check ends the loop, never a send-back forever
            if (fails := int(m.get("check_fails") or 0) + 1) >= 2:
                _set(monitor, r, "stuck", now, why=f"Check failed {fails}x (rc {v.get('rc')})", check_fails=fails)
                return _finish_mail(r, "stuck", now, f"Check failed {fails} times", outcome="failure")
            _send_later(monitor, r, "back", f"Your brief's check failed (rc {v.get('rc')}): `{v.get('cmd')}`\n{str(v.get('out') or '')[-800:]}\nFix it and report again.", f"check rc {v.get('rc')}", now, check_fails=fails)
            return
        if (why := _review_why(r)):
            _start_review(monitor, r, _set(monitor, r, "wait_review", now, verified_at=v.get("at"), review_why=why, check_fails=0), now, why=why)
            return
        _set(monitor, r, "cleared", now, why="check passed", verified_at=v.get("at"), check_fails=0)
        _finish_mail(r, "cleared", now, "Check passed", outcome="success")
        return
    if _VERIFYING.get(key) and _VERIFYING[key].is_alive():
        if m.get("state") != "verifying": _set(monitor, r, "verifying", m.get("at") or now)
        return
    report, child = _report(r)
    cwd = check_dir(report, getattr(child, "cwd", None) or ROOT, r)
    with _VERIFY_L:
        if _VERIFYING.get(key) and _VERIFYING[key].is_alive(): return
        th = None
        def _run_verify():
            try: monitor.note(key, verified=task.verify(d, cwd))
            finally:
                with _VERIFY_L:
                    if _VERIFYING.get(key) is th: _VERIFYING.pop(key, None)
        th = threading.Thread(target=_run_verify, daemon=True, name=f"verify-{key}")
        _VERIFYING[key] = th
        th.start()
    _set(monitor, r, "verifying", now)
def _start_review(monitor, r, m, now, why=None):
    why = why or m.get("review_why") or ""
    margs = _review_model_args(r, why=why)
    if margs == "":
        _set(monitor, r, "cleared", now, why="skipped review (project choke)")
        _finish_mail(r, "cleared", now, "skipped review (project choke)", outcome="success")
        return
    used = int(m.get("rounds") or 0)
    if used >= MAX_ROUNDS:
        _set(monitor, r, "cleared", now, why=f"review cap ({used})")
        _finish_mail(r, "cleared", now, f"review cap ({used} rounds)", outcome="unknown")
        return
    since = float(m.get("clean_at") or m.get("stop_at") or 0)
    with monitor.lock:
        helper = next((x["child_key"] for x in monitor.records.values()
                       if (x.get("delegate") or {}).get("serves") == r["child_key"] and is_review(x)
                       and not x.get("cancelled") and not (x.get("delegate") or {}).get("mate_of")
                       and float(x.get("created") or 0) >= since), None)
        if not helper and sum(1 for x in monitor.records.values() if ((x.get("delegate") or {}).get("mate") or {}).get("state") == "review") >= MAX_REVIEWS: return
    if not helper:
        report, child = _report(r)
        from . import delegation
        env = {**{k: v for k, v in os.environ.items() if k != "WB_AGENT_KEY"}, "WB_SERVER": delegation.server_url(), "WB_PROJECT": r["project"]}
        try:
            got = subprocess.run(_start_cmd(r, margs), input=_review_brief(r, report, child, why=why), capture_output=True, text=True, timeout=180, env=env, cwd=str(ROOT), creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as e:
            _log(r, "review-not-started", str(e), now=now)
            return
        for ln in got.stdout.splitlines():
            if not ln.strip().startswith("{"): continue
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict) and obj.get("worker"):
                    helper = obj["worker"]; break
            except ValueError: continue
    if helper:
        if monitor.get(helper): monitor.note(helper, mate_of=r["child_key"])
        _log(r, "review-started", f"{helper} ({why or 'blind review'})", now=now)
        _set(monitor, r, "review", now, helper=helper, rounds=used + 1, asked_verdict=0, review_why=why)
def _read_review(monitor, r, m, now):
    helper = monitor.get(m.get("helper") or "")
    if helper is None or helper.get("cancelled"):
        _set(monitor, r, "wait_review", now, helper=None)
        return
    if helper.get("status") in ("registered", "running", "limited"): return
    text = _report(helper)[0]
    verdict = verdict_of(text)
    if not verdict:
        asked = int(m.get("asked_verdict") or 0)
        if asked >= ASK_VERDICT:
            _set(monitor, r, "cleared", now, why="review gave no verdict", helper=None)
            _finish_mail(r, "cleared", now, "blind review gave no verdict", outcome="unknown")
        elif now - float(m.get("verdict_asked") or 0) >= WAKE_GAP and _say(m["helper"], r["project"], "Your report has no Verdict line. End with `Verdict: no material problems` or `Verdict: <problem>`.")[0]:
            _set(monitor, r, "review", m.get("at") or now, asked_verdict=asked + 1, verdict_asked=now)
        return
    if verdict == "pass" or int(m.get("rounds") or 0) >= MAX_ROUNDS:
        why = "blind review passed" if verdict == "pass" else f"blind review findings (round cap): {text[:400]}"
        _set(monitor, r, "cleared", now, why=why[:200], helper=None)
        _finish_mail(r, "cleared", now, why, outcome="success" if verdict == "pass" else "unknown")
        return
    _send_later(monitor, r, "back", "A blind review found this. Fix what is real; if a finding is wrong, say why.\n\n" + text[:SEND_CHARS], "review failed", now, helper=None)
def _limited(monitor, r, m, now):
    if r.get("status") != "limited": _set(monitor, r, "dropped", now, why="limit passed")
    elif now - (m.get("at") or now) > LIMIT_WAIT: _send_later(monitor, r, "wake", "The usage limit should have reset. Carry on with the task.", "limited past reset", now)
def _job(monitor, r, m, now):
    from . import leases
    if r.get("status") == "running": return
    if leases.on():
        lease = (r.get("delegate") or {}).get("lease") or {}
        if lease.get("told") and r.get("status") not in ("registered", "stalled"): _set(monitor, r, "stuck", now, why=("lease told: " + str(lease.get("why") or lease.get("kind") or ""))[:200])
        return
    if now - float(m.get("job_since") or m.get("at") or now) > JOB_WAIT:
        _set(monitor, r, "stuck", now, why=f"waited on job: {m.get('left')}")
        _finish_mail(r, "stuck", now, f"job left running: {m.get('left')}", outcome="failure")
def sweep(monitor, now=None):
    with monitor.lock:
        rows = [dict(r) for r in monitor.records.values() if ((r.get("delegate") or {}).get("mate") or {}).get("state") in OPEN]
    handlers = {"send": _do_send, "job": _job, "gates": _gates, "verifying": _verify, "wait_review": _start_review, "review": _read_review, "limited": _limited}
    for r in sorted(rows, key=lambda x: (x["delegate"]["mate"].get("clean_at") or x["delegate"]["mate"].get("at") or 0)):
        at, m = time.time() if now is None else now, r["delegate"]["mate"]
        if at - (m.get("at") or 0) < SETTLE and now is None: continue
        if r.get("cancelled"):
            _set(monitor, r, "dropped", at, why="cancelled", helper=None)
            continue
        try: handlers[m["state"]](monitor, r, m, at)
        except Exception as e: print(f"[mate] {r.get('child_key')} {m['state']}: {e}")
def tick(monitor, now=None):
    from . import agent as A
    if not A._resume_at._own(): return False
    with monitor.lock:
        has_open = any(((r.get("delegate") or {}).get("mate") or {}).get("state") in OPEN for r in monitor.records.values())
    if not has_open or not _BUSY.acquire(blocking=False): return False
    def run():
        try: sweep(monitor, now)
        except Exception as e: print(f"[mate] sweep: {e}")
        finally: _BUSY.release()
    threading.Thread(target=run, name="mate-sweep", daemon=True).start()
    return True
def status(monitor, pane):
    with monitor.lock:
        states = {}
        for r in monitor.records.values():
            s = ((r.get("delegate") or {}).get("mate") or {}).get("state")
            if r.get("parent_key") == pane and s in OPEN:
                states[s] = states.get(s, 0) + 1
    return {"on": on(pane), "open": states, "log": log_rows(time.time() - 3600)[-12:]}

ROUTES = {"/api/agent/mate/status": lambda q: status(sys.modules["panes.agent"]._children(), (q.get("pane") or [""])[0])}
