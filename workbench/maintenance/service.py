"""Single durable worker loop. No dependency on the Workbench server process."""
import json
import os
from pathlib import Path
import shutil
import time

from tools import selfreload
from .limits import BudgetReached, LimitReached, blocked, wait_until
from .runtime import digest, exclusive, git, manifest, snapshot, worker
from .release import changed, publish, reload_panes, request_json, rollback, validate, write_journal
from .verify import verify

# The worker restarted itself for a code change; the launcher starts it again at once.
RELOAD_EXIT = 75

# Opus builds by default: measured 2026-09-07, a Fable build moved the shared
# 5-hour meter 0 -> 67% in 30 minutes; Opus costs roughly a tenth per meter point.
DEFAULTS = dict(model='opus', effort='high', max_turns=60, max_cost=12,
                timeout=2400, max_attempts=3, daily_cost=100, poll_seconds=30,
                monitor_seconds=21600, live_url='http://127.0.0.1:8380',
                enabled=True, auto_release=True, models={'planner': 'opus', 'builder': 'opus', 'evaluator': 'opus'},
                auto_todos=True, boost_until=0, boost_daily_cost=500, boost_max_cost=20,
                boost_max_turns=75, boost_effort='high', stall_timeout=600,
                max_failures_in_a_row=2)

# Todos whose notes say the work needs the user's judgement, or are research
# rather than a change, never enter the queue. Measured 2026-09-07: the two
# costliest overnight tasks both carried "belongs in a session with the user".
EXCLUDED_PHRASES = ('dont fix', "don't fix", 'needs my attention', 'deferred',
                    'author the', 'course units', 'lesson', 'subscription', '100euro', 'subscribing',
                    'with the user', 'belongs in a session', 'take a look', 'take a peek', 'maybe?')

# Home's month view files monthly promises in the same ledger. They carry this
# tag and are never executable work; see workbench/panes/todo.py.
COMMITMENT_TAG = 'commitment'


def load_config(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _todo_tags(item):
    return item['tags'] if isinstance(item.get('tags'), list) else ()


def _todo_excluded(item):
    text = (str(item.get('title') or item.get('text') or '') + ' ' + str(item.get('body') or '')).lower()
    return COMMITMENT_TAG in _todo_tags(item) or any(w in text for w in EXCLUDED_PHRASES)


def todo_rows(path):
    """(rows, broken): every todo object with an id, and whether some line was not one. A torn or foreign line costs
    only itself (one stopped every tick and held every task); OSError goes to the caller."""
    rows, broken = [], False
    for line in Path(path).read_text(encoding='utf-8', errors='replace').splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if isinstance(row, dict) and isinstance(row.get('id'), str):
            rows.append(row)
        else:
            broken = True
    return rows, broken


class TodoWithdrawn(InterruptedError):
    """The source request no longer authorizes execution or publication."""


class Service:
    def __init__(self, repo, store, config=None):
        self.repo, self.store = Path(repo).resolve(), store
        self.config = DEFAULTS | (config or {})
        self.current_task = None
        self.reporter = None
        try:
            from dashboard.progress import report
            self.reporter = report
        except ImportError:
            pass

    def progress(self, task, done, detail, finished=False):
        self.store.setting('heartbeat', dict(at=time.time(), task=task['id'], detail=detail))
        if self.reporter:
            self.reporter('maintenance-' + task['id'], task['payload']['title'], done=done,
                          total=5, detail=detail, finished=finished,
                          purpose='Repair and independently verify Workbench without user debugging')
        if task['payload'].get('source_todo') and (done == 0 or finished):
            try:
                self.sync_todos()
            except Exception:
                pass

    def cancelled(self):
        self.store.setting('supervisor_heartbeat', time.time())
        if self.store.setting('paused'):
            raise InterruptedError('maintenance paused')
        if self.current_task:
            reason = self.todo_hold_reason(self.current_task)
            if reason:
                raise TodoWithdrawn(reason)

    def todo_hold_reason(self, task):
        source = task['payload'].get('source_todo')
        if not source:
            return ''
        try:
            items, broken = todo_rows(self.repo / 'registry/todo.jsonl')
        except OSError:
            return 'Held: source Todo ledger is unavailable or invalid'
        item = next((item for item in items if item['id'] == source), None)
        if item is None:        # a broken line may be this very todo: fail closed
            return 'Held: source Todo ledger is unavailable or invalid' if broken else 'Held: source Todo was deleted'
        if item.get('status') in ('done', 'dropped'):
            return 'Held: source Todo is ' + item['status']
        if _todo_excluded(item):
            return 'Held: source Todo is deferred, research, or requires user judgement'
        return ''

    def model_run(self, *args, **kwargs):
        # Reserve before launching. A crash/timeout must still consume budget,
        # otherwise failing workers can silently evade the daily ceiling.
        self.cancelled()
        heartbeat = kwargs.get('heartbeat')
        def checked_heartbeat():
            self.cancelled()
            if heartbeat:
                heartbeat()
        kwargs['heartbeat'] = checked_heartbeat
        if not self.budget():
            raise BudgetReached('Daily maintenance budget reached; checkpoint retained')
        role = kwargs.get('role', 'builder')
        quotas = self.quotas()
        waits = self.store.setting('model_waits') or {}
        preferred = self.config['models'].get(role, self.config['model'])
        if role == 'builder' and self.current_task and self.current_task['attempts'] > 1:
            preferred = 'opus'
        pool = [preferred] + [m for m in ('fable', 'opus') if m != preferred]
        model = next((m for m in pool if not blocked(quotas, m) and waits.get(m, 0) <= time.time()), None)
        if model is None:
            raise LimitReached('Waiting for available Fable/Opus capacity')
        config = dict(self.config, model=model)
        args = (*args[:3], config, *args[4:]) if len(args) >= 4 else args
        self.store.setting('worker', dict(task=self.current_task['id'] if self.current_task else None,
            role=role, model=model, effort=config['effort'], started=time.time(), state='running'))
        def activity(event):
            current = self.store.setting('worker') or {}
            self.store.setting('worker', current | event)
        kwargs['activity'] = activity
        key = 'usage-' + time.strftime('%Y-%m-%d')
        usage = self.store.setting(key) or dict(cost=0, runs=0)
        usage['cost'] += self.config['max_cost']
        usage['runs'] += 1
        self.store.setting(key, usage)
        try:
            result = worker(*args, **kwargs)
        except LimitReached as e:
            reset = max(time.time() + 60, e.reset_at or wait_until(quotas, model))
            waits[model] = reset
            self.store.setting('model_waits', waits)
            activity(dict(state='waiting_limits', next_at=reset, detail=str(e)))
            # Keep the full reservation if a partial call has no usable meter.
            # A reported zero for a refused call can be refunded accurately.
            if isinstance(e.cost, (int, float)):
                usage['cost'] += e.cost - self.config['max_cost']
            self.store.setting(key, usage)
            raise
        except Exception:
            activity(dict(state='failed', ended=time.time()))
            raise
        usage['cost'] += float(result.get('total_cost_usd') or self.config['max_cost']) - self.config['max_cost']
        self.store.setting(key, usage)
        activity(dict(state='finished', ended=time.time(), cost=result.get('total_cost_usd'),
                      usage=result.get('usage'), turns=result.get('num_turns')))
        return result

    def quotas(self):
        previous = self.store.setting('quotas')
        if isinstance(previous, dict) and time.time() - previous.get('checked', 0) < 60:
            return previous
        try:
            import sys
            wb = str(self.repo / 'workbench')
            if wb not in sys.path:
                sys.path.insert(0, wb)
            from panes._meter import fetch_limits     # imports no other pane
            result = fetch_limits()
            result = result if isinstance(result, dict) else {'error': 'invalid quotas'}
        except Exception as e:
            result = {'error': str(e)}
        result['checked'] = time.time()
        self.store.setting('quotas', result)
        return result

    def budget(self):
        key = 'usage-' + time.strftime('%Y-%m-%d')
        return float((self.store.setting(key) or {}).get('cost', 0)) + self.config['max_cost'] <= self.config['daily_cost']

    def strike(self):
        """Progress, not liveness: two tasks in a row without a release stop the service."""
        n = (self.store.setting('failures_in_a_row') or 0) + 1
        self.store.setting('failures_in_a_row', n)
        if n >= self.config['max_failures_in_a_row']:
            self.store.setting('paused', True)
            self.store.setting('last_error', dict(at=time.time(),
                error=f'{n} tasks in a row ended without a release; paused for review (resume clears the count)'))

    def process(self, task):
        self.current_task = task
        ident, spec = task['id'], task['payload']
        resumed = task['evidence'].get('resume')
        run = Path(task['evidence']['run']) if resumed else self.store.root / 'runs' / ident / str(task['attempts'])
        if not resumed and run.exists():
            run = run.with_name(run.name + '-' + str(int(time.time())))
        candidate = run / 'candidate'
        evidence = dict(task['evidence']) if resumed else dict(run=str(run), candidate=str(candidate))
        scope = list(spec['paths'])
        if 'workbench/test' not in scope:
            scope.append('workbench/test')  # probe_*.py only; the release gate itself stays protected
        try:
            self.cancelled()
            self.progress(task, 0, 'Preparing isolated source snapshot')
            source = evidence['source'] if resumed else snapshot(self.repo, candidate)
            baseline = evidence['baseline'] if resumed else manifest(candidate)
            evidence.update(source=source, baseline=baseline)
            evidence.setdefault('rounds', 0)
            self.store.update(ident, 'building', evidence=evidence)
            findings = task.get('detail', '') if evidence['rounds'] else ''
            if not evidence.get('builder_done'):
                evidence['rounds'] += 1
                rounds, limit = evidence['rounds'], self.config['max_attempts']
                repair = f"""This candidate already contains your previous round's edits (round {rounds} of {limit}).
The trusted checks or the independent evaluator rejected it with these findings:
{findings}
Repair the candidate in place. Do not revert to the original and start over unless
the findings say the approach itself is wrong.
""" if rounds > 1 else ''
                prompt = f"""You are the Workbench maintenance builder. The user explicitly authorized
autonomous Claude maintenance. Work ONLY in this isolated checkout. Do not delegate,
change settings, git metadata, instructions, maintenance/ or release policy.
You have file tools only. The supervisor executes checks after your turn.
Read workbench/VISION.md and workbench/DESIGN.md. Preserve existing conventions.
Task: {spec['title']}
Acceptance criteria: {json.dumps(spec['criteria'])}
Allowed files/directories: {json.dumps(scope)} (under workbench/test only probe_*.py may
change; update a probe when your change legitimately alters what it asserts, never to weaken it).
Context: {spec.get('context', '')}
{repair}Make the smallest complete fix. Leave edits uncommitted. Explain what changed and
which criteria require additional evidence. Never claim tests you did not run.
"""
                self.model_run(candidate, run / f'builder-{rounds}', prompt, self.config,
                                heartbeat=lambda: (self.cancelled(), self.progress(task, 1, f'Claude building candidate (round {rounds})')))
                evidence['builder_done'] = True
                evidence.pop('plan', None)
                self.store.update(ident, 'building', f'Round {rounds} built; checking', evidence)
            rounds = evidence['rounds']
            paths = changed(candidate)
            if paths:
                validate(candidate, baseline, paths, scope)
            evidence['paths'] = paths
            copied = candidate / '.maintenance-evidence'
            copied.mkdir(exist_ok=True)
            diff = git(candidate, 'diff', '--no-ext-diff', 'HEAD', '--', *paths) if paths else b''
            for rel in paths:  # new files are invisible to diff HEAD; append them whole
                if rel not in baseline:
                    diff += f'\n=== new file: {rel} ===\n'.encode() + (candidate / rel).read_bytes()[:200000]
            (copied / 'candidate.diff').write_bytes(diff)
            (run / f'round-{rounds}.diff').write_bytes(diff)
            # Acceptance journeys are written AFTER the build, from the diff. Written
            # before it (until 2026-09-07) they could only describe the old UI, so any
            # change failed by construction; the fixed shell checks stay the regression gate.
            plan = spec.get('journeys') or evidence.get('plan')
            if plan is None and paths and not spec.get('shell_only'):
                from .journeys import SCHEMA, validate_plan
                self.progress(task, 2, 'Claude writing acceptance checks for the change')
                planned = self.model_run(candidate, run / f'planner-{rounds}',
                    'Design declarative browser acceptance journeys for a change that was just made to Workbench.\n'
                    'Task: ' + json.dumps(spec) + '\n'
                    'The change is in .maintenance-evidence/candidate.diff; read it and the changed source: ' + json.dumps(paths) + '\n'
                    'Journeys must FAIL on the original Workbench and PASS only if the requested change works: '
                    'assert the new behaviour, and assert that whatever the task asked to remove is gone (hidden, or a count). '
                    'Do not assert incidental details of the current markup, such as exact counts of unrelated controls '
                    'or prose the task did not ask for; those turn the plan into a regression test of the old UI. '
                    'Use actual CSS selectors from the candidate source; do not invent selectors. '
                    'End each journey in the state that visibly demonstrates the criterion, because a screenshot is taken at the end. '
                    'The runner starts on the app home page in a fresh browser. '
                    'Allowed actions: click/fill/visible/hidden/text/count/reload/goto. '
                    'selector and value are strings (empty where unused). goto values are local paths or hashes. '
                    'The harness isolates native provider execution: do not claim real chat or OS-device coverage. '
                    'Return journeys in the requested schema.',
                    self.config, role='planner', schema=SCHEMA, heartbeat=self.cancelled)
                plan = validate_plan(planned.get('structured_output') or {})
                (run / f'acceptance-plan-{rounds}.json').write_text(json.dumps(plan, indent=2), encoding='utf-8')
                evidence['plan'] = plan
            self.store.update(ident, 'verifying', evidence=evidence)
            self.progress(task, 2, 'Running isolated browser journeys')
            checks = run / f'checks-{rounds}'
            verdict = verify(candidate, checks, paths, plan=plan)
            if not verdict['passed']:
                raise RuntimeError('Browser checks failed: ' + json.dumps([r for r in verdict['checks'] if not r['passed']]))
            if not self.budget():
                raise BudgetReached('Daily budget reached before evaluation; checkpoint retained')
            self.progress(task, 3, 'Claude independently evaluating diff and screenshots')
            # Read-only evaluator sees the same candidate and evidence, but not
            # the builder conversation or its claims about success.
            shutil.copytree(checks, copied, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns('home', '*.zip', 'server.log'))
            before_review = {p: (candidate / p).read_bytes() for p in paths}
            prompt = f"""Independently evaluate this Workbench candidate using Read/Glob/Grep.
Task: {spec['title']}
Acceptance criteria: {json.dumps(spec['criteria'])}
Changed files: {json.dumps(paths)}
Read .maintenance-evidence/candidate.diff, the changed source and .maintenance-evidence/verdict.json, and OPEN every PNG
under .maintenance-evidence using Read. The screenshots must actually demonstrate
relevant visual criteria. These shell checks do NOT certify real chat, attachments,
keyboard behavior or provider lifecycle. If an acceptance criterion lacks evidence,
return NEEDS_WORK. Do not assume plausible code works. If an existing probe under
workbench/test asserts the old behaviour and was not updated, say so as a finding.
Return structured verdict PASS or NEEDS_WORK with specific findings. Never edit files or change criteria.
"""
            review = self.model_run(candidate, run / f'evaluator-{rounds}', prompt, self.config, role='evaluator',
                            heartbeat=lambda: (self.cancelled(), self.progress(task, 3, 'Claude reviewing browser evidence')))
            verdict = review.get('structured_output')
            verdict = verdict if isinstance(verdict, dict) else {}
            if verdict.get('verdict') != 'PASS':
                raise RuntimeError('Independent evaluation: ' + json.dumps(verdict or review.get('result'))[:3500])
            if any((candidate / p).read_bytes() != content for p, content in before_review.items()):
                raise RuntimeError('candidate changed after verification')
            evidence['verified_hashes'] = {p: __import__('hashlib').sha256(v).hexdigest() for p, v in before_review.items()}
            if not paths:
                if git(self.repo, 'diff', '--name-only', source, 'HEAD', '--', 'workbench', 'tools', 'dashboard').strip():
                    raise RuntimeError('Source advanced while evaluating existing behavior; rebuild')
                self.store.update(ident, 'already_satisfied', 'Existing behavior independently verified against the request', evidence)
                self.store.setting('failures_in_a_row', 0)
                self.progress(task, 5, 'Already satisfied; no unnecessary code change', finished=True)
                return
            self.store.update(ident, 'verified', 'Tests and independent evaluator passed', evidence)
            self.progress(task, 4, 'Candidate verified; checking release conditions')
            self.release(self.store.get(ident))
        except Exception as e:
            if isinstance(e, TodoWithdrawn):
                evidence['resume'] = bool(evidence.get('source'))
                status = 'held'
            elif isinstance(e, BudgetReached):
                evidence['resume'] = True
                status = 'waiting_budget'
            elif isinstance(e, LimitReached):
                evidence['resume'] = True
                evidence['next_at'] = min((self.store.setting('model_waits') or {}).values(), default=time.time() + 60)
                status = 'waiting_limits'
            elif isinstance(e, (TimeoutError, InterruptedError)):
                evidence['resume'] = True
                evidence['hiccups'] = evidence.get('hiccups', 0) + 1
                evidence['next_at'] = time.time() + min(900, 30 * 2 ** min(evidence['hiccups'], 5))
                status = 'waiting_retry' if evidence['hiccups'] <= 6 else 'needs_attention'
            else:
                # A rejected candidate is repaired in place with the findings, never
                # rebuilt from a fresh snapshot (that repeated a 25-minute refactor
                # three times on 2026-09-07).
                repairable = (evidence.get('rounds', 0) < self.config['max_attempts']
                              and evidence.get('source') and Path(evidence.get('candidate', '')).is_dir())
                evidence['resume'] = bool(repairable)
                evidence['builder_done'] = False
                status = 'queued' if repairable else 'needs_attention'
            if status == 'needs_attention':
                self.strike()
            self.store.update(ident, status, str(e), evidence)
            self.progress(task, 5, f'{status}: {e}', finished=True)

    def release(self, task):
        e = task['evidence']
        if self.store.setting('paused'):
            return
        reason = self.todo_hold_reason(task)
        if reason:
            self.store.update(task['id'], 'held', reason, e)
            return
        if not self.config['auto_release']:
            return
        if any(digest(Path(e['candidate']) / p) != value for p, value in e['verified_hashes'].items()):
            self.store.update(task['id'], 'needs_attention', 'Candidate changed since verification')
            return
        status, detail = publish(self.repo, e['candidate'], e['baseline'], e['paths'],
                                 Path(e['run']) / 'release', self.config['live_url'], source=e['source'])
        if status == 'stale':
            task['evidence']['resume'] = False
            status = 'queued' if task['attempts'] < self.config['max_attempts'] else 'needs_attention'
        if status == 'released':
            self.store.setting('failures_in_a_row', 0)
        if status != task['status'] or detail != task['detail']:
            self.store.update(task['id'], status, detail, task['evidence'])
            self.progress(task, 5, status + ': ' + detail, finished=True)

    def import_todos(self):
        # Reconcile previously imported requests even when the ledger disappeared.
        # Preserve candidates/evidence; a deleted request must never drain quota.
        for task in self.store.tasks():
            if task['status'] in ('held', 'released', 'already_satisfied'):
                continue
            reason = self.todo_hold_reason(task)
            if reason:
                self.store.update(task['id'], 'held', reason, task['evidence'])
        # Only explicitly tagged Workbench requests. Research/study and the
        # pre-existing untriaged backlog are not blanket autonomous work.
        path = self.repo / 'registry/todo.jsonl'
        if not path.exists():
            return
        try:
            rows = todo_rows(path)[0]
        except OSError:
            return
        for t in rows:
            title = str(t.get('title') or t.get('text') or '')
            if _todo_excluded(t) or t.get('status') not in ('inbox', 'next'):
                continue
            tags = _todo_tags(t)
            if (not self.config.get('auto_todos') or not t.get('wanted')) and 'maintain' not in tags:
                continue
            if t.get('project') not in (None, '', 'workspace', 'workbench') or not title:
                continue
            text = (title + ' ' + str(t.get('body') or '')).lower()
            priority = 40 if t.get('status') == 'next' or any(w in text for w in ('unclosable', 'urgent', 'crash')) else 50
            if 'low priority' in text:
                priority = 90
            elif 'mobile' in text or 'phone' in text:
                priority = max(priority, 60)
            self.store.enqueue(title, [title], ['workbench/static', 'workbench/panes'], dedup='todo-' + t['id'],
                               context=str(t.get('body') or ''), source_todo=t['id'], priority=priority)

    def sync_todos(self):
        """Use the existing version-checked API; never overwrite the todo file."""
        import urllib.request
        path = self.repo / 'registry/todo.jsonl'
        if not self.config['live_url'] or not path.exists():
            return
        try:
            items = {r['id']: r for r in todo_rows(path)[0]}
        except OSError:
            return
        for task in self.store.tasks():
            item = items.get(task['payload'].get('source_todo'))
            if not item or item.get('status') in ('done', 'dropped'):
                continue
            status = 'done' if task['status'] in ('released', 'already_satisfied') else 'doing' if task['status'] in ('building', 'verifying') else None
            if status == 'done' and item.get('stage') == 'landed':
                continue  # the status route lands a release (only the owner closes a todo); this keeps it from logging one every tick
            if status and status != item.get('status'):
                body = dict(id=item['id'], v=item.get('version'), status=status,
                            note='Maintenance ' + task['id'] + ': ' + task['detail'][:500])
                request = urllib.request.Request(self.config['live_url'] + '/api/todo/status?project=workspace',
                    data=json.dumps(body).encode(), headers={'Content-Type': 'application/json', 'X-Workbench': '1'})
                try:
                    with urllib.request.urlopen(request, timeout=5) as response:
                        json.loads(response.read())  # a version conflict is retried next tick
                except Exception:
                    pass

    def monitor(self):
        """Synthetic checks detect broken journeys even when no user opens the app."""
        last = self.store.setting('last_monitor') or 0
        if time.time() - last < self.config['monitor_seconds']:
            return
        self.store.setting('last_monitor', time.time())
        run = self.store.root / 'monitor' / str(int(time.time()))
        task = dict(id='monitor', payload=dict(title='Workbench preventive checks'))
        self.progress(task, 0, 'Checking the committed application in isolation')
        source = snapshot(self.repo, run / 'candidate')
        result = verify(run / 'candidate', run / 'checks')
        self.store.setting('monitor_result', dict(at=time.time(), source=source,
                                                passed=result['passed'], evidence=str(run / 'checks')))
        failed = [r for r in result['checks'] if not r['passed']]
        if failed:
            self.store.enqueue('Repair failing desktop/mobile shell journeys',
                ['All trusted shell journeys pass, including visible add-pane and mobile switch controls'],
                ['workbench/static/app.js', 'workbench/static/app.css'], shell_only=True,
                dedup='monitor-' + source, context=json.dumps(failed))
        self.progress(task, 5, 'Healthy' if result['passed'] else 'Failure captured and repair queued', finished=True)

    def tick(self):
        self.store.setting('supervisor_heartbeat', time.time())
        path = self.store.root / 'config.json'
        if path.exists():
            self.config = DEFAULTS | load_config(path)
        if self.config.get('boost_until', 0) > time.time():
            self.config.update(daily_cost=self.config['boost_daily_cost'], max_cost=self.config['boost_max_cost'],
                               max_turns=self.config['boost_max_turns'], effort=self.config['boost_effort'])
        self.store.setting('heartbeat', dict(at=time.time(), detail='Checking maintenance queue'))
        if self.store.setting('paused') or not self.config['enabled']:
            return
        self.import_todos()
        self.sync_todos()
        quotas = self.quotas()
        waits = self.store.setting('model_waits') or {}
        for task in self.store.tasks():
            if task['status'] == 'waiting_limits':
                if any(not blocked(quotas, m) and waits.get(m, 0) <= time.time() for m in ('fable', 'opus')):
                    self.store.update(task['id'], 'queued', 'Capacity available; continuing saved checkpoint')
            elif task['status'] == 'waiting_retry' and task['evidence'].get('next_at', 0) <= time.time():
                self.store.update(task['id'], 'queued', 'Retrying saved checkpoint after interruption')
            elif task['status'] == 'waiting_budget' and self.budget():
                self.store.update(task['id'], 'queued', 'Budget available; continuing saved checkpoint')
        # A successful HTTP response is only liveness, not workflow correctness.
        # Record it separately from synthetic journey evidence.
        if self.config['live_url']:
            try:
                boot = request_json(self.config['live_url'] + '/api/boot')
                self.store.setting('live_health', dict(at=time.time(), reachable=True,
                    broken=[p.get('id') for p in boot.get('panes', []) if p.get('broken')]))
            except Exception as e:
                self.store.setting('live_health', dict(at=time.time(), reachable=False, error=str(e)))
        for task in self.store.tasks():
            if task['status'] in ('verified', 'awaiting_clean_tree', 'awaiting_idle'):
                try:
                    self.release(task)
                except Exception as e:
                    self.store.update(task['id'], 'needs_attention', 'Release failed: ' + str(e))
        if self.budget():
            task = self.store.claim()
            if task:
                self.process(task)
                return
        self.monitor()

    def run(self, once=False):
        """The worker loop. A checked change to the code this process loaded
        restarts it between jobs, never during one (tools/selfreload.py).
        Under the launcher (launch.py, written by `start`) it returns
        RELOAD_EXIT and the launcher starts the new code; started any other
        way, it starts its own replacement on the same command line and
        leaves once that one holds the lock."""
        reloader = None if once else selfreload.Watcher('maintenance', 'maintenance worker')
        while True:
            rep = self._run(once, reloader)
            if not isinstance(rep, selfreload.Replacement):
                return rep
            if rep.wait('up'):
                rep.close()
                return None
            reloader.failed(rep)            # it died first: carry on with the old code

    def _run(self, once, reloader):
        old = selfreload.predecessor()
        if old:
            old.say('ready')                # loaded: the worker it replaces lets go of the lock
        with exclusive(self.store.root / 'service.lock', wait=selfreload.UP_TIMEOUT if old else 0):
            if old:
                old.say('up')
            for journal in (self.store.root / 'runs').glob('*/*/release/journal.json'):
                try:
                    data = json.loads(journal.read_text(encoding='utf-8'))
                    prepared = data.get('state') == 'prepared'
                except (OSError, ValueError, AttributeError) as e:    # torn: what it published is unknown, so pause
                    self.store.setting('paused', True)
                    self.store.setting('last_error', dict(at=time.time(), error=f'Release recovery: {journal}: {e}'))
                    continue
                if not prepared:
                    continue
                # Recover partial publication before dispatching new work.
                try:
                    head = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
                    if head == data.get('before_head'):
                        rollback(self.repo, journal)
                        if data.get('kind') == 'panes' and self.config['live_url']:
                            reload_panes(self.config['live_url'])
                        git(self.repo, 'add', '--', *data['files'])
                        task_id = journal.parents[2].name
                        task = self.store.get(task_id)
                        self.store.update(task_id, 'queued' if task['attempts'] < self.config['max_attempts']
                                          else 'needs_attention', 'Interrupted release rolled back; rebuilding safely')
                    elif all(digest(self.repo / p) == v['candidate'] for p, v in data['files'].items()):
                        data['state'] = 'released'
                        data['commit'] = head
                        write_journal(journal, data)
                        self.store.update(journal.parents[2].name, 'released', 'Recovered committed release: ' + head)
                    else:
                        raise RuntimeError('Concurrent edits prevent automatic release recovery')
                except Exception as e:
                    self.store.setting('paused', True)
                    self.store.setting('last_error', dict(at=time.time(), error='Release recovery: ' + str(e)))
            # Interrupted workers are never treated as successfully verified.
            for task in self.store.tasks():
                if task['status'] in ('building', 'verifying'):
                    evidence = task['evidence']
                    if evidence.get('source') and Path(evidence.get('candidate', '')).is_dir():
                        evidence['resume'] = True
                    self.store.update(task['id'], 'queued' if task['attempts'] <= self.config['max_attempts']
                                      else 'needs_attention', 'Service interrupted; continuing saved checkpoint', evidence)
            if reloader and not reloader.state:
                reloader.start()
            while True:
                if reloader:
                    reloader.hold = 'waits for the current job to finish'
                try:
                    self.tick()
                except Exception as e:
                    self.store.setting('last_error', dict(at=time.time(), error=str(e)))
                if once:
                    break
                reloader.hold = ''
                if self.store.setting('restart_requested'):
                    self.store.setting('restart_requested', False)
                    return
                # Between jobs: sleep until the next tick, or until a change to
                # the code this process loaded has passed its check.
                if reloader.ready.wait(self.config['poll_seconds']) and reloader.still_good():
                    if os.name != 'nt' or selfreload.parent_runs(self.store.root / 'launch.py'):   # POSIX: the service manager restarts it
                        reloader.handing()
                        return RELOAD_EXIT
                    rep = reloader.spawn()
                    if rep and rep.wait('ready'):
                        return rep          # leaving `with` lets go of the lock
                    reloader.failed(rep)
