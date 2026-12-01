// YouTube publishing dashboard. All dynamic text is set with textContent (never innerHTML).
(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === 'class') n.className = v; else if (k === 'text') n.textContent = v;
      else if (k.startsWith('on')) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v);
    }
    kids.forEach(c => c && n.append(c));
    return n;
  };
  async function api(url, opts) {
    try {
      const r = await fetch(url, opts);
      const j = await r.json().catch(() => ({ ok: false, error: `Unexpected response (HTTP ${r.status}).` }));
      return j;
    } catch { return { ok: false, error: "Can't reach the app. Is it still running?" }; }
  }
  const post = (url, body) => api(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });

  function flash(msg, kind = 'info') {
    const f = $('pb-flash'); f.textContent = msg; f.className = 'pb-flash ' + kind; f.hidden = false;
    clearTimeout(flash._t); flash._t = setTimeout(() => { f.hidden = true; }, 7000);
  }

  // Stacked upload-progress toaster notifications
  const toastNodes = new Map();
  const seenStatus = new Map();
  let hasSeeded = false;
  function showToast(key, kind, head, title, subText, opts = {}) {
    const box = $('pb-toasts');
    if (!box) return;
    let card = toastNodes.get(key);
    if (card) { clearTimeout(card._t); card.remove(); }
    const sub = el('div', { class: 'pb-tcard-sub' });
    if (subText) sub.append(document.createTextNode(subText));
    if (opts.url) {
      if (subText) sub.append(document.createTextNode(' · '));
      sub.append(el('a', { href: opts.url, target: '_blank', rel: 'noopener', text: 'Open on YouTube' }));
    }
    const closeBtn = el('button', { type: 'button', class: 'pb-tcard-x', 'aria-label': 'Dismiss notification', text: '×',
      onclick: () => { clearTimeout(card._t); card.remove(); toastNodes.delete(key); } });
    card = el('div', { class: `pb-tcard ${kind}` },
      el('span', { class: 'pb-tcard-dot' }),
      el('div', { class: 'pb-tcard-body' },
        el('div', { class: 'pb-tcard-head', text: head }),
        el('div', { class: 'pb-tcard-title', title, text: title }),
        (subText || opts.url) ? sub : null),
      closeBtn);
    box.append(card);
    toastNodes.set(key, card);
    if (opts.ttl !== 0) {
      card._t = setTimeout(() => { card.remove(); toastNodes.delete(key); }, opts.ttl || 8000);
    }
  }
  function notifyUploadChanges(items) {
    for (const it of items) {
      const prev = seenStatus.get(it.id);
      const label = `${it.movie} · Part ${it.index}`;
      const schedAt = it.publish_at ? fmtDT(new Date(it.publish_at)) : '';
      if (it.status === 'uploading' && (!hasSeeded || !prev || prev.status !== 'uploading')) {
        showToast(it.id, 'uploading', 'Uploading to YouTube…', it.title, label + (schedAt ? ` · Scheduled ${schedAt}` : ''), { ttl: 0 });
      } else if (hasSeeded && prev) {
        if (it.status === 'scheduled' && it.youtube_id && prev.youtube_id !== it.youtube_id) {
          showToast(it.id, 'ok', 'Uploaded & scheduled on YouTube', it.title, schedAt ? `Goes public ${schedAt}` : label, { url: it.youtube_url, ttl: 9000 });
        } else if (it.status === 'uploaded' && it.youtube_id && prev.youtube_id !== it.youtube_id) {
          showToast(it.id, 'ok', 'Published on YouTube', it.title, label, { url: it.youtube_url, ttl: 9000 });
        } else if (it.status === 'failed' && prev.status === 'uploading') {
          showToast(it.id, 'err', 'YouTube upload failed', it.title, it.error || label, { ttl: 10000 });
        }
      }
      seenStatus.set(it.id, { status: it.status, youtube_id: it.youtube_id || null });
    }
    hasSeeded = true;
  }

  const FLASH = {
    connected: ['YouTube channel connected.', 'ok'],
    denied: ['Google sign-in was cancelled. Nothing was connected.', 'warn'],
    badstate: ['That sign-in link expired. Please click Connect again.', 'warn'],
    exchange: ['Google rejected the sign-in. Check the Client ID/Secret and the redirect URI, then try again.', 'err'],
    scope: ['Permission to upload videos was not granted. Connect again and tick the upload permission.', 'err'],
    nochannel: ['That Google account has no YouTube channel. Create one at youtube.com, then connect again.', 'err'],
    nocreds: ['Add your Google Client ID and Secret first.', 'warn'],
  };
  const qs = new URLSearchParams(location.search);
  if (qs.get('yt') && FLASH[qs.get('yt')]) { flash(...FLASH[qs.get('yt')]); history.replaceState({}, '', '/publish'); }

  let status = null;

  // ---------------------------------------------------------------- connection
  function renderConn() {
    const body = $('pb-conn-body'), actions = $('pb-conn-actions');
    body.replaceChildren(); actions.replaceChildren();
    if (!status.configured) {
      body.append(
        el('h2', { text: 'Connect YouTube' }),
        el('p', { class: 'pb-muted', text: 'Create an OAuth client in Google Cloud Console (type: Web application, YouTube Data API v3 enabled), add the redirect URI below, then paste its ID and secret.' }),
        el('code', { class: 'pb-code', text: status.redirect_uri }),
      );
      const id = el('input', { type: 'text', placeholder: 'Client ID (…apps.googleusercontent.com)', 'aria-label': 'Client ID', autocomplete: 'off' });
      const sec = el('input', { type: 'password', placeholder: 'Client secret', 'aria-label': 'Client secret', autocomplete: 'off' });
      const save = el('button', { class: 'pb-btn primary', text: 'Save credentials', onclick: async () => {
        const j = await post('/youtube/credentials', { client_id: id.value, client_secret: sec.value });
        if (!j.ok) return flash(j.error || 'Could not save.', 'err');
        sec.value = ''; await load(); flash('Saved. Now connect your channel.', 'ok');
      } });
      actions.append(el('div', { class: 'pb-cred' }, id, sec, save));
    } else if (!status.connected) {
      body.append(
        el('h2', { text: status.revoked ? 'YouTube access was revoked' : 'No channel connected' }),
        el('p', { class: 'pb-muted', text: status.revoked ? 'Google access expired or was removed. Reconnect to resume uploading.' : 'Connect the channel where finished clips should be published. Only upload permission and read-only channel info are requested.' }),
      );
      actions.append(el('a', { class: 'pb-btn primary', href: '/youtube/connect', text: 'Connect YouTube channel' }));
    } else {
      const ch = status.channel || {};
      const avatar = ch.thumbnail ? el('img', { class: 'pb-avatar', src: ch.thumbnail, alt: '', referrerpolicy: 'no-referrer' }) : el('span', { class: 'pb-avatar' });
      body.append(el('div', { class: 'pb-chan' }, avatar,
        el('div', {}, el('h2', { text: ch.title || 'Your channel' }),
          el('p', { class: 'pb-muted' }, el('span', { class: 'pb-dot' }), ` Connected${ch.handle ? ' · ' + ch.handle : ''}`))));
      actions.append(el('button', { class: 'pb-btn danger', text: 'Disconnect', onclick: async () => {
        if (!confirm('Disconnect this YouTube channel? Queued uploads will stop until you reconnect.')) return;
        await post('/youtube/disconnect'); await load(); flash('Channel disconnected.', 'info');
      } }));
    }
  }

  // ---------------------------------------------------------------- settings
  function fillSettings() {
    const f = $('pb-form'), s = status.settings;
    for (const [k, v] of Object.entries(s)) {
      const inp = f.elements[k]; if (!inp) continue;
      if (inp.type === 'checkbox') inp.checked = !!v;
      else if (k === 'schedule_first') inp.value = v ? toLocalInput(v) : '';
      else inp.value = v;
    }
  }
  function toLocalInput(iso) {
    const d = new Date(iso); if (isNaN(d)) return '';
    const p = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  $('pb-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const f = e.target, body = {};
    for (const inp of f.elements) {
      if (!inp.name) continue;
      if (inp.type === 'checkbox') body[inp.name] = inp.checked;
      else if (inp.name === 'schedule_first') body[inp.name] = inp.value ? new Date(inp.value).toISOString() : '';
      else body[inp.name] = inp.value;
    }
    const j = await post('/youtube/settings', body);
    $('pb-set-msg').textContent = j.ok ? 'Saved ✓' : (j.error || 'Could not save');
    if (j.ok) {
      status.settings = j.settings; fillSettings();
      $('pb-settings-dlg').close();
      flash('Settings saved.' + (j.updated ? ` Credit and text refreshed on ${j.updated} waiting clip${j.updated === 1 ? '' : 's'}.` : ''), 'ok');
      refresh();
    }
    setTimeout(() => { $('pb-set-msg').textContent = ''; }, 3000);
  });
  $('pb-settings-open').addEventListener('click', async () => {
    fillSettings();
    $('pb-settings-dlg').showModal();
    try {
      const c = (await api('/source/credit')).credit || {};
      $('pb-credit-auto').textContent = c.name || c.handle
        ? `Detected from your latest YouTube link: ${[c.name, c.handle].filter(Boolean).join(' · ')}`
        : 'Detected from your latest YouTube link: nothing yet. Load a YouTube link, or fill the fields below.';
    } catch (e) { /* ignore */ }
  });
  $('pb-set-cancel').addEventListener('click', () => $('pb-settings-dlg').close());
  $('pb-set-x').addEventListener('click', () => $('pb-settings-dlg').close());
  $('pb-settings-dlg').addEventListener('click', (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });

  // ---------------------------------------------------------------- stats + table
  const STAT_DEFS = [['total', 'Generated clips'], ['pending', 'Pending'], ['uploading', 'Uploading'],
    ['uploaded', 'Uploaded'], ['scheduled', 'Scheduled'], ['failed', 'Failed']];
  function renderStats(s) {
    $('pb-stats').replaceChildren(...STAT_DEFS.map(([k, label]) =>
      el('div', { class: 'pb-stat ' + k }, el('b', { text: String(s[k] || 0) }), el('span', { text: label }))));
  }
  const fmtDate = (t) => t ? new Date(t * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '—';

  // Static, trusted SVG path data (no user content).
  const ICONS = {
    upload: '<path d="M12 16V4M7 9l5-5 5 5M4 20h16"/>',
    retry: '<path d="M20 12a8 8 0 1 1-2.5-5.8M20 4v5h-5"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    play: '<path d="M8 5v14l11-7z"/>',
    trash: '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>',
    yt: '<rect x="2.5" y="5.5" width="19" height="13" rx="4"/><path d="M10 9.5v5l4.5-2.5z" fill="currentColor"/>',
    ext: '<path d="M14 4h6v6M20 4l-9 9M18 14v5H5V6h5"/>',
    edit: '<path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/>',
  };
  function icon(name) {
    const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    s.setAttribute('viewBox', '0 0 24 24'); s.setAttribute('fill', 'none'); s.setAttribute('stroke', 'currentColor');
    s.setAttribute('stroke-width', '2'); s.setAttribute('stroke-linecap', 'round'); s.setAttribute('stroke-linejoin', 'round');
    s.setAttribute('aria-hidden', 'true'); s.innerHTML = ICONS[name]; return s;
  }
  function iconBtn(name, tip, cls, onclick) {
    const b = el('button', { type: 'button', class: 'pb-ic ' + (cls || ''), 'data-tip': tip, 'aria-label': tip, onclick });
    b.append(icon(name)); return b;
  }
  // One floating tooltip (the table scrolls, so a CSS-only tooltip would be clipped).
  const tip = el('div', { class: 'pb-tip', role: 'tooltip', hidden: '' }); document.body.append(tip);
  function showTip(t) {
    tip.textContent = t.dataset.tip; tip.hidden = false;
    const r = t.getBoundingClientRect(), w = tip.offsetWidth;
    tip.style.left = Math.max(6, Math.min(innerWidth - w - 6, r.left + r.width / 2 - w / 2)) + 'px';
    tip.style.top = (r.top >= 40 ? r.top - tip.offsetHeight - 8 : r.bottom + 8) + 'px';
  }
  document.addEventListener('mouseover', (e) => { const t = e.target.closest && e.target.closest('[data-tip]'); if (t) showTip(t); });
  document.addEventListener('mouseout', (e) => { if (e.target.closest && e.target.closest('[data-tip]')) tip.hidden = true; });
  document.addEventListener('focusin', (e) => { const t = e.target.closest && e.target.closest('[data-tip]'); if (t) showTip(t); });
  document.addEventListener('focusout', () => { tip.hidden = true; });
  document.addEventListener('scroll', () => { tip.hidden = true; }, true);

  // ---- pagination (client side)
  let quota = null;
  let allItems = [], page = 1, pageMode = 'auto';   // 'auto' = as many rows as fit the screen (5-12)
  try { const ps = localStorage.getItem('pbPageSize'); if (['auto', '10', '12', '25', '50', '100'].includes(ps)) pageMode = ps; } catch (e) { /* ignore */ }
  $('pg-size').value = pageMode;
  const ROW_H = 50;
  function rowsPerPage() {
    if (pageMode !== 'auto') return +pageMode;
    const w = $('pb-wrap'), th = w.querySelector('thead');
    const room = w.clientHeight - (th ? th.offsetHeight : 36);
    return Math.max(5, Math.min(12, Math.floor(room / ROW_H) || 5));
  }
  let lastRows = 0;
  window.addEventListener('resize', () => { clearTimeout(window.__pbR); window.__pbR = setTimeout(() => { if (pageMode === 'auto' && rowsPerPage() !== lastRows) renderRows(allItems); }, 150); });

  const fmtDT = (d) => `${d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })}, ${d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' })}`;
  const dOpts = { day: 'numeric', month: 'short', year: 'numeric' }, tOpts = { hour: 'numeric', minute: '2-digit' };
  // ---- row selection (also pre-filled from /publish?sel=id1,id2 sent by the review page)
  const sel = new Set((new URLSearchParams(location.search).get('sel') || '').split(',').filter(Boolean));
  if (sel.size) history.replaceState({}, '', '/publish');
  const waiting = (it) => !it.youtube_id && (['pending', 'failed'].includes(it.status) || it.queued);
  const canQueue = (it) => waiting(it) && (!it.review_required || it.review_ready);
  function renderSel() {
    const n = sel.size;
    $('pb-selbar').hidden = !n;
    $('pb-sel-n').textContent = `${n} selected`;
    const rows = [...document.querySelectorAll('#pb-rows .pb-cb')];
    $('pb-sel-all').checked = rows.length > 0 && rows.every(c => c.checked);
    $('pb-sel-all').indeterminate = !$('pb-sel-all').checked && rows.some(c => c.checked);
  }
  $('pb-sel-all').addEventListener('change', (e) => {
    document.querySelectorAll('#pb-rows .pb-cb').forEach(c => { c.checked = e.target.checked; c.checked ? sel.add(c.dataset.id) : sel.delete(c.dataset.id); });
    renderSel();
  });
  $('pb-sel-clear').addEventListener('click', () => { sel.clear(); document.querySelectorAll('#pb-rows .pb-cb').forEach(c => { c.checked = false; }); renderSel(); });
  async function selectedItems() {
    const j = await api('/youtube/uploads');
    return (j.items || []).filter(i => sel.has(i.id));
  }
  $('pb-sel-publish').addEventListener('click', async () => {
    if (!status.connected) return flash('Connect your YouTube channel first.', 'warn');
    const items = (await selectedItems()).filter(canQueue);
    if (!items.length) return flash('No selected clips are ready to publish. Review pending Shorts first.', 'warn');
    const priv = status.settings.privacy;
    if (!confirm(`Publish ${items.length} clip(s) now as ${priv}? They upload one by one within your daily limit.`)) return;
    let ok = 0, err = '';
    for (const it of items) {
      const r = await post(`/youtube/uploads/${encodeURI(it.id)}/publish`, { privacy: priv });
      if (r.ok) ok++; else err = r.error || err;
    }
    flash(`Queued ${ok} of ${items.length} clip(s) for upload.` + (err ? ' ' + err : ''), err ? 'warn' : 'ok');
    sel.clear(); refresh();
  });
  $('pb-sel-schedule').addEventListener('click', async () => {
    if (!status.connected) return flash('Connect your YouTube channel first.', 'warn');
    const items = (await selectedItems()).filter(canQueue);
    if (!items.length) return flash('No selected clips are ready to schedule. Review pending Shorts first.', 'warn');
    openBulk(items, true);
  });
  $('pb-sel-delete').addEventListener('click', async () => {
    const items = (await selectedItems()).filter(i => i.status !== 'uploading');
    if (!items.length) return flash('Nothing to delete (clips that are uploading are skipped).', 'warn');
    const dlg = $('pb-del-dlg');
    $('pb-del-title').textContent = `${items.length} clip${items.length > 1 ? 's' : ''}`;
    $('pb-del-body').textContent = "This permanently deletes these clips' video files, thumbnails and details from this computer. Copies already on YouTube stay online. It can't be undone.";
    dlg.returnValue = '';
    dlg.onclose = async () => {
      if (dlg.returnValue !== 'ok') return;
      let ok = 0, err = '';
      for (const it of items) { const r = await post(`/youtube/uploads/${encodeURI(it.id)}/delete`); if (r.ok) ok++; else err = r.error || err; }
      flash(`Deleted ${ok} of ${items.length} clip(s).` + (err ? ' ' + err : ''), err ? 'warn' : 'ok');
      sel.clear(); refresh();
    };
    dlg.showModal();
  });

  function renderRows(items) {
    allItems = items;
    const pageSize = lastRows = rowsPerPage();
    const pages = Math.max(1, Math.ceil(items.length / pageSize));
    page = Math.min(Math.max(1, page), pages);
    const start = (page - 1) * pageSize, slice = items.slice(start, start + pageSize);
    const body = $('pb-rows'); body.replaceChildren();
    renderPager(items.length, start, slice.length, pages);
    if (!items.length) { body.append(el('tr', {}, el('td', { colspan: 8, class: 'pb-empty', text: 'No clips match. Generate some clips, or clear the filters.' }))); return; }
    for (const it of slice) {
      const prev = el('button', { class: 'pb-thumb', 'aria-label': 'Preview ' + it.title, onclick: () => preview(it) },
        el('img', { src: it.thumb_url, alt: '', loading: 'lazy' }));
      const sched = it.status === 'scheduled' ? it.publish_at : (it.status === 'pending' || it.status === 'failed' ? it.req_publish_at : null);
      const sd = sched ? new Date(sched) : null, ok = sd && !isNaN(sd);
      const dateCell = el('td', { class: 'pb-nowrap' }, ok ? el('span', { class: 'pb-time', title: fmtDT(sd), text: fmtDT(sd) }) : el('span', { class: 'pb-muted', text: '—' }));
      const stBadge = el('span', { class: 'pb-badge ' + it.status, text: it.status[0].toUpperCase() + it.status.slice(1) });
      const stCell = el('td', {}, stBadge);
      const note = it.error ? [it.error, 'err'] : (waiting(it) && it.review_required && !it.review_ready) ? ['Review and permission required', ''] :
        !it.is_short ? ['Not a Short (over 60 s or landscape)', ''] :
        (it.status === 'pending' && !it.approved) ? ['Not queued yet', ''] : it.queued ? [(status.paused_until) ? `Paused: YouTube's channel upload limit was reached. Resumes ${new Date(status.paused_until * 1000).toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' })}. Verify the channel at youtube.com/verify to raise it.` : (quota && quota.used >= quota.max) ? `Daily upload limit reached (${quota.used}/${quota.max}). Resumes ${new Date(quota.resets_at * 1000).toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' })}` : 'Uploading soon, goes public at the set time', ''] :
        (it.status === 'uploaded' && it.publishing && it.publishing !== '—') ? [it.publishing, ''] : null;
      if (note) stCell.append(el('span', { class: 'pb-cell-sub ' + note[1], title: note[0], text: note[0] }));
      const link = it.youtube_url ? iconBtn('yt', 'Open on YouTube', 'yt', () => window.open(it.youtube_url, '_blank', 'noopener')) : el('span', { class: 'pb-muted', text: '—' });
      const actions = el('div', { class: 'pb-actions' });
      const canPublish = canQueue(it);
      if (waiting(it) && it.review_required && !it.review_ready) {
        actions.append(el('button', { type: 'button', class: 'pb-btn primary', text: 'Review', onclick: () => reviewShort(it) }));
      }
      if (canPublish) {
        const lbl = it.status === 'failed' ? 'Retry upload' : (it.approved ? 'Upload now' : 'Publish now');
        actions.append(iconBtn(it.status === 'failed' ? 'retry' : 'upload', lbl, 'primary', () => it.status === 'failed' ? retry(it) : publish(it, 'now')));
        actions.append(iconBtn('clock', it.req_publish_at ? 'Change schedule' : 'Schedule', '', () => publish(it, 'later')));
      }
      if (it.status !== 'uploading') actions.append(iconBtn('edit', 'Edit title & metadata', '', () => editMeta(it)));
      actions.append(iconBtn('play', 'Preview', '', () => preview(it)));
      if (it.status !== 'uploading') actions.append(iconBtn('trash', 'Delete', 'danger', () => del(it)));
      const cb = el('input', { type: 'checkbox', class: 'pb-cb', 'data-id': it.id, 'aria-label': 'Select ' + it.title,
        onchange: (e) => { e.target.checked ? sel.add(it.id) : sel.delete(it.id); e.target.closest('tr').classList.toggle('is-sel', e.target.checked); renderSel(); } });
      cb.checked = sel.has(it.id);
      const titleNode = el('div', { class: 'pb-title' + (it.status !== 'uploading' ? ' pb-title-link' : ''), title: it.title, text: it.title });
      if (it.status !== 'uploading') titleNode.addEventListener('click', () => editMeta(it));
      body.append(el('tr', { class: cb.checked ? 'is-sel' : '' },
        el('td', {}, cb),
        el('td', {}, prev),
        el('td', { class: 'pb-titlecell' }, titleNode, el('div', { class: 'pb-muted', text: `${it.movie} · Part ${it.index}` })),
        el('td', { class: 'pb-nowrap pb-muted2', text: it.generated_at ? fmtDT(new Date(it.generated_at * 1000)) : '—' }),
        stCell, dateCell, el('td', {}, link), el('td', {}, actions)));
    }
    renderSel();
  }

  function renderPager(total, start, shown, pages) {
    $('pg-info').textContent = total ? `Showing ${start + 1}–${start + shown} of ${total}` : 'No clips';
    const nav = $('pg-nav'); nav.replaceChildren();
    if (pages <= 1) return;
    const btn = (label, p, opts = {}) => el('button', { type: 'button', class: 'pb-pg' + (opts.active ? ' active' : ''), text: label,
      'aria-label': opts.aria || ('Page ' + label), ...(opts.disabled ? { disabled: '' } : {}), ...(opts.active ? { 'aria-current': 'page' } : {}),
      onclick: () => { page = p; renderRows(allItems); } });
    nav.append(btn('‹', page - 1, { disabled: page === 1, aria: 'Previous page' }));
    const show = new Set([1, pages, page - 1, page, page + 1]);
    let last = 0;
    for (let p = 1; p <= pages; p++) {
      if (!show.has(p)) continue;
      if (p - last > 1) nav.append(el('span', { class: 'pb-dots', text: '…' }));
      nav.append(btn(String(p), p, { active: p === page })); last = p;
    }
    nav.append(btn('›', page + 1, { disabled: page === pages, aria: 'Next page' }));
  }
  $('pg-size').addEventListener('change', () => {
    pageMode = $('pg-size').value; page = 1;
    try { localStorage.setItem('pbPageSize', pageMode); } catch (e) { /* ignore */ }
    renderRows(allItems);
  });

  function preview(it) {
    if (it.files_removed) return flash('The video file was removed to save disk space. It is on YouTube' + (it.youtube_url ? ': ' + it.youtube_url : '.'), 'warn');
    const v = $('pb-video'); v.src = it.video_url; $('pb-preview').showModal(); v.play().catch(() => {}); }
  $('pb-pv-x').addEventListener('click', () => $('pb-preview').close());
  $('pb-preview').addEventListener('click', (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });
  $('pb-preview').addEventListener('close', () => { const v = $('pb-video'); v.pause(); v.removeAttribute('src'); v.load(); });

  // ---------------------------------------------------------------- scheduling helpers
  // Typical good windows for Shorts (midday, early evening, night). General guidance, not a guarantee:
  // YouTube Studio > Analytics > Audience shows when YOUR viewers are online.
  const PRESET_TIMES = [['12:30', 'Lunch break'], ['18:30', 'After work/school'], ['21:00', 'Prime time']];
  const pad = (n) => String(n).padStart(2, '0');
  const toInput = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  function nextSlots(count, times = PRESET_TIMES.map(t => t[0]), startDay = 0) {
    const out = [], now = Date.now() + 20 * 60000;
    for (let day = startDay; out.length < count && day < 400; day++) {
      for (const t of times) {
        const [h, m] = t.split(':').map(Number);
        const d = new Date(); d.setDate(d.getDate() + day); d.setHours(h, m, 0, 0);
        if (d.getTime() > now) out.push(d);
        if (out.length >= count) break;
      }
    }
    return out;
  }
  const dayLabel = (d) => d.toLocaleString([], { weekday: 'short', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' });

  let pd = { mode: 'now', when: null };
  function setMode(mode) {
    pd.mode = mode;
    document.querySelectorAll('#pb-publish-form .pb-seg button').forEach(b => b.classList.toggle('active', b.dataset.mode === mode));
    $('pb-now-box').hidden = mode !== 'now'; $('pb-later-box').hidden = mode !== 'later';
    $('pb-pd-ok').textContent = mode === 'now' ? 'Publish' : 'Schedule';
  }
  document.querySelectorAll('#pb-publish-form .pb-seg button').forEach(b => b.addEventListener('click', () => setMode(b.dataset.mode)));
  $('pb-when').addEventListener('input', () => { pd.when = $('pb-when').value ? new Date($('pb-when').value) : null; markSlots(); });
  function markSlots() {
    document.querySelectorAll('#pb-slots button').forEach(b => b.classList.toggle('active', pd.when && +b.dataset.t === +pd.when));
  }

  // Retry a failed upload straight away, keeping its original schedule (no dialog). Falls back to the dialog
  // only when the old time has already passed, so the user can pick a new one.
  async function retry(it) {
    if (!status.connected) return flash('Connect your YouTube channel first.', 'warn');
    const when = it.req_publish_at ? new Date(it.req_publish_at) : null;
    if (when && !isNaN(when) && when.getTime() < Date.now() + 11 * 60000) return publish(it, 'later');
    const j = await post(`/youtube/uploads/${encodeURI(it.id)}/publish`, when ? { publish_at: when.toISOString() } : { privacy: status.settings.privacy });
    if (!j.ok) flash(j.error || 'Could not retry the upload.', 'err');
    else flash(when ? `Retrying. It will go public on ${fmtDT(when)}.` : 'Retrying. It uploads when the daily limit and gap allow.', 'ok');
    refresh();
  }

  function publish(it, mode = 'now') {
    if (!status.connected) return flash('Connect your YouTube channel first.', 'warn');
    const dlg = $('pb-publish-dlg'), sel = $('pb-publish-privacy');
    sel.value = status.settings.privacy;
    $('pb-pd-title').textContent = it.title.length > 60 ? it.title.slice(0, 57) + '…' : it.title;
    const slots = nextSlots(6);
    pd.when = slots[0];
    $('pb-when').value = toInput(pd.when);
    $('pb-slots').replaceChildren(...slots.map(d => el('button', { type: 'button', class: 'pb-chip', 'data-t': String(+d), text: dayLabel(d),
      onclick: () => { pd.when = d; $('pb-when').value = toInput(d); markSlots(); } })));
    markSlots(); setMode(mode);
    dlg.returnValue = '';
    dlg.onclose = async () => {
      if (dlg.returnValue !== 'ok') return;
      const body = pd.mode === 'later' ? { publish_at: pd.when && pd.when.toISOString() } : { privacy: sel.value };
      const j = await post(`/youtube/uploads/${encodeURI(it.id)}/publish`, body);
      if (!j.ok) flash(j.error || 'Could not start the upload.', 'err');
      else flash(pd.mode === 'later' ? `Scheduled for ${dayLabel(pd.when)}. It uploads soon and goes public then.` : 'Queued. It uploads when the daily limit and gap allow.', 'ok');
      refresh();
    };
    dlg.showModal();
  }

  // ---------------------------------------------------------------- bulk schedule
  // Six posts a day by default (matches the ~6 uploads/day YouTube API quota).
  const BULK_TIMES = [['08:00', 'Morning'], ['10:30', 'Mid-morning'], ['12:30', 'Lunch break'], ['15:30', 'Afternoon'],
    ['18:30', 'After work/school'], ['21:00', 'Prime time'], ['07:00', 'Early bird'], ['14:00', 'Early afternoon'], ['23:00', 'Late night']];
  const DEFAULT_BULK = ['08:00', '10:30', '12:30', '15:30', '18:30', '21:00'];
  let bulkItems = [], bulkBusy = new Set(), bulkLast = 0;
  let bulkTimes = new Set(DEFAULT_BULK);
  try {
    const saved = JSON.parse(localStorage.getItem('pbBulkTimes') || 'null');
    if (Array.isArray(saved) && saved.length && saved.every(t => /^\d\d:\d\d$/.test(t))) bulkTimes = new Set(saved);
  } catch (e) { /* ignore */ }
  const minKey = (d) => Math.floor(+d / 60000);
  function bulkPlan() {
    const times = [...bulkTimes].sort();
    if (!times.length || !bulkItems.length) return [];
    // Skip slots that already hold a scheduled clip, so new clips continue after the old ones.
    const v = $('pb-bulk-start').value;
    const after = v === 'after' ? bulkLast : 0;
    const all = nextSlots(bulkItems.length + bulkBusy.size, times, v === 'after' ? 0 : +v).filter(d => !bulkBusy.has(minKey(d)) && +d > after);
    return bulkItems.map((it, i) => ({ it, at: all[i] })).filter(x => x.at);
  }
  function renderBulkTimes() {
    const labels = Object.fromEntries(BULK_TIMES);
    const all = [...new Set([...BULK_TIMES.map(t => t[0]), ...bulkTimes])].sort();
    $('pb-bulk-times').replaceChildren(...all.map(t => el('button', { type: 'button', class: 'pb-chip' + (bulkTimes.has(t) ? ' active' : ''),
      text: labels[t] ? `${t} · ${labels[t]}` : t,
      onclick: () => { bulkTimes.has(t) ? bulkTimes.delete(t) : bulkTimes.add(t); renderBulkTimes(); renderBulk(); } })));
  }
  function renderBulk() {
    const plan = bulkPlan();
    const days = new Set(plan.map(p => p.at.toDateString())).size;
    const per = bulkTimes.size;
    try { localStorage.setItem('pbBulkTimes', JSON.stringify([...bulkTimes])); } catch (e) { /* ignore */ }
    $('pb-bulk-per').textContent = `${per} per day`;
    $('pb-bulk-summary').textContent = plan.length
      ? `${plan.length} clip${plan.length > 1 ? 's' : ''} over ${days} day${days > 1 ? 's' : ''} (${per} per day), first ${dayLabel(plan[0].at)}, last ${dayLabel(plan[plan.length - 1].at)}.`
        + (bulkBusy.size ? ` Slots already taken by scheduled clips (${bulkBusy.size}) are skipped.` : '')
        + (per > 6 ? ' Note: YouTube allows roughly 6 uploads a day, so more than 6 per day may be delayed.' : '')
      : (bulkItems.length ? 'Pick at least one time.' : 'No waiting clips to schedule.');
    $('pb-bulk-ok').disabled = !plan.length;
  }
  $('pb-bulk-add').addEventListener('click', () => {
    const v = $('pb-bulk-custom').value;
    if (!/^\d\d:\d\d$/.test(v)) return;
    bulkTimes.add(v); $('pb-bulk-custom').value = ''; renderBulkTimes(); renderBulk();
  });
  $('pb-bulk-reset').addEventListener('click', () => { bulkTimes = new Set(DEFAULT_BULK); renderBulkTimes(); renderBulk(); });
  $('pb-bulk-open').addEventListener('click', () => {
    if (!status.connected) return flash('Connect your YouTube channel first.', 'warn');
    openBulk(null, false);
  });
  async function openBulk(only, fromSelection) {
    const j = await api('/youtube/uploads');
    const items = j.items || [];
    const onlyIds = only ? new Set(only.map(i => i.id)) : null;
    bulkItems = items.filter(i => canQueue(i) && (onlyIds ? onlyIds.has(i.id) : !i.req_publish_at))
      .sort((a, b) => (a.movie > b.movie ? 1 : a.movie < b.movie ? -1 : a.index - b.index));
    bulkBusy = new Set(items.filter(i => (i.req_publish_at || i.publish_at) && !(onlyIds && onlyIds.has(i.id)))
      .map(i => { const d = new Date(i.req_publish_at || i.publish_at); return minKey(d); }));
    bulkLast = Math.max(0, ...items.filter(i => (i.req_publish_at || i.publish_at) && !(onlyIds && onlyIds.has(i.id)))
      .map(i => +new Date(i.req_publish_at || i.publish_at)).filter(n => n > Date.now()));
    const opt = $('pb-opt-after'), st = $('pb-bulk-start');
    opt.hidden = !bulkLast; opt.disabled = !bulkLast;
    opt.textContent = bulkLast ? `After my last scheduled clip (${dayLabel(new Date(bulkLast))})` : 'After my last scheduled clip';
    st.value = bulkLast ? 'after' : '0';
    document.querySelector('#pb-bulk-dlg h3').textContent = fromSelection ? `Schedule ${bulkItems.length} selected clip${bulkItems.length === 1 ? '' : 's'}` : 'Schedule eligible clips';
    renderBulkTimes();
    renderBulk();
    const dlg = $('pb-bulk-dlg'); dlg.returnValue = '';
    dlg.onclose = async () => {
      if (dlg.returnValue !== 'ok') return;
      const plan = bulkPlan();
      const r = await post('/youtube/schedule', { items: plan.map(p => ({ id: p.it.id, publish_at: p.at.toISOString() })) });
      if (!r.ok) flash(r.error || 'Could not schedule.', 'err');
      else flash(`Scheduled ${r.scheduled} clip${r.scheduled === 1 ? '' : 's'}${r.skipped ? ` (${r.skipped} skipped)` : ''}.`
        + (r.blocked?.[0] ? ' ' + r.blocked[0].error : ''), r.skipped ? 'warn' : 'ok');
      if (r.moved) setTimeout(() => flash(`${r.moved} clip${r.moved === 1 ? ' was' : 's were'} moved to later slots so nothing misses its time.`, 'ok'), 400);
      if (r.quota && r.quota.late) setTimeout(() => flash(`${r.quota.late} clip${r.quota.late === 1 ? '' : 's'} may miss the set time: YouTube allows about ${r.quota.max} uploads a day (resets ${new Date(r.quota.resets_at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}). Move those to later dates.`, 'warn'), 600);
      if (fromSelection) sel.clear();
      refresh();
    };
    dlg.showModal();
  }
  $('pb-bulk-start').addEventListener('change', renderBulk);

  const reviewDialog = $('pb-review-dlg');
  let reviewItem = null, reviewRevision = '';
  async function reviewShort(it) {
    const form = $('pb-review-form'), save = $('pb-review-save'), message = $('pb-review-message');
    form.reset();
    reviewItem = it;
    reviewRevision = '';
    save.disabled = true;
    $('pb-review-score').textContent = '';
    $('pb-review-title').textContent = '';
    $('pb-review-description').textContent = '';
    message.textContent = 'Loading current clip…';
    reviewDialog.showModal();
    const data = await api(`/youtube/uploads/${encodeURI(it.id)}/review`);
    if (!reviewDialog.open || reviewItem !== it) return;
    if (!data.ok) { message.textContent = data.error || 'Review is unavailable.'; return; }
    reviewRevision = data.revision;
    $('pb-review-video').src = data.video_url;
    $('pb-review-title').textContent = data.title;
    $('pb-review-description').textContent = data.description;
    const labels = { hook: 'Hook', entertainment: 'Entertainment', pacing: 'Pacing', originality: 'Originality', replay: 'Replay' };
    $('pb-review-score').textContent = Object.entries(data.score.components || {}).map(([key, value]) => `${labels[key]} ${value}/100`).join(' · ');
    message.textContent = '';
    save.disabled = false;
  }
  $('pb-review-basis').addEventListener('change', (e) => { $('pb-review-reference').required = e.target.value !== 'owned'; });
  $('pb-review-cancel').addEventListener('click', () => reviewDialog.close());
  reviewDialog.addEventListener('close', () => {
    reviewItem = null;
    const video = $('pb-review-video');
    video.removeAttribute('src');
    video.load();
    $('pb-review-reference').required = false;
  });
  $('pb-review-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!reviewItem || !reviewRevision) return;
    const save = $('pb-review-save'), message = $('pb-review-message');
    const item = reviewItem;
    save.disabled = true;
    message.textContent = 'Checking for duplicate footage…';
    const result = await post(`/youtube/uploads/${encodeURI(item.id)}/review`, {
      revision: reviewRevision, reviewed: $('pb-review-checked').checked, basis: $('pb-review-basis').value,
      reference: $('pb-review-reference').value,
    });
    if (reviewItem !== item) { refresh(); return; }
    save.disabled = false;
    if (!result.ok) { message.textContent = result.error || 'Could not approve the Short.'; return; }
    reviewDialog.close();
    flash(result.queued ? 'Reviewed Short queued for YouTube.' : 'Short approved. You can publish or schedule it now.', 'ok');
    refresh();
  });

  // ---------------------------------------------------------------- insights
  const DIM_LABELS = { layout: 'Layout', length: 'Length', ai_score: 'AI score', posting_time: 'Posting time', viewers_pick: 'Comment-picked moments', title_style: 'Title style' };
  function renderInsights(d) {
    const body = $('pb-ins-body'); body.replaceChildren();
    if (!d.count) {
      body.append(el('p', { class: 'pb-muted pb-wide', text: 'No published videos with statistics yet. Once your Shorts are public, press “Refresh from YouTube”.' }));
      return;
    }
    if (!status.can_analytics) {
      body.append(el('section', { class: 'pb-sec pb-wide pb-itips' }, el('h4', { text: 'See how long people watch' }),
        el('p', { text: 'Views alone don\'t show whether people stay. Allow YouTube Analytics to see the average % watched per Short; the title generator then learns from it.' }),
        el('button', { type: 'button', class: 'pb-btn primary', text: 'Allow analytics', onclick: () => { if (confirm('You will be sent to Google to approve "View YouTube Analytics", then come back here.\n\nContinue?')) location.href = '/youtube/connect'; } })));
    } else if (d.median_pct != null) {
      body.append(el('p', { class: 'pb-muted pb-wide', text: `Average % watched across your Shorts: ${d.median_pct}%. Bars below show views per day; the last number on each row is the % watched.` }));
    }
    const metrics = [[d.count, 'published Shorts'], [d.total_views.toLocaleString(), 'total views']];
    if (d.engaged_views != null) metrics.push([d.engaged_views.toLocaleString(), 'engaged views']);
    if (d.median_pct != null) metrics.push([`${d.median_pct}%`, 'median average viewed']);
    if (d.median_seconds != null) metrics.push([`${d.median_seconds} s`, 'median watch duration']);
    if (d.first_second_pct != null) metrics.push([`${d.first_second_pct}%`, 'watch ratio at 1 second']);
    if (d.shares != null) metrics.push([d.shares.toLocaleString(), 'shares']);
    const sum = el('section', { class: 'pb-sec pb-wide' }, el('h4', { text: 'Overview' }),
      el('div', { class: 'pb-ikpis' },
        ...metrics
          .map(([v, l]) => el('div', { class: 'pb-ikpi' }, el('b', { text: String(v) }), el('span', { text: l })))));
    body.append(sum);
    if (d.tips.length) body.append(el('section', { class: 'pb-sec pb-wide pb-itips' }, el('h4', { text: 'What stands out' }), ...d.tips.map((t) => el('p', { text: '• ' + t }))));
    body.append(el('p', { class: 'pb-muted pb-wide', text: d.enough
      ? 'Based on views per day since each Short went public. Treat differences as hints, not proof.'
      : `Only ${d.count} published Short${d.count === 1 ? '' : 's'} so far. Patterns become meaningful at around 8 or more, so treat this as a first look.` }));
    for (const [k, groups] of Object.entries(d.dims)) {
      if (!groups.length) continue;
      const max = Math.max(...groups.map((g) => g.median_vpd), 0.1);
      body.append(el('section', { class: 'pb-sec' }, el('h4', { text: DIM_LABELS[k] || k }),
        ...groups.map((g) => el('div', { class: 'pb-ibar' },
          el('span', { class: 'pb-ibar-n', text: g.name }),
          el('span', { class: 'pb-ibar-t' }, el('i', { style: { width: Math.max(3, (g.median_vpd / max) * 100) + '%' } })),
          el('span', { class: 'pb-ibar-v', title: `${g.n} video(s), median ${g.median_views} views` + (g.median_pct != null ? `, ${g.median_pct}% watched on average` : ''), text: `${g.median_vpd}/day · ${g.n}` + (g.median_pct != null ? ` · ${g.median_pct}%` : '') })))));
    }
    if (d.top.length) body.append(el('section', { class: 'pb-sec pb-wide' }, el('h4', { text: 'Top Shorts' }),
      ...d.top.map((t) => el('div', { class: 'pb-itop' }, el('span', { class: 'pb-itop-t', text: t.title }),
        el('span', { class: 'pb-muted', text: `${t.views.toLocaleString()} views · ${t.vpd}/day · ${t.style}` })))));
  }
  async function loadInsights(refresh) {
    $('pb-ins-msg').textContent = refresh ? 'Reading statistics from YouTube…' : '';
    $('pb-ins-refresh').disabled = true;
    const d = refresh ? await post('/youtube/stats/refresh') : await api('/youtube/insights');
    $('pb-ins-refresh').disabled = false;
    if (!d.ok) { $('pb-ins-msg').textContent = d.error || 'Could not load.'; return; }
    renderInsights(d);
    $('pb-ins-msg').textContent = d.analytics_error ? d.analytics_error : (refresh ? `Updated ${d.updated} video(s) just now.` : 'Counts come from YouTube. Press Refresh for the latest.');
  }
  $('pb-insights-open').addEventListener('click', () => { $('pb-insights-dlg').showModal(); loadInsights(false); });
  $('pb-ins-refresh').addEventListener('click', () => loadInsights(true));
  $('pb-ins-x').addEventListener('click', () => $('pb-insights-dlg').close());
  $('pb-insights-dlg').addEventListener('click', (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });

  $('pb-free').addEventListener('click', async () => {
    const r = await api('/youtube/storage');
    if (!r.ok) return flash('Could not check disk usage.', 'err');
    const mb = (n) => (n / 1048576 >= 1024 ? (n / 1073741824).toFixed(1) + ' GB' : Math.round(n / 1048576) + ' MB');
    if (!r.clips && !r.sources) return flash('Nothing to clean up: no Shorts older than ' + r.keep_days + ' days are on YouTube yet.', 'ok');
    const withSrc = r.sources ? confirm(`Also delete ${r.sources} older downloaded source video(s) (${mb(r.source_bytes)})?\n\nYou can download them again later. OK = delete them too, Cancel = keep them.`) : false;
    if (!confirm(`Delete the video files of ${r.clips} Short(s) already on YouTube (older than ${r.keep_days} days), freeing ${mb(r.clip_bytes)}${withSrc ? ' + ' + mb(r.source_bytes) : ''}?\n\nThumbnails and details stay. The videos stay on YouTube. This cannot be undone.`)) return;
    const d = await post('/youtube/storage/free', { clips: true, sources: withSrc });
    flash(d.ok ? `Freed ${mb(d.freed)} from ${d.clips} Short(s).` : (d.error || 'Cleanup failed.'), d.ok ? 'ok' : 'err');
    refresh();
  });

  $('pb-fix-pub').addEventListener('click', async (e) => {
    const b = e.currentTarget;
    if (!status.can_edit) {
      if (confirm('To edit videos already on YouTube, Google needs one more permission.\n\nYou will be sent to Google to approve it (tick "Manage your YouTube videos"), then come back here.\n\nContinue?')) location.href = '/youtube/connect';
      return;
    }
    const n = allItems.filter(i => i.youtube_id).length;
    if (!confirm(`This rewrites the title and description of ${n} videos already on your channel (new AI hooks, no "Part N"), and sets their category to Gaming.\n\nPublic videos change immediately. Continue?`)) return;
    const r = await post('/youtube/fix-published', { regenerate: true });
    if (!r.ok) return flash(r.error || 'Could not start.', r.need_permission ? 'warn' : 'err');
    b.disabled = true;
    const tick = async () => {
      const s = await api('/youtube/fix-status');
      b.textContent = s.running ? 'Fixing… ' + (s.msg || '') : 'Fix published videos';
      if (s.running) return setTimeout(tick, 4000);
      b.disabled = false; refresh();
      flash(s.msg + (s.failed && s.failed.length ? '. First problem: ' + s.failed[0].error : ''), s.failed && s.failed.length ? 'warn' : 'ok');
    };
    tick();
  });

  $('pb-refresh-text').addEventListener('click', async (e) => {
    const b = e.currentTarget; b.disabled = true; b.textContent = 'Updating…';
    const r = await post('/youtube/refresh-text');
    b.disabled = false; b.textContent = 'Update captions & hashtags';
    if (!r.ok) flash(r.error || 'Could not update.', 'err');
    else flash(`Updated ${r.updated} waiting clip(s); ${r.converted} converted to Hinglish.` + (r.warning ? ' ' + r.warning : ''), r.warning ? 'warn' : 'ok');
    refresh();
  });

  // ---------------------------------------------------------------- metadata editor (5 candidates + regenerate)
  let metaCid = null;
  function updateTitleLen() {
    const len = ($('pb-meta-title').value || '').length;
    const hint = len >= 40 && len <= 70 ? 'ideal length' : len > 70 ? 'may truncate on mobile' : 'short';
    $('pb-meta-tlen').textContent = `${len} / 100 chars (${hint})`;
  }
  function renderMetaState(d) {
    $('pb-meta-game').textContent = d.detected_game || 'Gaming';
    const hookEl = $('pb-meta-hook');
    if (d.hook_type) { hookEl.textContent = d.hook_type; hookEl.hidden = false; } else { hookEl.hidden = true; }
    const reasonEl = $('pb-meta-reason');
    if (d.title_reason) { reasonEl.textContent = d.title_reason; reasonEl.hidden = false; } else { reasonEl.hidden = true; }
    $('pb-meta-title').value = d.title || '';
    $('pb-meta-desc').value = d.description || '';
    $('pb-meta-tags').value = d.hashtags || '';
    $('pb-meta-tags').readOnly = !!d.verified_tags;
    updateTitleLen();
    const dl = $('pb-meta-descopts'); dl.replaceChildren();
    const dopts = (d.description_options || []).filter(x => x && x.trim());
    if (dopts.length > 1) {
      dl.append(el('span', { class: 'pb-muted', text: 'Description options:' }));
      dopts.forEach((o, n) => {
        const tags = ($('pb-meta-tags').value || '').trim();
        const full = tags ? o.trim() + '\n\n' + tags : o;
        const b = el('button', { type: 'button', class: 'pb-chip', title: o, text: n === 0 ? 'Option 1 (recommended)' : 'Option ' + (n + 1),
          onclick: () => { $('pb-meta-desc').value = full; } });
        dl.append(b);
      });
    }
    const list = $('pb-meta-cands'); list.replaceChildren();
    const cands = d.title_candidates || [];
    if (!cands.length) {
      list.append(el('p', { class: 'pb-muted', text: 'No AI title options stored for this older clip yet — click "Regenerate with AI" to create 5 options.' }));
      return;
    }
    for (const c of cands) {
      const best = d.recommended_title && c.title === d.recommended_title;
      const btn = el('button', { type: 'button', class: 'pb-cand' + (c.title === $('pb-meta-title').value ? ' active' : '') },
        el('span', { class: 'pb-cand-angle', text: (c.angle || 'Option') + (best ? ' · Best pick' : '') }),
        el('span', { class: 'pb-cand-txt', text: c.title }));
      btn.addEventListener('click', () => {
        $('pb-meta-title').value = c.title;
        updateTitleLen();
        list.querySelectorAll('.pb-cand').forEach(b => b.classList.toggle('active', b === btn));
      });
      list.append(btn);
    }
  }
  async function editMeta(it) {
    metaCid = it.id;
    $('pb-meta-msg').textContent = 'Loading…';
    $('pb-meta-cands').replaceChildren();
    $('pb-meta-dlg').showModal();
    const d = await api(`/youtube/uploads/${encodeURI(it.id)}/metadata`);
    if (!d.ok) { $('pb-meta-msg').textContent = d.error || 'Could not load metadata.'; return; }
    $('pb-meta-msg').textContent = d.youtube_id ? 'Already on YouTube — edits only update local records.' : '';
    renderMetaState(d);
  }
  $('pb-meta-title').addEventListener('input', () => {
    updateTitleLen();
    const v = $('pb-meta-title').value;
    $('pb-meta-cands').querySelectorAll('.pb-cand').forEach(b => {
      b.classList.toggle('active', b.querySelector('.pb-cand-txt')?.textContent === v);
    });
  });
  $('pb-meta-regen').addEventListener('click', async () => {
    if (!metaCid) return;
    const b = $('pb-meta-regen'); b.disabled = true; b.textContent = 'Generating…';
    $('pb-meta-msg').textContent = 'Analyzing clip & generating 5 options…';
    const d = await post(`/youtube/uploads/${encodeURI(metaCid)}/regenerate-metadata`);
    b.disabled = false; b.textContent = 'Regenerate with AI';
    if (!d.ok) { $('pb-meta-msg').textContent = d.error || 'Regeneration failed.'; return; }
    renderMetaState(d);
    $('pb-meta-msg').textContent = (d.warnings && d.warnings[0]) || 'Fresh title options generated and saved ✓';
    refresh();
  });
  $('pb-meta-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!metaCid) return;
    const b = $('pb-meta-save'); b.disabled = true;
    const d = await post(`/youtube/uploads/${encodeURI(metaCid)}/metadata`, {
      title: $('pb-meta-title').value,
      description: $('pb-meta-desc').value,
      hashtags: $('pb-meta-tags').value,
    });
    b.disabled = false;
    if (!d.ok) { $('pb-meta-msg').textContent = d.error || 'Could not save.'; return; }
    $('pb-meta-dlg').close();
    flash('Metadata saved and ready for YouTube upload.', 'ok');
    refresh();
  });
  $('pb-meta-x').addEventListener('click', () => $('pb-meta-dlg').close());
  $('pb-meta-cancel').addEventListener('click', () => $('pb-meta-dlg').close());
  $('pb-meta-dlg').addEventListener('click', (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });

  function del(it) {
    const dlg = $('pb-del-dlg');
    $('pb-del-title').textContent = it.title;
    $('pb-del-body').textContent = it.youtube_id
      ? "This permanently deletes the clip's video file, thumbnail and details from this computer. The copy already on YouTube stays online; remove it in YouTube Studio if you want it gone."
      : "This permanently deletes the clip's video file, thumbnail and details from this computer. It can't be undone.";
    dlg.returnValue = '';
    dlg.onclose = async () => {
      if (dlg.returnValue !== 'ok') return;
      const j = await post(`/youtube/uploads/${encodeURI(it.id)}/delete`);
      if (!j.ok) flash(j.error || 'Could not delete.', 'err'); else flash('Clip deleted from this computer.', 'ok');
      refresh();
    };
    dlg.showModal();
  }
  async function refresh() {
    const p = new URLSearchParams();
    if ($('f-status').value) p.set('status', $('f-status').value);
    if ($('f-date').value) p.set('date', $('f-date').value);
    const j = await api('/youtube/uploads?' + p);
    if (!j.ok) return flash(j.error || 'Could not load uploads.', 'err');
    notifyUploadChanges(j.items || []);
    quota = j.quota || null;
    renderStats(j.stats); renderRows(j.items);
  }
  async function load() {
    status = await api('/youtube/status');
    if (status.error) return flash(status.error, 'err');
    renderConn(); fillSettings(); await refresh();
  }

  ['f-status', 'f-date'].forEach(id => $(id).addEventListener('change', () => { page = 1; refresh(); }));
  $('f-clear').addEventListener('click', () => { $('f-status').value = ''; $('f-date').value = ''; page = 1; refresh(); });
  load();
  setInterval(() => { if (!document.hidden && !document.querySelector('dialog[open]')) refresh(); }, 4000);
})();
