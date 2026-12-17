"""Who the request in this thread is (17-11-2026): set by the guest door (panes/guestdoor.py) around a request served for a guest, read by the agent pane (a session created now
belongs to him and runs in his sandbox: panes/guestwall.py) and by the push service (his devices get his panes' notifications, never the owner's). The owner's own doors never set it,
so every reader sees None there and behaves exactly as before."""
import threading

_L = threading.local()


def set(gid):                       # noqa: A001 - the module's own verb
    _L.gid = gid


def clear():
    _L.gid = None
    _L.creating = None


def current():
    return getattr(_L, "gid", None)


def creating():
    """The guest id when the request in this thread may create a pane (a key nobody has: it becomes his), else None."""
    return getattr(_L, "creating", None)


def set_creating(gid):
    _L.creating = gid
