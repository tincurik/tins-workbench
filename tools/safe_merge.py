#!/usr/bin/env python3
"""safe_merge: land a worker's branch on main without touching uncommitted work and without ever rewriting history.

    python tools/safe_merge.py <branch-or-sha> [<branch-or-sha> ...] [-m "message"] [--dry-run] [--repo DIR] [--into main]

How it works (no stash, no reset, no rebase):

    git merge-tree --write-tree HEAD <ref>   -> the merged tree; a conflict stops here and nothing has changed
    git commit-tree <tree> -p HEAD -p <ref>  -> the merge commit (unreferenced until the next step)
    git merge --ff-only <commit>             -> moves main; git carries every file the merge does not touch
                                                (staged, unstaged, untracked) and refuses, changing nothing, on a
                                                file it would overwrite

A ref already in main is skipped; a ref that main is an ancestor of fast-forwards. Several refs land one after the other.
Exit 0 when every ref is in main afterwards, 1 on a conflict or a refused move, 2 on a usage error. Needs git 2.38+.
Standard library only.
"""
import argparse
import subprocess
import sys

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, creationflags=NO_WINDOW)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
    return r


def is_ancestor(repo, a, b):
    return git(repo, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def land(repo, ref, message=None, dry_run=False):
    """Merge one ref into the checked-out branch. Returns (ok, line)."""
    sha = git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False).stdout.strip()
    if not sha:
        return False, f"{ref}: no such branch or commit"
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    if is_ancestor(repo, sha, head):
        return True, f"{ref}: already in main, skipped"
    if is_ancestor(repo, head, sha):
        if dry_run:
            return True, f"{ref}: would fast-forward to {sha[:10]}"
        r = git(repo, "merge", "--ff-only", sha, check=False)
        return (r.returncode == 0), f"{ref}: " + ("fast-forwarded" if r.returncode == 0 else "refused: " + (r.stderr or r.stdout).strip())
    mt = git(repo, "merge-tree", "--write-tree", "--name-only", "HEAD", sha, check=False)
    if mt.returncode != 0:
        lines = mt.stdout.strip().splitlines()
        conflicts = [ln for ln in lines[1:] if ln.strip() and not ln.startswith(("Auto-merging", "CONFLICT"))] or lines[1:]
        return False, f"{ref}: conflicts, nothing changed:\n  " + "\n  ".join(conflicts[:20] or [mt.stderr.strip()])
    tree = mt.stdout.split()[0]
    if dry_run:
        return True, f"{ref}: merges cleanly"
    msg = message or f"Merge {ref}"
    commit = git(repo, "commit-tree", tree, "-p", head, "-p", sha, "-m", msg).stdout.strip()
    r = git(repo, "merge", "--ff-only", commit, check=False)
    if r.returncode != 0:
        return False, f"{ref}: refused, nothing changed: " + (r.stderr or r.stdout).strip()
    return True, f"{ref}: merged as {commit[:10]}"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("refs", nargs="+", help="branches or commits to land")
    ap.add_argument("-m", "--message", help="merge commit message (default: Merge <ref>)")
    ap.add_argument("--dry-run", action="store_true", help="only say what would happen")
    ap.add_argument("--repo", default=".", help="the checkout to merge into (default: .)")
    ap.add_argument("--into", default="main", help="the branch that must be checked out (default: main)")
    a = ap.parse_args(argv)
    try:
        branch = git(a.repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()
        if branch != a.into:
            print(f"safe_merge: {a.repo} has {branch or 'a detached HEAD'} checked out, not {a.into}", file=sys.stderr)
            return 2
        ok_all = True
        for ref in a.refs:
            ok, line = land(a.repo, ref, a.message, a.dry_run)
            print(line)
            if not ok:
                ok_all = False
                break
        return 0 if ok_all else 1
    except RuntimeError as e:
        print(f"safe_merge: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
