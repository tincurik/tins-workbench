"""Bounded, background cataloguing for PDFs newly arriving in Downloads."""
import hashlib, json, os, threading
from datetime import date
from pathlib import Path

import atomic
import core
from tools import helper_seats
from panes._live import keep

CATALOG = core.WS / ".workbench" / "reader-catalog.json"
# A scratch or fixture server reads the tracked catalog as its seed but writes
# its own copy under the fake home, so a probe run never dirties the checkout.
SEED = None
if os.environ.get("WB_READER_CATALOG"):
    SEED, CATALOG = CATALOG, Path(os.environ["WB_READER_CATALOG"])
_lock = keep(globals(), "_lock", threading.Lock)
_state = keep(globals(), "_state", lambda: {"running": False})


class _ClassificationFailure(RuntimeError):
    def __init__(self, result):
        super().__init__(result.status + ": " + result.error)
        self.result = result


def _read():
    for path in filter(None, (CATALOG, SEED)):
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                if not isinstance(d.get("files"), dict): d["files"] = {}
                return d
        except Exception: pass
    return {"version": 1, "last_sweep": "", "files": {}}


def _write(data):
    text = json.dumps(data, ensure_ascii=False, indent=2)
    try:
        if CATALOG.read_text(encoding="utf-8") == text: return
    except OSError: pass
    CATALOG.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(CATALOG, text, encoding="utf-8")


def by_rel():
    return {v.get("rel"): v for v in _read().get("files", {}).values()
            if v.get("imported") and v.get("rel")}


def _downloads():
    root = next((p for p in core.inbox_roots() if p.name.lower() == "downloads"), None)
    return [Path(x["src"]) for x in core.inbox({".pdf"}, days=30, limit=100)
            if root and x.get("where", "").lower() == "downloads"]


def _hash(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""): h.update(chunk)
    return h.hexdigest()


def _extract(path):
    import pymupdf as fitz
    with fitz.open(path) as doc:
        meta = doc.metadata or {}
        text = "\n".join(doc[i].get_text() for i in range(min(2, doc.page_count)))[:12000]
        return meta, text


def _classify(prompt, *, seat="local", schema=None, timeout=120, providers=None, resolver=None):
    return helper_seats.call(prompt, seat=seat, schema=schema, timeout=timeout,
                             providers=providers, resolver=resolver)


def _projects():
    return {p["id"]: p for p in core.projects() if p["kind"] != "workspace"}


def process(classify=None, paths=None, now=None, *, seat="local", timeout=120,
            providers=None, resolver=None):
    """Catalogue changed Downloads PDFs; configured helper selection is injectable."""
    data, projects = _read(), _projects()
    data.setdefault("files", {})
    diagnostics = data.setdefault("diagnostics", {})
    today = str(now or date.today())
    candidates = paths if paths is not None else _downloads()
    canonical_by_hash = {}
    for canonical_key, row in data["files"].items():
        if row.get("imported") and row.get("sha256"):
            canonical_by_hash.setdefault(row["sha256"], (canonical_key, row))
    schema = helper_seats.JSONSchema(
        {name: str for name in ("title", "authors", "year", "kind", "category", "project")},
        choices={"kind": {"paper", "book"}, "project": set(projects) | {"workspace"}})
    for raw in candidates:
        p = Path(raw)
        key = str(p.resolve()).lower()
        digest = None
        try:
            digest = _hash(p)
            old = data["files"].get(key, {})
            same_import = old.get("sha256") == digest and old.get("imported")
            alias_target = data["files"].get(old.get("canonical"), {})
            same_alias = (old.get("sha256") == digest and old.get("duplicate") and
                          alias_target.get("imported") and alias_target.get("sha256") == digest and
                          alias_target.get("rel") == old.get("rel"))
            if same_import or same_alias:
                diagnostics.pop(key, None)
                continue
            canonical = canonical_by_hash.get(digest)
            if canonical:
                canonical_key, canonical_row = canonical
                user = {k: v for k, v in old.items() if k not in {
                    "title", "authors", "year", "kind", "category", "project", "sha256",
                    "source", "rel", "imported", "checked", "duplicate", "canonical", "error",
                    "helper_receipt"}}
                user.update(sha256=digest, source=str(p), rel=canonical_row["rel"], duplicate=True,
                            canonical=canonical_key, checked=today)
                data["files"][key] = user
                diagnostics.pop(key, None)
                continue
            meta, sample = _extract(p)
            choices = ", ".join(projects) or "none"
            prompt = ("Classify this PDF. Return ONLY one JSON object with string fields title, authors, "
                      "year, kind (paper or book), category, project. Project must be one of: "
                      f"{choices}, workspace. Use workspace when uncertain. Filename: {p.name}\n"
                      f"Embedded metadata: {json.dumps(meta, ensure_ascii=False)}\nFirst pages:\n{sample}")
            answer = (classify(prompt) if classify else
                      _classify(prompt, seat=seat, schema=schema, timeout=timeout,
                                providers=providers, resolver=resolver))
            receipt = None
            if isinstance(answer, helper_seats.Result):
                receipt = answer.receipt
                if not answer.ok:
                    raise _ClassificationFailure(answer)
                answer = answer.value
            if not isinstance(answer, dict):
                raise ValueError("classifier output must be an object")
            answer = schema(json.dumps(answer, ensure_ascii=False))
            project = answer["project"]
            dest = core.WS / "library" if project == "workspace" else Path(projects[project]["path"]) / next(
                (x for x in ("papers", "my-project literature", "literature", "docs", "refs")
                 if (Path(projects[project]["path"]) / x).is_dir()), "papers")
            target = core.land(dest, p.name, p.read_bytes())
            record = dict(old)
            record.update(answer)
            record.pop("duplicate", None)
            record.pop("canonical", None)
            record.pop("error", None)
            if receipt is not None:
                record["helper_receipt"] = receipt
            record.update(project=project, sha256=digest, source=str(p),
                          rel=str(target.relative_to(core.WS)).replace("\\", "/"),
                          imported=True, checked=today)
            data["files"][key] = record
            canonical_by_hash[digest] = (key, record)
            diagnostics.pop(key, None)
        except Exception as exc:
            diagnostic = {"checked": today, "error": f"{type(exc).__name__}: {exc}"}
            if digest:
                diagnostic["sha256"] = digest
            if isinstance(exc, _ClassificationFailure):
                diagnostic.update(helper_status=exc.result.status,
                                  helper_receipt=exc.result.receipt)
            diagnostics[key] = diagnostic
        _write(data)
    data["last_sweep"] = today
    _write(data)
    return data


def trigger():
    with _lock:
        if _state["running"]: return False
        data = _read()
        today = str(date.today())
        diagnostics = data.get("diagnostics") if isinstance(data.get("diagnostics"), dict) else {}
        unseen = any(str(Path(p).resolve()).lower() not in data.get("files", {}) and
                     diagnostics.get(str(Path(p).resolve()).lower(), {}).get("checked") != today
                     for p in _downloads())
        if not unseen and data.get("last_sweep") == today: return False
        _state["running"] = True
    def run():
        try: process()
        finally:
            with _lock: _state["running"] = False
    threading.Thread(target=run, daemon=True, name="reader-catalog").start()
    return True
