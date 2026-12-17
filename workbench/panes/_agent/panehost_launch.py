"""Runs on the LAPTOP (copied there by laptophost.py): starts one `claude` for a laptop-hosted pane and stays its parent.

    python panehost_launch.py <spec.json>

spec = {"claude": path to claude.exe, "args": [...], "env": {...}, "cwd": folder}. stdin, stdout and stderr are inherited, so the
stream-json the Workbench server speaks goes straight through the ssh session it started this under. The CLI's arguments travel in a file,
not on a command line, because the system prompt holds newlines and quotes that cmd.exe and the ssh shell would both mangle.
When ssh goes (the server stopped the pane, or the link dropped) stdin reaches EOF and `claude -p` ends by itself; this wrapper then exits
with its code, and as a guard it ends the CLI when its own stdin is gone for good.
"""
import json
import os
import subprocess
import sys


def main(path):
    with open(path, encoding="utf-8") as f:
        spec = json.load(f)
    env = dict(os.environ)
    env.update({k: str(v) for k, v in (spec.get("env") or {}).items()})
    env.setdefault("PYTHONIOENCODING", "utf-8")
    cwd = spec.get("cwd") or None
    if cwd:
        os.makedirs(cwd, exist_ok=True)
    # os.spawnve, not subprocess: CREATE_NO_WINDOW makes claude.exe exit 1 at once when its stdin is a pipe (measured 17-11), and a console flag of
    # any kind (or a Popen without std handles) detaches it from the ssh pipes. Under sshd there is no desktop for a window to open on.
    if cwd:
        os.chdir(cwd)
    # the CRT joins the argv without quoting, so each element is quoted here the way subprocess would (system prompts hold spaces, quotes, newlines)
    argv = [subprocess.list2cmdline([a]) for a in [spec["claude"]] + list(spec.get("args") or [])]
    return os.spawnve(os.P_WAIT, spec["claude"], argv, env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
