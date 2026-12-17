# PDF.js — vendored

The Reader pane renders PDFs with Mozilla's PDF.js, the same engine behind the
VS Code PDF preview. It is vendored, not CDN-loaded: the workbench has to work
with no network.

| | |
|---|---|
| Package | `pdfjs-dist` |
| Version | **6.3.289** |
| Source | <https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-6.3.289.tgz> (`npm pack pdfjs-dist`) |
| Upstream | <https://github.com/mozilla/pdf.js> · <https://www.npmjs.com/package/pdfjs-dist> |
| Licence | Apache-2.0 — see `LICENSE`, and `wasm/LICENSE_*` for the bundled decoders |
| Vendored | 2026-08-31 |

## What was copied

```
build/pdf.min.mjs           the API (getDocument, GlobalWorkerOptions, …)
build/pdf.worker.min.mjs    the parsing/rendering worker
web/pdf_viewer.mjs          prebuilt viewer components: EventBus, PDFViewer,
                            PDFLinkService, PDFFindController
web/pdf_viewer.css          upstream stylesheet, kept verbatim for reference
web/pdf_viewer.wb.css       GENERATED — the stylesheet the pane actually loads
web/images/                 annotation + editor icons the stylesheet references
cmaps/                      CJK character maps
standard_fonts/             the 14 standard PDF fonts, for correct fallback
wasm/                       JBIG2 / JPEG2000 / QCMS decoders (+ their JS fallbacks)
iccs/                       ICC profile used for CMYK images
```

Dropped from the package: `legacy/` builds, `image_decoders/`, `pdf.sandbox.*`
(JS in PDFs stays off), `wasm/quickjs-eval.*` (same reason), and all sourcemaps.

`web/pdf_viewer.mjs` reads its API off `globalThis.pdfjsLib`, so the pane must
`import()` `build/pdf.min.mjs` and assign that global **before** importing the
viewer components.

## The generated stylesheet

`pdf_viewer.css` is written for a page that IS the viewer — it styles bare
`a`, `button`, `canvas`, `img`, `span`, `svg`, `textarea`, `*` and `::selection`
at the top level, and sets `color-scheme: light dark` on `:root`. Loaded as-is
it repaints every other pane in the workbench.

`scope_css.py` rewrites it: every top-level selector gets a `.wbpdf ` prefix
(the viewer's own wrapper), `:root` blocks are stripped to custom properties
only, and nested `@media` blocks inside them are lifted out intact. CSS nesting
(`&:hover`) is left alone — it inherits the prefixed parent for free.

Regenerate after any version bump:

```
python workbench/static/vendor/pdfjs/scope_css.py
```

It prints what it dropped and exits non-zero if a pdf.js variable ever collides
with a workbench design token.

## Upgrading

1. `npm pack pdfjs-dist` in a scratch directory, extract.
2. Copy the files listed above.
3. Re-run `scope_css.py`.
4. Update the version + URL in this table.
5. Load the Reader pane and check the console — `PDFViewer` throws on a
   version mismatch between `build/` and `web/`, so a half-copied upgrade
   fails loudly rather than subtly.
