const agentComposer = {
  /* A half-typed message is the user's, not the pane's. Clicking to the reader
     and back used to throw it away — the composer is rebuilt from scratch on
     every mount. Kept per session key, so two cells do not share one draft,
     and cleared the moment it is sent. */
  _draftKey() { return 'wb-agent-draft:' + this._s.key; },

  _saveDraft() {
    const S = this._s;
    if (!S || !S.ta) return;
    /* ONLY what the user typed. The composer is also written to by the
       recovery path — a turn the CLI never received comes back here — and
       saving that as a draft would resurrect it on the next mount, which is
       the exact bug drafts were added alongside. An untouched composer leaves
       any existing draft where it is. */
    if (!S.typed) return;
    const v = S.ta.value;
    try {
      if (v.trim()) localStorage.setItem(this._draftKey(), v);
      else localStorage.removeItem(this._draftKey());
    } catch (_) {}
  },

  async _compact() {
    const S = this._s;
    if (!S || !S.cli || S.dead) return;
    if (!(S.snap || {}).turns) { WB.toast('nothing to compact yet'); return; }
    this._sentNow();
    if (!S.running) this._setRunning(true, true, 1);
    const d = await this._post('/api/agent/send', {prompt: '/compact', images: []});
    if (S.dead) return;
    if (d && d.error) { this._setRunning(false); WB.toast(String(d.error)); return; }
    this._poll();
  },

  /* A dictated message carries how long the transcription took (user,
     2026-10-01). ptt.js stores {t: prompt, ms, clip} in localStorage; a
     queued send joins prompts, so the match is "contains", newest first. */
  _pttTag(text) {
    // never throws: a broken tag must not take the message down with it
    try {
      if (typeof text !== 'string' || !text) return null;
      const el = WB.el;
      let hit = null;
      const all = JSON.parse(localStorage.getItem('wb.ptt.times') || '[]');
      for (let i = all.length - 1; i >= 0 && !hit; i--)
        if (all[i].t && text.includes(all[i].t)) hit = all[i];
      if (!hit) return null;
      const s = x => (x / 1000).toFixed(1) + ' s';
      return el('span', {title: s(hit.clip) + ' of audio, transcribed in ' + s(hit.ms),
        style: {float: 'right', marginLeft: '8px', fontSize: '10.5px',
                color: 'var(--faint)', whiteSpace: 'nowrap'}},
        'transcribed in ' + s(hit.ms));
    } catch (_) { return null; }
  },

  /* The way to the end after a dictated send left him reading: it goes when pressed, when he scrolls there himself, when he sends again. */
  _sentBelow() {
    const S = this._s;
    this._replyBackOff();
    const host = S.scroll && S.scroll.parentElement && S.scroll.parentElement.querySelector('.agent-dock');
    if (!host) return;
    const box = S.scroll, pill = S.replyBack = WB.el('button', {type: 'button', class: 'reply-back', 'data-wb': 'sent-below',
      title: 'Your message went in below; you stay where you were reading',
      onclick: () => { this._replyBackOff(); this._toBottom(); }}, '↓ Sent · to the end');
    host.append(pill);
    const watch = () => { if (box.scrollTop + box.clientHeight >= box.scrollHeight - 80) this._replyBackOff(); };
    S.replyBackWatch = () => box.removeEventListener('scroll', watch);
    box.addEventListener('scroll', watch, {passive: true});
  },

  async _send() {
    const S = this._s;
    // Mid-turn sends queue. The server appends to `pending` and drains in
    // order; this guard was the only thing still saying no, and it stayed
    // one round too long after the server was fixed.
    if (!S || S.dead || !S.cli) { window.WBact?.act('send-ignored', {why: S ? 'the pane has no CLI' : 'no pane', key: S && S.key}); return; }
    const prompt = S.ta.value.trim();
    const shots = S.shots.slice();
    // An image on its own is a message. "look at this" is the whole gesture.
    if (!prompt && !shots.length) return;
    const mid = window.WBact?.send({key: S.key, project: WB.project, text: prompt, shots: shots.length || undefined, reply: S.replyTo ? true : undefined});
    const replyTo = S.replyTo;
    this._replySet(null);
    S.ta.value = '';
    S.ta.style.height = 'auto';
    this._sentNow();
    this._paintSend();
    clearTimeout(S.draftT);
    try { localStorage.removeItem(this._draftKey()); } catch (_) {}
    /* The photos stay on screen, dimmed under a wheel, until the upload lands: six camera shots over a phone
       network take seconds, and an empty composer in that time read as a lost message. */
    S.shots = [];
    S.outgoing = (S.outgoing || []).concat(shots);
    this._paintShots();
    /* Never yank the chat to the bottom on send ("stop scrolling my chat down when i send a message").
       When scrolled up reading, stay put and show a small pill to jump down only if he wants it. */
    delete S.ta.dataset.wbPtt;
    if (!this._nearBottom()) this._sentBelow();
    if (!S.running) this._setRunning(true, true, 1);
    const d = await this._post('/api/agent/send', {prompt, ...(mid ? {mid} : {}), ...(replyTo ? {reply_to: replyTo} : {}),
      images: shots.map(s => ({name: s.name, media_type: s.media_type,
                               data: s.data, w: s.w, h: s.h}))});
    window.WBact?.answer(mid, d, d && d.error ? {back: !S.dead} : undefined);
    S.outgoing = (S.outgoing || []).filter(x => !shots.includes(x));
    if (!d || d.error) {
      // Everything comes back, images included — a rejected send must never
      // be the moment a screenshot the user cannot reproduce disappears.
      // what he typed while it was on its way stays, under the words that came back: neither is lost
      const back = now => !prompt ? now : now.trim() && now.trim() !== prompt ? prompt + '\n\n' + now : prompt;
      S.ta.value = back(S.ta.value);
      S.shots = shots.concat(S.shots).slice(0, this.MAX_SHOTS);
      // Swiped away during the upload: that textarea is gone, the draft is what this chat reopens with.
      if (S.dead) {
        if (prompt) try {
          const k = 'wb-agent-draft:' + S.key;
          localStorage.setItem(k, back(localStorage.getItem(k) || ''));
        } catch (_) {}
        if (shots.length) this._saveShots();
        return false;
      }
      this._setRunning(false);
      if (replyTo && !S.replyTo) this._replySet(replyTo);   // a refused send comes back whole, what it replied to too
      if (d) window.WBvoice?.failed(S.wrap, d.error);
      this._paintShots();
      return false;
    }
    shots.forEach(s => { try { URL.revokeObjectURL(s.url); } catch (_) {} });
    if (S.dead) return true;
    this._paintShots();
    if (d) this._syncQueue(d.pending || []);   // the waiting row comes with the send, not a poll later
    if (replyTo && replyTo.question && S.questions) S.questions.refresh();   // his words on a card close it: at once, not a poll later
    this._poll();
    return true;
  },

  /* ── images in the composer ─────────────────────────────────────────── */
  _hasFiles(dt) {
    if (!dt) return false;
    const t = dt.types;
    return !!t && (t.includes ? t.includes('Files') : [].indexOf.call(t, 'Files') >= 0);
  },

  MAX_SHOTS: 6,
  // a phone's photo picker can hand over HEIC, or a file with no type at all; the name still says what it is
  _isImage(f) {
    return !!f && (/^image\//.test(f.type || '') || /\.(png|jpe?g|gif|webp|heic|heif|avif|bmp)$/i.test(f.name || ''));
  },
  _imageFiles(dt) {
    return [].slice.call((dt && dt.files) || []).filter(f => this._isImage(f));
  },

  async _attach(files) {
    const S = this._s;
    if (!S || S.dead) return;
    const list = [].slice.call(files || []).filter(f => this._isImage(f));
    if (!list.length) return;
    for (const f of list) {
      if (S.dead) break;
      if (S.shots.length >= this.MAX_SHOTS) { WB.toast(this.MAX_SHOTS + ' images is the limit for one message'); break; }
      S.shotBusy = (S.shotBusy || 0) + 1;       // a wheel in the strip while a big photo decodes
      this._paintShots();
      try {
        const shot = await this._prep(f);
        if (S.dead || S.shots.length >= this.MAX_SHOTS) { try { URL.revokeObjectURL(shot.url); } catch (_) {} }
        else S.shots.push(shot);
      } catch (err) {
        if (!S.dead) WB.toast(String((err && err.message) || err));
      }
      S.shotBusy--;
    }
    if (S.dead) return;
    this._paintShots();
    // the keyboard would rise over the photo just picked; on the phone the next tap decides
    if (document.documentElement.classList.contains('phone-shell')) return;
    try { S.ta.focus(); } catch (_) {}
  },

  /* A camera file is 3-12 MB and the API scales to 1568 px on the long edge anyway, so a bigger one costs upload and
     memory and buys nothing. JPEG stays JPEG, a screenshot stays PNG, GIF is never re-encoded (a canvas would flatten
     the animation to frame one). A format the server does not take (HEIC) becomes JPEG when this browser can decode
     it. A camera JPEG carrying EXIF is re-encoded at any size: the bitmap is already upright, and its GPS stays home.
     Too big after all that: lower quality, then fewer pixels, never a refusal for a photo that can be made to fit. */
  async _prep(file) {
    const MAX = 1568, KEEP = 1.2e6, LIMIT = 5 << 20, FIT = 4 << 20;
    const type = (file.type || '').toLowerCase();
    const plain = /^image\/(png|jpeg|gif|webp)$/.test(type);
    const name = file.name || 'pasted.png';
    let blob = file, out = type, w = 0, h = 0, bmp = null;
    try {
      bmp = await createImageBitmap(file);
      w = bmp.width; h = bmp.height;
    } catch (_) { /* undecodable here; a plain type goes on and lets the server and the model judge */ }
    if (!plain && !bmp) throw new Error(name + ': this browser cannot open it; png, jpeg, gif or webp work');
    const long = Math.max(w, h);
    const exif = bmp && type === 'image/jpeg' && await this._hasExif(file);
    if (bmp && type !== 'image/gif' && (!plain || long > MAX || file.size > KEEP || exif)) {
      const draw = (k, mime, q) => {
        const cw = Math.max(1, Math.round(w * k)), ch = Math.max(1, Math.round(h * k));
        const c = document.createElement('canvas');
        c.width = cw; c.height = ch;
        const x = c.getContext('2d');
        if (!x) return Promise.resolve(null);
        // JPEG has no alpha: what was transparent is white, not black
        if (mime === 'image/jpeg') { x.fillStyle = '#fff'; x.fillRect(0, 0, cw, ch); }
        x.drawImage(bmp, 0, 0, cw, ch);
        return new Promise(r => c.toBlob(b => r(b && {b, mime, cw, ch}), mime, q));
      };
      let k = Math.min(1, MAX / long);
      let re = await draw(k, type === 'image/png' || type === 'image/webp' ? 'image/png' : 'image/jpeg', 0.9);
      if (re && re.b.size > FIT) re = await draw(k, 'image/jpeg', 0.82);
      while (re && re.b.size > FIT && k > .25) { k *= .75; re = await draw(k, 'image/jpeg', 0.8); }
      if (re) { blob = re.b; out = re.mime; w = re.cw; h = re.ch; }
    }
    if (bmp && bmp.close) try { bmp.close(); } catch (_) {}
    if (blob.size > LIMIT) {
      throw new Error(name + ' is ' + Math.round(blob.size / 1e6) + ' MB — the limit is 5 MB');
    }
    return {name, media_type: out, w, h, bytes: blob.size, data: await this._b64(blob),
            url: URL.createObjectURL(blob)};
  },

  // APP1 "Exif" in the first bytes of a JPEG
  async _hasExif(file) {
    try {
      const b = new Uint8Array(await file.slice(0, 64).arrayBuffer());
      for (let i = 2; i < b.length - 5; i++)
        if (b[i] === 0x45 && b[i + 1] === 0x78 && b[i + 2] === 0x69 && b[i + 3] === 0x66 && !b[i + 4]) return true;
    } catch (_) {}
    return false;
  },

  _b64(blob) {
    return new Promise((res, rej) => {
      const r = new FileReader();
      r.onload = () => res(String(r.result).split(',')[1] || '');
      r.onerror = () => rej(new Error('could not read that image'));
      r.readAsDataURL(blob);
    });
  },


  /* What is attached survives a swipe, a reload and a tab the phone killed while its camera app was open: the
     attachments are kept per chat in IndexedDB, like the typed draft in localStorage. A ghost chat keeps no copy. */
  _shotDB() {
    return new Promise((res, rej) => {
      const r = indexedDB.open('wb-agent-shots', 1);
      r.onupgradeneeded = () => r.result.createObjectStore('drafts');
      r.onsuccess = () => res(r.result);
      r.onerror = () => rej(r.error);
    });
  },
  async _saveShots() {
    const S = this._s;
    if (!S || !S.key || !window.indexedDB) return;
    const list = S.snap && S.snap.ghost ? [] : S.shots.map(({name, media_type, w, h, bytes, data}) =>
      ({name, media_type, w, h, bytes, data}));
    if (!list.length && !S.shotsSaved) return;
    S.shotsSaved = list.length > 0;
    try {
      const db = await this._shotDB(), t = db.transaction('drafts', 'readwrite');
      if (list.length) t.objectStore('drafts').put(list, S.key); else t.objectStore('drafts').delete(S.key);
      t.oncomplete = t.onabort = t.onerror = () => db.close();
    } catch (_) {}
  },
  async _loadShots() {
    const S = this._s;
    if (!S || !S.key || !window.indexedDB) return;
    try {
      const db = await this._shotDB();
      const list = await new Promise(res => {
        const g = db.transaction('drafts').objectStore('drafts').get(S.key);
        g.onsuccess = () => res(g.result || []);
        g.onerror = () => res([]);
      });
      db.close();
      if (this._s !== S || S.dead || !list.length || S.shots.length) return;
      S.shotsSaved = true;
      S.shots = list.map(x => {
        const raw = Uint8Array.from(atob(x.data), c => c.charCodeAt(0));
        return {...x, url: URL.createObjectURL(new Blob([raw], {type: x.media_type}))};
      });
      this._paintShots();
    } catch (_) {}
  },

  _paintShots() {
    const S = this._s, el = WB.el;
    WB.clear(S.shotStrip);
    const out = S.outgoing || [], busy = S.shotBusy || 0;
    S.shotStrip.style.display = S.shots.length || out.length || busy ? 'flex' : 'none';
    this._paintSend();
    this._saveShots();
    window.dispatchEvent(new CustomEvent('wb:agent-shots', {detail: {key: S.key, n: S.shots.length}}));
    out.forEach(s => S.shotStrip.append(el('div', {class: 'shot shot-out', style: {position: 'relative', flex: '0 0 auto'}},
      el('img', {src: s.url, alt: 'sending', style: {height: '46px', width: 'auto', maxWidth: '124px', objectFit: 'cover',
        borderRadius: '7px', display: 'block', border: '1px solid var(--line)', opacity: .45}}),
      el('span', {class: 'spin shot-spin', role: 'status', 'aria-label': 'Sending'}))));
    S.shots.forEach((s, i) => {
      // The ✕ is per-thumbnail because three attachments need three answers;
      // it is the affordance, not a control cluster, and it hides until hover
      // on a pointer device.
      const x = el('button', {class: 'mini shot-x', html: this.ICON.close,
        title: 'Remove', 'aria-label': 'Remove ' + (s.name || 'image'),
        // INSIDE the corner, not outside it: at -6px the ✕ of one thumbnail
        // sat on top of the next one and poked through the composer's border.
        style: {position: 'absolute', top: '3px', right: '3px', width: '17px',
          height: '17px', borderRadius: '50%', padding: 0, lineHeight: 0,
          display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
          background: 'var(--panel)', color: 'var(--dim)'},
        onclick: e => {
          e.stopPropagation();
          try { URL.revokeObjectURL(s.url); } catch (_) {}
          S.shots.splice(i, 1);
          this._paintShots();
        }});
      S.shotStrip.append(el('div', {class: 'shot', style: {position: 'relative',
        flex: '0 0 auto'}},
        // A FIXED HEIGHT and a free width, not a square: a square crop of a
        // 16:9 screenshot shows its middle third and nothing identifiable,
        // which is useless when the question is "which of these two is it".
        el('img', {src: s.url, alt: s.name || 'attached image',
          title: (s.name || 'image') + (s.w ? '  ' + s.w + '×' + s.h : '') +
                 '  ' + Math.max(1, Math.round(s.bytes / 1024)) + ' KB',
          style: {height: '46px', width: 'auto', maxWidth: '124px',
            objectFit: 'cover', borderRadius: '7px', display: 'block',
            border: '1px solid var(--line)', cursor: 'zoom-in'},
          onclick: () => this._zoom(s.url, s.name)}),
        x));
    });
    for (let i = 0; i < busy; i++)
      S.shotStrip.append(el('div', {class: 'shot shot-wait', role: 'status', 'aria-label': 'Preparing the image'},
        el('span', {class: 'spin shot-spin'})));
    // the phone's "add another": the desktop has paste and drop (phone.css shows it)
    if (S.shots.length && S.shots.length < this.MAX_SHOTS && window.WBphone?.attachMenu)
      S.shotStrip.append(el('button', {class: 'shot-add', type: 'button', 'aria-label': 'Add another image',
        onclick: () => window.WBphone.attachMenu()}, '+'));
  },

  /* A 46px thumbnail proves an image is attached and nothing else. One click
     shows what was actually sent — which is the whole point of sending it. */
  /* The lightbox: the image fit to the screen, zoomed and panned like the Figures viewer ("when i
     fullscreen an image in chat i need to be able to zoom with scrollwheel and pan on hold just like in figures").
     It IS the Figures surface: WB.zoomable (app.js) gives wheel zoom at the cursor, drag pan, two-finger pinch, a double
     click/tap and the % readout; the keys + - 0 f are the Figures pane's. A click or tap on the dark space outside the
     picture (not at the end of a drag) or Esc closes it ("click anywhere outside of the image to
     unfullscreen"); a double-click on a picture at its fit size closes it too, zoomed in it goes back to fit. */
  _zoom(src, name) {
    const el = WB.el;
    document.querySelectorAll('.wb-lightbox').forEach(n => n.__close ? n.__close() : n.remove());
    let z = null, leave = null, closed = false;
    const close = () => {
      if (closed) return;
      closed = true;
      document.removeEventListener('keydown', keys, true);
      if (z) { z.destroy(); z = null; }
      back.remove();
      if (leave) { const l = leave; leave = null; l(); }
    };
    const keys = e => {
      const t = e.target;
      if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
      if (e.key === 'Escape') { e.stopPropagation(); close(); }
      else if (e.key === '+' || e.key === '=') z?.zoom(1.25);
      else if (e.key === '-') z?.zoom(0.8);
      else if (e.key === '0' || e.key === 'f') z?.fit();
      else return;
      e.preventDefault();
    };
    const img = el('img', {src, alt: name || 'image', draggable: 'false'});
    const back = el('div', {class: 'wb-lightbox', role: 'dialog', 'aria-label': name || 'image'}, img);
    back.__close = close;
    document.addEventListener('keydown', keys, true);
    document.body.append(back);
    // the phone: a ✕ in reach, and its Back button closes the picture instead of leaving the chat
    if (document.documentElement.classList.contains('phone-shell')) {
      back.append(el('button', {class: 'phone-lb-x', type: 'button', 'aria-label': 'Close the picture',
        onclick: e => { e.stopPropagation(); close(); }}, '✕'));
      try {
        history.pushState({...(history.state || {}), phoneLightbox: 1}, '', location.href);
        const popped = () => { pushed = false; close(); };
        let pushed = true;
        window.addEventListener('popstate', popped, {once: true});
        leave = () => {
          window.removeEventListener('popstate', popped);
          if (pushed && history.state && history.state.phoneLightbox) history.back();
        };
      } catch (_) {}
    }
    // the page behind never scrolls or zooms: a wheel or touch that reaches the overlay stops here
    back.addEventListener('wheel', e => e.preventDefault(), {passive: false});
    back.addEventListener('touchmove', e => e.preventDefault(), {passive: false});
    // at the fit scale a double-click leaves (as before); zoomed in it goes back to the fit
    const fitScale = () => {
      const r = z.wrap.getBoundingClientRect();
      return Math.min(r.width / (img.offsetWidth || 1), r.height / (img.offsetHeight || 1));
    };
    z = WB.zoomable(img, {dblclick: () => { if (Math.abs(z.scale - fitScale()) < 0.01) close(); else z.fit(); }});
    // a click on the space around the picture closes; not on the picture (its box follows zoom and pan), not after a drag
    let downAt = null;
    back.addEventListener('pointerdown', e => { downAt = [e.clientX, e.clientY]; });
    back.addEventListener('click', e => {
      const moved = downAt && Math.hypot(e.clientX - downAt[0], e.clientY - downAt[1]) > 5;
      const r = img.getBoundingClientRect();
      const onPic = e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
      if (!moved && !onPic) close();
    });
  },

  /* One button for send and interrupt ("they can be the same thing"). While a turn runs and
     the box is empty it is a stop square; type something and it is send again, which queues (Enter does the same).
     A double tap used to send and then stop the turn it had just started ("I definitely didn't
     stop it"), so for SEND_GRACE after any send the button stays send and an empty tap does nothing. */
  SEND_GRACE: 800, ARM_MS: 3000,
  _sentNow() {
    const S = this._s;
    S.sentAt = Date.now();
    clearTimeout(S.graceT);
    S.graceT = setTimeout(() => this._paintSend(), this.SEND_GRACE + 20);
  },
  _stopMode() {
    const S = this._s;
    return !!(S && S.running && !(S.ta && S.ta.value.trim()) && !(S.shots && S.shots.length) &&
              Date.now() - (S.sentAt || 0) >= this.SEND_GRACE);
  },
  _sendOrStop() { return this._stopMode() ? this._stopTap() : this._send(); },
  /* Stop also ends the CLI's own Agent-tool subagents. With any alive, the first tap only arms the button and
     says how many die; a second tap within ARM_MS stops. With none, one tap stops as before. */
  _stopTap() {
    const S = this._s, n = (S.snap || {}).subagents || 0;
    if (n > 0 && !(S.armedUntil > Date.now())) {
      S.armedUntil = Date.now() + this.ARM_MS;
      clearTimeout(S.armT);
      S.armT = setTimeout(() => { S.armedUntil = 0; this._paintSend(); }, this.ARM_MS + 20);
      this._paintSend();
      // typed text keeps the button on Send, so the arm would not show there
      if (!this._stopMode()) WB.toast('stop again to end it · kills ' + n + (n === 1 ? ' subagent' : ' subagents'));
      return;
    }
    S.armedUntil = 0; clearTimeout(S.armT);
    return this._interrupt();
  },
  _paintSend() {
    const S = this._s, b = S && S.sendBtn;
    if (!b || S.dead) return;
    const stop = this._stopMode(), I = this.ICON;
    const n = (S.snap || {}).subagents || 0, armed = stop && n > 0 && S.armedUntil > Date.now();
    // only a finished turn drops the arm: typed text hides it, and the phone's ＋ › Stop still needs its second tap
    if (!S.running) S.armedUntil = 0;
    b.dataset.subagents = String(n);           // the phone's ＋ sheet names them before the first tap
    b.dataset.stop = stop ? '1' : '';          // and offers Stop as soon as this button does, not at its next 3 s poll (Q2-55)
    const mode = armed ? 'armed' + n : stop ? 'stop' : 'send';
    // the phone shell hides an idle Send on an empty box; in the grace it must stay where the finger is
    b.toggleAttribute('data-grace', !stop && Date.now() - (S.sentAt || 0) < this.SEND_GRACE);
    if (b.dataset.mode !== mode) {
      b.dataset.mode = mode;
      if (armed) b.textContent = 'stop · kills ' + n + (n === 1 ? ' subagent' : ' subagents');
      else b.innerHTML = stop ? I.stop : I.send;
      Object.assign(b.style, armed
        ? {background: 'var(--loss)', borderColor: 'var(--loss)', color: '#fff', width: 'auto',
           padding: '0 9px', fontSize: '11.5px', fontWeight: '600', whiteSpace: 'nowrap'}
        : stop
          ? {background: 'none', borderColor: 'var(--loss)', color: 'var(--loss)', width: '26px', padding: 0}
          : {background: '#c6613f', borderColor: '#c6613f', color: '#faf9f5', width: '26px', padding: 0});
    }
    const queued = ((S.snap || {}).pending || []).some(p => !(p && p.unseen));
    const label = armed ? b.textContent + ' (tap again)'
      : stop ? (queued ? 'Interrupt and send your queued message now' : 'Interrupt this turn')
      : S.running ? 'Queue message' : 'Send';
    b.title = label + (stop || armed ? '' : ' (Enter)');
    b.setAttribute('aria-label', label);
    b.disabled = stop ? !!S.interrupting : !S.cli;
  },

  /* With a message queued, Stop delivers it (turns.deliver_now): the same stop, plus a note telling the
     model its tool was cut for the owner's message, which then goes at once. the instant
     interrupt belongs "behind the already existing interrupt button", not on a button of its own. */
  async _interrupt() {
    const S = this._s, d = S.snap || {};
    const deliver = (d.pending || []).length > 0 && d.provider !== 'local';
    S.interrupting = true; this._paintSend();
    let r = await this._post(deliver ? '/api/agent/deliver' : '/api/agent/interrupt', {});
    if (S.dead) return;
    // the queue went out between the tap and the server: a plain stop is what is left to do
    if (deliver && r && r.how === 'nothing queued') r = await this._post('/api/agent/interrupt', {});
    if (S.dead) return;
    if (r && r.error) WB.toast(String(r.error));
    S.interrupting = false; this._paintSend();
    this._poll();
  },

  _syncQueue(list) {
    const S = this._s, el = WB.el;
    const q = (list || []).filter(p => !(p && p.unseen));       // a worker's message waiting for its turn is not his queue (panes/prompt_from.py)
    const key = JSON.stringify(q);
    if (key !== S.queueKey) {
      S.queueKey = key;
      WB.clear(S.queueTray);
      S.queueTray.style.display = q.length ? 'block' : 'none';
      q.forEach(p => {
        // The server now sends {text, shots}; it used to send a bare string.
        const t = (p && typeof p === 'object') ? (p.text || '') : (p || '');
        const n = (p && p.shots) || 0;
        S.queueTray.append(el('div', {class: 'agent-queued',
          title: 'waiting for the current turn to finish',
          style: {fontSize: '11.5px', color: 'var(--dim)', padding: '3px 9px',
            margin: '3px 0 0', border: '1px dashed var(--line)', borderRadius: '7px',
            whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis'}},
          t, n ? el('span', {class: 'faint', style: {marginLeft: t ? '6px' : 0}},
            n === 1 ? '1 image' : n + ' images') : null));
      });
      S.waitWhy = null;
      if (q.length) {
        S.waitWhy = el('span', {class: 'agent-wait-why'});
        S.queueTray.append(el('div', {class: 'agent-wait'}, S.waitWhy));
      }
    }
    this._paintWaiting();
  },

  /* What the queue waits behind (talk-midturn, 2026-10-05): a message typed mid-turn used to sit
     silently until the turn ended, half an hour behind one tool call. The row names the open tool and
     its age. Its "interrupt & deliver" button went 2026-10-06 (The owner: "i already have an interrupt
     button"): Stop does that now (_interrupt). */
  _paintWaiting() {
    const S = this._s, d = (S && S.snap) || {};
    if (!S || S.dead || !S.waitWhy) { if (S) { clearInterval(S.waitT); S.waitT = 0; } return; }
    if (!S.waitT) S.waitT = setInterval(() => this._paintWaiting(), 5000);
    const st = d.stop || {}, going = d.deliver_now, failed = going && st.state === 'failed';
    const tool = this._openTool(), now = Date.now() / 1000;
    S.waitWhy.textContent = !S.running ? 'sending next'
      : failed ? 'could not interrupt · still queued'
      : going ? 'interrupting to deliver…'
      : 'waiting behind ' + (tool ? tool.name + ' · ' + this._ago(now - tool.t) : 'the reply');
  },

  async _toggleLimitContinue(on) {
    this._closeMenu();
    const d = await this._post('/api/agent/continue_at', {on});
    if (!this._s.dead && d && !d.error) { this._remember(d); this._paint(d); }
  },
};
