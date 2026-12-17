# -*- coding: utf-8 -*-
"""proofpack - concentrate a session transcript into the minimum a review agent needs.

Fable runs on its own weekly-scoped meter, smaller than the general one (measured
2026-09-03: Fable at 32% while the overall week was at 23%), so a review agent is
budgeted in Fable tokens. Two things drive that bill, and they are not equal:

  * TURNS dominate. Every tool call re-reads the agent's whole context, so a
    15-turn exploratory brief costs several times a 4-turn single-pass one on the
    same material. Narrow the brief before you shrink the input.
  * INPUT is second order, but free to fix: a raw transcript is mostly the
    teacher's own prose, which a proof does not need.

What a proof needs is the user's turns verbatim (ground truth for grading and for
any line the page quotes) plus the artifact itself, which carries every claim to
be checked. This script produces the first.

The Board's contents are prepended to every user turn by the pane. Everything on
the Board was authored by the agent, so this dedups user text against every line
any agent turn ever emitted rather than guessing at delimiters.

    python workbench/panes/proofpack.py <transcript.jsonl> -o <out.md>
"""
import argparse
import io
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from session_records import records

SPLIT = "(STUDY.md \u00a75)."

# harness injections that arrive in the user role but are not the user speaking
INJECTED = ("<command-message>", "<command-name>", "<local-command",
            "Base directory for this skill:", "<task-notification>",
            "[SYSTEM NOTIFICATION", "Caveat:", "<user-memory-input>")


def turns(path):
    for r in records(path):
        m = r.get("message") or {}
        if m.get("role") not in ("user", "assistant"):
            continue
        c = m.get("content")
        if isinstance(c, str):
            parts = [c]
        elif isinstance(c, list):
            parts = [b.get("text") for b in c
                     if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
        else:
            parts = []
        txt = "\n".join(p for p in parts if p and p.strip()).strip()
        if not txt or txt.startswith("<system-reminder>"):
            continue
        yield m["role"], txt


def strip_board(txt, authored):
    """Return only what the user actually wrote in this turn."""
    if not txt.startswith("[Board]"):
        return txt
    txt = txt.split(SPLIT, 1)[-1]
    keep = []
    for line in txt.split("\n"):
        s = line.strip()
        if not s or s in authored:
            continue
        # the user's words are usually glued to the tail of the last Board line
        for a in authored:
            if a and len(a) > 20 and s.startswith(a):
                s = s[len(a):].strip()
                break
        if s:
            keep.append(s)
    return "\n".join(keep).strip()


def build(path):
    out, n, authored = [], 0, set()
    for role, txt in turns(path):
        n += 1
        if role == "assistant":
            for line in txt.split("\n"):
                s = line.strip()
                if s:
                    authored.add(s)
            continue
        if txt.startswith(INJECTED):
            continue
        s = strip_board(txt, authored)
        if s and not s.startswith(INJECTED):
            out.append("[U%03d] %s" % (n, s))
    return "\n\n".join(out)


HEADER = (
    "# Proof pack\n\n"
    "Every block below is the USER speaking, verbatim, in order. The teacher's\n"
    "prose is deliberately absent: the artifact under review carries the claims,\n"
    "and these turns are the ground truth for what the user actually said, what\n"
    "they got right unprompted, and whether any line the artifact quotes is real.\n"
    "Absence of teaching prose is NOT evidence that something went untaught.\n\n---\n\n"
)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("transcript")
    ap.add_argument("-o", "--out", required=True)
    a = ap.parse_args()
    with io.open(a.out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(HEADER + build(a.transcript) + "\n")
    b = os.path.getsize(a.out)
    print("%s  %d bytes  ~%d tokens" % (a.out, b, b // 4))


if __name__ == "__main__":
    main()
