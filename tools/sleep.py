"""The owner's sleep state: the one source of "quiet hours" (25-10-2026).

His words: "my quiet hours arent 11-8 they are from when i say im going to bed to when i say im awake".
There is no clock window. Quiet hours start when he says he is going to bed and end when he says he is awake; an
agent flips the state in the same turn he says it, quoting him:

    python tools/sleep.py bed   [--gpu run|stop] --source "<his words>"
    python tools/sleep.py gpu   run|stop         --source "<his words>"   # change tonight's GPU choice
    python tools/sleep.py awake --source "<his words>"
    python tools/sleep.py state [--json]     {"asleep": true|false|null, "since", "source", "by", "gpu"}
    python tools/sleep.py log [-n 10]

Tonight's GPU choice ("gpu jobs can maybe continue while im asleep it will depend every night how i feel"):
`bed --gpu run|stop` records whether GPU jobs (the gpuq queue, the Clerk's local Qwen) go on while he sleeps; `awake` clears
it. Not said means stop (the server is in his room, memory quiet-hours-stop-gpu-workers). `gpu_stops()` / `gpu_runs()` give it to
the readers: gpuq quiet.py pauses the queue when he is asleep and the choice is stop; the Clerk works only on run.

Readers (push.in_quiet, letters, gpuq quiet.py, briefcheck, brief_schema) call `asleep()`; it is
stdlib only and loaded by path, so any of them can use it. True after `bed`; False after `awake` and when nothing was
ever flipped; None only when the state file exists and cannot be read (a reader treats None as awake for the queue
and the phone, so a broken file cannot block work, and the watcher check `sleep-state` pages on it).
There is no clock fallback: if he forgets to say "awake", the watcher check `sleep-state` notices him chatting and
the agent he talks to asks or clears it.

State: ~/.local/state/sleep/sleep.json (WB_SLEEP_HOME overrides; tests set it). Every flip is appended with its quote to
registry/sleep/log.jsonl (HOME/log.jsonl when WB_SLEEP_HOME is set).
"""
import argparse
import json
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def home():
    return Path(os.environ.get("WB_SLEEP_HOME") or Path.home() / ".local/state/sleep")


def _state_file():
    return home() / "sleep.json"


def log_file():
    return home() / "log.jsonl" if os.environ.get("WB_SLEEP_HOME") else ROOT / "registry" / "sleep" / "log.jsonl"


def load():
    """The state dict, {} when never flipped, None when the file exists and is unreadable."""
    f = _state_file()
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None


def asleep():
    st = load()
    if st is None:
        return None
    return bool(st.get("asleep"))


def since():
    """Epoch seconds of the last flip (0 when never flipped or unreadable)."""
    try:
        return float((load() or {}).get("since") or 0)
    except (TypeError, ValueError):
        return 0.0


def state():
    st = load()
    if st is None:
        return {"asleep": None, "since": 0, "source": "", "by": "", "error": "unreadable"}
    out = {"asleep": bool(st.get("asleep")), "since": st.get("since", 0), "source": st.get("source", ""),
           "by": st.get("by", "")}
    if out["asleep"]:
        out["gpu"] = st.get("gpu") or ""               # "" = not said, which counts as stop
    act = st.get("active")
    if isinstance(act, dict) and (act.get("first") or 0) >= (st.get("since") or 0):
        out["active"] = act                            # The owner wrote to a pane while the state said asleep
    return out


def gpu_choice():
    """Tonight's GPU choice, "run" or "stop" (unsaid = stop); None while he is awake or the state is unreadable."""
    st = load()
    if not st or not st.get("asleep"):
        return None
    return "run" if st.get("gpu") == "run" else "stop"


def gpu_runs():
    return gpu_choice() == "run"


def gpu_stops():
    """True while GPU work should stop: asleep and not told run. Awake and unreadable are False (never block work)."""
    return gpu_choice() == "stop"


def _by():
    return (os.environ.get("WORKBENCH_RUN_SID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
            or os.environ.get("CODEX_THREAD_ID") or os.environ.get("USER") or "")


def _atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = None
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _gpu_arg(gpu):
    if gpu in (None, ""):
        return ""
    if gpu not in ("run", "stop"):
        raise ValueError("--gpu must be run or stop")
    return gpu


def flip(asleep_now, source, by="", now=None, gpu=None):
    """Set the state on the owner's word. `source` is his quoted words and is required. Repeating the current state keeps
    `since` (the period began then) and is logged as a repeat. `gpu` (bed only) is tonight's GPU choice; awake clears it."""
    gpu = _gpu_arg(gpu)
    if gpu and not asleep_now:
        raise ValueError("--gpu belongs to bed; awake clears it")
    source = " ".join(str(source or "").split())
    if len(source) < 8:
        raise ValueError('--source must quote the owner\'s words, e.g. --source "going to bed"')
    t = time.time() if now is None else now
    cur = load() or {}
    repeat = bool(cur) and bool(cur.get("asleep")) == bool(asleep_now)
    new = {"asleep": bool(asleep_now), "since": cur.get("since", t) if repeat else t,
           "source": cur.get("source", source) if repeat else source,
           "by": cur.get("by", by or _by()) if repeat else (by or _by()), "updated": t}
    if repeat and cur.get("active"):
        new["active"] = cur["active"]
    if asleep_now:
        new["gpu"] = gpu or (cur.get("gpu", "") if repeat else "")
    _atomic(_state_file(), json.dumps(new))
    row = {"t": t, "asleep": bool(asleep_now), "source": source, "by": by or _by(), "repeat": repeat}
    if asleep_now:
        row["gpu"] = new["gpu"]
    _log(row)
    if not asleep_now and not os.environ.get("WB_SLEEP_HOME"):  # tests set WB_SLEEP_HOME and never touch the desk
        _lights_on()
    return new


def _lights_on():
    """Keyboard and mouse lights back on when he wakes (18-11); best effort, never blocks the flip."""
    try:
        import subprocess
        import sys
        subprocess.Popen([sys.executable, str(ROOT / "tools" / "lights" / "lights.py"), "on"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def _log(row):
    lf = log_file()
    lf.parent.mkdir(parents=True, exist_ok=True)
    with lf.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def set_gpu(choice, source, by="", now=None):
    """Change tonight's GPU choice on the owner's word (he decides each night how he feels). Only while he is asleep."""
    choice = _gpu_arg(choice)
    if not choice:
        raise ValueError("choice must be run or stop")
    source = " ".join(str(source or "").split())
    if len(source) < 8:
        raise ValueError('--source must quote the owner\'s words, e.g. --source "let the GPUs run tonight"')
    cur = load()
    if not cur or not cur.get("asleep"):
        raise ValueError("The owner is not asleep: the GPU choice belongs to the night (bed --gpu run|stop)")
    t = time.time() if now is None else now
    cur["gpu"] = choice
    cur["updated"] = t
    _atomic(_state_file(), json.dumps(cur))
    _log({"t": t, "asleep": True, "source": source, "by": by or _by(), "repeat": True, "gpu": choice, "kind": "gpu"})
    return cur


def note_active(key, now=None):
    """The owner wrote to a front pane (`key`) while the state says asleep: remember the first and last such time of this sleep
    period, for the pane's note and the watcher check `sleep-state`. Returns True when it was the first this period.
    Does nothing (False) while he is awake or the state is unreadable."""
    cur = load()
    if not cur or not cur.get("asleep"):
        return False
    t = time.time() if now is None else now
    act = cur.get("active") if isinstance(cur.get("active"), dict) else {}
    first = not act or act.get("first", 0) < (cur.get("since") or 0)
    cur["active"] = {"first": t if first else act.get("first", t), "last": t, "key": str(key)[:80]}
    _atomic(_state_file(), json.dumps(cur))
    return first


def log(n=10):
    if n <= 0:
        return []
    try:
        lines = log_file().read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for x in lines[-n:]:
        if not x.strip():
            continue
        try:
            row = json.loads(x)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _fmt(t):
    return time.strftime("%d-%m %H:%M", time.localtime(t)) if t else "never"


def main(argv=None):
    p = argparse.ArgumentParser(prog="sleep.py", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("bed", "awake"):
        s = sub.add_parser(name, help="The owner said he is going to bed" if name == "bed" else "The owner said he is awake")
        s.add_argument("--source", required=True, help="The owner's words, quoted, with the date")
        if name == "bed":
            s.add_argument("--gpu", choices=["run", "stop"], help="tonight: GPU jobs go on (run) or stop; unsaid = stop")
    s = sub.add_parser("gpu", help="change tonight's GPU choice (only while asleep)")
    s.add_argument("choice", choices=["run", "stop"])
    s.add_argument("--source", required=True, help="The owner's words, quoted, with the date")
    s = sub.add_parser("state")
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("log")
    s.add_argument("-n", type=int, default=10)
    a = p.parse_args(argv)
    if a.cmd in ("bed", "awake"):
        try:
            st = flip(a.cmd == "bed", a.source, gpu=getattr(a, "gpu", None))
        except ValueError as e:
            print(f"refused: {e}")
            return 2
        print(f"{'asleep' if st['asleep'] else 'awake'} since {_fmt(st['since'])} ({st['source']})"
              + (f"; GPU {st.get('gpu') or 'stop (not said)'}" if st["asleep"] else ""))
    elif a.cmd == "gpu":
        try:
            st = set_gpu(a.choice, a.source)
        except ValueError as e:
            print(f"refused: {e}")
            return 2
        print(f"GPU {st['gpu']} for tonight ({a.source})")
    elif a.cmd == "state":
        st = state()
        if a.json:
            print(json.dumps(st))
        else:
            word = {True: "asleep", False: "awake", None: "unknown (state file unreadable)"}[st["asleep"]]
            print(f"{word}" + (f" since {_fmt(st['since'])}: {st['source']}" if st["since"] else " (never flipped)")
                  + (f"; GPU {st['gpu'] or 'stop (not said)'}" if st.get("asleep") else ""))
    else:
        for r in log(a.n):
            print(f"{_fmt(r.get('t'))}  {'bed  ' if r.get('asleep') else 'awake'}  {'(repeat) ' if r.get('repeat') else ''}"
                  f"{'gpu ' + str(r['gpu']) + ' ' if r.get('gpu') else ''}"
                  f"{r.get('source', '')}  [{r.get('by', '')}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
