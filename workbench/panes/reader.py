"""PDF reader wired to the Reading Bridge — the agent sees the page you see.

The VS Code Reading Bridge extension writes ~/.claude/reading-state.json so an
agent always knows which page the user is looking at. This pane writes THE SAME
FILE THE SAME WAY, so whichever reader is open — the extension or this pane —
there is exactly one current page. Anything else (two readers, two truths) is
worse than no reader at all.

Rendering happens in the BROWSER, with the vendored PDF.js (see
static/vendor/pdfjs/README.md) — that is what buys continuous scroll, a real
text layer, working links and find-in-document. The server's jobs are three:
hand over the raw bytes, find the PDFs, and extract the page text that gets
published to the bridge. That last one stays server-side on purpose: one
extractor, one answer, whichever window or split cell did the publishing.

It does NOT match the extension's text byte for byte, which was checked rather
than assumed: the extension joins pdf.js getTextContent() items in its webview,
and on p.239 of the book that is 2462 characters against PyMuPDF's 2428 — the
same words, different whitespace. Agreeing exactly would mean one extractor for
both readers, and that is a decision above this file.
"""
import base64
import importlib.util
import json
import os
import atomic
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:                     # Windows: the in-process lock alone
    fcntl = None

import core
from panes import surface as surface_commands

PANE = {"id": "reader", "hideFromNav": True, "title": "Reader", "order": 20, "scope": "workspace",
        "hint": "PDF reader — shares your page with the agent"}

STATE_FILE = Path.home() / ".claude" / "reading-state.json"
CACHE = Path(tempfile.gettempdir()) / "wb-reader-cache"
POSITIONS = CACHE / "positions.json"
PAGE_CACHE = CACHE / "pages"
MAX_BYTES = 400 * 1024 * 1024      # refuse to slurp something absurd into RAM
TEXT_LIMIT = 8000            # what the extension writes; match it exactly
MAX_PDFS = 300
MAX_DEPTH = 5
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "env",
             ".ipynb_checkpoints", "site-packages", ".mypy_cache", ".pytest_cache",
             "dist", "build", ".cache", ".idea", ".vscode-test"}

_meta_cache = {}             # (path, mtime_ns, size) -> {"total", "title"}
_open_docs = {}              # path -> (stamp, Document); LRU, MAX_OPEN deep
_doc_lock = threading.RLock()
MAX_OPEN = 2
_page_renderer = None
SURFACE_QUEUE = core.WS / "registry" / "surface"
# Starred folders: a JSON list of workspace-relative dirs. The picker stars
# these and lists them first; nothing else gets a star (2026-10-02).
FAVOURITES = core.WS / ".workbench" / "reader-favourites.json"


def _favourites():
    try:
        return {str(d).strip("/") for d in json.loads(FAVOURITES.read_text(encoding="utf-8"))}
    except (OSError, ValueError, TypeError):
        return set()


# Papers marked read with the Done button: {rel: "YYYY-MM-DD"} (2026-10-02).
READ_MARKS = core.WS / ".workbench" / "reader-read.json"
_marks_lock = threading.Lock()
_pos_lock = threading.Lock()


def _read_marks():
    try:
        d = json.loads(READ_MARKS.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


# ── pymupdf, imported lazily so a broken install degrades instead of 500 ──
def _fitz():
    import pymupdf as fitz
    return fitz


def _err(msg):
    return {"ok": False, "msg": str(msg)}


@contextmanager
def _opened(p):
    """A parsed Document, reused across requests.

    Re-parsing a 30 MB PDF took 0.85 s per page and every request paid it;
    cached it is ~15 ms. Two things this deliberately does:
      * opens from an in-memory stream, so no file handle is held open on a
        book the user may want to move or replace;
      * holds a lock for the whole use — MuPDF documents are not thread-safe
        and the server is threaded. Extractions are milliseconds, so
        serialising them costs nothing.
    """
    fitz = _fitz()
    st = p.stat()
    if st.st_size > MAX_BYTES:
        raise ValueError("pdf too large")
    stamp = (st.st_mtime_ns, st.st_size)
    with _doc_lock:
        ent = _open_docs.get(str(p))
        if ent and ent[0] == stamp:
            doc = ent[1]
        else:
            if ent:
                try:
                    ent[1].close()
                except Exception:
                    pass
            doc = fitz.open(stream=p.read_bytes(), filetype="pdf")
        _open_docs.pop(str(p), None)
        _open_docs[str(p)] = (stamp, doc)          # refresh LRU position
        while len(_open_docs) > MAX_OPEN:
            k = next(iter(_open_docs))
            if k == str(p):
                break
            try:
                _open_docs.pop(k)[1].close()
            except Exception:
                pass
        yield doc


# ── discovery ────────────────────────────────────────────────────────────
def _walk(base, depth=0):
    """Bounded recursive PDF walk. Cheap enough to run on every list call."""
    out = []
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return out
    for p in entries:
        try:
            if p.is_dir():
                if depth < MAX_DEPTH and p.name not in SKIP_DIRS \
                        and not p.name.startswith("."):
                    out += _walk(p, depth + 1)
            elif p.suffix.lower() == ".pdf":
                out.append(p)
        except OSError:
            continue
        if len(out) > MAX_PDFS:
            break
    return out


def _doc_meta(p):
    """Page count + embedded title, cached on (path, mtime, size)."""
    try:
        st = p.stat()
    except OSError:
        return {"total": None, "title": "", "err": "unreadable"}
    key = (str(p), st.st_mtime_ns, st.st_size)
    with _doc_lock:
        if key in _meta_cache: return _meta_cache[key]
    m = {"total": None, "title": "", "err": ""}
    try:
        # a lazy open, closed at once: listing must not pull whole books into
        # memory the way the render path deliberately does.
        with _fitz().open(p) as d:
            if d.needs_pass:
                m["err"] = "password protected"
            else:
                m["total"] = d.page_count
                m["title"] = (d.metadata or {}).get("title") or ""
    except Exception as e:                       # corrupt file, missing lib
        m["err"] = f"{type(e).__name__}: {e}"
    with _doc_lock:
        if len(_meta_cache) >= 512: _meta_cache.pop(next(iter(_meta_cache)))
        _meta_cache[key] = m
    return m


def _positions():
    try:
        d = json.loads(POSITIONS.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception: return {}


def _key(p):
    """One id per file: case folds only where the filesystem folds it (Windows). On Linux
    Paper.pdf and paper.pdf are two papers with two positions (01-12)."""
    return os.path.normcase(str(p))


def _remember(path, page):
    with _pos_lock:
        pos = _positions(); pos[_key(path)] = int(page)
        try: CACHE.mkdir(parents=True, exist_ok=True); atomic.write_text(POSITIONS, json.dumps(pos))
        except OSError: pass


def _rel(p):
    """Workspace-relative id for a pdf, or None if it lives outside."""
    try:
        return str(Path(p).resolve().relative_to(core.WS)).replace("\\", "/")
    except Exception:
        return None


def _resolve(rel):
    """Every user-supplied path lands here. Workspace-scoped, .pdf only."""
    p = core.safe(core.WS, rel)
    if p.suffix.lower() != ".pdf":
        raise ValueError("not a pdf")
    return p


def _renderer():
    """Load the Reading Bridge renderer without making its hyphenated folder a package."""
    global _page_renderer
    with _doc_lock:
        if _page_renderer is None:
            source = Path(__file__).resolve().parents[2] / "reading-bridge" / "render_page.py"
            spec = importlib.util.spec_from_file_location("workbench_reader_page_renderer", source)
            if not spec or not spec.loader: raise RuntimeError("page renderer is unavailable")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _page_renderer = module
        return _page_renderer


def _render_page_attachment(path, page, zoom=1.5):
    """Render one workspace PDF page for a vision-capable agent.

    ``path`` may come from the shared Reading Bridge state, so absolute paths
    are reduced to a workspace-relative id before passing through ``_resolve``.
    This intentionally refuses the extension's pages outside this workspace.
    """
    candidate = Path(str(path or ""))
    if candidate.is_absolute():
        try:
            rel = candidate.resolve().relative_to(core.WS.resolve()).as_posix()
        except (OSError, ValueError):
            raise ValueError("reader image is outside the workspace")
    else:
        rel = candidate.as_posix()
    pdf = _resolve(rel)
    if not pdf.is_file():
        raise ValueError(f"not found: {rel}")
    result = _renderer().render_cached(pdf, int(page), PAGE_CACHE, float(zoom))
    return {**result, "rel": _rel(pdf), "name": pdf.name}


# ── the reading bridge state file ────────────────────────────────────────
def _read_state():
    try:
        s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(s, dict):
            return {}
        s["rel"] = _rel(s.get("path") or "")
        return s
    except FileNotFoundError:
        return {}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def _write_state(pdf, page, total, text):
    """Atomic write of the exact shape the VS Code extension writes.

    Temp file + os.replace: an agent reading it mid-write must never see a
    half-written page. Failure is reported, never raised — an unwritable state
    file must not stop you reading.
    """
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    state = {"file": pdf.name, "path": str(pdf), "page": int(page),
             "total": int(total), "updatedAt": now.replace("+00:00", "Z"),
             "text": (text or "")[:TEXT_LIMIT]}
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(STATE_FILE, json.dumps(state, indent=2))
        return True, state
    except Exception as e:
        return False, {"err": f"{type(e).__name__}: {e}", **state}


# ── routes ───────────────────────────────────────────────────────────────
# ── bringing a file IN ───────────────────────────────────────────────────
# Everything this pane serves is workspace-scoped, and that boundary is worth
# keeping: the phone server exposes the same routes over Tailscale. So a paper
# sitting in Downloads is not opened where it lies — it is COPIED into the
# workspace first, and only these three folders may be copied from. The
# original is left alone (2026-09-02).
UPLOAD_MAX = 80 * 1024 * 1024


def _inbox(q):
    """Recent PDFs lying around on this machine, newest first."""
    return {"ok": True, "files": core.inbox({".pdf"}), "dests": _dests(),
            "roots": [r.name for r in core.inbox_roots()]}


def _dests():
    """Where an imported paper may land: one folder per project, plus the
    workspace's own library/. A project that already keeps its papers
    somewhere obvious gets that folder rather than a new one."""
    out = [{"id": "library", "rel": "library", "name": "Workspace · library"}]
    for pr in core.projects():
        if pr["kind"] == "workspace":
            continue
        base = Path(pr["path"])
        pick = None
        for cand in ("papers", "my-project literature", "literature", "docs", "refs"):
            if (base / cand).is_dir():
                pick = cand
                break
        rel = f"{pr['rel']}/{pick or 'papers'}"
        out.append({"id": pr["id"], "rel": rel,
                    "name": f"{pr['name']} · {pick or 'papers'}"})
    return out


def _dest_dir(dest):
    for d in _dests():
        if d["id"] == dest or d["rel"] == dest:
            return core.safe(core.WS, d["rel"])
    raise ValueError(f"unknown destination {dest}")


def _import(q, body):
    """Copy a PDF into the workspace — from this machine, or uploaded bytes.

    `src` must sit directly in one of INBOX_DIRS: a path from anywhere else is
    refused rather than resolved, so this route can never be turned into a
    read-anything primitive."""
    b = body if isinstance(body, dict) else {}
    dest = str(b.get("dest") or "library")
    try:
        out_dir = _dest_dir(dest)
    except ValueError as e:
        return _err(e)
    data = b.get("data")
    if data:                                  # uploaded from the browsing device
        name = Path(str(b.get("name") or "paper.pdf")).name
        if not name.lower().endswith(".pdf"):
            return _err("only .pdf files")
        try:
            raw = base64.b64decode(data, validate=True)
        except (ValueError, TypeError):
            return _err("could not decode the upload")
        if len(raw) > UPLOAD_MAX:
            return _err("that file is too big")
        if not raw.startswith(b"%PDF"):
            return _err("that does not look like a PDF")
    else:
        try:
            name, raw = core.inbox_read(b.get("src") or "", {".pdf"})
        except (ValueError, OSError) as e:
            return _err(e)
    try:
        target = core.land(out_dir, name, raw)
    except (OSError, ValueError) as e:
        return _err(f"{type(e).__name__}: {e}")
    return {"ok": True, "rel": _rel(target), "name": target.name,
            "dir": str(target.parent.relative_to(core.WS)).replace("\\", "/"),
            "bytes": len(raw)}


def _list(q):
    # The pane says which project it is on, and its papers come first: a
    # reader opened on my-project should offer my-project's literature before
    # the workspace's books (2026-09-02).
    catalog = {}
    try:
        from panes import reader_catalog
        reader_catalog.trigger()
        catalog = reader_catalog.by_rel()
    except Exception:
        pass
    want = (q.get("project") or [""])[0]
    mine = ""
    for pr in core.projects():
        if pr["id"] == want and pr["kind"] != "workspace":
            mine = pr["rel"].replace("\\", "/")
            break
    seen, files = set(), []
    for p in sorted(core.WS.glob("*.pdf")):
        seen.add(_key(p))
        files.append(p)
    # Workspace imports land here; it is not one of core.projects().
    for p in _walk(core.WS / "library"):
        if _key(p) not in seen:
            seen.add(_key(p))
            files.append(p)
    for pr in core.projects():
        if pr["kind"] == "workspace":
            continue                      # the deep walk of / is the root glob
        # A Reader belongs to the project it was opened on.  The workspace
        # Reader contains only workspace-root PDFs and library/; a project
        # Reader adds that project's collection, never every other project's
        # literature.
        if not mine or pr["rel"].replace("\\", "/") != mine:
            continue
        for p in _walk(Path(pr["path"])):
            if _key(p) not in seen:
                seen.add(_key(p))
                files.append(p)

    state = _read_state()
    pos = _positions()
    favs = _favourites()
    marks = _read_marks()
    out = []
    for p in files[:MAX_PDFS]:
        rel = _rel(p)
        if rel is None:
            continue
        m = _doc_meta(p)
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        last = pos.get(_key(p))
        if state.get("rel") == rel and state.get("page"):
            last = state["page"]
        d = (str(p.parent.relative_to(core.WS)).replace("\\", "/")
             if p.parent != core.WS else ".")
        cm = catalog.get(rel, {})
        out.append({"rel": rel, "name": p.name, "title": cm.get("title") or m["title"],
                    "authors": cm.get("authors", ""), "year": cm.get("year", ""),
                    "kind": cm.get("kind", ""), "category": cm.get("category", ""),
                    "total": m["total"], "size": size, "err": m["err"],
                    "last": last, "dir": d, "fav": d in favs, "read": marks.get(rel, ""),
                    "mine": bool(mine) and (d == mine or d.startswith(mine + "/"))})
    out.sort(key=lambda r: (not r["fav"], not r["mine"], r["dir"] != ".", r["dir"],
                            r["name"].lower()))
    return {"ok": True, "pdfs": out, "state": state, "project": want,
            "project_rel": mine, "state_file": str(STATE_FILE)}


def _doc(q):
    rel = (q.get("path") or [""])[0]
    try:
        p = _resolve(rel)
    except ValueError as e:
        return _err(e)
    if not p.is_file():
        return _err(f"not found: {rel}")
    m = _doc_meta(p)
    if not m["total"]:
        return _err(m["err"] or "no pages")
    pos = _positions()
    st = _read_state()
    page = pos.get(_key(p)) or 1
    if st.get("rel") == _rel(p) and st.get("page"):
        page = st["page"]
    try: page = 1 if isinstance(page, bool) else max(1, min(int(m["total"]), int(page)))
    except (TypeError, ValueError, OverflowError): page = 1
    title = m["title"]
    try:
        from panes import reader_catalog
        title = reader_catalog.by_rel().get(_rel(p), {}).get("title") or title
    except Exception:
        pass
    try: size = p.stat().st_size
    except OSError: return _err(f"not found: {rel}")
    return {"ok": True, "rel": _rel(p), "name": p.name, "title": title,
            "total": m["total"], "page": page, "size": size}


def _file(q):
    """The raw PDF, for PDF.js to parse in the browser.

    A Path, not its bytes: the server streams it and answers pdf.js's Range requests
    by reading only each slice (server.py _send_file), so a 30 MB book never sits in RAM.
    """
    rel = (q.get("path") or [""])[0]
    try:
        p = _resolve(rel)
    except ValueError as e:
        return (400, "text/plain", str(e).encode())
    if not p.is_file():
        return (404, "text/plain", b"pdf not found")
    try:
        if p.stat().st_size > MAX_BYTES:
            return (413, "text/plain", b"pdf too large to serve")
        return (200, "application/pdf", p)
    except OSError as e:
        return (500, "text/plain", f"{type(e).__name__}: {e}".encode())


def _page_image(q):
    """One explicitly selected rendered page; never a document-wide render."""
    rel = (q.get("path") or [""])[0]
    try:
        page = int((q.get("page") or ["1"])[0])
        zoom = float((q.get("zoom") or ["1.5"])[0])
        rendered = _render_page_attachment(rel, page, zoom)
        return 200, rendered["media_type"], Path(rendered["path"]).read_bytes()
    except (OSError, TypeError, ValueError) as e:
        return 400, "text/plain", str(e).encode()
    except Exception as e:
        return 500, "text/plain", f"{type(e).__name__}: {e}".encode()


def _text_of(p, page):
    with _opened(p) as d:
        if d.needs_pass:
            raise ValueError("password protected")
        n = max(1, min(d.page_count, int(page)))
        return d[n - 1].get_text(), d.page_count


def _sync(q, body):
    """Fetch a page's text, and — only if asked — publish it to the bridge.

    `publish` defaults to FALSE, and that default is the whole point. The
    bridge holds the user's real reading position; merely opening this pane
    must not overwrite it. An earlier version published on mount and silently
    moved the user from page 239 of the book they were reading to page 1 of
    whichever PDF sorted first. Publishing is now something only a deliberate
    navigation does.
    """
    b = body if isinstance(body, dict) else {}
    rel, raw_page = b.get("path", ""), b.get("page", 1)
    try: page = 1 if isinstance(raw_page, bool) else int(raw_page)
    except (TypeError, ValueError, OverflowError): page = 1      # the server's json.loads takes Infinity
    publish = bool(b.get("publish"))
    try:
        p = _resolve(rel)
    except ValueError as e:
        return _err(e)
    if not p.is_file():
        return _err(f"not found: {rel}")
    try:
        text, total = _text_of(p, page)
    except Exception as e:
        return _err(f"{type(e).__name__}: {e}")
    page = max(1, min(total, page))
    r = {"ok": True, "rel": _rel(p), "name": p.name, "page": page,
         "total": total, "text": text[:TEXT_LIMIT], "chars": len(text),
         "published": publish, "state_file": str(STATE_FILE)}
    if not publish:
        # read-only: report what the agent actually sees right now
        r.update(shared=None, bridge=_read_state())
        return r
    _remember(p, page)
    shared, st = _write_state(p, page, total, text)
    r.update(shared=shared, updatedAt=st.get("updatedAt"), msg=st.get("err", ""))
    return r


def _state(q):
    return {"ok": True, "state": _read_state(), "state_file": str(STATE_FILE)}


def _surface(q):
    """Latest fresh display command written by panes/surface.py for an agent."""
    key = str((q.get("key") or [""])[0])
    try:
        since = int((q.get("since") or ["0"])[0])
    except (TypeError, ValueError):
        since = 0
    try:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", key)[:160]
        if not safe: return {"ok": True, "command": None}
        rec = json.loads((SURFACE_QUEUE / (safe + ".json")).read_text(encoding="utf-8"))
        if not isinstance(rec, dict): return {"ok": True, "command": None}
        fresh = time.time() - float(rec.get("at", 0)) < surface_commands.SURFACE_TTL
        seq = int(rec.get("seq", 0))
    except (OSError, ValueError, TypeError):
        return {"ok": True, "command": None}
    if not fresh and seq:
        surface_commands.mark_delivery(seq, "expired")
    return {"ok": True, "command": rec if fresh and seq > since else None}


def _surface_receipt(q, body):
    """Claim a Reader command or acknowledge its actually rendered PDF/page.

    Claims serialize matching open Readers: one cell follows the command, not
    every Reader in every window. All checks are repeated here rather than
    trusting browser state, including project, command freshness and the exact
    requested PDF/page.
    """
    body = body if isinstance(body, dict) else {}
    raw_seq = body.get("seq", 0)
    try: seq = 0 if isinstance(raw_seq, bool) else int(raw_seq)
    except (TypeError, ValueError, OverflowError): return _err("invalid surface sequence")
    reader_id = str(body.get("reader") or "")[:200]
    action = str(body.get("status") or "")
    project = surface_commands.normalize_project(body.get("project"))[:120]
    if not seq or not reader_id or action not in {"claim", "shown", "unavailable"}:
        return _err("surface receipt requires seq, reader and a valid status")

    with surface_commands.DELIVERY_LOCK:
        command = surface_commands.read_command("_reader")
        current = int((command or {}).get("seq", 0))
        if current != seq:
            rec = surface_commands.mark_delivery(seq, "superseded",
                                                 superseded_by=current or None)
            return {"ok": True, "granted": False, **rec}
        if time.time() - float(command.get("at", 0)) >= surface_commands.SURFACE_TTL:
            rec = surface_commands.mark_delivery(seq, "expired")
            return {"ok": True, "granted": False, **rec}
        if command.get("pane") != "reader":
            return _err("not a Reader command")
        command_project = surface_commands.normalize_project(command.get("project"))
        if command_project != project:
            return {"ok": True, "granted": False, "seq": seq,
                    "status": "unavailable", "reason": "Reader project does not match"}

        receipt = surface_commands.read_receipt(seq) or {}
        if receipt.get("status") in {"shown", "superseded", "expired"}:
            return {"ok": True, "granted": receipt.get("reader") == reader_id, **receipt}
        owner = str(receipt.get("reader") or "")
        if action == "claim":
            if receipt.get("status") == "claimed" and owner and owner != reader_id:
                return {"ok": True, "granted": False, "seq": seq,
                        "status": "unavailable", "reason": "claimed by another Reader"}
            rec = surface_commands.mark_delivery(
                seq, "claimed", reader=reader_id, project=project,
                ref=command.get("ref"), requested_page=command.get("page"),
                claimed_at=time.time())
            return {"ok": True, "granted": True, **rec}

        if owner != reader_id:
            return {"ok": True, "granted": False, "seq": seq,
                    "status": "unavailable", "reason": "Reader does not own this command"}
        if action == "unavailable":
            rec = surface_commands.mark_delivery(
                seq, "unavailable", reader=reader_id, project=project,
                reason=str(body.get("reason") or "Reader could not display the command")[:300])
            return {"ok": True, "granted": False, **rec}

        ref = str(body.get("ref") or "")
        raw_pg = body.get("page", 0)
        try: page = 0 if isinstance(raw_pg, bool) else int(raw_pg)
        except (TypeError, ValueError, OverflowError): page = 0
        requested = int(command.get("page") or page or 0)
        if not body.get("visible") or ref != command.get("ref") or page < 1 or page != requested:
            return _err("shown receipt does not match the visible requested PDF/page")
        rec = surface_commands.mark_delivery(
            seq, "shown", reader=reader_id, project=project, ref=ref, page=page,
            shown_at=time.time())
        return {"ok": True, "granted": True, **rec}


def _open(q, body):
    """Open this PDF in VS Code.

    Not the shell's /api/open, which resolves against the CELL's project: this
    pane is workspace-scoped, so its paths are workspace-relative, and in a
    cell whose project is my-project the shell looked for the book inside
    my-project and silently found nothing. Resolving here — through the same
    _resolve() every other route uses, so it is still workspace-scoped and
    still .pdf only — is what makes the button work from any cell.
    """
    rel = (body if isinstance(body, dict) else {}).get("path", "")
    try:
        p = _resolve(rel)
    except ValueError as e:
        return _err(e)
    if not p.is_file():
        return _err(f"not found: {rel}")
    # core.open_in_editor runs VS Code's .exe with no shell — keep it that way.
    return {"ok": bool(core.open_in_editor(p)), "msg": f"opened {p.name}"}


def _mark_read(q, body):
    """Mark a paper read (done=true) or unread (done=false)."""
    b = body if isinstance(body, dict) else {}
    rel = b.get("path", "")
    try:
        p = _resolve(rel)
    except ValueError as e:
        return _err(e)
    if not p.is_file():
        return _err(f"not found: {rel}")
    rel = _rel(p)
    READ_MARKS.parent.mkdir(parents=True, exist_ok=True)
    # Two devices marking two papers at once: without the lock each reads the old file and the later replace() drops
    # the other's mark (01-12). The thread lock covers this server, flock any other process on the same file.
    with _marks_lock, open(READ_MARKS.with_name(READ_MARKS.name + ".lock"), "a") as lk:
        if fcntl:
            fcntl.flock(lk, fcntl.LOCK_EX)
        marks = _read_marks()
        if b.get("done", True):
            marks[rel] = datetime.now().strftime("%Y-%m-%d")
        else:
            marks.pop(rel, None)
        atomic.write_text(READ_MARKS, json.dumps(marks, ensure_ascii=False, indent=1))
    return {"ok": True, "rel": rel, "read": marks.get(rel, "")}


ROUTES = {
    "/api/reader/list": _list,
    "/api/reader/doc": _doc,
    "/api/reader/file": _file,
    "/api/reader/page-image": _page_image,
    "/api/reader/sync": _sync,
    "/api/reader/state": _state,
    "/api/agent/surface": _surface,
    "/api/agent/surface/receipt": _surface_receipt,
    "/api/reader/open": _open,
    "/api/reader/read": _mark_read,
    "/api/reader/inbox": _inbox,
    "/api/reader/import": _import,
}
