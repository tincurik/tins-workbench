"""Provider quota waits are scheduling events, never defective-code attempts."""
import re
import time


class LimitReached(RuntimeError):
    def __init__(self, message, reset_at=None, cost=None):
        super().__init__(message)
        self.reset_at = reset_at
        self.cost = cost


class BudgetReached(RuntimeError):
    pass


def is_limit(message):
    return bool(re.search(r'rate.?limit|usage.?limit|hit your limit|quota exceeded|too many requests|\b429\b',
                          message, re.I))


def _num(val, default=0):
    return val if isinstance(val, (int, float)) and not isinstance(val, bool) else default


def _meters(quotas, model):
    if not isinstance(quotas, dict):
        return []
    out = [m for k in ('session', 'week') if isinstance((m := quotas.get(k)), dict)]
    scoped = quotas.get('scoped')
    return out + ([m for m in scoped if isinstance(m, dict) and str(model).lower() in str(m.get('name') or '').lower()]
                  if isinstance(scoped, list) else [])


def wait_until(quotas, model, now=None, fallback=900):
    now = time.time() if now is None else now
    resets = [r for m in _meters(quotas, model) if _num(m.get('pct')) >= 100 and (r := _num(m.get('resets_at'), 0)) > now]
    return max(resets) + 60 if resets else now + fallback


def blocked(quotas, model, now=None):
    now = time.time() if now is None else now
    return any(_num(m.get('pct')) >= 100 and (_num(m.get('resets_at'), 0) or now + 1) > now for m in _meters(quotas, model))
