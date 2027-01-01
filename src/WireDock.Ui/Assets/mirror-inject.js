(function () {
  // Injected by WireDock's WinUI host. Keep the pymobiledevice3 mirror backend,
  // but replace its developer chrome with a clean phone-only stage.
  if (window.__wireDockInjected) {
    try { window.dispatchEvent(new Event('resize')); } catch (e) {}
    return;
  }
  window.__wireDockInjected = true;

  var style = document.createElement('style');
  style.id = 'wiredock-style';
  style.textContent = [
    'html, body { background:#000 !important; margin:0 !important; padding:0 !important; width:100% !important; height:100% !important; overflow:hidden !important; }',
    'body { display:block !important; }',
    '#topbar, #left-tray, #right-tray, #bottom-row, #hw-tooltip, #help-overlay { display:none !important; }',
    '#workspace { display:block !important; width:100vw !important; height:100vh !important; margin:0 !important; padding:0 !important; }',
    '#stage-wrap { display:flex !important; align-items:center !important; justify-content:center !important; width:100vw !important; height:100vh !important; min-height:0 !important; padding:8px !important; margin:0 !important; gap:0 !important; overflow:hidden !important; box-sizing:border-box !important; }',
    '#stage { display:flex !important; align-items:center !important; justify-content:center !important; max-width:none !important; max-height:none !important; }',
    '#stage::before { display:none !important; }',
    '#device-frame { line-height:0 !important; }',
    'body.frame-on #device-frame { padding:0 !important; border-radius:0 !important; background:transparent !important; box-shadow:none !important; }',
    'body.frame-on canvas { border-radius:0 !important; }',
    'canvas { display:block !important; width:auto !important; height:auto !important; max-width:calc(100vw - 16px) !important; max-height:calc(100vh - 16px) !important; background:#000 !important; image-rendering:auto !important; filter:brightness(0.94) contrast(1.05) saturate(1.02) !important; }',
    '.hw { display:none !important; }',
    '#offline-overlay { border-radius:0 !important; inset:0 !important; font-family:"Segoe UI","Microsoft JhengHei UI",sans-serif !important; }'
  ].join('\n');
  document.head.appendChild(style);
  document.body.classList.remove('frame-on');

  function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }

  function setup() {
    var canvas = document.getElementById('c');
    if (!canvas) { setTimeout(setup, 150); return; }
    try { canvas.focus({ preventScroll: true }); } catch (e) {}

    // Convert a point in the visible canvas box to device-buffer HID coords.
    // Reuse viewer.js's touchCoords when available so rotation stays correct.
    function devicePoint(nx, ny) {
      var r = canvas.getBoundingClientRect();
      var clientX = r.left + nx * r.width;
      var clientY = r.top + ny * r.height;
      try {
        if (typeof touchCoords === 'function') return touchCoords({ clientX: clientX, clientY: clientY });
      } catch (e) {}
      return { x: Math.round(clamp(nx, 0, 1) * 65535), y: Math.round(clamp(ny, 0, 1) * 65535) };
    }

    function postDev(type, pt) {
      try {
        return fetch('/touch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ type: type, x: Math.round(pt.x), y: Math.round(pt.y) })
        }).catch(function () {});
      } catch (e) { return Promise.resolve(); }
    }

    var dragging = false;
    var nx = 0.5, ny = 0.55;
    canvas.addEventListener('pointerdown', function () { dragging = true; }, true);
    window.addEventListener('pointerup', function () { dragging = false; }, true);
    window.addEventListener('pointercancel', function () { dragging = false; }, true);
    canvas.addEventListener('pointermove', function (e) {
      var r = canvas.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return;
      nx = clamp((e.clientX - r.left) / r.width, 0.05, 0.95);
      ny = clamp((e.clientY - r.top) / r.height, 0.08, 0.92);
    }, { passive: true });

    var wheelAcc = 0, wheelTimer = null, wheelBusy = false;
    async function flushWheel() {
      if (wheelBusy) return;
      if (Math.abs(wheelAcc) < 0.5) return;
      wheelBusy = true;
      var acc = wheelAcc;
      wheelAcc = 0;

      // Symmetric, fast flick: a fixed start point per direction with equal
      // travel gives iOS the same gesture shape up and down (HID touchscreen
      // is absolute, so an asymmetric clamp(ny) made up-swipes stop early).
      // deltaY > 0 (scroll down) => finger drags up (decreasing y).
      var down = acc > 0;
      var travel = clamp(Math.abs(acc) / 900, 0.14, 0.52);
      var x = clamp(nx, 0.30, 0.70);
      var y0 = down ? 0.72 : 0.28;
      var y1 = clamp(y0 + (down ? -travel : travel), 0.08, 0.92);

      var p0 = devicePoint(x, y0);
      var p1 = devicePoint(x, y1);
      var steps = 8; // quick, uniform cadence -> iOS recognises flick + inertia
      await postDev('contact', p0);
      for (var i = 1; i <= steps; i++) {
        var t = i / steps;
        await postDev('contact', { x: p0.x + (p1.x - p0.x) * t, y: p0.y + (p1.y - p0.y) * t });
      }
      await postDev('release', p1);
      wheelBusy = false;
      if (Math.abs(wheelAcc) >= 0.5) flushWheel();
    }

    window.addEventListener('wheel', function (e) {
      var r = canvas.getBoundingClientRect();
      var inside = e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
      if (!inside || dragging) return;
      e.preventDefault();
      var unit = e.deltaMode === 1 ? 28 : (e.deltaMode === 2 ? 400 : 1);
      wheelAcc += e.deltaY * unit;
      if (wheelTimer) clearTimeout(wheelTimer);
      wheelTimer = setTimeout(flushWheel, 20);
    }, { passive: false });
  }

  setup();
  window.dispatchEvent(new Event('resize'));
})();
