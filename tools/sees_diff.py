#!/usr/bin/env python
"""Does this commit change anything the Workbench draws? The proof an auto review needs for browser code ("im getting a lot of test
copies for things that dont need a test copy at all"; his Yes on "Auto review for browser code with nothing to see").

    <workspace>/.venv/bin/python tools/sees_diff.py --copy <test copy name>          its commit and its seed: what the loop runs
    <workspace>/.venv/bin/python tools/sees_diff.py <branch|sha> [--seed workbench/test/x.py] [--view '/#workspace/agent' ...]

Main and the merge of the commit into main (the tree his test copy shows), each on a fixture server of its own with the same seed, each view at a desk
and a phone size in one headless Chromium (throwaway profile, muted, the page clock frozen at one instant, animations off, every draw given the same answers
to the page's own GETs), compared pixel for pixel.
Main is drawn twice: what differs between those two is what moves by itself (a spinner, a live count) and is left out, and a view where too much moves
cannot be judged, so it counts as changed. `same` is true only when every view of every size is the same outside that.

Why pixels and not a word: a worker or a review that says "nothing to see" is a claim, and a CSS rule that moves one badge reads as harmless in a diff.
The rendered page is what he sees. What a static view cannot show (a toast on a click, a behaviour) stays the blind review's to judge: an auto review
was what this proved under the v1 ledger. Since v2 (wave 3, brief O-1) a task with no `Bucket:` lands on its re-run check or review alone and
his Pass is for what the brief put on his tray; a pixel diff that drew the same still goes on record as its own proof (tools/githooks/pane_pass.py SAME).

Prints one JSON line and appends it to registry/testcopy/sees.jsonl; the latest row for a commit decides (`same_for`). The pictures of a changed view
(main, the commit, the difference in red) stay in /var/tmp/testcopies/sees/<sha8>/ for the review and for him.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))
from tools import testcopy as tc          # noqa: E402 - the one module the pane imports too (workbench/panes/testcopy.py), so a test's patch reaches both

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SIZES = {"desk": {"viewport": {"width": 1440, "height": 900}},
         "phone": {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True}}   # phone.css and phone.js draw only here
SETTLE_MS = 2500           # a pane that fills from a fetch or an SSE first event
MOVES_MAX = 0.02           # share of a view that may move by itself before the view cannot be judged
READY_S = 90
BATCH = 8                  # views drawn side by side: 16 pages at most at once, about 1.5 GB of Chromium
PORTS = range(8840, 8900)  # the scratch range (workbench/test/scratch_harness.py 8500-8999), below the test copies' own 8900-8999
BROWSER_FILE = re.compile(r"(?:^|/)static/|\.(?:html?|css|js|mjs|webmanifest)$", re.I)


def sees_file():
    if os.environ.get("WB_TESTCOPY_SEES"):
        return Path(os.environ["WB_TESTCOPY_SEES"])
    return tc.passes_file().parent / "sees.jsonl"


def browser_files(files):
    """The files of these that only a browser runs or draws: what an auto review covers only with this proof."""
    return [f for f in files if BROWSER_FILE.search(f)]


EVERY = "*"                # a shared file: every pane's view, read off the servers' own /api/boot when they are up


def views_for(files):
    """(the views that draw these browser files, the files no view here draws). A shared file (index.html, a top-level script or style: app.css holds rules for
    every pane) draws in every pane, so it gets EVERY; a pane's own script or style only in its own pane (workbench/static/panes/<name>.js, its route
    #workspace/<name>). vendor/ draws only with its content (pdfjs with a PDF, katex with math), the report and course chats and the Apps pages are pages of
    their own: no view here shows them as he would, so this cannot prove them and they go to him (the blind review of 06-11 found the gap: a red
    .quota-meters rule in app.css came out "same" on home and agent alone)."""
    views, lost = [], []
    for f in browser_files(files):
        rel = f.removeprefix("workbench/static/")
        if rel == f:
            lost.append(f)
        elif rel.startswith("panes/agent/") or rel.startswith("panes/agent."):
            views.append("/#workspace/agent")
        elif rel.startswith("panes/") and rel.count("/") == 1:
            views.append("/#workspace/" + rel[len("panes/"):].split(".")[0])
        elif "/" not in rel and (not rel.endswith(".html") or rel == "index.html"):
            views.append(EVERY)
        else:
            lost.append(f)
    return list(dict.fromkeys(views)), lost


def every_view(*urls):
    """Each pane's view, from the servers' own list (main's and the commit's: a new pane counts too)."""
    import urllib.request
    ids = []
    for url in urls:
        req = urllib.request.Request(url + "/api/boot", headers={"X-Workbench": "1"})
        with urllib.request.urlopen(req, timeout=30) as r:
            ids += [p["id"] for p in json.loads(r.read()).get("panes") or [] if p.get("id")]
    return ["/#workspace/" + i for i in dict.fromkeys(["home", "agent", *ids])]


def same_for(sha):
    """The latest row for this commit, when it says the commit draws nothing new; None otherwise (no row, a changed view, an error)."""
    row = None
    try:
        lines = sees_file().read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            got = json.loads(line)
        except ValueError:
            continue
        if got.get("sha") == sha:
            row = got
    return row if row and row.get("same") is True else None


def _record(row):
    if not os.environ.get("WB_TESTCOPY_SEES"):          # a test with a store of its own may write it; one without may not touch the real record
        tc.refuse_real_gate_in_tests()
    path = sees_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def _python(repo):
    venv = Path(repo) / ".venv/bin/python"
    return str(venv) if venv.is_file() else sys.executable


def _free_port():
    for port in PORTS:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port in the scratch range")


class Fixture:
    """One built tree on a fixture server, seeded as its test copy is (tools/testcopy.py serve)."""

    def __init__(self, repo, tree_dir, seed_file=""):
        self.repo, self.tree_dir, self.seed_file = repo, Path(tree_dir), seed_file
        self.proc, self.home, self.port, self.land = None, "", 0, ""

    def __enter__(self):
        self.port = _free_port()
        env = tc._supervisor_env()
        env.update(WB_TESTCOPY="1", WB_TESTCOPY_DOOR=str(self.port), WB_TESTCOPY_TOKEN="x", WB_TESTCOPY_TAIL="{}", WB_SERVE_MAX_S="900")
        if self.seed_file and re.search(r"^def install\(", Path(self.seed_file).read_text(encoding="utf-8"), re.M):
            env["WB_SCRATCH_SEED_ROUTES"] = str(self.seed_file)
        log = self.tree_dir.parent / (self.tree_dir.name + ".log")
        with open(log, "w", encoding="utf-8") as out:
            self.proc = subprocess.Popen([_python(self.repo), str(self.tree_dir / "workbench/test/fixture_probe.py"), "serve", "--port", str(self.port)], cwd=str(self.tree_dir),
                                         env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True, creationflags=NO_WINDOW)
        end = time.monotonic() + READY_S
        while True:
            text = log.read_text(encoding="utf-8", errors="replace")
            if "SERVE READY" in text:
                m = re.search(r"^SCRATCH root=.* home=(.*) port=\d+$", text, re.M) or re.search(r"^Fixture home: (.*)$", text, re.M)
                self.home = m.group(1) if m else ""
                break
            if self.proc.poll() is not None:
                self.__exit__()
                raise RuntimeError("the fixture server died at start: " + text[-400:])
            if time.monotonic() > end:
                self.__exit__()
                raise RuntimeError(f"the fixture server was not ready in {READY_S} s")
            time.sleep(.2)
        if self.seed_file:
            r = subprocess.run([_python(self.repo), str(self.seed_file), self.url, self.home], capture_output=True, text=True, timeout=tc.SEED_S, cwd=str(self.tree_dir),
                               env=env, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            if r.returncode:
                self.__exit__()
                raise RuntimeError(f"its seed failed: {(r.stderr or r.stdout)[-400:]}")
            self.land = tc._land_of(r.stdout)
        return self

    @property
    def own(self):
        """A pattern for this server's own checkout as the page may print it."""
        return re.escape(str(self.tree_dir)) + r"(?:/\.scratch-[^/\s]+)?"

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            if self.home:
                try:
                    (Path(self.home) / "serve.stop").touch()
                except OSError:
                    pass
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, 9)
                except OSError:
                    self.proc.kill()
                self.proc.wait()
        self.proc = None


OWN_PATHS = """(pat) => {
    const re = new RegExp(pat, 'g');
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n = walk.nextNode(); n; n = walk.nextNode()) if (n.nodeValue.search(re) >= 0) n.nodeValue = n.nodeValue.replace(re, '/copy');
    for (const e of document.querySelectorAll('[title]')) e.title = e.title.replace(re, '/copy');
}"""
LEVELS = 16                # of 255 per channel: a glow, a dot or the home ring that pulses comes out 1-10 levels apart between two draws of the same page (06-11). Turning animations off instead would hide a new one
GROW = 9                   # px: a live digit that happens to repeat between the two draws of main still sits next to one that moved


ANSWERS = "**/api/**"


def _draw(browser, jobs, size, frozen, answers):
    """Draw [(url, path, own)] at once, one page each: they load side by side, settle once, and are shot one by one.
    `answers`: what the servers said to the page's own GETs, kept from the first draw that asked and given to every later one, on both servers.
    The two servers are two processes on a live machine (the head bar's CPU and week, a run's progress): with the same answers in, a pixel that differs comes from
    the browser code, which is what this proves. Keyed by the whole address, so code that asks something new gets its own answer. A stream is left alone.
    `own`: each server prints its own checkout, which differs by where it runs and by nothing he could judge."""
    from playwright.sync_api import Error as PlaywrightError

    def same_answers(route):
        req = route.request
        if req.method != "GET" or req.resource_type not in ("fetch", "xhr") or "event-stream" in (req.headers.get("accept") or ""):
            route.continue_()
            return
        key = req.url.split("/api/", 1)[-1]
        try:
            if key not in answers:
                got = route.fetch(timeout=15_000)
                answers.setdefault(key, {"status": got.status, "body": got.body(), "content_type": got.headers.get("content-type", "application/json")})
            route.fulfill(**answers[key])
        except PlaywrightError:
            # A long poll (/api/chat/state?wait=20) still in flight when its page's context closes: left raised, it surfaced in the next draw's
            # new_context and failed every check of the day (18-11). That request's answer is no longer drawn anywhere.
            return
    contexts, pages = [], []
    try:
        for url, path, own in jobs:
            context = browser.new_context(**SIZES[size], reduced_motion="reduce", color_scheme="light", locale="en-GB", timezone_id="Europe/Amsterdam")
            contexts.append(context)
            context.route(ANSWERS, same_answers)
            page = context.new_page()
            page.clock.set_fixed_time(frozen)
            page.goto(url, wait_until="commit", timeout=30_000)
            pages.append(page)
        for page in pages:
            page.wait_for_load_state("load", timeout=30_000)
        pages[0].wait_for_timeout(SETTLE_MS)
        for page, (url, path, own) in zip(pages, jobs):
            if own:
                page.evaluate(OWN_PATHS, own)
        pages[0].wait_for_timeout(100)
        for page, (url, path, own) in zip(pages, jobs):
            page.screenshot(path=str(path), full_page=True, animations="disabled", caret="hide")
    finally:
        for context in contexts:
            try:
                context.unroute_all(behavior="ignoreErrors")       # Playwright's own advice for routes in flight at close
            except PlaywrightError:
                pass
            context.close()


def _differs(x, y):
    """255 where any channel of the two differs by more than LEVELS."""
    from PIL import ImageChops
    r, g, b = ImageChops.difference(x, y).split()
    return ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v > LEVELS else 0)


def compare(main_a, main_b, new, out=None):
    """(changed px outside what moves, px that move by themselves, px in the view). Sizes that differ: the whole view changed."""
    from PIL import Image, ImageChops
    a, b, c = (Image.open(p).convert("RGB") for p in (main_a, main_b, new))
    total = c.size[0] * c.size[1]
    if a.size != c.size:
        return total, 0, total
    from PIL import ImageFilter
    moves = _differs(a, b) if a.size == b.size else Image.new("L", a.size, 255)
    moves = moves.filter(ImageFilter.MaxFilter(2 * GROW + 1))
    diff = _differs(a, c)
    changed = ImageChops.subtract(diff, moves)
    n_changed, n_moves = changed.histogram()[255], moves.histogram()[255]
    if out and n_changed:
        red = Image.new("RGB", c.size, (230, 0, 0))
        Image.composite(red, c.point(lambda v: v // 3 + 170), changed).save(out)
    return n_changed, n_moves, total


def run(ref, seed="", views=(), repo=None, record=True):
    """Draw main and the merge of `ref`, compare, and put the row on record. The row: {sha, main, same, views, files, shots} or {..., error}."""
    repo = Path(repo or tc.repo_root())
    sha = tc._git(repo, "rev-parse", "--verify", ref + "^{commit}")
    main = tc._git(repo, "rev-parse", "--verify", tc.main_ref() + "^{commit}")
    base_tree = tc._git(repo, "rev-parse", "--verify", main + "^{tree}")
    row = {"at": time.time(), "sha": sha, "main": main, "same": False, "views": []}
    work = tc.work() / "sees" / sha[:8]
    try:
        new_tree = tc.merged_tree(repo, sha)
        row["files"] = [f for f in tc._git(repo, "diff", "--name-only", base_tree, new_tree).splitlines() if f][:60]
        if base_tree == new_tree:
            row.update(same=True, why="the merge changes nothing on main")
            return row
        drawn, lost = views_for(row["files"])
        if not drawn and not lost:
            row.update(same=True, why="no file a browser runs or draws")
            return row
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        tc.build_tree(repo, base_tree, work / "main")
        tc.build_tree(repo, new_tree, work / "new")
        seed_file = str(work / "new" / seed) if seed else ""
        if seed_file and not Path(seed_file).is_file():
            raise RuntimeError(f"no seed {seed} on {ref}")
        from playwright.sync_api import sync_playwright
        frozen, answers = int(time.time() * 1000), {}
        with Fixture(repo, work / "main", seed_file) as base, Fixture(repo, work / "new", seed_file) as new, sync_playwright() as pw:
            shown = [v for v in drawn if v != EVERY]
            if EVERY in drawn:
                shown = every_view(base.url, new.url) + shown
            shown = list(dict.fromkeys([*shown, *([new.land] if new.land else []), *views]))
            row["drawn"] = shown
            browser = pw.chromium.launch(headless=True, args=["--mute-audio", "--font-render-hinting=none", "--disable-lcd-text"])
            try:
                def draw(some, size):
                    """Five draws of each view at this size: warm main, warm the commit, main and the commit side by side, main again. The rows, by view."""
                    shot = lambda i, who: work / f"{i}-{size}-{who}.png"
                    # a first visit to a fresh server saves a tab ("Tab 1", then "Not a saved tab"): every draw after these is a later one. Main first, so the answers are main's
                    _draw(browser, [(base.url + v, work / f"warm-{i}.png", base.own) for i, v in some], size, frozen, answers)
                    _draw(browser, [(new.url + v, work / f"warm-{i}.png", new.own) for i, v in some], size, frozen, answers)
                    _draw(browser, [(base.url + v, shot(i, "main"), base.own) for i, v in some] + [(new.url + v, shot(i, "new"), new.own) for i, v in some], size, frozen, answers)
                    _draw(browser, [(base.url + v, shot(i, "main2"), base.own) for i, v in some], size, frozen, answers)
                    got = {}
                    for i, v in some:
                        changed, moves, total = compare(shot(i, "main"), shot(i, "main2"), shot(i, "new"), out=work / f"{i}-{size}-diff.png")
                        got[i] = {"view": v, "size": size, "changed": changed, "moves": moves, "px": total, "judged": moves <= MOVES_MAX * total, "i": i}
                    return got

                for size in SIZES:
                    for at in range(0, len(shown), BATCH):
                        got = draw(list(enumerate(shown))[at:at + BATCH], size)
                        # A toast timed by the page ("the claude CLI is not on PATH") is in some draws and not others (06-11). One more set of five draws for a view that
                        # changed or moved too much, and it stands on that set: a change the code makes is in both, so a retry cannot hide it; it only spares him noise.
                        again = [(i, got[i]["view"]) for i in got if got[i]["changed"] or not got[i]["judged"]]
                        if again:
                            for i, fresh in draw(again, size).items():
                                got[i] = {**fresh, "first": {k: got[i][k] for k in ("changed", "moves", "judged")}}
                        row["views"] += got.values()
            finally:
                browser.close()
        row["same"] = bool(row["views"]) and not lost and all(v["judged"] and not v["changed"] for v in row["views"])
        if lost:
            row["why"] = "no view here draws " + ", ".join(lost[:5])
        row["shots"] = str(work)
        keep = {(v["i"], v["size"]) for v in row["views"] if v["changed"] or not v["judged"]}
        for v in row["views"]:
            v.pop("i", None)
        for f in work.glob("*.png"):          # keep the pictures of a view that changed or cannot be judged; the rest is noise on disk
            k = f.name.split("-")
            if k[0] == "warm" or (int(k[0]), k[1]) not in keep:
                f.unlink()
    except Exception as e:                    # noqa: BLE001 - a diff that could not run proves nothing: same stays false and says why
        row["error"] = f"{type(e).__name__}: {e}"[:400]
    finally:
        for d in ("main", "new"):
            shutil.rmtree(work / d, ignore_errors=True)
        if row.get("same"):
            shutil.rmtree(work, ignore_errors=True)
        else:
            for f in work.glob("*.log"):
                f.unlink(missing_ok=True)
        if record:
            _record(row)
    return row


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("ref", nargs="?", default="")
    p.add_argument("--copy", default="", help="a test copy's name: its commit and its seed")
    p.add_argument("--seed", default="")
    p.add_argument("--view", action="append", default=[])
    a = p.parse_args(argv)
    if a.copy:
        record = tc.read(a.copy)
        if not record.get("sha"):
            p.error(f"no test copy named {a.copy}")
        a.ref, a.seed = record["sha"], a.seed or record.get("seed") or ""
    if not a.ref:
        p.error("a branch, a commit or --copy")
    row = run(a.ref, a.seed, a.view)
    print(json.dumps(row))
    return 0 if row.get("same") else 1


if __name__ == "__main__":
    sys.exit(main())
