// Gaming Shorts Studio: source loading, layout picker, live 9:16 preview, caption + audio settings.
// All dynamic text uses textContent. Exposes window.Studio for app.js (start flow).
(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === 'class') n.className = v; else if (k === 'text') n.textContent = v;
      else if (k === 'style' && typeof v === 'object') Object.assign(n.style, v);
      else if (k.startsWith('on')) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v === true ? '' : v);
    }
    kids.forEach(c => c && n.append(c));
    return n;
  };
  async function api(url, opts) {
    try {
      const r = await fetch(url, opts);
      return await r.json().catch(() => ({ ok: false, error: `Unexpected response (HTTP ${r.status}).` }));
    } catch { return { ok: false, error: "Can't reach the app. Is it still running?" }; }
  }
  const post = (url, body) => api(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
  const fmtDur = (s) => { s = Math.max(0, Math.floor(s || 0)); const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
    return h ? `${h}:${String(m).padStart(2, '0')}:${String(x).padStart(2, '0')}` : `${m}:${String(x).padStart(2, '0')}`; };
  const fmtSize = (b) => { if (!b) return '—'; const u = ['B', 'KB', 'MB', 'GB']; let i = 0; while (b >= 1024 && i < 3) { b /= 1024; i++; } return `${b.toFixed(b >= 100 ? 0 : 1)} ${u[i]}`; };
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

  const STYLE_INFO = {
    split: { label: 'Smart Split Screen', desc: 'Facecam on top, gameplay below', facecam: true },
    facecam: { label: 'Facecam Overlay', desc: 'Full gameplay, cam in the corner', facecam: true },
    crop: { label: 'Smart Vertical Crop', desc: 'Follows the action in 9:16', facecam: false },
    blur: { label: 'Cinematic Blur', desc: 'Whole frame over a blurred fill', facecam: false },
    montage: { label: 'Highlight Montage', desc: 'Tight cuts + hype zooms', facecam: false },
  };
  const STYLES = Object.keys(STYLE_INFO);
  const SWATCHES = ['#FFE11A', '#39FF88', '#FF4D8D', '#38BDF8', '#FF8A00', '#FFFFFF'];
  const SIZE_F = { s: 0.82, m: 1, l: 1.2 };
  const DEMO = 'BHAI police aa gayi bhaag jaldi OMG headshot kya clutch tha yaar'.split(' ');
  const KEYW = new Set(['bhai', 'police', 'omg', 'headshot', 'clutch', 'bhaag', 'kya']);

  const S = { settings: null, presets: {}, source: null, loadedUrl: null, upJson: null, busy: false, t: 0, tab: 'live', renderKey: '' };

  // ---------------------------------------------------------------- settings
  let saveT = 0;
  function set(k, v, opts = {}) {
    S.settings[k] = v;
    clearTimeout(saveT); saveT = setTimeout(() => post('/studio/settings', S.settings), 450);
    if (!opts.silent) refreshAll();
  }
  function effectiveStyle() {
    const st = S.settings.style, fc = S.source ? !!S.source.facecam : null;
    if (st === 'auto' || !STYLE_INFO[st]) return fc ? 'split' : 'crop';
    if (STYLE_INFO[st].facecam && fc === false) return 'crop';
    return st;
  }
  function capStyle() {
    const p = Object.assign({}, S.presets[S.settings.caption_preset] || S.presets.bold_pop || {});
    if (S.settings.caption_font) p.font = S.settings.caption_font;
    if (S.settings.caption_highlight) p.highlight = S.settings.caption_highlight;
    if (S.settings.caption_box !== null && S.settings.caption_box !== undefined) p.box = !!S.settings.caption_box;
    p.size = Math.round((p.size || 74) * (SIZE_F[S.settings.caption_size] || 1));
    return p;
  }

  // ---------------------------------------------------------------- geometry (mirrors gaming.py)
  function srcAspect() { return S.source ? S.source.width / S.source.height : 16 / 9; }
  function cropX(sw, center, fc) {
    let x = center - sw / 2;
    if (fc) {
      const a0 = fc.x, a1 = fc.x + fc.w;
      if (x < a1 && x + sw > a0) {
        if (a0 > 0.5 && a0 - sw >= 0) x = Math.min(x, a0 - sw);
        else if (a1 + sw <= 1) x = Math.max(x, a1);
      }
    }
    return clamp(x, 0, 1 - sw);
  }
  // regions: {box:{x,y,w,h} in 0..1 of the phone, view:{x,y,w,h} in 0..1 of the source, kind, blur, zoom}
  function regions(style) {
    const A = srcAspect(), PA = 9 / 16, fc = S.source && S.source.facecam;
    const R = [];
    if (style === 'blur') {
      const sw = PA / A;
      R.push({ kind: 'game', box: { x: 0, y: 0, w: 1, h: 1 }, view: { x: (1 - sw) / 2, y: 0, w: sw, h: 1 }, blur: true });
      const fgH = PA / A;                               // full-width frame height as a share of the phone height
      R.push({ kind: 'game', box: { x: 0, y: 0.5 - fgH / 2 - 0.04, w: 1, h: fgH }, view: { x: 0, y: 0, w: 1, h: 1 } });
      return R;
    }
    if (style === 'split' && fc) {
      const topH = 0.40, ar = PA / topH;               // slot aspect (w/h) in pixels
      let cw = fc.w * A, ch = cw / ar;                 // in source-height units
      if (ch > fc.h) { ch = fc.h; cw = ch * ar; }
      const vw = cw / A, vh = ch;
      const face = fc.face || fc;
      const fcy = face.y + (face.h || 0) / 2;
      const vy = clamp(fcy - vh * 0.45, fc.y, fc.y + fc.h - vh);
      const vx = clamp(fc.x + (fc.w - vw) / 2, 0, 1 - vw);
      R.push({ kind: 'cam', box: { x: 0, y: 0, w: 1, h: topH }, view: { x: vx, y: vy, w: vw, h: vh } });
      const gsw = Math.min(1, (PA / (1 - topH)) / A);
      R.push({ kind: 'game', box: { x: 0, y: topH, w: 1, h: 1 - topH }, view: { x: cropX(gsw, 0.5, fc), y: 0, w: gsw, h: 1 }, zoom: true, seam: true });
      return R;
    }
    const sw = Math.min(1, PA / A);
    R.push({ kind: 'game', box: { x: 0, y: 0, w: 1, h: 1 }, view: { x: cropX(sw, 0.5, fc), y: 0, w: sw, h: 1 }, zoom: true });
    if (style === 'facecam' && fc) {
      const bw = 0.40, camAr = (fc.w * A) / fc.h, bh = bw / camAr * PA;
      const right = fc.x + fc.w / 2 > 0.5;
      R.push({ kind: 'cam', box: { x: right ? 1 - bw - 0.05 : 0.04, y: 0.14, w: bw, h: bh }, view: { x: fc.x, y: fc.y, w: fc.w, h: fc.h }, border: true });
    }
    return R;
  }
  function capY(style) {
    const pos = S.settings.caption_pos;
    if (pos === 'top') return 0.24; if (pos === 'middle') return 0.5; if (pos === 'bottom') return 0.7;
    return style === 'split' ? 0.40 : 0.70;
  }

  // Draw a layout into a container. media(region) returns an <img>/<video>/placeholder.
  function drawStage(host, style, media) {
    host.replaceChildren();
    host.dataset.style = style;
    for (const r of regions(style)) {
      const box = el('div', { class: 'st-rg' + (r.blur ? ' blur' : '') + (r.border ? ' bordered' : '') + (r.zoom && style === 'montage' ? ' pulse' : '') + (r.zoom && style !== 'montage' && S.settings.zooms ? ' pulse-soft' : ''),
        style: { left: r.box.x * 100 + '%', top: r.box.y * 100 + '%', width: r.box.w * 100 + '%', height: r.box.h * 100 + '%' } });
      const m = media(r);
      if (m) {
        m.classList.add('st-media');
        // place the source so that `view` fills the box
        Object.assign(m.style, { width: (100 / r.view.w) + '%', height: (100 / r.view.h) + '%',
          left: (-r.view.x / r.view.w * 100) + '%', top: (-r.view.y / r.view.h * 100) + '%' });
        box.append(m);
      }
      if (r.seam) box.append(el('i', { class: 'st-seam' }));
      host.append(box);
    }
  }
  function placeholder(r) {
    return el('div', { class: 'st-ph ' + r.kind }, el('span', { text: r.kind === 'cam' ? 'CAM' : 'GAMEPLAY' }));
  }

  // ---------------------------------------------------------------- layout cards
  function renderLayouts() {
    const grid = $('lay-grid'), eff = effectiveStyle(), rec = S.source ? (S.source.facecam ? 'split' : 'crop') : null;
    grid.replaceChildren();
    for (const id of STYLES) {
      const info = STYLE_INFO[id];
      const disabled = info.facecam && S.source && !S.source.facecam;
      const thumb = el('div', { class: 'st-lay-thumb' });
      const stage = el('div', { class: 'st-stage mini' });
      thumb.append(stage);
      const fakeSrc = !S.source;
      if (info.facecam && fakeSrc) {
        // illustrate with a pretend webcam in the top-right
        S.source = { width: 1280, height: 720, facecam: { x: 0.866, y: 0.104, w: 0.134, h: 0.194 }, _fake: true };
      }
      drawStage(stage, id, (r) => S.source && !S.source._fake && S.source.frame_url
        ? el('img', { src: S.source.frame_url + '&t=' + Math.round(S.source.duration * 0.3), alt: '', loading: 'lazy', draggable: 'false' })
        : placeholder(r));
      if (S.source && S.source._fake) S.source = null;
      const b = el('button', { type: 'button', class: 'st-lay' + (eff === id ? ' active' : '') + (disabled ? ' disabled' : ''), role: 'radio',
        'aria-checked': String(eff === id), 'aria-disabled': disabled ? 'true' : null,
        title: disabled ? 'No facecam was found in this video' : info.desc,
        onclick: () => { if (disabled) return; set('style', id); } },
      thumb,
      el('span', { class: 'st-lay-name', text: info.label }),
      el('span', { class: 'st-lay-desc', text: disabled ? 'Needs a facecam' : info.desc }),
      rec === id ? el('span', { class: 'st-lay-badge', text: 'Recommended' }) : null);
      grid.append(b);
    }
    $('lay-hint').textContent = S.source
      ? (S.source.facecam ? 'Facecam detected – Split Screen recommended' : 'No facecam found – facecam layouts are off')
      : 'Pick how the gameplay is framed';
    // style pills under the preview
    $('pv-styles').replaceChildren(...STYLES.map(id => {
      const dis = STYLE_INFO[id].facecam && S.source && !S.source.facecam;
      return el('button', { type: 'button', class: 'st-pill' + (eff === id ? ' active' : ''), disabled: dis ? true : null, role: 'radio',
        'aria-checked': String(eff === id), text: STYLE_INFO[id].label.replace('Smart ', ''), onclick: () => set('style', id) });
    }));
  }

  // ---------------------------------------------------------------- live preview
  let vids = [], master = null, capTimer = 0;
  function buildLive() {
    const host = $('pv-live');
    vids.forEach(v => { v.pause(); v.removeAttribute('src'); v.load(); });
    vids = []; master = null;
    const style = effectiveStyle();
    if (!S.source) { drawStage(host, style, placeholder); addOverlays(host, style); return; }
    drawStage(host, style, () => {
      const v = el('video', { src: S.source.video_url, muted: true, playsinline: true, preload: 'auto' });
      v.muted = true; vids.push(v); return v;
    });
    master = vids.find((v) => v.closest('.st-rg') && !v.closest('.st-rg').classList.contains('blur')) || vids[0];
    vids.forEach(v => v.addEventListener('loadedmetadata', () => { try { v.currentTime = S.t; } catch {} }, { once: true }));
    if (master) {
      master.muted = $('pv-mute').dataset.on !== '1';
      master.addEventListener('timeupdate', onTime);
      master.addEventListener('play', () => { vids.forEach(v => v !== master && v.play().catch(() => {})); setPlayIcon(true); });
      master.addEventListener('pause', () => { vids.forEach(v => v !== master && v.pause()); setPlayIcon(false); });
    }
    addOverlays(host, style);
  }
  function onTime() {
    if (!master) return;
    S.t = master.currentTime;
    for (const v of vids) if (v !== master && Math.abs(v.currentTime - S.t) > 0.25) { try { v.currentTime = S.t; } catch {} }
    const d = S.source ? S.source.duration : 1;
    $('pv-seek').value = String(Math.round(S.t / d * 1000));
    $('pv-time').textContent = `${fmtDur(S.t)} / ${fmtDur(d)}`;
  }
  function addOverlays(host, style) {
    const brand = ($('brand-wm').value || $('brand-name').value || '').trim();
    if (S.settings.watermark && brand) host.append(el('div', { class: 'st-wm', text: brand }));
    if (S.settings.captions) {
      const cs = capStyle();
      const cap = el('div', { class: 'st-cap' + (cs.box ? ' box' : ''), style: { top: capY(style) * 100 + '%' } });
      host.append(cap);
      paintCaption(cap, cs);
    }
  }
  function paintCaption(cap, cs) {
    clearInterval(capTimer);
    const W = cap.parentElement ? cap.parentElement.clientWidth : 300;
    const px = (n) => (n * W / 1080).toFixed(2) + 'px';
    Object.assign(cap.style, { fontFamily: `"${cs.font}", "Arial Black", Impact, sans-serif`, fontSize: px(cs.size), color: cs.color,
      textTransform: cs.upper ? 'uppercase' : 'none' });
    cap.style.setProperty('--stroke', cs.box ? '0px' : px(cs.outline * 1.6));
    cap.style.setProperty('--hl', cs.highlight);
    let i = 0;
    const tick = () => {
      const chunk = Math.floor(i / 3) * 3, words = DEMO.slice(chunk, chunk + 3);
      const nodes = [];
      words.forEach((w, k) => {
        if (k) nodes.push(document.createTextNode(' '));
        nodes.push(el('span', { class: (chunk + k === i ? 'on' : '') + (S.settings.caption_bold_keywords && KEYW.has(w.toLowerCase()) ? ' kw' : ''), text: w }));
      });
      cap.replaceChildren(...nodes);
      i = (i + 1) % DEMO.length;
    };
    tick(); capTimer = setInterval(tick, 420);
  }
  function setPlayIcon(playing) {
    $('pv-play').replaceChildren(svgIcon(playing ? 'M7 5h4v14H7zM13 5h4v14h-4z' : 'M8 5v14l11-7z'));
    $('pv-play').setAttribute('aria-label', playing ? 'Pause' : 'Play');
  }
  function svgIcon(d) {
    const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    s.setAttribute('viewBox', '0 0 24 24'); s.setAttribute('fill', 'currentColor');
    const p = document.createElementNS('http://www.w3.org/2000/svg', 'path'); p.setAttribute('d', d); s.append(p); return s;
  }
  $('pv-play').addEventListener('click', () => {
    if (S.tab === 'render') { const r = $('pv-render'); r.paused ? r.play() : r.pause(); return; }
    if (S.tab === 'orig') { const o = $('pv-orig-v'); o.paused ? o.play() : o.pause(); setPlayIcon(!o.paused); return; }
    if (!master) return;
    master.paused ? master.play().catch(() => {}) : master.pause();
  });
  $('pv-seek').addEventListener('input', () => {
    if (!S.source) return;
    S.t = $('pv-seek').value / 1000 * S.source.duration;
    vids.forEach(v => { try { v.currentTime = S.t; } catch {} });
    const o = $('pv-orig-v'); if (o.src) { try { o.currentTime = S.t; } catch {} }
    $('pv-time').textContent = `${fmtDur(S.t)} / ${fmtDur(S.source.duration)}`;
    markRenderStale();
  });
  $('pv-mute').addEventListener('click', () => {
    const on = $('pv-mute').dataset.on === '1' ? '0' : '1';
    $('pv-mute').dataset.on = on;
    $('pv-mute').setAttribute('aria-label', on === '1' ? 'Mute' : 'Unmute');
    $('pv-mute').classList.toggle('active', on === '1');
    if (master) master.muted = on !== '1';
    $('pv-orig-v').muted = on !== '1';
  });

  // tabs: live layout / rendered sample / original
  function setTab(tab) {
    S.tab = tab;
    document.querySelectorAll('#pv-tabs button').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
    $('pv-live').classList.toggle('hidden', tab !== 'live');
    $('pv-render').classList.toggle('hidden', tab !== 'render');
    $('pv-orig').classList.toggle('hidden', tab !== 'orig');
    if (tab !== 'live' && master) master.pause();
    if (tab !== 'render') $('pv-render').pause();
    const o = $('pv-orig-v');
    if (tab === 'orig' && S.source) {
      if (!o.src) o.src = S.source.video_url;
      try { o.currentTime = S.t; } catch {}
    } else if (o.src) o.pause();
    $('pv-controls').classList.toggle('dim', tab === 'render');
    if (tab === 'render' && !$('pv-render').src) showBusy(false, 'Click "Render real 5-sec sample" to make one.');
  }
  document.querySelectorAll('#pv-tabs button').forEach(b => b.addEventListener('click', () => setTab(b.dataset.tab)));

  // ---------------------------------------------------------------- real rendered sample
  function renderKey() { return JSON.stringify([S.settings, Math.round(S.t), $('brand-wm').value, $('brand-name').value]); }
  function markRenderStale() {
    if ($('pv-render').src && S.renderKey !== renderKey()) $('pv-note').textContent = 'Settings or position changed – render again to see the exact result.';
  }
  function showBusy(on, text) {
    $('pv-busy').classList.toggle('hidden', !on && !text);
    $('pv-busy').classList.toggle('msg', !on && !!text);
    $('pv-busy-t').textContent = text || 'Rendering sample…';
  }
  $('pv-render-btn').addEventListener('click', async () => {
    if (!S.source || S.busy) return;
    const btn = $('pv-render-btn'); btn.disabled = true; S.busy = true;
    setTab('render'); showBusy(true, 'Rendering with FFmpeg… (about 5–15 s)');
    const wm = ($('brand-wm').value || $('brand-name').value || '').trim();
    const r = await post('/source/preview', { settings: S.settings, t: S.t, watermark: wm });
    S.busy = false; btn.disabled = false;
    if (!r.ok) { showBusy(false, r.error || 'Could not render the sample.'); return; }
    showBusy(false);
    S.renderKey = renderKey();
    const v = $('pv-render'); v.src = r.url; v.muted = $('pv-mute').dataset.on !== '1'; v.play().catch(() => {});
    $('pv-note').textContent = `Rendered sample · ${r.style_label} · real pipeline output (half size, sample captions).`;
  });

  // ---------------------------------------------------------------- source loading
  const YT = /^https?:\/\/(www\.|m\.|music\.)?(youtube\.com\/(watch\?.*v=|shorts\/|live\/|embed\/)|youtu\.be\/)[\w-]{6,}/i;
  function srcMsg(text, kind = '') { const m = $('src-msg'); m.textContent = text; m.className = 'st-src-msg ' + kind; }
  async function loadSource(e) {
    if (e) e.preventDefault();
    const url = $('yt-url').value.trim();
    if (!url) return;
    if (!YT.test(url)) { srcMsg('That doesn’t look like a YouTube video link.', 'err'); return; }
    if (S.loadedUrl === url && S.source) return;
    $('src-load').disabled = true; $('start-btn').disabled = true;
    $('src-state').textContent = 'Downloading…';
    srcMsg('Downloading the video (long streams can take a few minutes)…', 'busy');
    const r = await post('/youtube', { url });
    $('src-load').disabled = false;
    if (!r.ok) { $('src-state').textContent = 'YouTube link'; srcMsg(r.error || 'Download failed.', 'err'); updateStart(); return; }
    S.upJson = r; S.loadedUrl = url;
    srcMsg(r.cached ? 'Already downloaded – analysing…' : 'Downloaded – analysing (facecam, frame rate)…', 'busy');
    await fetchInfo(true);
  }
  async function fetchInfo(fresh) {
    const info = await api('/source/info');
    if (!info.ok) { if (fresh) srcMsg(info.error || 'Could not read the video.', 'err'); updateStart(); return; }
    S.source = info;
    S.t = Math.round(info.duration * 0.3);
    $('file-info').classList.remove('hidden');
    $('src-thumb').src = info.frame_url + '&t=' + S.t;
    $('fi-name').textContent = info.title;
    $('fi-name').title = info.title;
    $('fi-size').textContent = fmtSize(info.size);
    $('fi-duration').textContent = fmtDur(info.duration);
    $('src-res').textContent = `${info.width}×${info.height} · ${Math.round(info.fps)} fps`;
    $('src-badges').replaceChildren(
      el('span', { class: 'st-badge ' + (info.facecam ? 'ok' : 'muted'), text: info.facecam ? '● Facecam detected' : 'No facecam' }),
      el('span', { class: 'st-badge', text: info.fps >= 50 ? '60 fps output' : '30 fps output' }));
    $('src-state').textContent = fresh ? 'Ready' : 'Last video';
    srcMsg(fresh ? '' : 'Using the last downloaded video. Paste a new link to change it.', fresh ? '' : 'info');
    $('pv-empty').classList.add('hidden');
    $('pv-render-btn').disabled = false;
    const mn = $('movie-name-input'), card = $('movie-name-card');
    if (mn && !mn.value) { mn.value = info.title.replace(/\s*[|(\[].*$/, '').slice(0, 80); card.classList.remove('hidden'); }
    refreshAll(true);
    updateStart();
  }
  $('src-form').addEventListener('submit', loadSource);
  $('yt-url').addEventListener('paste', () => setTimeout(() => { if (YT.test($('yt-url').value.trim())) loadSource(); }, 30));
  $('yt-url').addEventListener('input', () => {
    const v = $('yt-url').value.trim();
    if (v && !YT.test(v)) srcMsg('Paste a full YouTube link (youtube.com/watch?v=… or youtu.be/…).', 'warn');
    else if (!S.busy) srcMsg('');
    updateStart();
  });

  function updateStart() {
    const ok = !!S.source && !document.body.classList.contains('st-running');
    $('start-btn').disabled = !ok;
    const secs = $('clip-secs').value, n = $('max-clips').value;
    const adaptive = $('aspect-sel').value === '9:16' && (secs === 'adaptive' || (+secs > 0 && +secs <= 60));
    const fmtLen = (v) => { v = +v; return v >= 60 ? `${Math.floor(v / 60)}:${String(v % 60).padStart(2, '0')} min` : v + ' s'; };
    const st = S.settings.adaptive_layout && adaptive ? 'Scene-based layout' : STYLE_INFO[effectiveStyle()].label;
    const portrait = $('aspect-sel').value === '9:16';
    $('st-summary').replaceChildren(...(S.source
      ? [el('b', { text: adaptive ? `Up to ${n} Shorts · 10–35 s` : `${n} × ${secs === '0' ? 'long-scene' : fmtLen(secs)} clips` }),
        el('span', { text: portrait ? ` · ${st} · ${S.settings.captions ? (S.presets[S.settings.caption_preset] || {}).label + ' captions' : 'no captions'}` : ' · Landscape 16:9 (classic render)' })]
      : [el('span', { text: 'Paste a YouTube link to begin.' })]));
  }

  // ---------------------------------------------------------------- caption controls
  function renderCaptionControls() {
    const s = S.settings, cs = capStyle();
    $('cap-presets').replaceChildren(...Object.entries(S.presets).map(([id, p]) => {
      const sample = el('span', { class: 'st-preset-sample' + (p.box ? ' box' : ''), style: { fontFamily: `"${p.font}", sans-serif`, textTransform: p.upper ? 'uppercase' : 'none' } },
        el('span', { text: 'Bhai ' }), el('span', { class: 'on', style: { color: p.highlight }, text: 'OMG' }));
      return el('button', { type: 'button', class: 'st-preset' + (s.caption_preset === id ? ' active' : ''), role: 'radio', 'aria-checked': String(s.caption_preset === id),
        onclick: () => { Object.assign(S.settings, { caption_font: '', caption_highlight: '', caption_box: null }); set('caption_preset', id); } },
      sample, el('small', { text: p.label }));
    }));
    $('cap-font').value = s.caption_font || '';
    document.querySelectorAll('#cap-opts select[data-s]').forEach(x => { x.value = s[x.dataset.s] ?? ''; });
    document.querySelectorAll('#cap-size button').forEach(b => b.classList.toggle('active', b.dataset.v === s.caption_size));
    $('cap-box').checked = !!cs.box;
    const sw = [...new Set([((S.presets[s.caption_preset] || {}).highlight || '#FFE11A').toUpperCase(), ...SWATCHES])];
    const custom = el('input', { type: 'color', value: cs.highlight, 'aria-label': 'Custom highlight colour', title: 'Custom colour',
      onchange: (e) => set('caption_highlight', e.target.value.toUpperCase()) });
    $('cap-colors').replaceChildren(...sw.map(c => el('button', { type: 'button', class: 'st-sw' + (cs.highlight.toUpperCase() === c ? ' active' : ''),
      style: { background: c }, 'aria-label': 'Highlight ' + c, title: c, onclick: () => set('caption_highlight', c) })), custom);
    const off = !s.captions;
    $('cap-opts').classList.toggle('is-off', off); $('cap-presets').classList.toggle('is-off', off);
  }

  function bindSettingInputs() {
    document.querySelectorAll('[data-s]').forEach(inp => {
      const k = inp.dataset.s;
      const ev = inp.type === 'range' ? 'input' : 'change';
      inp.addEventListener(ev, () => {
        let v = inp.type === 'checkbox' ? inp.checked : inp.value;
        if (k === 'music_volume') { v = parseInt(v, 10); $('music-vol-v').textContent = v + '%'; }
        set(k, v);
      });
    });
    document.querySelectorAll('#cap-size button').forEach(b => b.addEventListener('click', () => set('caption_size', b.dataset.v)));
    $('cap-box').addEventListener('change', () => set('caption_box', $('cap-box').checked));
    ['brand-name', 'brand-wm'].forEach(id => $(id).addEventListener('input', () => { clearTimeout(bindSettingInputs._t); bindSettingInputs._t = setTimeout(() => buildLive(), 400); }));
    ['clip-secs', 'max-clips', 'aspect-sel'].forEach(id => $(id).addEventListener('change', () => { updateStart(); refreshAspect(); }));
    $('max-clips').addEventListener('input', updateStart);
    document.querySelectorAll('#mc-dec, #mc-inc').forEach(b => b.addEventListener('click', () => setTimeout(updateStart, 0)));
  }
  function fillInputs() {
    document.querySelectorAll('[data-s]').forEach(inp => {
      const v = S.settings[inp.dataset.s];
      if (inp.type === 'checkbox') inp.checked = !!v; else if (v !== undefined && v !== null) inp.value = v;
    });
    $('music-vol-v').textContent = (S.settings.music_volume ?? 12) + '%';
  }
  function refreshAspect() {
    const portrait = $('aspect-sel').value === '9:16';
    document.body.classList.toggle('st-landscape', !portrait);
    const adaptive = $('chip-adaptive'), lengths = $('clip-secs');
    adaptive.style.display = portrait ? '' : 'none';
    document.querySelectorAll('[data-landscape-length]').forEach(chip => { chip.style.display = portrait ? 'none' : ''; });
    if (!portrait && lengths.value === 'adaptive') document.querySelector('[data-landscape-length][data-value="30"]').click();
    if (portrait && document.querySelector('[data-landscape-length].active')) adaptive.click();
    const enabled = portrait && (lengths.value === 'adaptive' || (+lengths.value > 0 && +lengths.value <= 60));
    $('shorts-identities').style.display = enabled ? '' : 'none';
    $('fixed-highlights').style.display = enabled ? 'none' : '';
  }

  // ---------------------------------------------------------------- music
  function renderMusic(m) {
    $('music-name').textContent = m && m.present ? (m.name || 'Track added') : 'No track';
    $('music-del').hidden = !(m && m.present);
    $('music-row').classList.toggle('is-off', !S.settings.music_enabled);
  }
  // "Long" = custom clip length typed as m:ss (1:30), minutes (2 min) or seconds (90)
  (() => {
    const chip = $('chip-long'), row = $('long-row'), inp = $('long-len'), opt = $('opt-long'), sel = $('clip-secs');
    const parse = (t) => {
      t = String(t).trim().toLowerCase().replace(',', '.');
      let m = t.match(/^(\d+):(\d{1,2})$/); if (m) return +m[1] * 60 + +m[2];
      m = t.match(/^(?:(\d+(?:\.\d+)?)\s*m(?:in(?:ute)?s?)?)?\s*(?:(\d+)\s*s(?:ec(?:ond)?s?)?)?$/); if (m && (m[1] || m[2])) return Math.round((+m[1] || 0) * 60 + (+m[2] || 0));
      m = t.match(/^\d+$/); return m ? +t : NaN;
    };
    const show = (v) => `${Math.floor(v / 60)}:${String(v % 60).padStart(2, '0')}`;
    const apply = (commit) => {
      const minimum = $('aspect-sel').value === '9:16' ? 61 : 10;
      let v = parse(inp.value), bad = !(v >= minimum && v <= 300);
      inp.classList.toggle('bad', bad && inp.value !== '');
      $('long-hint').textContent = bad ? `Use ${show(minimum)} – 5:00` : `= ${v} seconds per clip`;
      if (bad) { if (!commit) return; v = Math.max(minimum, Math.min(300, v || 90)); }
      if (commit) inp.value = show(v);
      chip.dataset.value = opt.value = String(v);
      if (chip.classList.contains('active')) { sel.value = String(v); sel.dispatchEvent(new Event('change', { bubbles: true })); }
    };
    const sync = () => { row.hidden = !chip.classList.contains('active'); };
    chip.parentElement.addEventListener('click', () => { apply(false); setTimeout(sync, 0); });
    inp.addEventListener('input', () => apply(false));
    inp.addEventListener('change', () => apply(true));
    $('aspect-sel').addEventListener('change', () => { if (chip.classList.contains('active')) apply(true); });
    inp.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); apply(true); inp.blur(); } });
    sync();
  })();
  $('music-pick').addEventListener('click', () => $('music-file').click());
  $('music-file').addEventListener('change', async () => {
    const f = $('music-file').files[0]; if (!f) return;
    const fd = new FormData(); fd.append('music', f);
    $('music-name').textContent = 'Uploading…';
    const r = await api('/studio/music', { method: 'POST', body: fd });
    $('music-file').value = '';
    if (!r.ok) { $('music-name').textContent = r.error || 'Upload failed'; return; }
    renderMusic({ present: true, name: r.name });
    if (!S.settings.music_enabled) { $('music-on').checked = true; set('music_enabled', true); }
  });
  $('music-del').addEventListener('click', async () => { await api('/studio/music', { method: 'DELETE' }); renderMusic({ present: false }); });

  // ---------------------------------------------------------------- refresh
  function refreshAll(rebuildVideo) {
    renderLayouts(); renderCaptionControls(); updateStart();
    $('music-row').classList.toggle('is-off', !S.settings.music_enabled);
    const host = $('pv-live');
    if (rebuildVideo || host.dataset.style !== effectiveStyle() || !vids.length) buildLive();
    else { host.querySelectorAll('.st-cap, .st-wm').forEach(n => n.remove()); host.querySelectorAll('.st-rg').forEach(n => {
      n.classList.toggle('pulse-soft', !!S.settings.zooms && !n.classList.contains('blur') && host.dataset.style !== 'montage' && host.dataset.style !== 'blur'); });
      addOverlays(host, effectiveStyle()); }
    markRenderStale();
  }
  window.addEventListener('resize', () => { const c = document.querySelector('#pv-live .st-cap'); if (c) paintCaption(c, capStyle()); });

  // running state (set by app.js through the progress section)
  new MutationObserver(() => {
    const running = !$('progress-section').classList.contains('hidden');
    document.body.classList.toggle('st-running', running);
    if (running && master) master.pause();
    updateStart();
  }).observe($('progress-section'), { attributes: true, attributeFilter: ['class'] });

  // ---------------------------------------------------------------- boot
  window.Studio = {
    hasSource: () => !!S.source,
    loadedUrl: () => S.loadedUrl,
    upJson: () => S.upJson,
    settings: () => Object.assign({}, S.settings, { style: S.settings.style }),
    styleLabel: () => S.settings.adaptive_layout && $('clip-secs').value === 'adaptive' ? 'Scene-based layout' : STYLE_INFO[effectiveStyle()].label,
  };
  (async () => {
    const r = await api('/studio/settings');
    S.settings = r.ok ? r.settings : { style: 'auto', adaptive_layout: true, captions: true, caption_preset: 'bold_pop', caption_size: 'm', caption_pos: 'auto', watermark: true,
      highlights: true, trim_silence: true, zooms: true, caption_bold_keywords: true, caption_lang: 'hinglish', normalize_audio: true, music_volume: 12 };
    S.presets = r.ok ? r.presets : {};
    $('cap-font').append(...(r.fonts || []).map(f => el('option', { value: f, text: f })));
    fillInputs(); bindSettingInputs(); renderMusic(r.music); refreshAspect();
    refreshAll(true);
    setPlayIcon(false);
    await fetchInfo(false);
  })();
})();
