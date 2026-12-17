"""What a hot reload must not reset (2026-10-05).

A changed pane lands by re-executing its module IN PLACE: importlib.reload
runs the new source inside the module's existing namespace (server.py
`reload_panes`, driven by workbench/autoreload.py on every save). So each
`X = {}` at module level runs again and rebinds X to an empty object, while
the threads, sessions and processes that held the old one carry on. That is
how the agent pane once lost every running conversation on a reload.

Module-level state that refers to something LIVE — a registry of running
sessions or processes, a lock another thread may hold, a queue a phone is
waiting on, a flag that a scalar `global` rebinds — is written

    _SESSIONS = keep(globals(), "_SESSIONS", dict)

and is the object already there when the module is re-executed, or a new one
on the first import. A pure cache does not need it: losing one costs a
recomputation.

A background thread started at import would start again on every reload, so
it goes through once(). Its loop calls a module-level function on every pass
(`while True: sleep(t); tick()`) rather than inlining the work: the loop frame
keeps the code it started with, but a name looked up each pass resolves to the
reloaded function.

A NEW attribute on a class whose live instances survive (Session, a provider
client) needs a class-level default: a reload swaps those instances onto the
new class, and their __init__ does not run again.
"""


def keep(g, name, make):
    """`g[name]` when this module is being re-executed by a reload, else make()."""
    return g[name] if name in g else make()


def once(g, name, start):
    """Call start() on the first execution of the module only. `name` marks it done."""
    if g.get(name):
        return
    g[name] = True
    start()
