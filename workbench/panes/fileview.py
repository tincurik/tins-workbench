"""File viewer: a workspace file an agent names in chat, opened beside the chat (2026-10-20).

"ur telling me the file path but thats useless i wanna be able to click it and
it opens in a new pane and i can read whatever ur linking me to, or if its a big html i open it
in a new tab". The agent chat (`WB.md(text, {files: true})` in static/app.js) marks every
path-shaped span; `/api/fileview/stat` says which of them are real workspace files, and only
those become links. A click opens Markdown rendered (the shell's own `WB.md`, KaTeX included)
and text or code with line numbers in this pane, next to the chat; on the phone the same view
is a full-screen sheet. HTML, images and PDFs open in a new browser tab through
/api/board/file, which also answers a Markdown or text file with a page that opens it here.

Both routes take (q, body), so the server guards them like a write (X-Workbench, same origin):
a page on another site cannot read workspace text through them.
"""
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
import core                                                    # noqa: E402

PANE = {"id": "fileview", "hideFromNav": True, "title": "File", "order": 96, "scope": "workspace",
        "hint": "A workspace file opened from a chat link"}

MD = {".md", ".markdown", ".mdx"}
HTML = {".html", ".htm"}
IMG = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}
PDF = {".pdf"}
MAX_TEXT = 2 * 1024 * 1024                   # the pane shows this much; the rest is cut with a note
MAX_PATHS = 200                              # one stat call
# never shown, whatever links to them: credentials and git internals, and the Workbench's own (.gitignore: the
# remote-access owner token, the guests' tokens; the phone door's TLS key is a .key)
SECRET_NAMES = {".env", ".netrc", ".npmrc", ".pypirc", "id_rsa", "id_ed25519", "credentials",
                "credentials.json", "token.json", "secret.json", "secrets.json", "cookies.sqlite",
                ".remote-token", ".guests.json", ".guests.json.tmp"}
SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".kdbx"}


def secret(p):
    """True for a file that must never be served, whatever the link says."""
    n = p.name.lower()
    return (n in SECRET_NAMES or n.startswith(".env") or p.suffix.lower() in SECRET_SUFFIXES
            or not {".git", ".ssh", ".workbench"}.isdisjoint(p.parts))


def resolve(raw):
    """A path as written in chat -> (workspace-relative path, Path), or None.

    Accepts a workspace-relative path, an absolute path under the workspace, `./x`, and a
    trailing `:12` or `:12-30` line reference (stripped here; the client keeps the line).
    Anything outside the workspace, missing, a directory, or a secret is None.
    """
    s = str(raw or "").strip().strip("`'\"")
    if not s or len(s) > 400 or "\x00" in s:
        return None
    ws = core.WS.resolve()
    for cand in (s, _strip_line(s)):
        p = Path(cand)
        try:
            if p.is_absolute():
                p = p.resolve()
                if ws != p and ws not in p.parents:
                    continue
                rel = p.relative_to(ws).as_posix()
            else:
                if cand.startswith(("~", "../")):
                    continue
                p = core.safe(ws, cand)
                rel = p.relative_to(ws).as_posix()
            if p.is_file() and not secret(p.relative_to(ws)):
                return rel, p
        except (ValueError, OSError):
            continue
    return None


def _strip_line(s):
    return re.sub(r":\d+(?:[-:]\d+)?$", "", s)


def kind(p):
    """md | html | image | pdf | text | binary."""
    x = p.suffix.lower()
    if x in MD:
        return "md"
    if x in HTML:
        return "html"
    if x in IMG:
        return "image"
    if x in PDF:
        return "pdf"
    try:
        with open(p, "rb") as f:
            head = f.read(8192)
    except OSError:
        return "binary"
    if b"\x00" in head:
        return "binary"
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as e:
        if e.start < len(head) - 4:              # a multibyte char cut at the 8 KB edge is fine
            return "binary"
    return "text"


def info(raw):
    """What a chat link needs to know about one path, or None when it must stay plain text."""
    r = resolve(raw)
    if not r:
        return None
    rel, p = r
    k = kind(p)
    if k == "binary":
        return None
    try:
        size = p.stat().st_size
    except OSError:
        return None
    return {"rel": rel, "kind": k, "size": size, "tab": k in ("html", "image", "pdf")}


def _stat(q, body=None):
    """POST {paths: [...]} -> {files: {path: info | null}}. One call per rendered batch."""
    b = body if isinstance(body, dict) else {}
    paths = b.get("paths") or (q.get("path") or [])
    if not isinstance(paths, list):
        return {"error": "paths must be a list"}
    return {"files": {raw: info(raw) for raw in paths[:MAX_PATHS] if isinstance(raw, str)}}


def _doc(q, body=None):
    """GET ?rel= -> {rel, kind, size, text, cut} for the pane (Markdown and text only)."""
    b = body if isinstance(body, dict) else {}
    raw = (q.get("rel") or [""])[0] or b.get("rel", "")
    r = resolve(raw)
    if not r:
        return {"error": f"not a workspace file: {raw}"}
    rel, p = r
    k = kind(p)
    try:
        size = p.stat().st_size
        if k not in ("md", "text"):
            return {"rel": rel, "kind": k, "size": size, "text": "", "cut": False}
        with open(p, "rb") as f:
            raw_bytes = f.read(MAX_TEXT)
    except OSError:
        return {"error": f"not a workspace file: {raw}"}
    return {"rel": rel, "kind": k, "size": size, "cut": size > MAX_TEXT,
            "text": raw_bytes.decode("utf-8", errors="replace")}


def _open(q, body):
    pid = (q.get("project") or ["workspace"])[0]
    b = body if isinstance(body, dict) else {}
    raw = b.get("path", "")
    if not isinstance(raw, str):
        return {"ok": False, "msg": "path must be a string"}
    try:
        p = core.safe(core.proot(pid), raw)
        if not p.exists():
            return {"ok": False, "msg": f"not found: {raw}"}
    except (ValueError, OSError) as e:
        return {"ok": False, "msg": str(e)}
    return {"ok": core.open_in_editor(p), "msg": f"opened {p.name}"}


ROUTES = {"/api/fileview/stat": _stat, "/api/fileview/doc": _doc, "/api/open": _open}
