"""Dynamic project choke: scarce-bucket ring-fence + reserve-aware 4-gear throttle."""
import json, os, sys, threading, time
from pathlib import Path
import atomic
STATE_DIR = Path.home() / ".claude" / "workbench-agent"
STORE = STATE_DIR / "project-choke.json"
MODEL_RANK = {"gemini-3.8-flash": 1, "gemini-4-neon": 3, "claude-opus-5-5": 4}
EFFORT_RANK = {None: 0, "": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4}
_SCARCE_TOKS = ("claude", "opus", "sonnet", "haiku")
_CEIL = {"green": {"front": ("gemini-4-neon", "medium"), "worker": ("gemini-4-neon", "high")},
         "yellow": {"front": ("gemini-4-neon", "low"), "worker": ("gemini-4-neon", "low")},
         "orange": {"front": ("gemini-4-neon", "low"), "worker": ("gemini-4-neon", "low")},
         "red": {"front": (None, None), "worker": (None, None)}}
_CACHE_TTL_S, HEADROOM_TTL_S, _LOCK = 5.0, 1800.0, threading.Lock()
_CACHE = {"at": 0.0, "path": "", "sig": None, "data": None}
_CHILD_CACHE, _ACCT_CACHE = {"sig": None, "data": {}}, {}
def _store_path(): return Path(os.environ["WB_PROJECT_CHOKE"]) if os.environ.get("WB_PROJECT_CHOKE") else STORE
def _state_dir(): return Path(os.environ["WB_PROJECT_CHOKE"]).parent if os.environ.get("WB_PROJECT_CHOKE") else STATE_DIR
def _default_doc(): return {"version": 1, "rules": {}}
def _num(v, fn, d):
    try: return fn(d if v is None or isinstance(v, bool) else v)
    except (TypeError, ValueError): return fn(d)
def _normalize_rule(key, raw):
    r = dict(raw) if isinstance(raw, dict) else {}
    mw = r.get("max_workers") if isinstance(r.get("max_workers"), dict) else {}
    return {"name": str(r.get("name") or key)[:80], "pane_keys": list(dict.fromkeys([str(k) for k in (r.get("pane_keys") or [key]) if k])),
            "titles": [str(t) for t in (r.get("titles") or ()) if t], "projects": [str(p) for p in (r.get("projects") or ()) if p],
            "ringfence_scarce": bool(r.get("ringfence_scarce", True)), "soft_gem_week_pct": _num(r.get("soft_gem_week_pct"), float, 12.0),
            "hard_gem_week_pct": _num(r.get("hard_gem_week_pct"), float, 18.0), "owner_reserve_pct": _num(r.get("owner_reserve_pct"), float, 25.0),
            "max_workers": {g: max(0, _num(mw.get(g), int, d)) for g, d in (("green", 1), ("yellow", 1), ("orange", 0), ("red", 0))},
            "spill_to_account": str(r.get("spill_to_account") or "").strip().lower(), "turn_cooldown_orange_s": max(0, _num(r.get("turn_cooldown_orange_s"), int, 45))}
def clear_cache():
    with _LOCK:
        _CACHE.update(at=0.0, path="", sig=None, data=None); _CHILD_CACHE.update(sig=None, data={}); _ACCT_CACHE.clear()
def load(now=None):
    now, path = time.time() if now is None else float(now), _store_path()
    pstr = str(path)
    with _LOCK:
        try: st = path.stat(); sig = (pstr, st.st_mtime_ns, st.st_size)
        except OSError: sig = None
        if _CACHE["data"] is not None and _CACHE["path"] == pstr and sig == _CACHE["sig"] and now - _CACHE["at"] < _CACHE_TTL_S: return _CACHE["data"]
        if sig is None:
            data = _default_doc()
            try: path.parent.mkdir(parents=True, exist_ok=True); atomic.write_text(path, json.dumps(data, indent=2)); st = path.stat(); sig = (pstr, st.st_mtime_ns, st.st_size)
            except OSError: pass
        else:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                rules = raw.get("rules") if isinstance(raw, dict) and isinstance(raw.get("rules"), dict) else {}
                data = {"version": int(raw.get("version") or 1), "rules": {k: _normalize_rule(k, v) for k, v in rules.items()}}
            except (OSError, ValueError, TypeError): data = _default_doc()
        _CACHE.update(at=now, path=pstr, sig=sig, data=data); return data
def save(data):
    path, d = _store_path(), data if isinstance(data, dict) else {}
    doc = {"version": max(1, _num(d.get("version"), int, 1)), "rules": {k: _normalize_rule(k, v) for k, v in (d.get("rules") if isinstance(d.get("rules"), dict) else {}).items()}}
    path.parent.mkdir(parents=True, exist_ok=True); atomic.write_text(path, json.dumps(doc, indent=2)); clear_cache(); return doc
def set_rule(key, policy):
    key = str(key or "").strip()
    if not key: raise ValueError("missing pane key")
    doc = load(); rules = dict(doc.get("rules") or {})
    rules[key] = _normalize_rule(key, {**(rules.get(key) or {}), **(policy if isinstance(policy, dict) else {})})
    return save({"version": doc.get("version", 1), "rules": rules})
def delete_rule(key):
    doc = load(); rules = dict(doc.get("rules") or {})
    existed = rules.pop(str(key or "").strip(), None) is not None
    save({"version": doc.get("version", 1), "rules": rules}); return existed
def _children_records(records=None):
    if records is not None: return records
    ag = sys.modules.get("panes.agent")
    if ag is not None and hasattr(ag, "_children"):
        try:
            mon = ag._children()
            with mon.lock: return {k: {"parent_key": r.get("parent_key"), "project": r.get("project"), "delegate": r.get("delegate")} for k, r in mon.records.items()}
        except Exception: pass
    p = _state_dir() / "children.json"
    try: st = p.stat(); sig = (str(p), st.st_mtime_ns, st.st_size)
    except OSError: return {}
    with _LOCK:
        if _CHILD_CACHE["sig"] == sig: return _CHILD_CACHE["data"]
    try: raw = json.loads(p.read_text(encoding="utf-8")); out = (raw.get("children") if isinstance(raw.get("children"), dict) else raw) if isinstance(raw, dict) else {}
    except (OSError, ValueError): out = {}
    with _LOCK: _CHILD_CACHE.update(sig=sig, data=out); return out
def _pane_meta(key):
    ag = sys.modules.get("panes.agent")
    s = (getattr(ag, "_SESSIONS", None) or {}).get(key) if ag else None
    if s is not None: return {"name": getattr(s, "name", "") or getattr(s, "title", ""), "project": getattr(s, "pid", "")}
    try:
        m = json.loads((_state_dir() / f"{key}.meta.json").read_text(encoding="utf-8"))
        if isinstance(m, dict): return {"name": m.get("name") or m.get("title") or "", "project": m.get("project") or ""}
    except (OSError, ValueError): pass
    return {"name": "", "project": ""}
def is_worker_pane(key, records=None):
    r = _children_records(records).get(key)
    return bool(isinstance(r, dict) and r.get("delegate"))
def lineage_of(pane_key, records=None):
    recs, out, cur, seen = _children_records(records), [], str(pane_key or "").strip(), set()
    while cur and cur not in seen and len(out) < 8:
        out.append(cur); seen.add(cur); r = recs.get(cur)
        cur = str(r.get("parent_key") or "").strip() if isinstance(r, dict) else ""
    return out
def match_rule(pane_key, title=None, project=None, records=None, rules=None):
    rules = (load().get("rules") or {}) if rules is None else rules
    if not rules: return None
    recs = _children_records(records); chain = lineage_of(pane_key, recs)
    for k in chain:
        for rid, rule in rules.items():
            if k == rid or k in (rule.get("pane_keys") or ()): return rid, rule, k
    names = {str(title).strip().lower()} if title else set()
    projs = {str(project).strip().lower()} if project and str(project).strip().lower() != "workspace" else set()
    for k in chain:
        m, r = _pane_meta(k), recs.get(k) if isinstance(recs.get(k), dict) else {}
        if m["name"]: names.add(str(m["name"]).strip().lower())
        deg = r.get("delegate") if isinstance(r.get("delegate"), dict) else {}
        for p in (m["project"], deg.get("project"), r.get("project")):
            ps = str(p or "").strip().lower()
            if ps and ps != "workspace": projs.add(ps)
    for rid, rule in rules.items():
        rt = {str(t).strip().lower() for t in (*(rule.get("titles") or ()), rule.get("name")) if t}
        rp = {str(p).strip().lower() for p in (rule.get("projects") or ()) if p}
        if (names & rt) or (projs & rp): return rid, rule, (rule.get("pane_keys") or [rid])[0]
    return None
def _owner_quota(now):
    try:
        from . import gemini_usage as GU
        q = GU.quota(force=False, wait=False, now=now) or {}
        if not q.get("ok"): return 0.0, 0.0, None
        f, w = q.get("five"), q.get("week")
        if f is None and w is None and q.get("groups"): sb = GU._summarize_buckets(q.get("groups"), now); f, w = sb.get("five"), sb.get("week")
        f, w = f or {}, w or {}
        p5 = 0.0 if f.get("rolled") or f.get("used_pct") is None else float(f["used_pct"])
        pw = 0.0 if w.get("rolled") or w.get("used_pct") is None else float(w["used_pct"])
        resets = [float(x["resets_at"]) for x in (f, w) if x.get("resets_at") and float(x["resets_at"]) > now]
        return p5, pw, (min(resets) if resets else None)
    except Exception: return 0.0, 0.0, None
def _proj_week_pct(root_key, records=None, now=None):
    try:
        from . import swarm
        ws = swarm._weekly_spend(records=records, now=now)
        return float(max(ws["dept"].get(root_key, 0.0), ws["own"].get(root_key, 0.0)))
    except Exception: return 0.0
def account_headroom(account="", now=None):
    now, acct, empty = time.time() if now is None else float(now), str(account or "").strip().lower(), {"ok": False, "available": False, "pct_5h": None, "pct_wk": None}
    if not acct: return empty
    p = _state_dir() / f"gemini-quota-{acct}.json"
    try: st = p.stat(); sig = (str(p), st.st_mtime_ns, st.st_size)
    except OSError: return empty
    with _LOCK: hit = _ACCT_CACHE.get(acct)
    if hit and hit[0] == sig: raw = hit[1]
    else:
        try: raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError): return empty
        with _LOCK:
            if len(_ACCT_CACHE) >= 64 and acct not in _ACCT_CACHE: _ACCT_CACHE.pop(next(iter(_ACCT_CACHE)))
            _ACCT_CACHE[acct] = (sig, raw)
    if not isinstance(raw, dict) or now - _num(raw.get("t"), float, st.st_mtime) > HEADROOM_TTL_S: return empty   # a stale reading is no headroom
    groups = [x for x in raw.get("groups") if isinstance(x, dict)] if isinstance(raw.get("groups"), list) else []
    g = next((x for x in groups if str(x.get("name", "")).lower().startswith("gemini")), groups[0] if groups else None)
    p5 = pw = None
    for b in (g.get("buckets") if isinstance(g, dict) and isinstance(g.get("buckets"), list) else ()):
        if not isinstance(b, dict): continue
        try: val = 0.0 if (bool(b.get("resets_at")) and float(b["resets_at"]) <= now) else (float(b["used_pct"]) if b.get("used_pct") is not None else None)
        except (TypeError, ValueError): continue
        if b.get("window") == "5h": p5 = val
        elif b.get("window") == "weekly": pw = val
    if p5 is None and pw is None: return empty
    return {"ok": True, "available": (p5 is None or p5 < 85.0) and (pw is None or pw < 90.0), "pct_5h": p5, "pct_wk": pw}
def last_human_sender(pane_key, events=None):
    if not pane_key and events is None: return ""
    if events is None:
        ag = sys.modules.get("panes.agent")
        s = (getattr(ag, "_SESSIONS", None) or {}).get(pane_key) if ag else None
        if s is not None: events = list(getattr(s, "events", ()) or ())
        else:
            events = []
            try:
                for ln in (_state_dir() / f"{pane_key}.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()[-80:]:
                    if ln.strip().startswith("{"):
                        try: events.append(json.loads(ln))
                        except ValueError: pass
            except OSError: pass
    for ev in reversed(events or ()):
        if not isinstance(ev, dict) or ev.get("kind") != "user": continue
        txt = str(ev.get("text") or "").strip()
        if not txt or txt.startswith("/"): continue
        who = ev.get("who")
        if isinstance(who, dict) and who.get("name"): return str(who["name"]).strip().lower()
        by = str(ev.get("by") or "").strip().lower()
        if by in ("tin", "guest"): return by
        if txt.lower().startswith("[from the guest"): return "guest"
        if txt.lower().startswith("[from tin"): return "tin"
    return ""
def is_scarce_model(model): return any(t in str(model or "").lower() for t in _SCARCE_TOKS)
def is_scarce(provider, model=None):
    from . import providers
    return bool(provider and providers.get_adapter(provider).caps.supports_credits_carry) or is_scarce_model(model)
def cap_model_effort(slug, effort, gear, is_worker=False, ringfence_scarce=True):
    from . import gemini_bridge as B
    cur = B.model_slug(slug or "gemini-4-neon")
    if gear == "red": return None, None
    c_slug, c_eff = _CEIL.get(gear, _CEIL["green"])["worker" if is_worker else "front"]
    if ringfence_scarce and is_scarce_model(cur): return c_slug, c_eff
    cur_r, ceil_r = MODEL_RANK.get(cur, 3), MODEL_RANK.get(c_slug, 3)
    if cur_r > ceil_r: out_slug, out_eff = c_slug, c_eff
    elif cur_r == ceil_r: out_slug, out_eff = cur, (None if c_eff is None else ((effort or c_eff) if effort in EFFORT_RANK and EFFORT_RANK[effort] <= EFFORT_RANK[c_eff] else c_eff))
    else: out_slug, out_eff = cur, ("low" if gear == "orange" and EFFORT_RANK.get(effort, 3) > EFFORT_RANK["low"] else effort)
    meta = B._APPROVED.get(out_slug) or {}
    if not meta.get("effort"): out_eff = None
    elif out_eff and out_eff not in (meta.get("efforts") or B.EFFORTS): out_eff = (meta.get("efforts") or B.EFFORTS)[0]
    return out_slug, out_eff
def _cap_label(gear):
    if gear == "red": return "Blocked"
    slug, eff = _CEIL[gear]["front"]
    short = {"gemini-4-neon": "Neon", "gemini-3.8-flash": "Flash"}.get(slug, slug)
    return f"{short} {eff[:3] if eff == 'medium' else eff}" if eff else short
def choke_for(pane_key, *, title=None, project=None, records=None, now=None, proj_pct=None, owner_5h=None, owner_wk=None):
    now = time.time() if now is None else float(now)
    hit = match_rule(pane_key, title=title, project=project, records=records)
    if not hit: return None
    rid, rule, root_key = hit
    p_pct = _proj_week_pct(root_key, records=records, now=now) if proj_pct is None else float(proj_pct)
    if owner_5h is None or owner_wk is None:
        q5, qw, res_at = _owner_quota(now)
        t5, tw = (q5 if owner_5h is None else float(owner_5h)), (qw if owner_wk is None else float(owner_wk))
    else: t5, tw, res_at = float(owner_5h), float(owner_wk), None
    soft, hard, resv = rule["soft_gem_week_pct"], rule["hard_gem_week_pct"], rule["owner_reserve_pct"]
    red_t, org_t, yel_t, tmax = 100.0 - resv + 10.0, 100.0 - resv, 100.0 - resv - 10.0, max(t5, tw)
    if p_pct >= hard or tmax >= red_t: gear, why = "red", (f"project {p_pct:.1f}% >= hard {hard:.0f}%" if p_pct >= hard else f"The owner Gemini {tmax:.0f}% >= {red_t:.0f}% (reserve {resv:.0f}%)")
    elif p_pct >= soft or tmax >= org_t: gear, why = "orange", (f"project {p_pct:.1f}% >= soft {soft:.0f}%" if p_pct >= soft else f"The owner Gemini {tmax:.0f}% >= {org_t:.0f}% (reserve {resv:.0f}%)")
    elif p_pct >= soft * 0.6 or tmax >= yel_t: gear, why = "yellow", (f"project {p_pct:.1f}% >= {soft * 0.6:.1f}%" if p_pct >= soft * 0.6 else f"The owner Gemini {tmax:.0f}% >= {yel_t:.0f}%")
    else: gear, why = "green", f"within budget ({p_pct:.1f}/{soft:.0f}%)"
    spill_acct = rule.get("spill_to_account") or ""
    hd = account_headroom(spill_acct, now=now) if spill_acct else {"ok": False, "available": False}
    return {"rule": rid, "rule_name": rule["name"], "root_key": root_key, "gear": gear, "spent_pct": round(p_pct, 1),
            "soft_pct": soft, "hard_pct": hard, "owner_5h": round(t5, 1), "owner_wk": round(tw, 1), "owner_reserve_pct": resv,
            "ringfence_scarce": rule["ringfence_scarce"], "max_workers": int(rule["max_workers"].get(gear, 0)),
            "turn_cooldown_orange_s": rule["turn_cooldown_orange_s"], "spill_to_account": spill_acct,
            "spill_available": bool(hd.get("available")), "spill_headroom": hd, "model_cap": _cap_label(gear), "reason": why, "resets_at": res_at}
def spill_model_for(ch, *, parent_key=None, last_sender=None, now=None):
    if not ch or not ch.get("spill_to_account") or not ch.get("spill_available"): return None
    acct = ch["spill_to_account"]
    who = (last_sender if last_sender is not None else last_human_sender(parent_key)).lower()
    if who == acct or ch["gear"] in ("orange", "red"):
        from . import gemini_bridge as B
        return f"google:{B.NEON_BASE}@{acct}"
    return None
def is_owner_direct(s, prompt=None):
    """True only when the owner himself typed/clicked into a front pane (never worker, guest, or automated wake/loop)."""
    if s is None or is_worker_pane(getattr(s, "key", "")) or getattr(s, "guest", None) or getattr(s, "_completion_sending", False): return False
    notes, quiet, direct = getattr(s, "_from_sends", ()) or (), set(getattr(s, "_quiet_sends", ()) or ()), set(getattr(s, "_owner_direct", ()) or ())
    def _one(p):
        t = str(p or ""); lt = t.lstrip()
        if p in quiet or lt.startswith(("[Completion ", "[quiet-turn]")) or "\n\n[quiet-turn]" in t or (lt.startswith("[from ") and not lt.lower().startswith("[from tin")): return False
        hit = next((x for x in reversed(notes) if x and x[0] == p), None)
        return bool(hit and len(hit) > 1 and (hit[1] == "tin" or (hit[1] == "relay" and p in direct)))
    if not (_one(prompt) if prompt is not None else any(_one(p) for p, _ in (getattr(s, "pending", ()) or ()))): return False
    try:
        import guestctx, guests
        if guestctx.current() or guests.owner_of(getattr(s, "key", "")): return False
    except Exception: pass
    return True
def effective_model_effort(pane_key, slug, effort, *, is_worker=False, title=None, project=None, now=None, session=None):
    if session is not None and is_owner_direct(session): return slug, effort
    ch = choke_for(pane_key, title=title, project=project, now=now)
    if not ch: return slug, effort
    return cap_model_effort(slug, effort, "orange" if ch["gear"] == "red" else ch["gear"], is_worker=is_worker, ringfence_scarce=ch["ringfence_scarce"])   # RED: never uncapped
def turn_gate(s, prompt, now=None):
    """One send gate for every provider's pane: the owner direct on a front pane always passes; else RED refuses, ORANGE spaces turns."""
    if is_owner_direct(s, prompt): return ""
    try: ch = choke_for(s.key, title=getattr(s, "name", "") or getattr(s, "title", ""), project=getattr(s, "pid", None))
    except Exception: return ""
    if not ch: return ""
    if ch["gear"] == "red": return block_notice(ch)
    now, cd, last = time.time() if now is None else float(now), ch.get("turn_cooldown_orange_s") or 0, getattr(s, "_choke_turn_at", 0.0)
    if ch["gear"] == "orange" and cd and last and now - last < cd and not str(prompt or "").lstrip().startswith("/"):
        return f"Project choke (ORANGE) cooldown for {ch['rule_name']}: wait {max(1, int(round(cd - (now - last))))}s ({ch['reason']})."
    s._choke_turn_at = now; return ""
def block_notice(ch):
    rst = f" Resets at {time.strftime('%H:%M %d-%m', time.localtime(float(ch['resets_at'])))}." if ch.get("resets_at") else ""
    return f"Project choke (RED) blocked turn for {ch['rule_name']}: spent {ch['spent_pct']:.1f}% / {ch['hard_pct']:.0f}% hard cap (The owner 5h {ch['owner_5h']:.0f}% · wk {ch['owner_wk']:.0f}%, {ch['reason']}).{rst}"
def summary_for(pane_key, *, title=None, project=None, records=None, now=None):
    ch = choke_for(pane_key, title=title, project=project, records=records, now=now)
    return None if not ch else {k: ch[k] for k in ("rule", "gear", "spent_pct", "soft_pct", "hard_pct", "owner_5h", "owner_wk",
                                                   "owner_reserve_pct", "ringfence_scarce", "model_cap", "max_workers",
                                                   "spill_to_account", "spill_available", "reason")}
def all_status(now=None):
    now = time.time() if now is None else float(now)
    doc, (t5, tw, res_at) = load(now=now), _owner_quota(now)
    return {"ok": True, "rules": doc.get("rules") or {}, "evaluated": {rid: summary_for(rid, now=now) for rid in (doc.get("rules") or {})},
            "tin": {"pct_5h": round(t5, 1), "pct_wk": round(tw, 1), "resets_at": res_at}}
