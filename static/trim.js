// Trim editor: excitement timeline of the source video with draggable start/end handles.
// Re-cuts one clip from its original video (same layout, captions style and title).
(() => {
  const $ = (id) => document.getElementById(id);
  const dlg = $('rv-trim-dlg');
  if (!dlg) return;
  const MIN = 5, MAX = 300;
  let card = null, total = 0, scores = [], start = 0, end = 0, orig = { start: 0, end: 0 };
  let win0 = 0, win1 = 0, whole = false, rafLoop = 0;
  const cv = $('rv-tl-canvas'), ctx = cv.getContext('2d');
  const vid = $('rv-trim-video');

  const fmt = (t) => {
    t = Math.max(0, t);
    const m = Math.floor(t / 60), s = t - m * 60;
    return `${m}:${s.toFixed(1).padStart(4, '0')}`;
  };
  const parse = (v) => {
    v = String(v).trim().replace(',', '.');
    const m = v.match(/^(\d+):(\d+(?:\.\d+)?)$/);
    if (m) return +m[1] * 60 + +m[2];
    const n = parseFloat(v);
    return isNaN(n) ? NaN : n;
  };
  const clamp = (x, a, b) => Math.max(a, Math.min(b, x));

  function setWindow() {
    if (whole) { win0 = 0; win1 = total; }
    else {
      const len = end - start, pad = Math.max(45, len * 1.5);
      win0 = clamp(start - pad, 0, Math.max(0, total - pad * 2 - len));
      win1 = clamp(win0 + len + pad * 2, 0, total);
    }
    $('rv-ax-l').textContent = fmt(win0);
    $('rv-ax-r').textContent = fmt(win1);
    $('rv-zoom').textContent = whole ? 'Zoom to this clip' : 'Show whole video';
  }

  function draw() {
    const box = $('rv-tl'), dpr = window.devicePixelRatio || 1;
    const w = box.clientWidth, h = box.clientHeight;
    cv.width = w * dpr; cv.height = h * dpr; cv.style.width = w + 'px'; cv.style.height = h + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const span = win1 - win0 || 1, cols = Math.min(w, 240), bw = w / cols;
    for (let i = 0; i < cols; i++) {
      const t0 = win0 + (i / cols) * span, t1 = win0 + ((i + 1) / cols) * span;
      let m = -9;
      for (let k = Math.floor(t0); k <= Math.min(scores.length - 1, Math.ceil(t1)); k++) m = Math.max(m, scores[k] ?? -9);
      const v = clamp((m + 2) / 6, 0.04, 1);
      const inside = (t0 + t1) / 2 >= start && (t0 + t1) / 2 <= end;
      ctx.fillStyle = inside ? (v > 0.66 ? '#FF4D8D' : '#B5427A') : (v > 0.66 ? '#5A5A74' : '#34344A');
      const bh = v * (h - 8);
      ctx.fillRect(i * bw + 0.5, h - bh, Math.max(1, bw - 1), bh);
    }
    const x0 = ((start - win0) / span) * w, x1 = ((end - win0) / span) * w;
    const sel = $('rv-tl-sel');
    sel.style.left = clamp(x0, -2, w) + 'px';
    sel.style.width = Math.max(4, clamp(x1, 0, w + 2) - clamp(x0, -2, w)) + 'px';
  }

  function sync(fromInputs) {
    start = clamp(start, 0, Math.max(0, total - MIN));
    end = clamp(end, start + MIN, Math.min(total, start + MAX));
    if (end - start < MIN) start = Math.max(0, end - MIN);
    if (!fromInputs) { $('rv-t-start').value = fmt(start); $('rv-t-end').value = fmt(end); }
    const len = end - start;
    const el = $('rv-tlen');
    el.textContent = `Length ${len.toFixed(1)} s` + (len > 60 ? ' · over 60 s, so YouTube won\'t treat it as a Short' : len > 59 ? ' · a little over 59 s' : '');
    el.classList.toggle('warn', len > 60);
    $('rv-t-save').disabled = Math.abs(start - orig.start) < 0.05 && Math.abs(end - orig.end) < 0.05;
    draw();
  }

  // ---- dragging
  function drag(handle, which) {
    handle.addEventListener('pointerdown', (e) => {
      e.preventDefault(); handle.setPointerCapture(e.pointerId);
      const box = $('rv-tl').getBoundingClientRect();
      const move = (ev) => {
        const t = win0 + clamp((ev.clientX - box.left) / box.width, 0, 1) * (win1 - win0);
        if (which === 'l') start = Math.min(t, end - MIN); else end = Math.max(t, start + MIN);
        sync(false); seek(which === 'l' ? start : Math.max(start, end - 2));
      };
      const up = () => { handle.removeEventListener('pointermove', move); handle.removeEventListener('pointerup', up); };
      handle.addEventListener('pointermove', move); handle.addEventListener('pointerup', up);
    });
    handle.addEventListener('keydown', (e) => {
      const d = e.key === 'ArrowLeft' ? -0.25 : e.key === 'ArrowRight' ? 0.25 : 0;
      if (!d) return; e.preventDefault();
      if (which === 'l') start += d; else end += d;
      sync(false);
    });
  }
  drag($('rv-h-l'), 'l'); drag($('rv-h-r'), 'r');
  $('rv-tl').addEventListener('click', (e) => {
    if (e.target.classList.contains('rv-h')) return;
    const box = $('rv-tl').getBoundingClientRect();
    seek(win0 + ((e.clientX - box.left) / box.width) * (win1 - win0));
  });

  // ---- preview of the source around the cut
  function seek(t) { try { vid.currentTime = clamp(t, 0, total || t); } catch (e) { /* not loaded yet */ } }
  function playRange() {
    seek(start); vid.play().catch(() => {});
    cancelAnimationFrame(rafLoop);
    const tick = () => {
      if (vid.paused) return;
      if (vid.currentTime >= end) { vid.pause(); seek(start); return; }
      rafLoop = requestAnimationFrame(tick);
    };
    rafLoop = requestAnimationFrame(tick);
  }
  vid.addEventListener('timeupdate', () => {
    const head = $('rv-tl-head'), span = win1 - win0 || 1;
    const x = (vid.currentTime - win0) / span;
    head.hidden = x < 0 || x > 1;
    head.style.left = (x * 100) + '%';
  });
  $('rv-t-play').addEventListener('click', playRange);

  // ---- inputs / nudges
  for (const [id, key] of [['rv-t-start', 'start'], ['rv-t-end', 'end']]) {
    $(id).addEventListener('change', () => {
      const v = parse($(id).value);
      if (!isNaN(v)) { if (key === 'start') start = v; else end = v; }
      sync(false); if (!whole) { setWindow(); draw(); }
    });
  }
  dlg.querySelectorAll('.rv-nudge button').forEach((b) => b.addEventListener('click', () => {
    const d = parseFloat(b.dataset.d);
    if (b.dataset.f === 'start') start += d; else end += d;
    sync(false); seek(b.dataset.f === 'start' ? start : Math.max(start, end - 2));
  }));
  $('rv-zoom').addEventListener('click', () => { whole = !whole; setWindow(); draw(); });
  $('rv-t-reset').addEventListener('click', () => { start = orig.start; end = orig.end; setWindow(); sync(false); seek(start); });
  window.addEventListener('resize', () => { if (dlg.open) draw(); });

  // ---- open / close / save
  function close() { vid.pause(); vid.removeAttribute('src'); vid.load(); cancelAnimationFrame(rafLoop); dlg.close(); }
  $('rv-trim-x').addEventListener('click', close);
  $('rv-t-cancel').addEventListener('click', close);
  dlg.addEventListener('cancel', () => { vid.pause(); });

  async function open(c) {
    card = c; whole = false; scores = [];
    $('rv-trim-sub').textContent = 'Analysing the original video (first time can take up to a minute for long videos)…';
    $('rv-t-save').disabled = true; $('rv-t-msg').textContent = 'The new cut keeps the same layout, captions style and title.';
    dlg.showModal();
    let j;
    try { j = await (await fetch('/clips/timeline?id=' + encodeURIComponent(c.dataset.id))).json(); } catch (e) { j = { ok: false, error: 'Could not load the timeline.' }; }
    if (!j.ok) { $('rv-trim-sub').textContent = j.error || 'Could not load the timeline.'; return; }
    total = j.duration; scores = j.scores; start = j.start; end = j.start + j.length; orig = { start, end };
    $('rv-trim-sub').textContent = `Part ${c.dataset.index}. The bars show how exciting each moment of the original video is (loud, busy, reactions).` +
      (j.virality ? ` AI score ${j.virality.score}.` : '');
    vid.src = '/clips/source?id=' + encodeURIComponent(c.dataset.id) + '#t=' + start.toFixed(2);
    setWindow(); sync(false);
    vid.addEventListener('loadedmetadata', () => seek(start), { once: true });
  }

  $('rv-t-save').addEventListener('click', async () => {
    $('rv-t-save').disabled = true;
    const c = card, s = start, len = end - start;
    close();
    await window.RV.remake(c, { start: +s.toFixed(2), duration: +len.toFixed(2) });
  });

  document.querySelectorAll('.rv-card').forEach((c) => {
    const b = c.querySelector('.rv-trim');
    if (b) b.addEventListener('click', () => open(c));
  });
})();
