"""Workbench core: project discovery, safe paths, JSON that browsers accept.

The workbench is a SHELL. It knows almost nothing about any particular
project — it discovers them, then lets panes (workbench/panes/*.py) answer
questions about them. my-project is just the project with the richest adapter.

LOCALHOST BY DEFAULT, DELIBERATELY. It binds 127.0.0.1, opens files in VS Code
and runs agents with full tool access. That is safe because nothing but this
machine can reach it. Exposing that same server to a network — a tunnel, a
hand-edited 0.0.0.0 bind, a port forward — turns every one of those into
remote code execution, because none of the locks in server.py is
authentication.

There is exactly one supported way to be reachable from another device:
`server.py --remote`, which binds wider AND requires a shared secret on every
request (tools/remote_access.py), refuses to start without one, and leaves the
agent pane off unless --remote-agent is also given. Anything else is still the
hole it always was. The sharing model for a second person remains: run your
own copy (see SETUP.md).
"""
import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path

try:
    import jsonledger
except ImportError:                       # imported as workbench.core
    from workbench import jsonledger

try:
    import noconsole
except ImportError:                       # imported as workbench.core
    from workbench import noconsole
noconsole.install()          # no child of this process ever opens a console

try:
    import host_config
except ImportError:
    from workbench import host_config
try:
    import project_capabilities as _project_capabilities
except ImportError:
    from workbench import project_capabilities as _project_capabilities
HOST = host_config.load()
WS = Path(HOST["paths"]["workspace"])
SCAN = ("projects", "competitions")
# Archived projects stay on disk where they are (paths are referenced from
# ~1,260 files, my-project is a nested repo, timers read it) but leave the
# chooser and the company-wide views. One id per line; "#" starts a comment.
ARCHIVE_LIST = "projects/ARCHIVED.txt"


# ── projects ──────────────────────────────────────────────────────────
# One `git log` per project is 5 subprocesses on every /api/boot and every
# pane request that asks who the projects are -- 174 ms measured, paid by
# every pane, forever. The commit a project sits on does not change between
# two requests a second apart, so it is cached briefly. Nothing else in
# projects() is cached: the `has` flags and the scan stay live.
_GIT_TTL = 15.0
_git_cache = {}


def _git(path):
    key = str(path)
    hit = _git_cache.get(key)
    if hit and time.time() - hit[0] < _GIT_TTL:
        return hit[1]
    try:
        env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
        out = subprocess.run(["git", "-C", str(path), "log", "-1",
                              "--format=%h|%cs|%s"], capture_output=True,
                             text=True, timeout=8, env=env,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        sha, date, subj = out.split("|", 2)
        got = {"sha": sha, "date": date, "subject": subj}
    except Exception:
        got = {}
    _git_cache[key] = (time.time(), got)
    return got


def archived_ids():
    """Ids listed in ARCHIVE_LIST, read live (Home had too many)."""
    try:
        text = (WS / ARCHIVE_LIST).read_text(encoding="utf-8")
    except OSError:
        return set()
    return {ln.split("#", 1)[0].split()[0] for ln in text.splitlines()
            if ln.split("#", 1)[0].strip()}


def _scan():
    """Every project directory, archived or not, without metadata."""
    out = [{"id": "workspace", "name": "Workspace", "rel": ".",
            "kind": "workspace"}]
    gone = archived_ids()
    for group in SCAN:
        base = WS / group
        if not base.is_dir():
            continue
        for p in sorted(base.iterdir()):
            if not p.is_dir() or p.name.startswith((".", "_")):
                continue
            out.append({"id": p.name, "name": p.name, "rel": f"{group}/{p.name}",
                        "kind": group[:-1], "archived": p.name in gone})
    for pr in out:
        pr.setdefault("archived", False)
        pr["path"] = str(WS / pr["rel"])
    return out


def archived_projects():
    """The archived entries, cheap (no Git, no discovery): for /api/boot, so a
    pane or link already on an archived id keeps working."""
    return [pr for pr in _scan() if pr["archived"]]


def projects(archived=False):
    """Every live project in the workspace; archived=True adds the archived.

    A project is any directory under projects/ or competitions/, plus the
    workspace root itself. The DIRECTORY is the marker, so a project appears
    with no registration step — and, since Home is the project chooser, a
    chooser that hid the two competitions without a CLAUDE.md would simply be
    wrong. Whether one exists is reported as has.claude instead. Ids listed
    in ARCHIVE_LIST are left out unless asked for.
    """
    out = [pr for pr in _scan() if archived or not pr["archived"]]
    for pr in out:
        d = WS / pr["rel"]
        pr["git"] = _git(d)
        caps = _project_capabilities.discover(
            d, exclude=SCAN if pr["kind"] == "workspace" else (), stale_ok=True)
        pr["capabilities"] = _project_capabilities.summary(caps)
        pr["has"] = {
            "claude": (d / "CLAUDE.md").exists(),
            "registry": (d / "registry/lanes.tsv").exists(),
            "ledger": caps["run_ledgers"]["available"],
            "results": caps["results"]["available"],
            "figures": caps["figures"]["available"],
            "literature": caps["literature"]["available"],
            "scripts": caps["scripts"]["available"],
            "logs": (d / "logs").is_dir(),
            "knowledge": (d / "KNOWLEDGE.md").exists(),
            "decisions": (d / "DECISIONS.md").exists(),
        }
        pr["n_scripts"] = caps["scripts"]["count"]
    return out


def project(pid):
    return next((p for p in projects(archived=True) if p["id"] == pid), None)


def proot(pid):
    """Path of a known project id, without Git or capability discovery.

    Unknown ids used to fall back to the workspace.  That made a misspelled
    project on any mutating route a workspace write, so invalid ids now fail
    before a pane can construct a destination.

    IDs are exact directory names, never paths (either slash style or a drive
    prefix). Links must stay strictly inside their project container, which
    must itself stay inside the workspace. Return the original path spelling,
    as projects() does; workspace is the only ID that resolves to WS itself.
    """
    if (not isinstance(pid, str) or not pid or pid.startswith((".", "_"))
            or any(c in pid for c in "/\\:\0")):
        raise ValueError(f"unknown project id: {pid}")
    if pid == "workspace":
        return WS
    for group in SCAN:
        base = WS / group
        candidate = base / pid
        try:
            if not candidate.is_dir():
                continue
            # Windows accepts case/short-name/trailing-dot aliases. The listing
            # contract matches IDs exactly; read names only, not project metadata.
            if pid not in os.listdir(base):
                continue
            resolved_base = base.resolve(strict=True)
            resolved = candidate.resolve(strict=True)
            if (WS.resolve() not in resolved_base.parents
                    or resolved_base not in resolved.parents):
                break
            return candidate
        except (OSError, RuntimeError):
            # An inaccessible/looping target must not select another destination.
            break
    raise ValueError(f"unknown project id: {pid}")


def capabilities(pid):
    """Full cached capability manifest for one known project."""
    root = proot(pid)
    return _project_capabilities.discover(
        root, exclude=SCAN if pid == "workspace" else ())


# ── bringing a file in from the machine ──────────────────────────────────
# A pane that serves the workspace should not also serve the whole disk: the
# phone server exposes these routes over Tailscale. So a file is COPIED in
# from one of three well-known folders, the original untouched, and the source
# path is checked HERE rather than in each pane (2026-09-02).
INBOX_DIRS = ("Downloads", "Desktop", "Documents")
INBOX_DAYS = 120
INBOX_MAX = 40
INBOX_BYTES = 400 * 1024 * 1024


def inbox_roots():
    home = Path.home()
    return [home / d for d in INBOX_DIRS if (home / d).is_dir()]


def inbox(exts, days=INBOX_DAYS, limit=INBOX_MAX):
    """Recent files of these extensions lying around the machine, newest first."""
    exts = {e.lower() for e in exts}
    cut = time.time() - days * 86400
    out = []
    for root in inbox_roots():
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for f in entries:
            try:
                if f.suffix.lower() not in exts or not f.is_file():
                    continue
                st = f.stat()
            except OSError:
                continue
            if st.st_mtime < cut:
                continue
            out.append({"src": str(f), "name": f.name, "where": root.name,
                        "size": st.st_size, "at": st.st_mtime})
    out.sort(key=lambda r: -r["at"])
    return out[:limit]


def inbox_read(src, exts):
    """Bytes of a file the user picked from the inbox, or ValueError.

    The parent must BE one of the inbox folders — not merely under one — so
    this can never be turned into a read-anything primitive."""
    exts = {e.lower() for e in exts}
    try:
        f = Path(str(src)).resolve()
    except OSError:
        raise ValueError("bad path")
    if f.parent not in [r.resolve() for r in inbox_roots()]:
        raise ValueError("that file is not in " + ", ".join(INBOX_DIRS))
    if f.suffix.lower() not in exts or not f.is_file():
        raise ValueError("not a file this pane can take")
    if f.stat().st_size > INBOX_BYTES:
        raise ValueError("that file is too big")
    return f.name, f.read_bytes()


def unique_name(target):
    """Never overwrite: a second copy becomes 'name (2).ext'."""
    target = Path(target)
    if not target.exists():
        return target
    for i in range(2, 200):
        alt = target.with_name(f"{target.stem} ({i}){target.suffix}")
        if not alt.exists():
            return alt
    raise ValueError("too many copies of that name")


def land(dest_dir, name, raw):
    """Write bytes into the workspace under a name that is free."""
    name = Path(str(name)).name
    if name in ("", ".", ".."):           # "" became the folder itself, and its "(2)" copy landed beside it, outside
        raise ValueError("not a file name")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    while True:
        target = unique_name(dest_dir / name)
        try:
            with open(target, "xb") as f:     # exclusive: an upload of the same name in between keeps its file
                f.write(raw)
            return target
        except FileExistsError:
            continue


def safe(root, rel):
    """Resolve rel under root, refusing anything that escapes it.

    Every pane that reads a user-supplied path goes through here. Even on
    localhost this stops a typo or a stray '..' in a data file from walking
    the whole disk.
    """
    root = Path(root).resolve()
    p = (root / str(rel).lstrip("/\\")).resolve()
    if root != p and root not in p.parents:
        raise ValueError(f"path escapes project root: {rel}")
    return p


_CODE_EXE = None


def _code_exe():
    """Absolute path to VS Code's executable, or None.

    Resolved to the .exe on purpose. `code` is a .cmd shim, and launching a
    shim through the shell means cmd.exe parses the FILENAME: a figure called
    `fig&ver&.png` runs `ver`, because list2cmdline quotes spaces and quotes
    but not `&`, `|` or `^`. That was reproduced, not theorised. The .exe takes
    its argv as a list with no shell anywhere in the path.
    """
    global _CODE_EXE
    if _CODE_EXE is not None:
        return _CODE_EXE or None
    cands = []
    shim = shutil.which("code") or shutil.which("code.cmd")
    if shim:                       # ...\Microsoft VS Codein\code.cmd
        cands.append(Path(shim).resolve().parent.parent / "Code.exe")
    la = os.environ.get("LOCALAPPDATA", "")
    if la:
        cands.append(Path(la) / "Programs/Microsoft VS Code/Code.exe")
    cands += [Path("C:/Program Files/Microsoft VS Code/Code.exe"),
              Path("C:/Program Files (x86)/Microsoft VS Code/Code.exe")]
    for c in cands:
        try:
            if c.is_file():
                _CODE_EXE = str(c)
                return _CODE_EXE
        except OSError:
            continue
    _CODE_EXE = ""
    return None


# Characters cmd.exe would treat as syntax. Only consulted on the shim
# fallback, where a shell is unavoidable; the .exe path does not care.
_SHELL_META = set('&|^<>"')


def open_in_editor(path):
    """Hand a file to VS Code. The user asked for this by name: figures should
    appear in a tab rather than be hunted for in the tree.

    Never `shell=True`. The argument is a filename that came from the
    filesystem, and filenames are attacker-controlled the moment the user
    clones a repo or unzips a dataset.
    """
    exe = _code_exe()
    if exe:
        try:
            subprocess.Popen([exe, str(path)], shell=False,
                             close_fds=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return True
        except OSError:
            pass
    # No .exe found. On Windows the shim is a .cmd that needs a shell, so refuse anything cmd.exe would read as syntax
    # rather than hand it over and hope. A POSIX `code` is a script exec'd directly: shell=True there made the path $0 of sh.
    if os.name == "nt" and _SHELL_META & set(str(path)):
        raise ValueError("refusing to open a path containing shell "
                         "metacharacters without VS Code's executable")
    for shim in (shutil.which("code"), shutil.which("code.cmd")):
        if not shim:
            continue
        try:
            # the shim is a .cmd: without this it flashes a console window
            subprocess.Popen([shim, str(path)], shell=os.name == "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return True
        except OSError:
            continue
    return False


# ── json a browser will actually parse ────────────────────────────────
def clean(o):
    """NaN/Inf are not JSON. Python emits them anyway and every browser then
    rejects the WHOLE response, so one missing cell blanks an entire view."""
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else o
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, Path):
        return str(o)
    if hasattr(o, "item"):                      # numpy scalar
        try:
            return clean(o.item())
        except Exception:
            return str(o)
    return o


def dumps(obj):
    return json.dumps(clean(obj), default=str, allow_nan=False).encode()
