// Drag/drop + SSE progress + 7-stage stepper + console
(function () {
  const dropZone = document.getElementById('drop-zone');
  const fileInput = document.getElementById('file-input');
  const browseBtn = document.getElementById('browse-btn');
  const fileInfo = document.getElementById('file-info');
  const fiName = document.getElementById('fi-name');
  const fiSize = document.getElementById('fi-size');
  const fiDuration = document.getElementById('fi-duration');
  const startBtn = document.getElementById('start-btn');
  const progSection = document.getElementById('progress-section');
  const progStep = document.getElementById('prog-step');
  const progPercent = document.getElementById('prog-percent');
  const progCounter = document.getElementById('prog-counter');
  const barFill = document.getElementById('bar-fill');
  const progDetail = document.getElementById('prog-detail');
  const consoleBody = document.getElementById('console-body');

  // Backend step → stepper stage key (1:1 with the 7 stages)
  const STEP_TO_STAGE = {
    input: 'input',
    scenes: 'scenes',
    transcribe: 'transcribe',
    script: 'script',
    assemble: 'assemble',
    clip: 'assemble',       // legacy alias
    thumb: 'thumb',
    export: 'export',
    done: 'export',
    complete: 'export',
  };
  const STAGE_ORDER = ['input', 'scenes', 'transcribe', 'script', 'assemble', 'thumb', 'export'];

  const STEP_LABELS = {
    input: 'Reading Source',
    scenes: 'Finding Highlights',
    transcribe: 'Transcribing Captions',
    script: 'Writing Titles & Hashtags',
    assemble: 'Rendering Clips',
    clip: 'Rendering Clips',
    thumb: 'Capturing Thumbnails',
    export: 'Exporting',
    done: 'Done',
    complete: 'Complete',
    error: 'Error',
    idle: 'Idle',
  };

  // --- friendly network/JSON handling ---------------------------------------
  async function safeJson(res) {
    try { return await res.json(); }
    catch { return { ok: false, error: `The app returned an unexpected response (HTTP ${res.status}). Check errors.log or restart the app.` }; }
  }
  function niceError(err) {
    if (err instanceof TypeError) return "Can't reach the app server. Make sure it's still running, then try again.";
    return err && err.message ? err.message : String(err);
  }

  // --- branding (saved automatically) ---------------------------------------
  const brandName = document.getElementById('brand-name');
  const brandWm = document.getElementById('brand-wm');
  const brandSaved = document.getElementById('brand-saved');
  let brandTimer = null;
  async function saveBrand() {
    const name = (brandName?.value || '').trim();
    if (!name) { if (brandSaved) { brandSaved.textContent = 'name required'; brandSaved.style.opacity = 1; } return; }
    try {
      const r = await fetch('/config', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ page_name: name, watermark_text: (brandWm?.value || '').trim() }) });
      const j = await safeJson(r);
      if (!j.ok) throw new Error(j.error || 'Could not save branding');
      document.querySelectorAll('.brand-name').forEach(el => { el.textContent = j.page_name; });
      document.title = `${j.page_name} · Movie Pipeline`;
      if (brandSaved) { brandSaved.textContent = '✓ saved'; brandSaved.style.opacity = 1; setTimeout(() => { brandSaved.style.opacity = 0; }, 1600); }
    } catch (err) {
      if (brandSaved) { brandSaved.textContent = niceError(err); brandSaved.style.opacity = 1; }
    }
  }
  [brandName, brandWm].forEach(el => el?.addEventListener('input', () => { clearTimeout(brandTimer); brandTimer = setTimeout(saveBrand, 600); }));

  const aspectSel = document.getElementById('aspect-sel');
  aspectSel?.addEventListener('change', () => {
    const row = document.getElementById('fit-row');
    if (row) row.style.display = aspectSel.value === '9:16' ? 'flex' : 'none';
  });

  let chosenFile = null;
  let uploading = false;
  let evtSource = null;
  let lastStage = null;

  function fmtSize(bytes) {
    if (bytes == null) return '—';
    const u = ['B','KB','MB','GB','TB']; let i = 0, n = bytes;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return n.toFixed(n >= 100 ? 0 : 1) + ' ' + u[i];
  }
  function fmtTime(s) {
    if (!s) return '—';
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), ss = Math.floor(s % 60);
    return `${String(h).padStart(2,'0')}:${String(m).padStart(2,'0')}:${String(ss).padStart(2,'0')}`;
  }
  function nowStr() { return new Date().toTimeString().slice(0,8); }
  function fmtEta(sec) {
    sec = Math.max(0, Math.floor(sec));
    if (sec < 60) return sec + 's';
    const m = Math.floor(sec / 60), s = sec % 60;
    if (m < 60) return `${m}m ${s}s`;
    const h = Math.floor(m / 60), mm = m % 60;
    return `${h}h ${mm}m`;
  }

  function logLine(tag, msg) {
    if (!consoleBody) return;
    const line = document.createElement('div');
    line.className = 'console-line';
    line.innerHTML = `<span class="console-time">${nowStr()}</span>` +
                     `<span class="console-msg"><span class="tag">[${tag}]</span>${msg}</span>`;
    consoleBody.appendChild(line);
    consoleBody.scrollTop = consoleBody.scrollHeight;
    while (consoleBody.children.length > 300) consoleBody.removeChild(consoleBody.firstChild);
  }

  function markStepper(currentStage) {
    if (!currentStage) return;
    const idx = STAGE_ORDER.indexOf(currentStage);
    const st = document.getElementById('prog-stage-text');
    if (st && idx >= 0) st.textContent = `Stage ${idx + 1} of 7 · ${STEP_LABELS[currentStage] || currentStage}`;
    document.querySelectorAll('#stepper .hstep').forEach(el => {
      el.classList.remove('active', 'done');
      const s = el.dataset.step;
      const sIdx = STAGE_ORDER.indexOf(s);
      if (sIdx === -1 || idx === -1) return;
      if (sIdx < idx) el.classList.add('done');
      else if (sIdx === idx) el.classList.add('active');
    });
  }
  // Smoothly count the percentage up/down instead of jumping.
  let shownPct = 0, pctTarget = 0, pctRaf = 0;
  function animatePct(target) {
    pctTarget = target;
    if (pctRaf) return;
    const tick = () => {
      const d = pctTarget - shownPct;
      shownPct = Math.abs(d) < 0.4 ? pctTarget : shownPct + d * 0.18;
      progPercent.textContent = Math.round(shownPct) + '%';
      pctRaf = Math.abs(pctTarget - shownPct) > 0.01 ? requestAnimationFrame(tick) : 0;
    };
    pctRaf = requestAnimationFrame(tick);
  }
  // Local ticking clock so the card feels alive between server updates.
  let runStart = 0, clockT = 0;
  function startClock() {
    runStart = Date.now(); clearInterval(clockT);
    const el = document.getElementById('prog-elapsed');
    clockT = setInterval(() => { if (el) el.textContent = '⏱ ' + fmtEta((Date.now() - runStart) / 1000); }, 1000);
  }
  function stopClock() { clearInterval(clockT); }

  function markAllDone() {
    document.querySelectorAll('#stepper .hstep').forEach(el => {
      el.classList.add('done'); el.classList.remove('active');
    });
  }

  // Drag & drop + file picker
  if (dropZone && fileInput) {
    ['dragenter','dragover'].forEach(ev => dropZone.addEventListener(ev, e => { e.preventDefault(); dropZone.classList.add('drag-over'); }));
    ['dragleave','drop'].forEach(ev => dropZone.addEventListener(ev, e => { e.preventDefault(); dropZone.classList.remove('drag-over'); }));
    dropZone.addEventListener('drop', e => { const f = e.dataTransfer.files?.[0]; if (f) handleFile(f); });
    dropZone.addEventListener('click', () => fileInput.click());
    dropZone.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileInput.click(); } });
  }
  if (browseBtn && fileInput) {
    browseBtn.addEventListener('click', e => { e.stopPropagation(); fileInput.click(); });
    fileInput.addEventListener('change', () => { if (fileInput.files?.[0]) handleFile(fileInput.files[0]); });
  }

  function handleFile(f) {
    chosenFile = f;
    fiName.textContent = f.name;
    fiSize.textContent = fmtSize(f.size);
    fiDuration.textContent = 'ready to upload';
    fileInfo.classList.remove('hidden');
    startBtn.disabled = false;
  }

  const ytUrl = document.getElementById('yt-url');
  const clipSecs = document.getElementById('clip-secs');
  const maxClips = document.getElementById('max-clips');
  function ytReady() { return ytUrl && ytUrl.value.trim().length > 8; }
  // (the studio script loads the link, shows the source card and enables Start)

  startBtn.addEventListener('click', async () => {
    const studioReady = !chosenFile && !!(window.Studio && window.Studio.hasSource()) &&
      (!ytReady() || window.Studio.loadedUrl() === null || window.Studio.loadedUrl() === ytUrl.value.trim());
    const useYt = !studioReady && ytReady() && !chosenFile;
    if ((!chosenFile && !useYt && !studioReady) || uploading) return;
    uploading = true;
    document.body.classList.remove('run-error');
    startBtn.disabled = true;
    startBtn.querySelector('.cta-label').textContent = 'Uploading…';
    progSection.classList.remove('hidden');
    if (consoleBody) consoleBody.innerHTML = '';
    try {
      let up, upJson;
      if (studioReady) {
        upJson = Object.assign({ ok: true }, window.Studio.upJson() || {});
        logLine('SYS', 'Using the loaded video');
      } else if (useYt) {
        startBtn.querySelector('.cta-label').textContent = 'Downloading…';
        logLine('SYS', `Downloading YouTube video: ${ytUrl.value.trim()}`);
        up = await fetch('/youtube', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: ytUrl.value.trim() }) });
        upJson = await safeJson(up);
        if (upJson.ok) { fiName.textContent = upJson.title || upJson.filename; fiSize.textContent = fmtSize(upJson.size); }
      } else {
        logLine('SYS', `Selected: ${chosenFile.name} (${fmtSize(chosenFile.size)})`);
        const fd = new FormData();
        fd.append('movie', chosenFile);
        up = await fetch('/upload', { method: 'POST', body: fd });
        upJson = await safeJson(up);
      }
      if (!upJson.ok) throw new Error(upJson.error || 'Upload failed');
      if (upJson.filename) logLine('OK', `Source: ${upJson.filename}`);
      if (upJson.duration && !studioReady) fiDuration.textContent = fmtTime(upJson.duration);

      // Detect movie name from filename (skip when the user already typed one)
      if (!(document.getElementById('movie-name-input')?.value || '').trim()) try {
        const det = await fetch('/detect-movie-name', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ filename: upJson.filename }),
        });
        const dj = await det.json();
        const mnInp = document.getElementById('movie-name-input');
        const mnCard = document.getElementById('movie-name-card');
        if (dj.ok && mnInp && mnCard) {
          mnInp.value = dj.movie_name;
          mnCard.classList.remove('hidden');
          logLine('SYS', `Detected movie: ${dj.movie_name}`);
        }
      } catch {}

      startBtn.querySelector('.cta-label').textContent = 'Processing…';
      logLine('SYS', 'Starting 7-stage pipeline…');
      markStepper('input');

      const overrides = (window.CineflowSettings && window.CineflowSettings.get) ? window.CineflowSettings.get() : {};
      const mnInp = document.getElementById('movie-name-input');
      if (mnInp && mnInp.value.trim()) overrides.movie_name = mnInp.value.trim();
      if (brandName && brandName.value.trim()) {
        overrides.page_name = brandName.value.trim();
        overrides.watermark_text = (brandWm?.value || '').trim() || brandName.value.trim();
      }
      overrides.aspect = document.getElementById('aspect-sel')?.value || '9:16';
      overrides.reel_fit = document.getElementById('fit-sel')?.value || 'blur';
      if (window.Studio) {
        overrides.studio = window.Studio.settings();
        if (overrides.aspect === '9:16') logLine('SYS', `Layout: ${window.Studio.styleLabel()}`);
      }
      const secs = parseFloat(clipSecs?.value || '0');
      overrides.adaptive_shorts = overrides.aspect === '9:16' && (clipSecs?.value === 'adaptive' || (secs > 0 && secs <= 60));
      overrides.max_clips = parseInt(maxClips?.value || '10', 10) || 10;
      if (secs > 0) overrides.clip_duration_seconds = secs;
      if (overrides.adaptive_shorts) {
        overrides.verified_game = document.getElementById('verified-game').value.trim();
        overrides.verified_creator = document.getElementById('verified-creator').value.trim();
      }
      logLine('SYS', `Clips: ${overrides.adaptive_shorts ? 'up to ' + overrides.max_clips + ' adaptive Shorts' : secs > 0 ? overrides.max_clips + ' × ' + secs + ' s' : 'long scenes'} · Series: "${overrides.movie_name || '(auto)'}"`);

      const proc = await fetch('/process', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(overrides),
      });
      const procJson = await safeJson(proc);
      if (!procJson.ok) throw new Error(procJson.error || 'Failed to start');

      listenProgress();
    } catch (err) { handleError(niceError(err)); }
  });

  function handleError(msg) {
    uploading = false;
    document.body.classList.add('run-error');
    startBtn.disabled = false;
    startBtn.querySelector('.cta-label').textContent = 'Create clips';
    stopClock(); document.getElementById('pbar2')?.classList.add('is-error');
    progStep.textContent = 'Error';
    progStep.style.color = 'var(--danger)';
    progDetail.textContent = msg;
    logLine('ERR', msg);
  }

  // Cancel + "looks stuck" hint
  let lastEvt = Date.now();
  setInterval(() => {
    const hint = document.getElementById('stall-hint');
    if (!hint || !uploading || progSection.classList.contains('hidden')) return;
    const mins = (Date.now() - lastEvt) / 60000;
    hint.hidden = mins < 8;
    if (mins >= 8) hint.textContent = `No progress for ${Math.floor(mins)} min. Long videos can be slow, but if this stays the same you can cancel and retry.`;
  }, 15000);
  document.getElementById('cancel-job')?.addEventListener('click', async () => {
    if (!confirm('Stop the clip job that is running? Clips already finished stay; the rest is dropped.')) return;
    let j = {};
    try { j = await (await fetch('/process/cancel', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })).json(); } catch {}
    if (evtSource) evtSource.close();
    uploading = false; stopClock();
    progSection.classList.add('hidden');
    startBtn.disabled = false;
    startBtn.querySelector('.cta-label').textContent = 'Create clips';
    document.body.classList.remove('run-error');
  });

  function listenProgress() {
    lastEvt = Date.now();
    if (evtSource) evtSource.close();
    evtSource = new EventSource('/progress');
    startClock(); shownPct = 0; document.getElementById('pbar2')?.classList.remove('is-done');
    evtSource.onmessage = (e) => {
      let data; try { data = JSON.parse(e.data); } catch { return; }
      lastEvt = Date.now();
      const pct = Math.max(0, Math.min(100, Number(data.percent) || 0));

      progStep.textContent = STEP_LABELS[data.step] || data.step;
      animatePct(pct);
      barFill.style.width = pct + '%';
      progDetail.textContent = data.message || '—';

      const parts = [];
      if (data.current && data.total) parts.push(`${data.current} / ${data.total}`);
      if (typeof data.eta_seconds === 'number' && data.eta_seconds > 0) parts.push(`ETA ${fmtEta(data.eta_seconds)}`);
      if (typeof data.elapsed_seconds === 'number' && data.elapsed_seconds > 0) parts.push(`Elapsed ${fmtEta(data.elapsed_seconds)}`);
      progCounter.textContent = parts.join(' · ');

      const stage = STEP_TO_STAGE[data.step];
      if (stage && stage !== lastStage) {
        lastStage = stage;
        markStepper(stage);
        logLine(stage.toUpperCase(), data.message || STEP_LABELS[data.step] || '...');
      } else if (data.message && data.message !== progDetail._last) {
        progDetail._last = data.message;
        listenProgress._n = (listenProgress._n || 0) + 1;
        if (listenProgress._n % 3 === 0) logLine((data.step || 'INFO').toUpperCase(), data.message);
      }

      if (data.step === 'error') {
        progStep.style.color = 'var(--danger)';
        evtSource.close();
        logLine('ERR', data.message || 'Pipeline failed');
        if (data.detail) logLine('SYS', 'Technical detail: ' + data.detail);
        handleError(data.message || 'Pipeline failed');
      } else if (data.step === 'complete' || pct >= 100) {
        evtSource.close();
        markAllDone();
        stopClock(); document.getElementById('pbar2')?.classList.add('is-done');
        logLine('OK', 'Pipeline complete. Redirecting…');
        setTimeout(() => { window.location.href = '/results'; }, 900);
      }
    };
    evtSource.onerror = () => {
      fetch('/status').then(r => r.json()).then(s => {
        if (s.done) window.location.href = '/results';
        else if (s.error) handleError(s.error);
      }).catch(() => handleError("Lost connection to the app. If it was closed, start it again and retry."));
    };
  }

  // The job keeps running on the server while you look at other tabs. Coming back to Create re-attaches to it
  // instead of showing an empty page (and lets you see progress / finish as usual).
  fetch('/status').then(r => r.json()).then(st => {
    if (!st.processing || uploading) return;
    uploading = true;
    document.body.classList.remove('run-error');
    startBtn.disabled = true;
    startBtn.querySelector('.cta-label').textContent = 'Processing…';
    progSection.classList.remove('hidden');
    logLine('SYS', 'Reconnected to the clip job that is still running…');
    markStepper('input');
    listenProgress();
    const el = st.progress && st.progress.elapsed_seconds;
    if (el > 0) runStart = Date.now() - el * 1000;
  }).catch(() => {});
})();
