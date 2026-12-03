/* A new variant's values — components/variant_values.html, one script for
   every page that adds a variant (marketing.variant_sku).

     var box = NejumVariantValues.box(element);
     box.read(sku);       // fill from a typed SKU; resolves with what the
                          // server read: {product, parent, exists, from, values, unread}
     box.set(values);     // [{attribute, value}] — e.g. what a label said
     box.values();        // [[attribute, value]] to send on save
     box.clear();

   A row per value: which attribute, and the value as the catalog stores
   it. Typing a value offers the attribute's stored values and their
   wordings in every language, so "kris" offers Kristal · crystal and
   crystal is kept. A typed SKU is read by the server from the variant it
   is a change of (1026.V106-320-CRYSTAL = 1026.V106-320 + crystal); a
   part nothing names comes back as a marked row for a person to finish,
   and a part the catalog has more than one meaning for comes back as a
   marked row offering only those meanings — nothing is picked for it.
   Rows somebody edited are not overwritten by a later read. */
(function () {
  if (window.NejumVariantValues) return;

  function esc(s) {
    var d = document.createElement('div'); d.textContent = s == null ? '' : String(s); return d.innerHTML;
  }

  function box(el) {
    if (el._nvv) return el._nvv;
    var T = {}; Object.keys(el.dataset).forEach(function (k) {
      if (/^t[A-Z]/.test(k)) T[k.charAt(1).toLowerCase() + k.slice(2)] = el.dataset[k];
    });
    var ATTRS = []; try { ATTRS = JSON.parse(el.dataset.attrs || '[]'); } catch (_) {}
    var rows = el.querySelector('.nvv-rows');
    var note = el.querySelector('.nvv-note');
    var touched = false;
    var readSeq = 0;
    var listeners = [];

    function label(name) {
      var a = ATTRS.filter(function (x) { return x[0] === name; })[0];
      return a ? a[1] : name;
    }
    function changed() { listeners.forEach(function (fn) { try { fn(); } catch (_) {} }); }

    function attrSelect(current, choices) {
      if (choices && choices.length) {
        // Only what this part could be, with how many variants say so.
        return '<select class="nvv-attr" aria-label="' + esc(T.attribute || '') + '">' +
          '<option value="">' + esc(T.choose || '…') + '</option>' +
          choices.map(function (c) {
            return '<option value="' + esc(c.attribute) + '" data-value="' + esc(c.value) + '">' +
              esc(label(c.attribute)) + ' · ' + esc(c.value) + ' (' + esc(c.uses) + ')</option>';
          }).join('') + '</select>';
      }
      var names = ATTRS.map(function (a) { return a[0]; });
      var opts = '<option value="">' + esc(T.choose || '…') + '</option>';
      if (current && names.indexOf(current) === -1) opts += '<option value="' + esc(current) + '" selected>' + esc(current) + '</option>';
      opts += ATTRS.map(function (a) {
        return '<option value="' + esc(a[0]) + '"' + (a[0] === current ? ' selected' : '') + '>' + esc(a[1]) + '</option>';
      }).join('');
      return '<select class="nvv-attr" aria-label="' + esc(T.attribute || '') + '">' + opts + '</select>';
    }

    function addRow(r) {
      r = r || {};
      var row = document.createElement('div');
      row.className = 'nvv-row' + (r.unread ? ' unread' : '');
      row.innerHTML = attrSelect(r.attribute || '', r.choices) +
        '<div class="nvv-val-box"><input class="nvv-val" type="text" autocomplete="off" value="' + esc(r.value || '') +
          '" placeholder="' + esc(T.value || '') + '"><div class="nvv-sugg" hidden></div></div>' +
        '<button type="button" class="nvv-x" title="' + esc(T.remove || '') + '" aria-label="' + esc(T.remove || '') + '">&times;</button>';
      if (r.unread) row.title = (r.choices && r.choices.length ? T.ask : T.unread) || '';
      rows.appendChild(row);
      return row;
    }

    function set(values, opts) {
      rows.innerHTML = '';
      (values || []).forEach(function (v) { addRow(v); });
      if (!rows.children.length) addRow();
      touched = false;
      if (!opts || !opts.keepNote) showNote('');
      changed();
    }

    function showNote(html) { note.innerHTML = html || ''; note.hidden = !html; }

    function values() {
      var out = [];
      rows.querySelectorAll('.nvv-row').forEach(function (row) {
        var a = row.querySelector('.nvv-attr').value.trim();
        var v = row.querySelector('.nvv-val').value.trim();
        if (a && v) out.push([a, v]);
      });
      return out;
    }

    // A row with a value and no attribute can't be saved: say so.
    function missing() {
      var out = [];
      rows.querySelectorAll('.nvv-row').forEach(function (row) {
        var a = row.querySelector('.nvv-attr').value.trim();
        var v = row.querySelector('.nvv-val').value.trim();
        if (v && !a) out.push(v);
      });
      return out;
    }

    function read(sku) {
      var mine = ++readSeq;
      sku = (sku || '').trim();
      if (!sku) return Promise.resolve(null);
      return fetch(el.dataset.readUrl + '?sku=' + encodeURIComponent(sku), {
        credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest' }
      }).then(function (r) { return r.json(); }).then(function (d) {
        if (mine !== readSeq) return null;
        // What a person typed stands: the read neither refills the rows
        // nor says where values came from that are not in them.
        if (touched) return d;
        if (d && d.values && d.values.length) {
          set(d.values.map(function (v) {
            var ask = v.choices && v.choices.length;
            return { attribute: v.attribute, value: v.value, choices: v.choices,
                     unread: v.source === null || !!ask };
          }), { keepNote: true });
        }
        var bits = [];
        if (d && d.exists) bits.push(esc(T.exists || '').replace('{sku}', '<b>' + esc(d.sku) + '</b>'));
        else if (d && d.from) bits.push(esc(T.from || '').replace('{sku}', '<b>' + esc(d.from) + '</b>'));
        if (d && d.unread && d.unread.length) {
          bits.push('<span class="nvv-warn">' + esc(T.unreadNote || '').replace('{parts}', '<b>' + esc(d.unread.join(', ')) + '</b>') + '</span>');
        }
        if (d && d.ask && d.ask.length) {
          bits.push('<span class="nvv-warn">' + esc(T.askNote || '').replace('{parts}', '<b>' + esc(d.ask.join(', ')) + '</b>') + '</span>');
        }
        showNote(bits.join(' '));
        return d;
      }).catch(function () { return null; });
    }

    function clear() { readSeq++; set([]); }

    // ── Typing a value offers what the catalog has ──────────────────
    var suggTimer = null, suggSeq = 0;
    function suggest(input) {
      var row = input.closest('.nvv-row');
      var list = row.querySelector('.nvv-sugg');
      var attr = row.querySelector('.nvv-attr').value;
      var q = input.value.trim();
      clearTimeout(suggTimer);
      var mine = ++suggSeq;
      if (!attr || !q) { list.hidden = true; return; }
      suggTimer = setTimeout(function () {
        fetch(el.dataset.suggestUrl + '?attribute=' + encodeURIComponent(attr) + '&q=' + encodeURIComponent(q), {
          credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest' }
        }).then(function (r) { return r.json(); }).then(function (d) {
          if (mine !== suggSeq) return;
          var res = (d && d.results) || [];
          if (!res.length) { list.hidden = true; return; }
          list.innerHTML = res.slice(0, 8).map(function (s) {
            var shown = s.label && s.label.toLowerCase() !== String(s.value).toLowerCase()
              ? esc(s.label) + ' <small>· ' + esc(s.value) + '</small>' : esc(s.value);
            return '<button type="button" class="nvv-pick" data-value="' + esc(s.value) + '">' + shown + '</button>';
          }).join('');
          list.hidden = false;
        }).catch(function () { list.hidden = true; });
      }, 200);
    }
    // A whole word a wording knows becomes its stored value on leaving.
    function settle(input) {
      var row = input.closest('.nvv-row');
      var attr = row.querySelector('.nvv-attr').value;
      var q = input.value.trim();
      if (!attr || !q) return;
      fetch(el.dataset.suggestUrl + '?attribute=' + encodeURIComponent(attr) + '&q=' + encodeURIComponent(q), {
        credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest' }
      }).then(function (r) { return r.json(); }).then(function (d) {
        if (d && d.exact && input.value.trim() === q && d.exact !== q) { input.value = d.exact; changed(); }
      }).catch(function () {});
    }

    el.addEventListener('input', function (e) {
      if (!e.target.classList.contains('nvv-val')) return;
      touched = true;
      e.target.closest('.nvv-row').classList.remove('unread');
      suggest(e.target);
      changed();
    });
    el.addEventListener('change', function (e) {
      if (!e.target.classList.contains('nvv-attr')) return;
      touched = true;
      // A meaning picked from a part's choices brings its stored value.
      var opt = e.target.selectedOptions && e.target.selectedOptions[0];
      if (opt && opt.dataset.value) e.target.closest('.nvv-row').querySelector('.nvv-val').value = opt.dataset.value;
      e.target.closest('.nvv-row').classList.remove('unread');
      changed();
    });
    el.addEventListener('focusout', function (e) {
      if (!e.target.classList.contains('nvv-val')) return;
      var input = e.target;
      // Let a click on a suggestion land before the list shuts.
      setTimeout(function () {
        var list = input.closest('.nvv-row') && input.closest('.nvv-row').querySelector('.nvv-sugg');
        if (list) list.hidden = true;
      }, 150);
      settle(input);
    });
    el.addEventListener('mousedown', function (e) {
      if (e.target.closest('.nvv-pick')) e.preventDefault();
    });
    el.addEventListener('click', function (e) {
      var pick = e.target.closest('.nvv-pick');
      if (pick) {
        var row = pick.closest('.nvv-row');
        row.querySelector('.nvv-val').value = pick.dataset.value;
        row.querySelector('.nvv-sugg').hidden = true;
        touched = true;
        changed();
        return;
      }
      if (e.target.closest('.nvv-x')) {
        e.target.closest('.nvv-row').remove();
        if (!rows.children.length) addRow();
        touched = true;
        changed();
        return;
      }
      if (e.target.closest('.nvv-add')) {
        addRow().querySelector('.nvv-attr').focus();
        touched = true;
      }
    });

    set([]);
    el._nvv = {
      read: read, set: set, values: values, missing: missing, clear: clear,
      note: showNote,
      onChange: function (fn) { listeners.push(fn); },
    };
    return el._nvv;
  }

  window.NejumVariantValues = { box: box };
})();
