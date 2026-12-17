"""The list behind the Workbench's Reports tile (Apps; "in apps tile do reports and thats where we can
store these reports").

A visual report built for the owner is listed with one command, from any worker, no code edit and no link to ask for:

    python tools/reports.py add --title "PRC post-mortem" --what "Why the final landed at rank 9" \\
        --path analysis/prc-postmortem-2026-11/index.html [--date 2026-11-02]
    python tools/reports.py list          # what the page shows now (newest first; a missing file is hidden)
    python tools/reports.py remove --path <path>

One line per report in registry/reports/reports.jsonl: {"title","what","path","date"}; the path is relative to the
workspace and keeps its address (no date in a new file name), a second `add` for the same path updates the line.
A line whose file is not there (yet) stays in the manifest and is not shown, so a report can be listed before its
build ends. Nothing personal goes in a title or description: no email, phone or address.
The page is panes/reports.py, /api/reports/page, same origin on 8380 and 8390.
"""
import argparse
import datetime as dt
import fcntl
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "registry" / "reports" / "reports.jsonl"
PAGES = ROOT / "tools" / "themeswitch_pages.json"
KINDS = {".html", ".htm", ".pdf"}
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _read(manifest):
    out = []
    try:
        lines = Path(manifest).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("title") and e.get("path") and _DATE.fullmatch(str(e.get("date", ""))):
            out.append({"title": str(e["title"]), "what": str(e.get("what", "")), "path": str(e["path"]),
                        "date": e["date"]})
    last = {e["path"]: i for i, e in enumerate(out)}     # merge=union (.gitattributes) can leave a path twice: its last line stands
    return [e for i, e in enumerate(out) if last[e["path"]] == i]


def _write(manifest, entries):
    manifest = Path(manifest)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest.with_name(f"{manifest.name}.{os.getpid()}.tmp")
    tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries), encoding="utf-8")
    os.replace(tmp, manifest)


def _locked(manifest):
    manifest = Path(manifest)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    f = open(manifest.with_name(manifest.name + ".lock"), "w")
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def _inside(path, root):
    """The file under root a manifest path names, or None (absolute, ../ and symlinks out of root are refused)."""
    try:
        p = (Path(root) / path).resolve()
        p.relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return None
    return p if p.suffix.lower() in KINDS and p.is_file() else None


def listed(manifest=None, root=None):
    """Entries whose file exists, newest first (a later line wins a tie on the date)."""
    manifest, root = manifest or MANIFEST, root or ROOT
    entries = [e for e in _read(manifest) if _inside(e["path"], root)]
    entries = [e for _, e in sorted(enumerate(entries), key=lambda ie: (ie[1]["date"], ie[0]), reverse=True)]
    return entries


def add(title, what, path, date=None, manifest=None, root=None, pages=None):
    manifest = manifest or MANIFEST
    for field in (title, what):
        if re.search(r"@|\+?\d[\d \-]{8,}\d", re.sub(r"\d{1,4}[-.]\d{1,2}[-.]\d{1,4}", "", field)):
            raise ValueError("a title or description carries nothing personal: no email, phone number or address")
    if Path(path).is_absolute() or ".." in Path(path).parts or Path(path).suffix.lower() not in KINDS:
        raise ValueError("path: relative to the workspace, an .html or .pdf file")
    date = date or dt.date.today().isoformat()
    if not _DATE.fullmatch(date):
        raise ValueError("date: YYYY-MM-DD")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import filmnotes      # a film page (tools/film.py) is listed only after its gate passed with every note of the owner's answered
    blocked, why = filmnotes.page_blocked(path)
    if blocked:
        raise ValueError(why)
    entry = {"title": title.strip(), "what": what.strip(), "path": path, "date": date}
    with _locked(manifest):
        rest = [e for e in _read(manifest) if e["path"] != path]
        _write(manifest, rest + [entry])
    _register_switch(path, root or ROOT, pages or PAGES, Path(manifest).with_name("themeswitch"))
    return entry


def _register_switch(path, root, pages, lock):
    """A listed page that already carries the current switch goes into themeswitch_pages.json here: a printed note
    asking the worker to add it was missed again and again (test_reports.SwitchTest, suite-nightly 29-11)."""
    import themeswitch
    try:
        html = (Path(root) / path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False          # not built yet, or a PDF: main() prints the note
    if not themeswitch.has_current(html):
        return False
    with _locked(lock):             # registry/reports/themeswitch.lock, ignored by git
        try:
            entries = json.loads(Path(pages).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if path in {p["path"] for p in entries}:
            return False
        entries.append({"path": path, "kind": "static"})
        tmp = Path(f"{pages}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(entries, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, pages)
    return True




def remove(path, manifest=None):
    manifest = manifest or MANIFEST
    with _locked(manifest):
        old = _read(manifest)
        _write(manifest, [e for e in old if e["path"] != path])
    return len(old) - len([e for e in old if e["path"] != path])


def _has_switch_entry(path):
    try:
        return path in {p["path"] for p in json.loads((ROOT / "tools" / "themeswitch_pages.json").read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return False


def shown_date(iso, today=None):
    """dd-mm, with the year when it is not this year."""
    y, m, d = iso.split("-")
    return f"{d}-{m}" if int(y) == (today or dt.date.today()).year else f"{d}-{m}-{y}"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("--title", required=True)
    a.add_argument("--what", required=True, help="one line: the question the report answers")
    a.add_argument("--path", required=True)
    a.add_argument("--date")
    sub.add_parser("list")
    r = sub.add_parser("remove")
    r.add_argument("--path", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "add":
        try:
            e = add(args.title, args.what, args.path, args.date)
        except ValueError as err:
            print(f"refused: {err}", file=sys.stderr)
            return 2
        shown = bool(_inside(e["path"], ROOT))
        print(f"listed: {e['title']} ({shown_date(e['date'])})" + ("" if shown else " - file not there yet, hidden until it is"))
        if not _has_switch_entry(e["path"]):
            print("note: no light/night switch registered for this page yet: put <!--tsw:btn--><!--/tsw:btn--> in its top bar, "
                  "run `python tools/themeswitch.py sync <path>` and add it to tools/themeswitch_pages.json (test_reports.py fails until then)")
    elif args.cmd == "list":
        for e in listed():
            print(f"{shown_date(e['date'])}  {e['title']}  {e['path']}")
    else:
        print(f"removed {remove(args.path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
