"""An ask pane's CLI runs inside the OS wall (tools/askbox/askbox.py; the owner's Yes on "Sandbox the radar ask agents", 05-11).

wrap() gives the spawn path a one-line launcher to run where it would run `claude`, so the shim and the agent host stay as they are. A pane
that cannot get its wall does not start: wrap() raises, the launcher refuses without bubblewrap.
"""
import json
import os
import shlex
import sys
from pathlib import Path

KEY_PREFIX = "wb-ask"
ASKBOX = Path(__file__).resolve().parents[2] / "tools/askbox/askbox.py"


def walled(key):
    return str(key or "").startswith(KEY_PREFIX)


def wrap(key, inner, flags):
    """[launcher, *flags] for a walled key: `inner` (the CLI, as a list) runs inside the box with these flags."""
    root = Path.home() / ".claude/workbench-agent/askbox" / key
    root.mkdir(parents=True, exist_ok=True)
    launcher = root / "claude"
    launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(ASKBOX))} run --key {shlex.quote(key)} --inner {shlex.quote(json.dumps(inner))} -- "$@"\n',
                        encoding="utf-8")
    os.chmod(launcher, 0o700)
    return [str(launcher), *flags]


def direct(key, inner, flags):
    """The launcher's command as argv, for a scripted CLI on a fixture server: its process audit wants fixture Python first."""
    return [sys.executable, str(ASKBOX), "run", "--key", key, "--inner", json.dumps(inner), "--", *flags]
