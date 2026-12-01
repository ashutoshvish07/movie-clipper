// Review page: inline clip previews, search, selection, per-clip / bulk re-make with another layout,
// YouTube status per clip, copy post text. All dynamic text via textContent.
(function () {
  const $ = (id) => document.getElementById(id);
  const cards = Array.from(document.querySelectorAll('.rv-card'));
  const byId = new Map(cards.map(c => [c.dataset.id, c]));
  async function api(url, opts) {
    try { const r = await fetch(url, opts); return await r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` })); }
    catch { return { ok: false, error: "Can't reach the app. Is it still running?" }; }
  }
  const post = (url, body) => api(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
  const q = (card, role) => card.querySelector(`[data-role="${role}"]`);

  // ---- run picker + search
  $('rv-run')?.addEventListener('change', (e) => { location.href = '/results?run=' + encodeURIComponent(e.target.value); });
  const total = cards.length;
  function applyFilter() {
    const s = ($('search-input').value || '').trim().toLowerCase();
    let n = 0;
    cards.forEach(c => { const m = !s || (c.dataset.title || '').includes(s); c.classList.toggle('hidden', !m); if (m) n++; });
    $('rv-count').textContent = s ? `${n} of ${total} clips` : `${total} clips`;
    $('empty-state').classList.toggle('hidden', n !== 0);
  }
  $('search-input').addEventListener('input', applyFilter);
  $('rv-sort').addEventListener('change', () => {
    const grid = $('clip-grid'), cards = [...grid.querySelectorAll('.rv-card')];
    const byVir = $('rv-sort').value === 'vir';
    cards.sort((a, b) => byVir ? (+b.dataset.vscore - +a.dataset.vscore) || (+a.dataset.index - +b.dataset.index) : +a.dataset.index - +b.dataset.index)
      .forEach(c => grid.append(c));
  });

  // ---- one video at a time
  document.addEventListener('play', (e) => {
    if (e.target.tagName !== 'VIDEO') return;
    document.querySelectorAll('.rv-card video').forEach(v => { if (v !== e.target) v.pause(); });
  }, true);

  // ---- selection
  const selected = () => cards.filter(c => c.querySelector('.rv-cb').checked);
  function updateSel() {
    const n = selected().length;
    $('rv-selcount').textContent = `${n} selected`;
    $('rv-publish-sel').disabled = !n;
    $('rv-regen-sel').disabled = !n;
    cards.forEach(c => c.classList.toggle('is-sel', c.querySelector('.rv-cb').checked));
    const vis = cards.filter(c => !c.classList.contains('hidden'));
    $('rv-all').checked = vis.length > 0 && vis.every(c => c.querySelector('.rv-cb').checked);
  }
  cards.forEach(c => c.querySelector('.rv-cb').addEventListener('change', updateSel));
  $('rv-all').addEventListener('change', (e) => {
    cards.filter(c => !c.classList.contains('hidden')).forEach(c => { c.querySelector('.rv-cb').checked = e.target.checked; });
    updateSel();
  });
  $('rv-publish-sel').addEventListener('click', () => {
    const ids = selected().map(c => c.dataset.id);
    location.href = '/publish?sel=' + encodeURIComponent(ids.join(','));
  });

  // ---- re-make (regenerate) with another layout
  const polling = new Map();
  function setBusy(card, on, text) {
    q(card, 'busy').classList.toggle('hidden', !on);
    card.querySelector('.rv-regen').disabled = on || card.dataset.canRegen !== '1';
    card.querySelector('.rv-style-sel').disabled = on || card.dataset.canRegen !== '1';
    if (text !== undefined) q(card, 'msg').textContent = text;
  }
  async function remake(card, style, extra = {}) {
    const v = card.querySelector('video'); v.pause(); v.removeAttribute('src'); v.load();   // release the file (Windows locks it)
    setBusy(card, true, '');
    const r = await post('/clips/regenerate', { id: card.dataset.id, style, ...extra });
    if (!r.ok) { setBusy(card, false, r.error || 'Could not start.'); restoreVideo(card); return; }
    if (r.note) q(card, 'msg').textContent = r.note;
    poll(card);
  }
  function restoreVideo(card, ver) {
    const v = card.querySelector('video');
    const base = (v.dataset.base || v.getAttribute('src') || '').split('?')[0];
    if (!v.dataset.base) v.dataset.base = base;
    const src = (card.dataset.src || base);
    v.src = src.split('?')[0] + '?v=' + (ver || Date.now());
    const poster = v.getAttribute('poster');
    if (poster) v.poster = poster.split('?')[0] + '?v=' + (ver || Date.now());
  }
  function poll(card) {
    clearTimeout(polling.get(card.dataset.id));
    polling.set(card.dataset.id, setTimeout(async () => {
      const s = await api('/clips/regenerate/status?id=' + encodeURIComponent(card.dataset.id));
      if (s.state === 'queued' || s.state === 'running') {
        q(card, 'busy').querySelector('span:last-child').textContent = s.state === 'queued' ? 'Waiting for the previous clip…' : 'Re-making…';
        return poll(card);
      }
      if (s.state === 'done') {
        setBusy(card, false, `Re-made as ${s.style_label}.`);
        q(card, 'style').textContent = s.style_label;
        q(card, 'dur').textContent = Math.round(s.duration) + 's';
        if (s.start_time) q(card, 'start').textContent = s.start_time;
        card.dataset.style = s.style;
        card.querySelector('.rv-style-sel').value = s.style;
        restoreVideo(card, s.v);
      } else {
        setBusy(card, false, s.error || 'Re-making failed.');
        restoreVideo(card);
      }
    }, 2000));
  }
  window.RV = { remake: (card, extra) => remake(card, card.dataset.style || card.querySelector('.rv-style-sel').value, extra) };
  cards.forEach(c => {
    const v = c.querySelector('video');
    c.dataset.src = v.getAttribute('src');
    c.querySelector('.rv-regen').addEventListener('click', () => {
      const style = c.querySelector('.rv-style-sel').value;
      if (style === c.dataset.style && !confirm('This clip already uses that layout. Re-make it anyway?')) return;
      remake(c, style);
    });
  });
  $('rv-regen-sel').addEventListener('click', () => {
    const sel = selected().filter(c => c.dataset.canRegen === '1');
    const dlg = $('rv-regen-dlg');
    $('rv-regen-text').textContent = sel.length
      ? `${sel.length} clip(s) will be re-rendered one after another from the original video. Captions and titles stay the same.`
      : 'None of the selected clips can be re-made (their source video is gone).';
    dlg.returnValue = '';
    dlg.onclose = () => {
      if (dlg.returnValue !== 'ok' || !sel.length) return;
      const style = $('rv-regen-style').value;
      sel.forEach(c => {
        if (['split', 'facecam'].includes(style) && c.dataset.facecam !== '1') { q(c, 'msg').textContent = 'Skipped: no facecam in this video.'; return; }
        remake(c, style);
      });
    };
    dlg.showModal();
  });

  // ---- YouTube status for each clip
  async function ytStatus() {
    const j = await api('/youtube/uploads');
    if (!j.ok) return;
    const rec = new Map((j.items || []).map(i => [i.id, i]));
    cards.forEach(c => {
      const it = rec.get(c.dataset.id), b = q(c, 'yt');
      if (!it) { b.textContent = ''; b.className = 'rv-yt'; return; }
      const when = it.publish_at ? new Date(it.publish_at).toLocaleString([], { day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' }) : '';
      const label = { uploaded: 'On YouTube', scheduled: when ? `Scheduled ${when}` : 'Scheduled', uploading: 'Uploading…', failed: 'Upload failed', pending: 'Not published' }[it.status] || it.status;
      b.textContent = label; b.className = 'rv-yt ' + it.status;
    });
  }
  ytStatus();

  // ---- copy post text
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch {
      const ta = document.createElement('textarea'); ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select(); let ok = false; try { ok = document.execCommand('copy'); } catch {} ta.remove(); return ok;
    }
  }
  document.querySelectorAll('.copy-template-btn').forEach(btn => btn.addEventListener('click', async () => {
    const card = btn.closest('.rv-card');
    const ok = await copyText(card.dataset.template || '');
    q(card, 'msg').textContent = ok ? 'Post text copied.' : 'Copy failed.';
    setTimeout(() => { if (q(card, 'msg').textContent.startsWith('Post text') || q(card, 'msg').textContent === 'Copy failed.') q(card, 'msg').textContent = ''; }, 2000);
  }));
})();
