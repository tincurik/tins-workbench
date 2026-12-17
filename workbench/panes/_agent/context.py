"""Connected reader, board, surface and dispatch context blocks."""
from pathlib import Path
import actionlog
import core
import hashlib
import json
import time

from .. import agent as A

# Ledger notes (signoff._notice) on their way to the model
LEDGER_HEAD = ("[Workbench ledger: what the owner clicked on his ledger and Unfinished list, and notes he left on your pages, since your last turn. "
               "These lines are for you, he does not see them. Do not repeat them to him.]")
LEDGER_NOTES_MAX = 30
LEDGER_NOTE_MAX = 800


def _bridge_state():
    try: st = json.loads(A._READING.read_text(encoding="utf-8"))
    except (OSError, ValueError): return None
    return st if isinstance(st, dict) and st.get("file") else None


def _bridge_block(st=None):
    """What the connected agent is told about the page being read — the same
    shape the VS Code hook injected, so the model's habits carry over."""
    st = st or A._bridge_state()
    if not st:
        return None
    txt = (st.get("text") or "").strip()
    # The path matters as much as the text: this block carries ONE page, and a
    # question about the paper often needs another. With the path in here the
    # agent can open the file itself instead of guessing where it lives
    # ("does it only see a page?" — 2026-09-02).
    where = st.get("path") or ""
    try: where = str(Path(where).resolve().relative_to(core.WS)).replace("\\", "/")
    except Exception: pass
    head = (f"[Reading Bridge] The user is reading {st['file']}, page {st.get('page')}"
            f"{' of ' + str(st['total']) if st.get('total') else ''}. ")
    if where:
        head += ("The file is at " + where + " — read other pages from it "
                 "yourself if the question needs more than this one. ")
    if not txt:
        return (head + "No extractable text on this page. Workbench will attach this one "
                "rendered page when the provider supports images; do not infer unseen content.")
    return (head + "Text of the page:\n\n" + txt[:8000] +
            "\n\nTo inspect this page visually, start a message with /reader-image.")


def _bridge_note(st):
    """One line: the page has not changed since it was sent in full."""
    head = (f"[Reading Bridge] Still on page {st.get('page')} of {st['file']}"
            f"{' (of ' + str(st['total']) + ')' if st.get('total') else ''}")
    if not (st.get("text") or "").strip():
        return head + "; there is no extractable text on this page."
    return head + " — its text is earlier in this conversation."


def _dispatch_batches(key, root=None):
    """State files of batches whose `notify.key` is this pane, newest first, terminal ones for a day."""
    out = []
    root = root or A._DISPATCH
    try:
        files = list(root.glob("*.json"))
    except OSError:
        return out
    for f in files:
        if f.name.endswith(".control.json"):
            continue
        try:
            st = json.loads(f.read_text(encoding="utf-8"))
            mtime = f.stat().st_mtime
        except (OSError, ValueError):
            continue
        if not isinstance(st, dict) or not isinstance(st.get("notify"), dict) or st["notify"].get("key") != key:
            continue
        if st.get("status") in ("completed", "failed") and time.time() - mtime > 86400:
            continue
        out.append({"path": str(f), "mtime": mtime, "st": st})
    out.sort(key=lambda b: -b["mtime"])
    return out


def _dispatch_block(batches):
    lines = []
    for b in batches:
        st = b["st"]
        head = f"batch {st.get('batch')}: {st.get('status')}"
        if st.get("reason"):
            head += f" ({str(st['reason'])[:200]})"
        if isinstance(st.get("resume_at"), (int, float)):
            head += " resumes " + time.strftime("%H:%M", time.localtime(st["resume_at"]))
        lines.append(head + f" — {b['path']}")
        for t in st.get("tasks") if isinstance(st.get("tasks"), list) else []:
            if not isinstance(t, dict):
                continue
            line = f"  {t.get('id')}: {t.get('status')} at {t.get('step')}"
            if t.get("merged"):
                line += f" merged {str(t['merged'])[:10]}"
            if t.get("reason"):
                line += f" — {str(t['reason'])[:160]}"
            if t.get("status") == "asking" and t.get("question"):
                q = t["question"] if isinstance(t["question"], dict) else {"question": t["question"]}
                line += f"\n    QUESTION for the user: {q.get('question')}"
                if q.get("options"):
                    line += f" Options: {q['options']}"
                if q.get("impact"):
                    line += f" Impact: {q['impact']}"
            lines.append(line)
    return "[Dispatch] Batches this pane coordinates:\n" + "\n".join(lines) + "\n" + A._DISPATCH_HOW


def _dispatch_note(batches):
    return "[Dispatch] " + "; ".join(f"batch {b['st'].get('batch')} {b['st'].get('status')}" for b in batches) + " — unchanged since last described."


def _board_state(key=""):
    """This agent's own Board channel (panes/board.py: one Board per agent), read by the Board's own loader so a
    malformed file reads as empty here too: a "now" that was a string raised AttributeError mid-send."""
    from .. import board
    return board._load(key or "")


def _board_block(st):
    """What the connected agent is told about the Board beside the chat."""
    now = st.get("now")
    if not isinstance(now, dict) or not now:
        return "[Board] The Board the user sees beside this chat is empty. " + A._BOARD_HOW
    by = now.get("by") if isinstance(now.get("by"), dict) else {}
    who = f" (put there by {by.get('title') or by.get('key')})" if by else ""
    head = f"[Board] On the Board{who}: {now.get('kind')} \"{now.get('title', '')}\""
    if now.get("ref"):
        head += f" — {now['ref']}"
    if now.get("item"):
        head += f" — rehearsal item {now['item']}"
    body = ""
    if now.get("kind") == "md" and now.get("text"):
        body = "\n\n" + str(now["text"])[:2000]
    return head + ". " + A._BOARD_HOW + body


def _board_note(st):
    now = st.get("now")
    if not isinstance(now, dict) or not now:
        return "[Board] The Board is still empty."
    return (f"[Board] Still showing {now.get('kind')} \"{now.get('title', '')}\" — "
            "described earlier in this conversation.")


# The knowledge base (tools/knowledge.py over registry/status): agents pull it with `python tools/knowledge.py "<words>"`.
# Its push into each turn was cut 24-11 (P0 context detox, analysis/workbench-brain-surgery/ARCHAEOLOGY.md C1/C2) and
# its code deleted 01-12; only this lookup stays.
def _knowledge_cards(prompt, root=None):
    """{"head": str, "cards": {area: text}} for this message; {} on any failure or after 4 s."""
    import subprocess
    import sys
    root = Path(root or core.WS)
    script = root / "tools" / "knowledge.py"
    if not script.is_file() or not (prompt or "").strip():
        return {}
    try:
        r = subprocess.run([sys.executable, str(script), "json", prompt[:4000]], capture_output=True, text=True,
                           timeout=4, cwd=str(root), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
    except Exception:                     # noqa: BLE001  the knowledge base never stops a turn
        return {}


def _kb_mount(prompt, project=None, since_epoch=None, root=None, seen_kbs=None, allow_private=False,
              title=None, sticky_project=None, state_out=None):
    """Mount project KB + kb_epoch delta via tools/kb.py; ('', since_epoch) on unrelated/error."""
    import sys
    root = Path(root or core.WS)
    tools = str(root / "tools")
    try:
        if tools not in sys.path: sys.path.insert(0, tools)
        import kb as _KB
        return _KB.mount(prompt or "", project=project, since_epoch=since_epoch, root=root, seen_kbs=seen_kbs,
                         allow_private=allow_private, title=title, sticky_project=sticky_project,
                         state_out=state_out), _KB.current_epoch(root=root)
    except Exception:                     # noqa: BLE001  the KB never stops a turn
        return "", since_epoch


class Context:
    # class-level defaults: sessions alive across a reload predate these
    keep_pending = None               # Gists held at a compaction, until the next turn
    kept_seen = ()                    # keeps.key of every Gist already carried
    drift_ledger = None               # the last summary's terms and their age (keeps.ledger)
    pins_held = ()                    # The owner's role/ownership sentences, carried after every compaction (keeps.pins)
    kb_epoch = None                   # last seen registry/kb_epoch.json integer for cross-pane delta

    # ---- conclusions a compaction dropped (keeps.py) -------------------
    def _keep_boundary(self, cid, preserved=()):
        """A compaction: hold the last Gists until its summary says which survived.

        "You lost context from your compaction." Every reply
        ends in a Gist line, so the conclusions are written down; the ones the
        summary drops go into the next turn (`_kept_text`). An earlier boundary
        still waiting (two compactions inside one long turn) is settled first.
        """
        from . import keeps
        from .. import prompt_from
        with self.lock:
            evs = list(self.events)
        gists = [(g, e.get("row")) for e in evs
                 if e.get("kind") == "text" and not e.get("parent")
                 for g in [keeps.gist(e.get("text"))] if g]
        # a role the owner gave in chat may never have been a Gist (burn 24-10, compaction-drops-assignments)
        self.pins_held = prompt_from.pins_after(evs, self.pins_held or ())
        k = self._keep_settle(dict(self.keep_pending or {}), None)
        k.update(id=cid, gists=gists[-keeps.LAST:], preserved=list(preserved), open=True)
        self.keep_pending = k
        self.save_meta()

    def _keep_summary(self, summary):
        """Score the held Gists against the summary that arrived. None: the
        provider shows no summary (Codex), so every held Gist counts as lost."""
        k = self.keep_pending
        if k and k.get("open"):
            k = self._keep_settle(dict(k), summary)
            old = k.get("drift") or []
            k["drift"] = old + [ln for ln in self._drift(summary) if ln not in old]
            self.keep_pending = k
            self.save_meta()

    def _drift(self, summary):
        """Lines the earlier summaries held for DRIFT_AGE compactions that this
        one dropped (keeps.drifted); the ledger then moves on to this summary.
        The owner's 5090 conclusion stood through nine summaries and the tenth lost it."""
        from . import keeps
        if summary is None:
            return []
        led = self.drift_ledger
        if led is None:
            led = self._drift_seed(summary)
        lost = keeps.drifted(led, summary, self.kept_seen or ())
        self.drift_ledger = keeps.ledger(summary, led)
        return lost

    def _drift_seed(self, summary):
        """A session that compacted before the ledger existed: its transcript's
        earlier summaries, oldest first, give the terms their age."""
        from . import keeps
        led = None
        f = A.transcript_path(self.cwd, self.sid) if self.sid else None
        if not f:
            return led
        try:
            with open(f, "rb") as fh:
                for raw in fh:
                    if b'"isCompactSummary"' not in raw:
                        continue
                    try: o = json.loads(raw)
                    except ValueError: continue
                    if not isinstance(o, dict) or o.get("isCompactSummary") is not True:
                        continue
                    c = (o.get("message") or {}).get("content")
                    text = c if isinstance(c, str) else "\n".join(
                        b.get("text") or "" for b in (c or []) if isinstance(b, dict))
                    if text.strip() and text.strip() != summary.strip():
                        led = keeps.ledger(text, led)
        except OSError:
            pass
        return led

    def _keep_settle(self, k, summary):
        from . import keeps
        if k.get("open"):
            lost = keeps.dropped(k.get("gists") or [], summary, self.kept_seen or (),
                                 k.get("preserved") or ())
            k["lost"] = [g for g in (k.get("lost") or []) if g not in lost] + lost
            k["open"] = False
            k.pop("gists", None)
        return k

    def _ledger_hear(self, text, limit=LEDGER_NOTE_MAX):
        """Keep a ledger note (signoff._notice) or a page note (annotate._leave) for the model's next turn. It starts none: he clicked, nothing is due yet."""
        one = " ".join(str(text).split())[:limit]                   # one paragraph: the block ends at a blank line for every reader of the owner's words
        with self.lock:
            self._ledger_notes = list(self._ledger_notes)[-(LEDGER_NOTES_MAX - 1):] + [one]
        self.save_meta()

    def _ledger_text(self):
        """The notes kept since the last turn, as one block, once, or None. The head is one injected_text.py knows, so no reader takes it for the owner's words."""
        with self.lock:
            notes, self._ledger_notes = list(self._ledger_notes), []
        self._ledger_taken = notes
        if notes:
            taken, self._act_notes = list(self._act_notes), []
            for mid in taken:                               # a page note's trail: this turn has it (a restart in between loses the id, never the note)
                actionlog.msg(mid, "comment-read", key=self.key)
        if not notes:
            return None
        self.save_meta()
        return LEDGER_HEAD + "\n" + "\n".join(notes)

    def _ledger_unsend(self):
        """The turn that carried the block never went out: the notes wait for the next one."""
        with self.lock:
            self._ledger_notes = (list(self._ledger_taken or ()) + list(self._ledger_notes))[-LEDGER_NOTES_MAX:]
        self._ledger_taken = []
        self.save_meta()

    def _kept_text(self):
        """The block of dropped Gists for the next ordinary turn, once, or None."""
        from . import keeps
        k = self.keep_pending
        if not k:
            return None
        k = self._keep_settle(dict(k), None)
        self.keep_pending = None
        pinned = list(self.pins_held or ())
        text, used, lines = keeps.carry(k.get("lost") or [], k.get("drift") or [], pinned)
        asks = self._open_asks()
        if asks:
            text = text + "\n\n" + asks if text else asks
        if used or lines:
            self.kept_seen = (list(self.kept_seen or ()) +
                              [keeps.key(g) for g in used + lines])[-200:]
        if used or lines or pinned:
            # the compact row says it happened: "kept N earlier conclusions"
            self._put({"kind": "compact_keep", "id": k.get("id"), "lines": used, "drift": lines,
                       **({"pins": pinned} if pinned else {})})
        self.save_meta()
        return text

    def _open_asks(self):
        """The "[The owner's open asks]" block for this pane's workers (keeps.asks_block), or None."""
        from . import keeps
        try: rows = [r for r in A._children().children(parent=self.key, slim=True) if r.get("delegate")]
        except Exception: return None
        return keeps.asks_block(rows, time.time())

    # ---- user-owned reply preferences ---------------------------------
    def _preference_boundary(self, boundary, system=False):
        """Record which revision a provider receives at a context boundary.

        Native CLIs read their global file when their process/thread starts,
        so no duplicate block is needed there. A changed file discovered while
        a process remains alive is queued into the next turn. ``system`` lets a
        provider with a system/developer instruction channel deliver a
        non-native source at launch instead of through that next turn.
        """
        from panes.agent_policy import preference_context
        prior = getattr(self, "preferences", {}) or {}
        current = preference_context(self.provider)
        receipt = dict(current["receipt"], boundary=boundary)
        changed = any(prior.get(key) != receipt.get(key) for key in ("source", "sha256"))
        fresh = boundary in ("start", "resume")
        if prior and not fresh and not system and not changed:
            # Another compact event is not another native load. Keep both the
            # queued block and its receipt (or the receipt of the sent turn).
            self.preferences = dict(prior, boundary=boundary)
            self.save_meta()
            return None
        need_block = not current["native"] or (changed and not fresh)
        block = None
        if need_block:
            if current["native"]:
                current = preference_context(self.provider, inject=True)
            block = current["block"]
            receipt = dict(current["receipt"], boundary=boundary)
            if block:
                receipt["delivery"] = "system" if system else "pending"
        self.preferences = receipt
        self._preference_pending = block if not system else None
        self.save_meta()
        return block if system else None

    def _kb_text(self, prompt="", project=None):
        """On-demand project KB + cross-pane kb_epoch delta; None on unrelated/quiet/slash turns."""
        try: theirs = getattr(self, "guest", None) or getattr(self, "ghost", False) or getattr(self, "_is_non_owner_account", bool)()
        except Exception: theirs = True   # guest/ghost/other account never gets the owner's KB or private rows
        if theirs or not prompt or prompt.lstrip().startswith("/") or "(Quiet turn: [quiet-turn])" in prompt:
            return None
        if not project or project == "workspace":         # worker in workspace: project named in its delegate record
            from .. import delegation
            project = ((delegation.record_of(getattr(self, "key", "")) or {}).get("delegate") or {}).get("project")
        proj = project if project and project != "workspace" else None
        seen, ctx_now = getattr(self, "_kb_seen", None), getattr(self, "ctx_used", 0) or 0
        if not isinstance(seen, dict) or (seen.get("ctx") and ctx_now and ctx_now < seen["ctx"] * 0.66):
            seen = {"ctx": ctx_now, "kbs": {}}
        seen["ctx"], self._kb_seen = max(seen.get("ctx") or 0, ctx_now), seen
        from ..roles import of_session
        txt, ep = _kb_mount(prompt, project=proj, since_epoch=self.kb_epoch, seen_kbs=seen["kbs"], allow_private=of_session(self) in ("front", "front-solo"),
                            title=getattr(self, "name", None) or getattr(self, "title", None), sticky_project=seen.get("active_project"),
                            state_out=seen)
        if ep is not None: self.kb_epoch = ep
        cap_proj = proj or seen.get("direct_project")
        cap = self._capsule_text(cap_proj) if cap_proj else None
        return "\n\n".join(x for x in (cap, txt) if x) or None

    def _capsule_text(self, project):
        """tools/project_capsule.py for this pane's project: in full once, again only when it changed or after a compaction."""
        try:
            import sys
            tools = str(Path(core.WS) / "tools")
            if tools not in sys.path: sys.path.insert(0, tools)
            import project_capsule
            txt = project_capsule.capsule(core.proot(project), root=core.WS)
        except Exception:                 # noqa: BLE001  the capsule never stops a turn
            return None
        return txt if txt and not self._seen_unchanged("capsule_seen", hashlib.sha1(txt.encode()).hexdigest()) else None

    def _preference_text(self, prompt=None):
        """A pending/changed revision for the next ordinary user turn, plus live KB mount when matched."""
        from panes.agent_policy import preference_context
        current = preference_context(self.provider)
        prior = getattr(self, "preferences", {}) or {}
        if not prior and current["native"] and current["receipt"].get("delivery") == "native":
            self.preferences = dict(current["receipt"], boundary="start")
            self.save_meta()
            changed = False
        else:
            changed = any(current["receipt"].get(key) != prior.get(key) for key in ("source", "sha256"))
        if changed:
            forced = preference_context(self.provider, inject=True)
            self.preferences = dict(forced["receipt"], boundary="refresh")
            if forced["block"]:
                self.preferences["delivery"] = "turn"
            self._preference_pending = forced["block"]
        block = getattr(self, "_preference_pending", None)
        self._preference_pending = None
        if block and self.preferences.get("delivery") == "pending":
            self.preferences["delivery"] = "turn"
        if changed or block:
            self.save_meta()
        kb_block = self._kb_text(prompt, project=getattr(self, "pid", None)) if isinstance(prompt, str) and prompt else None
        if kb_block:
            block = f"{block}\n\n{kb_block}" if block else kb_block
        return block

    # ---- process -------------------------------------------------------
    def _bridge_text(self):
        """Full page text, or the one-line reminder — see BRIDGE_EVERY."""
        st = A._bridge_state()
        if not st:
            return None
        seen = self.bridge_seen or {}
        key = f"{st.get('path')}#{st.get('page')}"
        ctx_now = self.ctx_used or 0
        # a window that shrank by a third is a compaction: the page went with it
        shrank = bool(seen.get("ctx")) and ctx_now and ctx_now < seen["ctx"] * 0.66
        stale = (seen.get("key") != key
                 or self.turns - seen.get("turn", -10 ** 6) >= A.BRIDGE_EVERY
                 or shrank)
        if not stale:
            # remember the high-water mark, not the reading at send time: the
            # window is often still 0 on the turn the page went in, and a
            # compaction can only be seen as a DROP from the peak
            seen["ctx"] = max(seen.get("ctx") or 0, ctx_now)
            self.bridge_seen = seen
            return A._bridge_note(st)
        self.bridge_seen = {"key": key, "turn": self.turns, "ctx": ctx_now}
        return A._bridge_block(st)

    def _bridge_visual(self, explicit=False):
        """Return one selected page image, or an honest text-only result."""
        if not self.bridge:
            return ({"text": "[Reader visual] Unavailable: this agent is not connected to the Reader."}
                    if explicit else None)
        st = A._bridge_state()
        if not st or not st.get("path") or not st.get("page"):
            return ({"text": "[Reader visual] Unavailable: the connected Reader has no PDF page selected."}
                    if explicit else None)
        empty = not (st.get("text") or "").strip()
        if not explicit and not empty:
            return None
        label = (f"{st.get('file') or Path(st['path']).name}, page {st.get('page')}"
                 f"{' of ' + str(st['total']) if st.get('total') else ''}")
        from .. import providers
        if not providers.get_adapter(self.provider).caps.supports_reader_visual:
            return {"text": (f"[Reader visual] Unavailable for {label}: the {self.provider} "
                             "Workbench transport is text-only. No visual reading was attempted.")}
        try:
            from panes import reader
            rendered = reader._render_page_attachment(st["path"], st["page"])
        except Exception as e:
            return {"text": f"[Reader visual] Unavailable for {label}: {type(e).__name__}: {e}"}
        identity = rendered["identity"]
        seen = getattr(self, "bridge_visual_seen", {}) or {}
        if not explicit and seen.get("identity") == identity:
            return None
        self.bridge_visual_seen = {"identity": identity, "page": rendered["page"],
                                   "rel": rendered["rel"]}
        return {**rendered,
                "text": (f"[Reader visual] Attached {rendered['rel']}, page {rendered['page']} "
                         f"of {rendered['total']} ({rendered['width']}x{rendered['height']}, "
                         f"identity {identity[:12]}). This image is only that page.")}

    def _surface_text(self):
        """Tell every provider how to control the pane this session follows."""
        pane = getattr(self, "surface", None)
        if pane not in ("reader", "figures"):
            return None
        example = (f'python workbench/panes/surface.py {self.key} reader "papers/book.pdf" --page 12'
                   if pane == "reader" else
                   f'python workbench/panes/surface.py {self.key} figures "figure_name.png"')
        return (f"[Connected Surface] This chat follows the {pane} pane. You can bring content up "
                f"for the user by running `{example}`. Use workspace-relative paths. Only do this "
                "when it helps the current task or the user asks to see something.")

    def _seen_unchanged(self, attr, v):
        """Was `v` already told (self.<attr>) and the window has not shrunk by a third since (a compaction drops
        what was told)? Keeps the window's high-water mark, not the reading at send time."""
        seen = getattr(self, attr, None) or {}
        ctx_now = getattr(self, "ctx_used", 0) or 0
        shrank = bool(seen.get("ctx")) and ctx_now and ctx_now < seen["ctx"] * 0.66
        if seen.get("v") == v and not shrank:
            seen["ctx"] = max(seen.get("ctx") or 0, ctx_now)
            setattr(self, attr, seen)
            return True
        setattr(self, attr, {"v": v, "ctx": ctx_now})
        return False

    def _dispatch_text(self):
        """Dispatch batches this pane coordinates: in full when something changed, else one line."""
        batches = A._dispatch_batches(self.key)
        if not batches:
            return None
        v = tuple((b["path"], b["mtime"]) for b in batches)
        return A._dispatch_note(batches) if self._seen_unchanged("dispatch_seen", v) else A._dispatch_block(batches)

    def _board_text(self):
        """What is on the Board: in full when it changed since last told, else one line."""
        st = A._board_state(self.key)
        return A._board_note(st) if self._seen_unchanged("board_seen", st.get("v")) else A._board_block(st)
