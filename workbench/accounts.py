"""Owner-bound isolated native CLI account registry, circuit breaker, and turn-boundary slot picker.

Core invariant (Wave W9, ToS-safe cycling):
- Consumer subscriptions (Claude, Codex, Antigravity) talk to their vendor exclusively through their
  own official CLI binary using isolated mode-0700 per-account directories (cc-switch layout).
- Zero HTTP/OAuth proxying: cross-user OAuth forwarding is refused, and proxy env vars are stripped.
"""
from __future__ import annotations

import json, os, threading, time
from pathlib import Path
from typing import Any

ACCOUNTS_FILE = Path(os.environ.get("WB_ACCOUNTS_FILE") or (Path.home() / ".workbench" / "accounts.json"))
ACCOUNTS_ROOT = Path(os.environ.get("WB_ACCOUNTS_ROOT") or (Path.home() / ".wb-accounts"))

CLOSED, OPEN, HALF_OPEN = "Closed", "Open", "HalfOpen"
FIVE_H_CAP, WEEKLY_CAP = 92.0, 95.0
BACKOFF_STEPS_S = (60.0, 120.0, 300.0)
FORBIDDEN_PROXY_VARS = ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "GEMINI_API_BASE_URL", "WB_GUEST_API_SOCK")

CLI_LAYOUTS: dict[str, dict[str, str]] = {
    "claude": {"env": "CLAUDE_CONFIG_DIR", "sub": "claude", "leaf": "config", "flag": ""},
    "anthropic": {"env": "CLAUDE_CONFIG_DIR", "sub": "claude", "leaf": "config", "flag": ""},
    "codex": {"env": "CODEX_HOME", "sub": "codex", "leaf": "", "flag": ""},
    "openai": {"env": "CODEX_HOME", "sub": "codex", "leaf": "", "flag": ""},
    "agy": {"env": "", "sub": "agy", "leaf": "", "flag": "--app-data-dir"},
    "google": {"env": "", "sub": "agy", "leaf": "", "flag": "--app-data-dir"},
}


def _safe_id(raw: str) -> str:
    cleaned = "".join(c for c in str(raw or "") if c.isalnum() or c in "-_.")[:48]
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"invalid account id: {raw!r}")
    return cleaned


def _current_owner() -> str:
    return os.environ.get("WB_ACCOUNT_OWNER") or os.environ.get("USER") or os.environ.get("LOGNAME") or "default"


def ensure_private_dir(path: Path) -> Path:
    """Create directory if missing and enforce mode 0700 (owner-only)."""
    p = Path(path).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass
    return p


def load_accounts(path: Path | None = None) -> list[dict[str, Any]]:
    """Read account metadata from ~/.workbench/accounts.json (never stores secrets)."""
    p = Path(path) if path is not None else ACCOUNTS_FILE
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = raw.get("accounts") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("id") or not row.get("provider"):
            continue
        out.append({
            "id": _safe_id(row["id"]), "owner": str(row.get("owner") or _current_owner()),
            "provider": str(row["provider"]).lower(), "tier": str(row.get("tier") or "standard"),
            "priority": int(row.get("priority", 10)), "enabled": bool(row.get("enabled", True)),
            "home_dir": str(row.get("home_dir") or ""), "proxy_url": str(row.get("proxy_url") or ""),
        })
    return out


def save_accounts(accounts: list[dict[str, Any]], path: Path | None = None) -> Path:
    """Persist account slot metadata with 0600 file / 0700 dir permissions."""
    p = Path(path) if path is not None else ACCOUNTS_FILE
    ensure_private_dir(p.parent)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps({"accounts": accounts}, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)
    return p


def profile_dir(account: dict[str, Any], root: Path | None = None) -> Path:
    """Resolve and create the mode-0700 isolated CLI directory for an account."""
    prov = str(account.get("provider") or "").lower()
    spec = CLI_LAYOUTS.get(prov)
    if spec is None:
        raise ValueError(f"unsupported provider layout: {prov!r}")
    aid = _safe_id(account["id"])
    base = Path(account["home_dir"]).expanduser() if account.get("home_dir") else (
        (Path(root) if root is not None else ACCOUNTS_ROOT) / spec["sub"] / aid
    )
    ensure_private_dir(base)
    return ensure_private_dir(base / spec["leaf"] if spec["leaf"] else base)


def build_cli_launch(
    account: dict[str, Any], *, requesting_owner: str | None = None,
    base_env: dict[str, str] | None = None, root: Path | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Build (env, extra_argv) for native CLI execution; refuses cross-user or HTTP OAuth proxying."""
    owner, req = str(account.get("owner") or ""), (_current_owner() if requesting_owner is None else str(requesting_owner))
    if owner and req and owner != req:
        raise PermissionError(f"cross-user OAuth proxy refused: account {account.get('id')} belongs to {owner}, not {req}")
    if account.get("proxy_url"):
        raise PermissionError(f"HTTP OAuth proxy refused for consumer subscription account {account.get('id')}")
    spec = CLI_LAYOUTS.get(str(account.get("provider") or "").lower())
    if spec is None:
        raise ValueError(f"unsupported provider layout: {account.get('provider')!r}")
    pdir = profile_dir(account, root=root)
    env = dict(os.environ if base_env is None else base_env)
    for k in FORBIDDEN_PROXY_VARS:
        env.pop(k, None)
    argv: list[str] = []
    if spec["env"]:
        env[spec["env"]] = str(pdir)
    if spec["flag"]:
        argv.extend([spec["flag"], str(pdir)])
    return env, argv


class CircuitBreaker:
    """3-state circuit breaker (Closed -> Open -> HalfOpen) per account slot."""

    def __init__(self, backoff_steps: tuple[float, ...] = BACKOFF_STEPS_S) -> None:
        self._steps = backoff_steps or BACKOFF_STEPS_S
        self._lock = threading.Lock()
        self._slots: dict[str, dict[str, Any]] = {}

    def state(self, account_id: str, now: float | None = None) -> str:
        now = time.time() if now is None else float(now)
        with self._lock:
            slot = self._slots.get(account_id)
            if not slot or slot["state"] == CLOSED:
                return CLOSED
            if slot["state"] == OPEN and now >= slot["open_until"]:
                slot.update(state=HALF_OPEN, probe_in_flight=False)
            return slot["state"]

    def allow(self, account_id: str, now: float | None = None) -> bool:
        now = time.time() if now is None else float(now)
        with self._lock:
            slot = self._slots.get(account_id)
            if not slot or slot["state"] == CLOSED:
                return True
            if slot["state"] == OPEN:
                if now < slot["open_until"]:
                    return False
                slot.update(state=HALF_OPEN, probe_in_flight=False)
            if slot["state"] == HALF_OPEN and not slot.get("probe_in_flight"):
                slot["probe_in_flight"] = True
                return True
            return False

    def record_limit(self, account_id: str, resets_at: float | None = None, now: float | None = None) -> dict[str, Any]:
        """Open the circuit until `resets_at` (if future) else 60s -> 300s backoff."""
        now = time.time() if now is None else float(now)
        with self._lock:
            slot = self._slots.setdefault(account_id, {"state": CLOSED, "fails": 0, "open_until": 0.0})
            fails = int(slot.get("fails", 0)) + 1
            step = self._steps[min(fails - 1, len(self._steps) - 1)]
            until = float(resets_at) if (resets_at is not None and float(resets_at) > now) else (now + step)
            slot.update(state=OPEN, fails=fails, open_until=until, probe_in_flight=False, opened_at=now)
            return dict(slot)

    def record_success(self, account_id: str) -> None:
        with self._lock:
            self._slots[account_id] = {"state": CLOSED, "fails": 0, "open_until": 0.0, "probe_in_flight": False}

    def snapshot(self, now: float | None = None) -> dict[str, dict[str, Any]]:
        now = time.time() if now is None else float(now)
        with self._lock:
            return {
                aid: {"state": HALF_OPEN if (s["state"] == OPEN and now >= s["open_until"]) else s["state"],
                      "fails": s.get("fails", 0), "open_until": s.get("open_until", 0.0)}
                for aid, s in self._slots.items()
            }


BREAKER = CircuitBreaker()


def _meter_pcts(meters: dict[str, dict[str, Any]] | None, account_id: str) -> tuple[float, float]:
    m = (meters or {}).get(account_id) or {}
    five = m["five_pct"] if m.get("five_pct") is not None else ((m.get("five") or {}).get("used_pct") or 0.0)
    week = m["week_pct"] if m.get("week_pct") is not None else ((m.get("week") or {}).get("used_pct") or 0.0)
    return float(five or 0.0), float(week or 0.0)


def pick_slot(
    provider: str, *, owner: str | None = None, meters: dict[str, dict[str, Any]] | None = None,
    now: float | None = None, accounts: list[dict[str, Any]] | None = None,
    breaker: CircuitBreaker | None = None, five_h_cap: float = FIVE_H_CAP, weekly_cap: float = WEEKLY_CAP,
) -> dict[str, Any] | None:
    """Turn-boundary account selector: highest-priority healthy slot under 5h (<92%) and weekly (<95%) caps."""
    now = time.time() if now is None else float(now)
    brk, prov = (BREAKER if breaker is None else breaker), str(provider or "").lower()
    pool = load_accounts() if accounts is None else accounts
    cands: list[tuple[tuple[int, int, float, float], dict[str, Any]]] = []
    for acc in pool:
        if not acc.get("enabled", True) or str(acc.get("provider") or "").lower() != prov or acc.get("proxy_url"):
            continue
        if owner is not None and acc.get("owner") != owner:
            continue
        aid = str(acc["id"])
        st = brk.state(aid, now=now)
        if st == OPEN:
            continue
        five_pct, week_pct = _meter_pcts(meters, aid)
        if five_pct >= five_h_cap or week_pct >= weekly_cap:
            continue
        cands.append(((0 if st == CLOSED else 1, int(acc.get("priority", 10)), five_pct, week_pct), acc))
    cands.sort(key=lambda item: item[0])
    for _rank, acc in cands:
        if brk.allow(str(acc["id"]), now=now):
            return dict(acc)
    return None
