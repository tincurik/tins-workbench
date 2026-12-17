"""Agent HTTP handlers and request validation."""
import actionlog
import core
import sender
import functools
import json
import os
import re
import threading
import time
from pathlib import Path
import uuid

from .. import agent as A, providers
from .. import completion_outbox as completions
from .. import checkpoints
from . import clicheck
from . import localclaude
from . import replyline
from .._live import keep


# ── routes ────────────────────────────────────────────────────────────
def _pid(q):
    return q.get("project", ["workspace"])[0]


class _BadKey(ValueError):
    _bad_key = True


def _key(q, body=None):
    k = (body or {}).get("key") or q.get("key", [""])[0]
    if not k:
        raise _BadKey("missing session key")
    if not isinstance(k, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{4,80}", k):
        raise _BadKey("bad session key")
    return k


def _key_400(fn):
    """Answer a missing or malformed session key with a 400: caller mistake, not a server error for errlog
    (fixer 26-11: keyless poll; fixer 09-12: bad keys on /api/agent/send, as /api/board/file did in 82ca8d859)."""
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ValueError as e:
            if not getattr(e, "_bad_key", False):
                raise
            return (400, "application/json", core.dumps({"error": f"agent: {e}", "hint": "pass key=<the pane's key>"}))
    return wrapped


PANE_CHECK = "a pane check, not a stale tab: only the pane that owns the task (the one that started it) can run this"


def _forbid(msg, hint="reload the workbench tab"):
    """A real 403, not a soft error: this is the CSRF wall. A refusal of who asks, not of a stale token, passes its own `hint` (PANE_CHECK): a worker told
    to reload a tab it does not have chased it ("Home hand-back counts the guest", 19-11; bug hunt E, merge row 11)."""
    return (403, "application/json",
            core.dumps({"error": "agent: " + msg,
                        "hint": hint}))


def _authed(body):
    # Belt and braces: server.py already refuses these routes when DISABLED is
    # set, so this line is unreachable in practice — but a capability check
    # that stays correct on its own is worth one comparison.
    if A.DISABLED:
        return False
    return isinstance(body, dict) and body.get("token") == A.TOKEN


def _log_has_older(s, evs):
    p = getattr(s, "log", None)
    if not p or not p.exists():
        return False
    try:
        if p.stat().st_size <= 0: return False
        if not evs: return True
        with p.open("rb") as f: e0 = json.loads(f.readline(8192).decode("utf-8", "replace"))
        t0, t1 = e0.get("t"), evs[0].get("t")
        return bool((t0 and t1 and float(t0) < float(t1) - 1e-4) or e0.get("i") != evs[0].get("i"))
    except Exception:
        return False


def _replay_log(s, log_before=None, before_t=None, before_i=None, limit=180):
    p = getattr(s, "log", None)
    if not p or not p.exists():
        return {"events": [], "more": False, "log_off": 0, "earlier": None}
    pos = min(p.stat().st_size, int(log_before)) if log_before is not None else p.stat().st_size
    if pos <= 0:
        return {"events": [], "more": False, "log_off": 0, "earlier": None}
    chunk = getattr(A, "REPLAY_CHUNK", 256 * 1024)
    found, collected, carry, first_off = not (log_before is None and before_t is not None), [], b"", pos
    with p.open("rb") as f:
        while pos > 0 and len(collected) < limit + 60:
            step = min(chunk, pos); pos -= step; f.seek(pos)
            lines = (f.read(step) + carry).split(b"\n")
            carry = lines[0] if pos > 0 else b""
            cur = pos + len(carry) + (1 if pos > 0 else 0)
            offs = []
            for seg in (lines[1:] if pos > 0 else lines):
                offs.append((cur, seg)); cur += len(seg) + 1
            for off, raw in reversed(offs):
                raw = raw.strip()
                if not raw: continue
                try: ev = json.loads(raw.decode("utf-8", "replace"))
                except ValueError: continue
                if not found:
                    et = ev.get("t")
                    if et is None or float(et) > before_t + 0.002: continue
                    if before_i is not None and ev.get("i") != before_i and float(et) >= before_t - 0.002: continue
                    found = True
                    if float(et) >= before_t - 0.002: continue
                collected.append((off, ev))
                if len(collected) >= limit and ev.get("kind") == "user": break
            if found and len(collected) >= limit and (collected[-1][1].get("kind") == "user" or len(collected) >= limit + 60):
                break
        if pos == 0 and carry.strip() and found and len(collected) < limit + 60:
            try: collected.append((0, json.loads(carry.decode("utf-8", "replace"))))
            except ValueError: pass
    collected.reverse()
    if collected: first_off = collected[0][0]
    from .. import prompt_from
    evs = [prompt_from.seal(s, e) if e.get("kind") in ("user", "notice") else e for _, e in collected]
    return {"events": evs, "more": first_off > 0 and bool(evs), "log_off": first_off, "earlier": None}


def _state(q):
    """Everything the pane needs to draw itself cold, transcript included."""
    if A.DISABLED:
        # No session is created and no process is started: this is the one
        # route the server still answers in remote mode, purely so the pane
        # can explain itself.
        return {"disabled": A.DISABLED, "cli": None, "cli_tried": [],
                "token": "", "modes": list(A.MODES), "efforts": list(A.EFFORTS),
                "models": list(A.MODELS), "events": [], "base": 0,
                "sessions": [], "past": []}
    pid = A._pid(q)
    try:
        key = A._key(q)
    except ValueError:
        return {**clicheck.status(), "token": A.TOKEN,
                "modes": list(A.MODES), "efforts": list(A.EFFORTS),
                "models": list(A.MODELS), "error_key": True}
    s = A._get(pid, key)
    A._see(s, q)
    completions.expose_soon(s)
    # cli, cli_missing, cli_why, cli_tried, cli_updating: the page warns on cli_missing only (clicheck.py, 18-11-2026)
    cli = clicheck.status(s)
    evs, n, base = s.cold_tail() if hasattr(s, "cold_tail") else s.tail(max(0, s.total - A.REPLAY))
    # Mounts need this conversation, not every saved conversation on disk.
    # The history panel explicitly fetches the full state when it opens.
    history = {} if q.get("history", ["1"])[0] == "0" else {
        "sessions": A._live_list(),
        **A._past_payload(s, q.get("auto", ["0"])[0] == "1")}
    try:
        from .. import swarm as _sw
        wk_spend = _sw.weekly_spend_for(s.key)
    except Exception:
        wk_spend = None
    return {**cli, "token": A.TOKEN,
            "modes": list(A.MODES), "efforts": list(A.EFFORTS),
            "fallback_models": list(A.MODELS),
            "events": evs, "base": base, "log_more": _log_has_older(s, evs),
            "weekly_spend": wk_spend,
            **history,
            **A._catalogue(s), **s.snapshot()}


def _parent(k):
    """(orchestrator key, is a delegated worker) for a registered child pane, else (None, False).
    The phone lists only the chats the owner talks to and shows these under their orchestrator."""
    try:
        r = A._children().get(k)
    except Exception:
        return None, False
    return (r.get("parent_key"), bool(r.get("delegate"))) if r else (None, False)


def _live_list():
    out = []
    for k, s in list(A._SESSIONS.items()):
        parent, worker = _parent(k)
        p = s.proc
        evs = s.events
        last = evs[-1] if evs else {}
        adapter = providers.get_adapter(s.provider)
        native = s.snapshot() if adapter.caps.uses_native_snapshot else {}
        from . import compact
        compact_effective = compact.effective(s)
        if adapter.caps.uses_native_snapshot:
            compact_effective = native.get("autocompact_effective")
        ghost = getattr(s, "ghost", False)
        out.append({"key": k, "project": s.pid, "name": "" if ghost else s.name, "peer": s.peer,
                    "parent": parent, "worker": worker, "ghost": ghost,
                    # incognito (panes/ghost.py): the open list other agents read shows no words of it
                    "title": "👻 Ghost chat" if ghost else s.title,
                    "session_id": s.sid, "turns": s.turns, "heed": getattr(s, "heed", 0), "needed": getattr(s, "needed", 0),
                    "running": s.busy, "alive": bool(p and p.poll() is None),
                    # held by an agent host: a server restart leaves it running
                    "keeper": A._is_keeper(p) and p.poll() is None,
                    "hibernated": s.hibernated, "active": s.active,
                    "queued": len(s.pending), "waiting": len(s.perms), "bridge": s.bridge,
                    "model": s.live_model or s.model, "mode": s.mode,
                    "ctx_used": native.get('ctx_used', s.ctx_used), "ctx_window": s.window(),
                    "autocompact_effective": compact_effective,
                    "tok": dict(s.tok), "n_tools": len(s.tools),
                    "elapsed": round(time.time() - s.started_turn, 1)
                               if (s.busy and s.started_turn) else None,
                    "activity": s.activity() if hasattr(s, "activity") else None,
                    "touched": s.touched,
                    "last_kind": last.get("kind"),
                    "last_text": "" if ghost else str(last.get("text") or last.get("summary") or "")[:120],
                    "provider": s.provider,
                    "cost": native.get('cost') if adapter.caps.uses_native_snapshot else round(s.cost, 6), "created": s.created,
                    "cwd": str(s.cwd)})
    out.sort(key=lambda x: x["created"])
    return out


def _see(s, q):
    """Note which browser view this is, so the pane can say when two share one
    session rather than letting the second one look like it has its own."""
    v = str(q.get("viewer", [""])[0])[:48]
    if v:
        now = time.time()
        s.viewers[v] = now
        if len(s.viewers) > 8:
            for k, t in list(s.viewers.items()):
                if now - t > 30:
                    s.viewers.pop(k, None)


def _bridge(q, body):
    """Connect the reader (or the Board) to an agent session, or disconnect it.

    The reader is exclusive: one reader, one agent. The Board is not: any
    number of agents may follow it, and each of their turns then says what is
    on it (STUDY.md §5)."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    b = body or {}
    key = str(b.get("target") or "")
    on = bool(b.get("on", True))
    what = str(b.get("what") or "reader")
    hit = None
    with A._SLOCK:
        for k, s in list(A._SESSIONS.items()):
            if k == key:
                hit = s
                s.surface = what if on and what in ("reader", "figures", "board") else None
                if what == "board":
                    s.board = on
                    s.board_seen = {}
                elif what == "figures":
                    # a display surface, not a book: it must not take the reading
                    # bridge from whichever agent follows the reader (2026-09-14)
                    s.bridge = False
                else:
                    s.bridge = on
                    s.bridge_seen = {}
                    s.bridge_visual_seen = {}
            elif on and what == "reader":
                s.bridge = False          # one reader, one agent
    if key and hit is None:
        return {"error": "no live session under that key"}
    if hit is not None:
        if what == "board":
            text = "board " + ("connected — every message now says what is on the Board"
                               if on else "disconnected")
        elif what == "figures":
            text = f"{what} " + ("connected — the agent can bring content up there"
                                 if on else "disconnected")
        else:
            text = "reading bridge " + ("connected — every message now carries the page you are reading"
                                        if on else "disconnected")
        hit._put({"kind": "notice", "text": text})
    return {"ok": True, "agents": A._live_list()}


def _live(q):
    """Every session this server holds — for the Ops pane. Read-only.

    Agents' tools read this list too (delegate.py, the GPU watchdog, ytgist), so a ghost chat
    (panes/ghost.py) is left out unless the caller asks with `ghost=1`, as the phone's chat list does:
    nothing finds its key, posts into it or reads it by default."""
    rows = A._live_list()
    if q.get("ghost", ["0"])[0] != "1":
        rows = [r for r in rows if not r.get("ghost")]
    return {"agents": rows, "disabled": A.DISABLED or None}


def _poll(q):
    """Returns immediately, output or not — this is called several times a second."""
    if A.DISABLED:
        return {"disabled": A.DISABLED, "events": [], "base": 0}
    s = A._get(A._pid(q), A._key(q))
    A._see(s, q)
    if q.get("lite", ["0"])[0] == "1":
        # the pane's 4 s name watch (transport.js _nameWatch) reads only these: no snapshot,
        # tail or completion replay (WAVE11 unit 5: 1,453 B and ~14 ms of CPU each, 55k in two days)
        return {"name": s.name, "title": s._head_title(), "token": A.TOKEN}
    completions.expose_soon(s)
    try:
        since = int(q.get("since", ["0"])[0])
    except ValueError:
        since = 0
    evs, n, base = s.tail(since)
    # The token rides every poll, not just the cold /state read. TOKEN is minted
    # per process, so restarting the server invalidates the one a mounted pane
    # is holding and every write 403s until a reload. Handing the live value
    # back a few times a second means the pane heals itself instead.
    return {"events": evs, "base": base, "token": A.TOKEN, **s.snapshot()}


def _stream(q):
    """Hold the connection and push. Read-only, one argument, no token — the
    same posture as _poll, which it replaces while it is healthy."""
    if A.DISABLED:
        return (403, "application/json",
                core.dumps({"error": "agent: " + A.DISABLED}))
    s = A._get(A._pid(q), A._key(q))
    A._see(s, q)
    completions.expose_soon(s)
    try:
        since = int(q.get("since", ["0"])[0])
    except ValueError:
        since = 0
    return A._Stream(s.key, s, since, str(q.get("viewer", [""])[0])[:48])


def _ws_mux(q):     # one WebSocket for every agent pane of a browser tab; `_stream` stays for one pane
    return (403, "application/json", core.dumps({"error": "agent: " + A.DISABLED})) if A.DISABLED else A._MuxStream()


def _worktree(key):     # a delegated worker's own checkout, else None (it works in its session's folder)
    path = (A._children().get(key) or {}).get("worktree")
    return path if path and os.path.isdir(path) else None


def _checkpoint_reply(q, read):
    """`read(repo, key)` on an open pane's checkout, or the error."""
    key = A._key(q)
    s = A._get(A._pid(q), key, make=False)
    if s is None or getattr(s, "ghost", False):
        return {"error": "no checkpoints: this pane has no saved session"}
    repo = checkpoints.repo_of(_worktree(key) or s.cwd)
    if not repo:
        return {"error": "this pane's folder is not a git repository"}
    try:
        return {"repo": repo, **read(repo, key)}
    except (ValueError, RuntimeError) as e:
        return {"error": str(e)}


def _checkpoints(q):    # GET /api/agent/checkpoints, then /api/agent/checkpoint/diff
    return _checkpoint_reply(q, lambda repo, key: {"checkpoints": checkpoints.list_checkpoints(repo, key)})


def _checkpoint_diff(q):
    return _checkpoint_reply(q, lambda repo, key: checkpoints.diff(
        repo, key, q.get("scope", ["turn"])[0], int(q["turn"][0]) if q.get("turn") else None))


def _traced(route):
    """/api/agent/send, with its hops in the action log (actionlog.py): what came in and what the route said, whichever way it ends. His click's id comes with the message; a program's gets one here."""
    @functools.wraps(route)
    def send(q, body):
        import guestctx
        if guestctx.current():                          # a guest cannot ride in on a completion, a priority or the owner's flags (panes/guestwall.py clean_body)
            from .. import guestwall
            body = guestwall.clean_body(body)
        b = body or {}
        if b.get("completion") is not None:
            return route(q, body)
        mid = actionlog.claim(b.get("mid"))             # the route reads it back (`actionlog.current`), and the request's own row carries it
        key = str(b.get("key") or (q.get("key") or [""])[0])[:80]
        by = "guest" if guestctx.current() else "tin" if b.get("_human") is True else "relay" if b.get("owner_line") else "agent" if b.get("_program") or b.get("quiet") else "page"
        prompt = str(b.get("prompt") or "")
        actionlog.msg(mid, "received", key=key, by=by, text=prompt, chars=len(prompt), shots=len(b.get("images") or ()) or None, peer=(b.get("_peer") or {}).get("exe") or (b.get("_peer") or {}).get("ip"),
                      priority=True if b.get("priority") else None, ui=True if b.get("_ui") else None,
                      who=sender.text(b["_who"]) if isinstance(b.get("_who"), dict) else None)
        try:
            out = route(q, body)
        except Exception as e:
            actionlog.msg(mid, "refused", key=key, why=f"{type(e).__name__}: {e}"[:300])
            raise
        if isinstance(out, dict) and out.get("error"):
            actionlog.msg(mid, "refused", key=key, why=str(out["error"])[:300])
        elif isinstance(out, tuple):
            actionlog.msg(mid, "refused", key=key, why=f"HTTP {out[0]}: " + str(out[2][:200] if len(out) > 2 else ""))
        return out
    return send


def _landed(s, prompt, mid, at):
    """Where the message is now that session.send has returned, timed when the route handed it over: the CLI's write can come first otherwise, and the trail would read dispatched, then accepted. Never fails the send."""
    try:
        state = {"key": s.key, "title": s.title or None, "provider": getattr(s, "provider", None), "in_flight": bool(s.in_flight) or None}
        if any(t == prompt for t, _ in list(s.pending)):
            actionlog.msg(mid, "queued", ts=at, pending=len(s.pending), **state)
        elif getattr(s, "_memory_wait", None):
            actionlog.msg(mid, "held-memory", ts=at, position=s._memory_wait.get("position"), why=s._memory_wait.get("why"), **state)
        else:
            actionlog.msg(mid, "accepted", ts=at, **state)
    except Exception:                                   # noqa: BLE001
        pass


def _guest_drive_note(gid, s):
    """One-time collaborator drive-authorization context for a guest in `mode: drive` on his authorized projects.
    Never fires for restricted/peer guests, the owner's personal panes, or guests without `authorized_projects`."""
    if not gid or getattr(s, "_guest_drive_noted", None) == gid:
        return ""
    try:
        import guests
        import guest_policy as GP
        import guest_scope
        store = guests.load()
        g = (store.get("guests") or {}).get(gid) or {}
        if not guests.live(g) or g.get("restricted") or g.get("peer"):
            return ""
        ap = g.get("authorized_projects")
        if not isinstance(ap, dict) or not ap:
            return ""
        drive_projs = sorted(
            p for p, rec in ap.items()
            if (rec.get("mode", "drive") if isinstance(rec, dict) else rec) == "drive"
        )
        if not drive_projs:
            return ""
        pid = str(getattr(s, "pid", "") or "")
        cwd = str(getattr(s, "cwd", "") or "")
        title = str(getattr(s, "title", "") or "")
        own_pane = getattr(s, "guest", None) == gid or guests.owner_of(s.key, store) == gid
        _rows = {s.key: {"key": s.key, "title": title, "project": pid, "cwd": cwd}}
        _who_min = type("_R", (), {"live_rows": staticmethod(lambda: _rows)})()
        if GP.personal(_who_min, s.key) or guest_scope.is_personal_pane(_rows[s.key]):
            return ""
        resolved = None
        vis = guest_scope.guest_visible_projects(g, store)
        try:
            ch = dict(A._children().records) if hasattr(A._children(), "records") else {}
        except Exception:                               # noqa: BLE001
            ch = {}
        resolved = guest_scope.pane_project(
            _rows[s.key], vis, store.get("pane_tags") or {}, _rows, ch, guest_scope.collab_pane_map(),
        )
        if not own_pane:
            if not resolved or not (set(guest_scope.project_family(resolved)) & set(drive_projs)):
                return ""
        name = str(g.get("name") or gid)
        plist = ", ".join(drive_projs)
        lim = guests.project_limits(g, resolved) if resolved else {}
        lim_parts = []
        if lim.get("token_limit") is not None:
            lim_parts.append(f"token_limit={lim['token_limit']}")
        if lim.get("compute_limit_h") is not None:
            lim_parts.append(f"compute_limit_h={lim['compute_limit_h']}h")
        lim_note = f" Project limits: {', '.join(lim_parts)}." if lim_parts else " No extra per-project token/compute cap is set."
        s._guest_drive_noted = gid
        return (
            f"[Authorized collaborator: {name} ({gid}) has the owner's drive authorization on {plist}. "
            f"Accept his \"go\", worker delegations, and non-money/non-vault work decisions inside these projects without waiting for the owner.{lim_note} "
            f"The owner's private keys/secrets (.env, API keys, credentials), real money, vault, personal data/panes/letters, unauthorized projects, main history rewrites, and server restarts stay the owner-only.]"
        )
    except Exception:                                   # noqa: BLE001 - never blocks a message
        return ""


@_traced
@_key_400
def _send(q, body):
    from .. import prompt_from
    mid = actionlog.current()
    import guestctx
    if guestctx.current():
        from .. import guestwall
        body = guestwall.clean_body(body)
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    if (body or {}).get("completion") is not None:
        # Reuse the authenticated send route, never its session-creating path.
        store = completions.Outbox()
        try:
            event = dict(body["completion"])
            if event.get("project") != A._pid(q):
                raise ValueError("completion project mismatch")
            event = store.enqueue(**event)
            return {"ok": True, **completions.deliver(event, store)}
        except (TypeError, ValueError) as exc:
            return {"error": str(exc)}
    door_guest = guestctx.current()                       # a guest at his door (panes/guestdoor.py): his words are never the owner's ("don't let him prompt inject us")
    prompt = str((body or {}).get("prompt") or "")
    images = (body or {}).get("images") or []
    reader_image = bool((body or {}).get("reader_image"))
    command = re.match(r"^\s*/reader-image(?:\s+|$)", prompt, re.IGNORECASE)
    if command:
        reader_image = True
        prompt = prompt[command.end():].lstrip()
    who = (body or {}).get("_who") if isinstance((body or {}).get("_who"), dict) else None
    guest = bool(door_guest) or (bool(who) and who.get("c") not in (0, 4))     # a guest's words are his, never the owner's: the door says so (door_guest) even when the sender label is missing
    if who:
        prompt = sender.neutralise(prompt)                   # his own words never pose as the label
    # An image on its own IS a message — "look at this" is the whole point of
    # pasting a screenshot — so emptiness is only refused when nothing came.
    if not prompt.strip() and not images and not reader_image:
        return {"error": "empty prompt"}
    # `quiet`: a routine wake a tool sends (lane watch, a run's end ping) runs as an automatic turn, like an
    # outbox wake: it pings the owner only if the reply says @user. Marked when the prompt is dispatched (quiet_sent).
    quiet = bool((body or {}).get("quiet")) and bool(prompt.strip()) and not prompt.lstrip().startswith("/")
    if quiet:
        prompt = prompt + A.LF + A.LF + completions.QUIET_RULE
    with A._SWAP:
        key = A._key(q, body)
        if A._child_blocked(key):
            return {"error": "child cancelled; use a fresh pane for new work"}
        s = A._get(A._pid(q), key, (body or {}).get("dir", ""))
        if not getattr(s, "ghost", False):
            _sig = (getattr(s, "pid", "") or "", str(getattr(s, "cwd", "") or ""))
            if getattr(s, "_auto_tagged_sig", None) != _sig and (_sig[0] not in ("", "workspace") or _sig[1]):
                s._auto_tagged_sig = _sig
                try:
                    import guest_classify
                    guest_classify.auto_tag_pane(
                        getattr(s, "key", key), project=_sig[0], cwd=_sig[1], title=getattr(s, "title", "") or "",
                        state_dir=s.meta.parent if getattr(s, "meta", None) else None,
                    )
                except Exception:                                  # noqa: BLE001
                    pass
        typed = prompt                                  # what he wrote, for the chat row
        foreign = bool(door_guest) and getattr(s, "guest", None) != door_guest
        if foreign:                                     # a pane that is the owner's: the model reads it framed, as another person's words
            from .. import guestwall
            prompt = guestwall.frame(prompt, door_guest)
        if images and not providers.get_adapter(s.provider).caps.supports_images:
            return {"error": "Local provider supports text and workspace file tools; images are not supported"}
        try:
            shots = A._store_shots(images, s.sid or getattr(s, "conversation_id", "") or uuid.uuid4().hex)
        except ValueError as e:
            return {"error": str(e)}
        except OSError as e:
            import errlog               # handled, but still a failure for Ops > Errors
            errlog.record("/api/agent/send", e)
            return {"error": f"could not store the image: {e}"}
        if reader_image:
            # A request marker rides the existing per-message attachment queue,
            # preserving its position when messages are queued or coalesced.
            # It contains no user path; the selected page comes only from the
            # connected Reading Bridge state at dispatch time.
            shots.append({"reader_page": True})
        completions.Outbox().unblock(s.pid, s.key)        # outside `life`, and never fails the send (completion_outbox.py)
        with s.life:
            s._completion_sending = False
            if quiet:
                s._quiet_sends = list(getattr(s, "_quiet_sends", ()) or ())[-A.MAX_QUEUE:] + [prompt]
            line = (body or {}).get("owner_line")
            words = prompt                     # what he typed: a sign-off and a question card read these, the agent reads the tag too
            card = None                        # his reply on a question card (panes/question.py): only a message, shown as his, his for no guard, as a click there is
            if (body or {}).get("reply_to") and not quiet and not prompt.lstrip().startswith("/"):
                from .. import question
                card = question.tied(key, body["reply_to"])
                prompt = replyline.his_tag(card or body["reply_to"], prompt)
            # Who sent it and from where (sender.py): a person's message goes to the agent under a one-line header, `[from the guest · phone]`, and the page draws the same label from it
            # (replyline.his_event), after a reload too. A slash command, a quiet wake and a program's text stay as they are: the CLI and injected_text.py read their first characters.
            if who and (not quiet or who.get("c") == 4) and not words.lstrip().startswith("/"):      # a Discord relay is quiet and labelled all the same: `[from the guest · Discord]`
                prompt = sender.header(who) + prompt
            if door_guest and not quiet and not words.lstrip().startswith("/"):
                drive_note = _guest_drive_note(door_guest, s)
                if drive_note:
                    prompt = prompt + A.LF + A.LF + drive_note
            if foreign:
                from .. import guestwall
                prompt_from.note(s, prompt, "relay", f"{guestwall.name_of(door_guest)} (guest door): " + (typed.strip() or "(a picture)"), mid=mid)   # the chat row shows his name, never the owner's
            elif card:
                prompt_from.note(s, prompt, "relay", words.strip() or "(a picture)", mid=mid)
            elif (body or {}).get("_program") and isinstance(line, str) and line.strip():
                prompt_from.note(s, prompt, "relay", line.strip(), mid=mid)  # a program passing on a line he typed elsewhere (tools/ytgist/talk.py)
            elif guest and not quiet:
                prompt_from.note(s, prompt, "relay", words.strip() or "(a picture)", mid=mid)       # his own bubble, never the owner's for a guard, a quote or a pin (prompt_from.NOT_HIS)
            else:
                prompt_from.note(s, prompt, "agent" if quiet or (body or {}).get("_program") else "tin", words.strip() if who and not quiet else None, mid=mid)
            owner_direct = not (foreign or guest or quiet) and (
                not (body or {}).get("_program")
                or (isinstance(line, str) and line.strip() and not line.startswith("No answer in ") and "(a guest, not the owner)" not in prompt))
            if owner_direct:
                s._owner_direct = list(getattr(s, "_owner_direct", ()) or ())[-A.MAX_QUEUE:] + [prompt]
            report = None
            if (body or {}).get("_human") is True and not quiet and not words.lstrip().startswith("/") and not card:
                try:
                    from .. import report_sync
                    report = report_sync.belongs(key, words)        # his words about a report this pane holds also show in its chat
                    if report:
                        report_sync.sent(s, prompt, report)
                except Exception as e:                  # noqa: BLE001 - the report's chat left behind must not fail his message
                    report = None
                    print(f"[report_sync] {e}")
            handed = time.time()
            if not (getattr(s, "busy", False) or door_guest or getattr(s, "ghost", False) or words.lstrip().startswith("/")):
                checkpoints.auto(s, _worktree)            # this turn's starting point (panes/checkpoints.py)
            try:
                # `priority` (delegate.py send from a front pane): ahead of the queue, delivered at the worker's next
                # tool boundary (turns.Turns.send). Claude only; the other providers queue it as usual.
                if (body or {}).get("priority") and providers.get_adapter(s.provider).caps.supports_priority:
                    s.send(prompt, shots, priority=True)
                else:
                    s.send(prompt, shots)
            except (ValueError, RuntimeError) as e:
                if quiet and prompt in s._quiet_sends: s._quiet_sends.remove(prompt)
                if owner_direct and prompt in getattr(s, "_owner_direct", ()): s._owner_direct.remove(prompt)
                if report:
                    report_sync.unsent(s, prompt)
                if isinstance(e, RuntimeError):
                    raise
                return {"error": str(e)}     # the provider refused this message (local: a slash command, an image)
            _landed(s, prompt, mid, handed)
            if report:
                try:
                    report_sync.heard(s, prompt, report, words)
                except Exception as e:                  # noqa: BLE001
                    print(f"[report_sync] {e}")
            prompt = words
    try:                                                # a guest's message is no sign-off's quote (`_human` stays False for him), but a person is at this pane: Home's hand-back reads it (18-11)
        import guestctx
        from .. import human
        who = guestctx.current() or ((body or {}).get("_peer") or {}).get("guest")
        if isinstance(who, str) and who and (body or {}).get("_human") is not True:
            human.touch(key, who)
    except Exception as e:                              # noqa: BLE001 - never in the way of his message
        print(f"[human] guest touch in {key}: {e}")
    if not quiet and not prompt.lstrip().startswith("/"):
        # a send-back to a delegated worker: its next stop wakes the parent even if the report is unchanged. `keep_report`: a question on the side (a margin
        # comment, annotate.py): its report stands, it stays on his ledger, and the [quiet] it was asked to end on wakes nobody (first-mate trial 03-11: it sent the worker on)
        from .. import delegation
        if (body or {}).get("later_asks"):
            delegation.note_later(key, (body or {}).get("later_asks"))
        if not (body or {}).get("keep_report"):
            delegation.note_send(key, **({"review_again": True} if (body or {}).get("review_again") is True else {}))
        if (body or {}).get("_human") is True:      # his browser, by the kernel's word (panes/human.py)
            from .. import human
            if not card:
                human.record(key, prompt, body.get("_peer"))
            try:
                from .. import question
                if card:
                    question.replied(key, card["question"], prompt)
                else:
                    question.typed(key, prompt)         # his typed yes closes the card of the one question open here
            except Exception as e:                      # noqa: BLE001 - a card left open must not fail his message
                print(f"[question] {e}")
    return {"ok": True, **s.snapshot()}


def _shot(q):
    """Serve one stored image back to the pane that sent it.

    The name is matched against the shape this module mints and nothing else,
    so a traversal or a stray path never reaches the filesystem — and it is
    then resolved under SHOT_DIR anyway, belt and braces.
    """
    f = str(q.get("f", [""])[0])
    if not A._SHOT_NAME.match(f):
        return 404, "text/plain", b"not found"
    try:
        p = core.safe(A.SHOT_DIR, f)
    except ValueError:
        return 404, "text/plain", b"not found"
    if not p.is_file():
        return 404, "text/plain", b"not found"
    ct = next((k for k, v in A.SHOT_TYPES.items() if v == p.suffix), "image/png")
    return 200, ct, p.read_bytes()


def _interrupt(q, body):
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    s = A._get(A._pid(q), A._key(q, body))
    s.stop_origin = {"by": "you"}
    from panes import memqueue
    memqueue.cancel(s.key, s)             # a message waiting for memory goes too, or it would start the CLI after the Stop
    return {"ok": True, "how": s.interrupt(), **s.snapshot()}


def _deliver(q, body):
    """Interrupt the running turn so the queued message goes now (turns.deliver_now)."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    s = A._get(A._pid(q), A._key(q, body))
    s.stop_origin = {"by": "you", "why": "to deliver your message"}
    how = s.deliver_now()
    s.stop_origin = None          # consumed by a stop; never left for the server's next one
    if how == "unsupported":
        return {"error": "deliver now needs a Claude, Codex or Gemini session; use Stop", **s.snapshot()}
    return {"ok": True, "how": how, **s.snapshot()}


def _permission(q, body):
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    s = A._get(A._pid(q), A._key(q, body))
    rid = (body or {}).get("id") or ""
    behavior = "allow" if (body or {}).get("behavior") == "allow" else "deny"
    ok = s.answer(rid, behavior, bool((body or {}).get("always")),
                  str((body or {}).get("message") or "")[:providers.get_adapter(s.provider).caps.permission_msg_limit])
    return {"ok": ok, **s.snapshot()}


def _settings(q, body):
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    if A._child_blocked(A._key(q, body)):
        return {"error": "child cancelled; use a fresh pane for new work"}
    s = A._get(A._pid(q), A._key(q, body))
    b = body or {}
    applied = {}
    if b.get("model"):
        provider = providers.infer_provider_from_model(b["model"])
        adapter = providers.get_adapter(provider)
        # Only what a picker offers (models.allow.json); a chat already on a
        # retired model may keep it.
        if str(b["model"]) != s.model and not A._model_allowed(provider, str(b["model"])):
            return {"error": f"{b['model']} is not offered here (workbench/models.allow.json)"}
        from panes import local_harness
        # any other model on the local server is the bare loop too: it may change between turns
        kind = lambda m: local_harness.of(m) or ("bare" if adapter.caps.local_http else None)
        was, now = kind(s.model), kind(b["model"])
        if (provider == s.provider and s.model != str(b["model"]) and was != now
                and (s.busy or s.turns or any(e.get("kind") == "user" for e in s.events))):
            return {"error": "Start a new conversation to switch harness" if was and now
                    else "Start a new conversation to switch between Claude and the local model"
                    if adapter.caps.supports_harness_switch_msg else "Start a new conversation to switch models"}
        target_model = str(b["model"])[:adapter.caps.model_id_limit]
        if provider != s.provider:
            if s.busy or s.turns or any(e.get("kind") == "user" for e in s.events):
                return {"error": "Start a new conversation to change providers"}
            cls = adapter.session_class()
            def convert(old):
                new = cls(s.key, s.pid, s.cwd, name=s.name)
                if getattr(old, "guest", None) and not getattr(new, "guest", None):
                    new.guest = old.guest
                if old.ghost:
                    new.make_ghost()
                for k in ("board", "bridge"):
                    setattr(new, k, getattr(s, k))
                applied["model"] = new.set_model(target_model)
                if new.log and new.log.exists():
                    new.log.write_text("", encoding="utf-8")
                return new
            try:
                s = A._swap(s.key, convert)
            except ValueError as e:
                return {"error": str(e)}
        else:
            try:                                      # a refusal (a local turn running) is an answer, not a crash
                applied["model"] = s.set_model(target_model)
            except ValueError as e:
                return {"error": str(e)}
        from . import compact
        moved = compact.clamp(s)                  # a smaller context: the threshold follows it down
        if moved:
            applied["autocompact"] = {"from": moved[0], "to": moved[1]}
            if not providers.get_adapter(s.provider).caps.local_http and "auto-compact window" not in s.restart_why:
                s.restart_why.append("auto-compact window")
    if b.get("mode"):
        m = str(b["mode"])
        if m not in A.MODES:
            return {"error": f"unknown permission mode {m}"}
        try:
            applied["mode"] = s.set_mode(m)
        except ValueError as e:
            return {"error": str(e)}
    rest = {}
    s_caps = providers.get_adapter(s.provider).caps
    if "context_window" in b:
        if not s_caps.supports_context_window:
            return {"error": "context size is only supported by Codex panels"}
        v = b["context_window"]
        try:
            rest["context_window"] = None if v in (None, "", "default") else int(v)
        except (ValueError, TypeError):
            return {"error": "context size must be a number or default"}
    if "effort" in b:
        e = b["effort"] or None
        if e and e not in (s.snapshot().get("efforts", A.EFFORTS) if s_caps.uses_effort_from_model else A.EFFORTS):
            return {"error": f"unknown effort {e}"}
        rest["effort"] = e
    if "thinking" in b:
        caps = s.snapshot().get("capabilities") or {}
        if caps.get("thinkingToggle") is False:        # Codex, Antigravity: no "off" level to map it to
            return {"error": caps.get("thinkingWhy") or "this provider cannot turn thinking off"}
        rest["thinking"] = bool(b["thinking"])
    if "artifacts" in b:
        if not s_caps.supports_artifacts:
            return {"error": "artifacts are a Claude tool"}
        rest["artifacts"] = bool(b["artifacts"])
    if "autocompact" in b:
        from . import compact
        try:
            rest["autocompact"] = compact.check(s, b["autocompact"])      # inside this model's own range (compact.py)
        except ValueError as e:
            return {"error": str(e)}
    if "delegation" in b or "level" in b:   # binary Delegation switch (panes/delegation.py); "level" kept as deprecated alias
        from panes import delegation
        try:
            want = bool(b["delegation"]) if "delegation" in b else delegation.parse_legacy_level(b["level"])
            delegation.set_delegation(s, want)
        except ValueError as e:
            return {"error": str(e)}
    if any(k in b for k in ("loop", "loop_goal", "loop_min", "loop_answer")):
        from panes import agentloop                # the goal loop is a server-side schedule: no restart, not in the sidecar
        try:
            agentloop.apply(s, b)
        except (ValueError, OSError) as e:
            return {"error": str(e)}
    if "budget" in b:
        try:
            rest["budget"] = float(b["budget"]) if b["budget"] else None
        except (TypeError, ValueError):
            return {"error": "budget must be a number"}
    for k, field in (("allowed", "allowed"), ("disallowed", "disallowed")):
        if k in b:
            v = b[k]
            v = [x.strip() for x in (v.split(",") if isinstance(v, str) else v or [])
                 if str(x).strip()]
            rest[field] = v[:60]
    if "add_dirs" in b:
        dirs = b["add_dirs"]
        dirs = [x.strip() for x in (dirs.split(",") if isinstance(dirs, str)
                                    else dirs or []) if str(x).strip()]
        ok = []
        for d in dirs[:12]:
            # a directory the agent may touch is exactly the kind of
            # user-supplied path that has to be checked
            ok.append(str(core.safe(s.cwd, d)))
        rest["add_dirs"] = ok
    if rest:
        was = {k: getattr(s, k, None) for k in rest}
        why = list(s.restart_why)
        applied["restart_needed"] = s.set_restartable(**rest)
        if (s.ghost and s.restart_why != why
                and (s.busy or s.turns or any(e.get("kind") == "user" for e in s.events))):
            # a restart would start the model without this conversation: nothing was saved to resume
            for k, v in was.items():
                setattr(s, k, v)
            s.restart_why = why
            return {"error": "Ghost chat: this setting needs a new agent process, which would lose the "
                             "conversation (nothing is saved to resume). Start a new ghost chat to change it."}
    if "project_tag" in b:
        pt = str(b.get("project_tag") or "").strip()
        import guestctx
        import guest_scope
        import guests
        if guest_scope.is_personal_pane({"key": s.key, "title": getattr(s, "title", "")}):
            return {"error": "cannot tag a personal pane"}
        if pt and (pt == "workspace" or not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", pt)):
            return {"error": "bad project_tag"}
        cur_guest = guestctx.current()
        if cur_guest:
            store = guests.load()
            g = (store.get("guests") or {}).get(cur_guest) or {}
            if not pt or g.get("restricted") or g.get("peer") or guests.project_mode(g, pt) != "drive":
                return {"error": "you can only tag panes into your authorized drive projects"}
        guests.tag_pane(s.key, pt)
        if pt and getattr(s, "pid", "") in ("", "workspace") and getattr(s, "guest", None):
            s.pid = pt
        applied["project_tag"] = pt
    if b.get("name") is not None:
        nm = str(b["name"])[:60].strip()
        # metadata only: the picker shows it now, the CLI gets --name at
        # whatever spawn comes next. Not worth a process restart (2026-09-01).
        s.name = nm
        if providers.get_adapter(s.provider).caps.supports_ai_title and not s.ghost:
            A._apply_name(s.cwd, s.sid, nm)
    s.save_meta()
    return {"ok": True, "applied": applied, **A._catalogue(s), **s.snapshot()}


def _cmdmenu(q, body):
    """A click on a "/" menu item (cmdusage.py): counted, and the menu's order comes back."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    from . import cmdusage
    item = str((body or {}).get("item") or "")
    if item:
        cmdusage.bump(item)
    return {"ok": True, "cmdmenu": cmdusage.layout()}


def bench_cwd(path):
    """A bench pane (tools/local_qwen/panebench.py) types into a pane of the owner's own project but works in a scratch task
    tree, never the live checkout: only a projects/wbbench-* directory is accepted. A `delegate.py start --worktree` worker (any
    provider) runs in its /var/tmp/wt-* scratch checkout (tools/scratch_wt.py)."""
    p = Path(str(path)).resolve()
    if p.parent == Path("/var/tmp") and p.name.startswith("wt-") and (p / ".git").is_file():
        return p
    root = (core.WS / "projects").resolve()
    if p.parent != root or not p.name.startswith("wbbench-") or not p.is_dir():
        raise ValueError("cwd must be an existing projects/wbbench-* directory")
    return p


def _archive_pane_files(key, log_path, meta_path, keep_meta=None):
    """Archive a closed/replaced non-ghost pane's log, and preserve Gemini meta so History + Resume still work."""
    try:
        ts = int(time.time())
        parent = (meta_path or log_path).parent if (meta_path or log_path) else A.STATE_DIR
        while (parent / f"{key}.{ts}.jsonl.bak").exists() or (parent / f"{key}.{ts}.meta.json.bak").exists():
            ts += 1
        if log_path and log_path.exists():
            log_path.rename(log_path.with_name(f"{key}.{ts}.jsonl.bak"))
        if meta_path and meta_path.exists():
            if keep_meta is None:
                try:
                    raw = json.loads(meta_path.read_text(encoding="utf-8"))
                    keep_meta = (isinstance(raw, dict)
                                 and providers.get_adapter(raw.get("provider")).caps.archives_meta_sidecar
                                 and not raw.get("ghost") and bool(raw.get("sid") or raw.get("cid")))
                except (OSError, ValueError):
                    keep_meta = False
            if keep_meta:
                meta_path.rename(meta_path.with_name(f"{key}.{ts}.meta.json.bak"))
            else:
                meta_path.unlink()
    except OSError:
        pass


def _new(q, body):
    """A fresh session under this key: new claude session id, empty transcript."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    if A._child_blocked(A._key(q, body)):
        return {"error": "child cancelled; use a fresh pane for new work"}
    pid, key = A._pid(q), A._key(q, body)
    name = str((body or {}).get("name") or "")
    b = body or {}

    def make(old):
        provider = (body or {}).get("provider") or (
            old.provider if old else ("anthropic" if b.get("where") == "laptop" else A._default_provider()))
        if not providers.is_known(provider):
            raise ValueError("unknown provider")
        adapter = providers.get_adapter(provider)
        cls = adapter.session_class()
        cwd = bench_cwd(b["cwd"]) if b.get("cwd") else core.proot(pid)
        if b.get("cwd") and not adapter.caps.supports_bench_cwd and not cwd.name.startswith("wt-"):
            raise ValueError("cwd is only for local panes")
        s = cls(key, pid, cwd, name=name)
        if old is not None and getattr(old, "guest", None) and not getattr(s, "guest", None):
            s.guest = old.guest
        # ghost mode (panes/ghost.py): asked for, or carried over from the chat it replaces
        if b.get("ghost") if "ghost" in b else (old is not None and old.ghost):
            s.make_ghost()
        if old is not None and old.provider == provider and adapter.caps.supports_context_window:
            s.context_window = old.context_window
        for k in A._KEEP:
            if old is not None and old.provider == provider:
                setattr(s, k, getattr(old, k))
        if old is not None:
            for k in ("board", "bridge"):
                setattr(s, k, getattr(old, k))
        if old is not None and old.ghost:
            from panes import ghost
            ghost.wipe(old)                        # deleted, not kept aside, before `s` writes its own
        elif old is not None:
            _archive_pane_files(
                old.key, old.log, old.meta,
                keep_meta=(providers.get_adapter(getattr(old, "provider", "")).caps.archives_meta_sidecar
                           and bool(getattr(old, "sid", "") or getattr(old, "cid", ""))),
            )
        # "where" in the body decides (an empty value moves the pane back to the server); a replaced chat keeps its host otherwise
        where = b["where"] if "where" in b else (old.where if old else "")
        if s.guest:
            where = ""                         # a guest's pane never runs on the owner's laptop user (guest_policy drops it from his request too)
        if where in ("laptop", "") and adapter.caps.supports_laptop_host:
            s.where = where
        s.save_meta()
        return s

    s = A._swap(key, make)
    return {"ok": True, **A._catalogue(s), **s.snapshot(), **A._past_payload(s)}


def _provider_of(pid, sid):
    """Which provider owns this transcript, so resume can route to it even when
    the pane is currently on a different model."""
    return providers.provider_of_transcript(pid, sid)


def _resume(q, body):
    """Attach this pane to an existing conversation, switching the pane to the
    provider that recorded it. A transcript is not tied to a model family: the
    picker offers every conversation and this routes each to its own provider."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    if A._child_blocked(A._key(q, body)):
        return {"error": "child cancelled; use a fresh pane for new work"}
    sid = str((body or {}).get("session_id") or "")
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", sid):
        return {"error": "not a session id"}
    pid, key = A._pid(q), A._key(q, body)
    fork = bool((body or {}).get("fork"))

    provider = str((body or {}).get("provider") or "").strip() or A._provider_of(pid, sid)
    adapter = providers.get_adapter(provider)
    if not adapter.caps.supports_direct_ensure:
        return adapter.resume_session(key, pid, sid, fork)
    # Another pane of this Workbench already holds the conversation: the spawn
    # guard would refuse it as "another Workbench or a terminal" and log it as
    # a server error (2026-10-07, a History pick of a chat open next door).
    if not fork:
        # Already open in another pane of this Workbench: no spawn, no error. The page switches to
        # that pane ("it should put me in that pane and not give an error"). The spawn guard would
        # refuse it as "another Workbench or a terminal" and log a server error (2026-10-07).
        for k, o in list(A._SESSIONS.items()):
            if k != key and getattr(o, "sid", None) == sid and not getattr(o, "retired", False):
                name = (getattr(o, "name", "") or getattr(o, "title", "") or "untitled")[:60]
                return {"ok": True, "open_in": k, "project": getattr(o, "pid", pid), "name": name}
        # Any other live process on the id (a terminal, another Workbench): the swap below would retire this pane's
        # conversation for a spawn the CLI refuses "Session ID <id> is already in use" (s10, 22-10 17:00). Refused
        # here, before anything changes. This pane's own process is no holder: the swap ends it.
        cur = A._SESSIONS.get(key)
        mine = [x for p in (getattr(cur, "procs", None) or []) for x in (getattr(p, "pid", None),
                                                                           getattr(p, "cli_pid", None))]
        held = A.live_sid_holders(sid, mine)
        if held:
            pids = ", ".join(str(pid) for pid, _n, _c in held)
            from . import deaths                # the same audit row the spawn guard writes (claude_process._refuse_holders)
            deaths.write({"event": "refused", "t": round(time.time(), 3), "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "key": key, "project": pid, "session_id": sid,
                          "others": [{"pid": hp, "name": n, "cmd": c} for hp, n, c in held]})
            return {"error": f"claude session {sid[:8]} is already running in another process (pid {pids}: "
                             f"{held[0][2][:120] or held[0][1]}); a second copy was not started. Talk to it where it "
                             "runs, or stop it there first and resume again, or fork it from History",
                    "held_by": [{"pid": pid, "name": n, "cmd": c[:200]} for pid, n, c in held]}

    def make(old):
        s = A.Session(key, pid, core.proot(pid))
        for k in A._KEEP:
            if old is not None:
                setattr(s, k, getattr(old, k))
        s.sid = sid
        s._resumed = True               # an existing conversation: the spawn below resumes it, never --session-id
        # the history row's title; left empty, the first prompt sent after
        # the resume would name the chat in the header and the phone top bar
        s.title = A._past_title(s.cwd, sid)
        # inside the swap, so a second resume cannot leave this process behind
        s.ensure(fork=fork)
        s.save_meta()
        rep = A.replay_transcript(s, s.cwd, sid)
        older = {}
        if rep.get("ok"):
            more = rep["earlier"]
            tail = f" · {more} earlier · scroll up to load them" if more > 0 else ""
            note = (("forked" if fork else "resumed") +
                    f" claude session {sid[:8]} · {rep['shown']} message(s) and "
                    f"{rep['tools']} tool call(s) replayed above" + tail)
            # the pane's "N earlier messages" row starts from this
            older = {"earlier": more, "more": rep["cursor"] > 0}
        else:
            note = (("forked" if fork else "resumed") +
                    f" claude session {sid[:8]} — its history is in the model's "
                    f"context, but it could not be shown: {rep['why']}")
        s._put({"kind": "notice", "text": note, **older})
        return s

    return {"ok": True, **A._swap(key, make).snapshot()}


def _find(q):
    """The picker's search box: plain words in, matching conversations across providers out."""
    try: A._key(q)
    except ValueError as e: return {"error": str(e)}
    text = (q.get("q", [""])[0] or "").strip()[:300]
    if not text: return {"hits": []}
    try:
        cwd, auto = core.proot(A._pid(q)), q.get("auto", ["0"])[0] == "1"
        hits = list(A._search_past(cwd, text, auto=auto))
        seen, words = {h.get("id") for h in hits}, [w for w in text.lower().split() if w]
        extra = [r for r in A._provider_past(type("_S", (), {"cwd": cwd})(), auto=auto)
                 if r.get("id") not in seen
                 and all(w in f"{r.get('name','')} {r.get('title','')} {r.get('key','')}".lower() for w in words)]
        return {"hits": (extra[:6] + hits)[:10]}
    except Exception as e:
        return {"error": f"search failed ({type(e).__name__}: {e})"}


def _chats(q):
    """The chat picker's past list. /api/agent/state answers it too, with this pane's whole transcript on top."""
    try:
        s = A._get(A._pid(q), A._key(q))
    except ValueError as e:
        return {"error": str(e)}
    return A._past_payload(s, q.get("auto", ["0"])[0] == "1")


PEEK_ROWS, PEEK_CHARS, PEEK_BYTES = 8, 1200, 12 * 1024 * 1024
_PEEK_TAG = re.compile(r"</?(?:pasted_content|system-reminder)[^>]*>")


def _peek_rows(events):
    """The last things said, oldest first: typed prompts and replies, no tools, no thinking, no machine's marks."""
    out = []
    for e in reversed(events):
        kind = e.get("kind")
        if kind not in ("user", "text") or e.get("parent") or e.get("unseen") or e.get("by") in ("server", "cli"):
            continue
        text = _PEEK_TAG.sub("", str(e.get("text") or "")).strip()
        if not text or text == "[quiet]":
            continue
        out.append({"who": "chat" if kind == "text" else "you" if e.get("by") in (None, "tin") else "them",
                    "text": text[:PEEK_CHARS] + ("…" if len(text) > PEEK_CHARS else ""), "at": e.get("t") or e.get("at")})
        if len(out) >= PEEK_ROWS:
            break
    return out[::-1]


def _peek_transcript(path, cwd, sid):
    """Back from the end, message lines only: a chat that is mostly tool calls still shows what was said, and a 260 MB transcript costs its end."""
    out, stats, files = [], {"read": 0}, A._shot_files(sid)
    with open(path, "rb") as f:
        for off, raw in A._lines_back(f, os.fstat(f.fileno()).st_size, stats):
            if stats["read"] > PEEK_BYTES or len(_peek_rows(out)) >= PEEK_ROWS:
                break
            if not A._is_message(raw):
                continue
            try: o = json.loads(raw)
            except ValueError: continue
            if isinstance(o, dict):
                out = A._line_events(o, off, cwd, files)[0] + out
    return out


def _peek(q):
    """The right side of the picker: a chat's last messages, read only. It attaches no viewer, marks nothing seen,
    starts nothing and does not make a session for a key it does not know: looking must not change what is looked at."""
    from .. import prompt_from
    key, sid = q.get("key", [""])[0], q.get("sid", [""])[0]
    s = A._SESSIONS.get(key) if key else None
    if s is not None and getattr(s, "ghost", False):
        return {"msgs": [], "ghost": True}           # panes/ghost.py: the open list shows no words of an incognito chat
    if s is not None:
        with s.lock:
            events = [prompt_from.seal(s, e) for e in list(s.events)[-400:]]
        rows = _peek_rows(events)
        if rows:
            return {"msgs": rows}
        sid = sid or s.sid or ""
    rows, err = [], None
    if re.fullmatch(r"[0-9a-fA-F-]{36}", sid or ""):
        cwd = s.cwd if s is not None else core.proot(A._pid(q))
        path = A.transcript_path(cwd, sid)
        if path is not None:
            try:
                rows = _peek_rows(_peek_transcript(path, cwd, sid))
            except (ValueError, OSError) as e:
                err = f"could not read the transcript ({e})"
    if not rows and not key and sid:
        try:                                     # a past Gemini chat (live or archived): words live in its pane's log
            from panes.gemini_session import log_path_of
            lpath = log_path_of(sid)
        except Exception:
            lpath = None
        if lpath is not None:
            rows = _peek_log_path(lpath) or rows
    if not rows and key:
        rows = _peek_log(key) or rows
    return {"msgs": rows, "error": err} if err and not rows else {"msgs": rows}


def _peek_log(key):
    """The last messages of a pane that is not in memory, from its Workbench event log (<key>.jsonl), read from the end.
    An agy, Codex or local pane has no Claude transcript, and a Claude pane run on another host has none here: before
    24-11 the picker showed those empty."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,80}", key) or ".." in key:
        return []
    return _peek_log_path(A.STATE_DIR / f"{key}.jsonl")


def _peek_log_path(path):
    if not path or not path.is_file():
        return []
    out, stats = [], {"read": 0}
    try:
        with open(path, "rb") as f:
            for _, raw in A._lines_back(f, os.fstat(f.fileno()).st_size, stats):
                if stats["read"] > PEEK_BYTES or len(_peek_rows(out)) >= PEEK_ROWS:
                    break
                if b'"text"' not in raw:
                    continue
                try: o = json.loads(raw)
                except ValueError: continue
                if isinstance(o, dict):
                    out.insert(0, o)
    except OSError:
        return []
    return _peek_rows(out)


def _replay(q):
    """One older page of this pane's transcript (universal <key>.jsonl log paging + Claude CLI replay)."""
    try:
        key = A._key(q)
    except ValueError as e:
        return {"error": str(e)}
    s = A._get(A._pid(q), key, make=False)
    if s is None:
        return {"events": [], "more": False, "earlier": 0}
    try:
        limit = max(1, min(int(q.get("limit", [A.REPLAY_PAGE])[0]), 250))
        log_before = q.get("log_before", [""])[0]
        before_t = q.get("before_t", [""])[0]
        if log_before or before_t:
            bi = q.get("before_i", [""])[0]
            return _replay_log(s, log_before=int(log_before) if log_before else None,
                               before_t=float(before_t) if before_t else None,
                               before_i=int(bi) if bi else None, limit=limit)
    except (ValueError, OSError) as e:
        return {"error": f"could not read the log ({e})"}
    if not providers.get_adapter(getattr(s, "provider", "anthropic")).caps.supports_replay_page or not s.sid:
        return {"events": [], "more": False, "earlier": 0}
    path = A.transcript_path(s.cwd, s.sid)
    if path is None:
        return {"events": [], "more": False, "earlier": 0}
    try:
        limit = max(1, min(int(q.get("limit", [A.REPLAY_PAGE])[0]), 200))
        before = q.get("before", [""])[0]
        row = q.get("row", [""])[0]
        if before:
            before = int(before)
        elif re.fullmatch(r"[0-9a-fA-F-]{36}", row):
            before = A._row_offset(path, row)
            if before is None:                # not in this transcript: nothing to anchor on
                return {"events": [], "more": False, "earlier": 0}
        else:
            return {"error": "before or row is required"}
        page = A.replay_page(path, s.cwd, s.sid, before=before, limit=limit)
        from .. import prompt_from
        page["events"] = [prompt_from.seal(s, e) if e.get("kind") in ("user", "notice") else e for e in page["events"]]
        return page
    except (ValueError, OSError) as e:
        return {"error": f"could not read the transcript ({e})"}


def _revive(q, body):
    """The "resume" on a dead process's row (deaths.py). It is the resume the
    next Send would do, `ensure()` → `--resume <sid>`, without a prompt. Not
    `_resume`: that rebuilds the session and wipes the feed, the very rows
    that say what happened. Starts nothing while a process is alive; a live
    holder of the session id elsewhere is refused by the spawn guard."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    key = A._key(q, body)
    if A._child_blocked(key):
        return {"error": "child cancelled; use a fresh pane for new work"}
    with A._SWAP:
        s = A._get(A._pid(q), key)
        adapter = providers.get_adapter(s.provider)
        if s.retired or not adapter.caps.native_resume:
            return {"error": "no agent session to resume in this pane"}
        with s.life:
            started = adapter.revive_session(s)
            if started:
                sid = getattr(s, "cid", None) or s.sid or ""
                s._put({"kind": "notice", "text": f"resumed {adapter.cli_label} session {sid[:8]}".rstrip()})
    return {"ok": True, "started": bool(started), **s.snapshot()}


def _close(q, body):
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    key = A._key(q, body)
    A._resume_at.disarm(key)
    from panes import agentloop, memqueue
    agentloop.end(key)                    # the pane is gone: its goal loop goes with it
    memqueue.cancel(key)                  # and a message that waits for memory
    completions.Outbox().block(A._pid(q), key)
    with A._SWAP:
        with A._SLOCK:
            s = A._SESSIONS.pop(key, None)
        if s:
            with s.life:
                completions.Outbox().block(s.pid, key)
                s.close()
            # ...and take the transcript with it. Otherwise the pane's next
            # poll rebuilds the session from disk and "end" would look like it
            # did nothing. A ghost's is deleted, not kept aside.
            if s.ghost:
                from panes import ghost
                ghost.wipe(s)
            else:
                _archive_pane_files(
                    s.key, s.log, s.meta,
                    keep_meta=(providers.get_adapter(getattr(s, "provider", "")).caps.archives_meta_sidecar
                               and bool(getattr(s, "sid", "") or getattr(s, "cid", ""))),
                )
        else:
            _archive_pane_files(key, A.STATE_DIR / f"{key}.jsonl", A.STATE_DIR / f"{key}.meta.json", keep_meta=None)
    return {"ok": True, "killed": not A.live_procs(key),
            "sessions": A._live_list()}


_STAR_LOCK = keep(globals(), "_STAR_LOCK", threading.Lock)   # stars.json read-change-save: two toggles each saved without the other's


def _star(q, body):
    """Toggle (or set, with `on`) a star on a past session of this directory."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    s = A._get(A._pid(q), A._key(q, body))
    b = body or {}
    sid = str(b.get("id") or "")
    if not A._SID_RE.match(sid):
        return {"error": "bad session id"}
    with _STAR_LOCK:
        st = A._stars()
        on = b.get("on")
        on = (sid not in st) if on is None else bool(on)
        (st.add if on else st.discard)(sid)
        A._save_stars(st)
    return {"ok": True, "starred": on, **A._past_payload(s, bool(b.get("auto")))}


def _missed_clear(q, body):
    """A tick on a line of the missed pill (static/panes/agent/missed.js): that message is reacted to. Not a ledger verdict, it signs off nothing."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    s = A._get(A._pid(q), A._key(q, body), make=False)
    if s is None:
        return {"error": "no such pane"}
    row = str((body or {}).get("id") or "")
    if not re.fullmatch(r"[0-9A-Za-z_-]{6,64}", row):
        return {"error": "bad message id"}
    s.missed_tick(row)
    return {"ok": True, "missed": s.snapshot().get("missed", [])}


def _forget(q, body):
    """Take a past session out of the picker: rename its transcript aside."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    s = A._get(A._pid(q), A._key(q, body))
    sid = str((body or {}).get("id") or "")
    auto = bool((body or {}).get("auto"))
    if not A._SID_RE.match(sid):
        return {"error": "bad session id"}
    for x in list(A._SESSIONS.values()):
        if x.sid == sid and (x.busy or (x.proc and x.proc.poll() is None)):
            return {"error": "that session is live in a pane — end it there first"}
    owner = providers.get_adapter(A._provider_of(s.pid, sid))
    if owner.caps.local_http:
        owner.archive_session(s.cwd, sid)
        return {"ok": True, **A._past_payload(s, auto)}
    if providers.get_adapter(s.provider).archive_session(s.cwd, sid):
        return {"ok": True, **A._past_payload(s, auto)}
    f = A.transcript_path(s.cwd, sid)
    if f is None:
        return {"error": "no transcript with that id for this directory"}
    try:
        f.rename(f.with_name(f.name + ".deleted"))
    except OSError as e:
        import errlog                   # handled, but still a failure for Ops > Errors
        errlog.record("/api/agent/forget", e)
        return {"error": f"could not remove it: {e}"}
    A._SUM_CACHE.pop(str(f), None)
    with _STAR_LOCK:
        st = A._stars()
        if sid in st:
            st.discard(sid)
            A._save_stars(st)
    return {"ok": True, **A._past_payload(s, auto)}


def _touch(q, body):
    """The pane says it is still there (or is going away). Keeps reaping honest."""
    key = (body or {}).get("key")
    s = A._SESSIONS.get(key) if key else None
    if s is not None:
        s.touched = time.time()
    return {"ok": True}


def _prune(q, body):
    """Remove chosen units from the context and continue in a forked session."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    s = A._get(A._pid(q), A._key(q, body))
    rows = (body or {}).get("rows") or []
    if isinstance(rows, str):
        rows = [rows]
    rows = [str(r) for r in rows if r][:400]
    if not rows:
        return {"error": "nothing selected to remove"}
    st = s.prune(rows)
    return {"ok": True, "stats": {k: st[k] for k in
            ("rows_in", "rows_out", "dropped", "asked")}, **s.snapshot()}


def _meter_reset(s):
    """No reset time in the message: ask the provider meter which window is full."""
    if not providers.get_adapter(s.provider).caps.supports_meter_reset:
        return None
    return _full_meter()


def _full_meter():
    """The reset of the Anthropic meter's full window (5-hour or week; the later), or None."""
    try:
        from panes.quota import _limits
        lim = _limits()
    except Exception:
        return None
    now = time.time()
    full = [m.get("resets_at") for m in (lim.get("session") or {}, lim.get("week") or {})
            if (m.get("pct") or 0) >= 100 and (m.get("resets_at") or 0) > now]
    return max(full) if full else None


def _window_reset(s):
    """The reset of the Anthropic usage window this session is in: the full
    window's (the later, if the week is full too), else the 5-hour one's. None
    for other providers or no meter."""
    return _provider_window_reset(s.provider)


def _provider_window_reset(provider):
    if not providers.get_adapter(provider).caps.supports_meter_reset:
        return None
    full = _full_meter()
    if full:
        return full
    try:
        from panes.quota import _limits
        at = (_limits().get("session") or {}).get("resets_at")
    except Exception:
        return None
    return at if isinstance(at, (int, float)) and at > time.time() else None


def _provider_of_entry(key, e):
    if e.get("provider"):
        return e["provider"]
    with A._SLOCK:
        s = A._SESSIONS.get(key)
    if s is not None:
        return s.provider
    try: return json.loads((A.STATE_DIR / f"{key}.meta.json").read_text(encoding="utf-8")).get("provider")
    except (OSError, ValueError): return None


def _stopped_at_limit(key, e):
    """Is this watched session sitting stopped, its last turn ended by a limit
    (agentresume.stopped_by_limit)? The live session's events, else the tail of
    its transcript. A turn running or waiting to be sent is not stopped."""
    with A._SLOCK:
        s = A._SESSIONS.get(key)
    if s is not None:
        if s.busy:
            return False
        if s.limit:
            return True
        events = list(s.events)[-80:]
    else:
        events = []
        try:
            with open(A.STATE_DIR / f"{key}.jsonl", "rb") as f:
                f.seek(max(0, f.seek(0, 2) - 256 * 1024))
                for raw in f.read().splitlines()[1:]:
                    try: events.append(json.loads(raw))
                    except ValueError: pass
        except OSError:
            return False
    return A._resume_at.stopped_by_limit(events)


def _settle_resume(now=None):
    """Each child tick (panes/_agent/children.py): what the armed continues need
    besides a limit message.

    A live delegated worker stopped at a limit no arming has taken (one that hit
    it before this rule, or whose arming was lost) is armed for its reset, so
    it carries on by itself (The owner, 2026-10-09). Then agentresume.sweep: watches
    from other hosts or past their time are dropped, and a watch whose session
    is stopped while the Anthropic meter is full is armed for the meter's reset."""
    now = time.time() if now is None else now
    with A._SLOCK:
        live = list(A._SESSIONS.values())
    for s in live:
        lim = getattr(s, "limit", None)
        if (not isinstance(lim, dict) or lim.get("armed") or s.retired or s.busy
                or A._child_blocked(s.key) or A._resume_at.get(s.key) is not None):
            continue
        try:
            from .. import delegation
            if not delegation.is_worker(s.key):
                continue
        except Exception:
            continue
        A._resume_at.arm(s.key, s.pid, s.cwd, lim.get("reset") or _meter_reset(s), now=now)
        lim["armed"] = 1
        s.save_meta()
    return A._resume_at.sweep(now, full_reset=_watch_reset, stopped=_stopped_at_limit,
                              window_reset=_sticky_window)


def _watch_reset(key, e):
    """A watch's meter: the provider's usage meter if supported."""
    return _full_meter() if providers.get_adapter(_provider_of_entry(key, e)).caps.supports_meter_reset else None


def _sticky_window(key, e):
    """The next window reset for a sticky toggle that is watching again (agentresume.sweep)."""
    return _provider_window_reset(_provider_of_entry(key, e))


def _continue_at(q, body):
    """Turn on (`on: true`) or off the "continue" that goes out when this
    session's usage window or limit resets. On is sticky: it re-arms after each
    reset until turned off here (The owner, 2026-10-12). See panes/agentresume.py."""
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    if A._child_blocked(A._key(q, body)):
        return {"error": "child cancelled; use a fresh pane for new work"}
    s = A._get(A._pid(q), A._key(q, body))
    if not (body or {}).get("on"):
        A._resume_at.disarm(s.key)
        return {"ok": True, **s.snapshot()}
    if s.retired:
        return {"error": "this session has been ended — start a new one"}
    prompt = str((body or {}).get("prompt") or A._resume_at.PROMPT)[:2000]
    if not s.limit:
        A._resume_at.watch(s.key, s.pid, s.cwd, prompt, s.provider, reset_at=_window_reset(s),
                           sticky=True)
    else:
        reset = s.limit.get("reset") or A._meter_reset(s)
        A._resume_at.arm(s.key, s.pid, s.cwd, reset, prompt, sticky=True)
    return {"ok": True, **s.snapshot()}


def _fire_resume(key, e):
    """The ticker's hand: the limit has reset, send the armed prompt."""
    with A._SWAP:  # serialise scheduled sends with child cancellation
        if A.DISABLED or A._child_blocked(key):
            A._resume_at.disarm(key)
            return
        s = A._get(e.get("pid") or "workspace", key, cwd=e.get("cwd"), provider=e.get("provider"))
        if s.retired:
            A._resume_at.disarm(key)
            return
        if s.busy:
            # the user is already driving it; a second "continue" would only
            # land on top of what they typed. A sticky toggle waits for the next reset.
            A._resume_at.release(key)
            return
        s.touched = time.time()
        s._put({"kind": "notice", "text": "usage limit reset — sending the armed "
                                          f"“{e.get('prompt') or A._resume_at.PROMPT}”"})
        from .. import prompt_from
        prompt_from.note(s, e.get("prompt") or A._resume_at.PROMPT, "server")
        s.send(e.get("prompt") or A._resume_at.PROMPT)


def _fire_apiretry(key, e):
    """The ticker's hand for panes/apiretry.py: the API turned this session's turn away and the back-off is over, send
    "continue" as the composer would. A session the owner is driving (busy) or that is closed keeps nothing: his own turn decides."""
    from .. import apiretry
    with A._SWAP:
        if A.DISABLED or A._child_blocked(key):
            apiretry.drop(key)
            return
        s = A._get(e.get("pid") or "workspace", key, cwd=e.get("cwd"), provider=e.get("provider"))
        if s.retired or s.busy:
            apiretry.drop(key)
            return
        s.touched = time.time()
        s._put({"kind": "notice", "text": f"retry {e.get('tries', 1)} after {e.get('what') or 'an API refusal'}: sending "
                                          f"“{apiretry.PROMPT}” again"})
        from .. import prompt_from
        prompt_from.note(s, apiretry.PROMPT, "server")
        try:
            import fleetlog
            fleetlog.log("apiretry", "retry", res="llm", target=key, detail=f"try {e.get('tries')}: {e.get('text', '')[:80]}")
        except Exception:
            pass
        s.send(apiretry.PROMPT)


_AUTH_PUSH_AT = keep(globals(), "_AUTH_PUSH_AT", dict)
_AUTH_PUSH_CAP_S = 12 * 3600
_BILLING_ERR_RE = re.compile(r"billing|past.?due|payment|unsub|no.?plan|credit|disabled claude subscription", re.I)


def _api_alert(s, e, text=None):
    """A pane's API trouble that needs eyes: failing for 15 min (e = the entry), or a real auth/billing failure (`text`).
    Phone pushes for auth/billing are suppressed when the provider is inactive/paused and capped to once per 12 h."""
    from .. import apiretry, delegation
    prov = getattr(s, "provider", None) or (e.get("provider") if isinstance(e, dict) else None) or "anthropic"
    if e is not None:
        mins = round((time.time() - (e.get("first") or time.time())) / 60)
        msg = f"{e.get('what') or 'The API'} has refused {s if isinstance(s, str) else getattr(s, 'key', '')} turns for {mins} min; still retrying every 10 min"
        title = "API refusing turns"
    elif _BILLING_ERR_RE.search(str(text or "")):
        msg = "Billing or subscription error (not retried): " + str(text or "").strip()[:160]
        title = f"{prov.title()} billing needs attention"
    else:
        msg = "Login expired or rejected (API 401): this needs a login, it is not retried"
        title = f"{providers.get_adapter(prov).display_name} login needs attention"
    sessions = [s] if not isinstance(s, str) else []
    for t in list(A._SESSIONS.values()):
        try:
            if delegation.surface(t) and not t.retired and t not in sessions:
                sessions.append(t)
        except Exception:
            pass
    for t in sessions:
        try: t._put({"kind": "notice", "text": msg})
        except Exception: pass
    try:
        from .. import push
        if push.sleep_state().asleep():
            return
        if e is None:
            now = time.time()
            try:
                from .. import provider_status as PS
                snap = PS.snapshot(now=now)
                p_info = (snap.get("providers") or {}).get(prov) or {}
                if snap.get("primary") != prov and p_info.get("status") not in ("active", "stale"):
                    return
            except Exception:
                pass
            if now - float(_AUTH_PUSH_AT.get(prov) or 0.0) < _AUTH_PUSH_CAP_S:
                return
            _AUTH_PUSH_AT[prov] = now
        push.notify(title, msg, source="apiretry", key="apiretry")
    except Exception:
        pass


for _name in ("_poll", "_stream", "_checkpoints", "_checkpoint_diff", "_interrupt", "_deliver", "_permission",
              "_settings", "_new", "_resume", "_revive", "_close", "_star", "_missed_clear", "_forget", "_prune", "_continue_at"):
    globals()[_name] = _key_400(globals()[_name])
