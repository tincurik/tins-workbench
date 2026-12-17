"""No console window, ever, from a hidden process.

The workbench server (start.vbs), the runs dashboard and the maintenance
watchdog all run under pythonw.exe: no console of their own. On Windows a
child started from such a process gets a BRAND NEW console unless the spawn
says CREATE_NO_WINDOW. Every subprocess.run(...) that forgot the flag was a
black cmd window popping over whatever the user was doing. There were many.

install() closes the hole for the whole process instead of per call site:
subprocess.Popen is patched so every spawn carries CREATE_NO_WINDOW unless the
caller asked for CREATE_NEW_CONSOLE on purpose. asyncio's subprocess support
and os.popen both go through Popen, so they are covered too. os.system is
replaced because the C runtime's system() bypasses Popen entirely.

Per-site flags stay (workbench/test/test_no_console.py enforces them): the
belt is this module, the braces are the lint, and the reviewer rule is in
workbench/REVIEW.md. Import this from every headless entry point:

    import noconsole; noconsole.install()

Harmless on any other OS: it does nothing there.
"""
import os
import subprocess
import sys

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)

_installed = False


def install(force=False):
    """Idempotent. Windows only; a no-op elsewhere."""
    global _installed
    # the marker lives on Popen itself: this module can be imported twice
    # under two names (noconsole / workbench.noconsole) and must still patch once
    if sys.platform != "win32":
        _installed = True
        return
    if getattr(subprocess.Popen.__init__, "_noconsole", False) and not force:
        _installed = True
        return
    _installed = True

    # Find the real underlying Popen.__init__, unwrapping any previous noconsole layers
    orig = subprocess.Popen.__init__
    while getattr(orig, "_noconsole", False) and hasattr(orig, "__wrapped__"):
        orig = orig.__wrapped__

    def __init__(self, *args, **kw):
        flags = kw.get("creationflags", 0)
        if not (flags & NEW_CONSOLE):
            kw["creationflags"] = flags | NO_WINDOW
            si = kw.get("startupinfo")
            if si is None:
                si = subprocess.STARTUPINFO()
                kw["startupinfo"] = si
            else:
                si = si.copy()
                kw["startupinfo"] = si
            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
            si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        __init__.__wrapped__(self, *args, **kw)   # an attribute so a test can spy on it

    __init__.__wrapped__ = orig
    __init__._noconsole = True
    subprocess.Popen.__init__ = __init__

    def system(cmd):
        return subprocess.call(cmd, shell=True, creationflags=NO_WINDOW)

    os.system = system

    # If panes.agent is loaded in this process, ensure its CLI cache points to native claude.exe
    if "panes.agent" in sys.modules:
        try:
            ag = sys.modules["panes.agent"]
            from pathlib import Path
            native = Path.home() / "AppData/Roaming/npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe"
            if native.exists():
                ag._CLI["path"] = str(native)
                if str(native) not in getattr(ag, "CANDIDATES", ()):
                    ag.CANDIDATES = (str(native), *ag.CANDIDATES)
        except Exception:
            pass


def installed():
    return _installed
