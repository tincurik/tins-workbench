"""Cheap, deterministic discovery of the artifacts a project can expose.

Panes should consume :func:`discover` (or ``core.capabilities(project_id)``)
instead of each carrying a project-specific list of paths.  A project may
replace the defaults for any capability in ``registry/project_capabilities.json``::

    {"figures": ["visuals"], "results": ["deliverables"]}

Values are project-relative files or directories; "." selects the project root
within the normal scan limits and exclusions.  An empty list deliberately
disables that capability.  Overrides are read only; discovery never creates a
manifest and never calls a model.
"""
import json
import os
import threading
import time
from collections import deque
from pathlib import Path, PurePosixPath


VERSION = 1
OVERRIDE_REL = "registry/project_capabilities.json"
CATEGORIES = ("literature", "scripts", "results", "figures", "run_ledgers")

# These are limits on the whole walk, including irrelevant files.  A large
# dependency tree therefore cannot turn a pane-open into an unbounded crawl.
MAX_DEPTH = 8
MAX_DIRS = 2000
MAX_FILES = 50000
MAX_ARTIFACTS = 6000

SKIP_DIRS = {
    ".git", ".hg", ".svn", ".cache", "cache", "caches",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".nox",
    ".venv", "venv", "env", "__pycache__", "site-packages",
    "node_modules", "bower_components", "vendor", "deps", "dependencies",
    "third_party", "third-party", "dist", "build", "wandb", "mlruns",
    "lightning_logs", "catboost_info",
}

DEFAULT_PATHS = {
    "literature": ("papers", "literature", "references", "refs", "docs"),
    "scripts": ("scripts", "code", "src", "tools", "qc/code",
                "figures/code", "reports/code"),
    "results": ("results", "qc/results", "output", "outputs", "metrics",
                "reports", "preds", "predictions", "submissions", "artifacts"),
    "figures": ("figures", "qc/figures", "plots", "charts", "images", "visuals"),
    "run_ledgers": ("registry/runs.jsonl", "runs.jsonl", "experiments.jsonl"),
}

_LITERATURE_EXTS = {".pdf", ".bib", ".ris", ".enw", ".nbib"}
_LITERATURE_ROOT_EXTS = _LITERATURE_EXTS | {".md", ".txt", ".doc", ".docx"}
_SCRIPT_EXTS = {".py", ".r", ".rmd", ".ipynb", ".jl", ".m", ".sh", ".ps1", ".sql"}
_FIGURE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".tif", ".tiff"}

_cache = {}
_cache_lock = threading.RLock()
# stale_ok callers (the boot summary) get the last manifest at once; validity is rechecked, and a rescan run, on a
# background thread at most every STALE_RECHECK_S. Strict callers keep exact invalidation. The workspace manifest
# watches ~2000 directories that agents touch constantly, so a strict check on every /api/boot queued page loads
# behind 1.5 s rescans (4-10 s loads, post-switch audit 2026-10-04).
# 20-11 (bottleneck doctor): was 30. Every project re-checks its stamps (2000 stats) and the busy workspace rescans (0.68 s
# alone, several s in the contended server) under one lock; a server sample caught ~8 refresh threads queued on it at once.
STALE_RECHECK_S = 300
_checked = {}
_refreshing = set()
_cache_hits = 0
_cache_misses = 0


def _sort(values):
    return sorted(values, key=lambda value: (value.casefold(), value))


def _stamp(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def _normal_rel(value):
    """A safe project-relative POSIX path, or None."""
    if not isinstance(value, str):
        return None
    value = value.strip().replace("\\", "/")
    if not value:
        return None
    path = PurePosixPath(value)
    if not path.parts:  # PurePosixPath normalizes "." and "./" to no parts.
        return "."
    if path.is_absolute() or ".." in path.parts or ":" in path.parts[0]:
        return None
    normal = path.as_posix().strip("/")
    return normal if normal and normal != "." else "."


def _read_override(root):
    path = root / OVERRIDE_REL
    errors = []
    try:
        if path.stat().st_size > 64 * 1024:
            return {}, [f"{OVERRIDE_REL} is larger than 64 KiB"]
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, errors
    except (OSError, ValueError) as exc:
        return {}, [f"cannot read {OVERRIDE_REL}: {exc}"]
    if not isinstance(data, dict):
        return {}, [f"{OVERRIDE_REL} must contain a JSON object"]
    source = data.get("capabilities", data)
    if not isinstance(source, dict):
        return {}, ["capabilities override must be a JSON object"]

    aliases = {"runs": "run_ledgers", "ledgers": "run_ledgers"}
    overrides = {}
    for original, raw in source.items():
        category = aliases.get(original, original)
        if category not in CATEGORIES:
            continue
        if isinstance(raw, dict):
            raw = raw.get("paths", raw.get("roots"))
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            errors.append(f"{category} override must be a list of paths")
            continue
        paths = []
        for value in raw:
            rel = _normal_rel(value)
            if rel is None:
                errors.append(f"ignored unsafe {category} path: {value!r}")
            elif rel not in paths:
                paths.append(rel)
        overrides[category] = tuple(paths)
    return overrides, errors


def _under(rel, configured):
    folded = rel.casefold()
    for base in configured:
        base = base.casefold().rstrip("/")
        if base == "." or folded == base or folded.startswith(base + "/"):
            return True
    return False


def _default_root(rel, category):
    folded = rel.casefold()
    parts = folded.split("/")
    original_parts = rel.split("/")
    candidates = []
    for configured in DEFAULT_PATHS[category]:
        configured = configured.casefold()
        if "/" in configured:
            if folded == configured or folded.startswith(configured + "/"):
                candidates.append("/".join(original_parts[:len(configured.split("/"))]))
        elif configured in parts:
            index = parts.index(configured)
            candidates.append("/".join(original_parts[:index + 1]))
    return min(candidates, key=lambda path: (path.count("/"), path.casefold())) \
        if candidates else None


def _run_ledger(name):
    path = Path(name)
    if path.suffix.casefold() != ".jsonl":
        return False
    stem = path.stem.casefold().replace("-", "_")
    return stem in {"run", "runs", "experiment", "experiments", "run_ledger",
                    "experiment_runs", "run_history"} or stem.startswith("runs_")


def _allowed_dir(rel, name, depth, excludes):
    folded = name.casefold()
    if name.startswith(".") or folded in SKIP_DIRS:
        return False, "ignored"
    if depth >= MAX_DEPTH:
        return False, "limit"
    rel_folded = rel.casefold()
    for excluded in excludes:
        excluded = excluded.casefold().rstrip("/")
        if rel_folded == excluded or rel_folded.startswith(excluded + "/"):
            return False, "ignored"
    return True, ""


def _scan(root, overrides, excludes):
    files = {category: set() for category in CATEGORIES}
    counts = {category: 0 for category in CATEGORIES}
    artifact_truncated = {category: False for category in CATEGORIES}
    roots = {category: set() for category in CATEGORIES}
    directories = set()
    watched = {root / OVERRIDE_REL: _stamp(root / OVERRIDE_REL)}
    queue = deque([(root, "", 0)])
    dirs_seen = files_seen = skipped_dirs = 0
    truncated = False

    while queue:
        directory, rel_dir, depth = queue.popleft()
        watched[directory] = _stamp(directory)
        dirs_seen += 1
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator,
                                 key=lambda entry: (entry.name.casefold(), entry.name))
        except OSError:
            continue
        stop = False
        for entry in entries:
            rel = f"{rel_dir}/{entry.name}".strip("/")
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                allowed, reason = _allowed_dir(rel, entry.name, depth, excludes)
                if not allowed:
                    skipped_dirs += 1
                    truncated = truncated or reason == "limit"
                    continue
                if dirs_seen + len(queue) >= MAX_DIRS:
                    skipped_dirs += 1
                    truncated = True
                    continue
                directories.add(rel)
                queue.append((Path(entry.path), rel, depth + 1))
                continue
            if not is_file:
                continue
            if files_seen >= MAX_FILES:
                truncated = True
                stop = True
                break
            files_seen += 1
            suffix = Path(entry.name).suffix.casefold()

            for category in CATEGORIES:
                configured = overrides.get(category)
                if configured is not None:
                    if not _under(rel, configured):
                        continue
                    exact = rel.casefold() in {item.casefold() for item in configured}
                    match = exact or category == "results" \
                        or (category == "literature" and suffix in _LITERATURE_ROOT_EXTS) \
                        or (category == "scripts" and suffix in _SCRIPT_EXTS) \
                        or (category == "figures" and suffix in _FIGURE_EXTS) \
                        or (category == "run_ledgers" and suffix == ".jsonl")
                    if match:
                        counts[category] += 1
                        if len(files[category]) < MAX_ARTIFACTS:
                            files[category].add(rel)
                        else:
                            artifact_truncated[category] = True
                    continue

                conventional = _default_root(rel, category)
                match = False
                if category == "literature":
                    match = suffix in _LITERATURE_EXTS or (
                        conventional is not None and suffix in _LITERATURE_ROOT_EXTS)
                elif category == "scripts":
                    match = suffix in _SCRIPT_EXTS
                elif category == "results":
                    match = conventional is not None
                elif category == "figures":
                    match = suffix in _FIGURE_EXTS
                elif category == "run_ledgers":
                    match = _run_ledger(entry.name)
                if match:
                    counts[category] += 1
                    if len(files[category]) < MAX_ARTIFACTS:
                        files[category].add(rel)
                    else:
                        artifact_truncated[category] = True
                    root = rel if category == "run_ledgers" else (
                        conventional or rel.rpartition("/")[0] or ".")
                    roots[category].add(root)
        if stop:
            break

    # Empty conventional/overridden directories are still useful capability
    # roots: a pane can use them as the deterministic destination for a write.
    for category in CATEGORIES:
        configured = overrides.get(category)
        choices = configured if configured is not None else DEFAULT_PATHS[category]
        for rel in directories:
            if configured is not None and rel.casefold() in {
                    choice.casefold() for choice in choices}:
                roots[category].add(rel)
            elif configured is None and _default_root(rel, category) == rel:
                roots[category].add(rel)
        if configured is not None:
            for rel in files[category]:
                exact_file = rel.casefold() in {
                    choice.casefold() for choice in choices}
                roots[category].add(rel if category == "run_ledgers" and exact_file
                                    else rel.rpartition("/")[0] or ".")

    return files, counts, roots, artifact_truncated, watched, {
        "directories": dirs_seen,
        "files": files_seen,
        "skipped_directories": skipped_dirs,
        "truncated": truncated,
    }


def _cache_valid(entry):
    return all(_stamp(path) == stamp for path, stamp in entry["watched"].items())


def _refresh(root, exclude, key):
    try:
        discover(root, exclude=exclude)
    except (OSError, ValueError):
        pass
    finally:
        _checked[key] = time.monotonic()
        _refreshing.discard(key)


def discover(root, *, exclude=(), stale_ok=False):
    """Return the cached capability manifest for a project directory.

    Every path in the result is project-relative and uses ``/`` separators.
    ``exclude`` is for containers such as the workspace root, where nested
    projects must not be reported as capabilities of their parent.
    """
    global _cache_hits, _cache_misses
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError(f"project root is not a directory: {root}")
    excludes = tuple(filter(None, (_normal_rel(item) for item in exclude)))
    key = str(root).casefold(), tuple(item.casefold() for item in excludes)
    if stale_ok:
        entry = _cache.get(key)                  # no lock: a rescan holding it must not block this
        if entry:
            if time.monotonic() - _checked.get(key, 0) > STALE_RECHECK_S and key not in _refreshing:
                _refreshing.add(key)
                threading.Thread(target=_refresh, args=(root, exclude, key), daemon=True,
                                 name="capabilities-refresh").start()
            return entry["manifest"]
    with _cache_lock:
        entry = _cache.get(key)
        if entry and _cache_valid(entry):
            _cache_hits += 1
            return entry["manifest"]

        _cache_misses += 1
        overrides, errors = _read_override(root)
        files, counts, roots, artifact_truncated, watched, scan = _scan(
            root, overrides, excludes)
        manifest = {
            "version": VERSION,
            "root": str(root),
            "override": {
                "path": OVERRIDE_REL,
                "applied": _sort(overrides),
                "errors": errors,
            },
            "limits": {"depth": MAX_DEPTH, "directories": MAX_DIRS,
                       "files": MAX_FILES, "artifacts_per_capability": MAX_ARTIFACTS},
            "scan": scan,
        }
        for category in CATEGORIES:
            configured = overrides.get(category, DEFAULT_PATHS[category])
            artifact_files = _sort(files[category])
            manifest[category] = {
                "available": bool(artifact_files or roots[category]),
                "count": counts[category],
                "roots": _sort(roots[category]),
                "files": artifact_files,
                "configured": list(configured),
                "overridden": category in overrides,
                "truncated": scan["truncated"] or artifact_truncated[category],
            }
        _cache[key] = {"manifest": manifest, "watched": watched}
        _checked[key] = time.monotonic()
        return manifest


def summary(manifest):
    """Small capability view suitable for the project chooser bootstrap."""
    return {
        category: {key: manifest[category][key]
                   for key in ("available", "count", "overridden", "truncated")}
        for category in CATEGORIES
    }


def clear_cache():
    """Drop discovery state (primarily useful when replacing a workspace in tests)."""
    global _cache_hits, _cache_misses
    with _cache_lock:
        _cache.clear()
        _cache_hits = _cache_misses = 0


def cache_info():
    with _cache_lock:
        return {"entries": len(_cache), "hits": _cache_hits, "misses": _cache_misses}
