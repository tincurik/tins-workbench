"""Fail-closed release gate, journaled files and rollback without touching data."""
import ast
import hashlib
import json
import os
from pathlib import Path
import time
import urllib.request

from .. import atomic
from .runtime import digest, exclusive, git


def allowed(path, prefixes):
    p = Path(path)
    return (not p.is_absolute() and '..' not in p.parts and
            any(path == prefix or path.startswith(prefix.rstrip('/') + '/') for prefix in prefixes))


def changed(root):
    tracked = git(root, 'diff', '--name-only', 'HEAD', '-z').decode().split('\0')
    added = git(root, 'ls-files', '--others', '--exclude-standard', '-z').decode().split('\0')
    return sorted(set(p for p in tracked + added if p and not p.startswith('.maintenance-evidence/')))


def validate(root, baseline, paths, scope):
    if not paths:
        raise ValueError('worker produced no code changes')
    if len(paths) > 20:
        raise ValueError('change exceeds 20-file release limit')
    for rel in paths:
        p = Path(root) / rel
        if not allowed(rel, scope) or not rel.startswith('workbench/'):
            raise ValueError('outside task scope: ' + rel)
        if rel.startswith('workbench/maintenance/') or (
                rel.startswith('workbench/test/') and not (Path(rel).name.startswith('probe_') and rel.endswith('.py'))):
            raise ValueError('workers cannot change their own verifier or release policy')
        if not p.resolve().is_relative_to(Path(root).resolve()) or p.is_symlink():
            raise ValueError('unsafe candidate path: ' + rel)
        if not p.is_file():
            raise ValueError('automatic file deletion is not supported: ' + rel)
        if p.stat().st_size > 500000:
            raise ValueError('candidate file too large: ' + rel)


def inert(path):
    # Served assets and test probes: nothing to reload, nothing running to protect.
    return (path.startswith('workbench/static/') and Path(path).suffix in ('.js', '.css')) or \
           (path.startswith('workbench/test/probe_') and path.endswith('.py'))


def can_hot_release(paths):
    # Stateful Python code requires a separate, session-aware release strategy.
    # Never pretend that reloading agent.py/server.py activated a candidate.
    return all(inert(p) for p in paths)


def release_kind(repo, candidate, paths):
    if can_hot_release(paths):
        return 'static'
    for rel in paths:
        if inert(rel):
            continue
        if not rel.startswith('workbench/panes/') or Path(rel).suffix != '.py':
            return None
        # These own provider processes, shared state or lifecycle helpers.
        if Path(rel).stem.startswith(('agent', 'openai', 'transcripts', 'todo', 'rehearse', 'board', 'proof')):
            return None
        for root in (Path(repo), Path(candidate)):
            path = root / rel
            if not path.exists():
                continue
            try:
                tree = ast.parse(path.read_text(encoding='utf-8-sig'))
            except (OSError, SyntaxError, UnicodeDecodeError):
                return None
            names = {}
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            names[target.id] = node.value
            if 'ROUTES' not in names or 'PANE' not in names:
                return None
            flag = names.get('RELOAD_SAFE')
            if flag is not None and not (isinstance(flag, ast.Constant) and flag.value is True):
                return None
    return 'panes'


def reload_panes(url):
    request = urllib.request.Request(url + '/api/reload', data=b'{}', method='POST',
        headers={'Content-Type': 'application/json', 'X-Workbench': '1'})
    with urllib.request.urlopen(request, timeout=30) as response:
        result = json.loads(response.read())
    if not result.get('ok'):
        raise RuntimeError('pane reload rejected: ' + str(result))
    return result


def invalidate_bytecode(repo, paths):
    """Same-size edits within one second can otherwise reuse stale .pyc files."""
    repo = Path(repo).resolve()
    for rel in paths:
        path = repo / rel
        if path.suffix != '.py':
            continue
        cache = path.parent / '__pycache__'
        if not cache.resolve().is_relative_to(repo):
            raise RuntimeError('unsafe bytecode directory')
        for compiled in cache.glob(path.stem + '.*.pyc'):
            if not compiled.resolve().is_relative_to(repo):
                raise RuntimeError('unsafe bytecode file')
            compiled.unlink(missing_ok=True)


def request_json(url):
    with urllib.request.urlopen(url, timeout=8) as response:
        return json.loads(response.read())


def atomic_copy(source, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + '.maintenance-tmp')
    try:
        temp.write_bytes(Path(source).read_bytes())
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def write_journal(path, data):
    """Replaced whole, never rewritten in place: a kill mid-write left torn JSON the start-up recovery could not read."""
    atomic.write_text(path, json.dumps(data, indent=2))


def rollback(repo, journal):
    data = json.loads(Path(journal).read_text(encoding='utf-8'))
    if not isinstance(data, dict) or not isinstance(data.get('files'), dict):
        raise RuntimeError('invalid release journal')
    for rel, entry in data['files'].items():
        if not allowed(rel, ['workbench/static', 'workbench/panes', 'workbench/test']):
            raise RuntimeError('invalid rollback path')
        target = Path(repo) / rel
        # Don't erase an unrelated edit which arrived after our release.
        if digest(target) not in (entry['candidate'], entry['before']):
            raise RuntimeError('rollback conflict; preserving concurrent edit: ' + rel)
    for rel, entry in data['files'].items():
        target = Path(repo) / rel
        if entry['before'] is None:
            target.unlink(missing_ok=True)
        else:
            atomic_copy(Path(journal).parent / 'backup' / rel, target)
    invalidate_bytecode(repo, data['files'])
    data['state'] = 'rolled_back'
    write_journal(journal, data)


def publish(repo, candidate, baseline, paths, out, live_url, postcheck=None, source=None):
    repo, candidate, out = Path(repo), Path(candidate), Path(out)
    kind = release_kind(repo, candidate, paths)
    if kind is None:
        return 'awaiting_safe_release', 'Python/session changes retained as verified candidates; no live restart'
    out.mkdir(parents=True, exist_ok=True)
    with exclusive(out.parent.parent / 'release.lock'):
        # Reject any dirty live worktree: a nightly commit or another agent's
        # edits must not be accidentally mixed into this transaction.
        if git(repo, 'status', '--porcelain', '--', 'workbench', 'tools', 'dashboard').strip():
            return 'awaiting_clean_tree', 'Live checkout has other edits; will retry automatically'
        if source and git(repo, 'diff', '--name-only', source, 'HEAD', '--', 'workbench', 'tools', 'dashboard').strip():
            return 'stale', 'Application source advanced during verification; rebuilding against current source'
        for rel in paths:
            if digest(repo / rel) != baseline.get(rel):
                return 'stale', 'Live source changed; rebuild candidate against current source'
        before_sessions = None
        if live_url:
            agents = request_json(live_url + '/api/ops/agents').get('agents')
            if agents is None:
                raise RuntimeError('cannot verify live agent state')
            if any(r.get('running') or r.get('queued') or r.get('waiting') for r in agents):
                return 'awaiting_idle', 'Waiting for active turns before changing served assets'
            before_sessions = {(r['key'], r.get('session_id')) for r in agents}
        data = dict(state='prepared', at=time.time(), kind=kind,
                    before_head=git(repo, 'rev-parse', 'HEAD').decode().strip(), files={})
        for rel in paths:
            before = digest(repo / rel)
            if before is not None:
                atomic_copy(repo / rel, out / 'backup' / rel)
            data['files'][rel] = dict(before=before, candidate=digest(candidate / rel))
        journal = out / 'journal.json'
        write_journal(journal, data)
        try:
            for rel in paths:
                if digest(repo / rel) != data['files'][rel]['before']:
                    raise RuntimeError('concurrent edit detected during publication: ' + rel)
                atomic_copy(candidate / rel, repo / rel)
            invalidate_bytecode(repo, paths)
            if kind == 'panes' and live_url:
                reload_panes(live_url)
            if postcheck:
                postcheck()
            elif live_url:
                request_json(live_url + '/api/boot')
                for rel in paths:
                    if not rel.startswith('workbench/static/'):
                        continue
                    url = live_url + '/' + rel.removeprefix('workbench/')
                    with urllib.request.urlopen(url, timeout=8) as response:
                        expected = digest(candidate / rel)
                        if rel == 'workbench/static/panes/agent.js':
                            from workbench.pane_bundle import read
                            expected = hashlib.sha256(read(candidate / rel).encode('utf-8')).hexdigest()
                        if hashlib.sha256(response.read()).hexdigest() != expected:
                            raise RuntimeError('live asset did not match verified candidate: ' + rel)
                after = request_json(live_url + '/api/ops/agents')['agents']
                if not before_sessions.issubset({(r['key'], r.get('session_id')) for r in after}):
                    raise RuntimeError('live session registry changed across pane reload')
            # Commit only our files, never add -A in the user's checkout.
            git(repo, 'add', '--', *paths)
            git(repo, '-c', 'user.name=Workbench Maintenance', '-c',
                'user.email=maintenance@localhost', 'commit', '-m',
                'maintenance: release independently verified UI repair', '--', *paths)
            data['state'] = 'released'
            data['commit'] = git(repo, 'rev-parse', 'HEAD').decode().strip()
            write_journal(journal, data)
            return 'released', data['commit']
        except Exception:
            rollback(repo, journal)
            if kind == 'panes' and live_url:
                reload_panes(live_url)
            # Restore just our index entries to match the restored live files.
            git(repo, 'add', '--', *paths)
            raise
