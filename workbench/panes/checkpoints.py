"""Per-turn git checkpoints under refs/wb/checkpoints/<pane>/<turn> (T3 Code's CheckpointStore.ts, in Python): the working
tree as a turn began (tracked changes + small untracked files), built in a throwaway index. HEAD, the index, branches and
files are left alone; the refs are never pushed. A shared checkout's turn diff holds other agents' edits too.
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from ._live import keep

PREFIX = "refs/wb/checkpoints"
KEEP = 40                      # checkpoints kept per pane; older refs are dropped and git collects their objects
MAX_UNTRACKED = 1_000_000      # bytes; this repo holds 14 GB of untracked data, 27 MB of it in files under this size
MAX_NEW = 2000                 # untracked files per checkpoint
MAX_DIFF = 200_000             # bytes of patch sent to the page
SECRET = re.compile(r"(^|/)(\.env[^/]*|[^/]*\.(pem|key|p12|kdbx)|[^/]*(secret|credential|token)s?\.(json|ya?ml|txt))$", re.I)
_SLOTS = keep(globals(), "_SLOTS", lambda: threading.Semaphore(3))      # snapshots running at once
_WHO = {f"GIT_{role}_{k}": v for role in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "workbench"), ("EMAIL", "workbench@localhost"))}


def git(repo, *args, index=None, stdin=None):
    env = {**os.environ, **_WHO, "GIT_OPTIONAL_LOCKS": "0", **({"GIT_INDEX_FILE": str(index)} if index else {})}
    r = subprocess.run(["git", "-C", str(repo), "-c", "core.quotepath=off", *args], input=stdin, capture_output=True,
                       env=env, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode:
        raise RuntimeError(f"git {args[0]}: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout.decode("utf-8", "surrogateescape")


def repo_of(path):
    try:
        return git(path, "rev-parse", "--show-toplevel").strip() or None
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return None


def _ref_root(pane):
    return f"{PREFIX}/{re.sub(r'[^A-Za-z0-9_-]', '-', str(pane))[:80]}"


def snapshot(repo):
    """(tree id, untracked paths left out) of the working tree, written through a copy of the index."""
    with tempfile.TemporaryDirectory(prefix="wb-ckpt-") as tmp:
        index = Path(tmp) / "index"
        real = Path(repo) / git(repo, "rev-parse", "--git-path", "index").strip()
        try:
            shutil.copy2(real, index)           # its stat cache spares rehashing every unchanged file
        except FileNotFoundError:
            pass
        git(repo, "add", "-u", index=index)
        take, left = [], []
        for rel in filter(None, git(repo, "ls-files", "-o", "--exclude-standard", "-z", index=index).split("\0")):
            try:
                st = os.lstat(Path(repo) / rel)
            except OSError:
                continue
            small = (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)) and st.st_size <= MAX_UNTRACKED
            (take if small and not SECRET.search(rel) and len(take) < MAX_NEW else left).append(rel)
        if take:
            git(repo, "update-index", "--add", "-z", "--stdin", index=index, stdin="\0".join(take).encode("utf-8", "surrogateescape"))
        return git(repo, "write-tree", index=index).strip(), left


def list_checkpoints(repo, pane):
    """Oldest first: {turn, ref, commit, t}."""
    out = git(repo, "for-each-ref", "--format=%(refname) %(objectname) %(creatordate:unix)", _ref_root(pane) + "/")
    rows = [{"turn": int(p[0].rsplit("/", 1)[1]), "ref": p[0], "commit": p[1], "t": int(p[2])}
            for p in map(str.split, out.splitlines()) if len(p) == 3 and p[0].rsplit("/", 1)[1].isdigit() and p[2].isdigit()]
    return sorted(rows, key=lambda r: r["turn"])


def capture(repo, pane, turn=None):
    """Snapshot now as <pane>/<turn> (default: the next number). A ref that exists is never moved."""
    with _SLOTS:
        tree, left = snapshot(repo)
        old = list_checkpoints(repo, pane)
        turn = int(turn) if turn is not None else (old[-1]["turn"] + 1 if old else 1)
        try:
            head = ["-p", git(repo, "rev-parse", "-q", "--verify", "HEAD").strip()]
        except RuntimeError:
            head = []                           # a repo with no commit yet
        message = f"wb checkpoint {pane} turn {turn}\n\n" + "".join(f"left-out: {p}\n" for p in left)
        commit = git(repo, "commit-tree", tree, *head, stdin=message.encode("utf-8", "surrogateescape")).strip()
        ref = f"{_ref_root(pane)}/{turn}"
        git(repo, "update-ref", ref, commit, "")            # "" = only if the ref does not exist
        for row in old[:max(0, len(old) + 1 - KEEP)]:
            git(repo, "update-ref", "-d", row["ref"])
        return {"turn": turn, "ref": ref, "commit": commit}


def diff(repo, pane, scope="turn", turn=None):
    """`turn`: a checkpoint (the newest) to the next one or now; `uncommitted`: HEAD to now; `branch`: from main to now."""
    target = None
    if scope == "turn":
        rows = list_checkpoints(repo, pane)
        at = next((i for i, r in enumerate(rows) if r["turn"] == turn), None) if turn is not None else len(rows) - 1
        if at is None or at < 0:
            return {"scope": scope, "turn": turn, "files": [], "patch": "", "note": "no checkpoint of this turn yet"}
        base, turn = rows[at]["commit"], rows[at]["turn"]
        target = rows[at + 1]["commit"] if at + 1 < len(rows) else None
    elif scope == "uncommitted":
        base = "HEAD"
    elif scope == "branch":
        base = git(repo, "merge-base", "HEAD", "main").strip()
    else:
        raise ValueError("scope is turn, uncommitted or branch")
    target = target or snapshot(repo)[0]
    plain = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color")
    num = lambda n: None if n == "-" else int(n)            # noqa: E731 - "-" is a binary file
    files = [{"path": p[2], "add": num(p[0]), "del": num(p[1])} for p in
             (row.split("\t", 2) for row in git(repo, *plain, "--numstat", "-z", base, target).split("\0") if row) if len(p) == 3]
    patch = git(repo, *plain, base, target).encode("utf-8", "replace")
    return {"scope": scope, "turn": turn, "files": files, "patch": patch[:MAX_DIFF].decode("utf-8", "replace"),
            "truncated": len(patch) > MAX_DIFF}


def rollback(repo, ref):
    """Put the working-tree files back to checkpoint `ref` (no route or button). HEAD, the index and branches stay put,
    and the state being left is checkpointed first (`safety`), so this can be undone the same way."""
    m = re.fullmatch(re.escape(PREFIX) + r"/([A-Za-z0-9_-]+)/\d+", str(ref))
    if not m:
        raise ValueError("not a checkpoint ref")
    left = {ln[10:] for ln in git(repo, "log", "-1", "--format=%B", ref).splitlines() if ln.startswith("left-out: ")}
    wanted = git(repo, "rev-parse", "--verify", ref).strip()     # before `capture` prunes the oldest
    safety = capture(repo, m.group(1))
    rows = git(repo, "diff", "--name-status", "--no-renames", "-z", wanted, safety["commit"]).split("\0")
    restored, removed = [], []
    for status, path in zip(rows[::2], rows[1::2]):
        if status != "A":
            restored.append(path)
        elif path not in left:                  # a file the checkpoint skipped existed then: never deleted
            (Path(repo) / path).unlink(missing_ok=True)
            removed.append(path)
    if restored:
        git(repo, "restore", f"--source={wanted}", "--worktree", "--pathspec-from-file=-", "--pathspec-file-nul",
            stdin="\0".join(restored).encode("utf-8", "surrogateescape"))
    return {"restored": restored, "removed": removed, "safety": safety["ref"]}


def auto(session, worktree=lambda key: None):
    """At the start of a turn in a running Workbench (routes._send): checkpoint the pane's checkout, off the request."""
    flag = os.environ.get("WB_CHECKPOINTS")
    main = Path(getattr(sys.modules.get("__main__"), "__file__", "") or "").name
    if flag == "0" or (flag != "1" and main not in ("server.py", "scratch_server.py")):
        return                                  # a unit test that sends must not write refs into the real repo

    def run():
        try:
            repo = repo_of(worktree(session.key) or session.cwd)
            if repo:
                capture(repo, session.key)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as e:
            print(f"[checkpoints] {session.key}: {e}")
    threading.Thread(target=run, daemon=True, name="checkpoint").start()
