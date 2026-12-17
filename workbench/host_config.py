"""Optional host settings. No sockets, writes, subprocesses or secrets on import.

Missing default file preserves the laptop. An explicitly selected missing or
invalid file is an error. Relative paths are relative to the workspace, never
the process's working directory. Endpoint credentials stay in environment vars.
"""
import copy
import json
import os
import platform
import re
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
TASKS = ("workbench", "dashboard", "autosync", "briefing", "maintenance")


def defaults(root=ROOT):
    return {
        "version": 1, "name": platform.node(),
        "paths": {"workspace": str(root), "agent_state": "", "python": ""},
        "ports": {"workbench": 8380, "remote": 8390, "dashboard": 8377},
        "remote": {"enabled": False, "agent": False, "host": "", "origin": "",
                   "token_file": "workbench/.remote-token", "tls_cert": "", "tls_key": ""},
        "local": {"enabled": False, "base_url": "http://127.0.0.1:8080/v1",
                  "model": "local-model", "api_key_env": "WB_LOCAL_API_KEY",
                  "tools": False, "context_window": 8192, "max_tokens": 2048,
                  "connect_timeout": 3, "read_timeout": 60, "turn_timeout": 300,
                  "max_tool_rounds": 8, "stream_usage": True},
        "fleet": {task: {"name": "fleet-" + task, "enabled": False} for task in TASKS},
        "gpus": [], "peers": [],
        # empty = this checkout's built-in behaviour (the server's): owner "The owner", Gemini 4 Neon, bypassPermissions
        "owner_name": "the user", "default_model": "", "cli_autoupdate": False,
        "push": {"contact": ""}, "agent": {"default_mode": "acceptEdits"}, "privacy": {"needles": []},
    }


def _merge(base, given, prefix=""):
    if not isinstance(given, dict):
        raise ValueError(prefix + " must be an object")
    for key, value in given.items():
        label = prefix + key
        if key not in base:
            raise ValueError("unknown host setting: " + label)
        if isinstance(base[key], dict):
            _merge(base[key], value, label + ".")
        elif type(value) is not type(base[key]) and not (
                type(base[key]) is int and type(value) is float):
            raise ValueError(label + " has the wrong type")
        else:
            base[key] = copy.deepcopy(value)


def _url(value, label):
    try:
        u = urlsplit(value)
        port = u.port
    except ValueError:
        raise ValueError(label + " is not a valid URL") from None
    if (u.scheme not in ("http", "https") or not u.hostname or u.username or u.password
            or u.query or u.fragment or any(c.isspace() for c in value)
            or (port is not None and not 1 <= port <= 65535)):
        raise ValueError(label + " must be an http(s) URL without credentials, query or fragment")
    return value.rstrip("/")


def load(path=None, *, root=ROOT, environ=None):
    env = os.environ if environ is None else environ
    root = Path(root).resolve()
    explicit = path is not None or bool(env.get("WB_HOST_CONFIG"))
    source = Path(path or env.get("WB_HOST_CONFIG") or root / "workbench/host.config.json")
    if not source.is_absolute():
        source = root / source
    config = defaults(root)
    if source.exists():
        try:
            given = json.loads(source.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError("cannot read host config " + str(source) + ": " + str(exc)) from None
        _merge(config, given)
    elif explicit:
        raise ValueError("host config does not exist: " + str(source))
    for var, key in (("WB_LOCAL_URL", "base_url"), ("WB_LOCAL_MODEL", "model")):
        if env.get(var):
            config["local"][key] = env[var]
            config["local"]["enabled"] = True
    if config["version"] != 1:
        raise ValueError("unsupported host config version")
    for key, value in config["ports"].items():
        if type(value) is not int or not 1 <= value <= 65535:
            raise ValueError("ports." + key + " must be an integer from 1 to 65535")
    if len(set(config["ports"].values())) != len(config["ports"]):
        raise ValueError("host ports must be distinct")
    for key, value in config["paths"].items():
        if value:
            p = root / Path(os.path.expanduser(value))
            # a venv's python is a symlink to the system one, and run by its resolved path it is outside the venv
            config["paths"][key] = os.path.abspath(p) if key == "python" else str(p.resolve())
    local = config["local"]
    local["base_url"] = _url(local["base_url"], "local.base_url")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", local["api_key_env"]):
        raise ValueError("local.api_key_env must name an environment variable")
    if not local["model"].strip() or len(local["model"]) > 256:
        raise ValueError("local.model must be a nonempty model ID (at most 256 characters)")
    for key in ("context_window", "max_tokens", "max_tool_rounds"):
        if type(local[key]) is not int or local[key] < 1:
            raise ValueError("local." + key + " must be a positive integer")
    if local["max_tokens"] >= local["context_window"] or local["max_tool_rounds"] > 200:
        raise ValueError("max_tokens must be below context_window; max_tool_rounds at most 200")
    for key in ("connect_timeout", "read_timeout", "turn_timeout"):
        if not 0.1 <= local[key] <= 3600:
            raise ValueError("local." + key + " must be between 0.1 and 3600 seconds")
    if config["agent"]["default_mode"] not in ("", "bypassPermissions", "acceptEdits", "auto", "manual", "dontAsk", "plan"):
        raise ValueError("agent.default_mode must be a permission mode such as acceptEdits or plan")
    contact = config["push"]["contact"].strip()
    if contact and not contact.startswith(("mailto:", "https://")):
        contact = "mailto:" + contact if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", contact) else ""
        if not contact:
            raise ValueError("push.contact must be an email, mailto: or https:// URL")
    config["push"]["contact"] = contact
    if not all(isinstance(n, str) and n.strip() for n in config["privacy"]["needles"]):
        raise ValueError("privacy.needles must be nonempty strings")
    remote = config["remote"]
    if remote["enabled"] and (not remote["host"] or not remote["origin"]):
        raise ValueError("remote mode needs a bind host and an origin")
    if remote["origin"]:
        remote["origin"] = _url(remote["origin"], "remote.origin")
    if bool(remote["tls_cert"]) != bool(remote["tls_key"]):
        raise ValueError("remote TLS needs both tls_cert and tls_key")
    for key in ("token_file", "tls_cert", "tls_key"):
        if remote[key]:
            remote[key] = str((root / Path(os.path.expanduser(remote[key]))).resolve())
    for task, row in config["fleet"].items():
        if not re.fullmatch(r"fleet-[a-zA-Z0-9_-]+", row["name"]):
            raise ValueError("invalid fleet task name: " + task)
    if len({row["name"] for row in config["fleet"].values()}) != len(TASKS):
        raise ValueError("fleet task names must be distinct")
    for gpu in config["gpus"]:
        if (not isinstance(gpu, dict) or set(gpu) != {"name", "vram_gb", "count"}
                or not isinstance(gpu["name"], str) or type(gpu["count"]) is not int
                or gpu["count"] < 1 or type(gpu["vram_gb"]) not in (int, float)
                or not 0 < gpu["vram_gb"] <= 1024):
            raise ValueError("each GPU needs name, positive vram_gb and integer count")
    for peer in config["peers"]:
        if (not isinstance(peer, dict) or set(peer) != {"name", "url"}
                or not isinstance(peer["name"], str) or not peer["name"]
                or not isinstance(peer["url"], str)):
            raise ValueError("each peer needs name and url")
        peer["url"] = _url(peer["url"], "peer.url")
    return config


def server_argv(config, argv):
    """Explicit CLI listener flags win as a group, including scratch --port."""
    listener = {"--port", "--local-port", "--host", "--remote", "--remote-agent",
                "--remote-origin", "--remote-token-file", "--tls-cert", "--tls-key"}
    if any(arg.split("=", 1)[0] in listener for arg in argv[1:]):
        return list(argv)
    ports, remote = config["ports"], config["remote"]
    args = list(argv)
    if not remote["enabled"]:
        return args + ["--port", str(ports["workbench"])]
    args += ["--remote", "--host", remote["host"], "--port", str(ports["remote"]),
             "--local-port", str(ports["workbench"]), "--remote-origin", remote["origin"],
             "--remote-token-file", remote["token_file"]]
    if remote["agent"]:
        args += ["--remote-agent"]
    if remote["tls_cert"]:
        args += ["--tls-cert", remote["tls_cert"], "--tls-key", remote["tls_key"]]
    return args


def public(config):
    """Only display fields; never expose endpoint credentials or local paths."""
    return {k: copy.deepcopy(config[k]) for k in ("name", "ports", "gpus", "peers", "fleet", "owner_name", "default_model")} | {
        "agent_mode": config["agent"]["default_mode"]}


def owner(config=None):
    """Who agents address (QUESTION FOR <owner>:); host config owner_name, else this checkout's own."""
    try:
        return ((config if config is not None else load()).get("owner_name") or "").strip() or "The owner"
    except ValueError:
        return "The owner"


def agent_default_mode(config=None):
    """Standalone: the permission mode new agent panes and workers start in. `bypassPermissions` is an opt-in."""
    try:
        cfg = config if config is not None else load()
        mode = str((cfg.get("agent") or {}).get("default_mode") or "acceptEdits")
    except Exception:  # noqa: BLE001
        mode = "acceptEdits"
    return mode if mode in ("acceptEdits", "plan", "manual", "auto", "dontAsk", "bypassPermissions") else "acceptEdits"
