"""OpenAI-compatible HTTP transport, shared by Agent cells and batch seats.

No SDK or provider account required. Only a host-configured URL is contacted;
browser requests cannot supply one. Credentials never enter model rows/events.
"""
import http.client
import json
import os
import socket
import threading
import time
from urllib.parse import urlsplit

import host_config
from panes._live import keep

MAX_RESPONSE = 4 * 1024 * 1024


class LocalError(RuntimeError):
    pass


class Cancelled(LocalError):
    pass


def settings():
    return host_config.load()["local"]


class Client:
    def __init__(self, config=None, caller=None):
        self.config = dict(settings() if config is None else config)
        # who is asking (tools/local_qwen/ondemand/gate.py serves only the owner's panes, gists, gpuq jobs and guarded checks;
        # an unlabelled request, e.g. a background helper, is refused there: 23-10-2026)
        self.caller = caller or os.environ.get("WB_QWEN_CALLER") or "workbench"
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.connection = None
        self.response = None
        self.timed_out = False

    def close(self):
        self.cancelled.set()
        with self.lock:
            conn, response = self.connection, self.response
            # HTTP/1.0 moves socket ownership to the response after headers.
            sock = conn.sock if conn else None
            if sock is None and response is not None:
                sock = getattr(getattr(response.fp, "raw", None), "_sock", None)
            if sock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                # On Windows shutdown alone does not wake a blocked buffered
                # HTTP read. Close the owned fd, bypassing makefile's IO refs.
                try:
                    fd = sock.detach()
                    if fd >= 0:
                        socket.close(fd)
                except OSError:
                    pass
            if conn:
                conn.close()

    def _check(self):
        if self.timed_out:
            raise LocalError("Local model request timed out")
        if self.cancelled.is_set():
            raise Cancelled("Local model request stopped")

    def _timeout(self):
        self.timed_out = True
        self.close()

    def _request(self, route, body=None, timeout=None):
        self._check()
        cfg = self.config
        if not cfg["enabled"]:
            raise LocalError("Local provider is disabled. Set local.enabled in workbench/host.config.json.")
        url = urlsplit(cfg["base_url"])
        cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        conn = cls(url.hostname, url.port, timeout=timeout or cfg["connect_timeout"])
        headers = {"Accept": "text/event-stream" if body is not None else "application/json",
                   "X-Qwen-Caller": self.caller}
        key = os.environ.get(cfg["api_key_env"], "")
        if key:
            headers["Authorization"] = "Bearer " + key
        raw = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        try:
            with self.lock:
                self._check()
                self.connection = conn
            conn.request("POST" if body is not None else "GET",
                         url.path.rstrip("/") + route, body=raw, headers=headers)
            if conn.sock:
                conn.sock.settimeout(timeout or cfg["read_timeout"])
            response = conn.getresponse()
            with self.lock:
                self.response = response
                self._check()
            if response.status != 200:
                detail = response.read(4096).decode("utf-8", "replace")
                if key:
                    detail = detail.replace(key, "[redacted]")
                raise LocalError(f"Local server HTTP {response.status}: {detail[:1000]}")
            return response
        except (OSError, http.client.HTTPException) as exc:
            self._check()
            raise LocalError("Cannot reach local model server at " + cfg["base_url"] +
                             ". Start it or check local.base_url. (" + type(exc).__name__ + ")") from None

    def models(self):
        timer = threading.Timer(min(5, self.config["turn_timeout"]), self._timeout)
        timer.daemon = True
        timer.start()
        try:
            response = self._request("/models", timeout=min(2, self.config["connect_timeout"]))
            blob = response.read(MAX_RESPONSE + 1)
            self._check()
            if len(blob) > MAX_RESPONSE:
                raise LocalError("Local model catalogue is too large")
            data = json.loads(blob)
            rows = data.get("data") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise LocalError("Local /models response has no data list")
            return [r["id"] for r in rows if isinstance(r, dict) and
                    isinstance(r.get("id"), str) and 0 < len(r["id"]) <= 256][:200]
        except (ValueError, OSError, http.client.HTTPException) as exc:
            raise LocalError("Invalid local model catalogue: " + type(exc).__name__) from None
        finally:
            timer.cancel()
            self.close()

    def complete(self, model, messages, tools=None, on_delta=None, timeout=None, thinking=None):
        """Stream one completion; fragmented function arguments are assembled here.
        `thinking` True/False sets the model's chat-template switch (Qwen enable_thinking: off = no reasoning
        tokens at all); None leaves the server's default."""
        cfg = self.config
        body = {"model": model, "messages": messages, "stream": True,
                "max_tokens": cfg["max_tokens"]}
        if thinking is not None:
            body["chat_template_kwargs"] = {"enable_thinking": bool(thinking)}
        if cfg["stream_usage"]:
            body["stream_options"] = {"include_usage": True}
        if tools:
            body.update(tools=tools, tool_choice="auto")
        text, thinking, calls, usage, models = [], [], {}, {}, set()
        finish = None
        started, first_token = time.monotonic(), None
        timer = threading.Timer(timeout or cfg["turn_timeout"], self._timeout)
        timer.daemon = True
        timer.start()

        def ingest(obj):
            nonlocal finish, usage, first_token
            if not isinstance(obj, dict):
                raise LocalError("Invalid local completion object")
            if obj.get("error"):
                detail = str(obj["error"])
                key = os.environ.get(cfg["api_key_env"], "")
                if key:
                    detail = detail.replace(key, "[redacted]")
                raise LocalError("Local stream error: " + detail[:1000])
            if obj.get("model"):
                models.add(str(obj["model"]))
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            for choice in obj.get("choices") or []:
                if choice.get("index", 0) != 0:
                    continue
                delta = choice.get("delta") or choice.get("message") or {}
                content = delta.get("content") or ""
                reason = delta.get("reasoning_content") or delta.get("reasoning") or ""
                if not isinstance(content, str) or not isinstance(reason, str):
                    raise LocalError("Local provider supports text chat only")
                if content or reason:
                    if first_token is None:
                        first_token = time.monotonic() - started
                    text.append(content)
                    thinking.append(reason)
                    if on_delta:
                        on_delta(content, reason)
                for pos, fragment in enumerate(delta.get("tool_calls") or []):
                    idx = fragment.get("index", pos)
                    if type(idx) is not int or not 0 <= idx < 32:
                        raise LocalError("Invalid tool call index")
                    call = calls.setdefault(idx, {"id": "", "type": "function",
                                                  "function": {"name": "", "arguments": ""}})
                    if fragment.get("id"):
                        call["id"] = fragment["id"]
                    fn = fragment.get("function") or {}
                    for key in ("name", "arguments"):
                        call["function"][key] += fn.get(key) or ""
                if choice.get("finish_reason") is not None:
                    finish = choice["finish_reason"]

        try:
            response = self._request("/chat/completions", body)
            if "application/json" in response.getheader("Content-Type", ""):
                blob = response.read(MAX_RESPONSE + 1)
                if len(blob) > MAX_RESPONSE:
                    raise LocalError("Local completion exceeded the response limit")
                ingest(json.loads(blob))
            else:
                data, size = [], 0
                while True:
                    self._check()
                    line = response.readline(131073)
                    size += len(line)
                    if len(line) > 131072 or size > MAX_RESPONSE:
                        raise LocalError("Local stream exceeded the response limit")
                    if not line:
                        break
                    line = line.decode("utf-8").rstrip("\r\n")
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip(" "))
                    elif not line and data:
                        payload = "\n".join(data)
                        data = []
                        if payload == "[DONE]":
                            break
                        ingest(json.loads(payload))
                if data and "\n".join(data) != "[DONE]":
                    ingest(json.loads("\n".join(data)))
            self._check()
            if finish not in ("stop", "tool_calls"):
                raise LocalError("Local completion " + ("was cut off (max_tokens/context limit)" if finish == "length"
                                 else "ended without successful completion: " + str(finish)))
            if calls and finish != "tool_calls":
                raise LocalError("Local server returned unfinished tool calls")
            if finish == "tool_calls" and not calls:
                raise LocalError("Local server omitted its tool calls")
            message = {"role": "assistant", "content": "".join(text) or None}
            if thinking and any(thinking):
                message["reasoning_content"] = "".join(thinking)
            if calls:
                ordered = [calls[i] for i in sorted(calls)]
                if any(not c["id"] or not c["function"]["name"] for c in ordered):
                    raise LocalError("Local server returned a tool without an ID or name")
                if len({c["id"] for c in ordered}) != len(ordered):
                    raise LocalError("Local server returned duplicate tool call IDs")
                message["tool_calls"] = ordered
            return {"message": message, "usage": usage, "models": sorted(models),
                    "finish_reason": finish, "elapsed": time.monotonic() - started,
                    "first_token": first_token}
        except (OSError, http.client.HTTPException) as exc:
            self._check()
            raise LocalError("Local model stream disconnected (" + type(exc).__name__ + ")") from None
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            raise LocalError("Invalid local model stream (" + type(exc).__name__ + ")") from None
        finally:
            timer.cancel()
            with self.lock:
                if self.connection:
                    self.connection.close()
                if self.response:
                    self.response.close()
                self.connection = self.response = None


_cache = keep(globals(), "_cache", lambda: {"key": None, "at": 0, "models": [], "error": None, "checking": False})
_cache_lock = keep(globals(), "_cache_lock", threading.Lock)


def gate_status(cfg=None):
    """The on-demand gate's status for the configured server (tools/local_qwen/ondemand/gate.py): {'loaded', 'loading',
    'refused', 'idle_limit_s', ...}, or None when the server has no gate (another host, an always-on server) or does not
    answer. Only the gate's own route is asked, so this never loads the model."""
    cfg = cfg or settings()
    if not cfg.get("enabled"):
        return None
    url = urlsplit(cfg["base_url"])
    if url.hostname not in ("127.0.0.1", "localhost", "::1"):
        return None
    try:
        conn = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=1.5)
        try:
            conn.request("GET", "/__gate/status")
            resp = conn.getresponse()
            blob = resp.read(64 * 1024)
        finally:
            conn.close()
        data = json.loads(blob) if resp.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    return data if isinstance(data, dict) and "loaded" in data else None


def model_row(model, cfg):
    return {"value": "local:" + model, "model": model, "provider": "local",
            "displayName": model + " (local)", "description": "",
            "supportsEffort": False, "supportedEffortLevels": [], "defaultEffort": None,
            "inputModalities": ["text"], "context_window": cfg["context_window"]}


def model_catalogue(refresh=False):
    cfg = settings()
    if not cfg["enabled"]:
        return []
    key = json.dumps(cfg, sort_keys=True)

    def fetch():
        try:
            models, error = Client(cfg).models(), None
        except LocalError as exc:
            models, error = [], str(exc)
        with _cache_lock:
            if _cache["key"] == key:
                _cache.update(models=models, error=error, at=time.monotonic(), checking=False)

    with _cache_lock:
        if _cache["key"] != key:
            _cache.update(key=key, at=0, models=[], error=None, checking=False)
        start = not _cache["checking"] and (refresh or time.monotonic() - _cache["at"] > 15)
        if start:
            _cache["checking"] = True
    if start:
        if refresh:
            fetch()
        else:
            threading.Thread(target=fetch, daemon=True).start()
    with _cache_lock:
        models = list(dict.fromkeys([cfg["model"], *_cache["models"]]))
    return [model_row(m, cfg) for m in models]


def status():
    with _cache_lock:
        return {"error": _cache["error"], "checking": _cache["checking"]}
