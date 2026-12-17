"""Hand a task to a worker pane so the agent the owner talks to stays free."""
import argparse, copy, hashlib, json, math, os, re, secrets, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from panes.child_agents import Client, active, unix_endpoint  # noqa: E402
from panes import providers, worker_cap  # noqa: E402

PROVIDERS = {"openai:": "openai", "gpt-": "openai", "codex": "openai", "google:": "google", "gemini-": "google", "gemini_": "google", "agy:": "google", "local:": "local"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LOCAL, TIMEOUT, _CLI, HOLD_AT, RESET_SLACK, ROUTE_ROOM_FRESH_S, TELL_WAIT_S, ANCESTORS = "http://127.0.0.1:8380", 120, False, 97.0, 60, 60, 10.0, 3
HELD = Path(os.environ.get("WB_DELEGATE_HELD") or Path.home() / ".claude" / "workbench-agent" / "delegate-held")
SHELLS = {"bash", "sh", "dash", "zsh", "fish", "ksh", "pwsh", "powershell", "powershell.exe", "pwsh.exe", "cmd.exe", "bash.exe"}
LAUNCH_ENV_DROP = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "WB_AGENT_KEY")
JOB_KEYS = ("name", "brief", "brief_file", "kind", "model", "why", "effort", "mode", "estimate", "keep", "serves", "guest", "care", "worktree")
JOB_FLAGS = ("model", "why", "effort", "mode", "estimate", "keep", "billing", "serves", "guest", "local", "no_eta", "care", "worktree")
ROUTE_FLAGS = ("guest", "local", "serves", "keep")
BRIEF_SHAPE = "Write a clear brief (goal, key files/facts, done-criterion). Optional headers:\n  Check: <command>\n  Work: careful|ml|security|taste"
def _provider(model, default="google"):
    m = str(model or "").strip().lower()
    return default if not m else next((p for prefix, p in PROVIDERS.items() if m.startswith(prefix)), "anthropic")
def _token():
    try: return (HERE / ".remote-token").read_text(encoding="utf-8").strip()
    except OSError: return ""
def _parent(args):
    parent = args.parent or os.environ.get("WB_AGENT_KEY", "")
    if not parent: sys.exit("delegate: no parent pane. Run inside a Workbench agent pane ($WB_AGENT_KEY) or pass --parent.")
    return parent
def _endpoint(args):
    if not args.server and os.environ.get("WB_DOOR_SOCK"): return unix_endpoint(os.environ["WB_DOOR_SOCK"])
    url = args.server or os.environ.get("WB_SERVER") or LOCAL
    if args.server or url.rstrip("/") == LOCAL: return url
    try:
        Client(url, "workspace", _token()).request("/api/agent/live")
        return url
    except RuntimeError: return url
    except (OSError, ValueError) as e:
        print(f"delegate: {url} does not answer ({e.__class__.__name__}); using {LOCAL}", file=sys.stderr)
        return LOCAL
def _pane_state(c, parent):
    seen = c.__dict__.setdefault("_pane_states", {})
    if parent not in seen: seen[parent] = c.request("/api/agent/state", parent, history=0)
    return seen[parent]
def _child_rows(c, key):
    seen = c.__dict__.setdefault("_child_rows", {})
    if key not in seen:
        seen[key] = (c.request("/api/agent/children", child=key, slim="1") or {}).get("children") or []
    return seen[key]
def _client(args, parent):
    endpoint, project = _endpoint(args), args.project or os.environ.get("WB_PROJECT") or ""
    if not project:
        live = (Client(endpoint, "workspace", _token(), timeout=TIMEOUT).request("/api/agent/live") or {}).get("agents") or []
        project = next((s["project"] for s in live if isinstance(s, dict) and s.get("key") == parent and s.get("project")), "workspace")
    return Client(endpoint, project, _token(), timeout=TIMEOUT)
def duration(text):
    t = str(text or "").strip().lower().replace(" ", "")
    if re.fullmatch(r"\d+(?:\.\d+)?", t):
        seconds = float(t) * 60
    else:
        parts = re.findall(r"(\d+(?:\.\d+)?)(h|m|s)", t)
        if not parts or "".join(n + u for n, u in parts) != t:
            raise ValueError(f"cannot read the estimate {text!r}; write it like 20m, 1h or 1h30m")
        seconds = sum(float(n) * {"h": 3600, "m": 60, "s": 1}[u] for n, u in parts)
    if seconds <= 0: raise ValueError("the estimate must be more than zero")
    return seconds
def _minutes(seconds): return f"{round(seconds / 60)} min"
def _clock(t): return time.strftime("%H:%M", time.localtime(t))
def _brief(args):
    if args.brief_file == "-": return sys.stdin.read()
    return Path(args.brief_file).read_text(encoding="utf-8") if args.brief_file else (args.brief or "")
def _meter(now=None):
    now = time.time() if now is None else now
    try:
        from panes._agent import pacer
        r = pacer._from_samples()
        if r and r.get("s") is not None and r.get("sr") and now - (r.get("t") or 0) <= pacer.MAX_AGE_S and float(r["sr"]) > now:
            return float(r["s"]), float(r["sr"])
    except Exception: pass
    try:
        from panes import _meter
        ses = _meter.fetch_limits().get("session") or {}
        if ses.get("pct") is not None and ses.get("resets_at"): return float(ses["pct"]), float(ses["resets_at"])
    except Exception: pass
    return None
def _hold(args, parent, project, jobs, reset):
    import bg
    from panes import parked
    taken = []
    for j in jobs:
        if j.parked:
            item = parked.get(j.parked, parent=parent)
            if item is None: sys.exit(f"delegate: no queued brief of this pane matches {j.parked!r}")
            j.name, j.kind, j.brief, j.brief_file = j.name or item["name"], j.kind or item.get("kind"), item["brief"], None
            taken.append(item["id"])
        elif j.brief_file:
            j.brief, j.brief_file = _brief(j), None
        if not j.name or len((j.brief or "").strip()) < 40:
            sys.exit("delegate: a held start needs a name and the whole brief (goal, context, done-criteria)")
    HELD.mkdir(parents=True, exist_ok=True)
    batch = HELD / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.json"
    keys = ("name", "brief", "kind", "model", "why", "effort", "mode", "estimate", "keep", "serves", "guest", "care", "worktree")
    batch.write_text(json.dumps([{k: getattr(j, k) for k in keys if getattr(j, k, None)} for j in jobs], indent=1), encoding="utf-8")
    cmd = [sys.executable, str(Path(__file__).resolve()), "--parent", parent, "--project", project,
           *(["--server", args.server] if args.server else []), "start", "--batch", str(batch), "--not-before", str(int(reset + RESET_SLACK))]
    try: pid, log = bg.start(cmd, log=batch.with_suffix(".log"))
    except Exception:
        batch.unlink(missing_ok=True)
        raise
    for i in taken: parked.remove(i)
    print(f"Held {', '.join(f'\"{j.name}\"' for j in jobs)}: starts at {_clock(reset + RESET_SLACK)} (job {pid}, log {log}).")
def _jobs(args):
    if args.batch:
        if args.name or args.brief or args.brief_file or args.parked:
            sys.exit("delegate: --batch takes the names and briefs from the file; drop --name/--brief/--brief-file")
        try:
            text = Path(args.batch).read_text(encoding="utf-8")
            rows = json.loads(text) if text.lstrip().startswith("[") else [json.loads(x) for x in text.splitlines() if x.strip() and not x.lstrip().startswith("#")]
        except (OSError, ValueError) as e: sys.exit(f"delegate: cannot read --batch {args.batch}: {e}")
        if not rows or not all(isinstance(r, dict) for r in rows):
            sys.exit("delegate: --batch wants a JSON list (or JSONL) of objects with name and brief_file or brief")
        out = []
        for r in rows:
            bad = set(r) - set(JOB_KEYS)
            if bad: sys.exit(f"delegate: --batch row {r.get('name')!r} has unknown fields {sorted(bad)}")
            j = copy.copy(args)
            for k in JOB_KEYS:
                if r.get(k) is not None: setattr(j, k, r[k])
            if r.get("brief") is not None and r.get("brief_file") is None: j.brief_file = None
            out.append(j)
    else:
        names, files = args.name or [], args.brief_file or []
        if len(names) <= 1 and len(files) <= 1:
            j = copy.copy(args)
            j.name, j.brief_file = (names or [None])[0], (files or [None])[0]
            if j.parked:
                from panes import parked
                item = parked.get(j.parked, parent=_parent(args))
                if item is None: sys.exit(f"delegate: no queued brief of this pane matches {j.parked!r}")
                j.name, j.kind, j.brief, j.brief_file = j.name or item["name"], j.kind or item.get("kind"), item["brief"], None
            try: j.brief, j.brief_file = _brief(j), None
            except OSError as e: sys.exit(f"delegate: cannot read the brief: {e}")
            return [j]
        if len(names) != len(files) or args.brief or args.parked:
            sys.exit("delegate: several workers take one --name per --brief-file (or --batch)")
        out = [copy.copy(args) for _ in names]
        for j, n, f in zip(out, names, files): j.name, j.brief_file = n, f
    for j in out:
        if j.brief_file == "-": sys.exit("delegate: a batch cannot read a brief from stdin; give each a file")
        if not j.name: sys.exit("delegate: every worker in a batch needs a name")
        try: j.brief, j.brief_file = _brief(j), None
        except OSError as e: sys.exit(f"delegate: cannot read the brief of {j.name!r}: {e}")
        j.parked = None
    return out
def _credits_carry(c, args):
    if getattr(args, "billing", None) == "sub": return False
    try: st = c.request("/api/apibilling/status")
    except Exception: return False
    return bool(st.get("api_ok") and (getattr(args, "billing", None) == "api" or st.get("auto")))
def _brief_for_worker(brief, said, route=None):
    from panes import brief_schema, model_routing
    orig_brief = brief
    brief, verdict_lines = brief_schema.add_verdicts(brief, said)
    if verdict_lines: model_routing.alias_decisions(orig_brief, brief)
    base = brief_schema.with_not_yours(brief, brief_schema.not_yours(brief))
    return base, (model_routing.pick(base, **route) if route is not None else None), verdict_lines
def _caller_is_shell():
    try:
        if os.name != "nt": return Path(f"/proc/{os.getppid()}/comm").read_text(encoding="utf-8").strip().lower() in SHELLS
        import psutil
        return psutil.Process(os.getppid()).name().lower() in SHELLS
    except Exception: return False
def _detach_ok():
    flag = os.environ.get("WB_LAPTOP_DETACH")
    if not _CLI or flag == "0" or "unittest" in sys.modules or "pytest" in sys.modules: return False
    return flag == "1" or _caller_is_shell()
def _laptop_checks(j, brief):
    import laptoprun
    from panes import model_routing
    if j.kind and j.kind not in (model_routing.load().get("kinds") or {}):
        sys.exit(f"delegate: unknown kind {j.kind!r}: one of {', '.join(model_routing.load().get('kinds') or {})}")
    if j.model:
        err = laptoprun.refused_model(j.model, j.effort)
        if err: sys.exit(f"laptoprun: refused: {err}")
    if j.model and not str(j.why or "").strip() and model_routing.enforcing():
        try: model_routing.pick(brief, kind=j.kind, model=j.model, effort=j.effort, why=j.why)
        except ValueError as e: sys.exit(f"delegate: {e}")
    hits = laptoprun._vault_hits(brief)
    if hits: sys.exit(f"laptoprun: refused: the brief holds a private value ({', '.join(hits)})")
def _laptop_detach(j, brief, parent, c, soft):
    import laptoprun
    sid = getattr(j, "start_id", None) or start_id(parent, j.name, brief)
    key = f"{os.getpid()}-{time.time():.3f}-{sid}"
    flags = {k: getattr(j, k) for k in ("kind",) + JOB_FLAGS if getattr(j, k, None) not in (None, False)}
    job = {"name": j.name or "task", "brief": brief, "parent": parent, "project": getattr(c, "project", None) or "workspace",
           "server": getattr(c, "endpoint", None) or LOCAL, "soft": bool(soft), "start_id": sid, "inflight": key, "flags": flags}
    d = laptoprun.APPLY / "launch"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{time.strftime('%Y%m%d-%H%M%S')}-{sid}.json"
    f.write_text(json.dumps(job), encoding="utf-8")
    laptoprun._mark_inflight(key, True)
    log = laptoprun.HOME / f"launch-{f.stem}.log"
    env = {k: v for k, v in os.environ.items() if k not in LAUNCH_ENV_DROP}
    try:
        with open(log, "ab") as out:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "laptop-launch", str(f)], cwd=str(HERE.parent), env=env,
                             stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as e:
        laptoprun._mark_inflight(key, False)
        f.unlink(missing_ok=True)
        sys.exit(f"delegate: the laptop launcher did not start: {e}")
    print(f"delegate: \"{(j.name or '?')[:50]}\" -> laptop: launching in background; log: {log}", file=sys.stderr)
    print(json.dumps({"ok": True, "worker": "laptop", "name": (j.name or "task")[:50], "project": job["project"], "starting": True, "start_id": sid, "log": str(log)}))
def _start_laptop_now(j, brief, parent, c, item=None, said=None):
    import laptoprun
    from panes import brief_schema
    try: brief, routed, _ = _brief_for_worker(brief, said, route=dict(kind=j.kind, model=j.model, effort=j.effort, why=j.why))
    except ValueError as e: sys.exit(f"delegate: {e}")
    model = routed.get("model")
    if model: model = providers.get_adapter(_provider(model)).normalize_laptop_model(model)
    print(f"delegate: \"{(j.name or '?')[:50]}\" -> laptop (model {model}, {routed['kind']})", file=sys.stderr)
    laptoprun.start(j.name or "task", brief, parent=parent, project=getattr(c, "project", None), model=model, effort=routed.get("effort"),
                    force=True, not_yours=brief_schema.not_yours(brief), start_id=getattr(j, "start_id", None),
                    **({"inflight_key": j.inflight} if getattr(j, "inflight", None) else {}))
    if item is not None:
        from panes import parked
        parked.remove(item["id"])
def _check_brief(brief, said):
    from panes import brief_schema
    problems, warnings = brief_schema.check(brief, said)
    if problems: sys.exit("delegate: brief refused (panes/brief_schema.py):\n- " + "\n- ".join(problems) + "\n" + BRIEF_SHAPE)
    return warnings
def _start_laptop(j, brief, parent, c, item=None, soft=False):
    said = _owner_said(c, parent)
    for w in _check_brief(brief, said): print("delegate: note: " + w, file=sys.stderr)
    if item is None and _detach_ok():
        _laptop_checks(j, brief)
        _laptop_detach(j, brief, parent, c, soft)
        return True
    _start_laptop_now(j, brief, parent, c, item, said)
    return False
def _route_laptop(args, jobs, c, parent):
    forced = bool(getattr(args, "laptop", False))
    if getattr(args, "local", False) and not forced: return jobs
    soft_ok = not forced and os.environ.get("WB_LAPTOP") != "0" and not args.not_before
    if not forced and os.environ.get("WB_LAPTOP") == "0":
        if not any(re.search(r"^\s*(?:[-*>]\s*)?\**Runs\**:\**\s*laptop\b", (j.brief or ""), re.I | re.M) or j.parked for j in jobs):
            return jobs
    import laptoprun
    rest = []
    for j in jobs:
        brief, item = (j.brief or "").strip(), None
        if j.parked:
            from panes import parked
            item = parked.get(j.parked, parent=parent)
            brief = brief or (item or {}).get("brief", "")
        j.start_id = start_id(parent, j.name, brief)
        try: earlier = laptoprun.same_start(j.start_id)
        except Exception: earlier = None
        if earlier:
            print(f'delegate: "{(j.name or "?")[:50]}" already runs on the laptop ({earlier}): not started again.', file=sys.stderr)
            continue
        declared = bool(re.search(r"^\s*(?:[-*>]\s*)?\**Runs\**:\**\s*laptop\b", brief, re.I | re.M))
        if getattr(j, "serves", None):
            rest.append(j)
            continue
        soft = False
        if not (forced or declared):
            if not (soft_ok and len(brief) >= 40 and not (j.keep or getattr(j, "serves", None)) and (not j.model or providers.get_adapter(_provider(j.model)).caps.supports_laptop_route)):
                rest.append(j)
                continue
            try:
                ok, why = laptoprun.default_route(brief, busy=laptoprun.LAPTOP_FIRST)
                if ok:
                    room = laptoprun.room(fresh=ROUTE_ROOM_FRESH_S)
                    ok, why = room["slots"] > 0, laptoprun.room_line(room)
            except Exception as e: ok, why = False, f"laptop unreadable ({e})"
            print(f"delegate: \"{(j.name or '?')[:50]}\" -> {'laptop' if ok else 'local'}: {why}", file=sys.stderr)
            if not ok:
                rest.append(j)
                continue
            soft = True
        try:
            if not _start_laptop(j, brief, parent, c, item, soft=soft): laptoprun.take_slot()
        except SystemExit as e:
            if not soft: raise
            print(f"delegate: laptop start failed, running it here instead: {e.code}", file=sys.stderr)
            rest.append(j)
    return rest
def laptop_launch(args):
    import contextlib, io, laptoprun
    job = json.loads(Path(args.job).read_text(encoding="utf-8"))
    fl = job.get("flags") or {}
    j = argparse.Namespace(name=job["name"], kind=fl.get("kind"), model=fl.get("model"), effort=fl.get("effort"), why=fl.get("why"), start_id=job.get("start_id"), inflight=job.get("inflight"))
    c, t0 = Client(job["server"], job["project"], _token(), timeout=TIMEOUT), time.time()
    try:
        _start_laptop_now(j, job["brief"], job["parent"], c, None, _owner_said(c, job["parent"]))
        print(f"laptop-launch: started in {time.time() - t0:.0f} s")
        return
    except SystemExit as e: why = str(e.code)
    except Exception as e: why = f"{e.__class__.__name__}: {e}"
    finally:
        if job.get("inflight"): laptoprun._mark_inflight(job["inflight"], False)
    print(f"laptop-launch: failed after {time.time() - t0:.0f} s: {why}")
    name = job["name"][:50]
    if job.get("soft"):
        bf = Path(args.job).with_suffix(".brief.md")
        bf.write_text(job["brief"], encoding="utf-8")
        argv = ["--parent", job["parent"], "--project", job["project"], "--server", job["server"], "start", "--local", "--name", name, "--brief-file", str(bf)]
        for k, v in fl.items():
            if k not in ("local", "guest", "serves"): argv += [f"--{k.replace('_', '-')}"] if v is True else [f"--{k.replace('_', '-')}", str(v)]
        buf, code = io.StringIO(), 0
        try:
            with contextlib.redirect_stdout(buf): main(argv)
        except SystemExit as e: code = e.code or 0
        print(buf.getvalue())
        if code:
            laptoprun._mail({"run": f"launch-{job['start_id']}", "parent": job["parent"], "project": job["project"]}, f'Laptop failed for "{name}" ({why[-300:]}) and local fallback failed ({str(code)[-300:]}).', "failure")
        return
    laptoprun._mail({"run": f"launch-{job['start_id']}", "parent": job["parent"], "project": job["project"]}, f'Laptop start of "{name}" failed: {why[-600:]}. Brief: {args.job}', "failure")
def _start_cloud(j, brief, parent, c):
    import cloudrun
    said = _owner_said(c, parent)
    warnings = _check_brief(brief, said)
    brief, routed, _ = _brief_for_worker(brief, said, route=dict(kind=j.kind, model=j.model, effort=j.effort, why=j.why))
    for w in warnings: print("delegate: note: " + w, file=sys.stderr)
    print(f"delegate: cloud run, model {routed['model']} ({routed['kind']})", file=sys.stderr)
    try: cloudrun.start(j.name or "task", brief, model=routed["model"], parent=parent, project=getattr(c, "project", None))
    except SystemExit as e:
        print(f"delegate: cloud start failed, running locally instead: {e.code}", file=sys.stderr)
        return False
    if j.parked:
        from panes import parked
        item = parked.get(j.parked, parent=parent)
        if item is not None: parked.remove(item["id"])
    return True
def _route_cloud(args, jobs, c, parent):
    if getattr(args, "local", False) or args.not_before or os.environ.get("WB_CLOUD") == "0": return jobs
    if (ch := _choke(parent, getattr(c, "project", None))) and ch["ringfence_scarce"]: return jobs
    overflow = os.environ.get("WB_CLOUD_OVERFLOW") == "1"
    prepared, need_credit = [], False
    for j in jobs:
        brief, skip = (j.brief or "").strip(), None
        if j.parked:
            from panes import parked
            item = parked.get(j.parked, parent=parent)
            brief = brief or (item or {}).get("brief", "")
            if (item or {}).get("wait") == "memory" and not overflow:
                skip = "memory_wait"
        if skip is None and j.model and not providers.get_adapter(_provider(j.model)).caps.supports_cloud_route:
            skip = f"--model {j.model} is not a Claude model"
        elif skip is None and len(brief) < 40:
            skip = "brief too short to route"
        elif skip is None and re.search(r"^\s*(?:[-*>]\s*)?\**Runs\**:\**\s*local\b", brief, re.I | re.M):
            skip = "the brief says `Runs: local`"
        elif skip is None and (jch := _choke(parent, getattr(args, "project", None) or getattr(c, "project", None), j.name, brief)) and jch["ringfence_scarce"]:
            skip = f"project choke ring-fences the owner's Claude Pro bucket for {jch['rule_name']}"
        elif skip is None:
            need_credit = True
        prepared.append((j, brief, skip))
    ok = None
    if need_credit:
        import cloudroute, cloudrun
        try: ok = cloudroute.lane_ok(*cloudrun.lane(cloudrun.credit()), overflow=overflow)
        except Exception as e: ok = (False, f"credit unreadable ({e})")
    local = []
    for j, brief, skip in prepared:
        if skip == "memory_wait":
            local.append(j)
            continue
        if skip is not None:
            d = {"where": "local", "why": skip}
        else:
            d = cloudroute.decide(brief, credit_ok=ok)
        print(f"delegate: \"{(j.name or '?')[:50]}\" -> {d['where']}: {d['why']}", file=sys.stderr)
        if d["where"] == "cloud" and _start_cloud(j, brief, parent, c): continue
        local.append(j)
    return local
def _dry_route(brief, model=None, force_local=False):
    import cloudroute, cloudrun, laptoprun
    if force_local: return {"where": "local", "why": "--local"}
    adapter = providers.get_adapter(_provider(model)) if model else None
    laptop_why = None
    if os.environ.get("WB_LAPTOP") != "0":
        if not model or adapter.caps.supports_laptop_route:
            try:
                ok, lwhy = laptoprun.default_route(brief, busy=laptoprun.LAPTOP_FIRST)
                if ok:
                    r = laptoprun.room(fresh=ROUTE_ROOM_FRESH_S)
                    if r.get("slots", 0) > 0:
                        return {"where": laptoprun.NAME, "why": f"{lwhy}; {laptoprun.room_line(r)}"}
                    laptop_why = laptoprun.room_line(r)
                else: laptop_why = lwhy
            except Exception as e: laptop_why = f"laptop unreadable ({e})"
        else: laptop_why = f"--model {model} does not support laptop routing"
    if model and not adapter.caps.supports_cloud_route:
        return {"where": "local", "why": laptop_why or f"--model {model} is not a Claude model"}
    if os.environ.get("WB_CLOUD") == "0":
        return {"where": "local", "why": laptop_why or "WB_CLOUD=0"}
    try: ok = cloudroute.lane_ok(*cloudrun.lane(cloudrun.credit()))
    except Exception as e: ok = (False, f"credit unreadable ({e})")
    return cloudroute.decide(brief, force=None, credit_ok=ok)
def route(args):
    d = _dry_route(_brief(args), model=getattr(args, "model", None), force_local=bool(getattr(args, "local", False)))
    print(f"{d['where']}: {d['why']}")
def _own_for_guest(gid, key):
    import guests
    if gid not in guests.load().get("guests", {}): sys.exit(f"delegate: --guest {gid}: no such guest")
    guests.own_pane(gid, key)
def _guest_of_parked(args):
    if getattr(args, "parked", None):
        from panes import parked
        job = ((parked.get(args.parked, parent=_parent(args)) or {}).get("job") or {})
        for k in ROUTE_FLAGS:
            if job.get(k) and not getattr(args, k, None): setattr(args, k, job[k])
def _infer_guest(args, parent, serves_key=None):
    if getattr(args, "guest", None): return args.guest
    try:
        import guests
        return guests.owner_of(parent) or (guests.owner_of(serves_key) if serves_key else None) or None
    except Exception: return None
def start_id(parent, name, brief):
    return hashlib.sha256("\0".join((str(parent), str(name or "").strip()[:50], str(brief or "").strip())).encode("utf-8")).hexdigest()[:16]
def _claim_queued(jobs, parent):
    try:
        from panes import memqueue
        waiting = worker_cap.queued(parent)
    except Exception: return jobs
    out = []
    for j in jobs:
        if getattr(j, "parked", None) or not getattr(j, "name", None) or getattr(j, "again", False):
            out.append(j)
            continue
        mine = start_id(parent, j.name, j.brief)
        hit = next((q for q in waiting if start_id(parent, q.get("name"), q.get("brief")) == mine), None)
        if hit is None: out.append(j)
        elif hit.get("starting") and time.time() - float(hit["starting"]) < memqueue.STALE_S:
            print(f'delegate: "{j.name}" is already starting from the queue ({hit["id"]}): not started again.', file=sys.stderr)
        else:
            j.parked = hit["id"]
            for k in ROUTE_FLAGS:
                if (hit.get("job") or {}).get(k) and not getattr(j, k, None): setattr(j, k, hit["job"][k])
            if getattr(j, "guest", None): j.local = True
            out.append(j)
    return out
def _same_start(c, parent, sid):
    rows = (c.request("/api/agent/children", parent=parent, slim="1") or {}).get("children") or []
    same = [r for r in rows if (r.get("delegate") or {}).get("start_id") == sid and not r.get("cancelled") and r.get("status") in worker_cap.RUNNING]
    return max(same, key=lambda r: float(r.get("created") or 0)) if same else None
def _got_prompt(c, child):
    try: d = c.request("/api/agent/poll", child, since=0)
    except (RuntimeError, OSError): return True
    return isinstance(d, dict) and any(e.get("kind") == "user" for e in (d.get("events") or []) if isinstance(e, dict))
def _resume_start(c, row, prompt, item, emit):
    child, name, sent = row["child_key"], (row.get("delegate") or {}).get("name") or row["child_key"], False
    if row.get("status") == "registered" and not _got_prompt(c, child):
        c.post(child, prompt)
        sent = True
    if item is not None:
        from panes import parked
        parked.remove(item["id"])
    url = c.endpoint + str(row.get("url") or "")
    emit(json.dumps({"ok": True, "worker": child, "name": name, "project": c.project, "resumed": True, "url": url}))
    emit(f'Already started: "{name}" is worker {child}' + ("; brief sent now" if sent else "") + f". Pane: {url}")
    return row
def _queued_note(refused):
    waits = sum("waits for memory" in m for m in refused)
    capped = len(refused) - waits
    return "; ".join(([f"{capped} queued at the cap of {worker_cap.CAP}"] if capped else []) + ([f"{waits} wait for memory"] if waits else []))
def _cap(c, parent, jobs):
    rows = (c.request("/api/agent/children", parent=parent, slim="1") or {}).get("children") or []
    opened = worker_cap.open_workers(rows, parent)
    eff_cap, ch, spill = worker_cap.CAP, None, None
    try:
        from panes import project_choke as PC
        ch = PC.choke_for(parent, project=getattr(c, "project", None))
        if ch:
            spill = PC.spill_model_for(ch, parent_key=parent)
            eff_cap = max(1, ch["max_workers"]) if spill else min(worker_cap.CAP, ch["max_workers"])
    except Exception: pass
    if ch and not spill and eff_cap <= 0:
        return [], [f"delegate: refused by project choke ({ch['gear'].upper()}): {ch['rule_name']} allows 0 workers on the owner's account ({ch['reason']})."]
    free = max(0, eff_cap - len(opened))
    from panes import memgate, memqueue, parked
    room = memgate.read()
    kinds = ["review" if getattr(j, "serves", None) else "worker" for j in jobs]
    fits = min(free, memgate.fit(room, kinds))
    if len(jobs) <= fits:
        mine = {getattr(j, "parked", None) for j in jobs}
        waiting = [r for r in worker_cap.queued(parent) if r["id"] not in mine]
        if waiting: print(f"delegate: {len(waiting)} queued brief(s) waiting for a slot", file=sys.stderr)
        return jobs, []
    refused, left = [], (room.get("room") or 0) - sum(memgate.size(k)[0] for k in kinds[:fits]) if room["slots"] is not None else 0
    for i, j in enumerate(jobs):
        if i < fits: continue
        item = parked.get(j.parked, parent=parent) if getattr(j, "parked", None) else None
        job = {**((item or {}).get("job") or {}), **{k: getattr(j, k) for k in JOB_FLAGS if getattr(j, k, None) not in (None, False)}}
        if not job.get("serves") and "owner_waits" not in job and _front(c, parent): job["owner_waits"] = True
        if i >= free:
            row, pos = worker_cap.enqueue(j.name, j.brief, parent, c.project, kind=j.kind, item=item, **({"job": job} if job else {}))
            refused.append(worker_cap.refusal(j.name, opened, row, pos, cap=eff_cap))
        else:
            row, _ = worker_cap.enqueue(j.name, j.brief, parent, c.project, kind=j.kind, item=item, wait="memory", job=job, told=time.time())
            refused.append(worker_cap.memory_refusal(j.name, {**room, "why": room.get("why") or memqueue.why_for(room, left, kinds[i])}, row, memqueue.position(row["id"])))
    return jobs[:fits], refused
def _level_gate(args, c, parent):
    from panes import task as _task
    try: got = _pane_state(c, parent)
    except (RuntimeError, OSError): return
    try:
        own = _child_rows(c, parent)
        is_worker = any(x.get("child_key") == parent and x.get("delegate") for x in own)
    except (RuntimeError, OSError): is_worker = got.get("orchestrates") is False and not got.get("ghost")
    no = _task.spawn_refusal(got, parent_is_worker=is_worker, serves=bool(getattr(args, "serves", None)))
    if no: sys.exit("delegate: " + no)
def _check_provider_health(c, args, provider):
    adapter = providers.get_adapter(provider)
    if not adapter.caps.supports_provider_health or os.environ.get("WB_SKIP_PROVIDER_CHECK") == "1" or (adapter.caps.supports_credits_carry and _credits_carry(c, args)): return
    try: st = c.request("/api/provider_status/state")
    except Exception: return
    if isinstance(st, dict) and st.get("active") and ((st.get("providers") or {}).get(provider) or {}).get("status") == "paused":
        info = st["providers"][provider]
        sys.exit(f"delegate: provider {provider!r} is unavailable ({info.get('reason') or info.get('error') or 'paused'}); active: {', '.join(st['active'])}.")
def _make_worktree(name, also=()):
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "task").lower()).strip("-")[:24] or "task"
    tag = f"{slug}-{secrets.token_hex(2)}"
    wt, branch = f"/var/tmp/wt-{tag}", f"wt/{tag}"
    r = subprocess.run([sys.executable, str(HERE.parent / "tools" / "scratch_wt.py"), "add", wt, "--branch", branch, *(["--also", *also] if also else [])], capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
    if r.returncode != 0: sys.exit(f"delegate: --worktree failed: {(r.stderr or r.stdout).strip()[:300]}")
    return wt, branch
def _remove_worktree(wt, branch=None):
    if not wt or not Path(wt).exists(): return
    try:
        subprocess.run(["git", "-C", str(HERE.parent), "worktree", "remove", "--force", str(wt)], capture_output=True, text=True, timeout=30, creationflags=NO_WINDOW)
        if branch: subprocess.run(["git", "-C", str(HERE.parent), "branch", "-D", str(branch)], capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW)
    except Exception: pass
def _worker_project(raw_proj, name, brief):
    if raw_proj and raw_proj != "workspace": return raw_proj
    try:
        import guest_scope
        return guest_scope.infer_worker_project({"project": raw_proj, "delegate": {"name": name or "", "brief": brief or ""}})
    except Exception: return None
def _choke(parent, raw_proj=None, name="", brief="", title=None):
    try:
        from panes import project_choke as PC
        proj = _worker_project(raw_proj, name, brief)
        return PC.choke_for(parent, title=title, project=proj or raw_proj) if (parent or proj or raw_proj) else None
    except Exception: return None
def _event_line():
    try:
        import importlib.util
        mod = sys.modules.get("_wb_event_freeze")
        if mod is None:
            spec = importlib.util.spec_from_file_location("_wb_event_freeze", HERE.parent / "tools" / "githooks" / "event_freeze.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            spec.loader.exec_module(mod)
        return mod.countdown()
    except Exception: return ""
def start(args):
    _guest_of_parked(args)
    if not getattr(args, "guest", None):
        pk = args.parent or os.environ.get("WB_AGENT_KEY", "")
        if pk or getattr(args, "serves", None):
            inferred = _infer_guest(args, pk, serves_key=getattr(args, "serves", None))
            if inferred: args.guest = inferred
    if getattr(args, "guest", None):
        if getattr(args, "cloud", False) or getattr(args, "laptop", False): sys.exit("delegate: --guest needs server: drop --cloud/--laptop")
        args.local = True
    if getattr(args, "cloud", False):
        import cloudrun
        files, brief = args.brief_file or [], args.brief
        if not brief and len(files) == 1:
            try: brief = sys.stdin.read() if files[0] == "-" else Path(files[0]).read_text(encoding="utf-8")
            except OSError as e: sys.exit(f"delegate: cannot read the brief: {e}")
        if not (args.name and len(args.name) == 1 and brief): raise SystemExit("delegate: --cloud takes one --name and one --brief or --brief-file")
        pk = args.parent or os.environ.get("WB_AGENT_KEY") or os.environ.get("WB_PANE_KEY") or ""
        if (ch := _choke(pk, getattr(args, "project", None), args.name[0], brief)) and ch["ringfence_scarce"]:
            sys.exit(f"delegate: refused --cloud: project choke ring-fences the owner's Claude Pro bucket for {ch['rule_name']} (gear {ch['gear']}).")
        cloudrun.start(args.name[0], brief, model=args.model, parent=os.environ.get("WB_PANE_KEY") or "", project=getattr(args, "project", None))
        return
    parent = _parent(args)
    c, jobs = _client(args, parent), _jobs(args)
    _level_gate(args, c, parent)
    jobs = _claim_queued(jobs, parent)
    if not jobs: sys.exit(1)
    jobs = _route_cloud(args, _route_laptop(args, jobs, c, parent), c, parent)
    if not jobs: return
    if args.not_before:
        try: nb = float(args.not_before)
        except ValueError: sys.exit(f"delegate: bad --not-before {args.not_before!r}")
        if not math.isfinite(nb): sys.exit(f"delegate: bad --not-before {args.not_before!r}")
        wait = nb - time.time()
        if wait > 0:
            print(f"delegate: holding until {_clock(nb)} ({wait / 60:.0f} min)", flush=True)
            time.sleep(wait)
    else:
        default = _pane_state(c, parent).get("provider") or "google"
        m = _meter() if any(providers.get_adapter(_provider(j.model) if j.model else default).caps.supports_meter_reset for j in jobs) else None
        if m and m[0] >= HOLD_AT and m[1] > time.time() and not _credits_carry(c, args):
            if args.hold_until_reset:
                _hold(args, parent, c.project, jobs, m[1])
                return
            print(f"delegate: WARNING 5-hour meter at {m[0]:.0f}% (resets {_clock(m[1])}); add --hold-until-reset to wait.", file=sys.stderr)
    jobs, refused = _cap(c, parent, jobs)
    if not jobs: sys.exit("\n".join(refused))
    for msg in refused: print(msg, file=sys.stderr)
    if worker_cap.burn_goal(parent): print(worker_cap.BURN_HINT, file=sys.stderr)
    if len(jobs) == 1:
        start_one(jobs[0], parent, c)
        if refused:
            print(f"Started 1 of {1 + len(refused)} workers; {_queued_note(refused)}.")
            sys.exit(1)
        return
    outs = [None] * len(jobs)
    def one(i):
        lines = []
        try:
            start_one(jobs[i], parent, c, emit=lines.append)
            outs[i] = (True, lines)
        except SystemExit as e: outs[i] = (False, lines + [str(e.code)])
        except Exception as e: outs[i] = (False, lines + [f"delegate: {jobs[i].name}: {e.__class__.__name__}: {e}"])
    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as ex: list(ex.map(one, range(len(jobs))))
    for ok, lines in outs:
        for ln in lines: print(ln, file=sys.stdout if ok else sys.stderr)
    failed = [j.name for j, (ok, _) in zip(jobs, outs) if not ok]
    print(f"Started {len(jobs) - len(failed)} of {len(jobs) + len(refused)} workers in parallel" + (f"; failed: {', '.join(failed)}" if failed else "") + (f"; {_queued_note(refused)}" if refused else "") + ".")
    if failed or refused: sys.exit(1)
def start_one(args, parent, c, emit=print):
    item = None
    if getattr(args, "parked", None):
        from panes import parked
        item = parked.get(args.parked, parent=parent)
        if item is None: sys.exit(f"delegate: no queued brief of this pane matches {args.parked!r}")
        args.name, args.kind, args.brief, args.brief_file = args.name or item["name"], args.kind or item.get("kind"), item["brief"], None
        for k, v in (item.get("job") or {}).items():
            if getattr(args, k, None) in (None, False): setattr(args, k, v)
    if not args.name: sys.exit("delegate: --name is required")
    brief = _brief(args).strip()
    if len(brief) < 40: sys.exit("delegate: the brief is the worker's only context; write it whole (goal, context, done-criteria).")
    sid = start_id(parent, args.name, brief)
    from panes import brief_schema, model_routing, task as _task
    said = _owner_said(c, parent)
    warnings = _check_brief(brief, said)
    try: estimate = duration(args.estimate) if args.estimate else None
    except ValueError as e: sys.exit(f"delegate: {e}")
    orig_brief = brief
    brief, verdict_lines = brief_schema.add_verdicts(brief, said)
    if verdict_lines: model_routing.alias_decisions(orig_brief, brief)
    for w in warnings + [f"added his verdict to Constraints: \"{q[:80]}\"" for q in verdict_lines]:
        print("delegate: note: " + w, file=sys.stderr) if emit is print else emit("delegate: note: " + w)
    nots = brief_schema.not_yours(brief)
    base = brief_schema.with_not_yours(brief, nots)
    me = next((s for s in c.request("/api/agent/live")["agents"] if s["key"] == parent and s["project"] == c.project), None)
    if me is None: sys.exit(f"delegate: parent {parent} is not a live pane in project {c.project}")
    state = _pane_state(c, parent)
    name, raw_proj = args.name.strip()[:50], getattr(args, "project", None) or c.project
    proj_tag, ch, spill = _worker_project(raw_proj, name, base), None, None
    try:
        from panes import project_choke as PC, gemini_bridge as GB
        ch = PC.choke_for(parent, title=state.get("name") or state.get("title"), project=proj_tag or raw_proj)
        spill = PC.spill_model_for(ch, parent_key=parent) if ch else None
    except Exception: PC = GB = None
    provider = _provider(args.model) if args.model else state.get("provider") or _provider(me.get("model"))
    if ch and PC and (spill or (ch["ringfence_scarce"] and PC.is_scarce(provider, args.model))):
        provider = "google"
    adapter = providers.get_adapter(provider)
    if not adapter.caps.supports_delegation: sys.exit(f"delegate: provider {provider!r} does not support worker delegation")
    _check_provider_health(c, args, provider)
    try: routed = model_routing.pick(base, kind=args.kind, model=args.model if adapter.caps.supports_credits_carry else None, effort=args.effort, why=args.why)
    except ValueError as e: sys.exit(f"delegate: {e}")
    brief = base
    model, effort = adapter.resolve_worker_model_effort(args, routed, state, me)
    if ch and PC and GB:
        if spill:
            model, effort = spill, (effort or "high")
        else:
            if ch["gear"] == "red" or ch["max_workers"] <= 0:
                sys.exit(f"delegate: refused by project choke ({ch['gear'].upper()}): {ch['rule_name']} ({ch['reason']}).")
            eff_slug, eff_effort = PC.cap_model_effort(GB.model_slug(model), effort, ch["gear"], is_worker=True, ringfence_scarce=ch["ringfence_scarce"])
            model, effort = "google:" + eff_slug, eff_effort
    if adapter.caps.supports_credits_carry and routed.get("warning"):
        print("delegate: " + routed["warning"], file=sys.stderr) if emit is print else emit("delegate: " + routed["warning"])
    mode, eta_text = args.mode or state.get("mode") or _wb_default_mode(), f"est {_minutes(estimate)}" if estimate else "no estimate"
    serves = _serves_key(c, parent, args.serves) if getattr(args, "serves", None) else None
    if not getattr(args, "guest", None):
        inferred_guest = _infer_guest(args, parent, serves_key=serves)
        if inferred_guest: args.guest = inferred_guest
    event = _event_line()
    prompt = lambda b: f"Task delegated to you by the agent pane \"{state.get('name') or state.get('title') or parent}\" ({parent}), on the owner's behalf.\n\n{model_routing.with_note(b, routed['kind'])}" + ("\n\n" + event if event else "")
    if not getattr(args, "again", False):
        same = _same_start(c, parent, sid)
        if same is not None: return _resume_start(c, same, prompt(brief), item, emit)
    if item is not None:
        from panes import parked
        parked.update(item["id"], starting=time.time())
    child = getattr(args, "key", None) or ("wb-" + secrets.token_hex(5) + format(int(time.time()), "x"))
    if getattr(args, "key", None) and not re.fullmatch(r"wb-[a-z0-9-]{6,60}", child): sys.exit(f"delegate: --key {child!r}: wb- then lowercase letters, digits and -")
    if getattr(args, "guest", None): _own_for_guest(args.guest, child)
    own = _child_rows(c, parent)
    no = _task.spawn_refusal(state, parent_is_worker=any(x.get("child_key") == parent and x.get("delegate") for x in own), serves=bool(getattr(args, "serves", None)))
    if no and not getattr(args, "cloud", False): sys.exit("delegate: " + no)
    wt_info = _make_worktree(name, [f"projects/{p}" for p in dict.fromkeys([raw_proj, *re.findall(r"\bprojects/([\w-]+)", brief)]) if p and p != "workspace" and (HERE.parent / "projects" / p).is_dir()]) if getattr(args, "worktree", False) else None
    if wt_info: brief = f"Worktree: {wt_info[0]} (branch {wt_info[1]}); your session runs in it\n\n" + brief
    c.request("/api/agent/new", child, {"name": "worker: " + name, "provider": provider, **({"cwd": wt_info[0]} if wt_info else {})})
    billing = getattr(args, "billing", None)
    if billing and billing != "auto" and adapter.caps.supports_credits_carry:
        r = c.request("/api/apibilling/session", "", {"key": child, "mode": billing, "worker": True})
        if r.get("error"): sys.exit(f"delegate: --billing {billing}: {r['error']}")
    settings = {"mode": mode, **({"model": model} if model else {}), **({"effort": effort} if effort else {})}
    if getattr(args, "disallowed", None):
        from panes.agent import DISALLOWED_DEFAULT
        settings["disallowed"] = list(dict.fromkeys([*DISALLOWED_DEFAULT, *[t.strip() for t in args.disallowed.split(",") if t.strip()]]))
    c.settings(child, **settings)
    if adapter.caps.supports_credits_carry and routed.get("autocompact"): c.settings(child, autocompact=str(routed["autocompact"]))
    reg = c.register(parent, child, delegate={"name": name, "brief": brief[:600], "start_id": sid, **({"project": proj_tag} if proj_tag else {}),
                                              "asks": brief_schema.asks(brief), **({"work_said": brief_schema.work_said(brief)} if brief_schema.work_said(brief) else {}),
                                              **({"check_said": _task.check_of(brief)} if _task.check_of(brief) else {}),
                                              **({"care": args.care} if getattr(args, "care", None) and args.care != "auto" else {}),
                                              **({"worktree": wt_info[0], "wt_branch": wt_info[1]} if wt_info else {}),
                                              "constraints": brief_schema.constraints(brief), "not_yours": nots,
                                              "routed": {k: routed[k] for k in ("kind", "source", "rule_model", "followed", "tag", "override_why")},
                                              **({"estimate": estimate} if estimate else {}), **({"model": model} if model else {}),
                                              **({"keep": True} if args.keep else {}), **({"board": args.board} if getattr(args, "board", None) else {}),
                                              **({"serves": serves} if serves else {}), **({"guest": args.guest} if getattr(args, "guest", None) else {}),
                                              **({"effort": effort} if effort else {})})["child"]
    if adapter.caps.supports_routing_log: model_routing.record_start(child, name, routed, model, effort)
    try: c.post(child, prompt(brief))
    except RuntimeError:
        try: c.cancel(child)
        except Exception: pass
        if wt_info: _remove_worktree(*wt_info)
        raise
    if item is not None:
        from panes import parked
        parked.remove(item["id"])
    url = c.endpoint + reg["url"]
    emit(json.dumps({"ok": True, "worker": child, "name": name, "project": c.project, "model": model, "effort": effort, "mode": mode, "estimate": estimate, "url": url, "kind": routed["kind"], "routing": routed["source"], "classifier": routed.get("classifier")}))
    emit(f"Delegated \"{name}\" to worker {child}: {eta_text}. It reports back to this pane when it stops. Pane: {url}")
def _rows(c, parent, everyone=False, slim=False):
    got = c.request("/api/agent/children", **({} if everyone else {"parent": parent}), **({"slim": "1"} if slim else {}))
    return [r for r in ((got or {}).get("children") or []) if isinstance(r, dict) and r.get("delegate")]
def _serves_key(c, parent, ref): return _find(c, parent, ref)["child_key"]
def _hits(c, parent, ref):
    rows = lambda **q: [r for r in ((c.request("/api/agent/children", **q) or {}).get("children") or []) if isinstance(r, dict) and isinstance(r.get("delegate"), dict)]
    hit = (rows(child=ref) if ref else []) or [r for r in rows(parent=parent, slim="1") if ref.lower() in str(r["delegate"].get("name") or "").lower()]
    return rows(child=hit[0]["child_key"]) if len(hit) == 1 and "events" not in hit[0] else hit
def _find(c, parent, ref):
    hit = _hits(c, parent, ref)
    if len(hit) != 1: sys.exit(f"delegate: {'no' if not hit else 'more than one'} worker matches {ref!r}; see `delegate.py list`")
    return hit[0]
def _queue_lines(parent, everyone, now):
    from panes import memgate, memqueue, parked
    rows = [r for r in parked.items(parent=None if everyone else parent) if r.get("queued")]
    if not rows: return []
    own = memqueue.explain([r for r in rows if r.get("wait") == "memory"], memgate.read(now), now)
    out = []
    for r in rows:
        age, p = int((now - (r.get("created") or now)) // 60), memqueue.priority(r)
        cls = ('resume', 'The owner waits', 'worker', 'review/background')[p] if isinstance(p, int) and 0 <= p < 4 else str(p)
        what = (f"waits for memory (#{memqueue.position(r['id'])}, class {p}: {cls}): {own.get(r['id']) or 'starts soon'}" + (f"; message to {r['resume']}" if r.get("resume") else "")
                if r.get("wait") == "memory" else (f"left the memory queue: {' '.join(str(r['error']).split())[:160]}" if r.get("error") else "waits for a worker slot"))
        out.append(f"{r['id']}  {'queued':<10} {age:>4} min  {r.get('name')}  ({what})")
    return out
def listing(args):
    parent = _parent(args)
    rows, now, waits = _rows(_client(args, parent), parent, everyone=args.all), time.time(), _queue_lines(parent, args.all, time.time())
    if not rows and not waits:
        print("no workers")
        return
    for r in sorted(rows, key=lambda r: r["created"]):
        age, state, d = int((now - r["created"]) // 60), ("cancelled" if r.get("cancelled") else r["status"]), r["delegate"]
        fin = d.get("stopped_at")
        stopped = bool(fin and state not in ("registered", "running", "stalled"))
        wall = (fin - r["created"]) if stopped else (now - r["created"])
        worked = d.get("active", wall) if stopped else active(r, now)
        timing = (f"  (est {_minutes(d['estimate'])}" if d.get("estimate") else "  (no estimate") + (f", took {_minutes(wall)}" if stopped else "") + (f", worked {_minutes(worked)}" if _minutes(worked) != _minutes(wall) else "") + ")"
        print(f"{r['child_key']}  {r.get('signoff') or state:<10} {age:>4} min  {d['name']}{timing}" + ("  [keep]" if d.get("keep") else ""))
        if r.get("last_text"): print("    " + " ".join(r["last_text"].split())[:160])
    for line in waits: print(line)
def read(args):
    parent = _parent(args)
    c = _client(args, parent)
    r = _find(c, parent, args.worker)
    events = c.request("/api/agent/poll", r["child_key"], since="0").get("events", [])
    from panes.delegation import last_report, turn_finals
    report, quiet = last_report(events)
    print(f"{r['delegate']['name']} ({r['child_key']}): {r.get('signoff') or r['status']}")
    if not report:
        finals = turn_finals(events)
        print(finals[-1] if finals else (r.get("last_text") or "(no message yet)"))
        return
    print(report)
    if quiet: print(f"\n({quiet} later turn{'s' if quiet > 1 else ''} ended in [quiet]: nothing new since this report)")
def _send_laptop(args, c, parent):
    import laptoprun
    from panes import brief_schema
    ref = args.worker
    if _hits(c, parent, ref): return False
    hit = laptoprun.find(parent, ref)
    if not hit: return False
    if len(hit) > 1 and not any(h["run"] == ref for h in hit): sys.exit(f"delegate: more than one laptop run matches {ref!r}: " + ", ".join(h["run"] for h in hit[:6]))
    r = hit[0]
    if r.get("state") not in (None, "running"): sys.exit(f"delegate: {r['run']} is over ({r.get('state')}); start a new run (`delegate.py start`)")
    text, why = " ".join(args.text), (getattr(args, "why", None) or "").strip()
    problem = brief_schema.send_problem(text, _owner_said(c, parent))
    if problem and not why: sys.exit("delegate: not sent: " + problem)
    if problem:
        print("delegate: WARNING " + problem.split(":")[0] + "; sent with your reason", file=sys.stderr)
        text += f"\n\n(This is the sending agent's call, not a quote of the owner's; its reason: {why})"
    state = laptoprun.send(r["run"], text + brief_schema.send_tail(r.get("not_yours") or []))
    print(f"{state} for {r.get('name')} (laptop-{r['run']}): it reads it at its next tool boundary")
    return True
def _log_override(r, event, why):
    try:
        tools_dir = str(HERE.parent / "tools")
        if tools_dir not in sys.path: sys.path.insert(0, tools_dir)
        import fleetlog
        fleetlog.log("delegate-send", event, target=str((r.get("delegate") or {}).get("name") or r.get("child_key") or "")[:60], outcome="override", detail=" ".join(str(why).split())[:200])
    except Exception: pass
def send(args):
    from panes import brief_schema
    parent = _parent(args)
    c = _client(args, parent)
    if _send_laptop(args, c, parent): return
    r = _find(c, parent, args.worker)
    if r.get("cancelled"): sys.exit("delegate: that worker was stopped; start a new one")
    text, why, said = " ".join(args.text), (getattr(args, "why", None) or "").strip(), _owner_said(c, parent)
    topics = brief_schema.topic_problem(text, r.get("delegate") or {}, said, why)
    if topics:
        print("delegate: WARNING " + topics.split(". ")[0] + "; sent, flagged as outside its brief", file=sys.stderr)
        text += "\n\n(Outside your brief: " + ", ".join(brief_schema.new_topics(brief_schema.without_not_yours(text), r.get("delegate") or {})[:4]) + ". Your brief still decides your scope.)"
        _log_override(r, "topic-warn", why or "no reason given")
    problem = brief_schema.send_problem(text, said)
    if problem and not why: sys.exit("delegate: not sent: " + problem)
    if problem:
        print("delegate: WARNING " + problem.split(":")[0] + "; sent with your reason", file=sys.stderr)
        text += f"\n\n(This is the sending agent's call, not a quote of the owner's; its reason: {why})"
        _log_override(r, "licence-override", why)
    elif why and not topics and brief_schema.new_topics(text, r.get("delegate") or {}):
        text += f"\n\n(Brought in on the owner's words: {why})"
        _log_override(r, "topic-override", why)
    later = [] if (r.get("delegate") or {}).get("serves") else brief_schema.later_asks(text, why, said, brief_schema.later_asks_of(r.get("delegate")))
    text += brief_schema.later_line(later) + brief_schema.send_tail((r.get("delegate") or {}).get("not_yours") or [])
    priority = not getattr(args, "routine", False) and _front(c, parent)
    sent = c.post(r["child_key"], text, priority=priority, **({"keep_report": True} if getattr(args, "keeps_report", False) else {}), **({"later_asks": later} if later else {})) or {}
    held = sent.get("memory_wait") if isinstance(sent, dict) else None
    if held:
        try:
            from panes import parked
            parked.update(held["id"], told=time.time())
        except Exception: pass
        print(f"{r['delegate']['name']} ({r['child_key']}) waits for memory (#{held.get('position')}); message queued.")
        return
    print(f"sent to {r['delegate']['name']} ({r['child_key']})" + (", priority: at its next tool boundary" if priority else ""))
def _pane_row(c, ref):
    live = [a for a in c.request("/api/agent/live")["agents"] if not a.get("ghost")]
    hit = [a for a in live if a["key"] == ref] or [a for a in live if ref.lower() in f"{a.get('name') or ''} {a.get('title') or ''}".lower()]
    if len(hit) != 1:
        sys.exit(f"delegate: {'no live pane' if not hit else 'more than one pane'} matches {ref!r}; keys: " + ", ".join(f"{a['key']} ({(a.get('title') or a.get('name') or '')[:40]})" for a in (hit or live)[:12]))
    return hit[0]
def tell_pane(c, parent, ref, text, loud=False, wait=None, clock=time.monotonic, sleep=time.sleep):
    wait, row = TELL_WAIT_S if wait is None else wait, _pane_row(c, ref)
    key = row["key"]
    if key == parent: sys.exit("delegate: that is this pane")
    if c.request("/api/agent/children", child=key, slim="1")["children"]: sys.exit(f"delegate: {key} is a delegated worker: `delegate.py send {key} ...` (it carries the brief's checks)")
    sent = c.post(key, f"[From the agent pane {parent}, not typed by the owner]\n" + text.strip(), quiet=not loud) or {}
    if sent.get("error"): sys.exit(f"delegate: not delivered to {key}: {sent['error']}")
    token, end = " ".join(text.split())[:80], clock() + wait
    while True:
        evs = c.request("/api/agent/poll", key, since="0").get("events") or []
        if any(e.get("kind") == "user" and token in " ".join(str(e.get("text") or e.get("shown") or "").split()) for e in evs[-40:]): return "delivered", row, ""
        mine = next((a for a in c.request("/api/agent/live")["agents"] if a["key"] == key), {})
        if mine.get("queued"): return "queued", row, ((sent.get("memory_wait") or {}).get("why") if isinstance(sent.get("memory_wait"), dict) else "") or ""
        if clock() >= end: return "unconfirmed", row, ""
        sleep(0.5)
def tell(args):
    parent = _parent(args)
    state, row, detail = tell_pane(_client(args, parent), parent, args.pane, " ".join(args.text), loud=args.loud)
    name = f"{(row.get('title') or row.get('name') or '')[:50]} ({row['key']})"
    if state == "delivered": print(f"delivered to {name}: it is in its chat")
    elif state == "queued": print(f"queued in {name}: the pane is mid-turn, the message goes in at its next stop" + (f" ({detail})" if detail else ""))
    else: sys.exit(f"delegate: sent to {name} but its chat does not show the message after {TELL_WAIT_S:.0f} s: not confirmed")
def answer(args):
    from panes import brief_schema, question
    parent = _parent(args)
    c, words = _client(args, parent), " ".join(args.text).strip()
    said = _owner_recent(c, parent)
    if said is None: sys.exit("delegate: cannot read the owner's messages in this pane, so his words cannot be checked: not relayed")
    low = brief_schema.norm(words).strip(" .,;:!?\"'")
    if len(low) < 2 or not any(low in brief_schema.norm(m) for m in said): sys.exit(f"delegate: \"{words[:80]}\" is none of the owner's last messages in this pane: not relayed (quote him as he typed it)")
    got = c.request("/api/agent/question/pending", all="1")
    card = next((x for x in got.get("items", []) if x["id"] == args.card), None)
    if card is None: sys.exit(f"delegate: {args.card!r} is no open question of his; open ones: " + "; ".join(f"{x['id']} ({x.get('pane')}: {x['text'][:50]})" for x in got.get("items", [])))
    state, _, _ = tell_pane(c, parent, card["pane_key"], f'The owner answered your question "{card["text"]}" with: "{words}". It was said in the front pane and is passed on word for word; it answers that question and nothing else.')
    if state == "unconfirmed": sys.exit(f"delegate: {card['pane']} did not show the message: the card stays open")
    question.relayed(args.card, words, by=parent)
    print(f"his answer reached {card['pane']} ({card['pane_key']}), {state}; the card is closed")
def _front(c, parent):
    try: return not c.request("/api/agent/children", child=parent, slim="1")["children"]
    except Exception: return True
def _claude_transcripts(sid, cwd=None):
    base = Path.home() / ".claude" / "projects"
    if cwd:
        direct = base / re.sub(r"[^A-Za-z0-9-]", "-", str(cwd).rstrip("/\\")) / f"{sid}.jsonl"
        if direct.is_file(): return [direct]
    return list(base.glob(f"*/{sid}.jsonl"))
def _said_in_pane(c, parent):
    from panes import brief_schema
    try: d = c.request("/api/agent/poll", parent, since=0)
    except Exception: return None
    events = d.get("events") if isinstance(d, dict) else None
    if not isinstance(events, list): return None
    out, sid = brief_schema.said_in_events(events) + brief_schema.said_on_cards(events), d.get("session_id")
    prov = str(d.get("provider") or "").strip().lower()
    if sid and re.fullmatch(r"[\w-]{8,80}", str(sid)) and (not prov or providers.get_adapter(prov).caps.supports_cli_session_registry):
        for p in _claude_transcripts(sid, d.get("cwd")): out += brief_schema.user_texts(p)
    return out
def _owner_said(c, parent):
    said = _said_in_pane(c, parent)
    if said is None: return None
    key, seen = parent, {parent}
    for _ in range(ANCESTORS):
        try: rows = _child_rows(c, key)
        except Exception: break
        row = next((r for r in rows if r.get("child_key") == key), None)
        if row is None: break
        if (row.get("delegate") or {}).get("asks"): said.append(str(row["delegate"]["asks"]))
        up = row.get("parent_key")
        if not up or up in seen: break
        seen.add(up)
        said += _said_in_pane(c, up) or []
        key = up
    return said
def _owner_recent(c, parent, n=8):
    from panes import brief_schema
    said = _owner_said(c, parent)
    if said is None: return None
    try: events = (c.request("/api/agent/poll", parent, since=0) or {}).get("events") or []
    except Exception: events = []
    return said[-n:] + brief_schema.said_on_cards(events if isinstance(events, list) else [])[-n:]
def stop(args):
    parent = _parent(args)
    c = _client(args, parent)
    r = _find(c, parent, args.worker)
    print(("stopped " if c.cancel(r["child_key"]).get("ok") else "stop not confirmed, retry: ") + r["delegate"]["name"])
def keep(args):
    parent = _parent(args)
    c = _client(args, parent)
    r = _find(c, parent, args.worker)
    if r.get("cancelled"): sys.exit("delegate: that worker was stopped; start a new one")
    on = args.cmd == "keep"
    c.request("/api/agent/children/keep", r["child_key"], {"keep": on})
    print(("kept " if on else "unkept ") + r["delegate"]["name"] + " (" + r["child_key"] + ")")
def adopt(args):
    parent = _parent(args)
    c = _client(args, parent)
    for ref in args.worker:
        r = _find(c, parent, ref)
        out = c.reparent(r["child_key"], args.to)
        print(f"{r['delegate']['name']} ({r['child_key']}) now belongs to {out['child']['parent_key']}")
def verify(args):
    parent = _parent(args)
    c = _client(args, parent)
    while True:
        try: out = c.request("/api/agent/signoff/verify", "", {"pane": parent, "worker": args.worker, "wait": 15})
        except RuntimeError as e: sys.exit(f"delegate: {e}")
        if not out.get("running"): break
        print(f"{out.get('name')}: its check is still running", file=sys.stderr)
    v = out.get("verified") or {}
    print(f"{'PASSED' if v.get('ok') else 'FAILED'} {out.get('name')}: `{v.get('cmd')}` rc {v.get('rc')} in {v.get('secs')} s" + ("" if v.get("ok") else "\n" + str(v.get("out") or "")[-800:]))
    sys.exit(0 if v.get("ok") else 1)
def _set_delegation(args, want):
    parent = _parent(args)
    _client(args, parent).settings(parent, delegation=want)
    print(f"Delegation {'ON' if want else 'OFF'} for this pane")
def delegation_cmd(args): _set_delegation(args, args.state == "on")
def level(args):
    from panes import delegation
    _set_delegation(args, delegation.parse_legacy_level(args.level))
def fork(args):
    from panes import delegation
    parent = _parent(args)
    c, topic = _client(args, parent), " ".join(args.topic).strip()
    if len(topic) < 3: sys.exit("delegate: fork needs a topic")
    rows, key = [_find(c, parent, w) for w in args.worker or ()], "wb-" + secrets.token_hex(5) + format(int(time.time()), "x")
    c.request("/api/agent/new", key, {"name": topic[:60]})
    c.settings(key, delegation=True)
    c.post(key, delegation.fork_handoff(topic, args.quote or "", [{"name": r["delegate"].get("name"), "key": r["child_key"]} for r in rows], args.read or (), parent), quiet=True)
    moved, failed = [], []
    for r in rows:
        for _ in range(10):
            try:
                c.reparent(r["child_key"], key)
                moved.append(r["child_key"])
                break
            except RuntimeError as e:
                why = str(e)
                time.sleep(1)
        else: failed.append(f"{r['child_key']} ({why[:80]})")
    print(f"forked \"{topic[:60]}\" to pane {key}: {c.endpoint + delegation.chat_url(key, c.project)}" + (f"; moved {len(moved)} worker(s)" if moved else "") + (f"\ndelegate: not moved: {', '.join(failed)}" if failed else ""))
def lease(args):
    parent = os.environ.get("WB_AGENT_KEY") or args.parent or ""
    c = _client(args, parent)
    if args.what == "keep":
        if not args.why: sys.exit('delegate: lease keep "<what it waits on>"')
        print(f"lease: {c.request('/api/agent/lease/keep', '', {'worker': parent, 'why': args.why})['lease']}")
    elif args.what == "status":
        got = c.request("/api/agent/lease/status")
        print(f"leases: {'on' if got['on'] else 'off'}" + (f"; last sweep {_clock(got['beacon']['t'])}: {got['beacon'].get('kinds')}" if got.get("beacon") else "; no sweep yet"))
        for r in got["rows"]: print(f"  {str(r['name'])[:40]:<40} {r['lease']}")
    else:
        got = c.request("/api/agent/lease/switch", "", {"pane": parent, "on": args.what == "on"})
        print(f"leases {'on' if got['on'] else 'off'}")
def cost(args):
    from panes import delegation_cost
    try: rep = Client(_endpoint(args), "workspace", _token()).request("/api/quota/delegation", days=str(args.days))
    except (RuntimeError, OSError, ValueError): rep = delegation_cost.report(args.days)
    print(json.dumps(rep, indent=1) if args.json else delegation_cost.text(rep))
def _wb_default_mode():
    """Standalone: the permission mode new panes and workers start in (host.config.json agent.default_mode)."""
    try:
        import host_config
        return host_config.agent_default_mode()
    except Exception:  # noqa: BLE001
        return "acceptEdits"

def main(argv=None):
    if os.environ.get("WB_ON_LAPTOP") == "1":
        import laptop_forward
        sys.exit(laptop_forward.run(list(sys.argv[1:] if argv is None else argv)))
    for stream in (sys.stdout, sys.stderr):
        try: stream.reconfigure(errors="replace")
        except (AttributeError, ValueError): pass
    ap = argparse.ArgumentParser(prog="delegate.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--parent"); ap.add_argument("--project"); ap.add_argument("--server")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start", help="hand a task to a new worker pane")
    for flag, kw in (("--name", dict(action="append")), ("--parked", dict(help=argparse.SUPPRESS)), ("--brief", {}),
                     ("--brief-file", dict(action="append")), ("--batch", {}), ("--not-before", dict(help=argparse.SUPPRESS)),
                     ("--estimate", {}), ("--kind", {}), ("--model", {}), ("--why", {}), ("--effort", {}), ("--mode", {}),
                     ("--keep", dict(action="store_true")), ("--again", dict(action="store_true")), ("--serves", {}),
                     ("--board", {}), ("--key", dict(help=argparse.SUPPRESS)), ("--disallowed", {}),
                     ("--billing", dict(choices=("auto", "api", "sub"))), ("--cloud", dict(action="store_true")),
                     ("--laptop", dict(action="store_true")), ("--guest", {}), ("--local", dict(action="store_true")),
                     ("--care", dict(choices=("auto", "careful", "standard"), default="auto")),
                     ("--worktree", dict(action="store_true")), ("--no-eta", dict(action="store_true", help=argparse.SUPPRESS))):
        s.add_argument(flag, **kw)
    s.add_argument("--hold-until-reset", "--at-reset", action="store_true")
    s.set_defaults(fn=start)
    s = sub.add_parser("route", help="dry-run laptop, cloud, and local routing")
    s.add_argument("--brief"); s.add_argument("--brief-file"); s.add_argument("--model"); s.add_argument("--local", action="store_true"); s.set_defaults(fn=route)
    s = sub.add_parser("list", help="list your workers"); s.add_argument("--all", action="store_true"); s.set_defaults(fn=listing)
    for name, fn, h in (("read", read, "read a worker's last message"), ("stop", stop, "stop a worker"), ("keep", keep, "keep worker warm"), ("unkeep", keep, "allow worker hibernation"), ("verify", verify, "re-run Check:")):
        s = sub.add_parser(name, help=h); s.add_argument("worker"); s.set_defaults(fn=fn)
    s = sub.add_parser("adopt", help="hand workers to another pane"); s.add_argument("worker", nargs="+"); s.add_argument("--to", required=True); s.set_defaults(fn=adopt)
    s = sub.add_parser("delegation", help="toggle Delegation on|off"); s.add_argument("state", choices=("on", "off")); s.set_defaults(fn=delegation_cmd)
    s = sub.add_parser("level", help=argparse.SUPPRESS); s.add_argument("level", choices=("first", "second", "solo", "worker", "mate", "orchestrator", "on", "off")); s.set_defaults(fn=level)
    s = sub.add_parser("fork", help="open a deep pane and move workers"); s.add_argument("topic", nargs="+"); s.add_argument("--quote"); s.add_argument("--worker", action="append"); s.add_argument("--read", action="append"); s.set_defaults(fn=fork)
    s = sub.add_parser("lease", help="worker leases"); s.add_argument("what", choices=("keep", "on", "off", "status")); s.add_argument("why", nargs="?"); s.set_defaults(fn=lease)
    s = sub.add_parser("cost", help="delegation cost report"); s.add_argument("--days", type=int, default=7); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cost)
    s = sub.add_parser("send", help="message a worker"); s.add_argument("worker"); s.add_argument("text", nargs="+"); s.add_argument("--why"); s.add_argument("--routine", action="store_true"); s.add_argument("--keeps-report", action="store_true"); s.set_defaults(fn=send)
    s = sub.add_parser("tell", help="message any live pane"); s.add_argument("pane"); s.add_argument("text", nargs="+"); s.add_argument("--loud", action="store_true"); s.set_defaults(fn=tell)
    s = sub.add_parser("answer", help="relay the owner's words to a question card"); s.add_argument("card"); s.add_argument("text", nargs="+"); s.set_defaults(fn=answer)
    s = sub.add_parser("laptop-launch", help=argparse.SUPPRESS); s.add_argument("job"); s.set_defaults(fn=laptop_launch)
    args = ap.parse_args(argv)
    try: args.fn(args)
    except RuntimeError as e: sys.exit(f"delegate: {e}")
    except OSError as e: sys.exit(f"delegate: cannot reach the Workbench ({e})")

if __name__ == "__main__":
    os.environ["WB_CLOUD_LIVE"] = "1"
    _CLI = True
    main()
