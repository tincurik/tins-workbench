"""Prepare this checkout for a new host. Default is a plan; never starts services.

python workbench/bootstrap.py --name desktop --write [--install]
Generated service definitions stay under .workbench/install for inspection.
Installing/enabling them is a separate, explicit command printed at the end.
"""
import argparse
import json
import getpass
import os
from pathlib import Path
import platform
import plistlib
import subprocess
import sys
import xml.etree.ElementTree as ET

import host_config

ROOT = Path(__file__).resolve().parent.parent


def python_path(root=None, system=None):
    return Path(root or ROOT) / ".venv" / ("Scripts/python.exe" if (system or platform.system()) == "Windows" else "bin/python")


def service_commands(config, system=None):
    root = Path(config["paths"]["workspace"])
    py = config["paths"]["python"] or str(python_path(root, system))
    out = {"workbench": [py, str(ROOT / "workbench/server.py")]}
    if (ROOT / "dashboard/server.py").exists():         # a standalone Workbench has no dashboard
        out["dashboard"] = [py, str(ROOT / "dashboard/server.py"), "--port", str(config["ports"]["dashboard"])]
    return out


def ram_gib():
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2 ** 30
    except (AttributeError, ValueError, OSError):
        return 0


def memory_lines(gib):
    """The unit's memory caps scaled to this host (the server's 30G/33G on its 46 GiB; MemoryMin=2G only from 32 GiB up), none when
    RAM is unknown. An OOM in here kills the biggest agent-run command (memguard gives those oom_score_adj 1000) and
    OOMPolicy=continue keeps the server up (13-10, after a global OOM took the server's desktop down; 02-11). MemoryMin
    protects only with an allocation on every ancestor (systemd.resource-control)."""
    if gib < 4:
        return ["OOMPolicy=continue"]
    return ["OOMPolicy=continue", f"MemoryHigh={round(gib * 0.66)}G", f"MemoryMax={round(gib * 0.72)}G", "MemorySwapMax=4G",
            "ManagedOOMPreference=omit"] + (["MemoryMin=2G"] if gib >= 32 else [])


def _systemd(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def service_files(config, config_path, system=None, gib=None):
    """Render only. Tests inspect Windows XML, macOS launchd plists and Linux units on either OS."""
    system = system or platform.system()
    gib = ram_gib() if gib is None else gib
    files = {}
    commands = service_commands(config, system)
    for task, row in config["fleet"].items():
        if not row["enabled"]:
            continue
        if task not in commands:
            raise ValueError("Bootstrap does not install " + task + "; leave it disabled and migrate it explicitly")
        command = commands[task]
        name = row["name"]
        if system == "Windows":
            py = Path(command[0])
            command[0] = str(py.with_name("pythonw.exe"))
            # server.py finds host.config.json itself; custom paths are not supported by XML.
            if Path(config_path).resolve() != (ROOT / "workbench/host.config.json").resolve():
                raise ValueError("Windows scheduled tasks require workbench/host.config.json")
            root = ET.Element("Task", version="1.4", xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task")
            triggers = ET.SubElement(root, "Triggers")
            ET.SubElement(ET.SubElement(triggers, "BootTrigger"), "Enabled").text = "true"
            principal = ET.SubElement(ET.SubElement(root, "Principals"), "Principal", id="Author")
            ET.SubElement(principal, "UserId").text = os.environ.get("USERNAME") or getpass.getuser()
            ET.SubElement(principal, "LogonType").text = "S4U"
            ET.SubElement(principal, "RunLevel").text = "LeastPrivilege"
            settings = ET.SubElement(root, "Settings")
            for key, value in (("MultipleInstancesPolicy", "IgnoreNew"), ("DisallowStartIfOnBatteries", "false"),
                               ("StopIfGoingOnBatteries", "false"), ("ExecutionTimeLimit", "PT0S")):
                ET.SubElement(settings, key).text = value
            action = ET.SubElement(ET.SubElement(root, "Actions", Context="Author"), "Exec")
            ET.SubElement(action, "Command").text = command[0]
            ET.SubElement(action, "Arguments").text = subprocess.list2cmdline(command[1:])
            ET.SubElement(action, "WorkingDirectory").text = config["paths"]["workspace"]
            files[name + ".xml"] = ET.tostring(root, encoding="unicode")
        elif system == "Darwin":                # ~/Library/LaunchAgents: launchctl bootstrap gui/$UID <file>
            files[name + ".plist"] = plistlib.dumps({
                "Label": "local.workbench." + name, "ProgramArguments": command, "WorkingDirectory": config["paths"]["workspace"],
                "EnvironmentVariables": {"WB_HOST_CONFIG": str(Path(config_path).resolve()),
                                         "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + str(Path.home() / ".local/bin")},
                "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False},
                "StandardOutPath": str(ROOT / ".workbench/logs" / (name + ".out.log")),
                "StandardErrorPath": str(ROOT / ".workbench/logs" / (name + ".err.log"))}).decode()
        else:
            files[name + ".service"] = "\n".join([
                "[Unit]", "Description=" + name, "After=network-online.target", "", "[Service]",
                "Type=simple", "WorkingDirectory=" + str(config["paths"]["workspace"]).replace("%", "%%"),  # systemd rejects a quoted path here
                "Environment=" + _systemd("WB_HOST_CONFIG=" + str(Path(config_path).resolve())),
                "Environment=OMP_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4 MKL_NUM_THREADS=4",
                # a thread per request and glibc's 8 arenas per core: 192 arenas held 6.9 of 8.4 GB on 17-11, nearly all of it
                # freed memory (panes/_memtrim.py trims the running server; this caps the arenas from the next start)
                "Environment=MALLOC_ARENA_MAX=4",
                # a user service has a bare PATH: the provider CLIs live in ~/.npm-global/bin (npm) and ~/.local/bin (agy)
                "Environment=PATH=%h/.npm-global/bin:%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
                "EnvironmentFile=-" + str(ROOT / ".workbench/service.env").replace("%", "%%"),
                "ExecStart=" + " ".join(_systemd(c) for c in command),
                "Restart=on-failure", "RestartSec=5",
                "KillMode=process",       # hosts started before panes/agentbox.py live in this cgroup and must outlive a restart
                *memory_lines(gib),
                "", "[Install]",
                "WantedBy=default.target", ""])
    return files


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--name", default=platform.node())
    p.add_argument("--write", action="store_true", help="write missing config and service definitions inside this checkout")
    p.add_argument("--install", action="store_true", help="create .venv and install Workbench requirements into it")
    args = p.parse_args()
    if sys.version_info < (3, 10):
        p.error(f"the Workbench needs Python 3.10 or newer; this is {platform.python_version()} ({sys.executable})")
    if args.install and not args.write:
        p.error("--install requires --write")
    config_path = ROOT / "workbench/host.config.json"
    if config_path.exists():
        config = host_config.load(config_path)
    else:
        config = host_config.defaults(ROOT)
        config.update(name=args.name)
        config["paths"].update(agent_state=str(ROOT / ".workbench/agents"), python=str(python_path()))
        config["local"].update(enabled=True)
        config["fleet"]["workbench"]["enabled"] = True
    if Path(config["paths"]["workspace"]).resolve() != ROOT:
        p.error("bootstrap must run in the workspace it installs")
    if args.install and config["paths"]["python"] and Path(config["paths"]["python"]).resolve() != python_path().resolve():
        p.error("--install creates .venv; configure that Python or install your custom environment yourself")
    files = service_files(config, config_path)
    print(json.dumps({"config": str(config_path), "python": str(python_path()),
                      "services": list(files), "write": args.write, "install": args.install}, indent=2))
    if not args.write:
        return
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if not config_path.exists():
        with config_path.open("x", encoding="utf-8") as stream:
            json.dump(config, stream, indent=2)
    output = ROOT / ".workbench/install"
    output.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        # Regeneration never replaces a hand-edited definition.
        path = output / name
        if not path.exists():
            path.write_text(content, encoding="utf-8")
        print("Prepared " + str(path))
    if args.install:
        sys.path.insert(0, str(ROOT))
        try:
            from dashboard import progress
        except ImportError:                     # a standalone Workbench: no progress dashboard
            progress = type("P", (), {"report": staticmethod(lambda *a, **k: None)})
        progress._server_checked = True  # bootstrap does not start any server
        progress.report("workbench-bootstrap", "Install Workbench", 0, 2, purpose="Prepare this host's isolated Python environment")
        try:
            if not python_path().exists():
                subprocess.run([sys.executable, "-m", "venv", str(ROOT / ".venv")], check=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            progress.report("workbench-bootstrap", "Install Workbench", 1, 2, detail="Installing requirements")
            subprocess.run([str(python_path()), "-m", "pip", "install", "-r", str(next(r for r in (ROOT / "workbench/requirements.txt", ROOT / "workbench/requirements-core.txt") if r.exists()))],
                           check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            progress.report("workbench-bootstrap", "Install Workbench", 2, 2, finished=True, outcome="success")
        except Exception:
            progress.report("workbench-bootstrap", "Install Workbench", 1, 2, detail="Failed; see terminal output", finished=True,
                            outcome="failure")
            raise
    print("No service was installed, enabled or started. Review .workbench/install, then: Linux `systemctl --user link <file>` "
          "and `enable --now`; macOS `launchctl bootstrap gui/$(id -u) <plist>`; Windows `schtasks /create /xml <file> /tn <name>`.")


if __name__ == "__main__":
    main()
