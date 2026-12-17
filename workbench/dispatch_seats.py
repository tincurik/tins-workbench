"""Pinned batch seats and provider transports. No worker is launched on import.

The process owner supplies timeouts, quota gates, heartbeats and cancellation.
This module supplies argv/stdin and normalises provider evidence. A successful
process without model evidence is NOT an accepted worker result.
"""
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import sys

_WORKBENCH_DIR = str(Path(__file__).resolve().parent)
if _WORKBENCH_DIR not in sys.path:
    sys.path.insert(0, _WORKBENCH_DIR)

from panes import providers  # noqa: E402


@dataclass(frozen=True)
class Seat:
    name: str
    provider: str
    model: str
    effort: str


SEATS = {
    'fable': Seat('fable', 'anthropic', 'claude-fable-5-1[1m]', 'medium'),
    'opus': Seat('opus', 'anthropic', 'claude-opus-4-8[1m]', 'high'),
    'opus5': Seat('opus5', 'anthropic', 'claude-opus-5[1m]', 'high'),
    'sonnet5': Seat('sonnet5', 'anthropic', 'claude-sonnet-5-5', 'high'),
    'luna': Seat('luna', 'openai', 'gpt-6-luna', 'high'),
    'flash': Seat('flash', 'google', 'gemini-4-neon', 'medium'),
    'neon': Seat('neon', 'google', 'gemini-4-neon', 'high'),
    # Bakeoff verdict (analysis/desktop/local_qwen/VERDICT.md, Opus 5.5 judging, 09-10-2026):
    # keep off real code builds (0/8 replays acceptable vs Sonnet 6/8; reports "done" over
    # broken work) and off Telescope extraction; with guards only, for small tested tasks,
    # screening and classification (thinking off, a test it did not write decides "done").
    'local': Seat('local', 'local', 'local-model', 'none'),
}
# gpt-6-astra is gone from the Codex account (2026-10-08); a saved batch naming the astra seat gets luna
SEATS['astra'] = SEATS['luna']
EFFORTS = {
    'anthropic': {'low', 'medium', 'high', 'max'},
    'openai': {'low', 'medium', 'high', 'xhigh', 'max', 'ultra'},
    'google': {'low', 'medium', 'high', 'xhigh'},
    'local': {'none'},
}


def resolve(name, effort=None):
    """Names resolve to exact IDs; arbitrary provider/model aliases are refused."""
    try:
        s = SEATS[name.lower()]
    except (KeyError, AttributeError):
        raise ValueError('unknown seat; expected ' + ', '.join(SEATS)) from None
    chosen = effort if effort is not None else s.effort
    resolved_model = providers.get_adapter(s.provider).resolve_seat_model(s.model)
    if resolved_model != s.model:
        s = Seat(s.name, s.provider, resolved_model, s.effort)
    if chosen not in EFFORTS[s.provider]:
        raise ValueError('unsupported effort for ' + s.name + ': ' + str(chosen))
    return Seat(s.name, s.provider, s.model, chosen)


def invocation(seat, cwd, prompt, turns=40, cli=None):
    """Return argv, stdin, shell, requested, native_turn_cap.

Reuses Workbench discovery and the Codex argv adapter. The caller MUST use
CREATE_NO_WINDOW and a hard wall timeout. Codex/agy have no equivalent of
Claude's --max-turns; this is exposed, never silently claimed as enforced.
"""
    if seat != resolve(seat.name, seat.effort):
        raise ValueError('seat model/provider does not match the pinned table')
    if not isinstance(turns, int) or not 1 <= turns <= 200:
        raise ValueError('turns must be between 1 and 200')
    cwd = str(Path(cwd).resolve())
    if not Path(cwd).is_dir():
        raise ValueError('worker directory does not exist')
    adapter = providers.get_adapter(seat.provider)
    cmd = adapter.headless_cmd(prompt, seat.model, seat.effort, cwd=cwd, turns=turns, cli=cli)
    argv, stdin = cmd['argv'], cmd['stdin']
    if not argv[0]:
        raise RuntimeError(seat.provider + ' CLI not installed')
    # Native binaries only on Windows: avoid cmd.exe interpreting paths/arguments.
    if os.name == 'nt' and str(argv[0]).lower().endswith(('.cmd', '.bat', '.ps1')):
        raise RuntimeError('native CLI required for unattended dispatch: ' + str(argv[0]))
    return {'argv': argv, 'stdin': stdin, 'shell': False,
            'requested': asdict(seat), 'native_turn_cap': adapter.caps.supports_native_turn_cap}


def _model_key(model):
    # [1m] is a requested context option, not part of Claude's reported model ID.
    return str(model).removesuffix('[1m]')


def codex_session_evidence(thread_id, root=None):
    """Read only model/effort metadata from the matching local Codex rollout.

This is session configuration evidence, not a claim about hidden server routing.
Never substitutes the requested model for absent provider metadata.
"""
    if not re.fullmatch(r'[0-9a-fA-F-]{36}', str(thread_id)):
        return {}
    root = Path(root) if root is not None else Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))) / 'sessions'
    found = []
    for path in root.rglob('*' + thread_id + '*.jsonl'):
        try:
            with path.open(encoding='utf-8') as stream:
                for line in stream:
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if obj.get('type') == 'turn_context':
                        p = obj.get('payload') or {}
                        if p.get('model'):
                            found.append({'model': p['model'], 'effort': p.get('effort'),
                                          'source': 'codex turn_context', 'path': str(path)})
        except OSError:
            continue
    return found[-1] if found else {}


def normalise(seat, stdout, exit_code, session_evidence=None):
    """Result is ok only after terminal success AND exact model confirmation.

Provider output is evidence, never worker prose claiming which model it is.
Keep raw output separately in the runner for diagnosis.
"""
    result = {'requested': asdict(seat), 'status': 'error', 'result': '',
              'session_id': None, 'observed_models': [], 'model_verified': False,
              'usage': {}, 'errors': [], 'exit': exit_code}
    models = set()
    complete = False
    adapter = providers.get_adapter(seat.provider)
    parsed = {}
    try:
        parsed = adapter.extract_result(stdout, seat=seat, exit_code=exit_code)
        result['result'] = parsed.get('result') or ''
        result['session_id'] = parsed.get('session_id')
        result['usage'] = parsed.get('usage') or {}
        for k in ('modelUsage', 'num_turns', 'cost_usd'):
            if k in parsed:
                result[k] = parsed[k]
        models.update(parsed.get('models') or ())
        complete = bool(parsed.get('complete'))
        result['errors'].extend(parsed.get('errors') or ())
    except (ValueError, TypeError, AttributeError) as exc:
        result['errors'].append('invalid provider output: ' + str(exc))
    if not all(isinstance(m, str) for m in models):
        models = {m for m in models if isinstance(m, str)}
        result['errors'].append('invalid provider output: model id is not a string')
    if adapter.caps.supports_context_window and session_evidence:
        if session_evidence.get('model'):
            models.add(session_evidence['model'])
            result['model_evidence'] = session_evidence
        if session_evidence.get('effort') and session_evidence['effort'] != seat.effort:
            result['errors'].append('reported effort differs from requested effort')
    result['observed_models'] = sorted(models)
    want = _model_key(seat.model)
    primary = [m for m in models if _model_key(m) == want]
    # The Claude CLI also bills small helper calls (Haiku) to the same session;
    # they are recorded as auxiliary, never mistaken for the worker's model.
    result['auxiliary_models'] = sorted(m for m in models if _model_key(m) != want)
    if parsed.get('check_model_usage') and primary and result.get('modelUsage'):
        # The requested model must have actually been used, not merely listed.
        mu = result['modelUsage']
        try:
            used = sum((mu.get(m) or {}).get(k, 0) for m in primary
                       for k in ('inputTokens', 'outputTokens', 'cacheReadInputTokens', 'cacheCreationInputTokens'))
        except (TypeError, AttributeError) as exc:
            used = 0
            result['errors'].append('invalid provider output: ' + str(exc))
        if used == 0:
            primary = []
            result['errors'].append('requested model listed but consumed no tokens')
    result['model_verified'] = bool(primary)
    if not result['model_verified']:
        result['errors'].append('model mismatch' if models else 'provider model unverified')
    if exit_code != 0:
        result['errors'].append('nonzero or unfinished process exit')
    if not complete:
        result['errors'].append('no successful terminal event')
    if complete and exit_code == 0 and not result['errors']:
        result['status'] = 'ok'
    return result
