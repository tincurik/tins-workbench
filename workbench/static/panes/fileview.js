/* File: one workspace file opened from a chat link (panes/fileview.py; app.js `fileView`, `openFile`).
   Markdown is rendered by the shell's WB.md, text and code are numbered lines. The pane keeps the file
   it shows per cell, so a reload brings it back; a solo window (/api/board/file on a .md, opened in a
   browser tab) gets it from `file=` in its route, read by app.js at load. */
WB.registerPane('fileview', {
  full: true,
  async mount(root, ctx) {
    const key = 'wb-fileview:' + (ctx.cellKey || ctx.cell);
    let want = WB.files.take();
    if (want) { try { localStorage.setItem(key, JSON.stringify(want)); } catch (_) {} }
    else { try { want = JSON.parse(localStorage.getItem(key) || 'null'); } catch (_) {} }
    root.classList.add('fv-pane');
    if (!want || typeof want.rel !== 'string' || !want.rel) {
      root.append(WB.el('div', {class: 'muted fv-empty'}, 'No file open. Click a file link in a chat.'));
      return;
    }
    if (ctx.solo) document.title = want.rel.split('/').pop() + ' · Workbench';
    WB.cell.note(want.rel.split('/').pop(), want.rel);
    root.append(WB.files.view(want));
  },
});
