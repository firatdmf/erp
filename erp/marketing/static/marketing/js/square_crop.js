/**
 * Square crop for product photos.
 *
 * The storefront shows every product photo square (STOREFRONT_IMAGE_RULES.md
 * in the storefront repo); a photo that isn't is cut to fill its box,
 * around the centre and keeping the bottom edge. Rather than leave that cut
 * to the code, a person picks it here before the photo is uploaded.
 *
 *   const answer = await askSquareCrop(file);
 *   // { crop: "left,top,width,height" }  fractions of the upright photo
 *   // { skip: true }                     the person chose not to upload it
 *   // {}                                 nothing to crop: square already,
 *   //                                    not a still image, or a format
 *   //                                    this browser can't show (HEIC)
 *
 * Only the numbers are sent: the server cuts that square from the original
 * in the same encode that makes it light (erp/image_optimizer.py), so the
 * photo isn't compressed twice.
 */
(function () {
  const STYLE = `
  .sc-overlay { position: fixed; inset: 0; z-index: 10050; display: flex;
    align-items: center; justify-content: center; padding: 16px;
    background: rgba(0,0,0,.7); backdrop-filter: blur(4px); }
  .sc-panel { background: #fff; border-radius: 16px; padding: 20px 24px;
    max-width: min(960px, 100%); max-height: 100%; display: flex;
    flex-direction: column; gap: 14px; box-shadow: 0 20px 60px rgba(0,0,0,.35); }
  .sc-head h3 { margin: 0; font-size: 18px; font-weight: 600; color: #1f2937; }
  .sc-head p { margin: 4px 0 0; font-size: 13px; color: #6b7280; line-height: 1.45; }
  .sc-head .sc-name { display: block; margin-top: 2px; color: #374151; font-weight: 500; word-break: break-all; }
  .sc-stage { position: relative; align-self: center; overflow: hidden;
    border-radius: 8px; background: #111; touch-action: none; user-select: none; }
  .sc-stage img { display: block; max-width: min(900px, calc(100vw - 80px));
    max-height: calc(100vh - 260px); pointer-events: none; }
  .sc-frame { position: absolute; cursor: move; outline: 2px solid #fff;
    box-shadow: 0 0 0 9999px rgba(0,0,0,.55); }
  .sc-frame::before, .sc-frame::after { content: ""; position: absolute;
    inset: 0; pointer-events: none; border: 0 solid rgba(255,255,255,.35); }
  .sc-frame::before { left: 33.33%; right: 33.33%; border-left-width: 1px; border-right-width: 1px; }
  .sc-frame::after { top: 33.33%; bottom: 33.33%; border-top-width: 1px; border-bottom-width: 1px; }
  .sc-handle { position: absolute; width: 18px; height: 18px; background: #fff;
    border: 2px solid #667eea; border-radius: 50%; }
  /* Just inside the corners: the frame starts against the photo's edge,
     which would cut a handle sitting across it in half. */
  .sc-handle[data-corner="nw"] { left: 2px; top: 2px; cursor: nwse-resize; }
  .sc-handle[data-corner="ne"] { right: 2px; top: 2px; cursor: nesw-resize; }
  .sc-handle[data-corner="sw"] { left: 2px; bottom: 2px; cursor: nesw-resize; }
  .sc-handle[data-corner="se"] { right: 2px; bottom: 2px; cursor: nwse-resize; }
  .sc-actions { display: flex; justify-content: flex-end; gap: 10px; flex-wrap: wrap; }
  .sc-btn { border: none; border-radius: 8px; padding: 10px 18px; font-size: 14px;
    font-weight: 500; cursor: pointer; }
  .sc-btn-primary { background: #667eea; color: #fff; }
  .sc-btn-primary:hover { background: #5568d3; }
  .sc-btn-secondary { background: #f3f4f6; color: #374151; }
  .sc-btn-secondary:hover { background: #e5e7eb; }
  `;

  function addStyle() {
    if (document.getElementById('sc-style')) return;
    const el = document.createElement('style');
    el.id = 'sc-style';
    el.textContent = STYLE;
    document.head.appendChild(el);
  }

  // Animated or drawn images aren't cut: the optimizer leaves an
  // animation whole, and a drawing has no photo to frame.
  const SKIP_TYPES = ['image/gif', 'image/svg+xml'];

  function loadImage(url) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = reject;
      img.src = url;   // browsers turn a phone photo upright, as the server does
    });
  }

  async function askSquareCrop(file) {
    if (!file || !file.type || !file.type.startsWith('image/') || SKIP_TYPES.includes(file.type)) return {};
    const url = URL.createObjectURL(file);
    let img;
    try {
      img = await loadImage(url);
    } catch (_) {
      URL.revokeObjectURL(url);
      return {};
    }
    const W = img.naturalWidth, H = img.naturalHeight;
    if (!W || !H || Math.abs(W - H) <= 1) {
      URL.revokeObjectURL(url);
      return {};
    }
    addStyle();
    return new Promise(resolve => openCropper(file, img, url, resolve));
  }

  function openCropper(file, img, url, resolve) {
    const overlay = document.createElement('div');
    overlay.className = 'sc-overlay';
    overlay.innerHTML = `
      <div class="sc-panel" role="dialog" aria-modal="true" aria-labelledby="sc-title">
        <div class="sc-head">
          <h3 id="sc-title">Crop to a square</h3>
          <p>Product photos are shown square on the website. Drag the frame to
          choose what to keep, and drag a corner to resize it.
          <span class="sc-name"></span></p>
        </div>
        <div class="sc-stage">
          <div class="sc-frame">
            <span class="sc-handle" data-corner="nw"></span>
            <span class="sc-handle" data-corner="ne"></span>
            <span class="sc-handle" data-corner="sw"></span>
            <span class="sc-handle" data-corner="se"></span>
          </div>
        </div>
        <div class="sc-actions">
          <button type="button" class="sc-btn sc-btn-secondary" data-action="skip">Don't upload this photo</button>
          <button type="button" class="sc-btn sc-btn-primary" data-action="crop">Crop and upload</button>
        </div>
      </div>`;
    overlay.querySelector('.sc-name').textContent = file.name;
    const stage = overlay.querySelector('.sc-stage');
    const frame = overlay.querySelector('.sc-frame');
    stage.insertBefore(img, frame);
    document.body.appendChild(overlay);

    // Frame in displayed pixels; turned into fractions on the way out.
    let dw = img.clientWidth, dh = img.clientHeight;
    let size = Math.min(dw, dh);
    // Where the storefront would cut on its own: centred, keeping the bottom.
    let x = (dw - size) / 2, y = dh - size;
    const minSize = () => Math.max(40, Math.min(dw, dh) * 0.15);

    function draw() {
      frame.style.left = `${x}px`;
      frame.style.top = `${y}px`;
      frame.style.width = frame.style.height = `${size}px`;
    }
    draw();

    // The window can be resized while the cropper is open: keep the frame
    // over the same part of the photo.
    function refit() {
      const nw = img.clientWidth, nh = img.clientHeight;
      if (!nw || !nh || (nw === dw && nh === dh)) return;
      const k = nw / dw;
      x *= k; y *= k; size *= k; dw = nw; dh = nh;
      draw();
    }
    window.addEventListener('resize', refit);

    let drag = null;
    stage.addEventListener('pointerdown', e => {
      const corner = e.target.dataset && e.target.dataset.corner;
      if (!corner && e.target !== frame) return;
      e.preventDefault();
      stage.setPointerCapture(e.pointerId);
      drag = { corner, px: e.clientX, py: e.clientY, x, y, size };
    });
    stage.addEventListener('pointermove', e => {
      if (!drag) return;
      const dx = e.clientX - drag.px, dy = e.clientY - drag.py;
      if (!drag.corner) {
        x = Math.min(Math.max(drag.x + dx, 0), dw - size);
        y = Math.min(Math.max(drag.y + dy, 0), dh - size);
      } else {
        // The corner opposite the one held stays put.
        const right = drag.corner.includes('w'), bottom = drag.corner.includes('n');
        const ax = right ? drag.x + drag.size : drag.x;
        const ay = bottom ? drag.y + drag.size : drag.y;
        const gx = right ? -dx : dx, gy = bottom ? -dy : dy;
        let s = drag.size + Math.max(gx, gy);
        const room = Math.min(right ? ax : dw - ax, bottom ? ay : dh - ay);
        s = Math.min(Math.max(s, minSize()), room);
        size = s;
        x = right ? ax - s : ax;
        y = bottom ? ay - s : ay;
      }
      draw();
    });
    const endDrag = () => { drag = null; };
    stage.addEventListener('pointerup', endDrag);
    stage.addEventListener('pointercancel', endDrag);

    function finish(answer) {
      window.removeEventListener('resize', refit);
      document.removeEventListener('keydown', onKey, true);
      overlay.remove();
      URL.revokeObjectURL(url);
      resolve(answer);
    }
    function crop() {
      const f = v => Math.min(Math.max(v, 0), 1).toFixed(6);
      finish({ crop: [f(x / dw), f(y / dh), f(size / dw), f(size / dh)].join(',') });
    }
    function onKey(e) {
      if (e.key === 'Escape') { e.stopPropagation(); finish({ skip: true }); }
      else if (e.key === 'Enter') { e.preventDefault(); crop(); }
    }
    document.addEventListener('keydown', onKey, true);
    overlay.querySelector('[data-action="crop"]').addEventListener('click', crop);
    overlay.querySelector('[data-action="skip"]').addEventListener('click', () => finish({ skip: true }));
    overlay.querySelector('[data-action="crop"]').focus();
  }

  window.askSquareCrop = askSquareCrop;
})();
