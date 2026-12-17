"""Normalize provider histories to dialogue plus structured, non-dialogue records.

Claude/Codex keep their historical IDs. Workbench sources use google-<sid> or
local-<sid>; pane keys and replay cursors are not conversation identities.
Traversal opts into Claude-shaped tool blocks without changing archive records.
"""
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

INJECTED = ("<recommended_plugins>", "<environment_context>", "<user_instructions>",
            "# AGENTS.md instructions", "[Workbench session]", "[Reading Bridge]", "[Board]",
            "[Workbench role]")


def session_id(path):
    meta = workbench_meta(path)
    if meta:
        return source_id(meta)
    stem = Path(path).stem
    match = re.match(r"(?:\d{4}-\d\d-\d\d-|unknown-date-)?((?:google|local|anthropic|openai)-.+)$", stem)
    if match:
        return match.group(1)
    match = re.search(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$", stem, re.I)
    return match.group(1) if match else stem


def _arguments(value):
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return {}
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except ValueError:
        return {"raw": value}


def _message(provider, role, content, row, **extra):
    return {"timestamp": row.get("timestamp", ""), "provider": provider,
            "type": role, "message": {"role": role, "content": content}, **extra}


def _text_message(provider, role, content, row):
    parts, board, work_role = [], False, ""
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict) or block.get("type") not in ("input_text", "output_text", "text"):
            continue
        text = block.get("text", "")
        if not isinstance(text, str):
            continue
        if role == "user":
            board |= text.startswith("[Board]")
            if text.startswith("[Workbench role]"):
                work_role = text.split("]", 1)[1].strip().split(".", 1)[0]
            if text.lstrip().startswith(INJECTED):
                continue
        if text.strip():
            parts.append({"type": "text", "text": text})
    if not parts:
        return None
    return _message(provider, role, parts, row, board=board, workbench_role=work_role,
                    promptId=row.get("id") or row.get("promptId") or row.get("timestamp", ""))


def _openai_message(row, provider):
    """OpenAI-compatible message, including saved local-model histories."""
    role = row.get("role")
    if role == "tool":
        return _message(provider, "user", [{"type": "tool_result",
                         "tool_use_id": row.get("tool_call_id") or row.get("id"),
                         "content": row.get("content", ""),
                         "is_error": bool(row.get("error") or row.get("is_error"))}], row)
    if role not in ("user", "assistant"):
        return None
    calls = []
    for call in row.get("tool_calls") or []:
        fn = call.get("function") or {}
        calls.append({"type": "tool_use", "id": call.get("id"), "name": fn.get("name"),
                      "input": _arguments(fn.get("arguments"))})
    if calls:
        return _message(provider, "assistant", calls, row)
    return _text_message(provider, role, row.get("content", ""), row)


def _archive_tool_message(row):
    """Expose retained tools to traversal while keeping their archive provenance."""
    kind = row.get("type")
    if kind not in ("tool", "tool_result"):
        return row
    if kind == "tool":
        role = "assistant"
        block = {"type": "tool_use", "id": row.get("callId"),
                 "name": row.get("name"), "input": _arguments(row.get("input"))}
    else:
        role = "user"
        block = {"type": "tool_result", "tool_use_id": row.get("callId"),
                 "content": row.get("text", ""),
                 "is_error": bool(row.get("error") or row.get("is_error"))}
    return dict(row, type=role, message={"role": role, "content": [block]})


def normalize(row, provider=None, include_tool_events=False):
    """Return one canonical record, or ``None`` for duplicate/non-content events.

    Codex tool calls/results and the message view of retained Workbench tools
    are opt-in so existing transcript consumers keep their metadata behavior.
    """
    if not isinstance(row, dict):
        return None
    kind = row.get("type")
    payload = row.get("payload") or {}
    provider = provider or row.get("provider")

    if kind in ("tool", "tool_result"):
        return _archive_tool_message(row) if include_tool_events else row

    # Native Claude records already use the canonical block schema. Add the
    # provider without changing their other fields.
    if kind in ("user", "assistant") and isinstance(row.get("message"), dict):
        out = dict(row)
        out.setdefault("provider", provider or "anthropic")
        return out

    # Native Codex rollout rows. event_msg copies are intentionally omitted.
    if kind in ("session_meta", "turn_context", "response_item", "event_msg",
                "token_usage_record", "world_state", "compacted"):
        if not isinstance(payload, dict):
            return None
        provider = "openai"
        base = {"timestamp": row.get("timestamp", ""), "provider": provider}
        if kind in ("session_meta", "turn_context"):
            return dict(base, type="metadata", cwd=payload.get("cwd", ""),
                        session_id=payload.get("id") or payload.get("session_id"))
        if kind != "response_item":
            return None
        ptype = payload.get("type")
        if ptype == "message" and payload.get("role") in ("user", "assistant"):
            if payload.get("channel") in ("analysis", "reasoning"):
                return None
            source = dict(row, id=payload.get("id"))
            return _text_message(provider, payload["role"], payload.get("content"), source)
        if ptype in ("function_call", "custom_tool_call", "tool_call"):
            if not include_tool_events:
                return None
            block = {"type": "tool_use", "id": payload.get("call_id") or payload.get("id"),
                     "name": payload.get("name"),
                     "input": _arguments(payload.get("arguments", payload.get("input")))}
            return _message(provider, "assistant", [block], row)
        if ptype in ("function_call_output", "custom_tool_call_output", "tool_call_output"):
            if not include_tool_events:
                return None
            output = payload.get("output", "")
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False)
            block = {"type": "tool_result", "tool_use_id": payload.get("call_id") or payload.get("id"),
                     "content": output, "is_error": bool(payload.get("is_error") or payload.get("error"))}
            return _message(provider, "user", [block], row)
        return None

    # Workbench's durable provider-neutral event stream (Google/local). This
    # also accepts the names used by local_runner directly.
    event_kind = row.get("kind") or row.get("event")
    if event_kind in ("user", "text"):
        role = "user" if event_kind == "user" else "assistant"
        return _text_message(provider or "local", role, row.get("text", ""), row)
    if event_kind in ("tool", "tool_call"):
        block = {"type": "tool_use", "id": row.get("id") or row.get("call_id"),
                 "name": row.get("name") or row.get("tool"),
                 "input": _arguments(row.get("input", row.get("arguments")))}
        return _message(provider or "local", "assistant", [block], row)
    if event_kind in ("tool_result", "tool_output"):
        block = {"type": "tool_result", "tool_use_id": row.get("id") or row.get("call_id"),
                 "content": row.get("text", row.get("output", "")),
                 "is_error": bool(row.get("error") or row.get("is_error"))}
        return _message(provider or "local", "user", [block], row)

    # Gemini API content records.
    if "parts" in row and row.get("role") in ("user", "model"):
        role = "assistant" if row["role"] == "model" else "user"
        blocks = []
        for part in row.get("parts") or []:
            call = part.get("functionCall") or part.get("function_call")
            response = part.get("functionResponse") or part.get("function_response")
            if call:
                blocks.append({"type": "tool_use", "id": call.get("id") or call.get("call_id"),
                               "name": call.get("name"), "input": _arguments(call.get("args"))})
            elif response:
                value = response.get("response", response.get("output", ""))
                blocks.append({"type": "tool_result", "tool_use_id": response.get("id") or response.get("call_id"),
                               "content": value if isinstance(value, str) else json.dumps(value, ensure_ascii=False),
                               "is_error": bool(response.get("error"))})
            elif part.get("text", "").strip():
                blocks.append({"type": "text", "text": part["text"]})
        if blocks:
            return _message(provider or "google", role, blocks, row)
        return None

    if row.get("role"):
        return _openai_message(row, provider or "local")
    return row


def _raw_rows(path):
    path = Path(path)
    # Local histories are one JSON document whose messages are the canonical
    # durable conversation. JSONL remains streamed line by line.
    if path.suffix.lower() == ".json":
        try:
            doc = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            return
        if isinstance(doc, dict) and isinstance(doc.get("messages"), list):
            provider = doc.get("provider", "local")
            for message in doc["messages"]:
                if isinstance(message, dict):
                    yield message, provider
            return
        if isinstance(doc, list):
            for row in doc:
                if isinstance(row, dict):
                    yield row, None
            return
        if isinstance(doc, dict):
            yield doc, None
        return
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                yield json.loads(line), None
            except (ValueError, TypeError):
                continue


def records(path, *, include_tool_events=False):
    meta = workbench_meta(path)
    if meta:
        events = meta.get("events", []) if Path(path).suffix == ".json" else jsonl(path)
        if Path(path).suffix == ".json" and not isinstance(events, list):
            events = []
        for row in workbench_records(meta, events):
            yield _archive_tool_message(row) if include_tool_events else row
        return
    provider = None
    seen = set()
    for raw, hint in _raw_rows(path):
        row = normalize(raw, hint or provider, include_tool_events=include_tool_events)
        if row is None:
            continue
        if row.get("provider"):
            provider = row["provider"]
        # A resumed Claude session re-writes its history into the same file with the same
        # uuids; the replay must not be read (and rendered) a second time.
        uid = row.get("uuid")
        if uid and row.get("type") in ("user", "assistant"):
            if uid in seen:
                continue
            seen.add(uid)
        yield row


def jsonl(path):
    """A corrupt/truncated line must not hide other retained records."""
    with Path(path).open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(row, dict):
                yield row


def workbench_meta(path):
    path = Path(path)
    sidecar = path if path.suffix == ".json" else path.with_suffix(".meta.json")
    try:
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if (not isinstance(meta, dict) or meta.get("provider") not in ("google", "local")
            or not isinstance(meta.get("sid"), str) or not meta["sid"]):
        return {}
    return meta


def source_id(meta):
    # cid is agy's durable conversation ID; sid initially holds a provisional UUID.
    sid = (meta.get("cid") if meta["provider"] == "google" else "") or meta["sid"]
    sid = str(sid)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
        sid = hashlib.sha256(sid.encode()).hexdigest()
    return meta["provider"] + "-" + sid


def timestamp(value):
    try:
        if isinstance(value, (float, int)) and not isinstance(value, bool):
            date = datetime.fromtimestamp(value, timezone.utc)
        elif isinstance(value, str) and value:
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is None:
                return ""  # an unknown timezone is not evidence of UTC
        else:
            return ""
        return date.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):
        return ""


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(b["text"] for b in value if isinstance(b, dict)
                         and b.get("type") in ("text", "input_text", "output_text")
                         and isinstance(b.get("text"), str))
    return ""


def _attachments(event):
    items = event.get("shots") or event.get("attachments") or []
    if not isinstance(items, list):
        items = []
    content = event.get("content")
    if isinstance(content, list):
        items = [*items, *(b for b in content if isinstance(b, dict)
                          and b.get("type") in ("image", "image_url", "input_image", "file"))]
    # Preserve references and descriptive metadata, never inline image bytes.
    return [{k: a[k] for k in ("id", "name", "path", "url", "mime", "media_type", "type") if k in a}
            for a in items if isinstance(a, dict)]


def _event_turns(events):
    turns, turn, seen = [], None, set()
    for event in events:
        if not isinstance(event, dict) or event.get("ephemeral") or event.get("parent"):
            continue
        # i resets on restore; include time and payload to avoid dropping later turns.
        identity = _digest(event)
        identified = "i" in event and ("t" in event or "timestamp" in event)
        if identified and identity in seen:
            continue
        if identified:
            seen.add(identity)
        kind = event.get("kind")
        if kind == "user":
            turn = {"user": event, "events": [], "status": "incomplete"}
            turns.append(turn)
        elif turn is not None:
            turn["events"].append(event)
            if kind == "result":
                turn["status"] = ("interrupted" if event.get("interrupted") else
                                  "failed" if event.get("is_error") else "completed")
    return turns


def _message_turns(messages):
    turns, turn = [], None
    for msg in messages if isinstance(messages, list) else []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            turn = {"user": dict(msg, text=_text(msg.get("content"))),
                    "events": [], "status": "completed", "ordinal": len(turns) + 1}
            turns.append(turn)
        elif turn is not None and role == "assistant":
            if msg.get("channel") not in ("analysis", "reasoning"):
                text = _text(msg.get("content"))
                if text:
                    turn["events"].append({"kind": "text", "text": text})
            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                    continue
                fn = call["function"]
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        pass
                turn["events"].append({"kind": "tool", "id": call.get("id"),
                                       "name": fn.get("name"), "input": args})
        elif turn is not None and role == "tool":
            turn["events"].append({"kind": "tool_result", "id": msg.get("tool_call_id"),
                                   "text": msg.get("content"),
                                   **{k: msg[k] for k in ("error", "is_error") if k in msg}})
    return turns


def _local_turns(meta, events):
    saved = _message_turns(meta.get("messages"))
    # The event ring is a suffix and contains failed attempts absent from messages.
    # Match backwards by successful prompt occurrence, not by text globally.
    cursor = len(saved) - 1
    extras = []
    for turn in reversed(events):
        match = None
        if turn["status"] == "completed":
            match = next((i for i in range(cursor, -1, -1)
                          if saved[i]["user"]["text"] == turn["user"].get("text")), None)
        if match is None:
            turn["after_message"] = cursor + 1
            extras.append(turn)
        else:
            saved[match]["user"].update(turn["user"])
            saved[match]["timestamp"] = next((e.get("t") or e.get("timestamp")
                                               for e in reversed(turn["events"])
                                               if e.get("kind") == "text"), None)
            for event in turn["events"]:
                if event.get("kind") in ("result", "notice", "error"):
                    saved[match]["events"].append(event)
                elif event.get("kind") in ("tool", "tool_result"):
                    for retained in saved[match]["events"]:
                        if (retained.get("kind"), retained.get("id")) == (event["kind"], event.get("id")):
                            retained.update({k: event[k] for k in ("t", "timestamp", "error", "is_error") if k in event})
            cursor = match - 1
    counts = {}
    for turn in reversed(extras):
        # resume() rewrites replay timestamps/cursors. Failed attempts have no
        # message ordinal, so anchor their occurrence between successful turns.
        key = _digest([turn["after_message"], turn["user"].get("text", ""),
                       [{k: v for k, v in e.items() if k not in ("i", "t", "timestamp")}
                        for e in turn["events"]]])
        counts[key] = counts.get(key, 0) + 1
        turn["attempt"] = key + "-" + str(counts[key])
    return saved + list(reversed(extras))


def _turn_records(meta, turn, position):
    sid, user = source_id(meta), turn["user"]
    stamp = timestamp(user.get("timestamp") or user.get("t"))
    native = user.get("turn_id") or user.get("turnId")
    identity = ("message-" + str(turn["ordinal"]) if "ordinal" in turn else
                str(native) if native else _digest([stamp, user.get("text", ""),
                                                   _attachments(user), position if not stamp else None]))
    tid = sid + "/" + identity
    base = {"provider": meta["provider"], "sessionId": sid, "source_id": sid,
            "turnId": tid, "timestamp": stamp, "status": turn["status"]}
    if stamp:
        base["eventId"] = sid + "/" + _digest([stamp, user.get("text", ""), _attachments(user)])
    if "ordinal" in turn:
        base["messageId"] = sid + "/message-" + str(turn["ordinal"])
    if "attempt" in turn:
        base["attemptId"] = sid + "/attempt-" + turn["attempt"]
    attachments = _attachments(user)
    text = _text(user.get("text") or user.get("content"))
    row = dict(base, type="user", promptId=tid,
               message={"role": "user", "content": [{"type": "text", "text": text}]})
    if attachments:
        row["attachments"] = attachments
    yield row
    texts, partial, answer_stamp, tools = [], "", stamp, []
    for event in turn["events"]:
        if event.get("channel") in ("analysis", "reasoning"):
            continue
        kind = event.get("kind")
        ts = timestamp(event.get("timestamp") or event.get("t")) or stamp
        if kind in ("delta", "partial"):
            # Only explicit visible text; thinking/reasoning fields never enter dialogue.
            part = _text(event.get("text"))
            partial = part if kind == "partial" else partial + part
            answer_stamp = ts
        elif kind == "text":
            texts.append(_text(event.get("text")))
            partial, answer_stamp = "", ts
        elif kind == "result":
            response = _text(event.get("response"))
            if response and not texts:
                partial, answer_stamp = response, ts
            tools.append(dict(base, type="turn_result", timestamp=ts,
                              result={k: v for k, v in event.items()
                                      if k not in ("kind", "i", "t", "timestamp", "response")}))
        elif kind in ("tool", "tool_result", "notice", "error"):
            tool = dict(base, type=kind, timestamp=ts)
            if kind in ("tool", "tool_result"):
                call = str(event.get("id") or event.get("tool_call_id") or _digest(event))
                tool.update(callId=call, toolRef=tid + "/tool/" + call)
            for key in ("name", "input", "text", "error", "is_error", "unsent"):
                if key in event:
                    tool[key] = event[key]
            tools.append(tool)
    if partial:
        texts.append(partial)
    text = "\n\n".join(t for t in texts if t.strip())
    if text:
        yield dict(base, type="assistant", timestamp=timestamp(turn.get("timestamp")) or answer_stamp,
                   message={"role": "assistant", "content": [{"type": "text", "text": text}]})
    yield from tools


def workbench_records(meta, events):
    sid = source_id(meta)
    yield {"type": "metadata", "provider": meta["provider"], "sessionId": sid,
           "source_id": sid, "native_session_id": (meta.get("cid") or meta["sid"]),
           "cwd": meta.get("cwd", ""), "timestamp": timestamp(meta.get("created")),
           "workbench_role": meta.get("role", ""), "format": "workbench-transcript-v1"}
    turns = _event_turns(events)
    if meta["provider"] == "local":
        turns = _local_turns(meta, turns)
    turns.sort(key=lambda t: timestamp(t["user"].get("timestamp") or t["user"].get("t")))
    for i, turn in enumerate(turns):
        yield from _turn_records(meta, turn, i)


def rekey(stream, sid):
    """Keep the first archive identity when agy assigns its conversation ID."""
    for row in stream:
        row = dict(row)
        old = row.get("sessionId", "")
        row.update(sessionId=sid, source_id=sid)
        for key in ("turnId", "promptId", "eventId", "messageId", "attemptId", "toolRef"):
            if old and str(row.get(key, "")).startswith(old + "/"):
                row[key] = sid + row[key][len(old):]
        yield row


def merge_records(streams):
    """Merge retained exports and resumed copies without conflating equal answers."""
    meta, turns, aliases = {}, {}, {}
    for stream in streams:
        groups = {}
        for row in stream:
            if row.get("type") == "metadata":
                meta.update({k: v for k, v in row.items() if v not in (None, "")})
            elif row.get("turnId"):
                groups.setdefault(row["turnId"], []).append(row)
        for tid, group in groups.items():
            canonical = next((aliases[group[0][key]] for key in ("messageId", "eventId", "attemptId")
                              if group[0].get(key) in aliases), tid)
            for key in ("messageId", "eventId", "attemptId"):
                if group[0].get(key):
                    aliases[group[0][key]] = canonical
            if canonical != tid:
                for row in group:
                    row["turnId"] = canonical
                    if "promptId" in row:
                        row["promptId"] = canonical
                    if "toolRef" in row:
                        row["toolRef"] = canonical + "/tool/" + row["callId"]
                tid = canonical
            old = turns.get(tid)
            # A replay suffix or in-flight view must not erase a completed turn.
            if old and old[0].get("status") == "completed" and group[0].get("status") != "completed":
                continue
            if old:
                for row in group:
                    prior = next((r for r in old if r["type"] == row["type"]
                                  and r.get("toolRef") == row.get("toolRef")), {})
                    if prior.get("timestamp"):
                        row["timestamp"] = prior["timestamp"]
                    if row["type"] == "assistant" and prior.get("status") == "completed":
                        old_text = _text(prior.get("message", {}).get("content"))
                        new_text = _text(row.get("message", {}).get("content"))
                        if new_text and new_text in old_text:
                            row["message"] = prior["message"]
                # Keep structured evidence omitted from a bounded replay/snapshot.
                keys = {(r["type"], r.get("toolRef")) for r in group}
                group.extend(r for r in old if (r["type"], r.get("toolRef")) not in keys)
            turns[tid] = group
    if meta:
        yield meta
    for group in sorted(turns.values(), key=lambda g: g[0].get("timestamp", "")):
        yield from group
