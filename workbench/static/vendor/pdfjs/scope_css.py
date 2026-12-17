"""Rewrite pdf.js's viewer stylesheet so it cannot repaint the workbench.

pdf_viewer.css is written for a page that IS the PDF viewer: it styles bare
`a`, `button`, `canvas`, `img`, `span`, `svg`, `textarea`, `*` and `::selection`
at the top level. Dropped into the workbench as-is it restyles every pane.

This prefixes every top-level selector with `.wbpdf` (the viewer's own
wrapper), so nothing outside that subtree can match. CSS nesting is left
alone — nested `&:hover` rules inherit the prefixed parent for free.

`:root` blocks are kept at `:root` but stripped down to custom-property
declarations only. Two reasons: pdf.js sets some of those same variables on
`document.documentElement` at RUNTIME (`--viewer-container-height`,
`--scale-factor`, `--hcm-*`), so moving the defaults into `.wbpdf` would make
a descendant rule beat the inline value; and the one non-custom declaration in
those blocks is `color-scheme: light dark`, which we deliberately drop — the
pane sets `color-scheme: light` on the viewer itself so pages stay white on
dark chrome, exactly like the VS Code preview.

    python scope_css.py            # web/pdf_viewer.css -> web/pdf_viewer.wb.css
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "web" / "pdf_viewer.css"
DST = HERE / "web" / "pdf_viewer.wb.css"
PREFIX = ".wbpdf"

# tokens app.css owns; a pdf.js variable of the same name would leak into panes
WB_TOKENS = {"--bg", "--panel", "--sunk", "--line", "--hair", "--ink", "--dim",
             "--faint", "--a", "--b", "--gain", "--loss", "--accent", "--mono",
             "--ui", "--r"}
NEST_AT = {"@media", "@supports", "@layer", "@container", "@scope"}


def _skip_atom(s, i):
    """Advance past a string or comment starting at i; else return i."""
    c = s[i]
    if c in "\"'":
        i += 1
        while i < len(s):
            if s[i] == "\\":
                i += 2
                continue
            if s[i] == c:
                return i + 1
            i += 1
        return i
    if c == "/" and s[i + 1:i + 2] == "*":
        j = s.find("*/", i + 2)
        return len(s) if j < 0 else j + 2
    return i


def split_top(s, sep):
    """Split on sep at nesting depth 0, honouring (), [], strings, comments."""
    out, buf, depth, i = [], [], 0, 0
    while i < len(s):
        j = _skip_atom(s, i)
        if j != i:
            buf.append(s[i:j])
            i = j
            continue
        c = s[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        if c == sep and depth == 0:
            out.append("".join(buf))
            buf = []
        else:
            buf.append(c)
        i += 1
    out.append("".join(buf))
    return out


def blocks(s):
    """Yield (prelude, body|None) for every top-level construct."""
    out, start, i = [], 0, 0
    while i < len(s):
        j = _skip_atom(s, i)
        if j != i:
            i = j
            continue
        c = s[i]
        if c == "{":
            depth, k = 1, i + 1
            while k < len(s) and depth:
                m = _skip_atom(s, k)
                if m != k:
                    k = m
                    continue
                depth += (s[k] == "{") - (s[k] == "}")
                k += 1
            out.append((s[start:i].strip(), s[i + 1:k - 1]))
            i = start = k
            continue
        if c == ";":
            stmt = s[start:i].strip()
            if stmt:
                out.append((stmt, None))
            i += 1
            start = i
            continue
        i += 1
    tail = s[start:].strip()
    if tail:
        out.append((tail, None))
    return out


def custom_props_only(body, report):
    """Keep only `--x: y` declarations from a :root block.

    Returns (declarations, sibling_rules). A nested at-rule — pdf.js uses
    `@media (forced-colors: active)` inside :root — is lifted out as its own
    `@media{:root{…}}` rather than dropped, so High Contrast still works.
    """
    kept, extra = [], []
    for part in split_top(body, ";"):
        d = part.strip()
        if not d:
            continue
        if "{" in d:
            pre, _, inner = d.partition("{")
            pre = pre.strip()
            if pre.startswith("@") and d.endswith("}"):
                sub, more = custom_props_only(inner[:-1], report)
                if sub:
                    extra.append(pre + "{:root{" + sub + "}}")
                extra += more
            else:
                report.append(f"DROPPED NESTED BLOCK INSIDE :root: {pre[:60]}")
            continue
        name = d.split(":", 1)[0].strip()
        if name.startswith("--"):
            if name in WB_TOKENS:
                report.append(f"COLLIDES WITH A WORKBENCH TOKEN: {name}")
            kept.append(d)
        else:
            report.append(f"dropped non-custom :root declaration: {d[:60]}")
    return ";".join(kept), extra


def scope(css, report, top=True):
    out = []
    for prelude, body in blocks(css):
        if body is None:
            out.append(prelude + ";")
            continue
        if prelude.startswith("@"):
            at = prelude.split(None, 1)[0].lower()
            out.append(prelude + "{" +
                       (scope(body, report, top) if at in NEST_AT else body) + "}")
            continue
        if not top:
            out.append(prelude + "{" + body + "}")
            continue
        sels = [x.strip() for x in split_top(prelude, ",") if x.strip()]
        roots = [s for s in sels if s in (":root", "html", "body")]
        if roots:
            if len(roots) != len(sels):
                report.append(f"MIXED :root selector left unscoped: {prelude[:70]}")
            kept, extra = custom_props_only(body, report)
            if kept:
                out.append(":root{" + kept + "}")
            out += extra
            continue
        out.append(",".join(f"{PREFIX} {s}" for s in sels) + "{" + body + "}")
    return "\n".join(out)


def main():
    src = SRC.read_text(encoding="utf-8")
    report = []
    css = scope(src, report)
    head = (f"/* GENERATED by scope_css.py from pdf_viewer.css — do not edit.\n"
            f"   Every top-level selector is prefixed with `{PREFIX}` so pdf.js\n"
            f"   cannot restyle the workbench. See scope_css.py for why. */\n")
    DST.write_text(head + css, encoding="utf-8")
    bad = [r for r in report if r.isupper() or "COLLIDES" in r or "MIXED" in r]
    for r in sorted(set(report)):
        print(("!! " if r in bad else "   ") + r)
    print(f"\n{SRC.name} {len(src):,} B  ->  {DST.name} {len(css):,} B")
    print(f"{len(bad)} problem(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
