"""Standalone stub: the guest door (sharing panes with outside people on this server) is not part of the public build.

Every caller treats "no guests" as the normal case, so this module answers exactly that: nobody is a guest, no pane has an owner
other than you, and nothing is shared. The real module lives only in the private build.
"""
DEFAULT_ORIGIN = ""


def load(strict=False):
    return {"guests": {}, "pane_tags": {}, "door": {}}


def mutate(fn):
    d = load()
    fn(d)
    return d


def live(g, now=None):
    return False


def owner_of(key, d=None):
    return None


def own_pane(gid, key):
    return None


def auto_share_new(key, now=None, project=None):
    return None


def tag_pane(key, project):
    return None


def project_mode(g, project):
    return ""


def project_limits(g, project):
    return {}


def gemini_lend_active(gid, now=None):
    return None


def link(gid, did, origin=None):
    return ""


def door_link(link, d=None):
    return ""


def add_device(gid, label, once=False, limit=None, probe=False):
    raise RuntimeError("the guest door is not part of the standalone Workbench")
