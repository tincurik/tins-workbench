"""Which instruction files each agent role loads ("different mds for different role agents").

Root CLAUDE.md imports agents/CONSTITUTION.md (the trunk), agents/roles/front.md and agents/roles/front-delegate.md, so a
launcher that does nothing gets the front set (The owner's terminal, Workbench surface panes). Every other role passes
`merge(role, ...)` in its one --settings value and appends `text(role)` to its system prompt: claudeMdExcludes
drops front.md and, for every role but front, front-delegate.md too (an @import as well), and, for workers and
one-shot jobs, the owner's global file; autoMemoryEnabled:false drops MEMORY.md. `front-solo` is a front pane with Delegation OFF (direct chat with the owner, no worker spawning): the same shared rulebook as front, minus the
delegation file (`front-delegate.md`).
Probed 20-10 on Claude Code 2.1.304: a second --settings replaces the first, so merge, never add one.
Role table and bytes per role: analysis/role-md/DESIGN.md."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ROLES = ("front", "worker", "seat", "headless", "front-solo", "ask")
ASK_PREFIX = "wb-ask"                # a pane under this key answers Ask on a radar item (panes/radar_ask.py): a worker's reach, no parent
FRONT_GLOB = "**/agents/roles/front.md"
FRONT_DELEGATE_GLOB = "**/agents/roles/front-delegate.md"
GLOBAL_MD = str(Path.home() / ".claude" / "CLAUDE.md")
# what each role leaves out: (front.md, front-delegate.md, the owner's global file, auto-memory). Seats talk to the owner, so they keep
# his global file and memory; workers and one-shot jobs talk to their caller. front-solo = a front pane with Delegation OFF.
DROPS = {"front": (False, False, False, False), "front-solo": (False, True, False, False),
         "seat": (True, True, False, False), "worker": (True, True, True, True),
         "headless": (True, True, True, True), "ask": (True, True, True, True)}


# Roles whose process says so in WB_ROLE. Unset means front (The owner's terminal, surface panes): the exfiltration guard is strict only for
# workers and one-shot jobs and stays out of the way of the panes the owner talks to (security must not limit front-facing tools).
ENV_ROLES = ("seat", "worker", "headless", "ask")


def path(role, root=None):
    return Path(root or ROOT) / "agents" / "roles" / f"{role}.md"


def _file_text(p):
    """A markdown file with HTML comments stripped and blank runs collapsed; '' if missing."""
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError:
        return ""
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"<!--.*?-->", "", raw, flags=re.S)).strip()


def text(role, root=None):
    """The role file to append; "" for front and front-solo (root CLAUDE.md loads their files) or a checkout without the file."""
    if role in ("front", "front-solo"):
        return ""
    return _file_text(path(role, root))


def settings(role):
    front, delegate, glob, memory = DROPS.get(role, DROPS["front"])
    out = {}
    if role in ENV_ROLES:
        out["env"] = {"WB_ROLE": role}       # the exfiltration guard's hook reads it (tools/githooks/exfil_guard.py STRICT_ROLES)
    excludes = ([FRONT_GLOB] if front else []) + ([FRONT_DELEGATE_GLOB] if delegate else []) + ([GLOBAL_MD] if glob else [])
    if excludes:
        out["claudeMdExcludes"] = excludes
    if memory:
        out["autoMemoryEnabled"] = False
    return out


def merge(role, base=None):
    """`base` settings (a dict, or None) with the role's entries added; excludes are unioned and a
    setting `base` already has is kept."""
    out = dict(base or {})
    for k, v in settings(role).items():
        if k == "claudeMdExcludes":
            out[k] = list(dict.fromkeys(list(out.get(k) or []) + v))
        elif k == "env":
            out[k] = {**v, **(out.get(k) or {})}
        else:
            out.setdefault(k, v)
    return out


def cli_args(role, base=None, root=None):
    """`--settings` and `--append-system-prompt` for a `claude -p` launcher that passes neither itself."""
    a = []
    s = merge(role, base)
    if s:
        a += ["--settings", json.dumps(s)]
    t = text(role, root)
    if t:
        a += ["--append-system-prompt", t]
    return a


IMPORT = re.compile(r"^@(\S+)\s*$")
IMPORT_DEPTH = 5                     # Claude Code's own limit for nested @imports


def _expand(path, drop, depth=0, seen=None):
    """One CLAUDE.md with its whole-line @imports read in place (relative to the file), files in `drop` left out."""
    seen = set() if seen is None else seen
    p = Path(path).resolve()
    if p in seen or depth > IMPORT_DEPTH or any(p.match(g) for g in drop):
        return ""
    seen.add(p)
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError:
        return ""
    out = []
    for line in re.sub(r"<!--.*?-->", "", raw, flags=re.S).splitlines():
        m = IMPORT.match(line.strip())
        if m:
            target = Path(m.group(1)).expanduser()
            out.append(_expand(target if target.is_absolute() else p.parent / target, drop, depth + 1, seen))
        else:
            out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _strip_covered_sections(text, native_md):
    key = lambda h: re.sub(r"\s*\([^)]*\)\s*$", "", h.strip()).lower()
    covered = {key(m.group(1)) for m in re.finditer(r"^#\s+(.+)$", _file_text(Path(native_md)), re.M)}
    if not covered:
        return text
    kept = [s.strip() for s in re.split(r"(?m)(?=^#\s+)", text)
            if s.strip() and not ((m := re.match(r"^#\s+(.+)$", s.lstrip(), re.M)) and key(m.group(1)) in covered)]
    return "\n\n".join(kept)


def _memory_file(here, root=None, memory_md=None):
    """Claude Code's project MEMORY.md for `here` (or an ancestor), so Gemini/Codex front panes see it too."""
    if memory_md is not None:
        return Path(memory_md) if memory_md else None
    base = Path(here if here else (root or ROOT)).resolve()
    for d in (base, *base.parents):
        p = Path.home() / ".claude" / "projects" / ("-" + str(d).lstrip("/").replace("/", "-")) / "memory" / "MEMORY.md"
        if p.is_file():
            return p
    return None


def instructions(role, cwd=None, root=None, global_md=None, native_global_md=None, memory_md=None):
    """The instruction files a Claude pane of `role` loads, as one text, for a harness that does not read them the way
    Claude Code does. Pi reads the first of AGENTS.md / CLAUDE.md in each directory, raw: in this repo that is
    AGENTS.md, so core.md, the role file and the owner's global file never reached a Pi pane (burn 24-10, pi-pane-stalls;
    the owner: "do you have ClaudeMD, agentsMD? Do you have my rules?"). Claude Code's order: the owner's global file when the
    role keeps it, every CLAUDE.md from the outermost directory down to `cwd` with its @imports expanded (front.md
    left out for front, front-delegate.md for every role but front), then project MEMORY.md when the role keeps
    auto-memory, then the role file (`text`)."""
    front, delegate, glob, memory = DROPS.get(role, DROPS["front"])
    drop = ([FRONT_GLOB] if front else []) + ([FRONT_DELEGATE_GLOB] if delegate else [])
    parts = []
    if not glob:
        g = _expand(global_md or GLOBAL_MD, drop)
        if g and native_global_md:
            g = _strip_covered_sections(g, native_global_md)
        if g:
            parts.append(g)
    here = Path(cwd or root or ROOT).resolve()
    for d in reversed([here, *here.parents]):
        t = _expand(d / "CLAUDE.md", drop)
        if t:
            parts.append(t)
    if not memory:
        mf = _memory_file(here, root, memory_md)
        if mf:
            mt = _file_text(mf)
            if mt:
                parts.append(mt)
    t = text(role, root)
    if t:
        parts.append(t)
    return "\n\n".join(parts)


def of_session(s):
    """The role of a Workbench Claude pane: a delegated worker, a round-table seat, or front (The owner's
    chats, ghosts and older child panes the owner may talk to). An unreadable registry counts as front."""
    try:
        if str(getattr(s, "key", "")).startswith("discuss-"):
            return "seat"
        if str(getattr(s, "key", "")).startswith(ASK_PREFIX):
            return "ask"
        from . import delegation
        if delegation.is_worker(s.key):
            return "worker"
        from . import providers
        if not providers.get_adapter(getattr(s, "provider", "anthropic") or "anthropic").caps.supports_delegation:
            # Local HTTP models have no shell/delegation; every real front pane gets the unified front rule (v3 Wave 1, 08-12)
            return "front-solo"
    except Exception:
        pass
    return "front"


SKILL_DIR = Path(".claude") / "skills"


def skills_index(root=None, exclude=()):
    """One line per skill a Claude pane is offered (`.claude/skills/<name>/SKILL.md`: its frontmatter name and description), for
    a harness that does not list them itself; the agent opens the SKILL.md whose description fits ("we give context
    and skills like to claude agents")."""
    skip, out = set(exclude or ()), []
    for f in sorted((Path(root or ROOT) / SKILL_DIR).glob("*/SKILL.md")):
        if f.parent.name in skip:
            continue
        try:
            head = f.read_text(encoding="utf-8").split("---", 2)
        except OSError:
            continue
        meta = dict(re.findall(r"^(name|description):\s*(.+)$", head[1], re.M)) if len(head) == 3 else {}
        name = meta.get("name") or f.parent.name
        desc = meta.get("description", "").strip()
        out.append(f"- {name} ({SKILL_DIR / f.parent.name / 'SKILL.md'}): {desc}")
    return "\n".join(out)
