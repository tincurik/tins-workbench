"""Small, bounded workspace tools. No shell, network fetch or external paths."""
import json
from pathlib import Path

MAX_FILE = 128 * 1024
SKIP = {".git", ".venv", "node_modules", "__pycache__", ".workbench", ".scratch-home", ".local-llm-test"}


def schema(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties,
                           "required": required, "additionalProperties": False}}}


STRING = {"type": "string"}
TOOLS = [
    schema("read_file", "Read a UTF-8 file inside this project (maximum 128 KiB).",
           {"path": STRING}, ["path"]),
    schema("list_files", "List up to 200 entries of a project directory.",
           {"path": STRING}, ["path"]),
    schema("search_files", "Find literal text in UTF-8 files under a directory; bounded to 500 files and 100 matches.",
           {"path": STRING, "text": STRING}, ["path", "text"]),
    schema("write_file", "Create or replace a UTF-8 file inside this project (maximum 128 KiB).",
           {"path": STRING, "content": STRING}, ["path", "content"]),
]


def available(mode="plan", tool_set=None):
    names = {"Read": "read_file", "Glob": "list_files", "Grep": "search_files", "Write": "write_file"}
    allowed = None if tool_set is None else {names.get(n, n) for n in tool_set}
    return [t for t in TOOLS if (mode != "plan" or t["function"]["name"] != "write_file")
            and (allowed is None or t["function"]["name"] in allowed)]


def target(cwd, value):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("path must be a nonempty project-relative path")
    root = Path(cwd).resolve()
    path = (root / value).resolve()
    if path != root and root not in path.parents:
        raise ValueError("path escapes the project")
    parts = {part.casefold() for part in path.relative_to(root).parts}
    if SKIP & parts or any(part.startswith(".venv-") for part in parts):
        raise ValueError("internal/cache directory is not available to local tools")
    if path.name.casefold() in {"host.config.json", ".remote-token"} or path.suffix.casefold() in {".key", ".pem"} or path.name.casefold().startswith(".env"):
        raise ValueError("credential/config files are not available to local tools")
    return path


def execute(cwd, name, arguments, mode="plan", tool_set=None):
    allowed = {t["function"]["name"] for t in available(mode, tool_set)}
    if name not in allowed:
        raise ValueError("tool is not allowed in this mode: " + name)
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be an object")
    expected = {"path", "content"} if name == "write_file" else {"path", "text"} if name == "search_files" else {"path"}
    if set(arguments) != expected or any(not isinstance(v, str) for v in arguments.values()):
        raise ValueError("invalid arguments for " + name)
    path = target(cwd, arguments["path"])
    if name == "read_file":
        with path.open("rb") as stream:
            raw = stream.read(MAX_FILE + 1)
        if len(raw) > MAX_FILE:
            raise ValueError("file exceeds 128 KiB; narrow the input")
        return raw.decode("utf-8")
    if name == "write_file":
        raw = arguments["content"].encode("utf-8")
        if len(raw) > MAX_FILE:
            raise ValueError("file exceeds 128 KiB")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return "Wrote " + arguments["path"] + f" ({len(raw)} bytes)"
    if not path.is_dir():
        raise ValueError("path must be a directory")
    if name == "list_files":
        rows = []
        for child in path.iterdir():
            try:
                target(cwd, str(child))
            except ValueError:
                continue
            rows.append(child.name + ("/" if child.is_dir() else ""))
            if len(rows) >= 200:
                rows.append("[limited to 200 entries]")
                break
        return "\n".join(sorted(rows))
    needle = arguments["text"]
    if not needle:
        raise ValueError("search text must not be empty")
    pending, rows, checked, entries = [path], [], 0, 0
    while pending and checked < 500 and entries < 2000:
        for child in pending.pop().iterdir():
            entries += 1
            if entries > 2000:
                break
            try:
                target(cwd, str(child))
                if child.is_symlink():
                    continue
                if child.is_dir():
                    pending.append(child)
                    continue
                checked += 1
                if child.stat().st_size <= MAX_FILE:
                    for number, line in enumerate(child.read_text(encoding="utf-8").splitlines(), 1):
                        if needle in line:
                            rows.append(f"{child.relative_to(Path(cwd).resolve())}:{number}:{line[:300]}")
                            if len(rows) >= 100:
                                return "\n".join(rows) + "\n[limited to 100 matches]"
                if checked >= 500:
                    break
            except (OSError, UnicodeError, ValueError):
                continue
    return "\n".join(rows) + ("\n[search limit reached]" if pending or entries >= 2000 or checked >= 500 else "")


def result(cwd, call, mode="plan", tool_set=None):
    try:
        args = json.loads(call["function"]["arguments"])
        output = execute(cwd, call["function"]["name"], args, mode, tool_set)
    except (ValueError, OSError, KeyError) as exc:
        output = "Tool error: " + str(exc)
    return {"role": "tool", "tool_call_id": call["id"], "content": output}
