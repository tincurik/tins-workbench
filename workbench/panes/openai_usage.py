"""Codex's native token ledger. Input includes cache; reasoning is part of output.

Read only complete appended JSONL lines. Cumulative counters can restart when
an app-server reconnects; repeated notifications and copied fork history are
not new usage. Prices are API equivalents, never subscription charges.
"""
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import atomic
from panes._live import keep
from panes import realcost as _real

HOME = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
CACHE = HOME / 'workbench-agent' / 'usage-ledger.json'
PRICE_SOURCE = 'https://developers.openai.com/api/docs/models/'
# USD / million; verified 2026-09-06. Unknown models remain unpriced.
PRICES = {'gpt-6-astra': (10, 1, 12.5, 50), 'gpt-5.6-sol': (4, .4, 5, 20),
          'gpt-5.4-mini': (.75, .075, None, 4.5)}
KEYS = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens',
        'output_tokens', 'reasoning_output_tokens')
_lock = keep(globals(), "_lock", threading.RLock)
# sessions and meter callbacks share this lock and cache, across reloads too
_cache = keep(globals(), "_cache", lambda: None)
_at = keep(globals(), "_at", int)
_gen = keep(globals(), "_gen", int)   # bumped whenever a scan read something new
_memo = {}                           # _state's answer for one (_gen, labels, day)


def counts(raw):
    values = [max(0, int(raw.get(k) or 0)) for k in KEYS]
    inp, read, write, out, think = values
    read = min(inp, read)
    write = min(inp - read, write)
    return {'in': inp - read - write, 'cr': read, 'cw': write, 'out': out,
            'think': min(out, think), 'total': inp + out}


def estimate(model, usage):
    price = PRICES.get(model.removeprefix('openai:'))
    if price is None:
        return None
    inp, read, write, out = price
    if write is None and usage['cw']:
        return None
    write = write or 0
    # Full-request long-context premium, evaluated before aggregation.
    if model.removeprefix('openai:') in ('gpt-6-astra', 'gpt-5.6-sol') and usage['in'] + usage['cr'] + usage['cw'] > 272000:
        inp, read, write, out = inp * 2, read * 2, write * 2, out * 1.5
    return (usage['in'] * inp + usage['cr'] * read + usage['cw'] * write + usage['out'] * out) / 1e6


def scan_file(path, rec):
    """Fold the complete lines after rec['off'] into rec; True if any were read."""
    size = path.stat().st_size
    if size == rec.get('off') and 'events' in rec:
        return False                     # nothing appended since the last pass
    fresh = size < rec.get('off', 0) or 'events' not in rec
    if size < rec.get('off', 0):
        rec.clear()
    rec.setdefault('events', [])
    start = rec.get('off', 0)
    with path.open('rb') as stream:
        stream.seek(rec.get('off', 0))
        while True:
            line = stream.readline()
            if not line or not line.endswith(b'\n'):
                break
            rec['off'] = stream.tell()
            try: row = json.loads(line)
            except ValueError: continue
            if not isinstance(row, dict): continue
            p = row.get('payload') if isinstance(row.get('payload'), dict) else {}
            if row.get('type') == 'session_meta':
                rec.update(sid=p.get('id'), cwd=p.get('cwd', ''))
            elif row.get('type') == 'turn_context':
                rec['model'] = p.get('model') or rec.get('model', 'unknown')
            elif row.get('type') == 'event_msg' and p.get('type') == 'token_count':
                stamp, info = row.get('timestamp', ''), p.get('info')
                raw = info.get('total_token_usage') if isinstance(info, dict) else None
                if not isinstance(raw, dict): continue
                try: total = [int(raw.get(k) or 0) for k in KEYS]
                except (ValueError, TypeError): continue
                previous, rec['counter'] = rec.get('counter'), total
                last_u = info.get('last_token_usage') if isinstance(info.get('last_token_usage'), dict) else {}
                rec['context'] = {'used': last_u.get('total_tokens', 0), 'window': info.get('model_context_window')}
                if total == previous: continue
                delta = (dict(zip(KEYS, [a - b for a, b in zip(total, previous)]))
                         if previous is not None and all(a >= b for a, b in zip(total, previous)) else (last_u or raw))
                try: usage = counts(delta)
                except (ValueError, TypeError): continue
                if not usage['total']:
                    continue
                model = rec.get('model', 'unknown')
                eid = hashlib.sha256(json.dumps([stamp, model, total]).encode()).hexdigest()
                rec['events'].append(dict(usage, id=eid, at=stamp, model=model,
                                          cost=estimate(model, usage)))
    return fresh or rec.get('off', 0) != start


def scan(force=False):
    global _cache, _at, _gen
    with _lock:
        if _cache is None:
            try:
                _cache = json.loads(CACHE.read_text(encoding='utf-8'))
                if not isinstance(_cache, dict) or _cache.get('version') != 3 or not isinstance(_cache.get('files'), dict):
                    _cache = None
            except (OSError, ValueError):
                pass
            _cache = _cache or {'version': 3, 'files': {}}
        if not force and time.time() - _at < 5:
            return _cache
        files = _cache['files']
        changed = False
        # Key by canonical session ID so archiving a file does not count it twice.
        for base in (HOME / 'sessions', HOME / 'archived_sessions'):
            for path in base.rglob('rollout-*.jsonl') if base.exists() else []:
                sid = path.stem[-36:]
                rec = files.setdefault(sid, {})
                try:
                    changed |= scan_file(path, rec)
                except OSError:
                    continue
        _at = time.time()
        if not changed:
            return _cache
        _gen += 1
        try:
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_text(CACHE, json.dumps(_cache))
        except OSError:
            pass  # a locked cache must not break a conversation snapshot
        return _cache


def aggregate(events):
    result = {k: 0 for k in ('in', 'cr', 'cw', 'out', 'think', 'total')}
    result.update(cost=0, eur=0, requests=0, unpriced=0)
    for event in events:
        for k in ('in', 'cr', 'cw', 'out', 'think', 'total'):
            result[k] += event[k]
        result['requests'] += 1
        result['unpriced'] += event['cost'] is None
        result['cost'] += event['cost'] or 0
        result['eur'] += event.get('eur') or 0
    return result


def session(sid):
    if not sid:
        return None
    with _lock:
        rec = scan()['files'].get(sid)
        if not rec or not rec.get('events'):
            return None
        events = {e['id']: e for e in rec['events']}.values()
        return dict(aggregate(events), context=rec.get('context') or {},
                    last_request=max(events, key=lambda e: e['at']))


def state(force=False):
    with _lock:
        return _state(force)


def _state(force=False):
    cache = scan(force)
    from panes.quota import _labels
    labels = _labels()
    now = time.time()
    # The ledger only changes when a scan reads something; labels every SCAN_TTL; the days at midnight.
    key = (_gen, str(datetime.now().date()))
    if _memo.get('key') == key and _memo.get('labels') == labels:
        return dict(_memo['out'], now=now)
    events = {}
    for rec in cache['files'].values():
        label, cat = labels.get(rec.get('sid'), (Path(rec.get('cwd') or 'misc').name, 'misc'))
        for e in rec.get('events', []):
            events.setdefault(e['id'], dict(e, project=label, cat=cat))
    # Real money (panes/realcost.py): the flat plan shared over what ran under it. `cost` stays the list-dollar weight.
    stamped = {}
    for k, e in events.items():
        try:
            stamped[k] = datetime.fromisoformat(e['at'].replace('Z', '+00:00')).timestamp()
        except (ValueError, AttributeError, TypeError):
            pass
    rate = _real.openai_rate([(stamped[k], events[k]['cost']) for k in stamped])
    for k, at in stamped.items():
        events[k]['eur'] = (events[k]['cost'] or 0) * rate if _real.openai_in_plan(at) else 0.0
    days = {}
    today = datetime.now().date()
    for event in events.values():
        try:
            day = str(datetime.fromisoformat(event['at'].replace('Z', '+00:00')).astimezone().date())
        except (ValueError, AttributeError, TypeError):
            continue
        days.setdefault(day, []).append(event)
    daily = [dict(aggregate(days.get(str(today - timedelta(days=i)), [])), day=str(today - timedelta(days=i)))
             for i in range(29, -1, -1)]
    recent = [e for d, rows in days.items() if daily[0]['day'] <= d <= str(today) for e in rows]
    models = [dict(aggregate([e for e in recent if e['model'] == m]), model=m) for m in sorted({e['model'] for e in recent})]
    projects = [dict(aggregate([e for e in recent if (e['project'], e['cat']) == (p, c)]), name=p, cat=c)
                for p, c in sorted({(e['project'], e['cat']) for e in recent})]
    out = {'now': now, 'today': daily[-1], 'days30': aggregate(recent), 'daily': daily,
           'models': models, 'projects': projects, 'files': len(cache['files']),
           'price_source': PRICE_SOURCE, 'price_date': '2026-09-06',
           'cost_note': 'Real money: the OpenAI plan to 24-10 shared over what ran under it, ChatGPT Go costs nothing.'}
    _memo.update(key=key, labels=labels, out=out)
    return out


# ── inferred token limits ────────────────────────────────────────────────
# The rate-limit endpoint reports a percentage and never a ceiling, exactly
# like Anthropic's. We already count every token this host spends, so each
# reading is one equation — cap = weighted tokens in the window / (pct/100) —
# and a run of them, taken at different depths of the same window, is a line
# through the origin whose slope is the cap. Same method, thresholds and
# honesty as panes/quota.py: an inference, labelled as one. It reads HIGH when
# usage came from the ChatGPT app or web that this host cannot see (that spends
# percentage with no local tokens behind it), and it cannot read low. There is
# no per-model Codex meter to narrow the token count to, so every window is
# weighted the one cost-shaped way.
SAMPLES = HOME / 'workbench-agent' / 'usage-samples.jsonl'
CAPS_FILE = HOME / 'workbench-agent' / 'usage-caps.json'
SAMPLE_KEEP_S = 35 * 86400
SAMPLE_EVERY = 300.0
WEIGHT = {'in': 1.0, 'cw': 1.25, 'cr': 0.1, 'out': 5.0}
MIN_PCT, MIN_POINTS, MAX_POINTS, MIN_SPAN, MIN_R2, DROP_PCT = 4.0, 3, 60, 6.0, 0.75, 5

_samples = {'loaded': False, 'rows': []}
_capmem = {'mtime': None, 'rows': {}}


def _iso_epoch(s):
    try:
        return datetime.fromisoformat(str(s).replace('Z', '+00:00')).timestamp()
    except (ValueError, AttributeError):
        return None


def _load_samples():
    if _samples['loaded']:
        return _samples['rows']
    rows = []
    try:
        with SAMPLES.open(encoding='utf-8') as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    cut = time.time() - SAMPLE_KEEP_S
    _samples['rows'] = [r for r in rows if isinstance(r, dict) and isinstance(r.get('t'), (int, float)) and r['t'] >= cut]
    _samples['loaded'] = True
    return _samples['rows']


def record_samples(windows, now=None):
    """Append one reading of the live percentages, so the cap has a HISTORY to
    extrapolate from — the endpoint only ever says "now". Kept when a reading
    changed, or every SAMPLE_EVERY regardless."""
    now = now or time.time()
    win = {w['id']: {'pct': w['pct'], 'r': w.get('resets_at'), 'ws': w.get('window_s')}
           for w in windows if isinstance(w, dict) and w.get('id') and w.get('pct') is not None}
    if not win:
        return
    row = {'t': round(now), 'w': win}
    with _lock:
        rows = _load_samples()
        last = rows[-1] if rows else None
        if last and row['t'] - last.get('t', 0) < SAMPLE_EVERY and \
                {k: v['pct'] for k, v in win.items()} == \
                {k: v['pct'] for k, v in (last.get('w') or {}).items() if isinstance(v, dict)}:
            return
        rows.append(row)
        cut = now - SAMPLE_KEEP_S
        if rows and rows[0]['t'] < cut:
            _samples['rows'] = [r for r in rows if r['t'] >= cut]
        try:
            SAMPLES.parent.mkdir(parents=True, exist_ok=True)
            with SAMPLES.open('a', encoding='utf-8') as f:
                f.write(json.dumps(row) + '\n')
        except OSError:
            pass


def _weighted(u, w=WEIGHT):
    return u['in'] * w['in'] + u['cw'] * w['cw'] + u['cr'] * w['cr'] + u['out'] * w['out']


def _events_ts():
    """[(epoch, usage)] over the deduped ledger, each at its own timestamp."""
    out, seen = [], set()
    for rec in scan()['files'].values():
        for e in rec.get('events', []):
            if e['id'] in seen:
                continue
            seen.add(e['id'])
            t = _iso_epoch(e.get('at'))
            if t is not None:
                out.append((t, e))
    out.sort(key=lambda r: r[0])
    return out


def _w_between(events, t0, t1, w=WEIGHT):
    """Weighted tokens spent in [t0, t1). Codex events are instantaneous token
    counts, so unlike the hourly Anthropic buckets there is nothing to prorate."""
    return sum(_weighted(e, w) for t, e in events if t0 <= t < t1)


def _fit(pts):
    """Least squares of weighted-tokens on utilisation: w = a + (cap/100)·pct.
    The intercept absorbs usage counted before this host started, or spent
    somewhere it cannot see; the slope is the cap. (panes/quota.py _fit.)"""
    n = len(pts)
    if n < MIN_POINTS:
        return None
    sx = sum(p['pct'] for p in pts)
    sy = sum(p['w'] for p in pts)
    mx, my = sx / n, sy / n
    sxx = sum((p['pct'] - mx) ** 2 for p in pts)
    sxy = sum((p['pct'] - mx) * (p['w'] - my) for p in pts)
    if sxx <= 0:
        return None
    slope = sxy / sxx
    if slope <= 0:
        return None
    syy = sum((p['w'] - my) ** 2 for p in pts)
    r2 = (sxy * sxy) / (sxx * syy) if syy > 0 else 1.0
    return {'cap': round(slope * 100), 'r2': round(r2, 3),
            'span': round(max(p['pct'] for p in pts) - min(p['pct'] for p in pts), 1)}


def _load_capmem():
    try:
        m = CAPS_FILE.stat().st_mtime
    except OSError:
        m = None
    if m is not None and m != _capmem['mtime']:
        try:
            loaded = json.loads(CAPS_FILE.read_text(encoding='utf-8'))
            _capmem['rows'] = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            _capmem['rows'] = {}
        _capmem['mtime'] = m
    return _capmem['rows']


def _remember_cap(key, out):
    """Keep the best estimate this window has ever produced, and when — so a
    freshly rolled window is not blank until enough readings pile up again."""
    if not out or out.get('cap') is None or out.get('method') == 'carried':
        return
    mem = _load_capmem()
    old = mem.get(key) or {}
    rank = {'fit': 2, 'rough': 1}          # a slope beats a median; newer wins ties
    if rank.get(out['method'], 0) < rank.get(old.get('method'), 0):
        return
    mem[key] = {'cap': out['cap'], 'method': out['method'], 'n': out.get('n'),
                'r2': out.get('r2'), 'span': out.get('span'), 'at': time.time()}
    try:
        CAPS_FILE.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(CAPS_FILE, json.dumps(mem, indent=1))   # the phone server writes it too: whole or not at all
        _capmem['mtime'] = CAPS_FILE.stat().st_mtime
    except OSError:
        pass


def _carry(key, out, pct):
    """Fill a missing or weaker estimate from the one on disk."""
    mem = (_load_capmem() or {}).get(key)
    if not mem or not mem.get('cap'):
        return out
    live, have = out.get('method'), mem.get('method')
    if not (live is None or (live == 'rough' and have == 'fit')):
        return out
    cap = mem['cap']
    out = dict(out)
    out.update({'cap': cap, 'method': 'carried', 'carried_from': mem.get('method'),
                'carried_at': mem.get('at'), 'carried_n': mem.get('n'),
                'carried_r2': mem.get('r2'), 'weights': WEIGHT, 'at_pct': round(cap / 100.0),
                'spent': round(cap * (pct or 0) / 100.0),
                'left': max(0, round(cap - cap * (pct or 0) / 100.0))})
    return out


def _dollar_cap(out):
    if out is None:
        return None
    out = dict(out, unit='usd')
    out.pop('weights', None)
    for key in ('cap', 'used', 'spent', 'left', 'at_pct'):
        if out.get(key) is not None:
            out[key] /= 1e6
    return out


def _cap(w, samples, events, now, dollars=False):
    """Infer one window's token cap from every reading taken inside it."""
    pct, reset, window_s = w.get('pct'), w.get('resets_at'), w.get('window_s')
    key = ('usd-v1:' if dollars is True else 'cap:') + str(w.get('id'))
    if pct is None or not reset or not window_s:
        return None
    if not dollars:
        out = _dollar_cap(_cap(w, samples, events, now, dollars=True))
        token = _cap(w, samples, events, now, dollars='tokens')
        if token is not None:
            token['api_usd'] = out
        return token
    start = reset - window_s
    if dollars is True:
        if any(e.get('cost') is None for t, e in events if start <= t < now):
            return {'cap': None, 'unit': 'usd', 'why': 'unpriced model usage in this window'}
        events = [(t, dict(e, **{'in': (e.get('cost') or 0) * 1e6,
                                'cw': 0, 'cr': 0, 'out': 0})) for t, e in events]

    def read(row):
        e = (row.get('w') or {}).get(w['id'])
        return e.get('pct') if e else None

    # readings inside this window: matched by reset proximity, not equality
    # every reading of the window joins the drop scan, under MIN_PCT too: a reset landing at 0-3% is a drop (bughunt Q3-7)
    seen = [r for r in samples
            if (lambda e: isinstance(e, dict) and isinstance(e.get('r'), (int, float))
                and abs(e['r'] - reset) < 300 and isinstance(e.get('pct'), (int, float)))
            ((r.get('w') or {}).get(w['id']))]
    # a meter can reset without its stamp moving; a fall past DROP_PCT is a new
    # window whatever the stamp says — keep only what came after the last one
    for i in range(len(seen) - 1, 0, -1):
        if (read(seen[i]) or 0) < (read(seen[i - 1]) or 0) - DROP_PCT:
            start = max(start, seen[i]['t'])
            seen = seen[i:]
            break

    seen = [r for r in seen if (read(r) or 0) >= MIN_PCT]
    pts = []
    for r in seen[-MAX_POINTS:]:
        p, wt = read(r), _w_between(events, start, r['t'])
        if wt > 0 and p:
            pts.append({'t': r['t'], 'pct': p, 'w': round(wt), 'cap': wt / (p / 100.0)})
    out = {'used': round(_w_between(events, start, now)), 'pct': pct,
           'n': len(pts), 'weights': WEIGHT}
    if not pts:
        out['cap'] = None
        out['why'] = 'no reading inside this window yet — %g%% is the floor' % MIN_PCT
        return _carry(key, out, pct)
    caps = sorted(p['cap'] for p in pts)
    mid = len(caps) // 2
    rough = caps[mid] if len(caps) % 2 else (caps[mid - 1] + caps[mid]) / 2
    fit = _fit(pts)
    if fit and fit['span'] >= MIN_SPAN and fit['r2'] >= MIN_R2:
        out.update({'cap': fit['cap'], 'method': 'fit', 'r2': fit['r2'], 'span': fit['span']})
    else:
        out.update({'cap': round(rough), 'method': 'rough'})
        if fit:
            out['why'] = ('the readings only span %g%% of this window at r2=%.2f - '
                          'a slope needs %g%% and %.2f' % (fit['span'], fit['r2'], MIN_SPAN, MIN_R2))
        elif len(pts) < MIN_POINTS:
            out['why'] = 'only %d reading(s) so far; a slope needs %d' % (len(pts), MIN_POINTS)
        else:
            out['why'] = 'the readings are all at one utilisation, so there is no slope yet'
    cap = out['cap']
    out['at_pct'] = round(cap / 100.0)
    out['spent'] = round(cap * pct / 100.0)
    out['left'] = max(0, round(cap - out['spent']))
    _remember_cap(key, out)
    return _carry(key, out, pct)


def infer_caps(windows, now=None):
    """{window id: cap dict} for the live meter windows. Cheap: one ledger
    scan (throttled) and a least-squares over at most MAX_POINTS readings."""
    now = now or time.time()
    with _lock:
        samples = list(_load_samples())
        events = _events_ts()
        return {w['id']: _cap(w, samples, events, now) for w in windows if isinstance(w, dict) and w.get('id')}


ROUTES = {'/api/openai_usage/state': lambda q: state(q.get('refresh', ['0'])[0] == '1')}
