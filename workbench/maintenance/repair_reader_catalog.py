"""Offline, conservative recovery of legacy duplicate-only Reader catalog rows.

No Workbench imports, providers, copies of PDFs, or live path defaults. See
repair_reader_catalog.md for the evidence rules and examples.
"""
import argparse
import copy
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path, PurePosixPath


METADATA = ("title", "authors", "year", "kind", "category", "project")


def _digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _missing(value):
    return value is None or value == ""


def _hash(row):
    value = row.get("sha256", "")
    return value.lower() if isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{64}", value) else None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"invalid JSON constant: {value}")


def read_catalog(path):
    raw = path.read_bytes()
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object,
                      parse_constant=_invalid_constant)
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        raise ValueError("catalog must be an object with a files object")
    if any(not isinstance(row, dict) for row in data["files"].values()):
        raise ValueError("every files value must be an object")
    for row in data["files"].values():
        for field in ("rel", "canonical"):
            if row.get(field) is not None and not isinstance(row[field], str):
                raise ValueError(f"catalog {field} values must be strings or null")
    return raw, data


def parse_root(value):
    prefix, sep, directory = value.partition("=")
    if not sep or not directory or not prefix or "\\" in prefix or ":" in prefix:
        raise ValueError("--pdf-root requires REL=PATH, e.g. library=C:\\copied-library")
    rel = PurePosixPath(prefix)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("PDF root REL must be a safe workspace-relative POSIX path (or .)")
    root = Path(directory).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"PDF root is not a directory: {root}")
    return rel, root


def scan_pdfs(roots):
    """Hash only explicit roots. An incomplete scan cannot prove uniqueness."""
    by_hash, seen, by_rel, errors = {}, {}, {}, []
    for prefix, root in roots:
        def onerror(exc):
            errors.append(str(exc))
        for directory, dirs, files in os.walk(root, onerror=onerror, followlinks=False):
            for name in list(dirs):
                path = Path(directory) / name
                if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                    dirs.remove(name)
                    errors.append(f"linked directory not scanned: {path}")
            for name in sorted(files):
                path = Path(directory) / name
                if path.suffix.lower() != ".pdf":
                    continue
                try:
                    if path.is_symlink():
                        raise ValueError(f"linked PDF not scanned: {path}")
                    resolved = path.resolve(strict=True)
                    rel = (prefix / path.relative_to(root).as_posix()).as_posix()
                    if resolved in seen:
                        if seen[resolved] != rel:
                            raise ValueError(f"conflicting root mappings for {resolved}")
                        continue
                    # Windows Reader paths are case-insensitive. Two copied roots
                    # must not describe different files at the same destination.
                    if rel.casefold() in by_rel and by_rel[rel.casefold()] != resolved:
                        raise ValueError(f"different PDFs mapped to the same rel: {rel}")
                    seen[resolved] = rel
                    by_rel[rel.casefold()] = resolved
                    digest = _digest(resolved)
                    by_hash.setdefault(digest, []).append({"path": str(resolved), "rel": rel})
                except (OSError, ValueError) as exc:
                    errors.append(str(exc))
    return by_hash, errors, len(seen)


def embedded_metadata(path):
    """Only literal PDF Title/Author; creation dates are not publication years."""
    try:
        import pymupdf as fitz
        with fitz.open(path) as doc:
            if not doc.is_pdf or doc.needs_pass:
                return {}, "not a readable, unencrypted PDF"
            meta = doc.metadata or {}
        values = {field: meta[key].strip() for field, key in (("title", "title"), ("authors", "author"))
                  if isinstance(meta.get(key), str) and meta[key].strip()}
        return values, None
    except Exception as exc:
        return {}, f"embedded metadata unavailable: {type(exc).__name__}: {exc}"


def _visible(data):
    # Same inclusion contract as reader_catalog.by_rel(), without importing core.
    return {row.get("rel"): row for row in data["files"].values()
            if row.get("imported") and row.get("rel")}


def propose(data, roots):
    proposed = copy.deepcopy(data)
    files = data["files"]
    index, scan_errors, scanned = scan_pdfs(roots)
    authorities, orphans = {}, {}
    for key, row in files.items():
        digest = _hash(row)
        if row.get("imported") and row.get("rel") and not row.get("duplicate"):
            authorities.setdefault(digest, []).append((key, row))
        if row.get("duplicate") and not row.get("imported"):
            orphans.setdefault(digest, []).append(key)
    report = {"scan": {"pdfs": scanned, "errors": scan_errors}, "rows": []}
    for digest, keys in orphans.items():
        for key in keys:
            row = files[key]
            item = {"key": key, "sha256": digest, "status": "unresolved"}
            report["rows"].append(item)
            targets = authorities.get(digest, []) if digest else []
            if digest is None:
                item["reason"] = "invalid_sha256"
                continue
            if scan_errors:
                item["reason"] = "incomplete_scan"
                continue
            matches = index.get(digest, [])
            item["matches"] = matches
            if len(matches) != 1:
                item["reason"] = "missing_pdf" if not matches else "multiple_pdf_matches"
                continue
            match = matches[0]
            if len(targets) > 1:
                item["reason"] = "multiple_authoritative_records"
                item["authoritative_records"] = [k for k, _ in targets]
                item["conflicts"] = {
                    field: [{"key": k, "value": r.get(field)} for k, r in targets]
                    for field in ("rel",) + METADATA
                    if len({json.dumps(r.get(field), sort_keys=True) for _, r in targets}) > 1}
                continue
            if not targets and len(keys) > 1:
                item["reason"] = "multiple_orphan_records_no_canonical"
                continue
            canonical_key, canonical = targets[0] if targets else (None, {})
            conflicts = {}
            if targets and canonical["rel"] != match["rel"]:
                conflicts["canonical.rel"] = {"catalog": canonical["rel"], "landed": match["rel"]}
            if not _missing(row.get("rel")) and row["rel"] != match["rel"]:
                conflicts["rel"] = {"catalog": row["rel"], "landed": match["rel"]}
            if not _missing(row.get("canonical")) and row["canonical"] != canonical_key:
                conflicts["canonical"] = {"catalog": row["canonical"], "recovered": canonical_key}
            # Do not let a repaired row shadow another record under by_rel().
            occupied = [k for k, r in files.items() if k != canonical_key and r.get("imported")
                        and r.get("rel") == match["rel"]]
            if occupied:
                conflicts["occupied_rel"] = occupied
            embedded, warning = embedded_metadata(match["path"])
            if warning:
                item["metadata_warning"] = warning
            try:
                if _digest(Path(match["path"])) != digest:
                    raise ValueError("PDF bytes changed after scan")
            except (OSError, ValueError) as exc:
                item.update(reason="pdf_changed_or_unreadable", error=str(exc))
                continue
            evidence, recovered = {}, {}
            for field in METADATA:
                sources = []
                if not _missing(canonical.get(field)):
                    sources.append({"source": f"catalog.files[{canonical_key!r}].{field}",
                                    "value": canonical[field]})
                if field in embedded:
                    sources.append({"source": f"PDF {match['path']} /{'Title' if field == 'title' else 'Author'}",
                                    "value": embedded[field]})
                if not _missing(row.get(field)):
                    sources.append({"source": f"catalog.files[{key!r}].{field}", "value": row[field]})
                if len({json.dumps(s["value"], sort_keys=True) for s in sources}) > 1:
                    conflicts[field] = sources
                elif sources and _missing(row.get(field)):
                    recovered[field] = sources[0]["value"]
                    evidence[field] = sources
            if conflicts:
                item.update(reason="conflicting_evidence", conflicts=conflicts)
                continue
            repaired = proposed["files"][key]
            repaired.update(recovered)
            repaired["rel"] = match["rel"]
            if targets:
                repaired["canonical"] = canonical_key
            else:
                repaired["imported"] = True
                repaired.pop("duplicate", None)
                repaired.pop("canonical", None)
            changed = {field: {"before": row.get(field), "after": repaired.get(field)}
                       for field in sorted(row.keys() | repaired.keys())
                       if (field in row) != (field in repaired) or row.get(field) != repaired.get(field)}
            item.update(status="repaired" if changed else "unchanged", changes=changed,
                        metadata_sources=evidence, canonical=canonical_key,
                        missing_metadata=[f for f in METADATA if _missing(repaired.get(f))])
    report["summary"] = {status: sum(r["status"] == status for r in report["rows"])
                         for status in ("repaired", "unresolved", "unchanged")}
    report["summary"].update(visible_before=len(_visible(data)), visible_after=len(_visible(proposed)))
    return proposed, report


def write_proposal(output, payload):
    """Publish a complete new file atomically, refusing existing destinations.

    A same-directory hard link is an atomic create-if-absent on NTFS/POSIX.
    Unlike replace(), it cannot clobber an input alias or a racing writer.
    """
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".reader-repair-", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp, output)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True, type=Path, help="explicit copied input catalog")
    parser.add_argument("--pdf-root", required=True, action="append", metavar="REL=PATH",
                        help="explicit landed PDF directory and its catalog path prefix; repeatable")
    parser.add_argument("--output", type=Path, help="new proposed catalog; omitted means dry run")
    args = parser.parse_args(argv)
    try:
        catalog = args.catalog.resolve(strict=True)
        if args.output and (args.output.resolve() == catalog or os.path.lexists(args.output)):
            raise ValueError("output must be a new, separate file; input and existing files are never overwritten")
        roots = [parse_root(value) for value in args.pdf_root]
        raw, data = read_catalog(catalog)
        proposed, report = propose(data, roots)
        report.update(catalog=str(catalog), input_sha256=hashlib.sha256(raw).hexdigest(),
                      roots=[{"rel": str(rel), "path": str(path)} for rel, path in roots],
                      mode="proposal" if args.output else "dry_run")
        if catalog.read_bytes() != raw:
            raise ValueError("input catalog changed during recovery; no proposal written")
        if args.output:
            payload = (json.dumps(proposed, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
            write_proposal(args.output, payload)
            report["output"] = str(args.output.resolve())
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return 1 if report["summary"]["unresolved"] or report["scan"]["errors"] else 0
    except (OSError, ValueError) as exc:
        print(f"reader catalog repair: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
