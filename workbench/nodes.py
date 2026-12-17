"""Unified 4-driver compute fabric for Workbench v3 (Wave W8).

Declarative node/cluster registry (`~/.workbench/clusters.json` with fallback to
`workbench/machines.json` + default `the server` / `laptop` / `workstation`
definitions) behind one uniform `submit / status / logs / fetch / cancel / room`
interface across 4 drivers: `pueue-ssh`, `remote-slurm`, `colab`, `local-slurm`.
"""
import argparse, json, os, re, shlex, socket, subprocess, sys, threading, time
from dataclasses import dataclass, field
from pathlib import Path

HERE, ROOT = Path(__file__).resolve().parent, Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CLUSTERS_PATH = Path(os.environ.get("WB_CLUSTERS_JSON") or Path.home() / ".workbench" / "clusters.json")
MACHINES_PATH = HERE / "machines.json"
CONTROL_DIR = Path(os.environ.get("WB_SSH_CTL_DIR") or "/var/tmp/wb-ssh-ctl")
ROUTE_ORDER = {"lan": 0, "cable": 1, "tailscale": 2, "relay": 3}
WEIGHT_SCORE = {"Prefer": 100.0, "Normal": 50.0, "Less often": 10.0, "Manual only": -1000.0}
OFTEN_OFFLINE_H, ROUTE_CACHE_S = 22.0, 30.0
_route_cache = {}

DEFAULT_CLUSTERS = {}

@dataclass
class NodeSpec:
    name: str
    driver: str = "pueue-ssh"
    os: str = "linux"
    user: str = ""
    weight: str = "Normal"
    routes: list = field(default_factory=list)
    rdir: str = ""
    mirror: str = ""
    uptime_h_24h: float = 24.0
    often_offline: bool = False
    tags: list = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    @property
    def is_often_offline(self): return bool(self.often_offline) or float(self.uptime_h_24h) < OFTEN_OFFLINE_H
    def ordered_routes(self): return sorted(self.routes, key=lambda r: (ROUTE_ORDER.get(r.get("kind", "relay"), 9), r.get("host", "")))
    def ssh_target(self, host): return f"{self.user}@{host}" if self.user and "@" not in host else host

def _read_json(path):
    try:
        v = json.loads(Path(path).read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError): return {}

def _float(v, default):
    try: return float(v)
    except (TypeError, ValueError): return default

def load_clusters(clusters_path=None, machines_path=None):
    raw = {k: dict(v) for k, v in DEFAULT_CLUSTERS.items()}
    for k, v in _read_json(machines_path or MACHINES_PATH).items():
        if k.startswith("_") or not isinstance(v, dict): continue
        cur = raw.setdefault(k.lower(), {"driver": "pueue-ssh", "weight": "Normal", "routes": []})
        for f in ("note", "label"):
            if v.get(f) and not cur.get(f): cur[f] = v[f]
    cfg = _read_json(clusters_path or os.environ.get("WB_CLUSTERS_JSON") or CLUSTERS_PATH)
    nodes_cfg = cfg.get("nodes") if isinstance(cfg.get("nodes"), dict) else cfg
    for k, v in nodes_cfg.items():
        if not str(k).startswith("_") and isinstance(v, dict): raw[k.lower()] = {**raw.get(k.lower(), {}), **v}
    known = {"driver", "os", "user", "weight", "routes", "rdir", "mirror", "uptime_h_24h", "often_offline", "tags"}
    return {n: NodeSpec(name=n, driver=d.get("driver", "pueue-ssh"), os=d.get("os", "linux"), user=d.get("user", ""),
                        weight=d.get("weight", "Normal"), routes=[r for r in d.get("routes") or [] if isinstance(r, dict)] if isinstance(d.get("routes"), list) else [],
                        rdir=d.get("rdir", ""), mirror=d.get("mirror", ""), uptime_h_24h=_float(d.get("uptime_h_24h", 24.0), 24.0),
                        often_offline=bool(d.get("often_offline", False)),
                        tags=list(d["tags"]) if isinstance(d.get("tags"), (list, tuple)) else ([d["tags"]] if isinstance(d.get("tags"), str) else []),
                        extra={k: v for k, v in d.items() if k not in known}) for n, d in raw.items()}

def tcp_probe(host, port=22, timeout=0.3):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout): return True
    except (OSError, TypeError, ValueError): return False

def resolve_route(node, probe=None, fresh=ROUTE_CACHE_S):
    if isinstance(node, str): node = load_clusters()[node.lower()]
    now, cached = time.time(), _route_cache.get(node.name)
    if probe is None and fresh and cached and now - cached[0] < fresh: return cached[1]
    routes = [r for r in node.ordered_routes() if isinstance(r, dict) and r.get("host")]
    if not routes: return None, None
    if probe is None and len(routes) > 1:
        hits = {}
        ts = [threading.Thread(target=lambda i=i, r=r: hits.__setitem__(i, tcp_probe(r["host"], r.get("port", 22))), daemon=True) for i, r in enumerate(routes)]
        for t in ts: t.start()
        for t in ts: t.join()
        for i, r in enumerate(routes):
            if hits.get(i):
                res = (node.ssh_target(r["host"]), r); _route_cache[node.name] = (now, res); return res
    else:
        check = probe or tcp_probe
        for r in routes:
            if check(r["host"], r.get("port", 22)):
                res = (node.ssh_target(r["host"]), r)
                if probe is None: _route_cache[node.name] = (now, res)
                return res
    last = routes[-1]
    return node.ssh_target(last["host"]), dict(last, unreachable=True)

def score_node(node, room_info=None, workload="coding"):
    if node.weight == "Manual only": return -1e9
    if workload == "gpu" and "gpu" not in node.tags and node.driver not in ("local-slurm", "colab", "remote-slurm"): return -1e9
    score = WEIGHT_SCORE.get(node.weight, 50.0) + (120.0 if workload == "gpu" and node.driver == "local-slurm" else 0.0) - (40.0 if node.is_often_offline else 0.0)
    if room_info is not None:
        if not room_info.get("reachable", True): return -1e9
        slots = room_info.get("slots")
        if (1 if slots is None else int(slots)) <= 0 and workload != "gpu": score -= 80.0
        score += min(float(room_info.get("free_mb") or 0) / 1024.0, 32.0) * 1.5 - float(room_info.get("cpu") or 0) * 0.5
    return round(score, 2)

def pick_node(workload="coding", driver=None, node_name=None, clusters=None, room_fn=None):
    nodes = clusters or load_clusters()
    if node_name:
        key = node_name.lower()
        if key not in nodes: raise KeyError(f"unknown node: {node_name}")
        return nodes[key]
    ranked = [(s, n.name, n) for n in nodes.values() if not (driver and n.driver != driver) and n.weight != "Manual only"
              for s in (score_node(n, room_fn(n) if room_fn else None, workload=workload),) if s > -1e8]
    if not ranked: raise RuntimeError(f"no reachable node available for workload={workload}")
    ranked.sort(key=lambda t: (-t[0], t[1]))
    return ranked[0][2]

def _run(argv, input_text=None, timeout=60, cwd=None):
    try:
        r = subprocess.run(argv, input=input_text, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, creationflags=NO_WINDOW)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.SubprocessError) as e: return 255, str(e)

def _ssh_base(control=False):
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15"]
    if control:
        CONTROL_DIR.mkdir(parents=True, exist_ok=True)
        cmd += ["-o", "ControlMaster=auto", "-o", "ControlPersist=600", "-o", f"ControlPath={CONTROL_DIR}/%r@%h:%p"]
    return cmd

def _cmd_str(v): return " ".join(shlex.quote(str(x)) for x in v) if isinstance(v, (list, tuple)) else str(v)

class ComputeDriver:
    name = "base"
    def submit(self, node, spec): raise NotImplementedError
    def status(self, node, job_id): raise NotImplementedError
    def logs(self, node, job_id, tail=100): raise NotImplementedError
    def fetch(self, node, job_id, dest=None): raise NotImplementedError
    def cancel(self, node, job_id): raise NotImplementedError
    def room(self, node): raise NotImplementedError

class PueueSshDriver(ComputeDriver):
    """Driver 1: LAN laptops + Tailscale PCs over pueue CLI with clean SSH nohup/WMI fallback."""
    name = "pueue-ssh"
    def __init__(self, runner=_run, probe=None): self._run, self._probe = runner, probe

    def _target(self, node):
        tgt, route = resolve_route(node, probe=self._probe)
        if not tgt: raise RuntimeError(f"node {node.name} has no routes configured")
        return tgt, route

    def ssh(self, node, remote_cmd, input_text=None, timeout=90, control=True):
        tgt, route = self._target(node)
        rc, out = self._run(_ssh_base(control=control) + [tgt, remote_cmd], input_text=input_text, timeout=timeout)
        return rc, out, route

    def scp(self, node, src, dst, recursive=False, timeout=900):
        tgt, _ = self._target(node)
        fix = lambda p: f"{tgt}:{p[len('remote:'):]}" if str(p).startswith("remote:") else str(p)
        rc, out = self._run(["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"] + (["-r"] if recursive else []) + [fix(src), fix(dst)], timeout=timeout)
        if rc: raise RuntimeError(f"scp failed ({rc}): {out.strip()[-300:]}")
        return out

    def _mirror(self, node):
        return node.mirror or (f"{node.rdir}/mirror.git" if node.os != "windows" else rf"{node.rdir}\mirror.git")

    def _git_url(self, node, tgt):
        m = self._mirror(node).replace("\\", "/")
        return f"{tgt}:{m}" if node.os == "windows" else f"ssh://{tgt}/{m.lstrip('/')}"

    def git_push_worktree(self, node, run_id, repo_root=ROOT, base_ref="HEAD", sparse=None, wt_dir=None):
        tgt, _ = self._target(node)
        branch, mirror = f"worker/{run_id}", self._mirror(node)
        wt = wt_dir or (f"{node.rdir}/wt/{run_id}" if node.os != "windows" else rf"{node.rdir}\wt\{run_id}")
        rc_sha, out_sha = self._run(["git", "rev-parse", base_ref], cwd=str(repo_root), timeout=15)
        sha = out_sha.strip() if rc_sha == 0 and out_sha.strip() else base_ref
        if node.os == "windows":
            dirs = " ".join(f"'{d}'" for d in (sparse or []))
            chk = (f'if (-not (Test-Path "{mirror}\\HEAD")) {{ "NO_MIRROR" }} '
                   f'else {{ git -C "{mirror}" cat-file -e "{sha}^{{commit}}" 2>$null; '
                   f'if ($LASTEXITCODE -ne 0) {{ git -C "{mirror}" fetch -q --filter=blob:none --depth=1 origin "{sha}" 2>&1 | Out-Null }}; '
                   f'git -C "{mirror}" cat-file -e "{sha}^{{commit}}" 2>$null; if ($LASTEXITCODE -ne 0) {{ "NEED_PUSH" }} else {{ "HAVE_SHA" }} }}')
            rc0, out0, _ = self.ssh(node, "powershell -NoProfile -NonInteractive -Command -", input_text=chk + "\n\n", timeout=120)
            if rc0 != 0 or "NO_MIRROR" in out0: return {"ok": False, "branch": branch, "error": (out0.strip() or "mirror missing")[-200:]}
            if "NEED_PUSH" in out0:
                rcp, outp = self._run(["git", "push", "-q", self._git_url(node, tgt), f"{sha}:refs/heads/{branch}"], cwd=str(repo_root), timeout=120)
                if rcp: return {"ok": False, "branch": branch, "error": outp.strip()[-200:]}
            sp = f'if ($LASTEXITCODE -eq 0) {{ git -C "{wt}" sparse-checkout set --cone {dirs}; if ($LASTEXITCODE -eq 0) {{ git -C "{wt}" checkout -q }} }}; ' if dirs else ""
            add = (f'if (Test-Path "{wt}") {{ git -C "{mirror}" worktree remove --force "{wt}" 2>$null }}; '
                   f'git -C "{mirror}" worktree add {"--no-checkout " if dirs else ""}-q -B "{branch}" "{wt}" "{sha}"; '
                   f'{sp}if ($LASTEXITCODE -eq 0) {{ git -C "{wt}" config user.name "laptop-worker"; '
                   f'git -C "{wt}" config user.email "laptop-worker@noreply.invalid"; "WT_OK" }}')
            rc2, out2, _ = self.ssh(node, "powershell -NoProfile -NonInteractive -Command -", input_text=add + "\n\n", timeout=180)
            ok = rc2 == 0 and "WT_OK" in out2
            return {"ok": ok, "branch": branch, "worktree": wt, "sha": sha, "error": "" if ok else out2.strip()[-200:]}
        rc, out = self._run(["git", "push", "-q", self._git_url(node, tgt), f"{sha}:refs/heads/{branch}"], cwd=str(repo_root), timeout=120)
        if rc: return {"ok": False, "branch": branch, "error": out.strip()[-200:]}
        rc2, out2, _ = self.ssh(node, f"git -C {shlex.quote(mirror)} worktree add -q -B {shlex.quote(branch)} {shlex.quote(wt)} {shlex.quote(branch)}", timeout=120)
        return {"ok": rc2 == 0, "branch": branch, "worktree": wt, "sha": sha, "error": "" if rc2 == 0 else out2.strip()[-200:]}

    def _has_pueue(self, node):
        rc, out, _ = self.ssh(node, "where pueue" if node.os == "windows" else "command -v pueue", timeout=15)
        return rc == 0 and bool(out.strip())

    def submit(self, node, spec):
        cmd_s, group, cwd = _cmd_str(spec["cmd"]), str(spec.get("group") or "default"), spec.get("cwd")
        if spec.get("use_pueue", True) and self._has_pueue(node):
            parts = ["pueue", "add", "--print-task-id", "--group", group]
            if cwd: parts += ["--working-directory", str(cwd)]
            if spec.get("label"): parts += ["--label", str(spec["label"])]
            rc, out, route = self.ssh(node, " ".join(shlex.quote(p) for p in parts) + " -- " + cmd_s, timeout=30)
            if rc == 0:
                m = re.search(r"\b(\d+)\b", out)
                return {"job_id": f"pueue:{m.group(1) if m else out.strip()}", "node": node.name, "driver": self.name, "backend": "pueue", "group": group, "route": route}
        tag = spec.get("label") or f"job-{int(time.time())}"
        if node.os == "windows":
            ld = rf"{node.rdir or r'C:\Users\<user>\fun-offload'}\ssh\{tag}"
            cd_arg = f';CurrentDirectory="{cwd}"' if cwd else ""
            ps = f'New-Item -ItemType Directory -Force "{ld}"|Out-Null;$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{CommandLine=\'cmd.exe /c "{cmd_s} > {ld}\\out.log 2>&1"\'{cd_arg}}};"PID "+$r.ProcessId'
            rc, out, route = self.ssh(node, "powershell -NoProfile -NonInteractive -Command -", input_text=ps + "\n", timeout=45)
            m = re.search(r"PID\s+(\d+)", out)
            return {"job_id": f"ssh:{m.group(1) if m else '0'}:{ld}", "node": node.name, "driver": self.name, "backend": "ssh-fallback", "route": route, "ok": rc == 0}
        lf = f"/tmp/wb-node-{re.sub(r'[^A-Za-z0-9_.-]', '_', tag)}.log"
        cd = f"cd {shlex.quote(str(cwd))} && " if cwd else ""
        rc, out, route = self.ssh(node, f"nohup sh -c {shlex.quote(cd + cmd_s)} > {shlex.quote(lf)} 2>&1 < /dev/null & echo PID $!", timeout=30)
        m = re.search(r"PID\s+(\d+)", out)
        return {"job_id": f"ssh:{m.group(1) if m else '0'}:{lf}", "node": node.name, "driver": self.name, "backend": "ssh-fallback", "route": route, "ok": rc == 0}

    def status(self, node, job_id):
        if str(job_id).startswith("pueue:"):
            tid = str(job_id).split(":", 1)[1]
            rc, out, _ = self.ssh(node, "pueue status --json", timeout=20)
            if rc == 0:
                try:
                    data = json.loads(out)
                    tasks = data.get("tasks") if isinstance(data, dict) else None
                    task = tasks.get(tid, {}) if isinstance(tasks, dict) else {}
                    if isinstance(task, dict):
                        st = task.get("status", "unknown")
                        return {"job_id": job_id, "state": (list(st.keys())[0] if isinstance(st, dict) and st else str(st)).lower(), "raw": task}
                except ValueError: pass
            return {"job_id": job_id, "state": "unknown", "raw": out[-200:]}
        pid = str(job_id).split(":", 2)[1] if ":" in str(job_id) else "0"
        chk = f'Get-Process -Id {pid} -EA SilentlyContinue|%{{ "running" }}' if node.os == "windows" else f"kill -0 {shlex.quote(pid)} 2>/dev/null && echo running || echo done"
        rc, out, _ = self.ssh(node, chk, timeout=15)
        return {"job_id": job_id, "state": "running" if "running" in out else ("unknown" if rc == 255 else "done")}

    def logs(self, node, job_id, tail=100):
        if str(job_id).startswith("pueue:"):
            return self.ssh(node, f"pueue log --lines {int(tail)} {shlex.quote(str(job_id).split(':', 1)[1])}", timeout=20)[1]
        p = str(job_id).split(":", 2)[2] if str(job_id).count(":") >= 2 else ""
        if not p: return ""
        return self.ssh(node, f'Get-Content "{p}\\out.log" -Tail {int(tail)} -EA SilentlyContinue' if node.os == "windows" else f"tail -n {int(tail)} {shlex.quote(p)}", timeout=20)[1]

    def fetch(self, node, job_id, dest=None):
        tgt, _ = self._target(node)
        if str(job_id).startswith(("worker/", "laptop/")):
            rc, out = self._run(["git", "fetch", "-q", self._git_url(node, tgt), f"+refs/heads/{job_id}:refs/heads/{job_id}"], cwd=str(ROOT), timeout=120)
            return {"ok": rc == 0, "ref": job_id, "detail": out.strip()[-200:]}
        if dest and str(job_id).count(":") >= 2:
            self.scp(node, f"remote:{str(job_id).split(':', 2)[2]}", str(dest), recursive=Path(dest).is_dir()); return {"ok": True, "dest": str(dest)}
        return {"ok": True, "logs": self.logs(node, job_id, tail=200)}

    def cancel(self, node, job_id):
        if str(job_id).startswith("pueue:"):
            rc, out, _ = self.ssh(node, f"pueue kill {shlex.quote(str(job_id).split(':', 1)[1])}", timeout=20)
            return {"ok": rc == 0, "detail": out.strip()[-200:]}
        pid = str(job_id).split(":", 2)[1] if ":" in str(job_id) else str(job_id)
        rc, out, _ = self.ssh(node, f"Stop-Process -Id {pid} -Force -EA SilentlyContinue" if node.os == "windows" else f"kill -TERM {shlex.quote(pid)}", timeout=15)
        return {"ok": rc == 0, "detail": out.strip()[-200:]}

    def room(self, node):
        _, route = self._target(node)
        if route and route.get("unreachable"): return {"node": node.name, "reachable": False, "slots": 0, "route": route, "why": f"{node.name} unreachable"}
        if node.os == "windows":
            ps = ('$o=Get-CimInstance Win32_OperatingSystem;$c=(Get-CimInstance Win32_Processor|Measure-Object LoadPercentage -Average).Average;'
                  '$n=(Get-CimInstance Win32_Processor|Measure-Object NumberOfLogicalProcessors -Sum).Sum;$d=Get-PSDrive C -EA SilentlyContinue;'
                  '$w=@(Get-CimInstance Win32_Process -Filter "Name=\'cmd.exe\'"|?{$_.CommandLine -like "*fun-agents*run.cmd*"}).Count;'
                  '$cl=@(Get-CimInstance Win32_Process|?{($_.Name -in "node.exe","claude.exe" -and $_.CommandLine -like "*claude*") -or $_.Name -eq "agy.exe"});'
                  '$mb=0;foreach($p in $cl){$mb+=$p.WorkingSetSize/1MB};'
                  '@{free_mb=[int]($o.FreePhysicalMemory/1024);total_mb=[int]($o.TotalVisibleMemorySize/1024);cpu=[int]$c;cores=[int]$n;'
                  'workers=[int]$w;claude_mb=[int]$mb;disk_free_gb=if($d){[math]::Round($d.Free/1GB,1)}else{$null}}|ConvertTo-Json -Compress')
            rc, out, _ = self.ssh(node, "powershell -NoProfile -NonInteractive -Command -", input_text=ps + "\n", timeout=30)
        else:
            sh = r"""python3 -c 'import json,os,shutil; m={k.split(":")[0]:int(k.split()[1]) for k in open("/proc/meminfo") if ":" in k}; c=os.cpu_count() or 1; print(json.dumps({"free_mb":m.get("MemAvailable",0)//1024,"total_mb":m.get("MemTotal",0)//1024,"cpu":min(100,int(100*os.getloadavg()[0]/c)),"cores":c,"disk_free_gb":round(shutil.disk_usage("/").free/1e9,1)}))'"""
            rc, out, _ = self.ssh(node, sh, timeout=20)
        if rc != 0 or "{" not in out: return {"node": node.name, "reachable": False, "slots": 0, "route": route, "why": out.strip()[-160:] or "ssh probe failed"}
        try: v = json.loads(out[out.index("{"):out.rindex("}") + 1])
        except ValueError: return {"node": node.name, "reachable": False, "slots": 0, "route": route, "why": "unreadable room payload"}
        if not isinstance(v, dict): return {"node": node.name, "reachable": False, "slots": 0, "route": route, "why": "unreadable room payload"}
        reserve, per = int(node.extra.get("reserve_mb", 2500)), int(node.extra.get("worker_mb", 600))
        slots = 0 if (v.get("cpu") or 0) >= 90 else max(0, ((v.get("free_mb") or 0) - reserve) // max(1, per))
        return dict(v, node=node.name, reachable=True, slots=int(slots), route=route, why="")

def _slurm_status(job_id, sq_fn, sa_fn):
    rc, out = sq_fn()
    if rc == 0 and out.strip(): return {"job_id": str(job_id), "state": out.strip().split()[0].lower(), "detail": out.strip()}
    rc2, out2 = sa_fn()
    line = out2.strip().splitlines()[0] if rc2 == 0 and out2.strip() else ""
    return {"job_id": str(job_id), "state": line.split("|")[0].lower() if line else "unknown", "detail": line}

class RemoteSlurmDriver(ComputeDriver):
    """Driver 2: Rootless uni HPC via SSH ControlMaster + sbatch/squeue/sacct + rsync/git bundle (+ optional submitit)."""
    name = "remote-slurm"
    def __init__(self, runner=_run, probe=None): self._run, self._probe = runner, probe

    def _target(self, node):
        tgt, route = resolve_route(node, probe=self._probe)
        if not tgt: raise RuntimeError(f"remote-slurm node {node.name} missing route")
        return tgt, route

    def _ssh(self, node, cmd, input_text=None, timeout=60): return self._run(_ssh_base(control=True) + [self._target(node)[0], cmd], input_text=input_text, timeout=timeout)

    def submit(self, node, spec):
        if spec.get("submitit_fn") is not None:
            try:
                import submitit
                ex = submitit.AutoExecutor(folder=str(spec.get("log_dir") or "/tmp/wb-submitit"))
                ex.update_parameters(**(spec.get("slurm_params") or {}))
                job = ex.submit(spec["submitit_fn"], *(spec.get("args") or ()), **(spec.get("kwargs") or {}))
                return {"job_id": str(job.job_id), "node": node.name, "driver": self.name, "backend": "submitit"}
            except ImportError: pass
        tgt, route = self._target(node)
        rdir = spec.get("remote_dir") or node.rdir or f"~/wb-jobs/{spec.get('name', 'job')}"
        if spec.get("sync_dir"): self._run(["rsync", "-az", "-e", " ".join(_ssh_base(control=True)), str(spec["sync_dir"]) + "/", f"{tgt}:{rdir}/"], timeout=300)
        elif spec.get("git_bundle"):
            b = Path(spec["git_bundle"]); self._run(["git", "bundle", "create", str(b), "HEAD"], cwd=str(ROOT), timeout=60); self._run(["scp", "-q", str(b), f"{tgt}:{rdir}/repo.bundle"], timeout=120)
        hdr = ["#!/bin/bash", f"#SBATCH --job-name={spec.get('name', 'wb-job')}", f"#SBATCH --time={spec.get('time', '01:00:00')}",
               f"#SBATCH --cpus-per-task={spec.get('cpus', 4)}", f"#SBATCH --mem={spec.get('mem', '8G')}", f"#SBATCH --output={rdir}/slurm-%j.out"]
        for k in ("partition", "gres"):
            if spec.get(k): hdr.append(f"#SBATCH --{k}={spec[k]}")
        rc, out = self._ssh(node, f"mkdir -p {shlex.quote(rdir)} && sbatch --parsable", input_text="\n".join(hdr + [f"mkdir -p {shlex.quote(rdir)}", f"cd {shlex.quote(rdir)}", _cmd_str(spec["cmd"]), ""]), timeout=45)
        jid = out.strip().splitlines()[-1].split(";")[0].strip() if rc == 0 and out.strip() else ""
        if rc != 0 or not jid: raise RuntimeError(f"remote sbatch failed ({rc}): {out.strip()[-200:]}")
        return {"job_id": jid, "node": node.name, "driver": self.name, "backend": "sbatch", "remote_dir": rdir, "route": route}

    def status(self, node, job_id):
        q = shlex.quote(str(job_id))
        return _slurm_status(job_id, lambda: self._ssh(node, f"squeue -j {q} -h -o '%T %M %R'", timeout=20),
                             lambda: self._ssh(node, f"sacct -j {q} -n -P -o State,ExitCode", timeout=20))

    def logs(self, node, job_id, tail=100): return self._ssh(node, f"tail -n {int(tail)} {node.rdir or '~/wb-jobs'}/slurm-{shlex.quote(str(job_id))}.out 2>/dev/null || true", timeout=20)[1]

    def fetch(self, node, job_id, dest=None):
        tgt, _ = self._target(node); dst = str(dest or (ROOT / ".workbench" / "remote-slurm" / str(job_id))); Path(dst).mkdir(parents=True, exist_ok=True)
        rc, out = self._run(["rsync", "-az", "-e", " ".join(_ssh_base(control=True)), f"{tgt}:{(node.rdir or '~/wb-jobs')}/", dst + "/"], timeout=300)
        return {"ok": rc == 0, "dest": dst, "detail": out.strip()[-200:]}

    def cancel(self, node, job_id): rc, out = self._ssh(node, f"scancel {shlex.quote(str(job_id))}", timeout=20); return {"ok": rc == 0, "detail": out.strip()[-200:]}
    def room(self, node): rc, out = self._ssh(node, "sinfo -h -o '%P %a %D %C'", timeout=20); return {"node": node.name, "reachable": rc == 0, "slots": 1 if rc == 0 else 0, "sinfo": out.strip()[:300]}

class ColabDriver(ComputeDriver):
    """Driver 3: Thin wrapper over tools/colab_burst.py + tools/colab_stage.py."""
    name = "colab"
    def _burst(self):
        if str(ROOT / "tools") not in sys.path: sys.path.insert(0, str(ROOT / "tools"))
        import colab_burst; return colab_burst

    def submit(self, node, spec):
        cb, args = self._burst(), []
        if spec.get("gpu"): args += ["--gpu", str(spec["gpu"])]
        if spec.get("high_mem"): args.append("--high-mem")
        if spec.get("keep"): args.append("--keep")
        v = spec["cmd"]; args += ["--"] + (list(v) if isinstance(v, (list, tuple)) else shlex.split(str(v)))
        rc = cb.run_colab("run", args, auth=spec.get("auth"), config=spec.get("config"), target=spec.get("gpu") or "colab", detail=str(spec.get("name") or ""))
        return {"job_id": spec.get("session") or f"colab-{int(time.time())}", "node": node.name, "driver": self.name, "rc": rc, "ok": rc == 0}

    def status(self, node, job_id): rc = self._burst().run_colab("sessions", [], target=str(job_id), detail="status"); return {"job_id": str(job_id), "state": "ok" if rc == 0 else "error", "rc": rc}
    def logs(self, node, job_id, tail=100): return json.dumps({"job_id": job_id, "colab": self._burst().collect_status().get("colab")}, indent=2)
    def fetch(self, node, job_id, dest=None):
        if str(ROOT / "tools") not in sys.path: sys.path.insert(0, str(ROOT / "tools"))
        import colab_stage; return {"ok": True, "stage_module": colab_stage.__name__, "dest": str(dest or "")}
    def cancel(self, node, job_id): rc = self._burst().run_colab("stop", ["-s", str(job_id)], target=str(job_id), detail="cancel"); return {"ok": rc == 0, "rc": rc}
    def room(self, node):
        st = self._burst().collect_status(); ok = bool((st.get("colab") or {}).get("installed"))
        return {"node": node.name, "reachable": ok, "slots": 1 if ok else 0, "colab": st.get("colab")}

class LocalSlurmDriver(ComputeDriver):
    """Driver 4: Thin wrapper over tools/gpuq/slurm/ on the server strictly for 2x RTX 5070 Ti GRES jobs."""
    name = "local-slurm"
    def __init__(self, runner=_run): self._run = runner

    def submit(self, node, spec):
        gres = spec.get("gres") or "gpu:1"
        argv = ["sbatch", "--parsable", f"--job-name={spec.get('name', 'wb-gpu')}", f"--gres={gres}", f"--cpus-per-task={spec.get('cpus', 4)}", f"--mem={spec.get('mem', '12G')}"]
        if spec.get("log_file"): argv.append(f"--output={spec['log_file']}")
        rc, out = self._run(argv + ["--wrap", _cmd_str(spec["cmd"])], timeout=30)
        jid = out.strip().splitlines()[-1].split(";")[0].strip() if rc == 0 and out.strip() else ""
        if rc != 0 or not jid: raise RuntimeError(f"local sbatch failed ({rc}): {out.strip()[-200:]}")
        return {"job_id": jid, "node": node.name, "driver": self.name, "gres": gres}

    def status(self, node, job_id):
        return _slurm_status(job_id, lambda: self._run(["squeue", "-j", str(job_id), "-h", "-o", "%T %M %R"], timeout=15),
                             lambda: self._run(["sacct", "-j", str(job_id), "-n", "-P", "-o", "State,ExitCode"], timeout=15))

    def logs(self, node, job_id, tail=100):
        n = int(tail)
        if n <= 0: return ""
        rc, out = self._run(["scontrol", "show", "job", str(job_id)], timeout=15)
        m = re.search(r"StdOut=(\S+)", out) if rc == 0 else None
        if not m: return ""
        try: return "\n".join(Path(m.group(1)).read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
        except OSError: return ""

    def fetch(self, node, job_id, dest=None): return {"ok": True, "job_id": str(job_id), "local": True, "dest": str(dest or ROOT)}
    def cancel(self, node, job_id): rc, out = self._run(["scancel", str(job_id)], timeout=15); return {"ok": rc == 0, "detail": out.strip()[-200:]}
    def room(self, node):
        rc, out = self._run(["sinfo", "-h", "-o", "%n %t %C %m %G"], timeout=15)
        return {"node": node.name, "reachable": rc == 0, "slots": 2 if rc == 0 else 0, "gres": "gpu:2",
                "slurm_conf": str(ROOT / "tools" / "gpuq" / "slurm" / "slurm.conf"), "sinfo": out.strip()[:240]}

DRIVERS = {"pueue-ssh": PueueSshDriver, "remote-slurm": RemoteSlurmDriver, "colab": ColabDriver, "local-slurm": LocalSlurmDriver}

def get_driver(node_or_name, clusters=None, **kw):
    nodes = clusters or load_clusters()
    node = nodes[node_or_name.lower()] if isinstance(node_or_name, str) else node_or_name
    cls = DRIVERS.get(node.driver)
    if not cls: raise ValueError(f"unknown driver: {node.driver}")
    return node, cls(**kw)

def submit(node_name, spec, clusters=None, **kw): n, d = get_driver(node_name, clusters=clusters, **kw); return d.submit(n, spec)
def status(node_name, job_id, clusters=None, **kw): n, d = get_driver(node_name, clusters=clusters, **kw); return d.status(n, job_id)
def logs(node_name, job_id, tail=100, clusters=None, **kw): n, d = get_driver(node_name, clusters=clusters, **kw); return d.logs(n, job_id, tail=tail)
def fetch(node_name, job_id, dest=None, clusters=None, **kw): n, d = get_driver(node_name, clusters=clusters, **kw); return d.fetch(n, job_id, dest=dest)
def cancel(node_name, job_id, clusters=None, **kw): n, d = get_driver(node_name, clusters=clusters, **kw); return d.cancel(n, job_id)
def room(node_name=None, clusters=None, **kw):
    nodes = clusters or load_clusters()
    if node_name: n, d = get_driver(node_name, clusters=nodes, **kw); return d.room(n)
    return {k: get_driver(n, clusters=nodes, **kw)[1].room(n) for k, n in nodes.items()}

def main(argv=None):
    ap = argparse.ArgumentParser(description="Workbench v3 4-driver compute router")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list"); sub.add_parser("room").add_argument("node", nargs="?"); sub.add_parser("routes").add_argument("node", nargs="?")
    a, nodes = ap.parse_args(argv), load_clusters()
    if a.cmd == "list":
        for n in nodes.values(): print(f"{n.name:18s} {n.driver:13s} {n.weight:11s} offline={n.is_often_offline!s:5s} score={score_node(n)}")
    elif a.cmd == "routes":
        if a.node and a.node.lower() not in nodes: sys.exit(f"nodes: unknown node {a.node!r}")
        for k, n in ({a.node.lower(): nodes[a.node.lower()]} if a.node else nodes).items():
            tgt, route = resolve_route(n); print(f"{k:18s} -> {tgt or '-'} ({(route or {}).get('kind', '-')})")
    elif a.cmd == "room":
        if a.node and a.node.lower() not in nodes: sys.exit(f"nodes: unknown node {a.node!r}")
        print(json.dumps(room(a.node), indent=2))

if __name__ == "__main__": main()
