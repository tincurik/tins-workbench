"""Letters: agents ask the owner for a ruling; he answers from the header (The owner, 2026-10-07).

An agent posts one short question (text <= 140 characters, default <= 100, detail in --link) with what it will do
if nobody answers:

    python workbench/letters.py ask --from "burn retro" --text "Keep the window tail on?" \
        --default "leave it on" [--link analysis/burn-2026-10-05/RETRO.md]

The header shows an envelope right of "add a pane": closed with a red count while
there are unread letters, open when there are none (static/letters.js; the phone
top bar has the same button). Opening the list marks the letters read. Each row has
a reply box and a dismiss.

NON-BLOCKING. `ask` returns at once with the letter's id. A non-interactive agent
(burn worker, retro, fixer, delegate worker, scheduled job) states its default and
goes on with it; it never waits. An interactive pane may block on `wait <id>`.

WAITING IS NEVER FOREVER ("if i dont answer and he thinks he can
decide on his own bcs hes blocked by it he can decide"). An agent blocked by an
unanswered letter may make the call itself and record it: `decide <id> --text
"<what and why>"`. The letter stays in the list, marked decided by the agent and
not unread; the owner can still overrule it with a reply (it reaches the sender or its
successor like any answer) or dismiss it, which lets the decision stand.

HOW AN ANSWER COMES BACK. The simplest path that already exists: the completion
outbox (completion_outbox.py). `ask` records the sender's pane key and project
($WB_AGENT_KEY, $WB_PROJECT, set on every Workbench agent CLI). A reply enqueues
one outbox event for that pane: a live idle session gets one automatic turn with
the answer, a busy one gets it when idle, a hibernated one a notice. A dismissal
is a notice only, no turn. A sender with no pane (a headless `claude -p`, a
scheduled job) gets nothing pushed; the answer stays in the store and whoever
picks the work up next reads it with `answers --from <who>`, which marks them
taken. `wait` silences the outbox turn for its letter, so an interactive pane
that waited is not woken a second time with the same answer.

STORE. One JSONL under the Workbench home, `~/.claude/workbench-agent/letters.jsonl`
($WB_LETTERS overrides), shared by every checkout and worktree on the machine, so
a burn worker in fun-burn/ posts to the same inbox the live server shows. Writes go
through jsonledger.mutate (thread lock + file lock, atomic replace); the CLI writes
the file itself and needs no server. Closed letters, and decided ones the owner left alone,
older than KEEP_DAYS are dropped on the next write.

PUSH ("they should be instant"). The page holds one server-sent stream,
/api/letters/stream (below, `_Stream`); every post, answer, decision, dismissal or read, from the
CLI or the page, reaches every open page within about half a second. The slow poll in letters.js is
only the fallback for a dropped stream.
"""
import json
import os
import random
import re
import sys
import threading
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:                # so `python letters.py ...` works
    sys.path.insert(0, str(_HERE.parent))
from jsonledger import read_all, mutate as _mutate_file   # noqa: E402
try:
    from ._live import keep
except ImportError:                                    # `python letters.py` as a plain module
    from panes._live import keep

# OFF ("dont scrap the whole thing but turn it off for now before i find a better use i mean cut it out but
# keep the code"): no envelope (static/letters.js ON, kept equal by test_letters), no phone ping (push.watch_letters),
# no loop letter (agentloop._ask_owner). The store stays: approval.py and vault.py grants are answered letters, asked in chat.
ON = False

STATES = ("open", "decided", "answered", "dismissed")
PENDING = ("open", "decided")                     # still in the list; the owner may answer either
OWNER_KEY = ("answered", "dismissed")                     # closed by the owner
KEEP_DAYS = 30
# A letter is one short question the owner answers at a glance (23-10-2026: "we need to limit the letters to simple and
# short im not reading big letters"; before that, 2026-10-11: "dont see full question bcs its too long"). Over
# these limits a letter is never refused or dropped: it is rewritten short and simple (simplify, below) and the full
# original is kept in the file it links to ("dont chuck away the long and complex ones just dumb them
# down"). The last 50 letters before the cap had a median text of 234 characters, 35 of 50 over 140.
TEXT_MAX, DEFAULT_MAX, DECISION_MAX, ANSWER_MAX = 140, 100, 200, 1000
SHORT_MAX = DEFAULT_MAX
_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def path():
    return Path(os.environ.get("WB_LETTERS") or
                Path.home() / ".claude/workbench-agent/letters.jsonl")


class LetterError(ValueError):
    pass


# ── quiet hours ("why am i getting a letter if u know im sleeping") ────────────────────────────────
# The owner's quiet hours are his sleep state (tools/sleep.py, 25-10-2026: "my quiet hours arent 11-8 they are from when i say
# im going to bed to when i say im awake"), the same one panes/push.py and the GPU queue read. While he is asleep `ask`
# does not wake him: it records the sender's default as a decision (state decided, as `decide` writes it). Only
# --needs-tin (money, history rewrite, personal data) still posts, held out of his inbox until he says he is awake.
NEEDS_OWNER_WHY = "money, history rewrite, or personal data"


def asleep(now=None):
    """True while the owner is asleep by his own word. An unreadable setting is awake: it must never block a letter."""
    try:
        try:
            from . import push
        except ImportError:                                # the CLI imports this file as a plain module
            from panes import push
        return bool(push.in_quiet(push.settings()))
    except Exception:
        return False


def _num(v, d=0.0):
    try:
        return d if isinstance(v, bool) or v is None else float(v)
    except (TypeError, ValueError):
        return d


def held(it, now=None):
    """True while a --needs-tin letter waits for the owner to wake: it is not in his inbox yet. A letter is held only for the
    sleep period it was posted in (a later night does not hide it again). Old letters held by a clock still use hold_until."""
    if it.get("hold_sleep"):
        try:
            from . import push
        except ImportError:
            from panes import push
        try:
            sl = push.sleep_state()
            return bool(asleep() and sl.since() <= _num(it.get("created")))
        except Exception:
            return False
    return _num(it.get("hold_until")) > (time.time() if now is None else now)


def _clean(s, limit):
    """One line: letters are short, the dropdown has no room for paragraphs."""
    return " ".join(str(s or "").split())[:limit]


_SENTENCE_END = re.compile(r"[.!?][\"')\]]*\s+[A-Z0-9\"']")


def too_long(text, default=""):
    """True when the letter is not yet one short plain question: over the limits, or more than one sentence/question."""
    text, default = _clean(text, None), _clean(default, None)
    return (len(text) > TEXT_MAX or len(default) > DEFAULT_MAX or bool(_SENTENCE_END.search(text))
            or text.count("?") > 1)


def fit(text, limit=TEXT_MAX):
    """The cut-down fallback: the first sentence, cut at a word boundary within `limit`."""
    s = _clean(text, None)
    m = _SENTENCE_END.search(s)
    if m:
        s = s[:m.start() + 1]
    if len(s) <= limit:
        return s
    return s[:limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:.-") + "…"


# The detail of a rewritten letter (and the context behind it) lives next to the store, not in a checkout, so a worker in
# any worktree writes where the live server serves it: link "letters-detail/<file>", served by /api/letters/file.
DETAIL_LINK = "letters-detail/"


def detail_dir():
    return path().parent / "detail"


def spill(name, body):
    """Write the detail of a letter to a file the owner can open from it; returns the value for the letter's link."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")[:40] or "letter"
    detail_dir().mkdir(parents=True, exist_ok=True)
    while True:                       # two sends in one second can draw the same 3 digits: never overwrite the first
        fname = f"{time.strftime('%Y-%m-%d-%H%M%S')}-{slug}-{random.randrange(1000):03d}.md"
        try:
            with open(detail_dir() / fname, "x", encoding="utf-8") as f:
                f.write(str(body).rstrip() + "\n")
            return DETAIL_LINK + fname
        except FileExistsError:
            continue


# ── making a long letter short and simple ("dont chuck away the long and complex ones just dumb
# them down and make them short and simple") ─────────────────────────────────────────────────────────────────────
# A letter is never refused for its length. post() hands a long or complex one to a cheap model (Haiku, one call, no
# tools, run in a temp dir so no project instructions are loaded: ~0.2 cents, ~8 s) that writes one short plain
# question and a plain default; if the call fails or its answer is not short enough, the first sentence is used. Either
# way the full original is kept in a detail file the letter links to.
REWRITE_MODEL, REWRITE_TIMEOUT = "haiku", 60
# Tries before the first-sentence cut: Haiku, Haiku again told what was wrong, then Sonnet. All of them together stay
# under REWRITE_BUDGET seconds, inside the 90 s the posting scripts give the CLI.
REWRITE_TRIES, REWRITE_BUDGET = (("haiku", False), ("haiku", True), ("sonnet", True)), 75
_REWRITE_PROMPT = """Rewrite this letter for the owner, who reads it at a glance and has no context. Keep the meaning and the question.
- text: ONE plain question in everyday words, a single sentence, at most 120 characters, that he can answer yes/no or by picking one option. No jargon or file names unless he needs them.
- default: what happens if he never answers, plain words, at most 80 characters.
Answer with only this JSON: {{"text": "...", "default": "..."}}

From: {sender}
Letter: {text}
Default: {default}
"""


def _run_claude(prompt, model=None, timeout=None):
    """(answer text, the raw JSON dict) from one `claude -p` call: no tools, no session, in a temp dir. Raises on failure."""
    import shutil
    import subprocess
    import tempfile
    exe = shutil.which("claude") or "claude"
    with tempfile.TemporaryDirectory(prefix="letter-rewrite-") as cwd:
        r = subprocess.run([exe, "-p", "--model", model or REWRITE_MODEL, "--max-turns", "1", "--no-session-persistence",
                            "--tools", "", "--output-format", "json"], input=prompt.encode("utf-8"),
                           capture_output=True, cwd=cwd, timeout=timeout or REWRITE_TIMEOUT,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    d = json.loads(r.stdout.decode("utf-8", "replace"))
    if d.get("is_error"):
        raise RuntimeError(str(d.get("result"))[:200])
    return str(d.get("result") or ""), d


def _fleetlog(**kw):
    """The rewrite spends an LLM call: one fleetlog row (tools/fleetlog.py is stdlib only; never raises)."""
    try:
        mod = sys.modules.get("fleetlog")
        if mod is None:
            import importlib.util
            spec = importlib.util.spec_from_file_location("fleetlog", _HERE.parent.parent / "tools" / "fleetlog.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules["fleetlog"] = mod
            spec.loader.exec_module(mod)
        mod.log("letters", "rewrite", res="llm", target=kw.pop("model", REWRITE_MODEL), **kw)
    except Exception:                                    # noqa: BLE001
        pass


def _try_rewrite(text, default, sender, model, why, deadline):
    """One model call: (text, default) when it is short enough, else raises (and logs the failure)."""
    t0 = time.time()
    prompt = _REWRITE_PROMPT.format(sender=sender or "an agent", text=text, default=default or "(none given)")
    if why:
        prompt += f"\nYour last try was not accepted ({why}). Make it shorter and simpler: one sentence, one question mark at most.\n"
    try:
        out, d = _run_claude(prompt, model, max(10, min(REWRITE_TIMEOUT, deadline - t0)))
        u = (d or {}).get("usage") or {}
        obj = json.loads(out[out.find("{"):out.rfind("}") + 1])
        t, df = _clean(obj.get("text"), None), _clean(obj.get("default"), None)
        if not t or too_long(t, df) or (default and not df):
            raise ValueError("the rewrite is not short enough")
        _fleetlog(model=model, seconds=time.time() - t0, tokens_in=(u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0),
                  tokens_out=u.get("output_tokens"), detail=f"letter from {sender}")
        return t, df
    except Exception as e:                               # noqa: BLE001  timeout, no claude, bad JSON, too long
        _fleetlog(model=model, seconds=time.time() - t0, outcome="fail", detail=f"{type(e).__name__}: {e}"[:200])
        raise


def _model_rewrite(text, default, sender=""):
    """(text, default) from the model, or None when every try failed or was not short enough (see REWRITE_TRIES)."""
    if os.environ.get("WB_LETTERS_NO_MODEL") == "1":
        return None
    deadline, why = time.time() + REWRITE_BUDGET, ""
    for model, tell in REWRITE_TRIES:
        if deadline - time.time() < 10:
            break
        try:
            return _try_rewrite(text, default, sender, model, why if tell else "", deadline)
        except Exception as e:                           # noqa: BLE001
            why = f"{type(e).__name__}: {e}"[:80]
    return None


def simplify(text, default="", link="", sender="", use_model=True):
    """(text, default, link, how) for a letter that is too long or complex: short and simple, the original kept in a file the
    link points to. how is "model" or "cut" (first sentence). A letter that is already short comes back unchanged."""
    text, default, link = _clean(text, None), _clean(default, None), _clean(link, 300)
    if not too_long(text, default):
        return text, default, link, ""
    got = _model_rewrite(text, default, sender) if use_model else None
    how = "model" if got else "cut"
    new_text, new_default = got or (fit(text), fit(default, DEFAULT_MAX))
    body = (f"# The full letter\n\nFrom: {sender or 'an agent'}\n\n{text}\n\nIf no answer: {default or '(none given)'}\n"
            + (f"\nContext file: {link}\n" if link else "")
            + f"\n(The inbox shows a short version, written by {'a model' if got else 'cutting to the first sentence'}: "
              f"{new_text})\n")
    return new_text, new_default, spill(sender or "letter", body), how


def _new_id():
    n, out = int(time.time() * 1000), ""
    while n:
        n, r = divmod(n, 36)
        out = _ALPHABET[r] + out
    return "l" + out + "".join(random.choice(_ALPHABET) for _ in range(3))


def _prune(items, now):
    cut = now - KEEP_DAYS * 86400
    return [it for it in items if it.get("state") == "open" or
            _num(it.get("closed") or it.get("decided"), now) >= cut]


def _find(items, id_):
    it = next((x for x in items if x.get("id") == id_), None)
    if it is None:
        raise LetterError(f"no letter {id_}")
    return it


# ── the store ──────────────────────────────────────────────────────────────

def mutate(file, fn):
    """A write: jsonledger's, then wake every held stream that is waiting in this process.
    A write by another process (the CLI) reaches them through the file's signature."""
    out = _mutate_file(file, fn)
    _poke()
    return out


def post(text, sender="", link="", default="", project="", key="", sid="", hold_until=0, needs_owner="", hold_sleep=False):
    """Never refused for length: a long or complex letter is rewritten short and simple (simplify), the original kept
    in the file the letter links to."""
    text = _clean(text, None)
    if not text:
        raise LetterError("a letter needs its question")
    text, default, link, how = simplify(text, default, link, _clean(sender, 60))
    now = time.time()
    it = {"id": _new_id(), "created": now, "from": _clean(sender, 60) or "an agent",
          "text": text, "link": _clean(link, 300), "default": default,
          "project": _clean(project, 60), "key": _clean(key, 80), "sid": _clean(sid, 80),
          "state": "open", "read": None, "answer": "", "closed": None, "taken": None}
    if how:
        it["simplified"] = how
    if needs_owner:
        it["needs_owner"] = _clean(needs_owner, 140)
    if hold_until:
        it["hold_until"] = hold_until
    if hold_sleep:
        it["hold_sleep"] = True

    def add(items):
        return _prune(items, now) + [it], it
    return mutate(path(), add)


def ask(text, sender="", link="", default="", project="", key="", sid="", needs_owner="", now=None):
    """What `letters.py ask` does. While he is awake: post (open, the owner answers). While he is asleep (tools/sleep.py): nothing
    reaches him; the sender's default is recorded as a decision (state decided, read, quiet=True) and the sender goes on
    with it. --needs-tin (its reason required) posts even then, but held until he says he is awake. Returns the letter."""
    needs_owner = _clean(needs_owner, 140)
    if not asleep(now):
        return post(text, sender, link, default, project, key, sid, needs_owner=needs_owner)
    if needs_owner:
        return post(text, sender, link, default, project, key, sid, hold_sleep=True, needs_owner=needs_owner)
    text = _clean(text, None)
    if not text:
        raise LetterError("a letter needs its question")
    text, default, link, how = simplify(text, default, link, _clean(sender, 60), use_model=False)
    t = time.time() if now is None else now
    decision = fit("quiet hours: " + (default or "no default given, used own judgment"), DECISION_MAX)
    it = {"id": _new_id(), "created": t, "from": _clean(sender, 60) or "an agent", "text": text, "link": link,
          "default": default, "project": _clean(project, 60), "key": _clean(key, 80), "sid": _clean(sid, 80),
          "state": "decided", "read": t, "answer": "", "closed": None, "taken": None,
          "decision": decision, "decided": t, "quiet": True}
    if how:
        it["simplified"] = how
    return mutate(path(), lambda items: (_prune(items, t) + [it], it))


def _from_detail(it):
    """(text, default, link) of the letter as first written, read back from its detail file; None when it is not there."""
    try:
        body = (detail_dir() / it["link"][len(DETAIL_LINK):]).read_text(encoding="utf-8")
        text = body.split("From:", 1)[1].split("\n\n", 1)[1].split("\n\nIf no answer:", 1)[0]
        default = body.split("If no answer:", 1)[1].split("\n", 1)[0].strip()
        link = body.split("Context file:", 1)[1].split("\n", 1)[0].strip() if "Context file:" in body else ""
        return text.strip(), ("" if default == "(none given)" else default), link
    except (KeyError, IndexError, OSError):
        return None


def simplify_open():
    """Rewrite the open and decided letters that are long or complex, in place (id, state and read flag kept, so
    answers still reach the sender); a letter that was only cut to its first sentence gets another try from its
    original. Returns [(id, how)]."""
    done = []
    for it in letters("all"):
        if it.get("state") not in PENDING:
            continue
        again = it.get("simplified") == "cut" and it.get("link", "").startswith(DETAIL_LINK) and _from_detail(it)
        if it.get("simplified") and not again:
            continue
        if not again and not too_long(it.get("text"), it.get("default")):
            continue
        text, default, link = again or (it["text"], it.get("default", ""), it.get("link", ""))
        t, df, ln, how = simplify(text, default, link, it.get("from", ""))
        if again and how == "cut":
            continue                                     # still no better: leave the old one and its file

        def apply(items, id_=it["id"], t=t, df=df, ln=ln, how=how, was=it.get("original") or it["text"]):
            x = _find(items, id_)
            x.update(text=t, default=df, link=ln, simplified=how, original=was)
            return items, x
        mutate(path(), apply)
        done.append((it["id"], how))
    return done


def letters(state=None, sender=None):
    out = read_all(path())
    if state and state != "all":
        out = [it for it in out if it.get("state") == state]
    if sender:
        out = [it for it in out if sender.lower() in str(it.get("from", "")).lower()]
    return out


def get(id_):
    return _find(read_all(path()), id_)


def mark_read(ids=None):
    """Opening the list reads every open letter it showed (all open ones when ids is None)."""
    if ids is not None:
        if not isinstance(ids, (list, tuple, set)) or not all(isinstance(x, str) for x in ids):
            raise LetterError("ids must be a list of strings")
    now, want = time.time(), None if ids is None else set(ids)

    def apply(items):
        n = 0
        for it in items:
            if it.get("state") == "open" and not it.get("read") and (want is None or it["id"] in want):
                it["read"], n = now, n + 1
        return items, n
    return mutate(path(), apply)


def _close(id_, state, answer="", via=""):
    now = time.time()

    def apply(items):
        it = _find(items, id_)
        if it.get("state") not in PENDING:
            raise LetterError(f"letter {id_} is already {it.get('state')}")
        it.update(state=state, answer=answer, closed=now, read=it.get("read") or now, via=via)
        return items, dict(it)
    it = mutate(path(), apply)
    it["delivery"] = _deliver(it)
    return it


def answer(id_, text, via="cli"):
    """`via` records where the answer came from: "ui" only from the page's route below when the server saw a browser's same-origin
    request (server.py do_POST sets body["_ui"] from Sec-Fetch-Site, a header page script cannot forge and the server
    strips from the client's own body), "http" for any other POST, "cli" from the command line. tools/vault.py honours a vault grant only when it was answered "ui" (22-10-2026)."""
    text = str(text or "").strip()[:ANSWER_MAX]
    if not text:
        raise LetterError("the answer is empty")
    return _close(id_, "answered", text, via)


def dismiss(id_):
    return _close(id_, "dismissed")


def decide(id_, text):
    """The asker was blocked and made the call itself. Nothing is delivered: the decider
    knows. The letter stays in the owner's list, read, until he overrules or dismisses it."""
    text = fit(text, DECISION_MAX)
    if not text:
        raise LetterError("say what you decided and why")
    now = time.time()

    def apply(items):
        it = _find(items, id_)
        if it.get("state") != "open":
            raise LetterError(f"letter {id_} is already {it.get('state')}")
        it.update(state="decided", decision=text, decided=now, read=it.get("read") or now)
        return items, dict(it)
    return mutate(path(), apply)


def acted(ids):
    """The sender carried out these answers (`letters.py acted <id>`). `taken` only says they were printed (24-10: three
    answered letters were taken and never carried out)."""
    now, want = time.time(), set(ids)

    def apply(items):
        n = 0
        for it in items:
            if it["id"] in want and it.get("state") in OWNER_KEY and not it.get("acted"):
                it["acted"], it["taken"], n = now, it.get("taken") or now, n + 1
        return items, n
    n = mutate(path(), apply)
    if not n:
        raise LetterError("no answered or dismissed letter with that id that is not already acted on")
    return n


UNACTED_AFTER_S = 3600


def unacted(now=None, after=UNACTED_AFTER_S):
    """Answered letters (The owner's reply) nobody has carried out after `after` seconds. A dismissal needs no action."""
    now = time.time() if now is None else now
    return [it for it in letters("answered") if not it.get("acted") and now - (it.get("closed") or now) >= after]


def take(ids):
    """A successor has read these answers; `answers` will not show them again."""
    now, want = time.time(), set(ids)

    def apply(items):
        for it in items:
            if it["id"] in want and not it.get("taken"):
                it["taken"] = now
        return items, len(want)
    return mutate(path(), apply)


# ── delivery: the completion outbox ────────────────────────────────────────

def event_id(it):
    return "letter-" + it["id"]


def message(it):
    q = f'your letter {it["id"]} ("{it["text"]}")'
    had = it.get("decision")
    if it["state"] == "answered":
        return f"The owner answered {q}:\n{it['answer']}" + (
            f"\n\nYou had decided: {had}. Where his answer differs, it overrules that." if had else "")
    if had:
        return f"The owner dismissed {q}. Your decision stands: {had}"
    return f"The owner dismissed {q}. Go with your default" + (f": {it['default']}." if it.get("default") else ".")


def _outbox():
    try:
        from . import completion_outbox
    except ImportError:                                # the CLI imports this file as a plain module
        from panes import completion_outbox
    return completion_outbox.Outbox()


def _deliver(it):
    """Mail the outcome to the sender's pane. No pane: stored only, read by `answers`."""
    if not it.get("key"):
        return "stored"
    try:
        _outbox().enqueue(project=it.get("project") or "workspace", parent_key=it["key"],
                          attempt_id=event_id(it), outcome="success", summary=message(it),
                          source="letter:" + it["id"], event_id=event_id(it),
                          wake=it["state"] == "answered")
        return "pane"
    except Exception as e:                             # the answer is stored either way
        return f"stored (outbox: {type(e).__name__}: {e})"[:200]


def _silence(it):
    """`wait` saw the answer itself: no second turn for the same letter."""
    if not it.get("key"):
        return
    try:
        box = _outbox()
        box.silence(event_id(it))
        box.read(event_id(it))
    except Exception:
        pass


# ── routes (static/letters.js) ─────────────────────────────────────────────

def _public(it):
    return {k: it.get(k) for k in ("id", "created", "from", "text", "link", "default",
                                   "project", "key", "state", "read", "decision", "decided")}


def next_release(all_items=None):
    """Epoch seconds of the earliest clock hold (old letters) still running, 0 when none: a page re-lists then. Sleep holds
    end when the owner says he is awake; the stream watches that state instead."""
    now = time.time()
    src = letters("all") if all_items is None else all_items
    return min((_num(it.get("hold_until")) for it in src
                if it.get("state") == "open" and _num(it.get("hold_until")) and not it.get("hold_sleep") and held(it, now)), default=0)


def _list_payload(src):
    now = time.time()
    items = [it for it in src if it.get("state") in PENDING and not held(it, now)]
    items.sort(key=lambda it: _num(it.get("created")), reverse=True)
    return {"letters": [_public(it) for it in items],
            "unread": sum(1 for it in items if it["state"] == "open" and not it.get("read")), "now": time.time()}


def _list(q):
    return _list_payload(letters("all"))


# ── push: one held stream per page (static/letters.js) ─────────────────────
# A letter shows within a second in every open page, not on the next poll (# "i shouldnt have to refresh to get new notifications ... they should be instant"). The CLI writes
# the store file from its own process and tells nobody, so the stream watches the file's signature
# (mtime + size, one stat) every STREAM_TICK; a write made inside this process (an answer or a
# dismissal from the page) wakes the streams at once through _WAKE. The same held-response shape as
# /api/agent/stream (panes/_agent/transport.py): a GET with one argument, so no X-Workbench header
# (an EventSource cannot send one), read-only, and the handler's own thread is the connection.
#
#   event: list   the whole list, what /api/letters/list answers; first frame and after every change
#   event: hb     keepalive, a real event so the page's stall watchdog sees it
#   event: bye    closed on purpose (evicted: more than STREAM_MAX pages held a stream)
STREAM_MAX = 24
STREAM_TICK = 0.4        # seconds: the longest a CLI write waits to be seen
STREAM_HB = 15.0         # seconds

_STREAMS = keep(globals(), "_STREAMS", list)
_STREAM_LOCK = keep(globals(), "_STREAM_LOCK", threading.Lock)
_WAKE = keep(globals(), "_WAKE", threading.Condition)


def _poke():
    with _WAKE:
        _WAKE.notify_all()


def _sig():
    try:
        st = path().stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


class _Stream:
    """One held SSE response; server.py's _dispatch calls `.sse(handler)` and gives it the socket."""
    closed = False

    def evict(self):
        self.closed = True
        _poke()

    def sse(self, h):
        with _STREAM_LOCK:
            _STREAMS.append(self)
            while len(_STREAMS) > STREAM_MAX:
                _STREAMS.pop(0).evict()
        try:
            self._run(h)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError, ValueError):
            pass                                       # the page went away; that is normal
        finally:
            with _STREAM_LOCK:
                if self in _STREAMS:
                    _STREAMS.remove(self)

    def _run(self, h):
        h.close_connection = True                      # no keep-alive: the body ends at close
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Cache-Control", "no-store")
        h.send_header("Connection", "close")
        h.send_header("X-Accel-Buffering", "no")
        h.end_headers()
        if h.command == "HEAD":
            return
        w = h.wfile

        def frame(name, obj, retry=None):
            b = ("retry: %d\n" % retry) if retry is not None else ""
            w.write((b + "event: %s\ndata: %s\n\n" % (name, json.dumps(obj, default=str))).encode("utf-8"))
            w.flush()

        last_out = time.time()
        sig, first, rel, slp = None, True, 0, None
        while not self.closed:
            cur = _sig()                               # before the read: a write during it pushes again
            now_slp = asleep()                         # "I'm awake" releases the --needs-tin letters held through the night
            if first or cur != sig or (rel and time.time() >= rel) or now_slp != slp:
                sig, slp = cur, now_slp
                all_items = letters("all")
                frame("list", _list_payload(all_items), retry=1000 if first else None)
                rel = next_release(all_items)          # an old clock-held --needs-tin letter appears at its time
                first, last_out = False, time.time()
            elif time.time() - last_out >= STREAM_HB:
                frame("hb", {"t": round(time.time(), 3)})
                last_out = time.time()
            with _WAKE:
                _WAKE.wait(STREAM_TICK)
        frame("bye", {"why": "evicted", "hint": f"more than {STREAM_MAX} pages held a letters stream"})


def _stream(q):
    return _Stream()


# The file a letter links to, readable on the phone too: /api/board/file serves only images and HTML.
TEXT = {".md", ".txt", ".json", ".jsonl", ".log", ".py", ".csv", ".yaml", ".yml", ".toml"}
SHOWN = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
         ".svg": "image/svg+xml", ".webp": "image/webp", ".html": "text/html; charset=utf-8",
         ".htm": "text/html; charset=utf-8", ".pdf": "application/pdf"}


def _file(q):
    import core
    try:
        it = get(str((q.get("id") or [""])[0]))
        link = it.get("link") or ""
        if link.startswith(DETAIL_LINK):                 # the detail of a rewritten letter, next to the store
            p = detail_dir() / Path(link[len(DETAIL_LINK):]).name
        else:
            p = core.safe(core.WS, link)
            from panes import fileview
            if fileview.secret(p.relative_to(core.WS.resolve())):     # a link to a key or token file is no letter file (the Board and the report picture refuse them too)
                raise LetterError(f"not servable: {link}")
        is_file = p.is_file()
    except (LetterError, ValueError, OSError) as e:
        return (404, "text/plain; charset=utf-8", str(e).encode("utf-8"))
    kind = "text/plain; charset=utf-8" if p.suffix.lower() in TEXT else SHOWN.get(p.suffix.lower())
    if not kind or not is_file:
        return (404, "text/plain; charset=utf-8", f"not servable: {it.get('link')}".encode("utf-8"))
    if p.suffix.lower() in (".html", ".htm", ".svg"):       # a page opened from a letter's link is a top-level page on the Workbench's own origin, where its script could call
        from .board import SANDBOX                           # the agent routes with the token (blind review 03-11): the same opaque origin the Board gives it
        return (200, kind, p, SANDBOX)                      # a Path: streamed by the server
    return (200, kind, p)                                   # a Path: streamed by the server, never read whole


def _route(fn):
    def route(q, body):
        if body is not None and not isinstance(body, dict):
            return {"error": "body must be an object"}
        try:
            return fn(body or {})
        except LetterError as e:
            return {"error": str(e)}
    return route


ROUTES = {
    "/api/letters/list": _list,
    "/api/letters/stream": _stream,
    "/api/letters/file": _file,
    "/api/letters/read": _route(lambda b: {"ok": True, "read": mark_read(b.get("ids"))}),
    "/api/letters/answer": _route(lambda b: {"ok": True, "letter": _public(answer(str(b.get("id") or ""),
                                                                              b.get("text"), via="ui" if b.get("_ui") is True else "http"))}),
    "/api/letters/dismiss": _route(lambda b: {"ok": True, "letter": _public(dismiss(str(b.get("id") or "")))}),
}


# ── CLI (workbench/letters.py) ─────────────────────────────────────────────

def _age(t):
    s = max(0, time.time() - (t or 0))
    return f"{int(s // 60)} min" if s < 3600 else f"{s / 3600:.1f} h" if s < 86400 else f"{s / 86400:.1f} d"


def _line(it):
    # posted and answered side by side: on 24-10 "7.4 h" (the letter's age) was read as "answered 7 h ago" when the owner had
    # answered two minutes before, and a false confession plus a standing rule were built on it (REPORT 24-10 F6)
    when = f"posted {_age(it.get('created'))} ago"
    shut = it.get("closed") or (it.get("decided") if isinstance(it.get("decided"), (int, float)) else None)
    if shut and it["state"] != "open":
        when += f", {it['state']} {_age(shut)} ago"
    head = f"{it['id']}  {it['state']:<9} {when}  {it['from']}: {it['text']}"
    if it.get("decision"):
        head += f"\n    decided by the agent: {it['decision']}"
    if it.get("quiet"):
        head += "  [quiet hours: your default was recorded]"
    if it.get("needs_owner"):
        head += f"  [needs the owner: {it['needs_owner']}" + (", held till he is awake]" if held(it) else "]")
    if it.get("answer"):
        head += f"\n    answer: {it['answer']}"
    if it["state"] == "answered":
        head += ("\n    acted: " + _age(it["acted"]) + " ago") if it.get("acted") else (
            "\n    NOT ACTED ON" + (" (printed by `answers`, not confirmed)" if it.get("taken") else " (not read by the sender)")
            + f": carry it out, then `letters.py acted {it['id']}`")
    elif it["state"] == "open" and it.get("default"):
        head += f"\n    default: {it['default']}"
    return head


def _sender_env():
    return {"key": os.environ.get("WB_AGENT_KEY", ""), "project": os.environ.get("WB_PROJECT", ""),
            "sid": os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or ""}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="letters.py", description=(
        "Ask the owner for a ruling without stopping: post a letter, state your default, go on. "
        "Non-interactive agents never wait; an interactive pane may `wait`."))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ask", help="post a letter; prints its id and returns at once")
    p.add_argument("--from", dest="sender", default=os.environ.get("WB_AGENT_TITLE", ""),
                   help="who asks: agent, pane, run or unit name (default $WB_AGENT_TITLE)")
    p.add_argument("--text", required=True, help=f"the question; aim for ONE short plain sentence (max {TEXT_MAX} characters), "
                   "detail in --link. A longer or complex one is rewritten short and simple for the owner, the original kept in its file")
    p.add_argument("--link", default="", help="workspace-relative file or URL with the context")
    p.add_argument("--default", default="", help=f"what you do if the owner does not answer (max {DEFAULT_MAX} characters, longer is rewritten)")
    p.add_argument("--project", default=None, help="the sender pane's project (default $WB_PROJECT)")
    p.add_argument("--needs-tin", action="store_true", dest="needs_owner",
                   help=f"only the owner can decide this ({NEEDS_OWNER_WHY}); needs --why. In his quiet hours it is still posted, held "
                        "until they end. Without it, a letter asked in quiet hours is decided with your default")
    p.add_argument("--why", default="", help="with --needs-tin: which of money / history rewrite / personal data, in a few words")
    p.add_argument("--shorten", action="store_true", help=argparse.SUPPRESS)       # old flag, a no-op: every letter is simplified now
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("simplify-open", help="rewrite the open letters that are long or complex, in place (id and state kept)")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("list", help="letters, newest last")
    p.add_argument("--state", choices=STATES + ("all",), default="open")
    p.add_argument("--from", dest="sender", default=None, help="substring of the sender")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("decide", help="blocked and no answer: make the call yourself and record it; "
                                       "The owner sees it and may overrule")
    p.add_argument("id")
    p.add_argument("--text", required=True, help="what you decided and why, one line")
    p = sub.add_parser("answers", help="answered or dismissed letters no agent has taken yet; marks them taken")
    p.add_argument("--from", dest="sender", default=None, help="substring of the sender")
    p.add_argument("--keep", action="store_true", help="show without marking them taken")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("acted", help="you carried out the owner's answer: record it (`answers` only says it was printed)")
    p.add_argument("ids", nargs="+")
    p = sub.add_parser("wait", help="interactive panes only: block until the owner answers or dismisses")
    p.add_argument("id")
    p.add_argument("--timeout", type=float, default=540, help="seconds (default 540)")
    p = sub.add_parser("answer", help="answer a letter (the UI's reply; for agents and tests)")
    p.add_argument("id")
    p.add_argument("text")
    p = sub.add_parser("dismiss", help="dismiss a letter; the sender keeps its default")
    p.add_argument("id")
    args = ap.parse_args(argv)
    try:
        return _cli(args)
    except LetterError as e:
        print("letters:", e, file=sys.stderr)
        return 1


def _cli(args):
    if args.cmd == "ask":
        env = _sender_env()
        if args.needs_owner and not _clean(args.why, 140):
            raise LetterError(f"--needs-tin needs --why: only {NEEDS_OWNER_WHY} qualify")
        if args.why and not args.needs_owner:
            raise LetterError("--why belongs to --needs-tin")
        it = ask(args.text, args.sender, args.link, args.default,
                 args.project if args.project is not None else env["project"], env["key"], env["sid"],
                 needs_owner=args.why if args.needs_owner else "")
        if args.json:
            print(json.dumps(it))
        elif it.get("quiet"):
            print(it["id"])
            print("quiet hours: decided with your default" + (f" ({it['default']})" if it["default"] else "") +
                  ", carry on with it. Nothing was sent to the owner; the decision is in his list for the morning.")
        else:
            print(it["id"])
            if it.get("hold_sleep") or it.get("hold_until"):
                print("quiet hours: this needs the owner, so it is posted but held; it reaches his inbox when he says he is awake. "
                      "Go on with your default meanwhile.")
            if it.get("simplified"):
                print(f"your letter was long, so it was rewritten short for the owner ({it['simplified']}); the full text is in {it['link']}")
            print("posted; go on with your default" + (f" ({it['default']})" if it["default"] else "") +
                  (". The answer comes back to this pane." if it["key"] else
                   f". Read the answer later with: letters.py answers --from \"{it['from']}\""))
        return 0
    if args.cmd == "simplify-open":
        done = simplify_open()
        print(json.dumps(done) if args.json else "\n".join(f"{i}  {how}" for i, how in done) or "nothing to rewrite")
        return 0
    if args.cmd in ("list", "answers"):
        if args.cmd == "list":
            items = letters(args.state, args.sender)
        else:
            items = [it for it in letters("all", args.sender) if it["state"] in OWNER_KEY and not it.get("taken")]
            if items and not args.keep:
                take([it["id"] for it in items])
                todo = [it["id"] for it in items if it["state"] == "answered"]
                if todo and not args.json:
                    print("(printing marks an answer taken, not carried out: when you have acted on it run "
                          "letters.py acted " + " ".join(todo) + ")", file=sys.stderr)
        if args.json:
            print(json.dumps(items))
        else:
            print("\n".join(_line(it) for it in items) or "no letters")
        return 0
    if args.cmd == "wait":
        deadline = time.time() + args.timeout
        while True:
            it = get(args.id)
            if it["state"] == "decided":
                print("decided by the agent: " + it["decision"])
                return 0
            if it["state"] != "open":
                _silence(it)
                take([it["id"]])
                print(it["state"] + (": " + it["answer"] if it.get("answer") else ""))
                return 0
            if time.time() >= deadline:
                print("no answer yet; go on with your default" +
                      (f" ({it['default']})" if it.get("default") else "") +
                      f". Blocked by it? Decide yourself and record it: letters.py decide {it['id']} "
                      "--text '<what and why>'")
                return 2
            time.sleep(2)
    if args.cmd == "acted":
        print(f"recorded: {acted(args.ids)} answer(s) carried out")
        return 0
    if args.cmd == "decide":
        it = decide(args.id, args.text)
        print("decided; the letter stays in the owner's list, marked decided by the agent. If he overrules it, " +
              ("his reply comes back to this pane." if it.get("key") else
               f"read it with: letters.py answers --from \"{it['from']}\""))
        return 0
    it = answer(args.id, args.text) if args.cmd == "answer" else dismiss(args.id)
    print(it["state"], "->", it["delivery"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
