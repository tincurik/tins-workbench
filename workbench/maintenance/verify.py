"""Trusted verifier: real UI actions, enforced exits, traces and screenshots."""
import asyncio
import contextlib
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlsplit

from .runtime import NO_WINDOW, POPEN_GROUP, command, stop_process


def get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.loads(r.read())


async def _browser_session(launcher, out, stem, width, height, url, fn, touch=False):
    browser, context, page = await launcher.launch(), None, None
    try:
        context = await browser.new_context(viewport={'width': width, 'height': height}, has_touch=touch)
        await context.tracing.start(screenshots=True, snapshots=True, sources=True)
        page = await context.new_page()
        async def deny_agent(route):
            if route.request.method == 'GET' and urlsplit(route.request.url).path in ('/api/agent/state', '/api/agent/live', '/api/agent/poll', '/api/agent/stream'):
                return await route.continue_()
            await route.fulfill(status=503, content_type='application/json', body='{"error":"provider execution disabled in shell check"}')
        await page.route('**/api/agent/**', deny_agent)
        await page.goto(url, wait_until='domcontentloaded')
        await page.locator('#addBtn').wait_for(state='visible', timeout=20000)
        await fn(page)
    finally:
        for coro in (([page.screenshot(path=str(out / f'{stem}.png'))] if page else [])
                     + ([context.tracing.stop(path=str(out / f'{stem}.trace.zip'))] if context else [])
                     + [browser.close()]):
            with contextlib.suppress(Exception):
                await coro


async def browser_journeys(url, out, engines=('chromium',), plan=None):
    from playwright.async_api import async_playwright
    rows = []
    record = lambda name, passed, detail='': rows.append(dict(name=name, passed=bool(passed), detail=str(detail)[:1500]))
    async with async_playwright() as pw:
        for engine in engines:
            for width, height in ((1440, 900), (390, 844)):
                name = f'{engine}-{width}'
                async def shell_check(page, name=name, width=width):
                    errors = []
                    page.on('pageerror', lambda e: errors.append(str(e)))
                    before = await page.locator('.wbcell').count()
                    await page.locator('#addBtn').click(timeout=5000)  # hit the visible control, never WB.addCell()
                    await page.wait_for_timeout(300)
                    record(name + ': add pane by visible button', await page.locator('.wbcell').count() == before + 1)
                    if width < 500:
                        current = await page.locator('.wbcell.active .barStackN').inner_text()
                        await page.locator('.wbcell.active button[title="previous pane"]').click()
                        record(name + ': switch pane by touch control', current != await page.locator('.wbcell.active .barStackN').inner_text())
                    count = await page.locator('.wbcell').count()
                    await page.reload(wait_until='domcontentloaded')
                    await page.locator('#addBtn').wait_for(state='visible')
                    record(name + ': reload retains panels', await page.locator('.wbcell').count() == count)
                    dims = await page.evaluate('''() => ({w:innerWidth, scroll:document.documentElement.scrollWidth,
                        cells:[...document.querySelectorAll('.wbcell')].filter(e=>getComputedStyle(e).display!=='none').map(e=>e.getBoundingClientRect().width)})''')
                    record(name + ': no horizontal page overflow', dims['scroll'] <= dims['w'] + 2, dims)
                    if width < 500:
                        record(name + ': one usable full-width pane', len(dims['cells']) == 1 and dims['cells'][0] >= width - 25, dims)
                    record(name + ': no browser exceptions', not errors, errors)
                try:
                    await _browser_session(getattr(pw, engine), out, name, width, height, url, shell_check, touch=width < 500)
                except Exception as e:
                    record(name + ': journey completed', False, e)
        if plan:
            from .journeys import validate_plan, execute
            validate_plan(plan)
            for index, journey in enumerate(plan['journeys']):
                try:
                    await _browser_session(pw.chromium, out, f'acceptance-{index}', journey['width'], 900, url,
                                           lambda page, steps=journey['steps']: execute(page, url, steps))
                    record('acceptance: ' + journey['name'], True)
                except Exception as e:
                    record('acceptance: ' + journey['name'], False, e)
    return rows


def verify(root, out, paths=(), engines=('chromium',), plan=None):
    root, out = Path(root).resolve(), Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for rel in paths:
        path = root / rel
        if not path.exists():
            continue
        if path.suffix == '.py':
            try:
                compile(path.read_bytes(), str(path), 'exec')
                rows.append(dict(name='syntax: ' + rel, passed=True))
            except Exception as e:
                rows.append(dict(name='syntax: ' + rel, passed=False, detail=str(e)))
        if path.suffix == '.js':
            r = command(['node', '--check', path], timeout=30)
            rows.append(dict(name='syntax: ' + rel, passed=r.returncode == 0,
                             detail=r.stderr.decode('utf-8', 'replace')[:1000]))
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    url = f'http://127.0.0.1:{port}'
    with (out / 'server.log').open('wb') as log:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name('scratch_server.py')),
                                 str(root), str(out / 'home'), str(port)], cwd=root,
                                stdout=log, stderr=log, creationflags=NO_WINDOW, **POPEN_GROUP)
        from .processes import OwnedJob
        job = OwnedJob(proc)
        try:
            started = time.monotonic()
            while True:
                if proc.poll() is not None:
                    raise RuntimeError('scratch server exited; see server.log')
                try:
                    boot = get(url + '/api/boot')
                    break
                except Exception:
                    if time.monotonic() - started > 35:
                        raise TimeoutError('scratch server startup timed out')
                    time.sleep(.3)
            broken = [p for p in boot.get('panes', []) if p.get('broken')]
            rows.append(dict(name='server: panes load', passed=not broken, detail=str(broken)))
            if any(p.endswith('.py') for p in paths):
                from .release import reload_panes
                reloaded = reload_panes(url)
                rows.append(dict(name='server: safe reload preserves provider modules',
                                 passed=bool(reloaded.get('ok')) and 'agent' in reloaded.get('skipped', [])))
            rows += asyncio.run(browser_journeys(url, out, engines, plan))
        except Exception as e:
            rows.append(dict(name='verification infrastructure', passed=False, detail=str(e)))
        finally:
            try:
                stop_process(proc)
            finally:
                job.close()
    result = dict(passed=bool(rows) and all(r['passed'] for r in rows), checks=rows,
                  coverage='shell layout, real add/switch actions, reload persistence, syntax; '
                           'does not certify native chat, real phone keyboard or attachments')
    (out / 'verdict.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    return result
