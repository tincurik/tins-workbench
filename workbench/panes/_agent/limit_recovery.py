"""Provider switch transitions, 16k portable mid-thread handoffs, and idempotent limit recovery (Wave W9)."""
from __future__ import annotations

import os, threading, time
from typing import Any, Callable

REUSE, SWITCH_MODEL_IN_SESSION, RESTART_AND_RESUME = "reuse", "switch_model_in_session", "restart_and_resume"
MIN_HANDOFF_TOKENS, MAX_HANDOFF_TOKENS, DEFAULT_HANDOFF_TOKENS = 1_000, 64_000, 16_000
MAX_RECOVERY_DELAY_MS, CHARS_PER_TOKEN, MAX_FIRED = 24 * 3600 * 1000, 4, 4096


def _norm(value: str | None) -> str:
    return str(value or "").strip().lower()


def _estimate_tokens(text: str) -> int:
    return (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN if text else 0


def _clip_tokens(text: str, max_tokens: int) -> str:
    if max_tokens <= 0:
        return ""
    limit = max_tokens * CHARS_PER_TOKEN
    if len(text) <= limit:
        return text
    return text[:limit] if limit <= 16 else (text[: limit - 15].rstrip() + "\n...[truncated]")


def default_handoff_cap() -> int:
    raw = os.environ.get("WB_CONTEXT_HANDOFF_TOKEN_CAP") or os.environ.get("T3CODE_CONTEXT_HANDOFF_TOKEN_CAP")
    try:
        val = int(raw) if raw else DEFAULT_HANDOFF_TOKENS
    except ValueError:
        val = DEFAULT_HANDOFF_TOKENS
    return max(MIN_HANDOFF_TOKENS, min(MAX_HANDOFF_TOKENS, val))


class ProviderSwitchService:
    """Computes `reuse | switch_model_in_session | restart_and_resume` for mid-thread switches."""

    @staticmethod
    def decide_transition(
        prev_provider: str | None, next_provider: str | None,
        prev_model: str | None, next_model: str | None, *, supports_in_session_switch: bool = True,
    ) -> str:
        pp, np, pm, nm = _norm(prev_provider), _norm(next_provider), _norm(prev_model), _norm(next_model)
        if pp and pp == np:
            return REUSE if pm == nm else (SWITCH_MODEL_IN_SESSION if supports_in_session_switch else RESTART_AND_RESUME)
        return RESTART_AND_RESUME


decide_transition = ProviderSwitchService.decide_transition


def _format_msg(msg: dict[str, Any]) -> str:
    role = str(msg.get("role") or msg.get("kind") or "message").strip().lower()
    text = str(msg.get("text") or msg.get("content") or "").strip()
    return f"[{role}] {text}" if text else ""


def build_portable_handoff(
    messages: list[dict[str, Any]], *, token_cap: int | None = None,
    title: str | None = None, transcript: str | None = None, command_outcomes: list[str] | None = None,
) -> str:
    """Build a portable handoff bounded to [1k, 64k] tokens (default 16k): original request + recent turns + outcomes."""
    cap = default_handoff_cap() if token_cap is None else max(MIN_HANDOFF_TOKENS, min(MAX_HANDOFF_TOKENS, int(token_cap)))
    formatted = [x for m in (messages or []) if isinstance(m, dict) and (x := _format_msg(m))]
    header_parts = ["# Portable Thread Handoff"]
    if title:
        header_parts.append(f"Title: {str(title).strip()}")
    if transcript:
        header_parts.append(f"Transcript: {transcript}")
    header = "\n".join(header_parts) + "\n\n"
    outcomes_block = ""
    if command_outcomes:
        cleaned = [f"- {str(c).strip()}" for c in command_outcomes if str(c).strip()]
        if cleaned:
            outcomes_block = _clip_tokens("\n\n## Command Outcomes\n" + "\n".join(cleaned), max(120, cap // 6))
    budget = max(0, cap - _estimate_tokens(header) - _estimate_tokens(outcomes_block))
    original, rest = "", formatted
    if formatted:
        first_idx = next((i for i, m in enumerate(formatted) if m.startswith("[user]")), 0)
        original = "## Original Request\n" + _clip_tokens(formatted[first_idx], max(120, min(budget // 3, 2000)))
        budget = max(0, budget - _estimate_tokens(original) - 24)
        rest = formatted[first_idx + 1 :]
    recent_rev, omitted = [], 0
    for item in reversed(rest):
        cost = _estimate_tokens(item) + 2
        if cost <= budget:
            recent_rev.append(item)
            budget -= cost
        elif not recent_rev and budget > 40:
            recent_rev.append(_clip_tokens(item, budget - 4))
            budget, omitted = 0, omitted + 1
        else:
            omitted += 1
    sections = [header.rstrip()]
    if original:
        sections.append(original)
    if omitted > 0:
        sections.append(f"({omitted} earlier turn(s) omitted; inspect transcript if needed.)")
    if recent_rev:
        sections.append("## Recent Turns\n" + "\n\n".join(reversed(recent_rev)))
    if outcomes_block:
        sections.append(outcomes_block.strip())
    out = "\n\n".join(sections).strip() + "\n"
    return _clip_tokens(out, cap) if _estimate_tokens(out) > cap else out


class UsageLimitRecoveryWorker:
    """Idempotent usage-limit auto-resume worker (`limit-arm:<pane>:<run>:<resetMs>`, 24h cap)."""

    def __init__(self, max_delay_ms: int = MAX_RECOVERY_DELAY_MS) -> None:
        self.max_delay_ms = int(max_delay_ms)
        self._lock = threading.Lock()
        self._armed: dict[str, dict[str, Any]] = {}
        self._fired: dict[str, None] = {}

    def _mark_fired(self, cid: str) -> None:
        self._fired[cid] = None
        while len(self._fired) > MAX_FIRED:
            self._fired.pop(next(iter(self._fired)))

    @staticmethod
    def command_id(pane_key: str, run_id: str, reset_ms: int) -> str:
        return f"limit-arm:{pane_key}:{run_id}:{int(reset_ms)}"

    @staticmethod
    def resume_id(pane_key: str, run_id: str, reset_ms: int) -> str:
        return f"limit-resume:{pane_key}:{run_id}:{int(reset_ms)}"

    def arm(
        self, pane_key: str, run_id: str, reset_ms: int, *, now_ms: int | None = None, metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        now, target = (int(time.time() * 1000) if now_ms is None else int(now_ms)), int(reset_ms)
        if target <= 0 or (target - now) > self.max_delay_ms:
            return None
        cid = self.command_id(pane_key, run_id, target)
        with self._lock:
            if cid in self._armed:
                return dict(self._armed[cid])
            if cid in self._fired:
                return None
            entry = {"command_id": cid, "resume_id": self.resume_id(pane_key, run_id, target),
                     "pane_key": str(pane_key), "run_id": str(run_id), "reset_ms": target,
                     "armed_ms": now, "metadata": dict(metadata or {})}
            self._armed[cid] = entry
            return dict(entry)

    def due(
        self, now_ms: int | None = None, *, is_archived: Callable[[str], bool] | None = None,
        is_settled: Callable[[str], bool] | None = None,
    ) -> list[dict[str, Any]]:
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        with self._lock:
            snap = list(self._armed.items())
        drop, fire = set(), set()
        for cid, entry in snap:
            pkey = entry["pane_key"]
            try:
                skip = bool((is_archived and is_archived(pkey)) or (is_settled and is_settled(pkey)))
            except Exception:
                skip = False
            if skip:
                drop.add(cid)
            elif now >= entry["reset_ms"]:
                fire.add(cid)
        ready: list[dict[str, Any]] = []
        with self._lock:
            for cid in drop:
                if self._armed.pop(cid, None) is not None:
                    self._mark_fired(cid)
            for cid in fire:
                entry = self._armed.pop(cid, None)
                if entry is not None:
                    self._mark_fired(cid)
                    ready.append(dict(entry))
        return ready

    def disarm(self, pane_key: str) -> int:
        with self._lock:
            cids = [k for k, v in self._armed.items() if v["pane_key"] == pane_key]
            for cid in cids:
                self._armed.pop(cid, None)
            return len(cids)

    def clear(self) -> None:
        with self._lock:
            self._armed.clear()
            self._fired.clear()


RECOVERY = UsageLimitRecoveryWorker()
