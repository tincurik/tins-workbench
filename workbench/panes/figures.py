"""Figure gallery: every declared image artifact, grouped by what it is ABOUT.

Three axes were tangled together here until 2026-08-31, and untangling them is
the whole point of this module:

  TOPIC       what the figure is about — spectra, curves, genomics.  THE GROUPING.
  PURPOSE     what it is for — a paper figure, a supplement, a report, a probe.
  PROVENANCE  which script wrote it, and how solidly we know that.

Grouping used to be "the lane of the producing script", which is provenance
wearing a topic's clothes: `figures/code/publication_figures.py` and
`reports/code/generate_report.py` are generic multi-topic generators, so 37 of
131 figures collapsed into two buckets named after a directory, and nine more
fell into "unfiled" because no surviving script mentions their stem.

Topic now comes from a rules file the user owns — `registry/figure_topics.tsv`
in the project, same shape and same first-match-wins-in-file-order convention as
`registry/lanes.tsv`. Resolution: pin -> stem/path rule -> lane of the producing
script -> unfiled. Provenance is LAST on purpose; letting it win is what made
the mess. A project with no rules file falls back to grouping by directory, then
by provenance, and never invents my-project topics for itself.
"""
import fnmatch
import hashlib
import io
import mimetypes
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

import atomic
import core

PANE = {"id": "figures", "hideFromNav": True, "title": "Figures", "order": 30, "scope": "project",
        "hint": "Every figure, grouped by topic, faceted, zoomable"}

# Used when core.capabilities() has not yet been integrated (and by old
# standalone imports). These match capability discovery's documented defaults;
# reports/plots remains explicit because it is a common nested layout.
FIG_ROOTS = ("figures", "qc/figures", "reports/plots", "plots", "charts",
             "images", "visuals")
FROZEN_ROOTS = {"qc/figures"}

# Legacy source locations for an unintegrated checkout of capability discovery.
# (glob, archived?) — archived code still counts as provenance; a figure it
# produced is "archived", never "unfiled".
CODE_GLOBS = (("qc/code/*.py", False),
              ("figures/code/*.py", False),
              ("archive/**/*.py", True),
              ("reports/code/*.py", False))

OVERRIDE_REL = "registry/project_capabilities.json"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".tif", ".tiff"}
SOURCE_BYTES = 2 * 1024 * 1024

RULES_REL = "registry/figure_topics.tsv"

MIN_PREFIX = 8          # filenames are built as f"{stem}_{variant}.png"
THUMB_W = 420

_scan_cache = {}        # pid -> (signature, payload)
_manifest_cache = {}    # pid -> (capability object, root, figures, sources)
_legacy_manifest_cache = {}  # kept for test cleanup compatibility
_root_cache = {}        # pid -> Path; core.proot() shells out to git per call
_THUMBS = Path(tempfile.gettempdir()) / "wb-figthumbs"


def _root(pid):
    """core.proot() runs `git log` for every project; a grid of 131 thumbnails
    must not pay that 131 times."""
    if pid not in _root_cache:
        _root_cache[pid] = core.proot(pid)
    return _root_cache[pid]


# ── provenance ────────────────────────────────────────────────────────
def _normal_rel(value):
    """A project-relative POSIX path, or None for an unsafe manifest value."""
    if not isinstance(value, str):
        return None
    value = value.strip().replace("\\", "/")
    if not value:
        return None
    rel = PurePosixPath(value)
    if rel.is_absolute() or ".." in rel.parts or (rel.parts and rel.parts[0].endswith(":")):
        return None
    value = rel.as_posix().strip("/")
    return value if value and value != "." else "."


def _legacy_capabilities(root):
    """Fallback when core.capabilities is absent: delegate to project_capabilities.discover()."""
    try:
        import project_capabilities
    except ImportError:
        from workbench import project_capabilities
    return project_capabilities.discover(root)


# Capability discovery calls any folder of images a figure root. The Figures pane
# shows only folders named like figure folders, and never vendored copies: the
# whole-workspace manifest otherwise brings in pdf.js icons, probe screenshots,
# manuals and competitors' repos (3132 images, a 5-minute cold build; 2026-10-04).
FIGURE_DIR_NAMES = {"figures", "figure", "figs", "fig", "plots", "charts", "visuals"}
VENDORED_DIR_NAMES = {"ext_repo", "_site", "pdfjs", "node_modules", "site-packages"}


def _figure_dir(rel_dir):
    parts = {part.casefold() for part in PurePosixPath(rel_dir).parts}
    return bool(parts & FIGURE_DIR_NAMES) and not parts & VENDORED_DIR_NAMES


def _vendored(rel):
    return bool({part.casefold() for part in PurePosixPath(rel).parts}
                & VENDORED_DIR_NAMES)


def _shown_figures(capabilities):
    figures = capabilities.get("figures") or {}
    scripts = capabilities.get("scripts") or {}
    if not figures.get("overridden"):
        figures = {**figures,
                   "files": [rel for rel in figures.get("files", ()) if isinstance(rel, str)
                             and _figure_dir(PurePosixPath(rel).parent.as_posix())],
                   "roots": [rel for rel in figures.get("roots", ())
                             if isinstance(rel, str) and _figure_dir(rel)]}
    # Provenance is only read for shown figures; vendored code never made ours.
    if not scripts.get("overridden"):
        files = [rel for rel in scripts.get("files", ())
                 if isinstance(rel, str) and not _vendored(rel)] if figures["files"] else []
        scripts = {**scripts, "files": files}
    return {**capabilities, "figures": figures, "scripts": scripts}


_shown_cache = {}


def _capabilities(pid, root):
    discover = getattr(core, "capabilities", None)
    full = discover(pid) if discover else _legacy_capabilities(root)
    # Same object back while the manifest is valid, so _manifest_layout's
    # identity cache keeps hitting.
    hit = _shown_cache.get(pid)
    if hit and hit[0] is full:
        return hit[1]
    shown = _shown_figures(full)
    _shown_cache[pid] = (full, shown)
    return shown


def _manifest_paths(root, capabilities, category, extensions=None):
    """Safe `(declared relative path, resolved path)` pairs from a capability."""
    out, seen = [], set()
    for raw in capabilities.get(category, {}).get("files", ()):
        rel = _normal_rel(raw)
        if rel is None or rel in seen:
            continue
        if extensions is not None and Path(rel).suffix.lower() not in extensions:
            continue
        try:
            path = core.safe(root, rel)
        except (OSError, ValueError):
            continue
        seen.add(rel)
        out.append((rel, path))
    return out


def _sources(root, capabilities):
    """[(project-relative path, archived, text)] for declared source areas."""
    out = []
    for rel, p in _manifest_paths(root, capabilities, "scripts"):
        try:
            with p.open("r", encoding="utf-8", errors="replace") as handle:
                txt = handle.read(SOURCE_BYTES)
        except (OSError, UnicodeError):
            txt = ""
        archived = "archive" in PurePosixPath(rel.casefold()).parts
        out.append((p, archived, txt.casefold()))
    return out


def _keys(stem):
    """Longest-first search keys: the whole stem, then shorter prefixes."""
    return [stem[:n] for n in range(len(stem), MIN_PREFIX - 1, -1)]


def _attribute(stem, sources):
    """The script that most likely writes <stem>.png, or None.

    Longest matching prefix wins over source order, so a specific script beats
    a generic one that merely mentions a common prefix. Within one prefix,
    a script whose own filename carries the key beats one that just mentions
    it in a string.
    """
    stem = stem.casefold()
    keys = _keys(stem)
    if not keys:
        return None
    # Every key starts with the shortest one, so a source without it holds
    # none of them; the rest never needs a search per key.
    sources = [s for s in sources if keys[-1] in s[2]]
    for key in keys:
        hits = [(p, a) for p, a, t in sources if key in t]
        if not hits:
            continue
        def rank(pa):
            source_stem = pa[0].stem.casefold()
            return (source_stem != key,
                    not (source_stem.startswith(key) or
                         source_stem in stem or stem in source_stem),
                    abs(len(source_stem) - len(key)))
        hits.sort(key=lambda pa: (*rank(pa), pa[0].as_posix().casefold()))
        best = rank(hits[0])
        ambiguous = sum(rank(hit) == best for hit in hits) > 1
        p, archived = hits[0]
        confidence = "ambiguous" if ambiguous else (
            "stem" if key == stem else "prefix")
        return p, archived, len(key), confidence
    return None


def _lane_lookup(root):
    """lane_of() from the project's own tooling, if it ships any."""
    tools = root / "tools"
    if not (tools / "pg.py").exists():
        return None
    sys.path.insert(0, str(tools))
    try:
        import importlib
        pg = importlib.import_module("pg")
        importlib.reload(pg)
        table = pg.lanes()
        return lambda name: pg.lane_of(name, table)
    except Exception:
        return None
    finally:
        if str(tools) in sys.path:
            sys.path.remove(str(tools))


# ── the topic map ─────────────────────────────────────────────────────
def _rules(root):
    """Parse registry/figure_topics.tsv, or None if the project has no map.

    Deliberately dumb: comments, blank lines, tab-separated, first match wins in
    file order. The user edits this file by hand and must be able to predict it.
    """
    try:
        p = core.safe(root, RULES_REL)
    except ValueError:
        return None
    if not p.is_file():
        return None
    topics, match, lane, pin, facets = [], [], [], [], {}
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        f = [c.strip() for c in raw.split("\t")]
        if len(f) < 3:
            continue
        kind, ident, value = f[0].lower(), f[1], f[2]
        note = f[3] if len(f) > 3 else ""
        pats = value.lower().split()
        if kind == "topic":
            topics.append({"id": ident, "label": value, "blurb": note})
        elif kind == "match":
            match.append((ident, pats))
        elif kind == "lane":
            lane.append((ident, pats))
        elif kind == "pin":
            pin.append((ident, pats))
        elif kind in ("purpose", "scheme", "cohort"):
            facets.setdefault(kind, []).append((ident, pats))
    if not topics:
        return None
    return {"file": RULES_REL, "topics": topics, "match": match,
            "lane": lane, "pin": pin, "facets": facets}


def _hits(pats, stem, path, script):
    """One glob against one figure.

    A pattern with a slash addresses the project-relative PATH, `script:` the
    producing script, anything else the STEM. Three namespaces, no ambiguity,
    and the file says so at the top.
    """
    for pat in pats:
        if pat.startswith("script:"):
            target, pat = script, pat[7:]
        elif "/" in pat:
            target = path
        else:
            target = stem
        if target and fnmatch.fnmatchcase(target, pat):
            return True
    return False


def _facet(rules, kind, stem, path, script):
    for value, pats in (rules["facets"].get(kind) or ()):
        if _hits(pats, stem, path, script):
            return value
    return ""


def _topic(rules, stem, path, script, lane):
    """pin -> match -> lane of the producing script -> unfiled."""
    for tid, pats in rules["pin"]:
        if _hits(pats, stem, path, script):
            return tid, "pin"
    for tid, pats in rules["match"]:
        if _hits(pats, stem, path, script):
            return tid, "rule"
    if lane:
        for tid, pats in rules["lane"]:
            if lane.lower() in pats:
                return tid, "lane"
    return "unfiled", "none"


def _generic_topic(f):
    """No topic map: group by directory, then by provenance. Never invents a
    my-project topic for a project that has none."""
    if f["dir"]:
        return f["dir"]
    if f["lane"]:
        return f["lane"]
    if f["script"]:
        return Path(f["script"]).parent.as_posix() or f["root"]
    return f["root"]


# ── scanning ──────────────────────────────────────────────────────────
def _declared_roots(root, capabilities):
    roots = []
    for raw in capabilities.get("figures", {}).get("roots", ()):
        rel = _normal_rel(raw)
        if rel is None:
            continue
        try:
            core.safe(root, rel)
        except (OSError, ValueError):
            continue
        if rel not in roots:
            roots.append(rel)
    return sorted(roots, key=lambda rel: (len(PurePosixPath(rel).parts),
                                          rel.casefold(), rel))


def _figure_files(root, capabilities):
    """Manifest figures in the route's historical `(root, base, path, rel)` shape."""
    roots = _declared_roots(root, capabilities)
    out = []
    for path_rel, p in _manifest_paths(root, capabilities, "figures", IMAGE_EXTS):
        candidates = [rel for rel in roots if rel == "." or path_rel == rel
                      or path_rel.startswith(rel.rstrip("/") + "/")]
        specific = [rel for rel in candidates if rel != "."]
        rel_root = (specific[0] if specific else candidates[0]) if candidates else (
            PurePosixPath(path_rel).parent.as_posix() or ".")
        try:
            base = core.safe(root, rel_root)
            rel = p.relative_to(base)
        except (OSError, ValueError):
            continue
        out.append((rel_root, base, p, rel))
    return sorted(out, key=lambda item: item[2].as_posix().casefold())


def _identity(path):
    try:
        stat = path.stat()
        return (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size,
                getattr(stat, "st_ino", 0))
    except OSError:
        return None


def _signature(root, capabilities, figure_files, source_files):
    """Per-file key over the bounded capability manifest.

    Capability discovery notices directory membership changes. These identities
    additionally notice an older same-name file being overwritten, which a
    count/maximum-mtime key cannot do. No recursive glob runs on a warm request.
    """
    controls = []
    for rel in (RULES_REL, "registry/lanes.tsv", "tools/pg.py"):
        # Constants, not request or manifest input: joining directly avoids
        # resolving three usually-missing paths on every warm request.
        controls.append((rel, _identity(root / rel)))
    figures = tuple(((Path(rel_root) / rel).as_posix(), _identity(p))
                    for rel_root, _, p, rel in figure_files)
    sources = tuple((rel, _identity(p)) for rel, p in source_files)
    manifest = tuple(
        (category,
         tuple(capabilities.get(category, {}).get("files", ())),
         tuple(capabilities.get(category, {}).get("roots", ())))
        for category in ("figures", "scripts")
    )
    override = capabilities.get("override", {})
    return (str(root), manifest, figures, sources, tuple(controls),
            override.get("path"), tuple(override.get("errors", ())))


def _manifest_layout(pid, root, capabilities):
    """Validate manifest paths once; core returns the same object while valid."""
    hit = _manifest_cache.get(pid)
    if hit and hit[0] is capabilities and hit[1] == root:
        return hit[2], hit[3]
    figures = _figure_files(root, capabilities)
    sources = _manifest_paths(root, capabilities, "scripts")
    _manifest_cache[pid] = (capabilities, root, figures, sources)
    return figures, sources


def _tally(figs, field):
    """[[value, n]] for one field, commonest first, blanks dropped."""
    c = {}
    for f in figs:
        v = f.get(field)
        if v:
            c[v] = c.get(v, 0) + 1
    return sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))


def _scan(pid):
    root = _root(pid)
    capabilities = _capabilities(pid, root)
    figure_files, source_files = _manifest_layout(pid, root, capabilities)
    sig = _signature(root, capabilities, figure_files, source_files)
    hit = _scan_cache.get(pid)
    if hit and hit[0] == sig:
        return dict(hit[1], cached=True)

    t0 = time.time()
    resolved_root = Path(root).resolve()
    sources = _sources(root, capabilities)
    lane_of = _lane_lookup(root)
    rules = _rules(root)
    figs = []
    for rel_root, base, p, rel in figure_files:
        try:
            st = p.stat()
        except OSError:
            continue
        stem = p.stem
        got = _attribute(stem, sources)
        script = lane = None
        archived = False
        matched = 0
        confidence = "none"
        if got:
            sp, archived, matched, confidence = got
            try:
                script = sp.relative_to(resolved_root).as_posix()
            except ValueError:
                script = sp.name
            if not archived and lane_of:
                lane = lane_of(sp.name)
        path = (Path(rel_root) / rel).as_posix()
        weak = bool(got) and (confidence != "stem" or
                              matched < max(MIN_PREFIX + 2, len(stem) - 2))
        try:
            fdate = time.strftime("%Y-%m-%d", time.localtime(st.st_mtime))
        except (OSError, ValueError, OverflowError):
            fdate = ""
        f = {
            "root": rel_root,
            "rel": rel.as_posix(),
            "path": path,
            "stem": stem,
            "dir": rel.parent.as_posix() if rel.parent.as_posix() != "." else "",
            "size": st.st_size,
            "mtime": st.st_mtime,
            "date": fdate,
            "frozen": any(path.casefold() == frozen.casefold() or
                          path.casefold().startswith(frozen.casefold() + "/")
                          for frozen in FROZEN_ROOTS),
            "script": script,
            "lane": lane or "",
            "archived": bool(archived),
            # a short prefix match is a guess, not a fact — the UI flags it
            "weak": weak,
            "provenance": confidence,
        }
        low_stem, low_path = stem.lower(), path.lower()
        low_script = (script or "").lower()
        if rules:
            tid, how = _topic(rules, low_stem, low_path, low_script, lane)
            f["topic"], f["filed"] = tid, how
            f["purpose"] = _facet(rules, "purpose", low_stem, low_path, low_script)
            f["scheme"] = _facet(rules, "scheme", low_stem, low_path, low_script)
            f["cohort"] = _facet(rules, "cohort", low_stem, low_path, low_script)
        else:
            f["topic"], f["filed"] = _generic_topic(f), "dir"
            f["purpose"] = f["scheme"] = f["cohort"] = ""
        # status is a set of flags, not a scale: a figure can be frozen AND
        # weakly attributed, and the filter has to be able to ask for either.
        flags = []
        if archived:
            flags.append("archived")
        if f["frozen"]:
            flags.append("frozen")
        if not archived and not f["frozen"]:
            flags.append("current")
        if weak:
            flags.append("weak")
        if not script:
            flags.append("unsourced")
        f["flags"] = flags
        figs.append(f)

    # topic order comes from the rules file; a project without one is ordered
    # by size, which is the only sensible default for a directory listing.
    counts = {}
    for f in figs:
        counts[f["topic"]] = counts.get(f["topic"], 0) + 1
    if rules:
        order = [dict(t, n=counts.get(t["id"], 0)) for t in rules["topics"]]
        order = [t for t in order if t["n"]]
        seen = {t["id"] for t in order}
        for tid, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
            if tid not in seen:
                order.append({"id": tid, "label": tid, "blurb": "", "n": n})
    else:
        order = [{"id": tid, "label": tid, "blurb": "", "n": n}
                 for tid, n in sorted(counts.items(),
                                      key=lambda kv: (-kv[1], kv[0]))]

    flagc = {}
    for f in figs:
        for fl in f["flags"]:
            flagc[fl] = flagc.get(fl, 0) + 1
    payload = {
        "figures": figs,
        "topics": order,
        "facets": {
            "purpose": _tally(figs, "purpose"),
            "scheme": _tally(figs, "scheme"),
            "cohort": _tally(figs, "cohort"),
            "status": sorted(flagc.items(), key=lambda kv: (-kv[1], kv[0])),
        },
        "scripts": _tally(figs, "script"),
        "lanes": _tally(figs, "lane"),
        "roots": sorted({f["root"] for f in figs}),
        "n_scripts": len(sources),
        "unsourced": sum(1 for f in figs if not f["script"]),
        "unfiled": sum(1 for f in figs if f["topic"] == "unfiled"),
        "rules": rules["file"] if rules else None,
        "scan_ms": round((time.time() - t0) * 1000),
        "thumbs": _pillow() is not None,
    }
    _scan_cache[pid] = (sig, payload)
    return dict(payload, cached=False)


# ── routes ────────────────────────────────────────────────────────────
def _list(q):
    return _scan((q.get("project") or ["workspace"])[0])


def _resolve(q):
    """Project-relative figure path -> absolute, refusing anything outside a
    declared figure root."""
    pid = (q.get("project") or ["workspace"])[0]
    root = _root(pid)
    rel_root = _normal_rel((q.get("root") or [""])[0])
    rel = _normal_rel((q.get("rel") or [""])[0])
    if rel_root is None or rel is None or rel == ".":
        raise ValueError("invalid figure path")
    full = (PurePosixPath(rel_root) / rel).as_posix() \
        if rel_root != "." else rel
    capabilities = _capabilities(pid, root)
    declared = {item for item in
                (_normal_rel(raw) for raw in
                 capabilities.get("figures", {}).get("files", ())) if item}
    if full not in declared or Path(full).suffix.lower() not in IMAGE_EXTS:
        raise ValueError(f"not a declared figure: {full}")
    p = core.safe(root, full)
    try:
        if not p.is_file():
            raise ValueError(f"no such figure: {(q.get('rel') or [''])[0]}")
    except OSError:
        raise ValueError(f"no such figure: {(q.get('rel') or [''])[0]}")
    return p


def _ctype(p):
    return mimetypes.guess_type(p.name)[0] or "application/octet-stream"


NO_BROWSER = {".tif", ".tiff"}     # image files Chrome cannot show


def _cache_path(p, tag, ext):
    try:
        st = p.stat()
    except OSError:
        raise ValueError(f"no such figure: {p.name}")
    key = hashlib.sha1(f"{p}|{st.st_mtime_ns}|{st.st_ctime_ns}|{st.st_size}|{getattr(st, 'st_ino', 0)}|{tag}".encode()).hexdigest()
    return _THUMBS / f"{key}.{ext}"


def _save_cache(cached, body):
    try:
        _THUMBS.mkdir(parents=True, exist_ok=True)
        atomic.write_bytes(cached, body)     # never a half-written file a later request serves
    except OSError:
        pass


def _raw(q):
    """The figure at full size for the viewer. A TIFF goes out as a full-size PNG, made once and cached like a thumb."""
    p = _resolve(q)
    Image = _pillow()
    if p.suffix.lower() not in NO_BROWSER or Image is None:
        return (200, _ctype(p), p)
    cached = _cache_path(p, "full", "png")
    if cached.is_file():
        return (200, "image/png", cached)
    try:
        with Image.open(p) as im:
            im.load()
            conv = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
            buf = io.BytesIO()
            conv.save(buf, "PNG", optimize=False, compress_level=6)
            body = buf.getvalue()
    except Exception:
        return (200, _ctype(p), p)
    _save_cache(cached, body)
    return (200, "image/png", body)


def _pillow():
    try:
        from PIL import Image
        return Image
    except Exception:
        return None


def _thumb(q):
    """Downscaled preview. 131 figures are 40 MB at full size; the grid must
    never ship that, so thumbs are made once and cached on disk."""
    p = _resolve(q)
    Image = _pillow()
    if Image is None:
        return (200, _ctype(p), p)
    try:
        w = max(80, min(900, int((q.get("w") or [THUMB_W])[0])))
    except (ValueError, TypeError):
        w = THUMB_W
    cached = _cache_path(p, w, "webp")
    if cached.is_file():
        return (200, "image/webp", cached)
    try:
        with Image.open(p) as im:
            im.load()
            if im.mode in ("RGBA", "LA", "P"):
                rgba = im.convert("RGBA")
                flat = Image.new("RGB", rgba.size, (255, 255, 255))
                flat.paste(rgba, mask=rgba.split()[-1])
                out_im = flat
            else:
                out_im = im.convert("RGB")
            out_im.thumbnail((w, w * 3), Image.LANCZOS)
            buf = io.BytesIO()
            out_im.save(buf, "WEBP", quality=82, method=4)
            body = buf.getvalue()
    except Exception:
        return (200, _ctype(p), p)
    _save_cache(cached, body)
    return (200, "image/webp", body)


# ── reachable by sentence ─────────────────────────────────────────────
# See PANE_CONTRACT.md. The four facet rails and the topic rail are exactly
# what a sentence replaces here: "calibration figures from the QC era" is one
# line of typing against three chips and a scroll.
ASK = {
    "what": "every figure this project has produced, grouped by what it is "
            "about, with the script that wrote each one",
    "filters": {
        "q": {"type": "text",
              "what": "free text over figure name, folder, topic, purpose and "
                      "the producing script"},
        "topic": {"type": "vocab", "from": "topics",
                  "what": "what the figure is ABOUT — the grouping"},
        "purpose": {"type": "vocab", "from": "purpose",
                    "what": "what the figure is for"},
        "scheme": {"type": "vocab", "from": "scheme",
                   "what": "validation scheme the figure reports"},
        "cohort": {"type": "vocab", "from": "cohort",
                   "what": "the cohort axis the figure splits on"},
        "status": {"type": "vocab", "from": "status",
                   "what": "provenance status: frozen = the pre-2026-08-28 qc "
                           "era, current = live figures/, unsourced = no "
                           "surviving script writes it"},
        "script": {"type": "text",
                   "what": "part of the path of the script that wrote it"},
        "sort": {"type": "enum", "values": ["new", "old", "name", "big"],
                 "what": "new = newest first (default), name = natural order"},
    },
    "examples": ["figures about calibration", "the frozen qc figures",
                 "paper figures on genomics", "spectra plots"],
    "shots": [
        '"figures about calibration" -> {"pane":"figures","filters":'
        '{"q":"calibration"},"say":"calibration figures"}',
        '"the frozen qc figures" -> {"pane":"figures","filters":'
        '{"status":"frozen"},"say":"frozen figures"}',
        '"paper figures on genomics" -> {"pane":"figures","filters":'
        '{"purpose":"paper","topic":"genomics"},"say":"genomics paper figures"}',
    ],
}


def ask_vocab(pid):
    """Live facet values — the chips a person would otherwise click."""
    try:
        d = _scan(pid)
    except Exception:
        return {}
    fac = d.get("facets") or {}
    take = lambda k: [v for v, _n in (fac.get(k) or [])][:24]
    topics = [t["id"] for t in (d.get("topics") or [])][:40]
    scripts = sorted({(s or "").split("/")[-1] for s, _n in (d.get("scripts") or [])})
    notes = [f"{len(d.get('figures') or [])} figures in "
             f"{' + '.join(d.get('roots') or [])}, {len(topics)} topics"]
    if scripts:
        notes.append("scripts that write them: " + ", ".join(scripts[:18]))
    return {"topics": topics, "purpose": take("purpose"), "scheme": take("scheme"),
            "cohort": take("cohort"), "status": take("status"), "notes": notes}


def _reveal(q, body):
    """Open File Explorer on the figure's folder with the figure selected.

    Only a path inside a declared figure root gets through (_resolve). The
    command line is passed as one string because explorer.exe wants
    `/select,"C:\\a b\\c.png"` and list2cmdline would quote the whole switch.
    Windows filenames cannot contain a double quote, so the quoting holds."""
    b = body if isinstance(body, dict) else {}
    try:
        p = _resolve(dict(q, root=[b.get("root", "")], rel=[b.get("rel", "")]))
    except ValueError as e:
        return {"ok": False, "msg": str(e)}
    try:
        subprocess.Popen(f'explorer.exe /select,"{p}"', shell=False, close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError as e:
        return {"ok": False, "msg": f"explorer failed: {e}"}
    return {"ok": True, "msg": f"showing {p.name} in Explorer"}


ROUTES = {"/api/figures/list": _list,
          "/api/figures/raw": _raw,
          "/api/figures/thumb": _thumb,
          "/api/figures/reveal": _reveal}
