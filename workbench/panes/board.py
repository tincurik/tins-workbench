"""Board — the live surface a connected agent draws on, with the Book as its tab.

STUDY.md §5: the Board shows the ONE thing the agent is showing right now — a
book page, a figure, a local HTML simulation, or a piece of markdown (a
rehearsal item on the table, a derivation step) — plus a strip of what has
been on it this session. Ephemeral; the Book (`panes/book.py`) is where
things are kept.

State is one small JSON file, `study/.board.json` (gitignored), so both
servers and every window agree, and so an agent can put something on the
board without the server at all.

ONE BOARD PER AGENT ("i want this board and the one coupled
with the my-project agent to be separate"). A write from an agent's CLI
(WB_AGENT_KEY in its environment) goes to that agent's channel,
`study/.boards/<key>.json`, and a Board cell an agent follows shows only that
agent's channel. Every write also lands in the shared `.board.json`, which a
Board cell nobody follows shows, as before.


    python workbench/panes/board.py page noise-floor
    python workbench/panes/board.py md "## On the table\\n..." [--title T] [--item ID]
    python workbench/panes/board.py figure projects/my-project/figures/x.png
    python workbench/panes/board.py html workbench/test/reports/sim.html
    python workbench/panes/board.py clear

Files are served through /api/board/file from under the workspace only
(core.safe), and HTML renders in a sandboxed iframe with no same-origin, so a
simulation cannot reach the API.
"""
import json
import mimetypes
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:                # so `python board.py ...` works
    sys.path.insert(0, str(_HERE.parent))
import core                                                    # noqa: E402

PANE = {"id": "board", "hideFromNav": True, "title": "Board", "order": 50, "scope": "workspace",
        "hint": "What the agent is showing; the Book behind it"}

STATE = core.WS / "study" / ".board.json"           # shared: every write lands here too
CHANNELS = core.WS / "study" / ".boards"             # one file per agent key
CH = re.compile(r"[A-Za-z0-9_-]{1,80}")
BOOK = core.WS / "study" / "book"
KINDS = ("page", "md", "figure", "html")
IMG = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"}
MEDIA = {".mp4": "video/mp4", ".webm": "video/webm", ".m4a": "audio/mp4", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav"}
SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
HISTORY = 12
# Every figure/html put up is shown from a fresh copy named <stem>.v<N><ext>.
# A re-put under the same name kept showing the old version, in one browser
# cache or one stale window after another (The owner, 2026-10-01 and again 10-02:
# "I never want that bug to happen again"). A new name every time cannot be
# cached. Gitignored (.board/); the newest KEEP copies stay.
SNAP = core.WS / "study" / ".board"
KEEP = 120                                            # shared by every channel


def _env_ch():
    k = os.environ.get("WB_AGENT_KEY") or ""
    return k if CH.fullmatch(k) else ""


def _path(ch=""):
    return CHANNELS / f"{ch}.json" if ch and CH.fullmatch(ch) else STATE


def _load(ch=""):
    """The channel's state, always {"now": dict|None, "history": [dict], "v": int}: a hand-edited or
    half-migrated file (history a string, v null, an entry without ref) read as empty, not a 500 on show."""
    try:
        st = json.loads(_path(ch).read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        st = None
    st = st if isinstance(st, dict) else {}
    hist = st.get("history")
    st["history"] = [h for h in hist if isinstance(h, dict) and isinstance(h.get("kind"), str)] if isinstance(hist, list) else []
    st["now"] = st.get("now") if isinstance(st.get("now"), dict) else None
    try:
        st["v"] = int(st.get("v") or 0)
    except (TypeError, ValueError):
        st["v"] = 0
    return st


def _save(st, ch=""):
    path = _path(ch)
    path.parent.mkdir(parents=True, exist_ok=True)
    # per-writer temp name: the server and agent CLIs write this file, and a
    # shared .tmp lets one replace() race another writer's half-written bytes
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(json.dumps(st, ensure_ascii=False, indent=1).encode("utf-8"))
    # Windows refuses the replace while any reader holds the file open, and the
    # pane polls it every two seconds. Under a busy reader 157 of 200 writes
    # failed without the retry and none with it (2026-09-14).
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            if (pm := sys.modules.get("panes.pulse")) and hasattr(pm, "bump"): pm.bump("board")
            return
        except PermissionError:
            if attempt == 19:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.005 * (attempt + 1))


def _entry(kind, ref="", text="", title="", item=""):
    """Validate one show request; raises on anything the board will not take."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    ref = (ref or "").strip().replace("\\", "/")
    if kind == "page":
        if not SLUG.fullmatch(ref) or not core.safe(BOOK, ref + ".md").is_file():
            raise ValueError(f"no such page: {ref}")
        title = title or ref
    elif kind in ("figure", "html"):
        p = core.safe(core.WS, ref)               # never trust the caller's path
        if not p.is_file():
            raise ValueError(f"no such file: {ref}")
        ok = p.suffix.lower() in IMG if kind == "figure" else p.suffix.lower() in (".html", ".htm")
        if not ok:
            raise ValueError(f"not a {kind}: {ref}")
        ref = p.relative_to(core.WS).as_posix()
        title = title or p.name
    else:                                          # md
        if not (text or "").strip():
            raise ValueError("md needs text")
        title = title or next((ln.lstrip("# ").strip() for ln in text.splitlines()
                               if ln.strip()), "note")[:80]
    e = {"kind": kind, "ref": ref, "text": text if kind == "md" else "",
         "title": title[:120], "item": (item or "")[:120],
         "at": datetime.now().isoformat(timespec="seconds")}
    key = os.environ.get("WB_AGENT_KEY")             # set by panes/agent.py on the CLI it spawns
    if key:
        title = os.environ.get("WB_AGENT_TITLE") or ""
        if not title:                                # the name lives in the session's sidecar
            try:
                m = json.loads((Path.home() / ".claude" / "workbench-agent" / f"{key}.meta.json").read_bytes())
                title = str(m.get("name") or m.get("title") or "")
            except (OSError, ValueError, AttributeError):
                title = ""
        e["by"] = {"key": key, "title": title[:80]}
    return e


def _snapshot(src, v):
    """Copy a figure/html to a name never shown before; return its rel path."""
    import shutil
    SNAP.mkdir(parents=True, exist_ok=True)
    p = core.WS / src
    dst = SNAP / f"{p.stem}.v{v}{p.suffix}"
    shutil.copy2(p, dst)
    # The server and agent CLIs prune at once: a file the other just removed has no mtime, so it sorts oldest.
    def age(f):
        try:
            return f.stat().st_mtime
        except OSError:
            return 0.0
    for f in sorted(SNAP.iterdir(), key=age, reverse=True)[KEEP:]:
        f.unlink(missing_ok=True)
    return dst.relative_to(core.WS).as_posix()


def _put(st, e):
    key = (e["kind"], e.get("src", e["ref"]), e["text"])
    st["history"] = [h for h in st["history"]
                     if (h["kind"], h.get("src", h.get("ref")), h.get("text", "")) != key]
    st["history"].insert(0, dict(e))
    del st["history"][HISTORY:]
    st["now"] = dict(e)
    st["v"] += 1


def show(kind, ref="", text="", title="", item="", ch=None):
    """Put one thing up: on the agent's own channel (ch, default the CLI's
    WB_AGENT_KEY) and on the shared board. Returns the channel's state."""
    ch = _env_ch() if ch is None else (ch if CH.fullmatch(ch or "") else "")
    e = _entry(kind, ref, text, title, item)
    shared = _load()
    if kind in ("figure", "html"):
        e["src"] = e["ref"]                      # the file as named; pin and re-show use it
        # what the pane loads: always a new name; the shared counter is what
        # keeps names unique across channels
        e["ref"] = _snapshot(e["src"], shared["v"] + 1)
    _put(shared, e)
    _save(shared)
    if not ch:
        return shared
    st = _load(ch)
    _put(st, e)
    _save(st, ch)
    return st


def clear(ch=None):
    ch = _env_ch() if ch is None else (ch if CH.fullmatch(ch or "") else "")
    out = None
    for c in ([ch, ""] if ch else [""]):
        st = _load(c)
        st["now"] = None
        st["v"] += 1
        _save(st, c)
        out = out or st
    return out


def pin(slug, ch=None):
    """Keep what is on the Board: append it to a page (STUDY.md §5, "pinned by asking").

    md -> its text under a dated heading; figure/html -> the file copied into
    study/book/assets/ and linked (served by /api/board/file); page -> a
    [[link]] under Related."""
    import shutil
    st = _load(_env_ch() if ch is None else ch)
    now = st.get("now")
    if not now:
        raise ValueError("the board is empty")
    page = core.safe(BOOK, slug + ".md")
    if not page.is_file():
        raise ValueError(f"no such page: {slug}")
    t = page.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in t else "\n"
    today = datetime.now().date().isoformat()
    if now["kind"] == "page":
        add = f"- [[{now['ref']}]]"
        if "## Related" in t:                      # under Related, before the next section
            i = t.index("## Related")
            j = t.find(nl + "## ", i + 3)
            j = len(t) if j < 0 else j
            t = t[:j].rstrip("\r\n") + nl + add + nl + t[j:]
        else:
            t = t.rstrip("\r\n") + nl + nl + "## Related" + nl + nl + add + nl
    else:
        if now["kind"] == "md":
            body = now.get("text", "")
        else:
            import filecmp
            from urllib.parse import quote
            assets = BOOK / "assets"
            assets.mkdir(exist_ok=True)
            src = core.WS / now.get("src", now["ref"])
            dst = assets / src.name
            # Two different figures share names like fig1.png or sim.html. A
            # plain copy over the old asset silently changed a page pinned
            # earlier, so a different file gets 'name (2).ext' instead.
            if src.resolve() != dst.resolve():
                if dst.exists() and not filecmp.cmp(src, dst, shallow=False):
                    dst = core.unique_name(dst)
                if not dst.exists():
                    shutil.copy2(src, dst)
            # the renderer's link pattern stops at a space or ')'
            rel = quote(f"study/book/assets/{dst.name}", safe="/")
            body = (f"![{now['title']}](/api/board/file?rel={rel})" if now["kind"] == "figure"
                    else f"[{now['title']}](/api/board/file?rel={rel}) (simulation, opens on the Board)")
        t = t.rstrip("\r\n") + nl + nl + f"## From the Board ({today})" + nl + nl + body.replace("\n", nl) + nl
    page.write_bytes(t.encode("utf-8"))
    return now


# ── routes ────────────────────────────────────────────────────────────
def _qch(q):
    ch = (q.get("ch") or [""])[0]
    return ch if CH.fullmatch(ch or "") else ""


def _state(q):
    return _load(_qch(q))                            # a channel never written to is empty


def _show_str(b, key):
    v = b.get(key)
    if v is None:
        return ""
    if not isinstance(v, str):
        raise ValueError(f"{key} must be a string")
    return v


def _show(q, body):
    b = body if isinstance(body, dict) else {}
    ch = str(b.get("ch") or "")
    ch = ch if CH.fullmatch(ch) else ""
    try:
        ref = _show_str(b, "src") or _show_str(b, "ref")
        st = show(_show_str(b, "kind"), ref, _show_str(b, "text"),
                  _show_str(b, "title"), _show_str(b, "item"), ch=ch)
    except ValueError as e:
        # Missing/unknown kind, missing file/page or empty md is the caller's mistake, not a server error for errlog (like _file in 82ca8d859).
        return (400, "application/json", core.dumps({
            "error": str(e),
            "hint": "send JSON with kind ('page'|'md'|'figure'|'html'), ref (or text for md), and optional title/ch",
        }))
    import sender
    who = sender.current()                           # a person's show (his chip, his note) says who and from which device; an agent's has none (sender.py)
    sent = {k: who[k] for k in ("name", "dev", "c")} if who else None
    if isinstance(b.get("by"), dict) or sent:        # a chip re-show keeps its author
        if isinstance(b.get("by"), dict):
            st["now"]["by"] = b["by"]
            st["history"][0]["by"] = b["by"]
        if sent:
            st["now"]["sent"] = sent
            st["history"][0]["sent"] = sent
        _save(st, ch)
    return st


def _clear(q, body):
    ch = str(body.get("ch") or "") if isinstance(body, dict) else ""
    return clear(ch if CH.fullmatch(ch) else "")


# An HTML file opened straight from this route (a chat link, Ops' burn reports) is a top-level
# page on the Workbench's own origin, where its script could POST /api/agent/send. The CSP
# sandbox gives it an opaque origin, as the Board's iframe already does (2026-10-20).
SANDBOX = {"Content-Security-Policy": "sandbox allow-scripts allow-popups "
           "allow-popups-to-escape-sandbox allow-forms allow-modals allow-downloads"}


def _viewer_page(rel):
    """A Markdown or text file opened in a browser tab: a page that opens it in the file viewer.

    The view is a solo Workbench window on the fileview pane, so the tab renders it with the
    shell's own Markdown renderer (no second renderer here, and no file text in this response:
    the viewer reads it through the guarded /api/fileview/doc)."""
    from html import escape
    from urllib.parse import quote
    url = "/#workspace/fileview?solo=1&file=" + quote(rel, safe="/")
    body = (f'<!doctype html><meta charset="utf-8"><title>{escape(rel)}</title>'
            f'<meta http-equiv="refresh" content="0;url={escape(url)}">'
            f'<p>Opening <a href="{escape(url)}">{escape(rel)}</a>…</p>')
    return (200, "text/html; charset=utf-8", body.encode("utf-8"))


SCRATCH = Path("/var/tmp")
SCRATCH_IMG = IMG - {".svg"}       # an SVG is a document; only plain pictures leave the scratch area


def _scratch_image(rel):
    """A probe's screenshot under /var/tmp (scratch checkouts and their evidence live there), by absolute path or the
    ../ path an agent writes; None for anything else. "the image u just sent errored ... thats been
    happening". Resolved first, so a symlink out of /var/tmp is refused."""
    try:
        raw = Path(rel)
        p = (raw if raw.is_absolute() else core.WS / raw).resolve()
    except (OSError, ValueError):
        return None
    root = SCRATCH.resolve()
    if core.WS.resolve() in p.parents:      # a picture of this checkout, itself under /var/tmp, is a page like any other (blind review 03-11: the shell never opened there)
        return None
    if root in p.parents and p.suffix.lower() in SCRATCH_IMG and p.is_file():
        return p
    return None


def _file(q):
    from panes import fileview
    rel = (q.get("rel") or [""])[0]
    s = _scratch_image(rel)
    if s:
        return (200, mimetypes.guess_type(s.name)[0] or "application/octet-stream", s)   # a Path: the server streams it (server.py _send_file)
    try:
        p = core.safe(core.WS, rel)
    except ValueError:              # a link outside the workspace: refused like a missing file
        return (404, "text/plain; charset=utf-8", f"not servable: {rel}".encode("utf-8"))
    if p.is_file() and fileview.secret(p.relative_to(core.WS.resolve())):
        return (404, "text/plain; charset=utf-8", f"not servable: {rel}".encode("utf-8"))
    x = p.suffix.lower()
    if p.is_file() and x in {".html", ".htm"} | IMG and (q.get("annotate") or [""])[0] == "1":
        from panes import annotate              # opt-in only (v3 Wave 2): retired HTML-commenting shell never auto-injected
        if annotate.wants_shell(q) and (x not in IMG or p.stat().st_size <= annotate.PICTURE_BYTES):
            return annotate.shell(p.relative_to(core.WS.resolve()).as_posix())
        if annotate.wants_layer(q):
            return annotate._doc({"rel": [p.relative_to(core.WS.resolve()).as_posix()]})
    if p.is_file() and x in {".html", ".htm"}:
        return (200, "text/html; charset=utf-8", p, dict(SANDBOX, Vary="Sec-Fetch-Dest"))   # a Path: a 29 MB page with its media inline is streamed, not read whole
    if p.is_file() and x in IMG | {".pdf"}:
        # an SVG is a document too: the same sandbox keeps its script off this origin
        return (200, mimetypes.guess_type(p.name)[0] or "application/octet-stream", p,
                SANDBOX if x == ".svg" else {})
    if p.is_file() and x in MEDIA:
        # rendered videos and narration: a Path, so a player's Range requests read only their slice (19-11: a 239 MB
        # master read whole per request took the server to 10.7 GB)
        return (200, MEDIA[x], p)
    if p.is_file() and fileview.kind(p) in ("md", "text"):
        return _viewer_page(p.relative_to(core.WS.resolve()).as_posix())
    return (404, "text/plain; charset=utf-8", f"not servable: {rel}".encode("utf-8"))


_STAGE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stage</title>
<style>
:root {
  --bg: #0b0d10;
  --fg: #e6eaf0;
  --muted: rgba(230, 234, 240, 0.38);
  --card-bg: #12161c;
  --card-border: rgba(255, 255, 255, 0.08);
  --code-bg: rgba(255, 255, 255, 0.06);
  --hud-bg: rgba(15, 18, 24, 0.86);
  --hud-border: rgba(255, 255, 255, 0.11);
  --hud-fg: #edf0f5;
  --hud-muted: rgba(237, 240, 245, 0.52);
  --hud-hover: rgba(255, 255, 255, 0.11);
  --accent: #60a5fa;
  --live: #34d399;
  --hist: #f59e0b;
  --shadow: 0 14px 48px rgba(0, 0, 0, 0.48);
}
html[data-theme="light"] {
  --bg: #f4f5f7;
  --fg: #14181f;
  --muted: rgba(20, 24, 31, 0.42);
  --card-bg: #ffffff;
  --card-border: rgba(15, 23, 42, 0.09);
  --code-bg: rgba(15, 23, 42, 0.055);
  --hud-bg: rgba(255, 255, 255, 0.90);
  --hud-border: rgba(15, 23, 42, 0.12);
  --hud-fg: #14181f;
  --hud-muted: rgba(20, 24, 31, 0.50);
  --hud-hover: rgba(15, 23, 42, 0.08);
  --accent: #2563eb;
  --live: #10b981;
  --hist: #d97706;
  --shadow: 0 12px 40px rgba(15, 23, 42, 0.12);
}
*, *::before, *::after { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  width: 100vw;
  height: 100vh;
  overflow: hidden;
  background: var(--bg);
  color: var(--fg);
  font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
  -webkit-font-smoothing: antialiased;
  transition: background-color 180ms ease, color 180ms ease;
}
#stage {
  position: fixed;
  inset: 0;
  width: 100vw;
  height: 100vh;
  overflow: hidden;
}
.layer {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  opacity: 0;
  transition: opacity 180ms ease;
}
.layer.in { opacity: 1; }
.layer-fig {
  padding: 16px;
  overflow: hidden;
  touch-action: none;
}
.stage-img {
  max-width: 100%;
  max-height: 100%;
  width: auto;
  height: auto;
  object-fit: contain;
  display: block;
  border-radius: 6px;
  box-shadow: var(--shadow);
  user-select: none;
  -webkit-user-drag: none;
  transform-origin: center center;
  cursor: zoom-in;
  will-change: transform;
}
.stage-img.zoomed { cursor: grab; }
.stage-img.dragging { cursor: grabbing; }
.layer-html {
  padding: 0;
}
.stage-frame {
  width: 100%;
  height: 100%;
  border: 0;
  display: block;
  background: transparent;
}
.layer-md {
  padding: 32px;
  overflow: hidden;
}
.md-card {
  width: min(820px, calc(100vw - 64px));
  max-height: calc(100vh - 64px);
  overflow-y: auto;
  padding: 36px 44px;
  border-radius: 12px;
  background: var(--card-bg);
  border: 1px solid var(--card-border);
  box-shadow: var(--shadow);
  font-size: 16px;
  line-height: 1.68;
}
.md-card > :first-child { margin-top: 0; }
.md-card > :last-child { margin-bottom: 0; }
.md-card h1, .md-card h2, .md-card h3, .md-card h4 {
  margin: 1.3em 0 0.55em;
  line-height: 1.28;
  letter-spacing: -0.015em;
  font-weight: 600;
}
.md-card h1 { font-size: 1.65em; }
.md-card h2 { font-size: 1.32em; }
.md-card h3 { font-size: 1.12em; }
.md-card p { margin: 0.75em 0; }
.md-card ul, .md-card ol { margin: 0.7em 0; padding-left: 1.45em; }
.md-card li { margin: 0.25em 0; }
.md-card blockquote {
  margin: 0.9em 0;
  padding: 0.2em 0 0.2em 1em;
  border-left: 3px solid var(--accent);
  color: var(--hud-muted);
}
.md-card code {
  font-family: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.88em;
  background: var(--code-bg);
  padding: 0.14em 0.38em;
  border-radius: 4px;
}
.md-card pre {
  margin: 0.9em 0;
  padding: 14px 16px;
  border-radius: 8px;
  background: var(--code-bg);
  overflow-x: auto;
  line-height: 1.5;
}
.md-card pre code { background: none; padding: 0; font-size: 0.86em; }
.md-card hr { border: 0; border-top: 1px solid var(--card-border); margin: 1.3em 0; }
.md-card a { color: var(--accent); text-decoration: none; }
.md-card a:hover { text-decoration: underline; }
.md-card img { max-width: 100%; height: auto; border-radius: 6px; margin: 0.6em 0; }
.md-card table { width: 100%; border-collapse: collapse; margin: 1em 0; font-size: 0.92em; }
.md-card th, .md-card td {
  text-align: left;
  padding: 7px 11px;
  border-bottom: 1px solid var(--card-border);
}
.md-card th { font-weight: 600; color: var(--hud-muted); }
.empty-msg {
  font-size: 14px;
  font-weight: 450;
  letter-spacing: 0.01em;
  color: var(--muted);
  user-select: none;
}
#edge-wake {
  position: fixed;
  left: 50%;
  bottom: 0;
  transform: translateX(-50%);
  width: min(440px, 60vw);
  height: 22px;
  z-index: 20;
  background: transparent;
}
#hud {
  position: fixed;
  left: 50%;
  bottom: 18px;
  transform: translate(-50%, 8px);
  z-index: 30;
  display: flex;
  align-items: center;
  gap: 8px;
  max-width: calc(100vw - 32px);
  padding: 6px 10px 6px 12px;
  border-radius: 999px;
  background: var(--hud-bg);
  border: 1px solid var(--hud-border);
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.38);
  color: var(--hud-fg);
  font-size: 12.5px;
  line-height: 1;
  opacity: 0;
  pointer-events: none;
  transition: opacity 180ms ease, transform 180ms ease;
  user-select: none;
}
#hud.show {
  opacity: 1;
  pointer-events: auto;
  transform: translate(-50%, 0);
}
.hud-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--live);
  flex: 0 0 auto;
}
.hud-dot.hist { background: var(--hist); }
.hud-title {
  max-width: 42vw;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-weight: 500;
  letter-spacing: -0.005em;
}
.hud-sep {
  width: 1px;
  height: 14px;
  background: var(--hud-border);
  flex: 0 0 auto;
}
.hud-btn {
  appearance: none;
  border: 0;
  background: transparent;
  color: var(--hud-fg);
  font: inherit;
  font-size: 12px;
  padding: 5px 8px;
  border-radius: 999px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  transition: background-color 120ms ease, opacity 120ms ease;
}
.hud-btn:hover:not(:disabled) { background: var(--hud-hover); }
.hud-btn:disabled { opacity: 0.32; cursor: default; }
.hud-btn.live-pill {
  color: var(--hist);
  font-weight: 600;
  padding: 5px 9px;
}
.hud-nav {
  display: inline-flex;
  align-items: center;
  gap: 2px;
}
.hud-dots {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 0 4px;
}
.hud-slide-dot {
  width: 6px;
  height: 6px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: var(--hud-muted);
  opacity: 0.45;
  cursor: pointer;
  transition: transform 120ms ease, opacity 120ms ease, background-color 120ms ease;
}
.hud-slide-dot:hover { opacity: 0.85; transform: scale(1.25); }
.hud-slide-dot.active {
  background: var(--hud-fg);
  opacity: 1;
  transform: scale(1.25);
}
.hud-count {
  font-family: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  color: var(--hud-muted);
  padding: 0 4px;
}
.hidden { display: none !important; }
</style>
</head>
<body data-ch="__CH__">
<main id="stage" aria-live="polite"></main>
<div id="edge-wake" aria-hidden="true"></div>
<div id="hud" role="toolbar" aria-label="Stage controls">
  <span id="hud-dot" class="hud-dot" aria-hidden="true"></span>
  <button id="hud-live" class="hud-btn live-pill hidden" type="button" title="Return to live (L)">Live</button>
  <span id="hud-title" class="hud-title">Waiting for chart…</span>
  <span id="hud-nav-sep" class="hud-sep hidden"></span>
  <span id="hud-nav" class="hud-nav hidden">
    <button id="hud-prev" class="hud-btn" type="button" aria-label="Previous slide" title="Previous slide (Left arrow)">&#8249;</button>
    <span id="hud-dots" class="hud-dots"></span>
    <span id="hud-count" class="hud-count hidden"></span>
    <button id="hud-next" class="hud-btn" type="button" aria-label="Next slide" title="Next slide (Right arrow)">&#8250;</button>
  </span>
  <span id="hud-zoom-sep" class="hud-sep hidden"></span>
  <button id="hud-zoom" class="hud-btn hidden" type="button" title="Toggle zoom / fit (click chart or press Z)">Zoom</button>
  <span class="hud-sep"></span>
  <button id="hud-theme" class="hud-btn" type="button" aria-label="Toggle light or dark background" title="Toggle dark / light background">&#9788;</button>
</div>
<script>
(() => {
  const CH = document.body.dataset.ch || '';
  const THEME_KEY = 'wb.board.stage.theme';
  const stage = document.getElementById('stage');
  const hud = document.getElementById('hud');
  const edgeWake = document.getElementById('edge-wake');
  const hudDot = document.getElementById('hud-dot');
  const hudLive = document.getElementById('hud-live');
  const hudTitle = document.getElementById('hud-title');
  const hudNavSep = document.getElementById('hud-nav-sep');
  const hudNav = document.getElementById('hud-nav');
  const hudPrev = document.getElementById('hud-prev');
  const hudNext = document.getElementById('hud-next');
  const hudDots = document.getElementById('hud-dots');
  const hudCount = document.getElementById('hud-count');
  const hudZoomSep = document.getElementById('hud-zoom-sep');
  const hudZoom = document.getElementById('hud-zoom');
  const hudTheme = document.getElementById('hud-theme');

  let lastState = {now: null, history: [], v: -1};
  let lastV = null;
  let histIdx = -1; // -1 = live (state.now); >= 0 = index into state.history (0 newest .. N-1 oldest)
  let renderGen = 0;
  let pollSeq = 0;
  let pollApplied = 0;
  let currentLayer = null;
  let currentKind = null;
  let hudTimer = null;
  let hudPinned = false;
  let lastMouseX = null;
  let lastMouseY = null;

  // Figure pan/zoom state
  let figImg = null;
  let scale = 1;
  let tx = 0;
  let ty = 0;
  let dragging = false;
  let dragMoved = false;
  let downX = 0;
  let downY = 0;
  let startTx = 0;
  let startTy = 0;

  function applyTheme(t) {
    const theme = t === 'light' ? 'light' : 'dark';
    document.documentElement.dataset.theme = theme;
    hudTheme.textContent = theme === 'light' ? '\u263E' : '\u2600';
    try { localStorage.setItem(THEME_KEY, theme); } catch (_) {}
  }
  try { applyTheme(localStorage.getItem(THEME_KEY) || 'dark'); } catch (_) { applyTheme('dark'); }

  hudTheme.addEventListener('click', () => {
    applyTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light');
  });

  function showHud() {
    hud.classList.add('show');
    if (hudTimer) clearTimeout(hudTimer);
    if (!hudPinned) {
      hudTimer = setTimeout(() => {
        if (!hudPinned) hud.classList.remove('show');
      }, 2200);
    }
  }
  document.addEventListener('mousemove', e => {
    if (lastMouseX === null) { lastMouseX = e.clientX; lastMouseY = e.clientY; return; }
    if (Math.hypot(e.clientX - lastMouseX, e.clientY - lastMouseY) < 4) return;
    lastMouseX = e.clientX; lastMouseY = e.clientY;
    showHud();
  }, {passive: true});
  edgeWake.addEventListener('mouseenter', showHud);
  hud.addEventListener('mouseenter', () => {
    hudPinned = true;
    if (hudTimer) clearTimeout(hudTimer);
    hud.classList.add('show');
  });
  hud.addEventListener('mouseleave', () => {
    hudPinned = false;
    showHud();
  });

  function esc(s) {
    return String(s).replace(/[&<>"']/g, c => (
      c === '&' ? '&amp;' : c === '<' ? '&lt;' : c === '>' ? '&gt;' : c === '"' ? '&quot;' : '&#39;'
    ));
  }

  function safeUrl(u) {
    const s = String(u || '').trim();
    if (/^(?:https?:\/\/|\/api\/board\/file\?|#)/i.test(s)) return s;
    return '';
  }

  function renderInline(raw) {
    const tokens = [];
    let s = esc(raw);
    s = s.replace(/`([^`]+)`/g, (_, code) => {
      tokens.push('<code>' + code + '</code>');
      return '\u0000T' + (tokens.length - 1) + '\u0000';
    });
    s = s.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, (_, alt, url) => {
      const u = safeUrl(url.replace(/&amp;/g, '&'));
      return u ? '<img src="' + esc(u) + '" alt="' + alt + '">' : alt;
    });
    s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
      const u = safeUrl(url.replace(/&amp;/g, '&'));
      return u ? '<a href="' + esc(u) + '" target="_blank" rel="noopener noreferrer">' + label + '</a>' : label;
    });
    s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/__([^_]+)__/g, '<strong>$1</strong>');
    s = s.replace(/~~([^~]+)~~/g, '<del>$1</del>');
    s = s.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
    s = s.replace(/\u0000T(\d+)\u0000/g, (_, i) => tokens[Number(i)] || '');
    return s;
  }

  function renderMarkdown(md) {
    const lines = String(md || '').replace(/\r\n?/g, '\n').split('\n');
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const ln = lines[i];
      if (!ln.trim()) { i++; continue; }
      if (/^```/.test(ln.trim())) {
        const code = [];
        i++;
        while (i < lines.length && !/^```/.test(lines[i].trim())) { code.push(lines[i]); i++; }
        if (i < lines.length) i++;
        out.push('<pre><code>' + esc(code.join('\n')) + '</code></pre>');
        continue;
      }
      const hm = ln.match(/^(#{1,4})\s+(.+)$/);
      if (hm) {
        const lvl = hm[1].length;
        out.push('<h' + lvl + '>' + renderInline(hm[2].trim()) + '</h' + lvl + '>');
        i++; continue;
      }
      if (/^(?:---+|\*\*\*+|___+)\s*$/.test(ln.trim())) {
        out.push('<hr>');
        i++; continue;
      }
      if (/^>\s?/.test(ln)) {
        const bq = [];
        while (i < lines.length && /^>\s?/.test(lines[i])) {
          bq.push(renderInline(lines[i].replace(/^>\s?/, '')));
          i++;
        }
        out.push('<blockquote><p>' + bq.join('<br>') + '</p></blockquote>');
        continue;
      }
      if (ln.includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]+$/.test(lines[i + 1])) {
        const splitRow = r => r.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => c.trim());
        const head = splitRow(ln);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
          rows.push(splitRow(lines[i]));
          i++;
        }
        let tbl = '<table><thead><tr>' + head.map(c => '<th>' + renderInline(c) + '</th>').join('') + '</tr></thead><tbody>';
        for (const r of rows) {
          tbl += '<tr>' + head.map((_, k) => '<td>' + renderInline(r[k] || '') + '</td>').join('') + '</tr>';
        }
        out.push(tbl + '</tbody></table>');
        continue;
      }
      if (/^\s*[-*+]\s+/.test(ln)) {
        const items = [];
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          items.push('<li>' + renderInline(lines[i].replace(/^\s*[-*+]\s+/, '')) + '</li>');
          i++;
        }
        out.push('<ul>' + items.join('') + '</ul>');
        continue;
      }
      if (/^\s*\d+\.\s+/.test(ln)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push('<li>' + renderInline(lines[i].replace(/^\s*\d+\.\s+/, '')) + '</li>');
          i++;
        }
        out.push('<ol>' + items.join('') + '</ol>');
        continue;
      }
      const para = [];
      while (i < lines.length && lines[i].trim() &&
             !/^(?:```|#{1,4}\s|>\s?|[-*+]\s+|\d+\.\s+|(?:---+|\*\*\*+|___+)\s*$)/.test(lines[i])) {
        para.push(renderInline(lines[i]));
        i++;
      }
      out.push('<p>' + para.join('<br>') + '</p>');
    }
    return out.join('\n');
  }

  function fileUrl(ref, v, asFrame) {
    let u = '/api/board/file?rel=' + encodeURIComponent(ref || '') + '&v=' + encodeURIComponent(String(v || 0));
    if (asFrame) u += '&frame=1';
    return u;
  }

  function sameItem(a, b) {
    return !!a && !!b && a.kind === b.kind && (a.ref || '') === (b.ref || '') && (a.text || '') === (b.text || '');
  }

  function activeItem() {
    const hist = lastState.history || [];
    if (histIdx >= 0 && histIdx < hist.length) return hist[histIdx];
    return lastState.now || null;
  }

  function isLiveView() {
    if (histIdx < 0) return true;
    const hist = lastState.history || [];
    return histIdx === 0 && sameItem(lastState.now, hist[0]);
  }

  function applyTransform() {
    if (!figImg) return;
    figImg.style.transform = scale > 1.001
      ? 'translate(' + tx.toFixed(1) + 'px,' + ty.toFixed(1) + 'px) scale(' + scale.toFixed(3) + ')'
      : '';
    figImg.classList.toggle('zoomed', scale > 1.001);
    hudZoom.textContent = scale > 1.001 ? 'Fit' : 'Zoom';
  }

  function resetZoom() {
    scale = 1; tx = 0; ty = 0; dragging = false;
    applyTransform();
  }

  function toggleZoom(clientX, clientY) {
    if (!figImg) return;
    if (scale > 1.001) {
      resetZoom();
      return;
    }
    const target = 2.0;
    if (typeof clientX === 'number' && typeof clientY === 'number') {
      const r = figImg.getBoundingClientRect();
      const cx = r.left + r.width / 2;
      const cy = r.top + r.height / 2;
      tx = (cx - clientX) * (target - 1);
      ty = (cy - clientY) * (target - 1);
    } else {
      tx = 0; ty = 0;
    }
    scale = target;
    applyTransform();
  }

  function bindFigureInteractions(img) {
    figImg = img;
    resetZoom();
    img.addEventListener('pointerdown', e => {
      if (e.button !== 0) return;
      downX = e.clientX; downY = e.clientY; dragMoved = false;
      if (scale > 1.001) {
        dragging = true;
        startTx = tx; startTy = ty;
        img.classList.add('dragging');
        img.setPointerCapture(e.pointerId);
      }
    });
    img.addEventListener('pointermove', e => {
      if (!dragging) return;
      const dx = e.clientX - downX;
      const dy = e.clientY - downY;
      if (Math.hypot(dx, dy) > 4) dragMoved = true;
      tx = startTx + dx;
      ty = startTy + dy;
      applyTransform();
    });
    const endDrag = e => {
      if (!dragging) return;
      dragging = false;
      img.classList.remove('dragging');
      try { img.releasePointerCapture(e.pointerId); } catch (_) {}
    };
    img.addEventListener('pointerup', endDrag);
    img.addEventListener('pointercancel', endDrag);
    img.addEventListener('click', e => {
      if (dragMoved) { dragMoved = false; return; }
      toggleZoom(e.clientX, e.clientY);
    });
    img.parentElement.addEventListener('wheel', e => {
      if (currentKind !== 'figure' || !figImg) return;
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
      const next = Math.max(1, Math.min(4.5, scale * factor));
      if (next <= 1.01) { resetZoom(); return; }
      const r = figImg.getBoundingClientRect();
      const cx = r.left + r.width / 2;
      const cy = r.top + r.height / 2;
      const ratio = next / scale;
      tx = tx * ratio + (cx - e.clientX) * (ratio - 1);
      ty = ty * ratio + (cy - e.clientY) * (ratio - 1);
      scale = next;
      applyTransform();
    }, {passive: false});
  }

  hudZoom.addEventListener('click', () => toggleZoom());

  function swapLayer(nextLayer, kind) {
    currentLayer = nextLayer;
    currentKind = kind;
    if (kind !== 'figure') figImg = null;
    if (nextLayer.parentNode !== stage) stage.appendChild(nextLayer);
    requestAnimationFrame(() => {
      if (currentLayer === nextLayer) nextLayer.classList.add('in');
    });
    for (const el of Array.from(stage.children)) {
      if (el === nextLayer) continue;
      el.classList.remove('in');
      setTimeout(() => { if (el.parentNode && el !== currentLayer) el.remove(); }, 220);
    }
  }

  function updateHud() {
    const item = activeItem();
    const hist = lastState.history || [];
    const live = isLiveView();
    hudDot.classList.toggle('hist', !live);
    hudLive.classList.toggle('hidden', live);
    hudTitle.textContent = item ? (item.title || item.ref || item.kind) : 'Waiting for chart\u2026';
    hudTitle.title = hudTitle.textContent;
    document.title = item && item.title ? item.title : 'Stage';

    const showZoom = !!item && item.kind === 'figure';
    hudZoom.classList.toggle('hidden', !showZoom);
    hudZoomSep.classList.toggle('hidden', !showZoom);
    if (showZoom) hudZoom.textContent = scale > 1.001 ? 'Fit' : 'Zoom';

    const canStep = hist.length > 1 || (hist.length === 1 && !lastState.now);
    hudNav.classList.toggle('hidden', !canStep);
    hudNavSep.classList.toggle('hidden', !canStep);
    if (!canStep) return;

    const effIdx = histIdx >= 0 ? histIdx : (sameItem(lastState.now, hist[0]) ? 0 : -1);
    const hasOlder = effIdx < hist.length - 1;
    const hasNewer = histIdx >= 0 && !(histIdx === 0 && sameItem(lastState.now, hist[0]));
    hudPrev.disabled = !hasOlder;
    hudNext.disabled = !hasNewer;

    hudDots.textContent = '';
    if (hist.length <= 8) {
      hudDots.classList.remove('hidden');
      hudCount.classList.add('hidden');
      // Oldest on the left, newest (0) on the right so < moves left and > moves right
      for (let idx = hist.length - 1; idx >= 0; idx--) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'hud-slide-dot' + (effIdx === idx ? ' active' : '');
        b.title = (hist[idx] && hist[idx].title) || ('Slide ' + (hist.length - idx));
        b.setAttribute('aria-label', b.title);
        b.addEventListener('click', () => jumpTo(idx));
        hudDots.appendChild(b);
      }
    } else {
      hudDots.classList.add('hidden');
      hudCount.classList.remove('hidden');
      const pos = effIdx >= 0 ? (hist.length - effIdx) : hist.length;
      hudCount.textContent = pos + '/' + hist.length;
    }
  }

  function preloadImage(url) {
    return new Promise((resolve, reject) => {
      const pre = new Image();
      pre.decoding = 'async';
      pre.onload = () => {
        if (pre.decode) pre.decode().then(() => resolve(pre), () => resolve(pre));
        else resolve(pre);
      };
      pre.onerror = () => reject(new Error('image load failed'));
      pre.src = url;
    });
  }

  function emptyLayer(text) {
    const layer = document.createElement('div');
    layer.className = 'layer';
    const msg = document.createElement('div');
    msg.className = 'empty-msg';
    msg.textContent = text;
    layer.appendChild(msg);
    swapLayer(layer, 'empty');
    updateHud();
  }

  async function renderItem(item, v) {
    const g = ++renderGen;
    updateHud();
    if (!item) return emptyLayer('Waiting for chart\u2026');
    if (item.kind === 'figure') {
      const url = fileUrl(item.ref, v, false);
      try {
        await preloadImage(url);
      } catch (_) {
        if (g !== renderGen) return;
        return emptyLayer('Could not load figure');
      }
      if (g !== renderGen) return;
      const layer = document.createElement('div');
      layer.className = 'layer layer-fig';
      const img = document.createElement('img');
      img.className = 'stage-img';
      img.src = url;
      img.alt = item.title || '';
      layer.appendChild(img);
      swapLayer(layer, 'figure');
      bindFigureInteractions(img);
      updateHud();
      return;
    }
    if (item.kind === 'html') {
      const url = fileUrl(item.ref, v, true);
      const layer = document.createElement('div');
      layer.className = 'layer layer-html';
      const frame = document.createElement('iframe');
      frame.className = 'stage-frame';
      frame.setAttribute('sandbox', 'allow-scripts allow-forms allow-popups');
      frame.title = item.title || '';
      frame.src = url;
      layer.appendChild(frame);
      stage.appendChild(layer);
      let revealed = false;
      const reveal = () => {
        if (revealed) return;
        revealed = true;
        if (g !== renderGen) {
          if (layer.parentNode) layer.remove();
          return;
        }
        swapLayer(layer, 'html');
        updateHud();
      };
      frame.addEventListener('load', reveal, {once: true});
      setTimeout(reveal, 450);
      return;
    }
    if (item.kind === 'md' || item.kind === 'page') {
      let text = item.text || '';
      if (item.kind === 'page') {
        try {
          const res = await fetch('/api/book/page?slug=' + encodeURIComponent(item.ref || ''), {cache: 'no-store'});
          const data = await res.json();
          text = data && !data.error ? (data.md || '') : ('*' + ((data && data.error) || 'Could not load page') + '*');
        } catch (_) {
          text = '*Could not load page*';
        }
        if (g !== renderGen) return;
      }
      const layer = document.createElement('div');
      layer.className = 'layer layer-md';
      const card = document.createElement('article');
      card.className = 'md-card';
      card.innerHTML = renderMarkdown(text);
      layer.appendChild(card);
      swapLayer(layer, item.kind);
      updateHud();
    }
  }

  function jumpTo(idx) {
    const hist = lastState.history || [];
    if (idx < 0 || (idx === 0 && sameItem(lastState.now, hist[0]))) {
      histIdx = -1;
    } else {
      histIdx = Math.min(hist.length - 1, Math.max(0, idx));
    }
    renderItem(activeItem(), lastState.v);
  }

  function stepOlder() {
    const hist = lastState.history || [];
    if (!hist.length) return;
    if (histIdx < 0) {
      const start = sameItem(lastState.now, hist[0]) ? 1 : 0;
      if (start < hist.length) jumpTo(start);
    } else if (histIdx < hist.length - 1) {
      jumpTo(histIdx + 1);
    }
  }

  function stepNewer() {
    if (histIdx < 0) return;
    if (histIdx === 0) jumpTo(-1);
    else jumpTo(histIdx - 1);
  }

  hudPrev.addEventListener('click', stepOlder);
  hudNext.addEventListener('click', stepNewer);
  hudLive.addEventListener('click', () => jumpTo(-1));

  document.addEventListener('keydown', e => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === 'ArrowLeft') { e.preventDefault(); stepOlder(); showHud(); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); stepNewer(); showHud(); }
    else if (e.key === 'Home' || e.key === 'l' || e.key === 'L') { jumpTo(-1); showHud(); }
    else if (e.key === 'z' || e.key === 'Z') { if (currentKind === 'figure') { toggleZoom(); showHud(); } }
    else if (e.key === 'Escape') {
      if (currentKind === 'figure' && scale > 1.001) { resetZoom(); showHud(); }
      else if (!isLiveView()) { jumpTo(-1); showHud(); }
    }
  });

  async function poll() {
    const n = ++pollSeq;
    const url = CH ? '/api/board/state?ch=' + encodeURIComponent(CH) : '/api/board/state';
    try {
      const res = await fetch(url, {cache: 'no-store'});
      if (!res.ok) return;
      const st = await res.json();
      if (n < pollApplied || !st || typeof st !== 'object') return;
      pollApplied = n;
      const v = Number(st.v || 0);
      if (lastV === null || v !== lastV) {
        lastV = v;
        lastState = st;
        histIdx = -1; // snap back to live whenever a new v arrives
        await renderItem(st.now || null, v);
      }
    } catch (_) {}
  }

  poll();
  setInterval(poll, 1000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) poll();
  });
})();
</script>
</body>
</html>
"""


def _stage(q):
    """Zero-chrome full-bleed live stage for /api/board/stage (optional ?ch=<agent_key>)."""
    from html import escape
    ch = _qch(q)
    body = _STAGE_HTML.replace("__CH__", escape(ch, quote=True))
    return (200, "text/html; charset=utf-8", body.encode("utf-8"), {"Cache-Control": "no-store"})


ROUTES = {"/api/board/state": _state, "/api/board/show": _show,
          "/api/board/clear": _clear, "/api/board/file": _file,
          "/api/board/stage": _stage}


# ── CLI ───────────────────────────────────────────────────────────────
def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="board.py",
                                 description="Put one thing on the Board (STUDY.md §5).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("page", help="show a book page"); p.add_argument("slug")
    p = sub.add_parser("md", help="show markdown text (a question, a derivation step)")
    p.add_argument("text", nargs="?", default="", help="markdown; \\n is expanded")
    p.add_argument("--file", default="", help="read the markdown from this file verbatim "
                   "(no shell escaping of $ and backslashes: the safe way to post KaTeX)")
    p.add_argument("--title", default="")
    p.add_argument("--item", default="", help="rehearsal item id this text puts on the table")
    p = sub.add_parser("figure", help="show an image under the workspace"); p.add_argument("rel")
    p.add_argument("--title", default="")
    p = sub.add_parser("html", help="show a local HTML file (sandboxed)"); p.add_argument("rel")
    p.add_argument("--title", default="")
    sub.add_parser("clear", help="empty the board")
    sub.add_parser("state", help="print what is on the board")
    p = sub.add_parser("pin", help="keep what is on the board: append it to a page"); p.add_argument("slug")
    a = ap.parse_args(argv)
    if a.cmd == "pin":
        e = pin(a.slug); print(f"pinned {e['kind']} \"{e['title']}\" to study/book/{a.slug}.md"); return
    if a.cmd == "clear":
        st = clear()
    elif a.cmd == "state":
        st = _load()
    elif a.cmd == "md":
        if a.file:
            text = Path(a.file).read_text(encoding="utf-8")
        elif a.text:
            text = a.text.replace("\\n", "\n")
        else:
            ap.error("md needs text or --file")
        st = show("md", text=text, title=a.title, item=a.item)
    else:
        st = show(a.cmd, ref=getattr(a, "slug", "") or getattr(a, "rel", ""),
                  title=getattr(a, "title", ""))
    now = st["now"]
    print("board:", f"{now['kind']} {now['ref'] or now['title']}" if now else "empty",
          f"(v{st['v']}, {len(st['history'])} in the strip)")


if __name__ == "__main__":
    main()
