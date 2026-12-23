// "Attach an item" menu (components/attach_menu.html).
//
// With a mouse the menu opens on hover and a click on the button keeps it
// open; on touch a tap toggles it. Everything is delegated from document,
// so menus swapped in by htmx (the order's customer card) work unchanged.
//
// Picking an item fires a cancelable "attach-menu:pick" on the menu. A page
// that handles an item its own way calls preventDefault(); otherwise:
//   note  the menu turns into a note box, saved on the record
//   task  the shared task sidebar, with the record under "Attach to"
//   file  pick files, uploaded into the record's files
(function () {
  if (window.NjAttachMenu) return;

  const HOVER = window.matchMedia('(hover: hover) and (pointer: fine)');
  const MENU = '[data-attach-menu]';
  const closeTimers = new WeakMap();

  function pop(menu) { return menu.querySelector('[data-attach-pop]'); }
  function noting(menu) { return pop(menu).classList.contains('noting'); }

  // Keeps the box inside the window: the order card's paperclip sits part
  // way across a narrow column, so a box opening from it would run off the
  // right edge (and the wider note box more so).
  const EDGE = 12;
  function fit(menu) {
    const p = pop(menu);
    p.style.transform = '';
    const box = p.getBoundingClientRect();
    const view = document.documentElement.clientWidth;
    let shift = 0;
    if (box.right > view - EDGE) shift = view - EDGE - box.right;
    if (box.left + shift < EDGE) shift = EDGE - box.left;
    if (shift) p.style.transform = `translateX(${shift}px)`;
  }

  function open(menu) {
    clearTimeout(closeTimers.get(menu));
    document.querySelectorAll(MENU + '.open').forEach(m => { if (m !== menu) close(m); });
    const wasOpen = !pop(menu).hidden;
    pop(menu).hidden = false;
    menu.classList.add('open');
    if (!wasOpen) fit(menu);
  }

  function close(menu) {
    const p = pop(menu);
    p.hidden = true;
    p.classList.remove('noting');
    p.style.transform = '';
    menu.querySelector('[data-attach-items]').hidden = false;
    menu.querySelector('[data-attach-note]').hidden = true;
    menu.classList.remove('open');
  }

  function toast(msg) {
    const el = document.getElementById('toastNotification');
    if (!el) { alert(msg); return; }
    el.querySelector('.toast-message-global').textContent = msg;
    el.classList.add('show');
    setTimeout(() => el.classList.remove('show'), 4000);
  }

  function csrf(menu) {
    const input = menu.querySelector('[name=csrfmiddlewaretoken]');
    return input ? input.value : '';
  }

  function showNote(menu) {
    const p = pop(menu);
    p.classList.add('noting');
    menu.querySelector('[data-attach-items]').hidden = true;
    const form = menu.querySelector('[data-attach-note]');
    form.hidden = false;
    fit(menu);
    form.querySelector('textarea').focus();
  }

  const DEFAULTS = {
    note: showNote,
    task(menu) {
      close(menu);
      if (typeof openTaskSidebar !== 'function') return;
      openTaskSidebar();
      setTaskAttachment(menu.dataset.kind, menu.dataset.pk, menu.dataset.name);
    },
    file(menu) {
      close(menu);
      menu.querySelector('[data-attach-files]').click();
    },
  };

  // Hover: mouseover/mouseout bubble, so one pair serves every menu.
  document.addEventListener('mouseover', (e) => {
    if (!HOVER.matches) return;
    const menu = e.target.closest(MENU);
    if (menu) open(menu);
  });
  document.addEventListener('mouseout', (e) => {
    if (!HOVER.matches) return;
    const menu = e.target.closest(MENU);
    if (!menu || menu.contains(e.relatedTarget)) return;
    // A note being written stays open until it is saved or cancelled.
    if (noting(menu)) return;
    // A short grace period so a slightly wide mouse move doesn't snap it shut.
    closeTimers.set(menu, setTimeout(() => close(menu), 250));
  });

  document.addEventListener('click', (e) => {
    document.querySelectorAll(MENU + '.open').forEach(m => {
      if (m.contains(e.target)) return;
      // A stray click doesn't throw away a note half written.
      if (noting(m) && m.querySelector('[data-attach-note] textarea').value.trim()) return;
      close(m);
    });
    const menu = e.target.closest(MENU);
    if (!menu) return;

    if (e.target.closest('[data-attach-toggle]')) {
      if (HOVER.matches || pop(menu).hidden) open(menu); else close(menu);
      return;
    }
    if (e.target.closest('[data-attach-note-cancel]')) { close(menu); return; }

    const item = e.target.closest('[data-attach-items] button, [data-attach-items] a');
    if (!item) return;
    const name = item.dataset.attachItem;
    const pick = new CustomEvent('attach-menu:pick', {
      bubbles: true, cancelable: true,
      detail: { item: name, kind: menu.dataset.kind, pk: menu.dataset.pk, name: menu.dataset.name },
    });
    if (name && menu.dispatchEvent(pick) && DEFAULTS[name]) {
      DEFAULTS[name](menu);
    } else if (name !== 'note') {
      // The page's own items (and handled ones) close the menu behind them.
      close(menu);
    }
  });

  document.addEventListener('keydown', (e) => {
    const menu = e.target.closest && e.target.closest(MENU);
    if (!menu) return;
    if (e.key === 'Escape') { close(menu); return; }
    const form = e.target.closest('[data-attach-note]');
    if (form && (e.metaKey || e.ctrlKey) && e.key === 'Enter') {
      e.preventDefault();
      form.requestSubmit();
    }
  });

  document.addEventListener('submit', async (e) => {
    const form = e.target.closest('[data-attach-note]');
    if (!form) return;
    e.preventDefault();
    const menu = form.closest(MENU);
    const content = form.querySelector('textarea').value.trim();
    if (!content) return;
    const submit = form.querySelector('[type=submit]');
    submit.disabled = true;
    let ok = false;
    try {
      // The record page saves a note from an htmx post and answers 200.
      const res = await fetch(form.action, {
        method: 'POST', body: new FormData(form), credentials: 'same-origin',
        headers: { 'X-CSRFToken': csrf(menu), 'HX-Request': 'true' },
      });
      ok = res.ok;
    } catch (err) { /* network: report the failure below */ }
    submit.disabled = false;
    if (!ok) { toast(menu.dataset.tNoteFailed); return; }
    form.querySelector('textarea').value = '';
    close(menu);
    toast(menu.dataset.tNoteSaved);
    menu.dispatchEvent(new CustomEvent('attach-menu:note-saved', {
      bubbles: true,
      detail: { kind: menu.dataset.kind, pk: menu.dataset.pk, name: menu.dataset.name },
    }));
  });

  document.addEventListener('change', async (e) => {
    const input = e.target.closest('[data-attach-files]');
    if (!input || !input.files.length) return;
    const menu = input.closest(MENU);
    const fd = new FormData();
    Array.from(input.files).forEach(f => fd.append('files', f));
    input.value = '';
    let msg = menu.dataset.tFailed;
    try {
      const res = await fetch(menu.dataset.uploadUrl, {
        method: 'POST', body: fd, credentials: 'same-origin',
        headers: { 'X-CSRFToken': csrf(menu) },
      });
      if (res.ok) {
        // A rejected file is named in the HX-Trigger header (crm.views).
        const trig = res.headers.get('HX-Trigger');
        msg = trig ? JSON.parse(trig).attachmentError : menu.dataset.tFiled;
      }
    } catch (err) { /* network: keep the failure message */ }
    toast(msg);
  });

  window.NjAttachMenu = { open, close };
})();
