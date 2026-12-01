// Chip / segmented controls that drive the hidden <select>s the main script reads.
(() => {
  document.querySelectorAll('[data-for]').forEach(group => {
    const sel = document.getElementById(group.dataset.for);
    if (!sel) return;
    group.addEventListener('click', e => {
      const btn = e.target.closest('button[data-value]');
      if (!btn) return;
      group.querySelectorAll('button[data-value]').forEach(b => b.classList.toggle('active', b === btn));
      sel.value = btn.dataset.value;
      sel.dispatchEvent(new Event('change', { bubbles: true }));
    });
  });

  const mc = document.getElementById('max-clips');
  const step = d => { if (mc) mc.value = Math.max(1, Math.min(50, (parseInt(mc.value, 10) || 10) + d)); };
  document.getElementById('mc-dec')?.addEventListener('click', () => step(-1));
  document.getElementById('mc-inc')?.addEventListener('click', () => step(1));

  // start hint follows the link field
  const yt = document.getElementById('yt-url');
  const hint = document.getElementById('start-hint');
  yt?.addEventListener('input', () => {
    if (hint) hint.style.visibility = yt.value.trim().length > 8 ? 'hidden' : 'visible';
  });
})();
