"""Process helpers shared by the panes, the test harness and tools/burn.

No imports from the rest of the Workbench, so a script can load it by path."""


def owned_descendants(root):
    """Processes started under `root` (a psutil.Process), and nobody else's.

    psutil's children(recursive=True) checks each process's start time against the root only. On
    Windows an orphan keeps its dead parent's pid as its ppid, so once one of ours is handed that pid,
    another worktree's orphans look like ours, and __exit__ would kill them. Here every process must
    have started after its own parent, and a parent whose pid now belongs to someone else contributes
    nothing.
    """
    import psutil
    kids = {}
    for pid, ppid in psutil._ppid_map().items():   # one snapshot; the public ppid() takes one per call
        kids.setdefault(ppid, []).append(pid)
    out, stack, seen = [], [root], {root.pid}
    while stack:
        parent = stack.pop()
        try:
            if not parent.is_running():                 # gone, or its pid reused: not its children
                continue
            born = parent.create_time()
        except psutil.Error:
            continue
        for pid in kids.get(parent.pid, ()):
            if pid in seen:
                continue
            try:
                child = psutil.Process(pid)
                if child.create_time() >= born:
                    seen.add(pid)
                    out.append(child)
                    stack.append(child)
            except psutil.Error:
                pass
    return out
