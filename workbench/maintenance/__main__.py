"""python -m workbench.maintenance --help"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from .runtime import NO_WINDOW
from .. import noconsole
noconsole.install()
from .service import DEFAULTS, RELOAD_EXIT, Service, load_config
from .store import Store

REPO = Path(__file__).resolve().parents[2]
# App-packaged shells can redirect LOCALAPPDATA per provider. A profile-level
# directory is shared by the native logon launcher, Claude and Codex.
STATE = Path.home() / '.workbench-maintenance'


def main():
    ap = argparse.ArgumentParser(description='Independent Claude maintenance service')
    ap.add_argument('--state', type=Path, default=STATE)
    ap.add_argument('--repo', type=Path, default=REPO)
    sub = ap.add_subparsers(dest='cmd', required=True)
    for cmd in ('status', 'pause', 'resume', 'start'):
        sub.add_parser(cmd)
    sub.add_parser('install', help='Start hidden at Windows logon; does not restart Workbench')
    sub.add_parser('run').add_argument('--once', action='store_true')
    enqueue = sub.add_parser('enqueue')
    enqueue.add_argument('title')
    enqueue.add_argument('--criterion', action='append', required=True)
    enqueue.add_argument('--path', action='append', required=True)
    for cmd, msg in (('retry', 'Queue again, keeping the saved checkpoint and findings'),
                     ('reset', 'Queue again from scratch (attempts and findings cleared)'),
                     ('hold', 'Take a task out of the queue until retry/reset')):
        sub.add_parser(cmd, help=msg).add_argument('id')
    sub.add_parser('order', help='Work these tasks first, in this order (ids or unique id prefixes)').add_argument('ids', nargs='+')
    sub.add_parser('queue', help='Show the queue in the order it will be worked')
    sub.add_parser('check').add_argument('--out', type=Path)
    a = ap.parse_args()
    store = Store(a.state)
    config_path = store.root / 'config.json'
    if not config_path.exists():
        config_path.write_text(json.dumps(DEFAULTS, indent=2), encoding='utf-8')
    config = load_config(config_path)
    if a.cmd == 'status':
        print(json.dumps(dict(state=str(store.root), paused=store.setting('paused') or False,
                              failures_in_a_row=store.setting('failures_in_a_row') or 0,
                              heartbeat=store.setting('heartbeat'), last_error=store.setting('last_error'),
                              monitor=store.setting('monitor_result'),
                              live_health=store.setting('live_health'),
                              tasks=[{k: t[k] for k in ('id', 'status', 'attempts', 'detail', 'payload')}
                                     for t in store.tasks()]), indent=2))
    elif a.cmd in ('pause', 'resume'):
        store.setting('paused', a.cmd == 'pause')
        if a.cmd == 'resume':
            store.setting('failures_in_a_row', 0)
    elif a.cmd == 'reset':
        store.reset(a.id)
    elif a.cmd == 'hold':
        store.update(a.id, 'held', 'Held by request', store.get(a.id)['evidence'])
    elif a.cmd == 'order':
        known = [t['id'] for t in store.tasks()]
        ids = []
        for prefix in a.ids:
            matches = [i for i in known if i.startswith(prefix)]
            if len(matches) != 1:
                raise SystemExit(f'{prefix}: {"ambiguous" if matches else "unknown"} task id')
            ids.append(matches[0])
        store.order(ids)
        a.cmd = 'queue'
    if a.cmd == 'queue':
        queued = sorted((t for t in store.tasks() if t['status'] == 'queued'),
                        key=lambda t: (t['payload'].get('priority', 50), t['created']))
        for n, t in enumerate(queued, 1):
            print(f"{n:2d}. {t['id']}  {t['payload']['title'][:90]}")
        for t in store.tasks():
            if t['status'] != 'queued':
                print(f"    {t['id']}  [{t['status']}] {t['payload']['title'][:80]}")
    elif a.cmd == 'enqueue':
        print(store.enqueue(a.title, a.criterion, a.path))
    elif a.cmd == 'retry':
        store.update(a.id, 'queued', 'Explicit retry requested')
    elif a.cmd == 'run':
        code = Service(a.repo, store, config).run(a.once)
        if code:
            raise SystemExit(code)          # RELOAD_EXIT: the launcher starts the new code
    elif a.cmd in ('start', 'install'):
        launcher = store.root / 'launch.py'
        launcher.write_text('''import contextlib,os,sys,time,subprocess,json,sqlite3
from pathlib import Path
''' + f'repo = {str(a.repo)!r}\nstate = Path({str(store.root)!r})\n' + '''
sys.path.insert(0, str(Path(repo) / 'workbench'))
with contextlib.suppress(Exception):
    import noconsole; noconsole.install()
lock = (state / 'launcher.lock').open('a+b')
lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
try:
    if os.name == 'nt':
        import msvcrt; msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl; fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(0)
delay = 5
while True:
    started = time.monotonic()
    with (state / 'worker-service.log').open('ab') as log:
        child = subprocess.Popen([sys.executable, '-m', 'workbench.maintenance', '--repo', repo,
                        '--state', str(state), 'run'], cwd=repo, stdin=subprocess.DEVNULL,
                       stdout=log, stderr=log, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                       start_new_session=(os.name != 'nt'))
        while child.poll() is None:
            try:
                child.wait(timeout=10)
                break
            except subprocess.TimeoutExpired:
                pass
            with contextlib.suppress(Exception):
                with contextlib.closing(sqlite3.connect(state / 'queue.sqlite3', timeout=2)) as db:
                    row = db.execute("SELECT value FROM settings WHERE key='supervisor_heartbeat'").fetchone()
                stamp = json.loads(row[0]) if row else 0
                if isinstance(stamp, (int, float)) and time.monotonic() - started > 1800 and time.time() - stamp > 1200:
                    if os.name == 'nt':
                        subprocess.run(['taskkill', '/PID', str(child.pid), '/T', '/F'],
                                       stdout=log, stderr=log, creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    else:
                        os.killpg(child.pid, 9)         # the worker leads its own session: kill its whole tree
                    child.wait(timeout=15)
    if child.returncode == ''' + str(RELOAD_EXIT) + ''':
        continue    # it restarted itself for a code change (tools/selfreload.py): new code now
    delay = 5 if time.monotonic() - started > 60 else min(delay * 2, 300)
    time.sleep(delay)
''', encoding='utf-8')
        pythonw = Path(sys.executable).with_name('pythonw.exe')
        exe = str(pythonw if pythonw.exists() else Path(sys.executable))
        if a.cmd == 'install':
            if os.name != 'nt':
                # POSIX: the launcher is written; the service manager (systemd `fleet-maintenance`) runs `python launch.py`
                print(json.dumps(dict(launcher=str(launcher), run=f'{sys.executable} {launcher}')))
                return
            startup = Path(os.environ['APPDATA']) / 'Microsoft/Windows/Start Menu/Programs/Startup'
            startup.mkdir(parents=True, exist_ok=True)
            # WScript starts pythonw invisibly; no console flashes at logon.
            cmd = subprocess.list2cmdline([exe, str(launcher)]).replace('"', '""')
            (startup / 'WorkbenchMaintenance.vbs').write_text(
                'CreateObject("WScript.Shell").Run "' + cmd + '", 0, False\n', encoding='utf-8')
        with (store.root / 'service.log').open('ab') as log:
            proc = subprocess.Popen([exe, str(launcher)], cwd=a.repo,
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    creationflags=NO_WINDOW | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0))
        print(json.dumps(dict(pid=proc.pid, log=str(store.root / 'service.log'))))
    elif a.cmd == 'check':
        from .runtime import snapshot
        from .verify import verify
        import time
        out = (a.out or store.root / 'manual-check' / str(int(time.time()))).resolve()
        snapshot(a.repo, out / 'candidate')
        result = verify(out / 'candidate', out / 'evidence')
        print(json.dumps(result, indent=2))
        raise SystemExit(0 if result['passed'] else 1)


if __name__ == '__main__':
    main()
