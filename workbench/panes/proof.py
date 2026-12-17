# -*- coding: utf-8 -*-
"""proof - one-shot, read-only proof of a taught unit by a separate model.

Replaces "the user reads the page and says keep" (STUDY.md §4: the user does not
read the book). After the teacher writes a unit's page and seeds its items, this
script hands a second model everything it needs IN ONE PROMPT and asks for a
verdict on four things: the page's claims, the session's compliance with
study/RULES.md, whether the gate actually tested the unit's slots, and whether each
seeded item was retrieved by the user or merely mentioned by the teacher.

Why one prompt. The first proof (2026-09-03, unit 1) was dispatched as a Fable
subagent from an xhigh teacher cell. It inherited xhigh, took 6 API turns, spent
42k tokens thinking, and one think ran past the 5-minute prompt cache so its
whole 105k context was re-written at full price. That single proof was 7% of the
week's Fable meter. The fix is structural, not a smaller brief:

  * a TOP-LEVEL `claude -p` process, never an Agent-tool subagent: measured
    2026-09-03 across every transcript on this machine, subagents get a 5-minute
    prompt cache (10.7M tokens written, none at an hour) and top-level sessions
    get an hour (45.3M written, none at five minutes) — a subagent that thinks
    past five minutes re-pays its whole context as fresh input
  * no exploration: every input is inline, so the model reads once and answers
  * medium effort, set explicitly on the command line (a subagent cannot set it)
  * Bash only, for ONE batched numeric check, and a hard turn cap
  * the run is measured: turns, tokens and real cost are printed and appended
    to the report, so the next dispatch has a number to beat

    python workbench/panes/proof.py <slug> --unit N [--course course-stats]
        [--transcript <jsonl>] [--model fable] [--effort medium] [--dry-run]

Reports land in study/proofs/<slug>-<date>.md. The teacher reads the report,
applies what it concedes, then stamps the page: `python workbench/panes/book.py
proofed <slug>`.
"""
import argparse
import io
import json
import re
import sys
from datetime import date
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
import core                                                    # noqa: E402

try:
    from panes import proofpack
except ImportError:                                            # noqa: E402
    import proofpack

ST = core.WS / "study"
BOOK = ST / "book"
PROOFS = ST / "proofs"
PROJECTS = Path.home() / ".claude" / "projects"

# turns, not tokens, are what a subagent multiplies; three is enough for read,
# one numeric check, answer
MAX_TURNS = 3


def _eur_text(usd):
    from panes.realcost import usd_text
    return usd_text(usd)


def _read(p):
    return Path(p).read_bytes().decode("utf-8", "replace")


def unit_section(course, n):
    """The '## Unit N, in full: ...' section of a course page, to the next '## '."""
    t = _read(BOOK / f"{course}.md")
    m = re.search(rf"^## Unit {n}, in full:.*$", t, re.M)
    if not m:
        raise SystemExit(f"no 'Unit {n}, in full' section in {course}.md")
    rest = t[m.end():]
    e = re.search(r"^## ", rest, re.M)
    return t[m.start():m.end()] + (rest[:e.start()] if e else rest)


def study_sections(lo=2, hi=6):
    """STUDY.md sections lo..hi inclusive (the design the session must obey)."""
    t = _read(core.WS / "workbench" / "STUDY.md")
    heads = [(m.start(), int(m.group(1))) for m in re.finditer(r"^## (\d+)\.", t, re.M)]
    out = []
    for i, (pos, n) in enumerate(heads):
        if lo <= n <= hi:
            end = heads[i + 1][0] if i + 1 < len(heads) else len(t)
            out.append(t[pos:end])
    return "".join(out)


def items_for(slug):
    p = ST / "items.jsonl"
    if not p.is_file():
        return ""
    return "\n".join(ln for ln in _read(p).splitlines() if f'"{slug}#' in ln or f'"page": "{slug}"' in ln)


def find_transcript(slug, min_board=5, course=None, unit=None):
    """The teaching transcript for this unit: the index first, a hunt only as fallback.

    transcripts.py keeps every session sorted by course and unit; a teacher session
    tags itself at the start of a unit. Without a tag, fall back to the newest
    Board-connected session that mentions the slug (a maintenance session that
    merely edits the page has no Board turns and is usually the newer file)."""
    if course and unit:
        try:
            from panes import transcripts
        except ImportError:
            import transcripts
        for r in transcripts.find(course=course, unit=unit, kind="study"):
            for p in (r.get("src"), str(core.WS / r["path"]) if r.get("path") else None):
                if p and Path(p).is_file():
                    return Path(p)
    best, best_m = None, -1.0
    for f in PROJECTS.glob("*/*.jsonl"):
        try:
            st = f.stat()
            if st.st_size < 20000:
                continue
            with io.open(f, encoding="utf-8", errors="ignore") as fh:
                t = fh.read()
            if slug not in t:
                continue
            boards = sum(1 for role, txt in proofpack.turns(str(f))
                         if role == "user" and txt.startswith("[Board]"))
        except OSError:
            continue
        if boards >= min_board and st.st_mtime > best_m:
            best, best_m = f, st.st_mtime
    if best is None:
        raise SystemExit(f"no Board-connected transcript under {PROJECTS} mentions {slug}; pass --transcript")
    return best


BRIEF = """You are proofing one unit of a study session, read-only, in ONE pass.

Everything you need is below, in this message. Do NOT read files, do NOT explore.
You may use Bash at most ONCE, for a single batched python script if a claim needs a
number checked (numpy/scipy are installed); put every check in that one script.
Then answer. No praise, no recap of your process, no restating the material.

Ground truth is the USER TURNS: what the user actually said, verbatim, in order. The
teacher's prose is absent on purpose; the PAGE carries every claim the teacher made,
and the UNIT SCRIPT says what the unit was supposed to teach and test. Absence of
teaching prose is not evidence that something went untaught. Be specific: quote the
exact text you are ruling on.

Produce exactly these four sections.

**A. Page.** For every substantive claim on the page: TRUE / FALSE / OVERSTATED /
UNSUPPORTED. Check every number and constant independently; take none on trust.
Check every sentence the page attributes to the user against the user turns,
verbatim. Flag anything the page presents as taught that the user turns show was
never engaged with.

**B. Rules.** Audit the session against RULES.md rule by rule, from the user's side:
was each question a fully specified verdict case, was grading strict against what was
asked, did any question test the user's own findings or material outside the unit.
Name the rule and the turn.

**C. Gate.** List the unit's slots from the script's Verdict beat. For each slot: which
user turn answered it, and was that answer earned (the user ruled it) or handed (the
teacher supplied it)? A slot no user turn rules is UNEARNED. State whether the gate
pass stands.

**D. Items.** For each seeded item: RETRIEVED (a user turn shows the user producing the
mechanism) or MENTIONED (only the teacher said it). Under the rules a MENTIONED item is
dropped. Say which to keep, rewrite, or drop, in one line each.

Close with a five-line verdict: page, rules, gate, items, and the one thing the next
session must do first.
"""


def build(slug, unit, course, transcript):
    parts = [BRIEF,
             "\n\n---\n\n# USER TURNS\n\n" + proofpack.build(str(transcript)),
             f"\n\n---\n\n# PAGE  study/book/{slug}.md\n\n" + _read(BOOK / f"{slug}.md"),
             f"\n\n---\n\n# UNIT SCRIPT  study/book/{course}.md\n\n" + unit_section(course, unit),
             "\n\n---\n\n# RULES  study/RULES.md\n\n" + _read(ST / "RULES.md"),
             "\n\n---\n\n# DESIGN  workbench/STUDY.md sections 2-6\n\n" + study_sections(),
             f"\n\n---\n\n# ITEMS  study/items.jsonl (page {slug})\n\n" + (items_for(slug) or "(none)")]
    return "".join(parts)


def run(prompt, model, effort, provider="google"):
    from panes import providers, roles
    return providers.get_adapter(provider).run_headless(
        prompt, model, effort, max_turns=MAX_TURNS, tools="Bash", include_thinking=True, extra_args=roles.cli_args("headless"))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("slug")
    ap.add_argument("--unit", type=int, required=True)
    ap.add_argument("--course", default="course-stats")
    ap.add_argument("--transcript")
    ap.add_argument("--provider", choices=("google", "openai", "anthropic"), default="google")
    ap.add_argument("--model", default=None)
    ap.add_argument("--effort", default="high")
    ap.add_argument("--dry-run", action="store_true", help="write the brief, call nothing")
    a = ap.parse_args()
    from panes import providers
    a.model = a.model or providers.get_adapter(a.provider).default_model("proof", "fable")
    tr = Path(a.transcript) if a.transcript else find_transcript(a.slug, course=a.course, unit=a.unit)
    prompt = build(a.slug, a.unit, a.course, tr)
    PROOFS.mkdir(exist_ok=True)
    stamp = date.today().isoformat()
    est = len(prompt) // 4
    print(f"transcript {tr}\nbrief ~{est} tokens")
    if a.dry_run:
        p = PROOFS / f"{a.slug}-{stamp}.brief.md"
        p.write_bytes(prompt.encode("utf-8"))
        print(f"dry run: brief at {p}")
        return
    report, m = run(prompt, a.model, a.effort, a.provider)
    p = PROOFS / f"{a.slug}-{stamp}.md"
    foot = ("\n\n---\n\n*proof of unit %d via %s at %s effort: %s turns, %s fresh + %s cached in, "
            "%s out (%s thinking), %s, %ss*\n"
            % (a.unit, m["model"], m["effort"], m["turns"], m["fresh_in"], m["cache_read"],
               m["out"], m["thinking"], _eur_text(m["list_usd"]), m["seconds"]))
    p.write_bytes((f"# Proof: {a.slug} (unit {a.unit}, {stamp})\n\n" + report + foot).encode("utf-8"))
    print(f"report {p}\n{json.dumps(m)}")
    if m["error"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
