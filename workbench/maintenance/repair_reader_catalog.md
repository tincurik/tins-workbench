# Offline Reader catalog recovery

Repairs legacy `{sha256, duplicate, checked}` rows in an **explicit copied
catalog** using byte-identical PDFs in **explicit landed directories**. It does
not import Workbench, call providers, classify, copy PDFs, run sweeps, or activate
a catalog. `reader_catalog.py` is unchanged.

Run from the checkout, with a stable offline catalog/PDF snapshot. There are no
default catalog or PDF paths. The catalog and PDFs are opened read-only.

```powershell
# Dry run: prints a JSON evidence report, writes nothing.
python workbench/maintenance/repair_reader_catalog.py --catalog C:\recovery\copied-catalog.json --pdf-root library=C:\recovery\library --pdf-root projects/alpha/papers=C:\recovery\alpha-papers

# Write a separate proposal, and save stdout's evidence report for review.
python workbench/maintenance/repair_reader_catalog.py --catalog C:\recovery\copied-catalog.json --pdf-root library=C:\recovery\library --output C:\recovery\proposed-catalog.json > C:\recovery\evidence.json
```

Each `--pdf-root REL=PATH` maps a copied directory to its original workspace
relative path. For example, `library=C:\recovery\library` makes its `a.pdf`
correspond to `library/a.pdf`. `.=PATH` maps an entire copied workspace. Paths
with spaces require quoting the whole argument. Include **all relevant landed
roots**: uniqueness is established only within the supplied directories. Roots
are scanned recursively, case-insensitively for `.pdf`, one file at a time.
Symlink/junction descendants, read errors, and inconsistent root mappings block
repairs because an incomplete scan cannot prove uniqueness.

The JSON report contains the input SHA-256, roots, scan errors, row decisions,
matched paths, before/after fields, metadata sources, unknown metadata fields,
and counts of entries satisfying `by_rel()` before and after. Redirect it only
to a new report path, never to the input or proposed catalog. Provenance lives
in this report; the catalog keeps its existing schema and unrelated content.

## Evidence rules

- Only rows with `duplicate` set and `imported` unset/false are considered.
  All unrelated rows, top-level fields, user notes, annotations, historical
  `checked` dates, and diagnostics remain unchanged.
- A valid SHA-256 must match exactly one landed PDF. Zero or multiple matches
  leave the row unchanged, even when there is a surviving canonical record.
  The matched PDF is hashed again after metadata extraction to detect changes.
- One surviving imported, nonduplicate record with the same hash and matching
  `rel` is authoritative. The repaired row becomes its alias (`canonical`,
  `rel`, `duplicate`), without `imported=True`; it cannot shadow canonical
  metadata in `by_rel()`. Missing metadata is filled from the authority.
- With no canonical record, a single orphan can regain `rel` and
  `imported=True`; its obsolete duplicate marker is removed. Multiple orphan
  rows without a canonical remain unresolved: the tool does not choose an
  arbitrary owner. Multiple authoritative records also remain unresolved.
- Literal embedded PDF `/Title` and `/Author` can fill `title` and `authors`.
  Report entries identify the PDF and metadata field. Missing PyMuPDF,
  encrypted/unreadable PDFs, or empty metadata leave these fields missing and
  produce a warning. The exact hash can still recover the link.
- All nonempty metadata evidence must agree exactly. Conflicts between orphan,
  canonical, or embedded metadata block that row; even whitespace/case
  differences (after trimming embedded text) are not silently reconciled. Conflicting links or occupied
  destinations also block repairs. Unknown metadata stays missing: PDF creation
  dates are **not** publication years; folders/filenames are **not** categories,
  project classifications, or titles. Existing metadata is never overwritten.
- A second repair produces the same catalog content. Promoted canonical rows
  are no longer candidates; completed aliases produce no further changes.

## Output and exit status

Without `--output`, no files are written. With it, the tool writes a complete
temporary file alongside the destination, flushes it, and atomically publishes
it using a hard link with create-if-absent semantics. It refuses the input,
existing files (including hard links/symlinks), and a destination created by a
racing writer. Temporary files are removed even on publication failure. The
output parent must already exist and its filesystem must support hard links
(NTFS and normal POSIX filesystems do); unsupported filesystems fail without
publishing. There is no unsafe fallback or overwrite option.

Exit codes: **0** means all candidate decisions are resolved; **1** means
unresolved rows or scan errors; **2** means invalid arguments/input or an I/O
failure. An exit-1 proposal still contains safe repairs and unchanged unresolved
rows, so inspect both the report and exit code. No input catalog writes occur,
and a changed input is detected before publication. Concurrent filesystem edits
after verification cannot be excluded; use a stable copy. This tool intentionally
does not install the proposal into Workbench or change any server process.

## Verification

```powershell
python -m unittest workbench.test.test_reader_catalog_recovery -v
python -m unittest workbench.test.test_reader_catalog workbench.test.test_no_console
```

Tests use tiny generated PDFs in temporary directories and the actual
`reader_catalog.by_rel()` under a patched catalog path. No provider or server is
started. The standalone CLI is also exercised, including byte-for-byte repeated
output, input preservation, atomic publication failures, and a racing writer.
