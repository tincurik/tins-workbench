#!/usr/bin/env python
"""Keep the Claude Code and Codex CLIs current, without anyone remembering to.

The workbench spawns `claude` for every agent cell (panes/agent.py, ask.py,
proof.py), so the CLI version the whole console runs on is whatever npm last
installed globally. Left alone that drifts for weeks -- on 2026-09-04 it was
three patches behind and nobody had noticed.

Logon is the one moment when upgrading is actually safe: the Startup folder
runs start.vbs before any cell exists, so no claude.exe holds a file lock and
no live conversation has half its bundle swapped underneath it. So the check
hangs off server startup, in a background thread, and refuses to act whenever a
cell IS running -- a skipped upgrade costs nothing, the next start does it.

Guards, because the server restarts constantly (start.cmd, handover.py, every
code change):

  * a cooldown stamp (.cc-update.json) -- one network check every INTERVAL
    minutes, not one per restart. A failed check retries in RETRY minutes, because
    at logon the network is often not up yet.
  * a lock file (.cc-update.lock) -- the local server (8380) and the phone
    server (8390) come up together at logon, and two concurrent `npm i -g`
    would fight over the same directory.
  * a live-cell check -- see above.

Codex (2026-10-05: it sat at 0.154.0 against 0.160.1 because nothing updated
it; the owner: "do we routinely update cc and codex? bcs we should for sure") gets
the same treatment with its own stamp, and it holds off while a codex.exe runs
(a Codex pane's app-server). The Startup moment no longer comes reliably --
after the keeper, panes outlive restarts -- so two more rules:

  * a scheduled task runs `check`: fleet-cli-update every 15 min on the server (tools/linux_timers.py;
    a daily check left 2.1.311 13 h behind, 03-11), daily on Windows (`install-task`);
  * a deferral expires after MAX_DEFER: both CLIs are native executables now,
    and a running one keeps its own image, so an install under it only
    changes what the NEXT spawn runs. npm leaves a staging directory behind
    when the old binary is locked; _sweep_staging removes it on a later run.

After an install the new binary must answer `--version`; if it does not, the
previous version goes back on and the bad one is skipped until npm moves on.

CLI:
  python workbench/ccupdate.py status        what is installed vs published
  python workbench/ccupdate.py check         run the cooldown-gated check
  python workbench/ccupdate.py update        upgrade now (--force ignores the
                                             cooldown and live cells)
  ... --cli claude|codex|all   which CLI (default: all; `update` alone: claude)
  ... --tag stable    follow npm's `stable` dist-tag instead of `latest`
  python workbench/ccupdate.py install-task  register the daily check (hidden)
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

WB = Path(__file__).resolve().parent
LOCK = WB / ".cc-update.lock"   # shared: two `npm i -g` at once fight over the global prefix

# Per CLI: npm package, the process that holds its binary, the command on PATH, and the stamp.
CLIS = {
    "claude": {"pkg": "@anthropic-ai/claude-code", "proc": "claude", "bin": "claude",
               "stamp": WB / ".cc-update.json"},
    "codex": {"pkg": "@openai/codex", "proc": "codex", "bin": "codex",
              "stamp": WB / ".codex-update.json"},
}
PKG = CLIS["claude"]["pkg"]
STAMP = CLIS["claude"]["stamp"]
INTERVAL = 10 * 60       # seconds between successful checks: under the 15 min timer, so every timer run looks and a restart storm still makes one ("make sure auto update works and is fast")
RETRY = 10 * 60          # seconds before retrying a check that could not reach npm
REPAIR_BACKOFF = 6 * 3600  # a CLI still broken after a wipe-and-reinstall is not wiped again for this long: broken for a reason outside the package, a
                          # repair every timer run would re-download ~370 MB each time (blind review 17-11: ~35 GB a day)
RUNS_GAP = 5
MAX_DEFER = 2 * 86400    # a deferral for running processes expires: the install goes in under them
LOCK_STALE = 900         # a lock older than this belonged to a crashed run
TASK = "fleet-cli-update"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

NPM_CANDIDATES = (
    str(Path.home() / "AppData/Roaming/npm/npm.cmd"),
    "/usr/local/bin/npm",
    "/usr/bin/npm",
)


def _pkg_candidates(pkg):
    return (Path.home() / "AppData/Roaming/npm/node_modules" / pkg.replace("/", os.sep),
            Path.home() / ".npm-global/lib/node_modules" / pkg,
            Path("/usr/local/lib/node_modules") / pkg)


# npm on Windows is a .cmd batch file. When it finishes under a parent that
# has no console, cmd.exe can deliver a console-control termination up the
# process group -- on 2026-09-06 14:16 that killed this script with exit
# 0xC000013A (STATUS_CONTROL_C_EXIT) AFTER npm had installed 2.1.263 and
# BEFORE _save() ran, so the stamp kept saying "deferred, 2.1.261" against a
# finished upgrade and the caller got no output at all. A child in its own
# process group cannot signal ours.
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


# The user's npm registry is closed and its install scripts off (tools/strangers/install_runtime.py): this updater is one of the two
# sanctioned callers, for the two CLIs it names, whose install scripts are how they place their binary.
NPM_ENV = {"npm_config_registry": "https://registry.npmjs.org/", "npm_config_ignore_scripts": "false"}


def _run(cmd, timeout=300):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **NPM_ENV}, creationflags=NO_WINDOW | NEW_GROUP)


def npm():
    return shutil.which("npm") or next(
        (c for c in NPM_CANDIDATES if Path(c).exists()), None)


def pkg_dir(cli="claude"):
    """Where npm put the global install (None if it is somewhere unexpected)."""
    pkg = CLIS[cli]["pkg"]
    for c in _pkg_candidates(pkg):
        if (c / "package.json").exists():
            return c
    n = npm()
    if not n:
        return None
    try:
        root = _run([n, "root", "-g"], timeout=60).stdout.strip()
    except Exception:
        return None
    if root and (Path(root) / pkg / "package.json").exists():
        return Path(root) / pkg
    return None


def installed(cli="claude"):
    """Installed version, read off package.json -- no network, no npm spawn."""
    d = pkg_dir(cli)
    if not d:
        return None
    try:
        return json.loads((d / "package.json").read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError):
        return None


def published(tag="latest", timeout=90, cli="claude"):
    """The version npm publishes under `tag`. Needs the network."""
    n = npm()
    if not n:
        raise RuntimeError("npm not found on PATH")
    r = _run([n, "view", CLIS[cli]["pkg"], f"dist-tags.{tag}"], timeout=timeout)
    v = (r.stdout or "").strip().splitlines()
    v = v[-1].strip() if v else ""
    if not re.fullmatch(r"\d+(\.\d+)*[\w.\-+]*", v or ""):
        raise RuntimeError(f"npm view returned no version for {tag!r}: "
                           f"{(r.stdout or r.stderr or '').strip()[:200]}")
    return v


def _key(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "")) or (0,)


def newer(a, b):
    """True if version a is strictly newer than b."""
    return _key(a) > _key(b)


def cells(cli="claude"):
    """PIDs of live claude (or codex) processes -- the reason to hold off on an upgrade."""
    out, name = [], CLIS[cli]["proc"]
    try:
        if os.name == "nt":
            r = _run(["tasklist", "/FI", f"IMAGENAME eq {name}.exe", "/NH", "/FO", "CSV"],
                     timeout=30)
            for line in (r.stdout or "").splitlines():
                m = re.search(rf'"{name}\.exe","(\d+)"', line)
                if m:
                    out.append(int(m.group(1)))
        else:
            r = _run(["pgrep", "-f", name], timeout=30)
            out = [int(x) for x in (r.stdout or "").split()]
    except Exception:
        pass
    return out


# ── the stamp: what we know, and when we may ask again ────────────────
def stamp(cli="claude"):
    try:
        return json.loads(CLIS[cli]["stamp"].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(cli="claude", **kw):
    s = stamp(cli)
    s.update(kw)
    try:
        CLIS[cli]["stamp"].write_text(json.dumps(s, indent=1), encoding="utf-8")
    except OSError:
        pass
    return s


def _answers(cli):
    """The installed CLI runs: `<cli> --version` exits 0 and prints a version."""
    exe = shutil.which(CLIS[cli]["bin"])
    if not exe:
        return False
    try:
        r = _run([exe, "--version"], timeout=60)
    except Exception:
        return False
    return r.returncode == 0 and bool(re.search(r"\d+\.\d+", r.stdout or ""))


def _runs(cli):
    """`_answers`, asked twice 5 s apart: one slow start on a loaded machine is not a broken install, and a wrong 'broken' wipes the package."""
    if _answers(cli):
        return True
    time.sleep(RUNS_GAP)
    return _answers(cli)


def _wipe(cli):
    """Delete the global package directory, only where npm keeps it (node_modules/<pkg>), so the next install is a fresh one."""
    d = pkg_dir(cli)
    pkg = CLIS[cli]["pkg"]
    if d and d.parts[-len(Path(pkg).parts):] == Path(pkg).parts and "node_modules" in d.parts:
        shutil.rmtree(d, ignore_errors=True)


def _holder_alive():
    """The pid in the lock is a running process (a slow npm install plus its rollback can outlast LOCK_STALE). Unreadable or invalid: not alive."""
    try:
        pid = int(LOCK.read_text().strip())
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except PermissionError:
        return True                                     # it exists, owned by another user
    except (OSError, ValueError):
        return False
    return True


def _claim():
    """Take the lock, or return False. Steals one left by a crashed run."""
    try:
        if LOCK.exists() and time.time() - LOCK.stat().st_mtime > LOCK_STALE and not _holder_alive():
            LOCK.unlink()
    except OSError:
        pass
    try:
        fd = os.open(str(LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except OSError:
        return False
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    return True


def _release():
    try:
        LOCK.unlink()
    except OSError:
        pass


def _sweep_staging(d):
    """Delete the staging directories npm could not clean up itself.

    On Windows npm stages the new package in `node_modules/@anthropic-ai/
    .claude-code-<random>/` and then fails to unlink it when a claude.exe holds
    the old binary open (EPERM). Each leftover is ~100MB of dead weight. The
    name is npm's own convention and nothing else writes it, so matching it is
    unambiguous -- but only ones older than an hour are touched, so a staging
    dir belonging to an install running right now is never pulled out from
    under it.
    """
    gone = []
    parent = d.parent
    for p in parent.glob(f".{d.name}-*"):
        try:
            if p.is_dir() and time.time() - p.stat().st_mtime > 3600:
                shutil.rmtree(p, ignore_errors=True)
                if not p.exists():
                    gone.append(p.name)
        except OSError:
            continue
    return gone


def _claude_wrapper(cli, on):
    """tools/strangers/install_runtime.py: `claude` is a wrapper that keeps a stranger's project settings out; npm's link goes back for the length of an update."""
    if cli != "claude" or os.name == "nt":
        return
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("strangers_install_runtime", Path(__file__).resolve().parent.parent / "tools" / "strangers" / "install_runtime.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        (m.claude_on if on else m.claude_off)()
    except Exception as e:                                         # noqa: BLE001 - an update must go on; the watcher's strangers check names a missing wrapper
        print(f"claude wrapper {'on' if on else 'off'} failed: {e!r}", file=sys.stderr)


def _install(n, spec, cli):
    """npm's global install of `spec`, the claude wrapper off for it: (exit code, stderr). An npm that hangs past the timeout or
    cannot start answers too, with code None: update() never raises (bug hunt 01-12: a timeout took the timer run down, no stamp)."""
    _claude_wrapper(cli, on=False)                                 # npm will not write over a file it did not write
    try:
        r = _run([n, "i", "-g", spec], timeout=600)
        return r.returncode, r.stderr or ""
    except subprocess.TimeoutExpired:
        return None, "timed out after 600 s"
    except OSError as e:
        return None, f"could not run: {e}"
    finally:
        _claude_wrapper(cli, on=True)


def update(tag="latest", force=False, cli="claude", install=False):
    """Install `tag` if it is newer. Returns a result dict; never raises. Updates only: a CLI the user never
    installed is left alone (a stranger's server ran `npm i -g` for both at boot, audit 17-12) unless
    `install` (clicheck's repair of one that was there) or `force` (`ccupdate.py update --force`)."""
    have = installed(cli)
    pkg = CLIS[cli]["pkg"]
    save = lambda **kw: _save(cli, **kw)  # noqa: E731
    res = {"ok": False, "cli": cli, "installed": have, "tag": tag, "action": None}
    if not have and not (install or force):
        return dict(res, ok=True, action="not installed")
    if not _claim():
        res["action"] = "locked: another workbench process is already on it"
        return res
    try:
        try:
            want = published(tag, cli=cli)
        except Exception as e:                                     # noqa: BLE001
            res["action"] = f"check failed: {e}"
            save(last_check=time.time(), next_check=time.time() + RETRY,
                 installed=have, note=res["action"])
            return res
        res["latest"] = want
        broken = bool(have) and not _runs(cli)
        if have and not newer(want, have) and not force and not broken:
            res.update(ok=True, action="current")
            save(last_check=time.time(), next_check=time.time() + INTERVAL,
                 installed=have, latest=want, note="current", deferred_since=None, repaired_at=0)   # it runs: a later break is repaired at once
            return res
        live = cells(cli)
        since = stamp(cli).get("deferred_since") or time.time()
        if live and not force and os.name == "nt" and time.time() - since < MAX_DEFER:
            # Swapping the bundle under a running conversation is how you get a
            # cell that half-works. Deferring costs nothing: the next start,
            # before any cell exists, will do it -- or MAX_DEFER runs out.
            # Windows only: on Linux a running process keeps its open files and
            # the server always has cells running, so it would defer forever (The owner, 2026-10-09).
            res["action"] = f"deferred: {len(live)} {cli} process(es) running ({have} -> {want})"
            save(last_check=time.time(), next_check=time.time() + RETRY,
                 installed=have, latest=want, note=res["action"], deferred_since=since)
            return res
        n = npm()
        if not n:
            res["action"] = "npm not found on PATH"
            return res
        if broken and time.time() - stamp(cli).get("repaired_at", 0) < REPAIR_BACKOFF:
            res["action"] = f"{have} does not answer --version; a repair ran under {REPAIR_BACKOFF // 3600} h ago, not wiping again"
            save(last_check=time.time(), next_check=time.time() + RETRY, installed=have, latest=want, note=res["action"])
            return res
        if broken:
            save(repaired_at=time.time())
            # package.json says installed but the binary does not run: an install cut off half way (16-11 23:17, a reboot killed
            # npm after the new package.json and before its native binary was whole). npm calls the same version up to date and
            # leaves the broken files, so the package goes first and the install starts clean.
            _wipe(cli)
            if stamp(cli).get("skip") == want:                     # the repair puts back what was there, not a release that failed its check
                want = have
        rc, err = _install(n, f"{pkg}@{want}", cli)
        now = installed(cli)
        res["installed"] = now
        if rc != 0 and not (now and not newer(want, now)):
            res["action"] = f"npm exited {rc}: {err[-400:].strip()}" if rc is not None else f"npm install of {pkg}@{want} {err}"
            save(last_check=time.time(), next_check=time.time() + RETRY,
                 installed=now, latest=want, note=res["action"])
            return res
        if not _runs(cli) and (not have or have == now):
            res["action"] = f"{now} installed but does not answer --version" + (" (was broken before: wiped and reinstalled)" if broken else "")
            save(last_check=time.time(), next_check=time.time() + RETRY, installed=now, latest=want, note=res["action"])
            return res
        if have and have != now and not _runs(cli):
            # The new binary does not run: put the old one back rather than leave every pane broken.
            brc, berr = _install(n, f"{pkg}@{have}", cli)
            res["action"] = (f"{now} did not answer --version; rolled back to {have}"
                             + ("" if brc == 0 else f" (npm exited {brc})" if brc is not None else f" (npm {berr})"))
            save(last_check=time.time(), next_check=time.time() + INTERVAL,
                 installed=installed(cli), latest=want, note=res["action"], skip=want)
            return res
        d = pkg_dir(cli)
        res["cleaned"] = _sweep_staging(d) if d else []
        res.update(ok=True, action=f"updated {have} -> {now}" + (f" under {len(live)} running" if live else ""))
        save(last_check=time.time(), next_check=time.time() + INTERVAL,
             last_update=time.time(), installed=now, latest=want, note=res["action"], deferred_since=None, repaired_at=0)   # the back-off is for a repair that failed
        return res
    finally:
        _release()


def maybe_update(tag="latest", force=False, cli="claude"):
    """Cooldown-gated update. This is what startup calls."""
    s = stamp(cli)
    if not force and time.time() < s.get("next_check", 0) and (not installed(cli) or _runs(cli)):
        return {"ok": True, "cli": cli, "action": "cooldown", "installed": installed(cli),
                "latest": s.get("latest")}
    if not force and s.get("skip") and (not installed(cli) or _runs(cli)):
        # A version that failed its --version check stays skipped until npm publishes another.
        try:
            if published(tag, cli=cli) == s["skip"]:
                _save(cli, last_check=time.time(), next_check=time.time() + INTERVAL)
                return {"ok": True, "cli": cli, "action": f"skipping {s['skip']} (failed its check)"}
        except Exception:                                          # noqa: BLE001
            pass
    return update(tag, force=force, cli=cli)


def start_background(tag="latest"):
    """Fire the check off the startup path -- it must never delay serving."""
    import threading

    def go():
        for cli in CLIS:
            try:
                r = maybe_update(tag, cli=cli)
            except Exception as e:                                 # noqa: BLE001
                r = {"action": f"crashed: {e}"}
            if r.get("action") not in ("cooldown", "current"):
                print(f"[ccupdate] {cli}: {r.get('action')}", flush=True)

    t = threading.Thread(target=go, daemon=True, name="ccupdate")
    t.start()
    return t


def install_task():
    """Register the daily check in Task Scheduler: hidden (pythonw), 05:10 and at logon."""
    exe = Path(sys.executable).with_name("pythonw.exe")
    exe = exe if exe.exists() else Path(sys.executable)
    ps = ("$a = New-ScheduledTaskAction -Execute '{exe}' -Argument '\"{me}\" check' -WorkingDirectory '{wd}'; "
          "$t = @((New-ScheduledTaskTrigger -Daily -At 05:10), (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME)); "
          "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 30) "
          "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries; "
          "Register-ScheduledTask -TaskName '{task}' -Action $a -Trigger $t -Settings $s "
          "-Description 'Keep the Claude Code and Codex CLIs current (workbench/ccupdate.py)' -Force | Out-Null"
          ).format(exe=exe, me=Path(__file__).resolve(), wd=WB.parent, task=TASK)
    r = _run(["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps], timeout=60)
    return r.returncode, (r.stderr or r.stdout or "").strip()


def main():
    ap = argparse.ArgumentParser(description="keep the Claude Code and Codex CLIs current")
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=("status", "check", "update", "install-task"))
    ap.add_argument("--cli", default=None, choices=(*CLIS, "all"),
                    help="which CLI (default: all; `update` alone: claude)")
    ap.add_argument("--tag", default="latest", help="npm dist-tag to follow")
    ap.add_argument("--force", action="store_true",
                    help="ignore the cooldown and running cells")
    a = ap.parse_args()
    if a.cmd == "install-task":
        code, msg = install_task()
        print(f"{TASK}: " + ("registered (daily 05:10 and at logon)" if code == 0 else f"failed: {msg}"))
        return code
    pick = a.cli or ("claude" if a.cmd == "update" else "all")
    which = list(CLIS) if pick == "all" else [pick]
    if a.cmd == "status":
        for cli in which:
            s = stamp(cli)
            have = installed(cli)
            print(f"[{cli}]")
            print(f"installed  {have or '(not found)'}   at {pkg_dir(cli) or '?'}")
            try:
                print(f"published  {published(a.tag, cli=cli)}   (dist-tag {a.tag})")
            except Exception as e:                                 # noqa: BLE001
                print(f"published  unknown -- {e}")
            live = cells(cli)
            print(f"running    {len(live)}" + (f"  {live}" if live else ""))
            if s.get("last_check"):
                print("last check " + time.strftime("%Y-%m-%d %H:%M",
                                                    time.localtime(s["last_check"]))
                      + f"   next in {max(0, int(s.get('next_check', 0) - time.time())) // 60}m"
                      + f"   [{s.get('note', '')}]")
        return 0
    ok = True
    for cli in which:
        r = maybe_update(a.tag, force=a.force, cli=cli) if a.cmd == "check" else \
            update(a.tag, force=a.force, cli=cli)
        print(json.dumps(r, indent=1))
        ok = ok and bool(r.get("ok"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
