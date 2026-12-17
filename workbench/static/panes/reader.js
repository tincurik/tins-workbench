/* Reader — a real PDF.js viewer, wired to the Reading Bridge.
 *
 * This is the same engine as the VS Code PDF preview, driven by PDF.js's own
 * prebuilt viewer components (EventBus / PDFViewer / PDFLinkService /
 * PDFFindController). That is deliberate: continuous scroll, a selectable text
 * layer, working internal links, find-in-document and correct zoom are all
 * things you get for free by using those components and get subtly wrong by
 * hand-rolling page layout. See static/vendor/pdfjs/README.md.
 *
 * THE BRIDGE IS THE POINT. ~/.claude/reading-state.json is what the agent in
 * the VS Code chat reads, and this pane writes it in exactly the shape the
 * extension writes. Two rules, both learned the hard way:
 *
 *   1. Mounting NEVER writes. An earlier version published on mount and moved
 *      the user from page 239 of the book they were reading to page 1 of
 *      whichever PDF sorted first. Publishing is armed only by a real user
 *      gesture in the viewer, and even then only when the page actually
 *      differs from what the bridge already holds.
 *   2. Open where the user actually is — the bridge's file, at the bridge's
 *      page. If the bridge points somewhere unreadable, say so and leave it
 *      alone rather than quietly replacing it.
 *
 * The page text that gets published comes from the server (PyMuPDF), not from
 * the PDF.js instance rendering here: one extractor, one answer, whichever
 * window or split cell did the publishing.
 *
 * It is NOT, however, the same string the VS Code extension writes — that was
 * checked, not assumed. The extension joins pdf.js getTextContent() items in
 * the webview (extension.js), which on p.239 of the book gives the same words
 * with different whitespace: 2462 characters against PyMuPDF's 2428, 0.95
 * similarity. Same content, different bytes. Making the two byte-identical
 * means choosing one extractor for BOTH readers, which is not this pane's
 * call to make alone.
 */
(() => {
  const VEND = '/static/vendor/pdfjs/';

  /* Pane-owned CSS (tokens work across both themes; loaded after vendored pdf_viewer.css). */
  const STYLE = `
.wbrd{display:flex;flex-direction:column;height:100%;min-height:0;position:relative}
.wbrd-views.wb-tabs{padding:4px 10px}
.wbrd-videos{flex:1 1 0;min-height:0;overflow:auto}
.wbrd [hidden]{display:none!important}
.wbrd-bar{display:flex;align-items:center;gap:6px;padding:3px 8px;background:var(--panel);flex:0 0 auto;white-space:nowrap;overflow-x:auto}
.wbrd-bar .mini{padding:2px 7px;font-size:11px;line-height:1.4}
.wbrd-bar select,.wbrd-bar input[type=text]{padding:2px 6px!important;font-size:11px!important}
.wbrd-bar::-webkit-scrollbar{height:0}
.wbrd-b1{border-bottom:1px solid var(--hair)}
.wbrd-pickBtn{width:150px;overflow:hidden;text-overflow:ellipsis;text-align:left}
.wbrd-tree{width:min(560px,calc(100% - 16px))}
.wbrd-tree .wbrd-inboxlist{max-height:min(520px,70vh)}
.wbrd-tree .fold{font-weight:650;color:var(--dim);justify-content:flex-start}
.wbrd-tree .fold .tw{flex:0 0 12px;color:var(--faint);font-size:9px}
.wbrd-tree .wbrd-inboxrow[aria-current=true] .nm{color:var(--accent);font-weight:650}
.wbrd-tree .wbrd-inboxrow:disabled{opacity:.45;cursor:default}
.wbrd-sep{width:1px;height:17px;background:var(--line);flex:0 0 auto}
.wbrd-body{flex:1;display:flex;min-height:0}
.wbrd-side{flex:0 0 202px;border-right:1px solid var(--line);background:var(--panel);display:flex;flex-direction:column;min-height:0}
.wbrd-tabs{display:flex;gap:3px;padding:6px 7px;border-bottom:1px solid var(--hair)}
.wbrd-tabs .mini{flex:1;text-align:center}
.wbrd-sscroll{flex:1;overflow:auto;padding:9px 8px}
.wbrd-main{flex:1;min-width:0;position:relative;background:var(--sunk)}
.wbrd-view{position:absolute;inset:0;overflow:auto;outline:none}
.wbrd-view .pdfViewer{color-scheme:light;--page-margin:0 auto 11px;--page-border:0}
.wbrd-view .pdfViewer .page{box-shadow:0 1px 5px rgba(0,0,0,.30)}
.wbrd-view.wbrd-paperdark .pdfViewer .page canvas,.wbrd-side.wbrd-paperdark .wbrd-thumb canvas{filter:invert(1) hue-rotate(180deg) saturate(.85) contrast(.736) brightness(.922)}
.wbrd-view.wbrd-paperdark .pdfViewer .page{background:#1f1f1f;box-shadow:0 1px 5px rgba(0,0,0,.45)}
.wbrd-side.wbrd-paperdark .wbrd-thumb .box{background:#1f1f1f;border-color:#2e2e2e}
.wbrd-thumb{display:block;width:100%;border:0;background:none;padding:0;margin:0 0 9px;cursor:pointer;text-align:center;color:var(--faint);font-size:10px;font-family:var(--mono)}
.wbrd-thumb .box{background:#fff;border:1px solid var(--line);border-radius:3px;overflow:hidden;display:flex;align-items:center;justify-content:center;margin:0 auto 3px;color:var(--faint)}
.wbrd-thumb canvas{display:block;width:100%;height:auto}
.wbrd-thumb[aria-current=true] .box{border-color:var(--accent);box-shadow:0 0 0 2px color-mix(in oklab,var(--accent) 45%,transparent)}
.wbrd-thumb[aria-current=true]{color:var(--ink)}
.wbrd-out{list-style:none;margin:0;padding:0;font-size:11.5px;line-height:1.45}
.wbrd-out ul{list-style:none;margin:0;padding:0 0 0 13px}
.wbrd-out li{margin:1px 0}
.wbrd-out .r{display:flex;gap:3px;align-items:flex-start}
.wbrd-out .tw{flex:0 0 13px;background:none;border:0;padding:0;cursor:pointer;color:var(--faint);font-size:9px;line-height:1.6}
.wbrd-out a{flex:1;color:var(--dim);cursor:pointer;padding:1px 3px;border-radius:4px}
.wbrd-out a:hover{background:var(--sunk);color:var(--ink);text-decoration:none}
.wbrd-out a[aria-current=true]{color:var(--ink);font-weight:650}
.wbrd-find{position:absolute;top:9px;right:16px;z-index:5;display:flex;gap:6px;align-items:center;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:6px 8px;box-shadow:0 4px 14px rgba(0,0,0,.18)}
.wbrd-find input[type=text]{width:190px;padding:4px 8px}
.wbrd-count{font-size:10.5px;font-family:var(--mono);color:var(--faint);min-width:78px;text-align:right}
.wbrd-badge{position:absolute;left:50%;top:12px;transform:translateX(-50%);z-index:4;pointer-events:none}
.wbrd-zoom{font-size:11px;font-family:var(--mono);color:var(--dim);min-width:42px;text-align:center}
.wbrd-more{display:inline-flex;align-items:center;gap:7px}
.wbrd-moreBtn{display:none}
@container (max-width:560px){
  .wbrd-bar.wbrd-b1{flex-wrap:wrap;overflow-x:visible;row-gap:6px}
  .wbrd-bar .wbrd-sep,.wbrd-more{display:none}
  .wbrd-bar.wbrd-b1.wbrd-open .wbrd-more{display:inline-flex;flex:1 0 100%}
  .wbrd-moreBtn{display:inline-flex}
  .wbrd-find{left:8px;right:8px;flex-wrap:wrap}
  .wbrd-find input[type=text]{width:auto;flex:1 1 100px;min-width:0}
}
.rdp-top,.rdp-bottom,.rdp-fab,.rdp-list{display:none}
@media (max-width:760px),(pointer:coarse) and (max-width:1080px){
  .wbrd-phone > .wbrd-bar{display:none}
  .wbrd-phone .wbrd-side{display:none!important}
  .wbrd-phone .wbrd-view{overscroll-behavior:contain}
  .wbrd-phone .wbrd-view .pdfViewer{padding:52px 0 76px}
  .wbrd-phone .rdp-top{position:absolute;left:0;right:0;top:0;z-index:6;display:flex;align-items:center;gap:4px;height:48px;padding:0 12px 0 0;background:color-mix(in oklab,var(--panel) 94%,transparent);border-bottom:1px solid var(--hair);transition:transform .2s ease}
  .wbrd-phone .rdp-back{width:48px;height:48px;flex:0 0 48px;padding:0;font-size:28px;line-height:1;background:none;border:0;color:var(--ink)}
  .rdp-name{flex:1;min-width:0;font-weight:650;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .wbrd-phone .rdp-bottom{position:absolute;left:0;right:0;bottom:0;z-index:6;display:flex;align-items:center;gap:10px;height:56px;padding:0 14px;background:color-mix(in oklab,var(--panel) 94%,transparent);border-top:1px solid var(--hair);transition:transform .2s ease}
  .wbrd-phone .rdp-scrub{flex:1;min-width:0;height:44px;margin:0;accent-color:var(--accent)}
  .rdp-pos{flex:0 0 auto;font-family:var(--mono);font-size:13px;color:var(--dim)}
  .wbrd-phone .rdp-fab{position:absolute;right:12px;bottom:68px;z-index:7;display:flex;flex-direction:column;align-items:flex-end;gap:10px;transition:transform .2s ease}
  .rdp-fab button{min-width:84px;height:48px;padding:0 18px;border-radius:24px;font-size:15px;font-weight:650;box-shadow:0 2px 10px #0006;border:1px solid var(--line);background:var(--panel);color:var(--ink)}
  .rdp-fab .rdp-done[aria-pressed=false]{background:#c0392b;color:#fff;border-color:#c0392b}
  .wbrd-phone.rdp-listing :is(.rdp-top,.rdp-bottom,.rdp-fab){display:none}
  .wbrd-phone.rdp-away .rdp-top{transform:translateY(-100%)}
  .wbrd-phone.rdp-away .rdp-bottom{transform:translateY(100%)}
  .wbrd-phone.rdp-away .rdp-fab{transform:translateY(56px)}
  .wbrd-phone .rdp-list{display:block;position:absolute;inset:0;z-index:8;overflow:auto;background:var(--bg);padding:12px 12px 28px}
  .rdp-cap{font-size:11.5px;letter-spacing:.07em;text-transform:uppercase;color:var(--faint);font-weight:650;margin:14px 2px 4px}
  .rdp-continue{display:block;width:100%;text-align:left;padding:14px 16px;margin:0;border:1px solid var(--line);border-radius:10px;background:var(--panel);color:var(--ink);font:inherit}
  .rdp-continue .t{font-size:16px;font-weight:650;margin:3px 0 2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .rdp-continue .s{font-size:13px;color:var(--dim)}
  .rdp-continue .bar{height:4px;border-radius:2px;background:var(--sunk);margin-top:10px;overflow:hidden}
  .rdp-continue .bar i{display:block;height:100%;background:var(--accent)}
  .rdp-row{display:flex;align-items:center;gap:10px;width:100%;min-height:64px;padding:8px 4px;margin:0;text-align:left;border:0;border-bottom:1px solid var(--hair);border-radius:0;background:none;color:var(--ink);font:inherit}
  .rdp-row .nm{flex:1;min-width:0}
  .rdp-row .nm div{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .rdp-row .nm div:first-child{font-size:14.5px;font-weight:600}
  .rdp-row .nm div:last-child{font-size:12px;color:var(--faint);font-family:var(--mono)}
  .rdp-row .pg{flex:0 0 auto;font-size:12.5px;color:var(--dim);font-family:var(--mono)}
  .rdp-row .pg.done{color:var(--gain)}
}
`;

  /* PDF.js is vendored ESM. Panes are loaded as classic scripts, so it comes in
     through dynamic import — once per page, shared across mounts. The viewer
     components read their API off globalThis.pdfjsLib, so that assignment has
     to happen between the two imports. */
  let libP = null;
  function pdfjs() {
    if (!libP) {
      libP = (async () => {
        const lib = await import(VEND + 'build/pdf.min.mjs');
        globalThis.pdfjsLib = lib;
        const view = await import(VEND + 'web/pdf_viewer.mjs');
        lib.GlobalWorkerOptions.workerSrc = VEND + 'build/pdf.worker.min.mjs';
        return {lib, view};
      })().catch(e => { libP = null; throw e; });
    }
    return libP;
  }

  const PHONE_Q = '(max-width:760px), (pointer:coarse) and (max-width:1080px)';

  /* The phone's pinch and double-tap come from WB.pinch, which figures.js
     installs on the global WB. If Figures has never mounted in this page,
     its source is evaluated once here with a stand-in WB that registers
     nothing, purely for that side effect. */
  let pinchP = null;
  function pinchKit() {
    if (window.WB.pinch) return Promise.resolve(window.WB.pinch);
    if (!pinchP) {
      pinchP = fetch('/static/panes/figures.js').then(r => r.text()).then(src => {
        new Function('WB', src + '\n//# sourceURL=/static/panes/figures.js')({registerPane() {}});
        if (!window.WB.pinch) throw new Error('figures.js did not install WB.pinch');
        return window.WB.pinch;
      }).catch(e => { pinchP = null; throw e; });
    }
    return pinchP;
  }

  /* The phone's recent papers, newest first: this browser's own list, since
     the server keeps where you are in each paper but not when you were there. */
  const RECENTKEY = 'wb-reader-recent';
  const recentRels = () => { try { return JSON.parse(localStorage.getItem(RECENTKEY)) || []; }
                             catch (_) { return []; } };
  const noteRecent = rel => {
    try {
      localStorage.setItem(RECENTKEY,
        JSON.stringify([rel, ...recentRels().filter(r => r !== rel)].slice(0, 12)));
    } catch (_) {}
  };

  function assets() {
    if (!document.getElementById('wb-pdfjs-css'))
      document.head.append(WB.el('link', {id: 'wb-pdfjs-css', rel: 'stylesheet',
        href: VEND + 'web/pdf_viewer.wb.css'}));
    if (!document.getElementById('wb-reader-css'))
      document.head.append(WB.el('style', {id: 'wb-reader-css', html: STYLE}));
  }

  /* Per-document view state: zoom, rotation and where you were on the page.
     Browser-local because it is browser UI state — the bridge holds the one
     thing that has to be shared, which is the page number. */
  const VIEWKEY = 'wb-reader-view';
  const views = () => { try { return JSON.parse(localStorage.getItem(VIEWKEY)) || {}; }
                        catch (_) { return {}; } };
  const saveView = (rel, v) => {
    try {
      const all = views(); all[rel] = v;
      const keys = Object.keys(all);
      if (keys.length > 40) delete all[keys[0]];
      localStorage.setItem(VIEWKEY, JSON.stringify(all));
    } catch (_) {}
  };

  /* Retiring a document is not just destroy(), and it is not a race either.

     PDFViewer eagerly initialises a page view per page, and the loop that does
     it captures the document proxy with no "is this still the current
     document?" guard. Retire a 709-page book while that loop is running and
     BOTH obvious moves are wrong:

       · destroy now — every outstanding getPage rejects and pdf.js logs
         "Unable to get page N to initialize viewer": 494 console errors from
         one navigation away, drowning out every real one;
       · destroy later — the loop keeps resolving against a viewer that has
         been reset, so `this._pages[n - 1]` is undefined and it throws once
         per page (247 unhandled TypeErrors per navigation, which a console
         ERROR count does not even see), or, after a document switch, quietly
         calls setPdfPage with the OLD book's page on the NEW book's page view.

     Waiting on viewer.pagesPromise cannot bridge that gap: setDocument(null)
     runs _resetView(), which REPLACES _pagesCapability, so a promise captured
     beforehand is orphaned and never settles — the wait always degrades to its
     timeout while the loop keeps running underneath.

     So the loop is not raced, it is switched off. openDoc passes
     disableAutoFetch — pdf.js then skips eager page init entirely — and puts
     a gate in front of everything else it will ask the document for (gate()
     below). Retiring closes that gate, so every consumer still holding this
     document — pdf.js's lazy page loads, the find controller's text
     extraction, the metadata probe — is left with a promise that never
     settles and simply stops. Nothing rejects, so nothing is logged, and the
     transport is destroyed AT ONCE rather than on a 6 s timer that kept a
     worker and 30 MB alive per abandoned book. */
  function retire(S) {
    if (!S) return;
    const {viewer, link, task, pdf} = S;
    S.pdf = null; S.task = null;
    if (pdf && pdf.wbCut) { try { pdf.wbCut(); } catch (_) {} }
    try { if (viewer) viewer.setDocument(null); } catch (_) {}
    try { if (link) link.setDocument(null); } catch (_) {}   // else it pins the doc
    if (!task) return;
    GUARD.until = Date.now() + 3000;
    // destroy() is async: a bare try/catch around it catches nothing
    try { Promise.resolve(task.destroy()).catch(() => {}); } catch (_) {}
  }

  /* pdf.js leaks one unhandled rejection of its own when a document is thrown
     away while a fetch of its bytes is still open: the stream sink does
     `e.ready.catch(t => { if (!this.destroyed) throw t; })`, and a cancel that
     lands before the transport has finished marking itself destroyed rethrows
     into nothing — "AbortError: signal is aborted without reason", roughly
     once in a hundred switches. It is upstream, it is in the range reader AND
     the full reader (so disabling range requests only moves it), and there is
     nothing to act on: the document is already gone.

     So it is swallowed, as narrowly as a thing like this can be — an
     AbortError, from a stack inside the vendored pdf.js, in the seconds after
     a retire. Anything else, including a real pdf.js failure, still reaches
     the console. One listener per window, shared by every cell that evaluates
     this pane. */
  const GUARD = globalThis.__wbReaderAbortGuard ||
                (globalThis.__wbReaderAbortGuard = {until: 0});
  if (!GUARD.on) {
    GUARD.on = e => {
      const r = e && e.reason;
      if (Date.now() > GUARD.until || !r) return;
      if (r.name !== 'AbortError' && r.name !== 'AbortException') return;
      if (!String(r.stack || '').includes('/vendor/pdfjs/')) return;
      e.preventDefault();
    };
    addEventListener('unhandledrejection', GUARD.on);
  }

  /* The gate. pdf.js hands the document proxy to code this pane cannot reach
     and never re-checks whether that document is still the current one, so a
     destroy underneath it surfaces as an error nobody can act on. Every
     document-level call it makes goes through here; after wbCut() the answers
     never arrive, which is the one outcome none of that code can complain
     about. `wbRawPage` stays for the pane's own callers — they have real
     error handling and would rather see a real failure than hang. */
  function gate(pdf) {
    let live = true;
    pdf.wbRawPage = pdf.getPage.bind(pdf);
    for (const m of ['getPage', 'getOutline', 'getMetadata',
                     'getOptionalContentConfig', 'getPermissions']) {
      if (typeof pdf[m] !== 'function') continue;
      const raw = pdf[m].bind(pdf);
      pdf[m] = (...a) => new Promise((res, rej) => {
        if (!live) return;                       // pending for ever, on purpose
        raw(...a).then(v => { if (live) res(v); }, e => { if (live) rej(e); });
      });
    }
    pdf.wbCut = () => { live = false; };
    return pdf;
  }

  WB.registerPane('reader', {
    full: true,

    async mount(host, ctx) {
      /* Mounting is async, so a fast pane switch can supersede a mount still
         awaiting. Without this generation check the abandoned mount would keep
         a 30 MB document alive, install listeners, and POST stale pages to the
         bridge. */
      const gen = this._gen = (this._gen || 0) + 1;
      const alive = () => this._gen === gen;
      const S = this._s = {
        pdfs: [], doc: null, page: 1, total: 0, bridge: null,
        armed: false, lastPub: null, tab: 'thumbs', rotation: 0, sideUser: null,
        timers: [], observers: [], task: null, pdf: null, viewer: null,
        link: null, surfaceSeq: 0, surfaceClaim: 0, surfaceWatch: null, surfaceMaybe: null,
      };
      assets();
      /* Reader also hosts Videos (panes/videos.py through WB.subpane). The tab is remembered per browser and
         WB.goTo('videos') lands on it (app.js HOST). Papers is the pane exactly as it was, with a Videos button on its
         bar; the Videos tab has its own Papers | Videos strip. Either click remounts the pane, so the PDF machinery
         below never runs behind the Videos tab. */
      const TABKEY = 'wb.reader.tab';
      let tab = 'papers';
      const vids = WB.hasPane?.('videos') !== false;      // a build without panes/videos.py shows no dead Videos button
      try { if (vids && localStorage.getItem(TABKEY) === 'videos') tab = 'videos'; } catch (_) {}
      const viewTab = id => {
        try { localStorage.setItem(TABKEY, id); } catch (_) {}
        WB.goTo('reader');
      };
      if (tab === 'videos') {
        host.classList.add('wb-host');
        host.append(WB.el('div', {class: 'wb-tabs wbrd-views', role: 'tablist'},
          ...[['papers', 'Papers', 'PDFs, with the page you read shared with the agent'],
              ['videos', 'Videos', 'YouTube gists you have made']].map(([id, label, hint]) =>
            WB.el('button', {class: 'wb-tab', role: 'tab', 'data-view': id, 'aria-selected': String(id === tab), title: hint,
              onclick: () => { if (id !== tab) viewTab(id); }}, label))));
        const vroot = WB.el('div', {class: 'wbrd-videos wb-subroot'});
        host.append(vroot);
        const sub = await WB.subpane('videos', vroot);
        if (!alive()) { sub.unmount(); return; }
        S.videos = sub;
        return;
      }
      const root = host;
      const mem = WB.paneState('reader', ctx);   // the paper this panel had open
      /* The phone reader is built at mount; crossing the query remounts. */
      S.mq = matchMedia(PHONE_Q);
      S.phone = S.mq.matches;
      S.onMq = () => { if (S.mq.matches !== S.phone) WB.goTo('reader'); };
      S.mq.addEventListener('change', S.onMq);

      root.append(WB.el('div', {class: 'empty'}, WB.el('span', {class: 'spin'})));
      const normalizeProject = p => String(p || '').trim() || 'workspace';
      const proj = normalizeProject((ctx && ctx.project) || WB.project);
      const surfaceProject = c => normalizeProject(c && c.project);
      const READERKEY = 'wb-reader-identity';
      let browserReader = '';
      try {
        browserReader = localStorage.getItem(READERKEY) ||
          (globalThis.crypto && crypto.randomUUID ? crypto.randomUUID() :
            Math.random().toString(36).slice(2) + Date.now().toString(36));
        localStorage.setItem(READERKEY, browserReader);
      } catch (_) { browserReader = Math.random().toString(36).slice(2); }
      let windowReader = '';
      try {
        windowReader = sessionStorage.getItem(READERKEY) ||
          (globalThis.crypto && crypto.randomUUID ? crypto.randomUUID() :
            Math.random().toString(36).slice(2));
        sessionStorage.setItem(READERKEY, windowReader);
      } catch (_) { windowReader = Math.random().toString(36).slice(2); }
      const readerId = browserReader + ':' + windowReader + ':' +
        String((ctx && ctx.cell) || 'reader');
      let d;
      try { d = await WB.get('/api/reader/list', proj ? {project: proj} : {}); }
      catch (e) { d = {ok: false, error: (e && e.message) || 'network error'}; }
      if (!alive()) return;
      WB.clear(root);
      if (!d || !d.ok) {
        root.append(WB.el('div', {class: 'pad'}, WB.el('div', {class: 'warn'},
          'Reader unavailable: ' + ((d && (d.msg || d.error)) || 'no response'))));
        return;
      }
      S.pdfs = d.pdfs || [];
      if (!S.pdfs.length) {
        root.append(WB.el('div', {class: 'empty'},
          'No PDFs found in the workspace or its projects.',
          vids ? WB.el('div', {}, WB.el('button', {class: 'mini', 'data-view': 'videos', onclick: () => viewTab('videos')}, 'Videos')) : ''));
        return;
      }

      /* ── chrome ───────────────────────────────────────────────────── */
      const bar1 = WB.el('div', {class: 'wbrd-bar wbrd-b1'});

      const sideBtn = WB.el('button', {class: 'mini', 'aria-pressed': 'true',
        title: 'Toggle the sidebar'}, '☰');

      /* The picker stays narrow to spare the bar; its dropdown list still
         opens full width, and the ‹ › buttons beside it step through the
         papers of the open one's folder, in picker order (2026-10-02). */
      const sel = WB.el('select', {class: 'f mono', title: 'Pick a paper', style: {
        width: '150px', padding: '4px 6px', fontSize: '11.5px'}});
      // Without this the picker would show the first paper in the list while
      // nothing at all is open, which is exactly the lie we just removed.
      sel.append(WB.el('option', {value: ''}, 'no paper open'));
      let group = null, curDir = null;
      S.pdfs.forEach(p => {
        if (p.dir !== curDir) {
          curDir = p.dir;
          group = WB.el('optgroup', {label: (p.dir === '.' ? 'workspace' : p.dir) +
            (p.fav ? '  ★' : '')});
          sel.append(group);
        }
        group.append(WB.el('option', {value: p.rel, disabled: !p.total || undefined,
          title: `${p.name}\n${WB.fmt.bytes(p.size)}` +
                 (p.total ? ' · ' + p.total + ' pages' : '')}, optLabel(p)));
      });
      /* A native <select> cannot fold its groups, and a project's literature
         runs to hundreds of papers ("the stupid file list is so long that i
         can never find it", 2026-10-03). So `sel` stays as the hidden model
         (value + onchange, everything else reads it) and this button opens a
         folder tree over it: folders collapsed except the open paper's and
         favourites, the rest remembered per folder, a filter that opens every
         folder with a match. */
      sel.hidden = true;
      const pickBtn = WB.el('button', {class: 'mini mono wbrd-pickBtn', title: 'Pick a paper'},
        'no paper open ▾');
      const FOLDKEY = 'wb-reader-open-folders';
      let picker = null;
      let pickEsc = null, pickAway = null, pickAwayT = null;       // the picker's listeners live on the document: closing the picker drops them
      const closePicker = () => {
        clearTimeout(pickAwayT); pickAwayT = null;
        document.removeEventListener('keydown', pickEsc);
        document.removeEventListener('pointerdown', pickAway);
        pickEsc = pickAway = null;
        if (picker) { picker.remove(); picker = null; }
      };
      S.closePicker = closePicker;               // wired before root.append / await pdfjs(), so an early unmount closes an open picker
      function openFolders() {
        try { return new Set(JSON.parse(localStorage.getItem(FOLDKEY) || '[]')); }
        catch (_) { return new Set(); }
      }
      function saveFolders(s) {
        try { localStorage.setItem(FOLDKEY, JSON.stringify([...s])); } catch (_) {}
      }
      function showPicker() {
        if (!alive()) return;
        if (picker) { closePicker(); return; }
        const el = WB.el;
        const open = openFolders();
        const cur = S.doc && S.pdfs.find(p => p.rel === S.doc.rel);
        if (cur) open.add(cur.dir);
        S.pdfs.forEach(p => { if (p.fav) open.add(p.dir); });
        const filt = el('input', {type: 'text', class: 'mono', placeholder: 'filter by name or title…',
          style: {width: '100%', padding: '4px 7px', fontSize: '11.5px', marginBottom: '6px'}});
        const list = el('div', {class: 'wbrd-inboxlist'});
        const dirs = [];
        S.pdfs.forEach(p => { if (!dirs.includes(p.dir)) dirs.push(p.dir); });
        function paint() {
          WB.clear(list);
          const q = filt.value.trim().toLowerCase();
          const hit = p => !q || (p.name + ' ' + (p.title || '') + ' ' + (p.authors || ''))
            .toLowerCase().includes(q);
          let shown = 0;
          dirs.forEach(dir => {
            const ps = S.pdfs.filter(p => p.dir === dir && hit(p));
            if (!ps.length) return;
            const isOpen = q ? true : open.has(dir);
            const read = ps.filter(p => p.read).length;
            list.append(el('button', {class: 'wbrd-inboxrow fold', title: dir,
              onclick: () => {
                if (q) return;
                open.has(dir) ? open.delete(dir) : open.add(dir);
                saveFolders(open); paint();
              }},
              el('span', {class: 'tw'}, isOpen ? '▼' : '▶'),
              el('span', {class: 'nm'}, (dir === '.' ? 'workspace'
                : d.project_rel && dir.startsWith(d.project_rel + '/')
                  ? dir.slice(d.project_rel.length + 1) : dir) +
                (ps[0].fav ? '  ★' : '')),
              el('span', {class: 'faint mono', style: {marginLeft: 'auto'}},
                ps.length + (read ? ` · ${read} read` : ''))));
            if (!isOpen) return;
            ps.forEach(p => {
              shown++;
              list.append(el('button', {class: 'wbrd-inboxrow', disabled: !p.total || undefined,
                'aria-current': cur && cur.rel === p.rel ? 'true' : undefined,
                style: {paddingLeft: '24px'},
                title: `${p.name}\n${WB.fmt.bytes(p.size)}` +
                       (p.total ? ' · ' + p.total + ' pages' : ''),
                onclick: () => { closePicker(); openDoc(p.rel, null, true); }},
                el('span', {class: 'nm'}, (p.read ? '✓ ' : '') + (p.title || p.name)),
                el('span', {class: 'faint mono'},
                  [p.total ? p.total + 'p' : p.err, p.last ? '@' + p.last : '']
                    .filter(Boolean).join(' · '))));
            });
          });
          if (!list.children.length)
            list.append(el('div', {class: 'faint', style: {fontSize: '11px', padding: '6px'}},
              'nothing matches'));
          return shown;
        }
        filt.oninput = paint;
        filt.onkeydown = e => {
          if (e.key !== 'Enter') return;
          const first = list.querySelector('.wbrd-inboxrow:not(.fold):not(:disabled)');
          if (first) first.click();
        };
        picker = el('div', {class: 'card wbrd-inbox wbrd-tree'}, filt, list);
        // on the document, not the popover: a folder click repaints the
        // list, which drops focus to <body>
        pickEsc = e => { if (e.key === 'Escape') { closePicker(); pickBtn.focus(); } };
        document.addEventListener('keydown', pickEsc);
        root.append(picker);
        paint();
        const here = list.querySelector('[aria-current=true]');
        if (here) here.scrollIntoView({block: 'center'});
        filt.focus();
        const away = pickAway = e => { if (!picker.contains(e.target) && e.target !== pickBtn) closePicker(); };
        pickAwayT = setTimeout(() => { pickAwayT = null; if (alive() && pickAway === away) document.addEventListener('pointerdown', away); }, 0);   // null: closed before this ran
      }
      pickBtn.onclick = showPicker;
      const prevDoc = WB.el('button', {class: 'mini', title: 'Previous paper in this folder ([)'}, '◀');
      const nextDoc = WB.el('button', {class: 'mini', title: 'Next paper in this folder (])'}, '▶');
      // The queue: openable papers in the open paper's folder; with nothing
      // open, the first folder in the picker (favourites sort first).
      function queue() {
        const ok = S.pdfs.filter(p => p.total);
        const dir = S.doc ? (S.pdfs.find(p => p.rel === S.doc.rel) || {}).dir
                          : (ok[0] || {}).dir;
        return ok.filter(p => p.dir === dir);
      }
      function stepDoc(d) {
        const q = queue();
        if (!q.length) return;
        const i = S.doc ? q.findIndex(p => p.rel === S.doc.rel) : -1;
        const j = i < 0 ? 0 : i + d;
        if (j >= 0 && j < q.length) openDoc(q[j].rel, null, true);
      }
      function paintQueue() {
        const q = queue();
        const i = S.doc ? q.findIndex(p => p.rel === S.doc.rel) : -1;
        prevDoc.disabled = i <= 0;
        nextDoc.disabled = !q.length || i >= q.length - 1;
        sel.title = i >= 0 ? `${q[i].title ? q[i].title + '\n' : ''}${q[i].name}
paper ${i + 1} of ${q.length} in ${q[i].dir}`
                           : 'Pick a paper';
        pickBtn.title = sel.title;
        pickBtn.textContent = (S.doc ? S.doc.title || S.doc.name : 'no paper open') + ' ▾';
      }
      prevDoc.onclick = () => stepDoc(-1);
      nextDoc.onclick = () => stepDoc(1);
      function optLabel(p) {
        const bits = [(p.read ? '✓ ' : '') + (p.title || p.name)];
        if (p.total) bits.push(p.total + 'p');
        if (p.last) bits.push('@' + p.last);
        if (p.err) bits.push(p.err);
        return bits.join('  ·  ');
      }

      /* ── bringing a paper in ───────────────────────────────────────
         The reader only serves what lives in the workspace, and that line is
         worth keeping (the phone server exposes these same routes). So a PDF
         sitting in Downloads is copied in, not opened where it lies, and the
         same popover takes an upload from whatever device is browsing — which
         is the only route that works from the phone (2026-09-02). */
      const addBtn = WB.el('button', {class: 'mini', title:
        'Open a PDF from this machine or from this device'}, '+');
      let inbox = null, inboxAway = null, inboxAwayT = null;        // inboxAway is on the document too, and goes with the popover
      const closeInbox = () => {
        clearTimeout(inboxAwayT); inboxAwayT = null;
        document.removeEventListener('pointerdown', inboxAway);
        inboxAway = null;
        if (inbox) { inbox.remove(); inbox = null; }
      };
      S.closeInbox = closeInbox;                 // wired before root.append / await pdfjs(), so an early unmount closes an open popover
      const DESTKEY = 'wb-reader-dest';

      async function importPdf(body, label) {
        const dst = inbox && inbox.querySelector('select');
        const dest = dst ? dst.value : 'library';
        try { localStorage.setItem(DESTKEY, dest); } catch (_) {}
        WB.toast('copying ' + label + '…');
        let r;
        try { r = await WB.post('/api/reader/import', Object.assign({dest}, body)); }
        catch (e) { r = {ok: false, msg: (e && e.message) || 'could not import'}; }
        if (!alive()) return;
        if (!r || !r.ok) { WB.toast((r && r.msg) || 'could not import'); return; }
        closeInbox();
        // splice it into the picker rather than remounting: a remount would
        // re-parse the book that is already open
        let grp = [].slice.call(sel.querySelectorAll('optgroup'))
          .find(g => g.label === r.dir);
        if (!grp) { grp = WB.el('optgroup', {label: r.dir}); sel.append(grp); }
        if (!grp.querySelector(`option[value="${CSS.escape(r.rel)}"]`))
          grp.append(WB.el('option', {value: r.rel}, r.name));
        WB.toast(r.name + ' → ' + r.dir);
        openDoc(r.rel, 1, true);
      }

      let inboxBusy = false;     // a second click while the list is still out must not add a second popover
      async function showInbox() {
        if (inbox) { closeInbox(); return; }
        if (inboxBusy) return;
        inboxBusy = true;
        let d;
        try { d = await WB.get('/api/reader/inbox'); }
        catch (e) { WB.toast('could not load inbox: ' + ((e && e.message) || 'network error')); return; }
        finally { inboxBusy = false; }
        if (!alive() || !d || d.error) return;
        const el = WB.el;
        const dest = el('select', {class: 'f mono', style: {width: '100%',
          padding: '4px 6px', fontSize: '11px', marginBottom: '6px'}});
        (d.dests || []).forEach(x => dest.append(el('option', {value: x.id}, x.name)));
        /* Reading inside a project means the paper belongs to that project:
           its own literature folder is the default, not wherever the last
           import went ("it should add that pdf to the lit base of the
           project", 2026-09-02). The remembered choice only wins on the
           workspace, where there is no project to speak for it. */
        const mine = (ctx && ctx.project) || WB.project;
        const owned = (d.dests || []).some(x => x.id === mine);
        if (owned) dest.value = mine;
        else {
          try {
            const saved = localStorage.getItem(DESTKEY);
            if (saved && [].some.call(dest.options, o => o.value === saved)) dest.value = saved;
          } catch (_) {}
        }
        const file = el('input', {type: 'file', accept: 'application/pdf,.pdf',
          style: {fontSize: '11px'},
          onchange: async e => {
            const f = e.target.files && e.target.files[0];
            if (!f) return;
            let buf;
            try { buf = await f.arrayBuffer(); } catch (_) { WB.toast('could not read file'); return; }
            if (!alive()) return;
            let bin = '';
            const b = new Uint8Array(buf);
            for (let i = 0; i < b.length; i += 8192)
              bin += String.fromCharCode.apply(null, b.subarray(i, i + 8192));
            importPdf({name: f.name, data: btoa(bin)}, f.name);
          }});
        const list = el('div', {class: 'wbrd-inboxlist'});
        (d.files || []).forEach(f => list.append(el('button', {class: 'wbrd-inboxrow',
          title: f.src, onclick: () => importPdf({src: f.src}, f.name)},
          el('span', {class: 'nm'}, f.name),
          el('span', {class: 'faint mono'},
             f.where + ' · ' + WB.fmt.bytes(f.size)))));
        if (!(d.files || []).length)
          list.append(el('div', {class: 'faint', style: {fontSize: '11px', padding: '6px'}},
            'nothing recent in ' + ((d.roots || []).join(', ') || 'Downloads')));
        inbox = el('div', {class: 'card wbrd-inbox'},
          el('div', {class: 'wbmhead'}, 'copy into'), dest,
          el('div', {class: 'wbmhead'}, 'recent on this machine'), list,
          el('div', {class: 'wbmhead', style: {marginTop: '6px'}}, 'or from this device'),
          file);
        root.append(inbox);
        const away = inboxAway = e => { if (!inbox.contains(e.target) && e.target !== addBtn) closeInbox(); };
        inboxAwayT = setTimeout(() => { inboxAwayT = null; if (alive() && inboxAway === away) document.addEventListener('pointerdown', away); }, 0);
      }
      addBtn.onclick = showInbox;

      const prev = WB.el('button', {class: 'mini', title: 'Previous page (←)'}, '◀');
      const next = WB.el('button', {class: 'mini', title: 'Next page (→)'}, '▶');
      const pin = WB.el('input', {type: 'text', class: 'mono', value: '1',
        title: 'Go to page', style: {width: '52px', textAlign: 'center', padding: '4px 5px'}});
      const of = WB.el('span', {class: 'faint mono', style: {fontSize: '11px'}}, '/ —');
      const zOut = WB.el('button', {class: 'mini', title: 'Zoom out (ctrl −)'}, '−');
      const zIn = WB.el('button', {class: 'mini', title: 'Zoom in (ctrl +)'}, '+');
      const zPct = WB.el('span', {class: 'wbrd-zoom', title: 'Current zoom'}, '—');
      const fitSel = WB.el('select', {class: 'f mono', title: 'Zoom preset',
        style: {width: 'auto', padding: '4px 6px', fontSize: '11px'}},
        WB.el('option', {value: 'page-width'}, 'Fit width'),
        WB.el('option', {value: 'page-fit'}, 'Fit page'),
        WB.el('option', {value: 'page-actual'}, 'Actual size'),
        WB.el('option', {value: 'auto'}, 'Automatic'));
      const rot = WB.el('button', {class: 'mini', title: 'Rotate clockwise (r)'}, '⟳');
      const darkBtn = WB.el('button', {class: 'mini', 'aria-pressed': 'true',
        'data-paper': 'light',
        title: 'Light paper — turn it off to dim the page itself'},
        'Light');
      const findBtn = WB.el('button', {class: 'mini', title: 'Find in document (ctrl F)'}, '⌕ Find');
      // Red until pressed: marks the open paper read (✓ in the picker).
      // Pressing it again undoes the mark. Stays on the bar on narrow screens.
      const doneBtn = WB.el('button', {class: 'mini', hidden: true}, 'Done');
      function paintDone() {
        const p = S.doc && S.pdfs.find(x => x.rel === S.doc.rel);
        doneBtn.hidden = !p;
        if (S.phoneDone) S.phoneDone(p);
        if (!p) return;
        doneBtn.textContent = p.read ? '✓ Read' : 'Done';
        doneBtn.title = p.read ? `Marked read ${p.read} — click to undo` : 'Mark this paper read';
        Object.assign(doneBtn.style, p.read
          ? {background: '', color: '', borderColor: ''}
          : {background: '#c0392b', color: '#fff', borderColor: '#c0392b'});
      }
      /* Narrow screens only (see the container query in STYLE above): page
         number, prev/next and zoom stay on the bar, everything else folds
         behind this toggle. `more()` groups two controls in one wrapper so
         they collapse and reappear together; it is a no-op above the
         breakpoint. */
      const moreBtn = WB.el('button', {class: 'mini wbrd-moreBtn',
        title: 'More reader tools', 'aria-expanded': 'false'}, '⋯');
      const more = (...kids) => WB.el('span', {class: 'wbrd-more'}, ...kids);
      bar1.append(more(sideBtn, prevDoc, sel, pickBtn, nextDoc, addBtn), WB.el('div', {class: 'wbrd-sep'}),
        prev, pin, of, next, WB.el('div', {class: 'wbrd-sep'}),
        zOut, zPct, zIn, moreBtn,
        more(fitSel, rot, darkBtn), WB.el('div', {class: 'wbrd-sep'}),
        more(findBtn), doneBtn);
      moreBtn.onclick = () => {
        const open = bar1.classList.toggle('wbrd-open');
        moreBtn.setAttribute('aria-expanded', String(open));
        moreBtn.setAttribute('aria-pressed', String(open));
      };

      /* The agent strip is gone. An agent pane that FOLLOWS this reader (the
         cell bar's follow pick) uses the reading bridge automatically. */
      bar1.append(WB.el('span', {class: 'grow'}));
      if (!S.phone && vids) bar1.append(WB.el('button', {class: 'mini', 'data-view': 'videos',
        title: 'YouTube gists you have made', onclick: () => viewTab('videos')}, 'Videos'));

      /* ── body ─────────────────────────────────────────────────────── */
      const thumbTab = WB.el('button', {class: 'mini', 'aria-pressed': 'true'}, 'Pages');
      const outTab = WB.el('button', {class: 'mini', 'aria-pressed': 'false'}, 'Outline');
      const sideScroll = WB.el('div', {class: 'wbrd-sscroll'});
      const side = WB.el('aside', {class: 'wbrd-side'},
        WB.el('div', {class: 'wbrd-tabs'}, thumbTab, outTab), sideScroll);

      const findIn = WB.el('input', {type: 'text', placeholder: 'Find in document…'});
      const findCase = WB.el('button', {class: 'mini', 'aria-pressed': 'false',
        title: 'Match case'}, 'Aa');
      const findPrevB = WB.el('button', {class: 'mini', title: 'Previous match (shift ⏎)'}, '↑');
      const findNextB = WB.el('button', {class: 'mini', title: 'Next match (⏎)'}, '↓');
      const findCount = WB.el('span', {class: 'wbrd-count'}, '');
      const findClose = WB.el('button', {class: 'mini', title: 'Close (esc)'}, '✕');
      const findBar = WB.el('div', {class: 'wbrd-find', hidden: true},
        findIn, findCase, findPrevB, findNextB, findCount, findClose);

      const badge = WB.el('div', {class: 'chip wbrd-badge'}, 'loading…');
      const viewerDiv = WB.el('div', {class: 'pdfViewer'});
      const container = WB.el('div', {class: 'wbpdf wbrd-view', tabindex: '0'}, viewerDiv);
      const main = WB.el('div', {class: 'wbrd-main'}, findBar, badge, container);
      const body = WB.el('div', {class: 'wbrd-body'}, side, main);
      const wrap = WB.el('div', {class: 'wbrd' + (S.phone ? ' wbrd-phone' : '')}, bar1, body);
      root.append(wrap);

      /* ── pdf.js wiring ────────────────────────────────────────────── */
      let lib, view;
      try {
        ({lib, view} = await pdfjs());
      } catch (e) {
        console.error(e);
        badge.remove();
        main.append(WB.el('div', {class: 'pad'}, WB.el('div', {class: 'warn'},
          'PDF.js failed to load from ' + VEND + ' — ' + e.message)));
        return;
      }
      if (!alive()) return;

      const eventBus = new view.EventBus();
      const linkService = new view.PDFLinkService({
        eventBus, externalLinkTarget: view.LinkTarget.BLANK,
        externalLinkRel: 'noopener noreferrer nofollow'});
      const findController = new view.PDFFindController({linkService, eventBus});
      const pdfViewer = new view.PDFViewer({
        container, viewer: viewerDiv, eventBus, linkService, findController,
        textLayerMode: 1,                    // real, selectable text
        // pdf.js draws the selection on its DrawLayer: one smooth band per
        // line. Native ::selection paints each text span separately, which
        // left notches at every space (2026-09-02). This was off because
        // selection looked broken — that was the text layer's tabindex, see
        // below, not this.
        enableSelectionRendering: true,
        annotationMode: 2,                   // links and widgets, so the TOC works
        // annotations draw their own icons; without this pdf.js resolves them
        // against the site root and every PDF carrying a note annotation logs
        // a 404 for annotation-note.svg.
        imageResourcesPath: VEND + 'web/images/',
        // on the phone fit-width means the screen's width: no 40 px of side padding
        removePageBorders: !!S.phone,
      });
      linkService.setViewer(pdfViewer);
      S.viewer = pdfViewer; S.link = linkService; S.eventBus = eventBus;

      function paintNav() {
        if (document.activeElement !== pin) pin.value = String(S.page);
        of.textContent = '/ ' + (S.total || '—');
        prev.disabled = S.page <= 1;
        next.disabled = S.page >= S.total;
        [...sideScroll.querySelectorAll('.wbrd-thumb')].forEach(t =>
          t.setAttribute('aria-current', String(+t.dataset.page === S.page)));
        if (S.phoneNav) S.phoneNav();
      }

      /* ── publishing ───────────────────────────────────────────────
         Only a real gesture inside the viewer arms publishing, and even then
         a page equal to what the bridge already holds is not rewritten. That
         is what makes a mount byte-neutral on reading-state.json. */
      let syncSeq = 0;
      async function sync(page, publish) {
        if (!alive() || !S.doc) return;
        const seq = ++syncSeq;
        let r;
        try { r = await WB.post('/api/reader/sync', {path: S.doc.rel, page, publish: !!publish}); }
        catch (_) { return; }
        if (!alive() || seq !== syncSeq || !r || !r.ok) return;
        S.total = r.total || S.total;
        if (r.published) S.lastPub = r.page;
        else if (r.bridge) S.bridge = r.bridge;
        paintNav();
      }

      /* Debounced on scroll settle, so a fling publishes only where it lands.
         Every scroll event restarts the clock; 400 ms of stillness ends it. */
      function settle() {
        clearTimeout(S.syncT);
        S.syncT = setTimeout(() => {
          if (!alive() || !S.pdf) return;
          const n = pdfViewer.currentPageNumber || S.page;
          S.page = n; paintNav();
          sync(n, S.armed && n !== S.lastPub);
          persist();
        }, 400);
      }

      function persist() {
        clearTimeout(S.persistT);
        S.persistT = setTimeout(() => {
          if (!alive() || !S.doc || !S.pdf) return;
          const loc = pdfViewer._location || {};
          // the phone always opens at fit width; it keeps the desktop's zoom for the desktop
          saveView(S.doc.rel, {scale: S.phone ? (views()[S.doc.rel] || {}).scale
                                              : pdfViewer.currentScaleValue,
            rotation: pdfViewer.pagesRotation || 0,
            page: pdfViewer.currentPageNumber || 1,
            left: loc.left, top: loc.top});
        }, 500);
      }

      const arm = () => { S.armed = true; };

      /* ── sidebar: thumbnails ──────────────────────────────────────
         709 placeholders are cheap; 709 canvases are not, so a page renders
         only when its cell scrolls into the sidebar and only one at a time —
         the main viewer must never queue behind the sidebar. */
      let thumbIO = null, thumbQ = [], thumbBusy = false;
      S.observers.push({disconnect: () => thumbIO && thumbIO.disconnect()});
      async function drainThumbs() {
        if (thumbBusy) return;
        /* try/finally, not a plain assignment at the end: every early return
           in here used to strand thumbBusy at true, and one switch of the
           document mid-render then killed thumbnails for the rest of the
           pane's life. */
        thumbBusy = true;
        try {
          while (thumbQ.length && alive()) {
            const cell = thumbQ.shift();
            if (!cell.isConnected || cell.dataset.done) continue;
            const pdf = S.pdf;
            if (!pdf) return;
            cell.dataset.done = '1';
            try {
              // the ungated getPage: a retired document must fail here, not
              // hang, and this loop knows what to do with a failure.
              const page = await (pdf.wbRawPage || pdf.getPage.bind(pdf))(+cell.dataset.page);
              if (!alive() || S.pdf !== pdf) return;
              const rotation = (pdfViewer.pagesRotation || 0);
              const base = page.getViewport({scale: 1, rotation});
              const w = cell.firstChild.clientWidth || 150;
              const vp = page.getViewport({scale: w / base.width, rotation});
              const dpr = Math.min(2, window.devicePixelRatio || 1);
              const c = WB.el('canvas');
              c.width = Math.max(1, Math.round(vp.width * dpr));
              c.height = Math.max(1, Math.round(vp.height * dpr));
              await page.render({canvasContext: c.getContext('2d'), viewport: vp,
                transform: dpr === 1 ? null : [dpr, 0, 0, dpr, 0, 0]}).promise;
              // a page of the OLD book must never land in the new book's strip
              if (!alive() || !cell.isConnected || S.pdf !== pdf) return;
              WB.clear(cell.firstChild).append(c);
            } catch (e) {
              cell.dataset.done = '';                  // let it retry on rescroll
              if (e && e.name === 'RenderingCancelledException') continue;
            }
          }
        } finally { thumbBusy = false; }
      }

      function buildThumbs(ratio) {
        WB.clear(sideScroll);
        if (thumbIO) thumbIO.disconnect();
        thumbQ.length = 0;             // cells of the document we just left
        const w = 150;
        thumbIO = new IntersectionObserver(es => {
          es.forEach(e => { if (e.isIntersecting) thumbQ.push(e.target); });
          if (thumbQ.length) drainThumbs();
        }, {root: sideScroll, rootMargin: '400px 0px'});
        for (let n = 1; n <= S.total; n++) {
          const box = WB.el('div', {class: 'box',
            style: {width: w + 'px', height: Math.round(w * ratio) + 'px'}}, '…');
          const cell = WB.el('button', {class: 'wbrd-thumb', 'data-page': n,
            title: 'Page ' + n, onclick: () => { arm(); goPage(n); }}, box, String(n));
          sideScroll.append(cell);
          thumbIO.observe(cell);
        }
        paintNav();
      }

      function scrollThumbIntoView() {
        const t = sideScroll.querySelector(`.wbrd-thumb[data-page="${S.page}"]`);
        if (!t || S.tab !== 'thumbs') return;
        const r = t.getBoundingClientRect(), p = sideScroll.getBoundingClientRect();
        if (r.top < p.top || r.bottom > p.bottom)
          sideScroll.scrollTop += (r.top - p.top - p.height / 3) / (sideScroll.currentCSSZoom || 1);
      }

      /* ── sidebar: outline ─────────────────────────────────────────── */
      let outline = null;
      function buildOutline() {
        WB.clear(sideScroll);
        if (!outline || !outline.length) {
          sideScroll.append(WB.el('div', {class: 'faint', style: {fontSize: '11px',
            padding: '8px 4px'}}, 'This PDF has no embedded outline.'));
          return;
        }
        const list = items => {
          const ul = WB.el('ul', {class: 'wbrd-out'});
          items.forEach(it => {
            const kids = it.items && it.items.length ? list(it.items) : null;
            if (kids) kids.hidden = true;
            const tw = kids
              ? WB.el('button', {class: 'tw', title: 'Expand', onclick: e => {
                  kids.hidden = !kids.hidden;
                  e.currentTarget.textContent = kids.hidden ? '▸' : '▾';
                }}, '▸')
              : WB.el('span', {class: 'tw'}, '');
            const a = WB.el('a', {title: it.title || '', onclick: () => {
              arm();
              if (it.url) { if (/^https?:\/\//i.test(it.url)) window.open(it.url, '_blank', 'noopener'); return; }
              try { linkService.goToDestination(it.dest); } catch (_) { WB.toast('bad destination'); }
            }}, it.title || '(untitled)');
            if (it.bold) a.style.fontWeight = '650';
            if (it.italic) a.style.fontStyle = 'italic';
            ul.append(WB.el('li', {}, WB.el('div', {class: 'r'}, tw, a), kids));
          });
          return ul;
        };
        sideScroll.append(list(outline));
      }

      function paintSide() {
        thumbTab.setAttribute('aria-pressed', String(S.tab === 'thumbs'));
        outTab.setAttribute('aria-pressed', String(S.tab === 'outline'));
        if (!S.pdf) return;
        if (S.tab === 'thumbs') { buildThumbs(S.ratio || 1.3); scrollThumbIntoView(); }
        else { buildOutline(); sideScroll.scrollTop = 0; }
      }
      thumbTab.onclick = () => { S.tab = 'thumbs'; paintSide(); };
      outTab.onclick = () => { S.tab = 'outline'; paintSide(); };
      /* The page strip is a fixed 202px. In a 420px pop-out that is half the
         window, and the page ends up narrower than its own thumbnails — it
         renders, it just is not a reader any more. So below a width where both
         fit, the strip folds away by itself. An explicit toggle wins from then
         on: ask for the strip in a narrow window and you keep it. */
      /* 2026-09-01: off by default, and the choice is remembered across
         mounts and reloads (browser-local, like zoom) — "if i turn off the
         page strip it persists for next reader openings until i turn it
         back on". */
      const SIDEKEY = 'wb-reader-side';
      try { S.sideUser = localStorage.getItem(SIDEKEY) === 'on'; } catch (_) { S.sideUser = false; }
      function applySide() {
        const on = !!S.sideUser;
        sideBtn.setAttribute('aria-pressed', String(on));
        sideBtn.title = (on ? 'Hide' : 'Show') + ' the page strip';
        side.style.display = on ? 'flex' : 'none';
        if (on) scrollThumbIntoView();
      }
      sideBtn.onclick = () => {
        S.sideUser = sideBtn.getAttribute('aria-pressed') !== 'true';
        try { localStorage.setItem(SIDEKEY, S.sideUser ? 'on' : 'off'); } catch (_) {}
        applySide();
      };
      applySide();

      /* ── dark paper ───────────────────────────────────────────────────
         Deliberately NOT wired to the workbench theme: reading a scanned
         book at night and running the console in light are different
         choices, and the user asked for them to stay separate. Its own key,
         browser-local like zoom and the page strip. */
      const PAPERKEY = 'wb-reader-paperdark';
      try { S.paperDark = localStorage.getItem(PAPERKEY) === 'on'; } catch (_) { S.paperDark = false; }
      /* The switch is LIGHT, held down while the paper is white — the state
         you are in, not the state you would move to. */
      function applyPaper() {
        const dark = !!S.paperDark;
        darkBtn.setAttribute('aria-pressed', String(!dark));
        darkBtn.setAttribute('data-paper', dark ? 'dark' : 'light');
        darkBtn.title = dark
          ? 'Light paper is off — the page is dimmed. Click for white paper.'
          : 'Light paper — turn it off to dim the page itself';
        container.classList.toggle('wbrd-paperdark', dark);
        side.classList.toggle('wbrd-paperdark', dark);
      }
      darkBtn.onclick = () => {
        S.paperDark = !S.paperDark;
        try { localStorage.setItem(PAPERKEY, S.paperDark ? 'on' : 'off'); } catch (_) {}
        applyPaper();
      };
      applyPaper();

      /* ── zoom ─────────────────────────────────────────────────────── */
      const clamp = v => Math.max(0.1, Math.min(10, v));
      function setScale(v) { try { pdfViewer.currentScaleValue = v; } catch (_) {} persist(); }
      function bumpZoom(k) { setScale(String(clamp(pdfViewer.currentScale * k))); }

      /* ctrl+wheel zooms at the cursor: measure the viewer's box before and
         after, then move the scroll by the same fraction the box grew, so the
         point under the pointer stays under the pointer. */
      container.addEventListener('wheel', e => {
        arm();
        if (!e.ctrlKey && !e.metaKey) return;
        e.preventDefault();
        const before = viewerDiv.getBoundingClientRect();
        if (!before.width || !before.height) return;
        const fx = (e.clientX - before.left) / before.width;
        const fy = (e.clientY - before.top) / before.height;
        setScale(String(clamp(pdfViewer.currentScale * Math.exp(-e.deltaY * 0.0018))));
        const after = viewerDiv.getBoundingClientRect();
        // Where that point landed against the pointer, whatever pdf.js did to the scroll inside setScale (it keeps the
        // top-left in place, so adding the growth overshot once scrolled). Boxes are on-screen px, scroll offsets are local
        // to #shell's zoom (bughunt Q1-52).
        const wz = container.currentCSSZoom || 1;
        container.scrollLeft += (after.left + fx * after.width - e.clientX) / wz;
        container.scrollTop += (after.top + fy * after.height - e.clientY) / wz;
      }, {passive: false});
      container.addEventListener('pointerdown', arm, {passive: true});
      container.addEventListener('scroll', settle, {passive: true});

      zIn.onclick = () => { arm(); bumpZoom(1.1); };
      zOut.onclick = () => { arm(); bumpZoom(1 / 1.1); };
      fitSel.onchange = () => { arm(); setScale(fitSel.value); };
      rot.onclick = () => {
        arm();
        pdfViewer.pagesRotation = ((pdfViewer.pagesRotation || 0) + 90) % 360;
        persist();
        if (S.tab === 'thumbs') paintSide();          // thumbs must rotate too
      };

      /* Presets have to be re-applied when the pane resizes — PDFViewer's own
         observer only tracks the container height for its CSS var. */
      const ro = new ResizeObserver(() => {
        applySide();
        const v = pdfViewer.currentScaleValue;
        if (typeof v === 'string' && !/^\d/.test(v)) setScale(v);
      });
      ro.observe(main);
      S.observers.push(ro);

      /* ── navigation ───────────────────────────────────────────────── */
      function goPage(n) {
        n = Math.max(1, Math.min(S.total || 1, n | 0 || 1));
        pdfViewer.currentPageNumber = n;
      }
      prev.onclick = () => { arm(); goPage((pdfViewer.currentPageNumber || 1) - 1); };
      next.onclick = () => { arm(); goPage((pdfViewer.currentPageNumber || 1) + 1); };
      pin.onchange = () => {
        const v = parseInt(pin.value, 10);
        if (isNaN(v)) { paintNav(); return; }
        arm(); goPage(v);
      };
      pin.onkeydown = e => { if (e.key === 'Enter') pin.onchange(); e.stopPropagation(); };
      doneBtn.onclick = async () => {
        const p = S.doc && S.pdfs.find(x => x.rel === S.doc.rel);
        if (!p || S.doneBusy) return;
        S.doneBusy = true;
        let r;
        try { r = await WB.post('/api/reader/read', {path: p.rel, done: !p.read}); }
        catch (e) { r = {ok: false, error: (e && e.message) || 'network error'}; }
        finally { S.doneBusy = false; }
        if (!alive()) return;
        if (!r || !r.ok) { WB.toast('could not save: ' + ((r && (r.msg || r.error)) || 'no response')); return; }
        p.read = r.read;
        const opt = sel.querySelector(`option[value="${CSS.escape(p.rel)}"]`);
        if (opt) opt.textContent = optLabel(p);
        paintDone();
      };

      /* ── find ─────────────────────────────────────────────────────── */
      function dispatchFind(type, findPrevious) {
        const q = findIn.value;
        if (!q) { findCount.textContent = ''; eventBus.dispatch('findbarclose', {source: null}); return; }
        eventBus.dispatch('find', {source: null, type, query: q,
          caseSensitive: findCase.getAttribute('aria-pressed') === 'true',
          entireWord: false, highlightAll: true, findPrevious: !!findPrevious,
          matchDiacritics: false});
      }
      function openFind() {
        findBar.hidden = false;
        findIn.focus(); findIn.select();
      }
      function closeFind() {
        findBar.hidden = true;
        findCount.textContent = '';
        eventBus.dispatch('findbarclose', {source: null});
        container.focus();
      }
      findBtn.onclick = () => findBar.hidden ? openFind() : closeFind();
      findClose.onclick = closeFind;
      findCase.onclick = () => {
        findCase.setAttribute('aria-pressed',
          String(findCase.getAttribute('aria-pressed') !== 'true'));
        dispatchFind('');
      };
      findIn.oninput = () => {
        clearTimeout(S.findT);
        S.findT = setTimeout(() => dispatchFind(''), 180);
      };
      findIn.onkeydown = e => {
        e.stopPropagation();
        if (e.key === 'Enter') { e.preventDefault(); arm(); dispatchFind('again', e.shiftKey); }
        else if (e.key === 'Escape') { e.preventDefault(); closeFind(); }
      };
      findNextB.onclick = () => { arm(); dispatchFind('again', false); };
      findPrevB.onclick = () => { arm(); dispatchFind('again', true); };

      function paintFind(e) {
        const m = (e && e.matchesCount) || {};
        const q = findIn.value;
        if (!q) { findCount.textContent = ''; return; }
        if (e && e.state === view.FindState.NOT_FOUND) { findCount.textContent = 'no matches'; return; }
        findCount.textContent = m.total ? `${m.current} of ${m.total}` : 'searching…';
      }
      eventBus.on('updatefindmatchescount', paintFind);
      eventBus.on('updatefindcontrolstate', paintFind);

      /* ── keyboard ─────────────────────────────────────────────────────
         Bound to this pane's own root, never to document. A document listener
         fires in EVERY mounted reader, so in a `?split=reader,reader` one
         ArrowRight paged both cells and both published — last write wins, and
         the bridge ended up on a document the user was not reading. On the
         root, a key reaches exactly the reader that contains the focused
         element. The root wraps the toolbar as well as the viewer, so keys
         still work straight after a toolbar click, and the mount focuses the
         viewer so they work immediately. */
      S.key = e => {
        const t = e.target;
        if (t && /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)) return;
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f') {
          e.preventDefault(); openFind(); return;
        }
        if (e.ctrlKey || e.metaKey) {
          if (e.key === '=' || e.key === '+') { e.preventDefault(); arm(); bumpZoom(1.1); }
          else if (e.key === '-') { e.preventDefault(); arm(); bumpZoom(1 / 1.1); }
          else if (e.key === '0') { e.preventDefault(); arm(); fitSel.value = 'page-width'; setScale('page-width'); }
          return;
        }
        if (e.altKey) return;
        if (e.key === 'Escape' && !findBar.hidden) { e.preventDefault(); closeFind(); }
        else if (e.key === 'ArrowRight') { e.preventDefault(); arm(); goPage((pdfViewer.currentPageNumber || 1) + 1); }
        else if (e.key === 'ArrowLeft') { e.preventDefault(); arm(); goPage((pdfViewer.currentPageNumber || 1) - 1); }
        else if (e.key === 'Home') { e.preventDefault(); arm(); goPage(1); }
        else if (e.key === 'End') { e.preventDefault(); arm(); goPage(S.total); }
        else if (e.key === 'r') { arm(); rot.onclick(); }
        else if (e.key === '[') { e.preventDefault(); stepDoc(-1); }
        else if (e.key === ']') { e.preventDefault(); stepDoc(1); }
        // PageUp/PageDown/space/up/down stay native — the container is focusable
      };
      S.keyRoot = root;
      root.addEventListener('keydown', S.key);

      /* Keys are scoped to this pane, so the focus has to stay somewhere in it.
         pdf.js's page structure carries tabindex for accessibility and is
         RECYCLED — text layers are rebuilt as you scroll and thrown away on
         rotation. When the element holding the focus is removed the browser
         drops focus on <body> silently, with no blur or focusout event to
         react to, and a pane-scoped keyboard simply goes deaf. So focus is
         moved off those nodes as it arrives, onto the scroll container, which
         outlives every page. Only pdf.js's own page furniture is redirected:
         links, form widgets and this pane's own controls keep the focus the
         user gave them, and selecting text still works because a selection
         does not depend on which element is focused. */
      const PDFJS_FURNITURE = /^(textLayer|canvasWrapper|page|annotationLayer)$/;
      S.focusIn = e => {
        const t = e.target;
        if (t === container || !container.contains(t)) return;
        if ([...t.classList].some(c => PDFJS_FURNITURE.test(c)))
          container.focus({preventScroll: true});
      };
      root.addEventListener('focusin', S.focusIn);

      /* ── selectable text ──────────────────────────────────────────────
         pdf.js puts tabindex="0" on every text layer. A focusable, non-editable
         div swallows the drag: Chromium focuses it on mousedown and never
         starts a selection, so the caret is never placed and getSelection()
         stays empty — measured, then confirmed by removing the attribute and
         watching selection start working (2026-09-02). Copying text out of a
         book is worth more than a tab stop the pane throws away anyway: the
         focusin handler above already redirects focus off this exact node onto
         the scroll container, which is itself focusable and keyboard-scrollable.
         Layers are rebuilt as you scroll, so every new one is stripped too. */
      const unfocus = root => (root || container)
        .querySelectorAll('.textLayer[tabindex]')
        .forEach(t => t.removeAttribute('tabindex'));
      eventBus.on('textlayerrendered', () => unfocus());
      S.tabMO = new MutationObserver(() => unfocus());
      S.tabMO.observe(viewerDiv, {childList: true, subtree: true});
      (S.observers ||= []).push(S.tabMO);       // disconnected on unmount
      unfocus();

      /* ── viewer events ────────────────────────────────────────────── */
      eventBus.on('pagechanging', e => {
        if (!alive()) return;
        S.page = e.pageNumber; paintNav(); scrollThumbIntoView(); settle();
        if (S.surfaceMaybe) S.surfaceMaybe();
      });
      eventBus.on('scalechanging', e => {
        if (!alive()) return;
        zPct.textContent = Math.round((e.scale || 0) * 100) + '%';
        const p = e.presetValue;
        if (p === 'page-width') S.fitScale = e.scale;     // the phone's double-tap toggles to it
        if (p && [...fitSel.options].some(o => o.value === p)) fitSel.value = p;
      });
      eventBus.on('rotationchanging', () => { persist(); });

      /* ── the phone (PHONE.md §3.1) ────────────────────────────────────
         Same viewer, same bridge, same open/persist path as the desktop; only
         the chrome differs. A list of papers (Continue, Recent, Library) sits
         over the viewer until a paper is open; reading is the page edge to
         edge with a top bar, a scrubber, and Ask / Done. Zoom is pdf.js's own
         scale: WB.pinch scales the pages in CSS while the fingers move, and
         one real re-render follows at the new scale on release. */
      if (S.phone) phoneUI();
      function phoneUI() {
        const el = WB.el;
        const back = el('button', {class: 'rdp-back', title: 'Papers', 'aria-label': 'Papers'}, '‹');
        const name = el('div', {class: 'rdp-name'});
        const top = el('div', {class: 'rdp-top'}, back, name);
        const scrub = el('input', {type: 'range', class: 'rdp-scrub', min: '1', max: '1', value: '1',
          step: '1', 'aria-label': 'Page'});
        const pos = el('span', {class: 'rdp-pos'}, '');
        const bottom = el('div', {class: 'rdp-bottom'}, scrub, pos);
        const askBtn = el('button', {class: 'rdp-ask', title: 'Send this page to the chat'}, 'Ask');
        const doneP = el('button', {class: 'rdp-done', 'aria-pressed': 'false'}, 'Done');
        const fab = el('div', {class: 'rdp-fab'}, askBtn, doneP);
        const list = el('div', {class: 'rdp-list', hidden: true});
        wrap.append(top, bottom, fab, list);

        const quiet = ms => { S.quietUntil = Date.now() + (ms || 700); };
        const bars = on => wrap.classList.toggle('rdp-away', !on);
        S.phoneNav = () => {
          const total = S.total || 1;
          if (scrub.max !== String(total)) scrub.max = String(total);
          if (!S.scrubbing) scrub.value = String(S.page);
          pos.textContent = `p. ${S.scrubbing ? scrub.value : S.page} / ${S.total || '—'}`;
          name.textContent = S.doc ? (S.doc.title || S.doc.name || '') : '';
        };
        S.phoneDone = p => {
          doneP.hidden = !p;
          if (!p) return;
          doneP.setAttribute('aria-pressed', String(!!p.read));
          doneP.textContent = p.read ? '✓ Read' : 'Done';
          doneP.title = p.read ? `Marked read ${p.read}: tap to undo` : 'Mark this paper read';
        };
        doneP.onclick = () => doneBtn.onclick();

        scrub.addEventListener('input', () => { S.scrubbing = true; bars(true); S.phoneNav(); });
        scrub.addEventListener('change', () => {
          S.scrubbing = false;
          quiet(1200); arm(); goPage(+scrub.value); S.phoneNav();
        });

        // bars: away on a scroll down, back on a scroll up or a tap
        let lastTop = 0;
        container.addEventListener('scroll', () => {
          const t = container.scrollTop, d = t - lastTop;
          if (Math.abs(d) < 12) return;
          lastTop = t;
          // only the reader's own scrolling moves the bars: not an open, a jump or a zoom
          if (!S.armed || Date.now() < (S.quietUntil || 0)) return;
          bars(d < 0 || t < 40);
        }, {passive: true});

        /* Zoom about a point: the content under (x, y) in the viewer stays
           under it. pdf.js re-renders at the new scale; the scroll offset is
           then moved by the same factor. */
        const PADTOP = 52;
        function zoomTo(v, x, y) {
          const s0 = pdfViewer.currentScale;
          const cx = container.scrollLeft + x, cy = container.scrollTop + y - PADTOP;
          quiet();
          setScale(typeof v === 'number' ? String(Math.max(0.25, Math.min(10, v))) : v);
          const k = pdfViewer.currentScale / (s0 || 1);
          container.scrollLeft = cx * k - x;
          container.scrollTop = cy * k + PADTOP - y;
        }
        const fit = () => S.fitScale || pdfViewer.currentScale;
        pinchKit().then(pinch => {
          if (!alive()) return;
          S.pz = pinch(container, {scroll: true, target: viewerDiv, min: .4, max: 6,
            onPinchEnd: (k, x, y) => { arm(); zoomTo(pdfViewer.currentScale * k, x, y); },
            onDouble: (x, y) => {
              arm();
              if (pdfViewer.currentScale > fit() * 1.3) zoomTo('page-width', x, y);
              else zoomTo(fit() * 2, x, y);
            },
            onTap: () => bars(wrap.classList.contains('rdp-away'))});
        }).catch(e => console.error('reader: no pinch zoom', e));

        /* Ask: connect this reader to the chat the phone last showed, publish
           the page through the Reading Bridge, and leave the page reference in
           that chat's composer for the question. "Last showed" is the phone
           shell's current chat when it says (WBphone, the phone-deck unit),
           else this cell's chat if it is live, else this project's live chat
           touched most recently (the one on screen keeps polling). The cell is
           bound to it so Chat opens it. No live chat: the button says so. */
        function chatKey(agents) {
          const live = k => k && agents.some(a => a.key === k);
          try {
            const c = window.WBphone && WBphone.current && WBphone.current();
            const k = c && (typeof c === 'string' ? c : c.key);
            if (live(k)) return k;
          } catch (_) {}
          const cell = (WB.cell && WB.cell.key) ||
            ((WB.cell && typeof WB.cell.index === 'number') ? WB.cell.index : 0);
          const kk = WB.agentKey(WB.project, cell);
          let k = null;
          try { k = localStorage.getItem(kk); } catch (_) {}
          if (live(k)) return k;
          const last = agents.filter(a => (a.project || 'workspace') === proj)
            .sort((a, b) => (b.touched || 0) - (a.touched || 0))[0];
          if (last) { try { localStorage.setItem(kk, last.key); } catch (_) {} }
          return last ? last.key : null;
        }
        const askSay = t => {
          askBtn.textContent = t; clearTimeout(S.askT);
          S.askT = setTimeout(() => { if (alive()) askBtn.textContent = 'Ask'; }, 2500);
        };
        askBtn.onclick = async () => {
          if (!S.doc) return;
          let live;
          try { live = await WB.get('/api/ops/agents'); } catch (_) { if (alive()) askSay('Not sent'); return; }
          if (!alive()) return;
          const key = chatKey((live && live.agents) || []);
          if (!key) {
            askSay('No chat yet');
            WB.toast('No chat to ask: open one in Chat first');
            return;
          }
          let b;
          try { b = await WB.post('/api/agent/bridge', {token: live.token, target: key, on: true}); }
          catch (_) { if (alive()) askSay('Not sent'); return; }
          if (!alive()) return;
          if (!b || b.error) { askSay('Not sent'); return; }
          const page = S.page, doc = S.doc.name;
          arm(); await sync(page, true);
          if (!alive()) return;
          const dk = 'wb-agent-draft:' + key, line = `On p. ${page} of ${doc}: `;
          try {
            const was = localStorage.getItem(dk) || '';
            localStorage.setItem(dk, was.trim() ? was.replace(/\s+$/, '') + '\n' + line : line);
          } catch (_) {}
          // a chat the deck does not list yet (minted just now) is opened by binding the Agent pane to it
          if (!(window.WBphone && WBphone.goTo && WBphone.goTo(key))) WB.goTo('agent');
        };

        // the papers: Continue, Recent, then the whole library
        const pageOf = p => (views()[p.rel] || {}).page || p.last || 1;
        function row(p) {
          const done = !!p.read;
          return el('button', {class: 'rdp-row', title: p.rel, onclick: () => openFromList(p)},
            el('div', {class: 'nm'},
              el('div', {}, p.title || p.name),
              el('div', {}, (p.title && p.title !== p.name ? p.name + ' · ' : '') +
                (p.dir === '.' ? 'workspace' : p.dir))),
            el('span', {class: 'pg' + (done ? ' done' : '')},
              done ? 'done ✓' : (p.last || views()[p.rel]) ? 'p. ' + pageOf(p) : p.total + ' p'));
        }
        function paintList() {
          WB.clear(list);
          const ok = S.pdfs.filter(p => p.total);
          const byRel = new Map(ok.map(p => [p.rel, p]));
          const mine = mem.get().rel, br = (S.bridge || {}).rel;
          const recent = [...recentRels(), mine, br].filter((r, i, a) => r && byRel.has(r) && a.indexOf(r) === i)
            .map(r => byRel.get(r));
          const c = recent[0];
          if (c) {
            const pg = pageOf(c);
            list.append(el('button', {class: 'rdp-continue', onclick: () => openFromList(c)},
              el('div', {class: 'rdp-cap', style: {margin: '0'}}, 'Continue'),
              el('div', {class: 't'}, c.title || c.name),
              el('div', {class: 's'}, (c.title && c.title !== c.name ? c.name + ' · ' : '') +
                `p. ${pg} of ${c.total}`),
              el('div', {class: 'bar'}, el('i', {style: {width: Math.min(100, Math.max(0, Math.round(100 * pg / (c.total || 1)))) + '%'}}))));
          }
          if (recent.length > 1) {
            list.append(el('div', {class: 'rdp-cap'}, 'Recent'));
            recent.slice(1, 8).forEach(p => list.append(row(p)));
          }
          list.append(el('div', {class: 'rdp-cap'}, 'Library · ' + ok.length));
          ok.forEach(p => list.append(row(p)));
          if (!ok.length) list.append(el('div', {class: 'empty'}, 'No readable PDF.'));
        }
        // while the list is up, the reading bars are gone, not merely covered
        S.showList = () => { paintList(); list.hidden = false; list.scrollTop = 0;
                             wrap.classList.add('rdp-listing'); };
        const showRead = () => { list.hidden = true; wrap.classList.remove('rdp-listing'); bars(true); };
        async function openFromList(p) {
          showRead();
          if (S.doc && S.doc.rel === p.rel && S.pdf) return;
          await openDoc(p.rel, pageOf(p), true);
        }
        back.onclick = () => S.showList();
        S.phoneNav(); S.phoneDone(null);
        wrap._reader = {scale: () => pdfViewer.currentScale, fit: () => S.fitScale,
                        page: () => S.page};
      }

      /* ── open a document ──────────────────────────────────────────── */
      async function openDoc(rel, wantPage, publish, surfaceCommand) {
        const ask = S.openAsk = (S.openAsk || 0) + 1;
        let meta;
        try { meta = await WB.get('/api/reader/doc', {path: rel}); }
        catch (e) { meta = {ok: false, msg: (e && e.message) || 'could not open'}; }
        if (!alive() || ask !== S.openAsk) return;      // a newer pick is out: this answer is for a paper he left
        if (surfaceCommand && S.surfaceSeq !== Number(surfaceCommand.seq)) return;
        if (!meta || !meta.ok) {
          if (surfaceCommand) surfaceUnavailable(surfaceCommand, (meta && meta.msg) || 'could not open');
          WB.toast((meta && meta.msg) || 'could not open'); return;
        }

        // tear the previous document down before the next one lands: two 30 MB
        // books alive at once is how this pane would start swapping. retire()
        // is synchronous and does not wait for anything, so the new book starts
        // loading in the same tick and no two workers are ever alive at once.
        if (S.emptyHint) { S.emptyHint.remove(); S.emptyHint = null; }
        if (S.onInit) { eventBus.off('pagesinit', S.onInit); S.onInit = null; }
        if (S.surfaceWatch) S.surfaceWatch();
        retire(S);                       // clears S.task and S.pdf
        S.doc = meta; S.total = meta.total; sel.value = rel;
        mem.merge({rel});                // this panel's paper, for next time
        S.armed = false;
        S.lastPub = (S.bridge && S.bridge.rel === rel && S.bridge.page) || null;
        S.page = wantPage || meta.page || 1;
        if (S.phone) noteRecent(rel);
        paintNav(); paintDone(); paintQueue();

        badge.hidden = false; badge.textContent = 'loading ' + meta.name + '…';
        const saved = views()[rel] || {};
        const task = S.task = lib.getDocument({
          url: '/api/reader/file?path=' + encodeURIComponent(rel),
          cMapUrl: VEND + 'cmaps/', cMapPacked: true,
          standardFontDataUrl: VEND + 'standard_fonts/',
          wasmUrl: VEND + 'wasm/', iccUrl: VEND + 'iccs/',
          enableXfa: false, isEvalSupported: false,
          // no eager page init: see retire(). It is also simply wasteful here
          // -- 708 round trips to build page views the reader may never show.
          disableAutoFetch: true,
        });
        task.onProgress = p => {
          if (!alive() || S.task !== task) return;
          badge.textContent = p.total
            ? `loading ${meta.name} — ${Math.round(100 * (p.loaded || 0) / p.total)}%`
            : `loading ${meta.name} — ${WB.fmt.bytes(p.loaded || 0)}`;
        };
        let pdf;
        try {
          pdf = await task.promise;
        } catch (e) {
          if (!alive() || S.task !== task) return;
          badge.hidden = true;
          if (surfaceCommand) surfaceUnavailable(surfaceCommand, 'could not parse ' + meta.name);
          WB.toast('could not parse ' + meta.name + ': ' + (e && e.message));
          return;
        }
        if (!alive() || S.task !== task || (surfaceCommand && S.surfaceSeq !== Number(surfaceCommand.seq))) {
          try { Promise.resolve(pdf.destroy()).catch(() => {}); } catch (_) {}
          return;
        }
        S.pdf = gate(pdf); S.total = pdf.numPages;

        const onInit = S.onInit = () => {
          eventBus.off('pagesinit', onInit);
          if (S.onInit === onInit) S.onInit = null;
          if (!alive() || S.pdf !== pdf) return;
          pdfViewer.pagesRotation = saved.rotation || 0;
          const scale = (!S.phone && saved.scale) || 'page-width';
          setScale(scale);
          if (typeof scale === 'string' && [...fitSel.options].some(o => o.value === scale))
            fitSel.value = scale;
          const dest = (saved.page === S.page && saved.left != null)
            ? [null, {name: 'XYZ'}, saved.left, saved.top, null] : null;
          try {
            pdfViewer.scrollPageIntoView({pageNumber: S.page, destArray: dest,
              allowNegativeOffset: true, ignoreDestinationZoom: true});
          } catch (_) { pdfViewer.currentPageNumber = S.page; }
          badge.hidden = true;
          paintNav();
          // a read-only sync: refreshes the bridge cache without overwriting reading-state.json.
          // `publish` is only ever true when the user deliberately picked a different document.
          sync(S.page, !!publish);
        };
        eventBus.on('pagesinit', onInit);
        if (surfaceCommand) watchSurface(surfaceCommand, pdf);
        pdfViewer.setDocument(pdf);
        linkService.setDocument(pdf, null);
        findController.setDocument(pdf);

        pdf.getPage(1).then(p => {
          if (!alive() || S.pdf !== pdf) return;
          const v = p.getViewport({scale: 1});
          S.ratio = v.height / v.width;
          paintSide();
        }).catch(() => {});
        pdf.getOutline().then(o => {
          if (!alive() || S.pdf !== pdf) return;
          outline = o;
          outTab.disabled = !(o && o.length);
          if (S.tab === 'outline') buildOutline();
        }).catch(() => { if (S.pdf === pdf) outline = null; });
      }

      /* "if I tell you to bring it up, you should bring it up" (2026-10-03).
         A connected agent drives its own Reader through the bus above; any
         agent can also broadcast with `surface.py reader <pdf>`, which writes
         the `_reader` channel. Matching Readers poll it, but the server grants
         one stable browser/cell identity the claim. A command is consumed only
         after the requested page renders, so reload can recover an interrupted
         load. A later command supersedes an unshown earlier one. */
      // v2 sequences are microseconds and therefore exact JS integers. The
      // old nanosecond values were rounded by JSON.parse and cannot be receipts.
      const SURFKEY = 'wb-reader-surface-seq-v2:' + readerId;
      const seen = () => { try { return Number(localStorage.getItem(SURFKEY) || 0); } catch (_) { return 0; } };
      const consume = seq => { try { localStorage.setItem(SURFKEY, String(Math.max(seen(), Number(seq) || 0))); } catch (_) {} };

      const surfaceAck = (c, status, extra) => WB.post('/api/agent/surface/receipt', Object.assign({
        seq: Number(c.seq), reader: readerId, project: proj, status,
      }, extra || {})).catch(() => null);

      async function surfaceUnavailable(c, reason) {
        if (!c || S.surfaceSeq !== Number(c.seq)) return;
        const r = await surfaceAck(c, 'unavailable', {reason});
        if (r && ['superseded', 'expired'].includes(r.status)) consume(c.seq);
      }

      function watchSurface(c, pdf) {
        const wanted = Number(c.page) || S.page;
        const rendered = new Set();
        let sending = false, stopped = false;
        const stop = () => {
          if (stopped) return;
          stopped = true;
          eventBus.off('pagerendered', onRendered);
          if (S.surfaceMaybe === maybeShown) S.surfaceMaybe = null;
          if (S.surfaceWatch === stop) S.surfaceWatch = null;
        };
        const maybeShown = async () => {
          if (stopped || sending || !alive()) return;
          if (S.surfaceSeq !== Number(c.seq) || S.pdf !== pdf || !S.doc || S.doc.rel !== c.ref) {
            stop(); return;
          }
          const visible = Number(pdfViewer.currentPageNumber || S.page);
          if (visible !== wanted || !rendered.has(wanted)) return;
          sending = true;
          const r = await surfaceAck(c, 'shown', {ref: S.doc.rel, page: visible, visible: true});
          sending = false;
          if (!r) return;
          if (['shown', 'superseded', 'expired'].includes(r.status)) {
            consume(c.seq);
            stop();
          }
        };
        const onRendered = e => {
          if (e && e.pageNumber) rendered.add(Number(e.pageNumber));
          maybeShown();
        };
        eventBus.on('pagerendered', onRendered);
        S.surfaceMaybe = maybeShown;
        S.surfaceWatch = stop;
      }

      async function surfaceOpen(c) {
        if (!c || !c.ref || surfaceProject(c) !== proj) return;
        const seq = Number(c.seq);
        if (!seq || seq <= seen() || S.surfaceSeq === seq || S.surfaceClaim === seq) return;
        S.surfaceClaim = seq;             // bus delivery and polling can race
        const claim = await surfaceAck(c, 'claim');
        if (S.surfaceClaim === seq) S.surfaceClaim = 0;
        if (!alive() || !claim) return;
        if (['shown', 'superseded', 'expired'].includes(claim.status)) {
          consume(seq); return;
        }
        if (!claim.granted) return;
        S.surfaceSeq = seq;
        const p = S.pdfs.find(x => x.rel === c.ref);
        if (!p) {
          surfaceUnavailable(c, `${String(c.ref).split('/').pop()} is not in this Reader's list`);
          WB.toast(`${String(c.ref).split('/').pop()} is not in this Reader's list`); return;
        }
        closePicker();
        openDoc(p.rel, Number(c.page) || null, true, c);
      }
      WB.bus.on('surface:reader', c => {
        if (!c || c.target !== ctx.cell || !c.ref) return;
        surfaceOpen(c);
      });
      async function pollSurface() {
        if (!alive() || S.pollBusy) return;
        S.pollBusy = true;
        let r;
        try { r = await WB.get('/api/agent/surface', {key: '_reader', since: seen()}); }
        catch (_) { return; }
        finally { S.pollBusy = false; }
        const c = r && r.command;
        if (!alive() || !c || c.pane !== 'reader' || !c.ref) return;
        surfaceOpen(c);
      }
      S.timers.push(setInterval(pollSurface, 1500));
      pollSurface();
      sel.onchange = () => { if (sel.value) openDoc(sel.value, null, true); };
      paintQueue();

      /* ── open where the user actually is ──────────────────────────
         The bridge is the source of truth for that. If it points at a PDF this
         pane cannot show, the right move is to say so and leave the bridge
         alone, not to overwrite it with page 1 of something else. */
      const st = d.state || {};
      S.bridge = st;
      const known = S.pdfs.find(p => p.rel === st.rel && p.total);
      if (st.error) WB.toast('reading-state.json unreadable: ' + st.error);
      /* Nothing opens on its own. A reader that loads whatever happened to
         sort first spends thirty megabytes and a worker on a document nobody
         asked for, and puts a paper on screen that reads as "the one you are
         on" when it is only "the one at the top of the list" ("make the
         reader stop opening the first file by default", 2026-09-02).

         The one exception is the paper THIS PANEL had open, which is not a
         default at all — it is where the user was. The bridge is deliberately
         not consulted here: it is written by whichever panel last read
         something, so following it would hand this panel someone else's
         document. */
      const mine = S.pdfs.find(p => p.rel === mem.get().rel && p.total);
      if (st.file && !known)
        bar1.append(WB.el('span', {class: 'faint', style: {fontSize: '10.5px'}},
          '· bridge last saw ' + st.file + ' (not readable here — left untouched)'));
      badge.hidden = true;
      if (!mine) {
        sel.value = '';
        S.emptyHint = WB.el('div', {class: 'empty'},
          S.pdfs.some(p => p.total)
            ? 'Pick a paper above, or open one from this machine with +.'
            : 'No readable PDF.');
        main.append(S.emptyHint);
        if (S.showList) S.showList();
        return;
      }
      await openDoc(mine.rel, (views()[mine.rel] || {}).page || mine.last, false);
      /* The paper takes the keys once it is open, unless he has already clicked into a box meanwhile (the page number):
         a focus pulled out from under typing loses the keys (probe_user_journey.py, 25-10). */
      const typingIn = document.activeElement;
      if (!(typingIn && root.contains(typingIn) && typingIn.matches('input, textarea, select, [contenteditable]')))
        container.focus({preventScroll: true});
    },

    unmount() {
      this._gen = (this._gen || 0) + 1;          // abort any mount in flight
      const S = this._s || {};
      if (S.mq) S.mq.removeEventListener('change', S.onMq);
      if (S.pz) S.pz.destroy();
      if (S.key && S.keyRoot) S.keyRoot.removeEventListener('keydown', S.key);
      if (S.focusIn && S.keyRoot) S.keyRoot.removeEventListener('focusin', S.focusIn);
      if (S.onInit && S.eventBus) S.eventBus.off('pagesinit', S.onInit);
      (S.timers || []).forEach(clearInterval);
      [S.syncT, S.persistT, S.findT, S.askT].forEach(clearTimeout);
      (S.observers || []).forEach(o => { try { o.disconnect(); } catch (_) {} });
      if (S.surfaceWatch) S.surfaceWatch();
      if (S.closeInbox) S.closeInbox();
      if (S.closePicker) S.closePicker();
      if (S.videos) { S.videos.unmount(); S.videos = null; }
      retire(S);
      this._s = null;
    },

    onTheme() { /* every colour is a live var() token — nothing to redraw */ },
  });
})();
