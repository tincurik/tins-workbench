"""Archive Claude Code session transcripts into the repo as readable markdown.

Renders dialogue only (user text + assistant text) — tool calls, tool results,
thinking blocks, and harness machinery are skipped. Secrets are redacted.
Regenerates every archive file on each run (source of truth = ~/.claude JSONLs,
which Claude Code deletes after its retention window — this folder is the durable copy).

Run directly or via autosync.ps1:  python tools/archive_conversations.py
"""
import glob
import json
import os
import re
import sys

REPO =os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECTS = os.path.join(os.path.expanduser("~"), ".claude", "projects")
DEST_DIR = os.path.join(REPO, "conversations")

# Claude Code files a session under a slug made from its WORKING DIRECTORY, so
# a session started in projects/my-project, workbench/ or archive/geoai
# lands in its own folder — and for a long time none of those were archived at
# all: 41 transcripts, including every conversation the workbench's own agent
# pane has ever had, since it spawns the CLI with the project as its cwd.
# Anything under this repo is ours; each subfolder keeps its own archive dir.
_SLUG = re.sub(r"[^A-Za-z0-9]", "-", REPO)


def sources():
    """[(jsonl dir, destination dir)] — the repo root plus every subfolder."""
    out = []
    try:
        names = sorted(os.listdir(PROJECTS))
    except OSError:
        return out
    for n in names:
        d = os.path.join(PROJECTS, n)
        if not os.path.isdir(d):
            continue
        low, root = n.lower(), _SLUG.lower()
        if low == root:
            out.append((d, DEST_DIR))
        elif low.startswith(root + "-"):
            out.append((d, os.path.join(DEST_DIR, n[len(_SLUG) + 1:])))
    return out

REDACT_PATTERNS = [
    re.compile(r"KGAT_[A-Za-z0-9]+"),                      # Kaggle access tokens
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),             # GitHub tokens
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),                  # generic sk- API keys
    re.compile(r"(?i)\b(api[_-]?key|secret|password|token)\s*[:=]\s*\"?[A-Za-z0-9_\-\.]{16,}\"?"),
]

# user-text noise injected by the harness rather than typed by the user
NOISE_MARKERS = ("<system-reminder>", "<command-name>", "<local-command", "Caveat: The messages below")


# Secrets that live in a file on this machine are redacted BY VALUE, not by
# shape. The pattern list above only catches a secret that looks like a known
# vendor's, or that appears next to the word "token" — and the workbench's own
# remote-access secret is 43 random urlsafe characters that match neither on
# their own. A conversation that quotes one bare would have carried it straight
# into a pushed commit. Reading the live files means the archive is scrubbed of
# whatever the secret currently IS, in any form it appears.
_SECRET_FILES = [
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "workbench", ".remote-token"),
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "dashboard", ".remote-token"),
    os.environ.get("WB_APIBILL_KEY") or os.path.expanduser("~/.config/anthropic-credits/api_key"),   # panes/apibilling.py
]


def _live_secrets():
    out = []
    for f in _SECRET_FILES:
        try:
            with open(f, encoding="utf-8") as fh:
                v = fh.read().strip()
        except OSError:
            continue
        if len(v) >= 16:                    # never redact a short or empty file
            out.append(v)
    return out


def redact(text):
    for secret in _live_secrets():
        text = text.replace(secret, "[REDACTED]")
    for pat in REDACT_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    try:                                    # The owner's personal info (tools/vault.py): never into a committed transcript
        import importlib.util
        if "owner_vault" not in sys.modules:
            spec = importlib.util.spec_from_file_location("owner_vault", os.path.join(os.path.dirname(os.path.abspath(__file__)), "vault.py"))
            sys.modules["owner_vault"] = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(sys.modules["owner_vault"])
        text = sys.modules["owner_vault"].redact(text)
    except Exception:                       # noqa: BLE001  (no vault or import trouble: the other redactions still ran)
        pass
    return text


def clean_user_text(text):
    if any(text.lstrip().startswith(m) for m in NOISE_MARKERS):
        return None
    # strip inline system-reminder blocks that ride along with typed text
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S)
    text = text.strip()
    return text or None


def iter_turns(path):
    """Yield ('user'|'claude', timestamp, text) in order, merging streamed chunks."""
    from session_records import records
    for r in records(path):
        if r.get("isSidechain") or r.get("type") not in ("user", "assistant"):
            continue
        m = r.get("message") or {}
        content = m.get("content")
        ts = r.get("timestamp", "")
        if isinstance(content, str):
            if r["type"] == "user":
                t = clean_user_text(content)
                if t:
                    yield "user", ts, t
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") != "text":
                continue
            text = block.get("text", "")
            if r["type"] == "user":
                text = clean_user_text(text)
                if text:
                    yield "user", ts, text
            else:
                if text.strip():
                    yield "codex" if r.get("provider") == "openai" else "claude", ts, text.strip()


def render(path):
    from session_records import session_id as get_sid
    session_id = get_sid(path)
    turns = list(iter_turns(path))
    if not turns:
        return None, None
    first_ts = turns[0][1][:10] if turns[0][1] else "unknown-date"
    out_name = f"{first_ts}-{session_id[:8]}.md"
    lines = [
        f"# Session {first_ts} ({session_id[:8]})",
        "",
        f"Archived from `{os.path.basename(path)}` — dialogue only; tool activity omitted; secrets redacted.",
        "",
    ]
    prev_role = None
    for role, ts, text in turns:
        if role != prev_role:
            label = "User" if role == "user" else "Codex" if role == "codex" else "Claude"
            stamp = f" · {ts[11:16]}" if len(ts) >= 16 else ""
            lines += [f"## {label}{stamp}", ""]
            prev_role = role
        lines += [redact(text), ""]
    return out_name, "\n".join(lines)


def main():
    total = 0
    for src, dest in sources():
        os.makedirs(dest, exist_ok=True)
        written = []
        for path in sorted(glob.glob(os.path.join(src, "*.jsonl"))):
            name, content = render(path)
            if not name:
                continue
            with open(os.path.join(dest, name), "w", encoding="utf-8") as f:
                f.write(content)
            written.append(name)
        total += len(written)
        print(f"archived {len(written):4d} sessions -> "
              f"{os.path.relpath(dest, REPO)}")
    print(f"{total} sessions archived")


if __name__ == "__main__":
    main()
