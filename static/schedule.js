/* Schedule Manager — bulk + single scheduling, monthly calendar, preview modal */
(function () {
  'use strict';
  const $  = (id) => document.getElementById(id);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const cards = $$('.sched-card');
  const heroSched = $('hero-scheduled');
  const heroPosted = $('hero-posted');

  // ---------- Defaults: tomorrow at 10:00 ----------
  const tomorrow = (() => { const d = new Date(); d.setDate(d.getDate() + 1); return d; })();
  function isoDate(d) {
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const dd = String(d.getDate()).padStart(2, '0');
    return `${y}-${m}-${dd}`;
  }
  function prettyDT(date, time) {
    try {
      const [Y, M, D] = date.split('-').map(Number);
      const [h, m] = (time || '10:00').split(':').map(Number);
      const dt = new Date(Y, M - 1, D, h, m);
      return dt.toLocaleString(undefined, { month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' });
    } catch { return `${date} ${time}`; }
  }

  const todayIso = isoDate(new Date());
  const tomorrowIso = isoDate(tomorrow);

  // Seed every card's date input + bulk date input
  $$('.sched-date').forEach(inp => { inp.value = tomorrowIso; inp.min = todayIso; });
  if ($('bulk-date')) { $('bulk-date').value = tomorrowIso; $('bulk-date').min = todayIso; }
  if ($('pv-date')) { $('pv-date').value = tomorrowIso; $('pv-date').min = todayIso; }

  // ---------- Search ----------
  const searchInput = $('search-input');
  const resultCount = $('result-count');
  const total = cards.length;
  function applyFilter() {
    const q = (searchInput.value || '').trim().toLowerCase();
    let visible = 0;
    cards.forEach(c => {
      const t = (c.dataset.title || '') + ' ' + (c.dataset.caption || '') + ' ' + (c.dataset.movie || '');
      const m = !q || t.includes(q);
      c.classList.toggle('hidden', !m);
      if (m) visible++;
    });
    resultCount.textContent = q ? `${visible} of ${total} clips` : `${total} clips`;
  }
  searchInput?.addEventListener('input', applyFilter);

  // ---------- Bulk panel ----------
  const bulkToggle = $('bulk-toggle');
  const bulkBody = $('bulk-body');
  bulkToggle?.addEventListener('click', () => {
    bulkBody.classList.toggle('hidden');
    bulkToggle.classList.toggle('is-open');
  });

  function getVisibleClipIds() {
    return cards.filter(c => !c.classList.contains('hidden')).map(c => c.dataset.clipId);
  }

  // Apply bulk dates to all visible cards (does NOT schedule, just fills inputs)
  $('bulk-apply')?.addEventListener('click', () => {
    const date = $('bulk-date').value;
    const time = $('bulk-time').value || '10:00';
    const interval = parseInt($('bulk-interval').value, 10);
    if (!date) { alert('Pick a start date first.'); return; }
    const visible = cards.filter(c => !c.classList.contains('hidden'));
    visible.forEach((card, i) => {
      const d = new Date(date);
      d.setDate(d.getDate() + i * Math.max(0, interval));
      card.querySelector('.sched-date').value = isoDate(d);
      card.querySelector('.sched-time').value = time;
    });
    flashToast(`Filled dates on ${visible.length} cards`);
  });

  // Preview bulk plan as a table
  $('bulk-preview')?.addEventListener('click', async () => {
    const date = $('bulk-date').value;
    const time = $('bulk-time').value || '10:00';
    const interval = parseInt($('bulk-interval').value, 10);
    if (!date) { alert('Pick a start date first.'); return; }
    const clipIds = getVisibleClipIds();
    try {
      const r = await fetch('/schedule/bulk', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ clip_ids: clipIds, date, time, interval_days: interval, dry_run: true }),
      });
      const j = await r.json();
      if (!j.ok) throw new Error(j.error || 'preview failed');
      renderPreviewTable(j.plan);
    } catch (e) { alert(e.message); }
  });

  function renderPreviewTable(plan) {
    const box = $('bulk-preview-table');
    if (!box) return;
    if (!plan || !plan.length) { box.classList.add('hidden'); return; }
    const rows = plan.map(p => `<tr><td>${p.clip_id.split('/').pop()}</td><td>${p.pretty}</td></tr>`).join('');
    box.innerHTML = `<div class="bulk-preview-head">Schedule plan (${plan.length} clips)</div>
      <table class="bulk-preview-table"><thead><tr><th>Clip</th><th>Will publish</th></tr></thead><tbody>${rows}</tbody></table>`;
    box.classList.remove('hidden');
  }

  // Confirm = actually schedule everything to Facebook
  $('bulk-confirm')?.addEventListener('click', async () => {
    const date = $('bulk-date').value;
    const time = $('bulk-time').value || '10:00';
    const interval = parseInt($('bulk-interval').value, 10);
    const clipIds = getVisibleClipIds();
    if (!date) { alert('Pick a start date first.'); return; }
    if (!confirm(`Schedule ${clipIds.length} clip(s) to Facebook starting ${date} ${time}?`)) return;
    const btn = $('bulk-confirm');
    btn.disabled = true;
    btn.querySelector('.cta-label').textContent = 'Scheduling…';
    try {
      const r = await fetch('/schedule/bulk', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ clip_ids: clipIds, date, time, interval_days: interval }),
      });
      const j = await r.json();
      if (!j.ok) throw new Error(j.error || 'bulk failed');
      btn.querySelector('.cta-label').textContent = `✓ ${j.scheduled} / ${j.total} scheduled`;
      await refreshStatus();
      setTimeout(() => {
        btn.disabled = false;
        btn.querySelector('.cta-label').textContent = 'Schedule All to Facebook';
      }, 2500);
    } catch (e) {
      alert(e.message);
      btn.disabled = false;
      btn.querySelector('.cta-label').textContent = 'Schedule All to Facebook';
    }
  });

  // ---------- Per-card schedule ----------
  $$('.schedule-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const clipId = btn.dataset.scheduleClip;
      const card = btn.closest('.sched-card');
      const date = card.querySelector('.sched-date').value;
      const time = card.querySelector('.sched-time').value || '10:00';
      const useFb = card.querySelector('.sched-platform').checked;
      if (!date) { alert('Pick a date first.'); return; }
      if (!useFb) { alert('Enable Facebook to schedule this clip.'); return; }
      await doSchedule(clipId, date, time, btn, card);
    });
  });

  async function doSchedule(clipId, date, time, btn, card) {
    const fb = card.querySelector(`[data-feedback-for="${clipId}"]`);
    const original = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span>Scheduling…</span>';
    if (fb) { fb.className = 'sched-feedback is-info'; fb.textContent = 'Uploading to Facebook…'; }
    try {
      const r = await fetch('/schedule/clip', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ clip_id: clipId, date, time, platform: 'facebook' }),
      });
      const j = await r.json();
      if (j.ok) {
        updatePill(clipId, 'scheduled');
        if (fb) { fb.className = 'sched-feedback is-ok'; fb.textContent = `✓ Scheduled for ${j.pretty}`; }
        btn.innerHTML = '<span>✓ Scheduled</span>';
      } else {
        updatePill(clipId, j.entry?.status || 'failed');
        if (fb) { fb.className = 'sched-feedback is-err'; fb.textContent = '✗ ' + (j.error || 'failed'); }
        btn.innerHTML = '<span>✗ Failed</span>';
      }
      await refreshStatus();
    } catch (e) {
      if (fb) { fb.className = 'sched-feedback is-err'; fb.textContent = '✗ ' + e.message; }
      btn.innerHTML = '<span>✗ Failed</span>';
    } finally {
      setTimeout(() => { btn.innerHTML = original; btn.disabled = false; }, 2500);
    }
  }

  function updatePill(clipId, status) {
    const pill = document.querySelector(`[data-pill-for="${clipId}"]`);
    if (!pill) return;
    pill.textContent = (status || 'pending').toUpperCase();
    pill.className = 'fb-status-pill fb-pill-' + (status || 'pending');
  }

  // ---------- Status / counts / calendar refresh ----------
  let scheduleCache = [];
  async function refreshStatus() {
    try {
      const r = await fetch('/schedule/status');
      const j = await r.json();
      scheduleCache = j.clips || [];
      let s = 0, p = 0;
      scheduleCache.forEach(c => {
        if (c.status === 'scheduled') s++;
        else if (c.status === 'posted') p++;
        updatePill(c.clip_id, c.status);
      });
      if (heroSched) heroSched.textContent = s;
      if (heroPosted) heroPosted.textContent = p;
      renderCalendar();
    } catch {}
  }

  // ---------- Calendar ----------
  let calMonth = (() => { const d = new Date(); return { y: d.getFullYear(), m: d.getMonth() }; })();
  const calCells = $('cal-cells');
  const calLabel = $('cal-month-label');

  function renderCalendar() {
    if (!calCells) return;
    const { y, m } = calMonth;
    const monthName = new Date(y, m, 1).toLocaleString(undefined, { month: 'long', year: 'numeric' });
    if (calLabel) calLabel.textContent = monthName;

    const firstDay = new Date(y, m, 1);
    // Monday-start grid
    const startWeekday = (firstDay.getDay() + 6) % 7;
    const daysInMonth = new Date(y, m + 1, 0).getDate();
    const todayKey = isoDate(new Date());

    const byDate = {};
    scheduleCache.forEach(c => {
      const d = (c.scheduled_time || '').slice(0, 10);
      if (!d) return;
      (byDate[d] = byDate[d] || []).push(c);
    });

    const cells = [];
    for (let i = 0; i < startWeekday; i++) cells.push('<div class="cal-cell cal-blank"></div>');
    for (let d = 1; d <= daysInMonth; d++) {
      const dateStr = `${y}-${String(m + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
      const items = byDate[dateStr] || [];
      const dots = items.slice(0, 6).map(it => `<i class="cal-dot lg-${it.status}" data-clip-id="${it.clip_id}" title="${(it.title || '').replace(/"/g, '&quot;')} — ${it.status}"></i>`).join('');
      const more = items.length > 6 ? `<span class="cal-more">+${items.length - 6}</span>` : '';
      const isToday = (dateStr === todayKey) ? ' is-today' : '';
      cells.push(
        `<div class="cal-cell${isToday}" data-date="${dateStr}">
           <div class="cal-num">${d}</div>
           <div class="cal-dots">${dots}${more}</div>
         </div>`
      );
    }
    // Pad to multiple of 7
    while (cells.length % 7 !== 0) cells.push('<div class="cal-cell cal-blank"></div>');
    calCells.innerHTML = cells.join('');

    // Dot click → open modal for that clip
    $$('.cal-dot', calCells).forEach(dot => {
      dot.addEventListener('click', (e) => {
        e.stopPropagation();
        const cid = dot.dataset.clipId;
        if (cid) openPreview(cid);
      });
    });
  }

  $('cal-prev')?.addEventListener('click', () => { calMonth.m--; if (calMonth.m < 0) { calMonth.m = 11; calMonth.y--; } renderCalendar(); });
  $('cal-next')?.addEventListener('click', () => { calMonth.m++; if (calMonth.m > 11) { calMonth.m = 0; calMonth.y++; } renderCalendar(); });
  $('cal-today')?.addEventListener('click', () => { const d = new Date(); calMonth = { y: d.getFullYear(), m: d.getMonth() }; renderCalendar(); });

  // ---------- Video preview modal ----------
  const modal = $('preview-modal');
  const video = $('pv-video');
  const pvTitle = $('pv-title');
  const pvMovie = $('pv-movie');
  const pvCaption = $('pv-caption');
  const pvDuration = $('pv-duration');
  const pvSchedTime = $('pv-sched-time');
  const pvFeedback = $('pv-feedback');
  let currentPreview = null;

  function fmtSecs(s) {
    s = Math.round(s || 0);
    const m = Math.floor(s / 60), ss = s % 60;
    return `${m}m ${String(ss).padStart(2, '0')}s`;
  }

  function openPreview(clipId) {
    const card = cards.find(c => c.dataset.clipId === clipId);
    if (!card) return;
    currentPreview = clipId;

    pvTitle.textContent = card.querySelector('.clip-title')?.textContent || 'Clip';
    pvMovie.textContent = (card.dataset.movie || '').toUpperCase();
    pvCaption.textContent = card.querySelector('.clip-caption')?.textContent || '';
    pvDuration.textContent = fmtSecs(parseFloat(card.dataset.duration));
    video.src = card.dataset.video;
    video.poster = card.dataset.thumb || '';
    const dl = document.getElementById('pv-download');
    if (dl) dl.href = (card.dataset.video || '').replace('/output/', '/download/');

    // Pull schedule info if any
    const sched = scheduleCache.find(c => c.clip_id === clipId);
    if (sched) {
      pvSchedTime.textContent = `${sched.scheduled_time} (${sched.status})`;
      const [d, t] = (sched.scheduled_time || '').split(' ');
      if (d) $('pv-date').value = d;
      if (t) $('pv-time').value = t.slice(0, 5);
    } else {
      pvSchedTime.textContent = 'Not scheduled yet';
      $('pv-date').value = tomorrowIso;
      $('pv-time').value = '10:00';
    }
    pvFeedback.textContent = '';
    pvFeedback.className = 'pv-feedback';

    modal.classList.remove('hidden');
    document.body.style.overflow = 'hidden';
    setTimeout(() => video.play().catch(() => {}), 150);
  }

  function closePreview() {
    video.pause();
    video.removeAttribute('src');
    video.load();
    modal.classList.add('hidden');
    document.body.style.overflow = '';
    currentPreview = null;
  }

  $$('[data-preview]').forEach(el => {
    el.addEventListener('click', (e) => {
      e.preventDefault(); e.stopPropagation();
      openPreview(el.dataset.preview);
    });
  });

  modal.addEventListener('click', e => { if (e.target.matches('[data-close]')) closePreview(); });

  document.addEventListener('keydown', (e) => {
    if (modal.classList.contains('hidden')) return;
    if (e.key === 'Escape') { e.preventDefault(); closePreview(); }
    else if (e.key === ' ' && e.target.tagName !== 'INPUT') {
      e.preventDefault();
      if (video.paused) video.play(); else video.pause();
    }
  });

  // Schedule from inside modal
  $('pv-schedule')?.addEventListener('click', async () => {
    if (!currentPreview) return;
    const date = $('pv-date').value;
    const time = $('pv-time').value || '10:00';
    if (!date) { alert('Pick a date first.'); return; }
    const btn = $('pv-schedule');
    btn.disabled = true;
    btn.querySelector('.cta-label').textContent = 'Scheduling…';
    pvFeedback.className = 'pv-feedback is-info';
    pvFeedback.textContent = 'Uploading to Facebook…';
    try {
      const r = await fetch('/schedule/clip', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ clip_id: currentPreview, date, time, platform: 'facebook' }),
      });
      const j = await r.json();
      if (j.ok) {
        pvFeedback.className = 'pv-feedback is-ok';
        pvFeedback.textContent = `✓ Scheduled for ${j.pretty}`;
        updatePill(currentPreview, 'scheduled');
        pvSchedTime.textContent = `${date} ${time} (scheduled)`;
        await refreshStatus();
      } else {
        pvFeedback.className = 'pv-feedback is-err';
        pvFeedback.textContent = '✗ ' + (j.error || 'failed');
      }
    } catch (e) {
      pvFeedback.className = 'pv-feedback is-err';
      pvFeedback.textContent = '✗ ' + e.message;
    } finally {
      btn.disabled = false;
      btn.querySelector('.cta-label').textContent = 'Schedule This Clip';
    }
  });

  // ---------- Toast ----------
  let toastTimer = null;
  function flashToast(msg) {
    let t = document.getElementById('sched-toast');
    if (!t) {
      t = document.createElement('div');
      t.id = 'sched-toast';
      t.className = 'sched-toast';
      document.body.appendChild(t);
    }
    t.textContent = msg;
    t.classList.add('is-on');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.remove('is-on'), 1800);
  }

  // ---------- Init ----------
  refreshStatus();
})();
