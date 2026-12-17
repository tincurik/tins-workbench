"""Bounded local agent loop. Used identically by interactive and batch seats."""
import copy
import json
import os
import threading
import time

from panes import local_bridge as B
from panes import local_tools as T


class Runner:
    def __init__(self, config, cwd, mode="plan", tool_set=None, emit=None, authorize=None, thinking=None):
        self.config, self.cwd, self.mode, self.thinking = config, cwd, mode, thinking
        self.tool_set, self.emit, self.authorize = tool_set, emit or (lambda e: None), authorize
        self.cancelled = threading.Event()
        self.lock = threading.RLock()
        self.client = None

    def stop(self):
        with self.lock:
            self.cancelled.set()
            if self.client:
                self.client.close()

    def run(self, model, messages):
        messages = copy.deepcopy(messages)
        deadline = time.monotonic() + self.config["turn_timeout"]
        usage, models = {}, set()
        specs = T.available(self.mode, self.tool_set) if self.config["tools"] else []
        for round_number in range(self.config["max_tool_rounds"] + 1):
            with self.lock:
                if self.cancelled.is_set():
                    raise B.Cancelled("Local turn stopped")
                if time.monotonic() >= deadline:
                    raise B.LocalError("Local turn timed out")
                if len(json.dumps(messages).encode("utf-8")) > 2 * 1024 * 1024:
                    raise B.LocalError("Local conversation exceeds 2 MiB. Start a new conversation with a summary.")
                self.client = B.Client(self.config, caller=os.environ.get("WB_QWEN_CALLER") or "pane")   # a pane's turn
            response = self.client.complete(model, messages, specs,
                lambda text, thinking: self.emit({"kind": "delta", "text": text, "thinking": thinking}),
                timeout=deadline - time.monotonic(), thinking=self.thinking)
            self.emit({"kind": "completion", **response})
            models.update(response["models"])
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if isinstance(response["usage"].get(key), (int, float)):
                    usage[key] = usage.get(key, 0) + response["usage"][key]
            message = response["message"]
            messages.append(message)
            calls = message.get("tool_calls") or []
            if not calls:
                return {"messages": messages, "response": message.get("content") or "",
                        "usage": usage, "models": sorted(models), "rounds": round_number + 1,
                        "context_tokens": response["usage"].get("total_tokens")}
            if round_number >= self.config["max_tool_rounds"]:
                raise B.LocalError("Local model reached the tool-round limit")
            if not specs:
                raise B.LocalError("Local server requested tools while tools are disabled")
            for call in calls:
                name = call["function"]["name"]
                try:
                    args = json.loads(call["function"]["arguments"])
                except ValueError:
                    args = {"invalid_arguments": call["function"]["arguments"][:1000]}
                self.emit({"kind": "tool", "id": call["id"], "name": name, "input": args})
                allowed = True
                if name == "write_file" and self.mode == "manual":
                    allowed = bool(self.authorize and self.authorize(call, args, deadline))
                with self.lock:
                    if self.cancelled.is_set():
                        raise B.Cancelled("Local turn stopped")
                    if time.monotonic() >= deadline:
                        raise B.LocalError("Local turn timed out")
                    result = (T.result(self.cwd, call, self.mode, self.tool_set) if allowed else
                              {"role": "tool", "tool_call_id": call["id"], "content": "Tool error: permission denied"})
                messages.append(result)
                self.emit({"kind": "tool_result", "id": call["id"], "text": result["content"][:24000],
                           "error": result["content"].startswith("Tool error:")})
        raise B.LocalError("Local turn did not finish")
