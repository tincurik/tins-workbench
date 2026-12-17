"""Process ownership, independent source snapshots and Claude file-tool workers."""
import contextlib
import hashlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import zipfile

from .. import noconsole
noconsole.install()

NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
POPEN_GROUP = {} if os.name == 'nt' else {'start_new_session': True}   # POSIX: own process group, so stop_process reaps grandchildren too
# Infrastructure failures get a delayed retry on the same checkpoint. An OAuth
# refresh collision (two CLIs refreshing one token) consumed a task's last
# build attempt on 2026-09-07 because it was classed as a defective build.
TRANSIENT = re.compile(r'connection|timeout|timed out|overloaded|ECONN|\b50[0234]\b|'
                       r'OAuth|refresh(ing)? (the )?token|mid-refresh|refreshing it', re.I)


def command(argv, cwd=None, timeout=60, **kw):
    return subprocess.run([str(a) for a in argv], cwd=cwd, timeout=timeout,
                          creationflags=NO_WINDOW, capture_output=True, **kw)


def git(repo, *args):
    r = command(['git', '-C', repo, *args])
    if r.returncode:
        raise RuntimeError(r.stderr.decode('utf-8', 'replace')[:1500])
    return r.stdout


def digest(path):
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def manifest(root):
    paths = git(root, 'ls-files', '-z').decode().split('\0')
    return {p: digest(Path(root) / p) for p in paths if p}


def snapshot(repo, dest):
    """Copy committed files, not live dirty edits, ignored secrets or shared git state."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=False)
    try:
        head = git(repo, 'rev-parse', 'HEAD').decode().strip()
        # This repository also holds research data and transcripts. Maintenance
        # snapshots only application code and its small instruction files.
        roots = git(repo, 'ls-tree', '--name-only', head).decode().splitlines()
        include = [p for p in ('workbench', 'tools', 'dashboard', 'CLAUDE.md', '.gitignore') if p in roots]
        with zipfile.ZipFile(io.BytesIO(git(repo, 'archive', '--format=zip', head, '--', *include))) as archive:
            for info in archive.infolist():
                target = dest / info.filename
                if not target.resolve().is_relative_to(dest.resolve()):
                    raise ValueError('unsafe source path')
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(info))
        git(dest, 'init', '-q')
        git(dest, 'add', '-A')
        git(dest, '-c', 'user.name=Workbench Maintenance', '-c', 'user.email=maintenance@localhost',
            'commit', '-qm', 'Isolated baseline')
        return head
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise


@contextlib.contextmanager
def exclusive(path, wait=0):
    """OS-released lock, including after a killed service; no stale pid guessing.
    `wait` seconds of retries before it gives up (a self-restart's replacement
    waits for the worker it replaces to let go)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as f:
        f.seek(0)
        f.write(b'0')
        f.flush()
        end = time.monotonic() + wait
        while True:
            f.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= end:
                    raise
                time.sleep(0.05)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == 'nt':
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)


def stop_process(proc):
    if proc.poll() is None:
        if os.name == 'nt':
            command(['taskkill', '/PID', str(proc.pid), '/T', '/F'], timeout=15)
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)       # the child leads its own group (POPEN_GROUP)
            except OSError:
                proc.kill()
        proc.wait(timeout=15)


def claude_argv():
    exe = shutil.which('claude.exe')
    if exe:
        return [exe]
    cmd = shutil.which('claude') or shutil.which('claude.cmd')
    if cmd and Path(cmd).suffix.lower() in ('.cmd', '.ps1'):
        native = Path(cmd).parent / 'node_modules/@anthropic-ai/claude-code/bin/claude.exe'
        if native.exists():
            return [str(native)]
        entry = Path(cmd).parent / 'node_modules/@anthropic-ai/claude-code/cli.js'
        if entry.exists():
            return [shutil.which('node') or 'node', str(entry)]
    if cmd and Path(cmd).suffix.lower() not in ('.cmd', '.ps1'):
        return [cmd]
    raise RuntimeError('Claude CLI is not installed')


def _hooks():
    """`--settings` with the guard and framing hooks (tools/githooks/wire.py): `--setting-sources ''` loads no settings file, so
    the worker ran Edit/Write with no hook at all (bughunt #220, 02-12; reviewloop's Q2-5 fix). No cwd: the full hooks even when
    the worker stands in the repo root."""
    tools = str(Path(__file__).resolve().parents[2] / 'tools')
    if tools not in sys.path:
        sys.path.insert(0, tools)
    from githooks import wire
    return wire.cli_args()


def worker(root, evidence, prompt, config, role='builder', heartbeat=lambda: None, schema=None,
           activity=lambda event: None):
    """No shell/MCP/network tools. CLI restricted mode confines file tools to cwd.

    This is a file-tool boundary, not an OS sandbox for candidate application code.
    The verifier/release policy is deliberately outside the worker's cwd.
    """
    evidence = Path(evidence)
    evidence.mkdir(parents=True, exist_ok=True)
    if os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN'):
        raise RuntimeError('Maintenance requires the Claude subscription login; API credential override detected')
    login = command(claude_argv() + ['auth', 'status'], timeout=20)
    try:
        auth = json.loads(login.stdout)
    except ValueError as e:
        raise RuntimeError('Cannot verify Claude subscription login') from e
    if login.returncode or not isinstance(auth, dict) or not auth.get('loggedIn') or auth.get('authMethod') != 'claude.ai':
        raise RuntimeError('Claude subscription login unavailable; no API billing fallback')
    (evidence / 'prompt.txt').write_text(prompt, encoding='utf-8')
    tools = 'Read,Glob,Grep' if role in ('evaluator', 'planner') else 'Read,Edit,Write,Glob,Grep'
    argv = claude_argv() + ['-p', '--restricted', '--strict-mcp-config', '--no-chrome',
        '--setting-sources', '', '--tools', tools, '--permission-mode', 'acceptEdits',
        '--permission-prompts', 'none', '--model', config['model'], '--effort', config['effort'],
        '--max-turns', str(config['max_turns']), '--max-budget-usd', str(config['max_cost']),
        '--output-format', 'stream-json', '--verbose'] + _hooks()
    if role == 'evaluator' and schema is None:
        schema = {'type': 'object', 'properties': {
            'verdict': {'type': 'string', 'enum': ['PASS', 'NEEDS_WORK']},
            'findings': {'type': 'array', 'items': {'type': 'string'}}},
            'required': ['verdict', 'findings'], 'additionalProperties': False}
    if schema:
        argv += ['--json-schema', json.dumps(schema)]
    result = None
    limit_reset = None
    stream = evidence / 'stream.jsonl'
    with stream.open('wb') as out, (evidence / 'stderr.log').open('wb') as err:
        proc = subprocess.Popen(argv, cwd=root, stdin=subprocess.PIPE, stdout=out, stderr=err,
                                creationflags=NO_WINDOW, **POPEN_GROUP)
        job = None
        try:
            from .processes import OwnedJob
            job = OwnedJob(proc)
            started = last_event = time.monotonic()
            activity(dict(pid=proc.pid, role=role, model=config['model'], effort=config['effort'],
                          started=time.time(), detail='Starting Claude', evidence=str(evidence)))
            position, buffer = 0, b''
            def drain():
                nonlocal position, buffer, result, last_event, limit_reset
                with stream.open('rb') as reader:
                    reader.seek(position)
                    buffer += reader.read()
                    position = reader.tell()
                while b'\n' in buffer:
                    line, buffer = buffer.split(b'\n', 1)
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    last_event = time.monotonic()
                    update = dict(last_event=time.time())
                    if event.get('session_id'):
                        update['session_id'] = event['session_id']
                    if event.get('type') == 'system' and event.get('model'):
                        update['actual_model'] = event['model']
                    if event.get('type') == 'assistant':
                        msg = event['message'] if isinstance(event.get('message'), dict) else {}
                        if msg.get('usage'):
                            update['last_usage'] = msg['usage']
                        for block in msg.get('content') or []:
                            if not isinstance(block, dict):
                                continue
                            if block.get('type') == 'tool_use':
                                info = block['input'] if isinstance(block.get('input'), dict) else {}
                                update['detail'] = block.get('name', '') + ': ' + str(info.get('file_path') or info.get('path') or info.get('pattern') or '')[:180]
                            elif block.get('type') == 'text':
                                update['detail'] = str(block.get('text', ''))[:300]
                    if event.get('type') == 'result':
                        result = event
                        update.update(cost=event.get('total_cost_usd'), turns=event.get('num_turns'))
                    info = event['rate_limit_info'] if isinstance(event.get('rate_limit_info'), dict) else {}
                    if info.get('status') in ('rejected', 'rate_limited'):
                        value = info.get('resetsAt') or info.get('resets_at')
                        if isinstance(value, (int, float)):
                            limit_reset = value / 1000 if value > 10**12 else value
                    activity(update)
            with contextlib.suppress(BrokenPipeError):
                proc.stdin.write(prompt.encode('utf-8'))
            with contextlib.suppress(OSError):
                proc.stdin.close()
            while proc.poll() is None:
                heartbeat()
                drain()
                if time.monotonic() - last_event > config.get('stall_timeout', 600):
                    raise TimeoutError('Claude stopped emitting activity; preserving checkpoint for retry')
                if time.monotonic() - started > config['timeout']:
                    raise TimeoutError('Claude worker exceeded wall-clock budget')
                time.sleep(1)
            drain()
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()
            try:
                stop_process(proc)
            finally:
                if job:
                    job.close()
    from .limits import LimitReached, is_limit
    if result is None:
        error = (evidence / 'stderr.log').read_text(encoding='utf-8', errors='replace')[-2000:]
        if is_limit(error) or limit_reset:
            raise LimitReached(error or 'Claude usage limit', limit_reset)
        if TRANSIENT.search(error):
            raise TimeoutError(error[:800])
        raise RuntimeError('Claude returned no valid result; inspect stderr.log')
    (evidence / 'stdout.json').write_text(json.dumps(result), encoding='utf-8')
    if proc.returncode or result.get('is_error'):
        error_text = str(result.get('result') or '') + str(result.get('errors') or result.get('error') or '')
        if is_limit(error_text) or limit_reset:
            raise LimitReached(str(result.get('result') or 'Claude usage limit')[:800], limit_reset,
                               result.get('total_cost_usd'))
        if TRANSIENT.search(error_text) or (result.get('terminal_reason') == 'api_error' and not result.get('num_turns', 0) > 1):
            raise TimeoutError(error_text[:800])
        raise RuntimeError('Claude did not finish successfully: ' + str(result.get('result', result))[:800])
    return result
