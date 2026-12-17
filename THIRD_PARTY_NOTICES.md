# Third-party notices

Tin's Workbench is MIT licensed (see `LICENSE`). It vendors the following third-party code under `workbench/static/vendor/`. Each package keeps its own license, and the full license text ships next to the code.

| Package | Version | License | Upstream | License file |
|---|---|---|---|---|
| PDF.js (`pdfjs-dist`) | 6.3.289 | Apache License 2.0 | <https://github.com/mozilla/pdf.js> | `workbench/static/vendor/pdfjs/LICENSE` |
| PDF.js bundled decoders (OpenJPEG, JBIG2, QCMS) | as bundled with PDF.js 6.3.289 | see each file | <https://github.com/mozilla/pdf.js> | `workbench/static/vendor/pdfjs/wasm/LICENSE_*` |
| KaTeX | 0.16.22 | MIT | <https://github.com/KaTeX/KaTeX> | `workbench/static/vendor/katex/LICENSE` |
| MapLibre GL JS | 6.18.0 | BSD 3-Clause (includes earlier Mapbox GL JS code under BSD 3-Clause, and notices for bundled code) | <https://github.com/maplibre/maplibre-gl-js> | `workbench/static/vendor/maplibre/LICENSE.txt` |

The PDF.js standard fonts (Foxit and Liberation, see `workbench/static/vendor/pdfjs/standard_fonts/LICENSE_FOXIT` and `LICENSE_LIBERATION`) and CMaps under `workbench/static/vendor/pdfjs/` are distributed as part of PDF.js, and the KaTeX fonts under `workbench/static/vendor/katex/fonts/` are distributed with KaTeX.

Python dependencies are installed from PyPI, not vendored: `psutil` (BSD 3-Clause) and `cryptography` (Apache 2.0 or BSD 3-Clause). The optional voice stack in `workbench/requirements-voice.txt` brings its own licenses.
