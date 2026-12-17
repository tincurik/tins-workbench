"""Small, text-only model router for unattended workspace helpers.

Selection comes from ``workbench.dispatch_seats``.  A helper calls exactly the
selected provider: failures are returned as explicit states and never trigger a
fallback to another (possibly paid) seat.
"""
from dataclasses import dataclass, field
import json
from pathlib import Path
import queue
import sys
import threading
import time
import uuid

_REPO = Path(__file__).resolve().parents[1]
if str(_REPO / "workbench") not in sys.path:
    sys.path.insert(0, str(_REPO / "workbench"))

import dispatch_seats  # noqa: E402


class Unavailable(RuntimeError):
    """The selected provider cannot serve this call on the current host."""


class ProviderTimeout(TimeoutError):
    """The selected provider exceeded the helper's wall timeout."""


@dataclass(frozen=True)
class Reply:
    text: str
    usage: dict = field(default_factory=dict)
    cost_usd: float | None = None
    observed_models: tuple = ()


@dataclass(frozen=True)
class Result:
    status: str
    text: str = ""
    value: object = None
    error: str = ""
    receipt: dict = field(default_factory=dict)

    @property
    def ok(self):
        return self.status == "ok"


@dataclass(frozen=True)
class JSONSchema:
    fields: dict
    choices: dict = field(default_factory=dict)
    allow_extra: bool = True

    def __call__(self, text):
        value = _json_object(text)
        missing = [name for name in self.fields if name not in value]
        if missing:
            raise ValueError("missing fields: " + ", ".join(missing))
        wrong = [name for name, kind in self.fields.items()
                 if not isinstance(value.get(name), kind)]
        if wrong:
            raise ValueError("fields have wrong type: " + ", ".join(wrong))
        if not self.allow_extra:
            extra = sorted(set(value) - set(self.fields))
            if extra:
                raise ValueError("unexpected fields: " + ", ".join(extra))
        for name, allowed in self.choices.items():
            if value.get(name) not in allowed:
                raise ValueError(name + " must be one of: " + ", ".join(sorted(allowed)))
        return value


def _json_object(text):
    decoder = json.JSONDecoder()
    for pos, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[pos:])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError("response contains no valid JSON object")


def _local(selection, prompt, timeout):
    from panes import local_bridge

    client = local_bridge.Client()
    if not client.config["enabled"]:
        raise Unavailable("local provider is disabled in workbench/host.config.json")
    try:
        response = client.complete(selection.model, [{"role": "user", "content": prompt}],
                                   timeout=timeout)
    except local_bridge.Cancelled as exc:
        raise ProviderTimeout(str(exc)) from None
    except local_bridge.LocalError as exc:
        message = str(exc)
        if "timed out" in message.lower():
            raise ProviderTimeout(message) from None
        if "disabled" in message.lower() or "cannot reach" in message.lower():
            raise Unavailable(message) from None
        raise RuntimeError(message) from None
    message = response.get("message") or {}
    text = message.get("content")
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("local provider returned no text")
    return Reply(text.strip(), response.get("usage") or {}, None,
                 tuple(response.get("models") or ()))


def _google(selection, prompt, timeout):
    from panes.gemini_session import Session

    session = Session("helper-" + uuid.uuid4().hex[:12], "workspace", _REPO,
                      name="Workspace helper")
    session.model = "google:" + selection.model.removeprefix("google:")
    session.effort = selection.effort
    session.mode = "plan"
    session.log = session.meta = None
    session.save_meta = lambda: None
    try:
        before = session.total
        session.send(prompt)
        deadline = time.monotonic() + timeout
        while session.busy and time.monotonic() < deadline:
            time.sleep(.05)
        if session.busy:
            session.kill()
            raise ProviderTimeout(f"google helper timed out after {timeout:g}s")
        rows, _, _ = session.tail(before)
        errors = [row.get("text", "") for row in rows if row.get("kind") == "error"]
        if errors:
            message = "; ".join(x for x in errors if x) or "google provider failed"
            if "not found" in message.lower() or "login" in message.lower():
                raise Unavailable(message)
            raise RuntimeError(message)
        text = "\n".join(row.get("text", "") for row in rows if row.get("kind") == "text").strip()
        if not text:
            raise RuntimeError("google provider returned no text")
        result = next((row for row in reversed(rows) if row.get("kind") == "result"), {})
        usage = {"input_tokens": result.get("tok_in", 0),
                 "output_tokens": result.get("tok_out", 0),
                 "cache_read_tokens": result.get("cache_read", 0),
                 "thinking_tokens": result.get("reasoning_out", 0)}
        observed = (session.live_model,) if session.live_model else ()
        return Reply(text, usage, None, observed)
    finally:
        session.close()


DEFAULT_PROVIDERS = {"local": _local, "google": _google}


def _selection(seat, resolver):
    selected = resolver(seat) if isinstance(seat, str) else seat
    for name in ("name", "provider", "model", "effort"):
        if not isinstance(getattr(selected, name, None), str) or not getattr(selected, name).strip():
            raise ValueError("selected seat is missing " + name)
    return selected


def _receipt(selected, elapsed, reply=None):
    usage = dict(reply.usage) if reply else {}
    cost = reply.cost_usd if reply else None
    return {"seat": selected.name, "provider": selected.provider, "model": selected.model,
            "effort": selected.effort, "usage": usage, "cost_usd": cost,
            "cost_known": cost is not None, "observed_models": list(reply.observed_models) if reply else [],
            "duration_seconds": round(elapsed, 3)}


def call(prompt, *, seat="local", schema=None, timeout=120, providers=None, resolver=None):
    """Call one configured seat and return an explicit ``Result``.

    ``providers`` and ``resolver`` are injection seams for offline tests. A
    provider is ``callable(selection, prompt, timeout) -> Reply``. There is no
    fallback list: one selection always means at most one provider call.
    """
    started = time.monotonic()
    if type(timeout) not in (int, float) or not 0 < timeout <= 3600:
        return Result("unavailable", error="timeout must be between 0 and 3600 seconds",
                      receipt={"seat": str(seat), "provider": None, "model": None,
                               "usage": {}, "cost_usd": None, "cost_known": False,
                               "duration_seconds": 0})
    resolver = resolver or dispatch_seats.resolve
    try:
        selected = _selection(seat, resolver)
    except (ValueError, TypeError, AttributeError) as exc:
        return Result("unavailable", error=str(exc), receipt={"seat": str(seat),
                      "provider": None, "model": None, "usage": {}, "cost_usd": None,
                      "cost_known": False, "duration_seconds": round(time.monotonic() - started, 3)})
    provider = (providers or DEFAULT_PROVIDERS).get(selected.provider)
    if provider is None:
        return Result("unavailable", error="no helper transport for provider " + selected.provider,
                      receipt=_receipt(selected, time.monotonic() - started))

    answer = queue.Queue(maxsize=1)

    def invoke():
        try:
            answer.put((True, provider(selected, prompt, timeout)))
        except Exception as exc:  # transfer provider failure to the owning thread
            answer.put((False, exc))

    worker = threading.Thread(target=invoke, daemon=True, name="helper-seat-" + selected.provider)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        return Result("timeout", error=f"{selected.provider} helper timed out after {timeout:g}s",
                      receipt=_receipt(selected, time.monotonic() - started))
    try:
        ok, payload = answer.get_nowait()
    except queue.Empty:
        return Result("error", error="provider exited without a result",
                      receipt=_receipt(selected, time.monotonic() - started))
    if not ok:
        status = "timeout" if isinstance(payload, (ProviderTimeout, TimeoutError)) else (
            "unavailable" if isinstance(payload, Unavailable) else "error")
        return Result(status, error=f"{type(payload).__name__}: {payload}",
                      receipt=_receipt(selected, time.monotonic() - started))
    reply = payload if isinstance(payload, Reply) else Reply(str(payload))
    receipt = _receipt(selected, time.monotonic() - started, reply)
    observed = set(reply.observed_models)
    if not observed:
        return Result("error", text=reply.text, error="provider model unverified", receipt=receipt)
    if selection_model(selected.model) not in {selection_model(x) for x in observed}:
        return Result("error", text=reply.text, error="provider reported a different model", receipt=receipt)
    try:
        value = schema(reply.text) if schema else reply.text
    except Exception as exc:
        return Result("invalid_output", text=reply.text,
                      error=f"{type(exc).__name__}: {exc}", receipt=receipt)
    return Result("ok", text=reply.text, value=value, receipt=receipt)


def selection_model(model):
    return str(model).removeprefix("google:").removesuffix("[1m]")
