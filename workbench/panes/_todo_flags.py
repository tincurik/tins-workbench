"""Todo flags: which inbox ideas need a sentence, which look already built.

Computed on read, never stored, and never acted on: a flag is a hint on the
card, and only the owner's tap changes an item (2026-10-05, unit todo-flags).

NEEDS A SENTENCE. An inbox item whose title is one or two words and whose
body is empty ("automap"). No agent can pick that up without asking.

BUILT. A commit since the item was filed names its id, in subject or body.
The Agent button's brief asks for "(todo <id>)" in every commit subject, so
work done through a todo closes the loop by itself (2026-10-06, unit
todo-loop). Doing items count too, because the Agent button sets doing. It is
a separate `git log --grep` over the open ids with no path filter: a commit
that names the id is that item's work even when it touches only docs. The
newest such commit shows, so the card names the last step.

MAYBE BUILT. For each inbox/next item with no BUILT flag, the commits since
the item was filed are searched, subject and body, for two or more of its
distinctive title words. "Distinctive" is measured, not listed: a word that
appears in more than DF_MAX of the commits being searched ("workbench",
"agent", "pane" here) says nothing about which commit built what. Words are
compared as crude stems so "restarts" meets "restart" and "closing" meets
"close". A word match also needs one shared word in the subject (both, when
only two are shared) and one rare word (DF_RARE). Commits that touch only
notes, briefs and reports are not searched: they record ideas, they don't
build them. The search runs in the project's own folder, so a project's
queue only sees commits that touched that project. The best commit is the one
whose matched words are rarest in total. Dismissed commits ("Not it" and
"Not yet", stored on the item as `not_built`) are skipped by both flags, so
the next candidate, if any, shows instead.

Measured 2026-10-06 (analysis/burn-2026-10-05/units/todo-flags/REPORT.md):
on the live queue it flags 1 of the digest's five on main and 2 on twin2,
all right; on 27 done items with a logged commit it flags 17, 12 right.

COST. One `git log` of every commit since the oldest item plus one `--format=%H`
log of the code commits, parsed and stemmed once; when HEAD moves forward only
`new ^old` is logged and prepended (measured 12-12 on the fun repo: cold 1,654 ms
-> ~0.6 s, a new commit ~30 ms). The id search is a regex over that same list,
no git. HEAD itself is asked for at most every HEAD_TTL seconds, because the Todo
pane polls every 5 s. Every git call runs with CREATE_NO_WINDOW and GIT_OPTIONAL_LOCKS=0.
"""
import functools
import math
import os
import re
import subprocess
import threading
import time

STOP = frozenset("""
a an and are as at be been but by can could do does for from get got has have
how i if in into is it its just let like make me more my need needs new no not
now of off on one only or our out should so some sometimes that the their them
then there these they this those to too up us use very via was we what when
where which while who why will with would you your also all any each every
it's i'm dont don't want wants into onto than thing things way actually
without once back still about after before over idea ideas get gets
""".split())

DF_MAX = 0.06          # a stem in more than 6% of the searched commits is not distinctive
DF_RARE = 0.01         # ...and one of the shared words must be in at most 1% of them
MIN_WORDS = 2          # distinctive title words a commit must share
HEAD_TTL = 15.0
# A commit that touches only these wrote about an idea; it cannot have built it.
# git drops such commits itself (a pathspec, 0.15 s for 650 commits here; the
# same filter in Python over --name-only took 3 s). Plain `*.md` matches at any
# depth like `**/*.md` but skips glob magic: 0.48 s instead of 1.06 s (12-12).
DOC_EXT = ("md", "txt", "html", "png", "jpg", "svg", "pdf", "jsonl", "log")
DOC_DIRS = ("analysis", "registry", "study", "transcripts", "output")
CODE_ONLY = (["--", "."] + [f":(exclude)*.{e}" for e in DOC_EXT] +
             [f":(exclude){d}" for d in DOC_DIRS])
SHORT_TITLE = 2        # words; "needs a sentence" at or under this with no body
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_head = {}             # (str(root), rev) -> (checked_at, sha or "")
_log = {}              # str(root) -> {head, since, all: parsed commits newest first}
_corpus = {}           # (str(root), head, since) -> corpus dict
_ann_cache = {}        # (str(root), rev) -> {ts, fp, flags, counts}
_ann_lock = threading.Lock()
_ann_inflight = set()  # (str(root), rev) currently refreshing in background
ANN_TTL = 30.0
LOG_FORMAT = "--format=%x1e%H%x1f%h%x1f%ct%x1f%cs%x1f%s%x1f%b"


@functools.lru_cache(maxsize=65536)
def stem(w):
    for suf in ("ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[:-len(suf)]
            break
    return w[:-1] if w.endswith("e") and len(w) > 3 else w


def stems(text):
    out = set()
    for w in re.findall(r"[a-z0-9]+", str(text or "").lower()):
        if len(w) < 3 or w in STOP or w.isdigit():
            continue
        out.add(stem(w))
    return out


def needs_sentence(it):
    return (it.get("status") == "inbox" and not (it.get("body") or "").strip()
            and 0 < len((it.get("title") or "").split()) <= SHORT_TITLE)


def _git(root, *args, timeout=20):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env=env, creationflags=_NO_WINDOW)


def head(root, rev="HEAD"):
    key = (str(root), rev)
    hit = _head.get(key)
    if hit and time.time() - hit[0] < HEAD_TTL:
        return hit[1]
    try:
        r = _git(root, "rev-parse", "--verify", "--quiet", rev + "^{commit}", timeout=8)
        sha = r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        sha = ""
    _head[key] = (time.time(), sha)
    return sha


def _epoch(stamp):
    try:
        return time.mktime(time.strptime(str(stamp)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return None


def history(root, since, rev="HEAD"):
    """Every non-merge commit since `since` (epoch, rounded down to a day),
    stemmed and marked `code` when it touches more than notes. Kept per root;
    when HEAD moves forward only the new commits are logged. A git failure is
    not cached: the next list call tries again."""
    sha = head(root, rev)
    if not sha:
        return None
    since = int(since // 86400 * 86400)
    old = _log.get(str(root))
    if old and old["head"] == sha and old["since"] == since:
        return old
    rng = [sha]                            # main is never rewritten, but a twin branch may be: then a full log
    try:
        if old and old["since"] == since and _git(
                root, "merge-base", "--is-ancestor", old["head"], sha).returncode == 0:
            rng = [sha, "^" + old["head"]]
        else:
            old = None
        base = ("log", *rng, "--no-merges", "--full-history", f"--since={since}")
        r, rc = _git(root, *base, LOG_FORMAT), _git(root, *base, "--format=%H", *CODE_ONLY)
    except Exception:
        return None
    if r.returncode or rc.returncode:
        return None
    code, new = set(rc.stdout.split()), list(_parse(r.stdout))
    for c in new:
        c.update(words=stems(c["low"]), lead=stems(c["subject"]), code=c["sha"] in code)
    out = {"head": sha, "since": since, "all": new + (old["all"] if old else [])}
    _log[str(root)] = out
    return out


def corpus(root, since, rev="HEAD"):
    """The code commits of history() with their word counts, built once per HEAD."""
    h = history(root, since, rev)
    if not h:
        return None
    key = (str(root), h["head"], h["since"])
    hit = _corpus.get(key)
    if hit is not None:
        return hit
    commits, df, by_word = [c for c in h["all"] if c["code"]], {}, {}
    for row in commits:
        for w in row["words"]:
            df[w] = df.get(w, 0) + 1
            by_word.setdefault(w, []).append(row)
    for k in [k for k in _corpus if k[0] == str(root)]:
        _corpus.pop(k)                     # one HEAD per root is all the list needs
    out = _corpus[key] = {"commits": commits, "df": df, "by_word": by_word, "n": len(commits), "head": h["head"]}
    return out


def _parse(raw):
    for rec in raw.split("\x1e"):
        parts = rec.split("\x1f")
        if len(parts) < 6:
            continue
        full, short, ct, date, subj, body = parts[:6]
        yield {"sha": full, "short": short, "t": int(ct or 0), "date": date,
               "subject": subj.strip(), "low": (subj + "\n" + body).lower()}


def named(root, since, ids, rev="HEAD"):
    """Every non-merge commit since `since` whose message names one of `ids`.

    No path filter: naming the id is the agent saying "this is that item's
    work", whatever files it touched. A regex over history(), so a new idea
    costs no git call (~9 ms over 10k commits), once per HEAD and id set."""
    ids = sorted({i.lower() for i in ids if i})
    h = history(root, since, rev) if ids else None
    if not h:
        return []
    if h.get("ids") != ids:                # kept on this HEAD's history, so a new HEAD searches again
        pat = re.compile("|".join(map(re.escape, ids)))
        h["named"], h["ids"] = [c for c in h["all"] if pat.search(c["low"])], ids
    return h["named"]


def built(it, commits):
    """The newest commit that names this item's id, or None."""
    if it.get("status") not in ("inbox", "next", "doing") or not commits:
        return None
    iid = str(it.get("id") or "").lower()
    t0 = _epoch(it.get("created"))
    if not iid or t0 is None:
        return None
    skip = set(it.get("not_built") or [])
    best = None
    for c in commits:
        if c["t"] < t0 or c["sha"] in skip or iid not in c["low"]:
            continue
        if best is None or c["t"] > best["t"]:
            best = c
    if best is None:
        return None
    return {"sha": best["sha"], "short": best["short"], "subject": best["subject"][:160],
            "date": best["date"], "why": "id " + iid}


def maybe_built(it, cp):
    """Best commit that looks like it built this item, or None."""
    if it.get("status") not in ("inbox", "next") or not cp or not cp["n"]:
        return None
    t0 = _epoch(it.get("created"))
    if t0 is None:
        return None
    n, df = cp["n"], cp["df"]
    cap, rare = max(1, DF_MAX * n), max(1, DF_RARE * n)
    # Rarity counts over the commits searched, the ones since the corpus start;
    # a word no commit uses can never match and needs no weight.
    title = {w: math.log(n / df[w]) for w in stems(it.get("title")) if 0 < df.get(w, 0) <= cap}
    rare_words = [w for w in title if df[w] <= rare]
    if len(title) < MIN_WORDS or not rare_words:
        return None
    skip = set(it.get("not_built") or [])
    cands = {c["sha"]: c for w in rare_words for c in cp["by_word"].get(w, ())}.values()
    best = None
    for c in cands:
        if c["t"] < t0 or c["sha"] in skip:
            continue
        hit = sorted(w for w in title if w in c["words"])
        # A long report body touches every topic; the subject says what
        # the commit is about, so one of the words has to be there, and
        # with only two words shared both have to.
        lead = sum(w in c["lead"] for w in hit)
        if (len(hit) < MIN_WORDS or not lead or (len(hit) == MIN_WORDS and lead < 2)
                or not any(df[w] <= rare for w in hit)):
            continue
        score, why = sum(title[w] for w in hit), "words: " + ", ".join(hit)
        if best is None or score > best[0] or (score == best[0] and c["t"] > best[1]["t"]):
            best = (score, c, why)
    if best is None:
        return None
    _, c, why = best
    return {"sha": c["sha"], "short": c["short"], "subject": c["subject"][:160],
            "date": c["date"], "why": why}


def _fp(open_):
    return tuple((it.get("id"), it.get("status"), it.get("title"), it.get("body"),
                  tuple(it.get("not_built") or ())) for it in open_)


def _apply_cached(open_, cached_flags):
    counts = {"needs_sentence": 0, "built": 0, "maybe_built": 0}
    for it in open_:
        f = {}
        if needs_sentence(it):
            f["needs_sentence"] = True
            counts["needs_sentence"] += 1
        old = cached_flags.get(it.get("id")) or {}
        skip = set(it.get("not_built") or ())
        b = old.get("built")
        if b and b.get("sha") not in skip:
            f["built"] = dict(b)
            counts["built"] += 1
        else:
            mb = old.get("maybe_built")
            if mb and mb.get("sha") not in skip and it.get("status") in ("inbox", "next"):
                f["maybe_built"] = dict(mb)
                counts["maybe_built"] += 1
        if f:
            it["flags"] = f
    return counts


def annotate_async(items, root, rev="HEAD", wait_s=0.35):
    """Stale-while-revalidate wrapper over annotate(): warm hits return in <1 ms
    without calling git; stale/cold refreshes run in a background daemon thread
    and never stall /api/todo/list."""
    open_ = [it for it in items if it.get("status") in ("inbox", "next", "doing")]
    fp = _fp(open_)
    key = (str(root), rev)
    now = time.time()
    with _ann_lock:
        entry = _ann_cache.get(key)
        fresh = entry is not None and entry["fp"] == fp and (now - entry["ts"] < ANN_TTL)
    if fresh:
        return _apply_cached(open_, entry["flags"])
    ev = threading.Event()
    snap = [dict(it) for it in open_]

    def run():
        try:
            counts = annotate(snap, root, rev)
            fmap = {it.get("id"): it["flags"] for it in snap if it.get("flags")}
            with _ann_lock:
                _ann_cache[key] = {"ts": time.time(), "fp": fp, "flags": fmap, "counts": counts}
        except Exception:
            pass
        finally:
            with _ann_lock:
                _ann_inflight.discard(key)
            ev.set()

    started = False
    with _ann_lock:
        if key not in _ann_inflight:
            _ann_inflight.add(key)
            started = True
    if started:
        threading.Thread(target=run, daemon=True, name="todo-flags").start()
        # Wait briefly only when cold or item set changed (small fixture repos finish in ~20 ms;
        # big repos return immediately with stale/partial flags and finish in the background).
        if wait_s > 0 and (entry is None or entry["fp"] != fp):
            ev.wait(wait_s)
    with _ann_lock:
        latest = _ann_cache.get(key)
    if latest is not None:
        return _apply_cached(open_, latest["flags"])
    return _apply_cached(open_, {})


def annotate(items, root, rev="HEAD"):
    """Attach `flags` to each item; return {needs_sentence, built, maybe_built}
    counts. An item carries at most one of built and maybe_built.

    Items are the dicts the list route sends; the ledger is never written."""
    open_ = [it for it in items if it.get("status") in ("inbox", "next", "doing")]
    starts = [t for t in (_epoch(it.get("created")) for it in open_) if t is not None]
    since = min(starts) if starts else None
    ideas = any(it.get("status") != "doing" for it in open_)
    cp = corpus(root, since, rev) if ideas and since is not None else None
    ids = (named(root, since, [str(it.get("id") or "").lower() for it in open_], rev)
           if since is not None else [])
    counts = {"needs_sentence": 0, "built": 0, "maybe_built": 0}
    for it in open_:
        f = {}
        if needs_sentence(it):
            f["needs_sentence"] = True
            counts["needs_sentence"] += 1
        b = built(it, ids)
        if b:
            f["built"] = b
            counts["built"] += 1
        mb = None if b else maybe_built(it, cp)
        if mb:
            f["maybe_built"] = mb
            counts["maybe_built"] += 1
        if f:
            it["flags"] = f
    return counts
