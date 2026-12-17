"""One light/dark switch for every dashboard and app built for the owner ("where's the light/night mode switch
it has to be easily accessible in all dashboards and apps u build for me").

A page gets two marked blocks and nothing else from here:
  <!--tsw:head-->  after <head>: a script that stamps data-theme before first paint, and the button's style
  <!--tsw:btn-->   in the page's top bar: the button and the lines that wire it
The page's own CSS decides what the two themes look like, under the convention
    :root { light tokens }
    @media (prefers-color-scheme:dark) { :root:not([data-theme=light]) { dark tokens } }
    :root[data-theme=dark] { dark tokens }
The choice lives in localStorage "tin-theme" ("light" | "dark"; absent = follow the system), so every page on one origin
shares it. A page in a sandbox with no origin (Board / Radar iframes) cannot read localStorage: it falls back to
window.name, which survives a reload of the frame. No server call, so a downloaded copy works the same.
`themechange` fires on window with detail "light" | "dark" for a page that paints a canvas or a map.

    inject(html)                 -> html with both blocks (re)written; the page must hold <!--tsw:btn--><!--/tsw:btn-->
    python tools/themeswitch.py sync <file>...     rewrite the blocks in static pages in place
    python tools/themeswitch.py check              every page in tools/themeswitch_pages.json carries the current blocks
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PAGES_JSON = os.path.join(HERE, "themeswitch_pages.json")

HEAD = """<!--tsw:head--><script>(function(){var d=document.documentElement,t=null;try{t=localStorage.getItem("tin-theme")}catch(e){}
if(t!=="light"&&t!=="dark"){var m=/^tsw=(light|dark)$/.exec(window.name||"");t=m&&m[1]}
if(t==="light"||t==="dark")d.setAttribute("data-theme",t)})()</script>
<style>.tsw{display:inline-flex;align-items:center;gap:6px;flex:0 0 auto;min-height:32px;padding:3px 10px;border-radius:7px;
border:1px solid color-mix(in srgb,currentColor 38%,transparent);background:transparent;color:inherit;font:inherit;font-size:13px;
line-height:1.2;white-space:nowrap;cursor:pointer;text-decoration:none}
.tsw:hover{background:color-mix(in srgb,currentColor 10%,transparent)}.tsw .tsw-i{font-size:15px;line-height:1}
@media (pointer:coarse){.tsw{min-height:40px}}</style><!--/tsw:head-->"""

BTN = """<!--tsw:btn--><button type="button" class="tsw" aria-label="Colour theme"><span class="tsw-i"></span><span class="tsw-t"></span></button><script>(function(){
var b=document.currentScript.previousElementSibling,d=document.documentElement,q=matchMedia("(prefers-color-scheme:dark)");
function cur(){var t=d.getAttribute("data-theme");return t==="light"||t==="dark"?t:q.matches?"dark":"light"}
function paint(){var t=cur();b.setAttribute("aria-pressed",String(t==="dark"));b.firstChild.textContent=t==="dark"?"\\u263E":"\\u2600";
b.lastChild.textContent=t==="dark"?"Dark":"Light";b.title="Now "+t+". Click for "+(t==="dark"?"light":"dark")}
b.onclick=function(){var n=cur()==="dark"?"light":"dark";d.setAttribute("data-theme",n);
try{localStorage.setItem("tin-theme",n)}catch(e){try{window.name="tsw="+n}catch(e2){}}
paint();window.dispatchEvent(new CustomEvent("themechange",{detail:n}))};
if(q.addEventListener)q.addEventListener("change",function(){paint();window.dispatchEvent(new CustomEvent("themechange",{detail:cur()}))});
window.addEventListener("storage",function(e){if(e.key==="tin-theme"&&(e.newValue==="light"||e.newValue==="dark")){d.setAttribute("data-theme",e.newValue);paint();window.dispatchEvent(new CustomEvent("themechange",{detail:e.newValue}))}});
paint()})()</script><!--/tsw:btn-->"""

_HEAD_RE = re.compile(r"<!--tsw:head-->.*?<!--/tsw:head-->", re.S)
_BTN_RE = re.compile(r"<!--tsw:btn-->.*?<!--/tsw:btn-->", re.S)
_OPEN_HEAD = re.compile(r"<head(\s[^>]*)?>", re.I)
_OPEN_HTML = re.compile(r"<html(\s[^>]*)?>", re.I)


def inject(html):
    """Write (or rewrite) both blocks. The button goes where the page holds the empty marker pair."""
    if not _BTN_RE.search(html):
        raise ValueError("no <!--tsw:btn--><!--/tsw:btn--> marker in the page's top bar")
    html = _BTN_RE.sub(lambda _m: BTN, html, count=1)
    if _HEAD_RE.search(html):
        return _HEAD_RE.sub(lambda _m: HEAD, html, count=1)
    m = _OPEN_HEAD.search(html) or _OPEN_HTML.search(html)
    if not m:
        raise ValueError("no <head> or <html> tag to put the theme script after")
    return html[:m.end()] + HEAD + html[m.end():]


def pages():
    with open(PAGES_JSON, encoding="utf8") as f:
        return json.load(f)


def has_current(html):
    """True when both blocks are present, equal to this module's text, and the script sits in <head>."""
    h, b = _HEAD_RE.search(html), _BTN_RE.search(html)
    if not (h and b and h.group(0) == HEAD and b.group(0) == BTN):
        return False
    end = html.lower().find("</head>")
    return end < 0 or h.start() < end


def sync(paths):
    for p in paths:
        full = p if os.path.isabs(p) else os.path.join(ROOT, p)
        with open(full, encoding="utf8") as f:
            old = f.read()
        new = inject(old)
        if new != old:
            with open(full, "w", encoding="utf8", newline="") as f:
                f.write(new)
        print(("wrote " if new != old else "same  ") + p)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "sync":
        sync(sys.argv[2:])
    elif len(sys.argv) == 2 and sys.argv[1] == "check":
        bad = [p["path"] for p in pages() if p["kind"] == "static"
               and not has_current(open(os.path.join(ROOT, p["path"]), encoding="utf8").read())]
        print("stale or missing:", bad or "none")
        sys.exit(1 if bad else 0)
    else:
        print(__doc__)
