/* Play decorative loops only once they are near the viewport, so off-screen videos do not compete with the first screen. */
(() => {
  'use strict';
  const vids = [...document.querySelectorAll('video.footer-install-video, video.sx-abc-video, video.sci-mascot-video')];
  if (!vids.length) return;
  const near = v => { const r = v.getBoundingClientRect(); return r.bottom > -480 && r.top < innerHeight + 480; };
  const kick = v => {
    v.muted = true; v.defaultMuted = true; v.playsInline = true; v.setAttribute('playsinline', '');
    if (!near(v)) return;
    v.autoplay = true;
    if (v.paused) { const p = v.play(); if (p && p.catch) p.catch(() => {}); }
  };
  vids.forEach(v => {
    v.preload = 'none';
    v.removeAttribute('autoplay');
    kick(v);
    v.addEventListener('pause', () => { if (!document.hidden && near(v)) setTimeout(() => kick(v), 300); });
  });
  const all = () => vids.forEach(kick);
  ['touchstart', 'pointerdown', 'scroll'].forEach(e => window.addEventListener(e, all, { passive: true, once: true }));
  document.addEventListener('visibilitychange', () => { if (!document.hidden) all(); });
  if ('IntersectionObserver' in window) {
    const io = new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting) kick(e.target); }), { rootMargin: '480px 0px', threshold: 0 });
    vids.forEach(v => io.observe(v));
  }
})();
