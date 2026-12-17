"""Standalone stub: per-turn guest sandbox grants do not exist without the guest door."""
ROOTS = ()


class TurnGrant:
    transcripts_isolated = True

    def __init__(self, *a, **kw):
        raise RuntimeError("guest sandbox grants are not part of the standalone Workbench")


def project_family(pid):
    return (pid,) if pid else ()


def project_modes(guest):
    return {}


def mode_in(modes, project):
    return ""


def sandbox_profile(grant, worktree, scratch, read=(), write=(), repo=None, home=None, egress=None):
    raise RuntimeError("guest sandbox grants are not part of the standalone Workbench")
