"""Standalone stub of the guest project scope. Only the generic part survives: a delegated worker's project is read from its
record (`project`, a `Project: <id>` line in the brief, or a single `projects/<id>/` path the brief names)."""
import re
from pathlib import Path

DEFAULT_CLOSED = ()
PROJECT_EQUIV = {}
_PROJ_PATH_RE = re.compile(r"(?:^|[\s`\"'(])(?:(?:~|\.{0,2})/)?(?:projects|collab)/([A-Za-z0-9._-]{1,60})(?:/|[\s`\"'),.:;]|$)")
_PROJ_HDR_RE = re.compile(r"(?im)^\s*project\s*:\s*([A-Za-z0-9._-]{1,60})\s*$")


def _default_state_dir(state_dir=None):
    return Path(state_dir) if state_dir else Path.home() / ".claude" / "workbench-agent"


def project_family(pid):
    return (pid,) if pid else ()


def _canon_project(pid, ids):
    return pid if pid and (ids is None or pid in ids) else None


def active_projects():
    return []


def project_from_cwd(cwd):
    m = re.search(r"(?:^|/)(?:projects|collab)/([A-Za-z0-9._-]{1,60})(?:/|$)", str(cwd or "").replace("\\", "/"))
    return m.group(1) if m else None


def infer_worker_project(rec, allowed_ids=None):
    if not isinstance(rec, dict) or not isinstance(rec.get("delegate"), dict):
        return None
    d = rec["delegate"]
    check = (lambda p: _canon_project(p, allowed_ids)) if allowed_ids is not None else (lambda p: p if p and p != "workspace" else None)
    for explicit in (rec.get("project"), d.get("project")):
        if explicit and explicit != "workspace":
            return check(str(explicit))
    brief = str(d.get("brief") or "")
    m = _PROJ_HDR_RE.search(brief)
    if m:
        return check(m.group(1).strip())
    mentioned = {x for x in _PROJ_PATH_RE.findall(brief) if x != "workspace"}
    return check(next(iter(mentioned))) if len(mentioned) == 1 else None


def is_personal_pane(s):
    return False


def guest_visible_projects(guest, store=None):
    return []


def collab_pane_map(state_dir=None, include_meta=True):
    return {}


def meta_pane_map(state_dir=None):
    return {}


def pane_project(s, actives=None, tags=None, by_key=None, children=None, collab_panes=None, state_dir=None):
    return None


def seed_tar(project, dest_dir):
    raise RuntimeError("the guest door is not part of the standalone Workbench")


def bring_back(gid, project, task):
    raise RuntimeError("the guest door is not part of the standalone Workbench")
