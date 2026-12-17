"""Background acceptance run: real Claude repair of a seeded historical UI bug.

Everything, including the release target, is disposable and outside the live repo.
"""
import json
import os
from pathlib import Path
import sys
import time

from .runtime import git, snapshot
from .service import Service
from .store import Store
from .verify import verify


def main():
    from dashboard.progress import report
    repo = Path(__file__).resolve().parents[2]
    root = Path(os.environ['LOCALAPPDATA']) / 'WorkbenchMaintenance' / 'acceptance' / str(int(time.time()))
    root.mkdir(parents=True)
    run_id = 'maintenance-acceptance'
    def progress(n, text, finished=False):
        report(run_id, 'Autonomous maintenance acceptance', n, 5, text, finished,
               purpose='Prove Claude can detect, repair, verify and release a historical mobile regression in isolation')
    progress(0, 'Creating disposable Workbench release target')
    live = root / 'disposable-live'
    snapshot(repo, live)
    progress(1, 'Checking healthy baseline')
    healthy = verify(live, root / 'healthy')
    if not healthy['passed']:
        progress(5, 'Baseline failed; see ' + str(root / 'healthy/verdict.json'), True)
        raise SystemExit(1)
    # Same failure class as the historical phone incident: + exists in code,
    # but a user cannot tap it. This must fail a real-action journey.
    css = live / 'workbench/static/app.css'
    with css.open('a', encoding='utf-8') as f:
        f.write('\n/* Seeded acceptance regression. */\n@media(max-width:600px){#addBtn{display:none!important}}\n')
    git(live, 'add', 'workbench/static/app.css')
    git(live, '-c', 'user.name=Acceptance', '-c', 'user.email=acceptance@localhost',
        'commit', '-qm', 'Seed historical hidden mobile add button')
    progress(2, 'Checking that the historical regression is detected')
    broken = verify(live, root / 'broken')
    if broken['passed']:
        raise RuntimeError('Verifier falsely accepted seeded regression')
    store = Store(root / 'state')
    ident = store.enqueue('Restore the visible add-pane button on mobile',
        ['At 390px, the add-pane button is visible and a user can click it to open a second pane',
         'Desktop add-pane and mobile previous-pane controls still work; no horizontal page overflow'],
        ['workbench/static/app.css'], shell_only='--planner' not in sys.argv, context=json.dumps(broken['checks']))
    service = Service(live, store, dict(live_url='', max_attempts=2, max_turns=20,
                                       monitor_seconds=10**12, daily_cost=30))
    progress(3, 'Claude builder and independent evaluator running in isolation')
    for _ in range(2):
        service.run(once=True)
        if store.get(ident)['status'] != 'queued':
            break
    task = store.get(ident)
    (root / 'result.json').write_text(json.dumps(task, indent=2), encoding='utf-8')
    if task['status'] != 'released':
        progress(5, task['status'] + ': ' + task['detail'], True)
        print(root, flush=True)
        raise SystemExit(1)
    progress(4, 'Rechecking the released disposable application')
    final = verify(live, root / 'released')
    progress(5, ('PASS: Claude repaired and released the seeded regression' if final['passed'] else
                 'FAIL: post-release journey check') + '; evidence: ' + str(root), True)
    print(root, flush=True)
    raise SystemExit(0 if final['passed'] else 1)


if __name__ == '__main__':
    main()
