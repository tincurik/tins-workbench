"""Standalone stub: the guest sandbox wall. With no guest door, no pane belongs to a guest, so nothing is wrapped or framed."""
GUESTD = "/nonexistent/guestd.py"
GUEST_CLAUDE = "/nonexistent/claude"


def owner(key):
    return None


def box_enabled(gid):
    return False


def adopt(s):
    return None


def wrap(s, argv):
    return argv


def _strip(argv):
    return list(argv)


def clean_body(body):
    return body


def name_of(gid):
    return str(gid or "")


def frame(prompt, gid):
    return prompt
