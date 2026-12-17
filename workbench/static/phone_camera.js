/* The phone's camera, inside the app: a live viewfinder over the chat ("i can take photos straight from it
   not just attach"). Several shots in a row, each going into the composer as it is taken, so the chat under it holds
   them whatever happens next. Leaving for the phone's camera app is the fallback only: on Android that app can make the
   system kill this tab, and the photo with it. Frames come from the video, so a shot is instant and upright; no
   ImageCapture, whose takePhoto restarts the stream on some phones. Needs a secure context (the phone door is HTTPS).

   WBcamera.open({onFile, room, fallback}): onFile(File) per shot, room() how many more fit, fallback() opens the system
   camera. The camera is released on close and whenever the page is hidden. */
(() => {
  const svg = d => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"
    stroke-linejoin="round" aria-hidden="true">${d}</svg>`;
  const ICON = {
    close: svg('<path d="M6 6l12 12M18 6 6 18"/>'),
    flip: svg('<path d="M4 9a8 8 0 0 1 14-3l2 2M20 4v4h-4M20 15a8 8 0 0 1-14 3l-2-2M4 20v-4h4"/>'),
    torch: svg('<path d="M13 3 6 13h5l-1 8 8-11h-5z"/>'),
  };
  let cur = null;

  function open({onFile, room, fallback}) {
    if (cur) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return fallback();
    const el = (...a) => WB.el(...a);
    const video = el('video', {class: 'cam-video', autoplay: true, muted: true, playsInline: true, 'aria-label': 'Camera preview'});
    video.setAttribute('playsinline', '');
    const flash = el('div', {class: 'cam-flash'});
    const msg = el('div', {class: 'cam-msg', role: 'status', hidden: true});
    const torch = el('button', {class: 'cam-btn cam-torch', type: 'button', 'aria-label': 'Torch', 'aria-pressed': 'false',
      hidden: true, html: ICON.torch, onclick: () => setTorch(torch.getAttribute('aria-pressed') !== 'true')});
    const zooms = el('div', {class: 'cam-zooms', hidden: true});
    const stack = el('button', {class: 'cam-stack', type: 'button', hidden: true, 'aria-label': 'Done, back to the chat', onclick: () => close()});
    const done = el('button', {class: 'cam-done', type: 'button', hidden: true, onclick: () => close()}, 'Done');
    const shutter = el('button', {class: 'cam-shutter', type: 'button', 'aria-label': 'Take photo', disabled: true, onclick: () => shoot()});
    const flip = el('button', {class: 'cam-btn cam-flip', type: 'button', 'aria-label': 'Switch camera', hidden: true, html: ICON.flip,
      onclick: () => { S.facing = S.facing === 'environment' ? 'user' : 'environment'; start(); }});
    const box = el('div', {class: 'cam', role: 'dialog', 'aria-label': 'Camera'}, video, flash,
      el('div', {class: 'cam-top'},
        el('button', {class: 'cam-btn cam-close', type: 'button', 'aria-label': 'Close the camera', html: ICON.close, onclick: () => close()}),
        el('span', {class: 'grow'}), torch),
      msg,
      el('div', {class: 'cam-bottom'}, zooms,
        el('div', {class: 'cam-row'}, el('div', {class: 'cam-slot'}, stack), shutter, el('div', {class: 'cam-slot'}, flip)),
        done));
    const S = {stream: null, facing: 'environment', taken: 0, shots: 0, gen: 0, url: null, pushed: false};
    cur = {close};
    document.body.append(box);
    document.documentElement.classList.add('phone-camera');
    try { history.pushState({...(history.state || {}), phoneCamera: 1}, '', location.href); S.pushed = true; } catch (_) {}

    function stop() {
      S.gen++;
      if (S.stream) S.stream.getTracks().forEach(t => t.stop());
      S.stream = null;
      video.srcObject = null;
      shutter.disabled = true;
    }
    function say(text, withButtons) {
      msg.hidden = !text;
      WB.clear(msg);
      if (!text) return;
      msg.append(el('p', {}, text));
      if (withButtons) msg.append(el('button', {class: 'cam-alt', type: 'button', onclick: () => { close(); fallback(); }}, 'Use the camera app'));
    }
    async function start() {
      stop();
      const gen = S.gen;
      say('');
      let stream;
      try {
        // the composer scales a shot to 1568 px on the long edge; a little over that keeps it sharp
        stream = await navigator.mediaDevices.getUserMedia({audio: false,
          video: {facingMode: {ideal: S.facing}, width: {ideal: 2560}, height: {ideal: 1920}}});
      } catch (e) {
        if (gen !== S.gen) return;
        const denied = e && (e.name === 'NotAllowedError' || e.name === 'SecurityError');
        // an installed app has no address bar to find a lock icon in
        const installed = matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
        say(denied ? (installed ? 'The camera is blocked for this app. Hold the app icon on the home screen, App info, Permissions, Camera.'
          : 'The browser has the camera blocked for this site. Allow it under the lock icon next to the address, Permissions, Camera.')
          : e && e.name === 'NotFoundError' ? 'This device reports no camera.' : 'The camera did not start: ' + ((e && e.message) || e), true);
        return;
      }
      if (gen !== S.gen || !box.isConnected) { stream.getTracks().forEach(t => t.stop()); return; }
      S.stream = stream;
      video.srcObject = stream;
      video.classList.toggle('mirror', S.facing === 'user');
      try { await video.play(); } catch (_) {}
      if (gen !== S.gen || !box.isConnected) return;
      paintRoom();
      tools(stream.getVideoTracks()[0]);
      try {
        const cams = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === 'videoinput');
        if (gen === S.gen && box.isConnected) flip.hidden = cams.length < 2;
      } catch (_) { if (gen === S.gen && box.isConnected) flip.hidden = false; }
    }
    // torch and zoom exist only where the camera says so
    function tools(track) {
      const caps = (track && track.getCapabilities && track.getCapabilities()) || {};
      torch.hidden = !caps.torch;
      torch.setAttribute('aria-pressed', 'false');
      WB.clear(zooms);
      const z = caps.zoom, stops = z ? [1, 2, 5].filter(v => v >= z.min && v <= z.max) : [];
      zooms.hidden = stops.length < 2;
      const pick = v => {
        track.applyConstraints({advanced: [{zoom: v}]}).catch(() => {});
        zooms.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(+b.dataset.z === v)));
      };
      stops.forEach(v => zooms.append(el('button', {class: 'cam-zoom', type: 'button', 'data-z': v,
        'aria-pressed': String(v === 1), 'aria-label': 'Zoom ' + v + ' times', onclick: () => pick(v)}, v + '×')));
    }
    function setTorch(on) {
      const t = S.stream && S.stream.getVideoTracks()[0];
      if (!t) return;
      t.applyConstraints({advanced: [{torch: on}]}).then(() => torch.setAttribute('aria-pressed', String(on))).catch(() => {});
    }
    function paintRoom() {
      const left = room();
      shutter.disabled = !S.stream || !video.videoWidth && !video.readyState || left <= 0;
      if (left <= 0) say('That is the limit for one message. Done takes you back to the chat.');
      else if (msg.textContent.startsWith('That is')) say('');
      stack.hidden = done.hidden = !S.taken;
      done.textContent = S.taken ? 'Done · ' + S.taken : 'Done';
    }
    async function shoot() {
      if (shutter.disabled || !video.videoWidth || S.shots >= room()) return;   // shots still encoding count: room() only drops once onFile ran
      S.shots++;
      const c = document.createElement('canvas'), ctx = c.getContext('2d');
      c.width = video.videoWidth; c.height = video.videoHeight;
      if (!ctx) { S.shots--; return say('That shot failed; try again.'); }
      ctx.drawImage(video, 0, 0, c.width, c.height);
      flash.classList.remove('go'); void flash.offsetWidth; flash.classList.add('go');
      try { navigator.vibrate && navigator.vibrate(12); } catch (_) {}
      const blob = await new Promise(r => c.toBlob(r, 'image/jpeg', 0.9));
      S.shots--;
      if (!blob) return box.isConnected && say('That shot failed; try again.');
      const d = new Date(), p = n => String(n).padStart(2, '0');
      const name = 'photo-' + p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds()) + (S.taken ? '-' + (S.taken + 1) : '') + '.jpg';
      S.taken++;
      if (box.isConnected) {
        if (S.url) URL.revokeObjectURL(S.url);
        S.url = URL.createObjectURL(blob);
        stack.style.backgroundImage = `url("${S.url}")`;
        stack.dataset.n = S.taken;
      }
      onFile(new File([blob], name, {type: 'image/jpeg', lastModified: Date.now()}));
      if (box.isConnected) paintRoom();
    }
    function hidden() {
      if (document.hidden) stop(); else if (box.isConnected) start();
    }
    function keys(e) { if (e.key === 'Escape') { e.stopPropagation(); close(); } }
    function popped() { S.pushed = false; close(); }
    function close() {
      if (!cur) return;
      cur = null;
      stop();
      document.removeEventListener('visibilitychange', hidden);
      window.removeEventListener('pagehide', stop);
      window.removeEventListener('popstate', popped);
      document.removeEventListener('keydown', keys, true);
      document.documentElement.classList.remove('phone-camera');
      if (S.url) { URL.revokeObjectURL(S.url); S.url = null; }
      box.remove();
      if (S.pushed && history.state && history.state.phoneCamera) history.back();
    }
    document.addEventListener('visibilitychange', hidden);
    window.addEventListener('pagehide', stop);
    window.addEventListener('popstate', popped);
    document.addEventListener('keydown', keys, true);
    video.addEventListener('loadeddata', paintRoom);
    start();
  }
  window.WBcamera = {open, close: () => cur && cur.close(), get on() { return !!cur; }};
})();
