/* CineFlow premium UX enhancements — pure additive, no side effects. */
(function () {
  'use strict';
  const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  // ---- 1. Cursor glow ----
  function mountCursorGlow() {
    if (window.matchMedia('(pointer: coarse)').matches) return;
    let glow = document.querySelector('.cursor-glow');
    if (!glow) {
      glow = document.createElement('div');
      glow.className = 'cursor-glow';
      document.body.appendChild(glow);
    }
    let tx = window.innerWidth / 2, ty = window.innerHeight / 2;
    let cx = tx, cy = ty;
    document.addEventListener('mousemove', e => {
      tx = e.clientX; ty = e.clientY;
      glow.classList.add('is-on');
    }, { passive: true });
    document.addEventListener('mouseleave', () => glow.classList.remove('is-on'));
    function raf() {
      cx += (tx - cx) * 0.18;
      cy += (ty - cy) * 0.18;
      glow.style.transform = `translate(${cx}px, ${cy}px) translate(-50%, -50%)`;
      requestAnimationFrame(raf);
    }
    requestAnimationFrame(raf);
  }

  // ---- 2. Scroll reveal ----
  function mountReveals() {
    // Auto-flag commonly revealed sections
    const auto = [
      '.hero-stats', '.clip-card', '.feature', '.hstepper', '.stepper',
      '.results-hero', '.toolbar', '.sv-pipeline',
    ];
    auto.forEach(sel => document.querySelectorAll(sel).forEach((el, i) => {
      if (!el.hasAttribute('data-reveal')) {
        el.setAttribute('data-reveal', '');
        el.style.transitionDelay = `${Math.min(i * 40, 320)}ms`;
      }
    }));
    if (reduceMotion) {
      document.querySelectorAll('[data-reveal]').forEach(el => el.classList.add('is-in'));
      return;
    }
    if (!('IntersectionObserver' in window)) {
      document.querySelectorAll('[data-reveal]').forEach(el => el.classList.add('is-in'));
      return;
    }
    const io = new IntersectionObserver((entries) => {
      entries.forEach(en => {
        if (en.isIntersecting) {
          en.target.classList.add('is-in');
          io.unobserve(en.target);
        }
      });
    }, { rootMargin: '0px 0px -8% 0px', threshold: 0.05 });
    document.querySelectorAll('[data-reveal]').forEach(el => io.observe(el));
  }

  // ---- 3. Magnetic buttons ----
  function mountMagnetic() {
    if (reduceMotion || window.matchMedia('(pointer: coarse)').matches) return;
    const selectors = ['.cta-btn', '.ghost-btn'];
    document.querySelectorAll(selectors.join(',')).forEach(btn => {
      const strength = 18;
      btn.addEventListener('mousemove', (e) => {
        const r = btn.getBoundingClientRect();
        const x = e.clientX - (r.left + r.width / 2);
        const y = e.clientY - (r.top + r.height / 2);
        btn.style.transform = `translate(${(x / r.width) * strength}px, ${(y / r.height) * strength}px)`;
      });
      btn.addEventListener('mouseleave', () => { btn.style.transform = ''; });
    });
  }

  // ---- 4. Card tilt ----
  function mountTilt() {
    if (reduceMotion || window.matchMedia('(pointer: coarse)').matches) return;
    document.querySelectorAll('.clip-card').forEach(card => {
      card.style.transformStyle = 'preserve-3d';
      card.addEventListener('mousemove', (e) => {
        const r = card.getBoundingClientRect();
        const x = (e.clientX - r.left) / r.width;
        const y = (e.clientY - r.top) / r.height;
        const rx = (0.5 - y) * 6;
        const ry = (x - 0.5) * 6;
        card.style.transform = `translateY(-6px) perspective(900px) rotateX(${rx}deg) rotateY(${ry}deg)`;
      });
      card.addEventListener('mouseleave', () => { card.style.transform = ''; });
    });
  }

  // ---- 5. Stat counters ----
  function mountCounters() {
    if (reduceMotion) return;
    const nodes = document.querySelectorAll('.stat-num');
    nodes.forEach(node => {
      // Walk text nodes only — preserve <small> children
      const numTextNode = Array.from(node.childNodes).find(n => n.nodeType === 3 && /\d/.test(n.textContent || ''));
      if (!numTextNode) return;
      const raw = numTextNode.textContent.trim();
      const target = parseFloat(raw.replace(/[^\d.]/g, ''));
      if (isNaN(target) || target <= 0) return;
      let started = false;
      const start = () => {
        if (started) return;
        started = true;
        const dur = 1100;
        const t0 = performance.now();
        const isInt = !raw.includes('.');
        const step = (t) => {
          const p = Math.min(1, (t - t0) / dur);
          const eased = 1 - Math.pow(1 - p, 3);
          const val = target * eased;
          numTextNode.textContent = isInt ? Math.round(val).toString() : val.toFixed(1);
          if (p < 1) requestAnimationFrame(step);
        };
        requestAnimationFrame(step);
      };
      if (!('IntersectionObserver' in window)) { start(); return; }
      const io = new IntersectionObserver((entries) => {
        entries.forEach(en => { if (en.isIntersecting) { start(); io.disconnect(); } });
      }, { threshold: 0.3 });
      io.observe(node);
    });
  }

  // ---- 6. Sticky-shadow topbar ----
  function mountStickyShadow() {
    const bar = document.querySelector('.topbar');
    if (!bar) return;
    const update = () => bar.classList.toggle('is-scrolled', window.scrollY > 6);
    update();
    window.addEventListener('scroll', update, { passive: true });
  }

  // ---- 7. Subtle parallax on hero blobs ----
  function mountParallax() {
    if (reduceMotion) return;
    const spot = document.querySelector('.spotlight');
    if (!spot) return;
    let tx = 0, ty = 0, cx = 0, cy = 0;
    document.addEventListener('mousemove', (e) => {
      tx = (e.clientX / window.innerWidth - 0.5) * 18;
      ty = (e.clientY / window.innerHeight - 0.5) * 14;
    }, { passive: true });
    function raf() {
      cx += (tx - cx) * 0.05;
      cy += (ty - cy) * 0.05;
      spot.style.transform = `translate(${cx}px, ${cy}px)`;
      requestAnimationFrame(raf);
    }
    requestAnimationFrame(raf);
  }

  // ---- 8. Ripple on cta clicks ----
  function mountRipple() {
    if (reduceMotion) return;
    document.addEventListener('click', (e) => {
      const btn = e.target.closest('.cta-btn, .action-btn');
      if (!btn) return;
      const r = btn.getBoundingClientRect();
      const ripple = document.createElement('span');
      const size = Math.max(r.width, r.height) * 1.8;
      ripple.style.cssText = `
        position:absolute; left:${e.clientX - r.left - size/2}px; top:${e.clientY - r.top - size/2}px;
        width:${size}px; height:${size}px; border-radius:50%;
        background:radial-gradient(circle, rgba(255,255,255,0.35), transparent 60%);
        pointer-events:none; transform:scale(0); opacity:1;
        transition: transform .55s ease, opacity .8s ease;
        z-index:0;`;
      if (getComputedStyle(btn).position === 'static') btn.style.position = 'relative';
      btn.style.overflow = 'hidden';
      btn.appendChild(ripple);
      requestAnimationFrame(() => { ripple.style.transform = 'scale(1)'; ripple.style.opacity = '0'; });
      setTimeout(() => ripple.remove(), 750);
    });
  }

  function init() {
    mountCursorGlow();
    mountStickyShadow();
    mountParallax();
    mountReveals();
    mountMagnetic();
    mountTilt();
    mountCounters();
    mountRipple();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
