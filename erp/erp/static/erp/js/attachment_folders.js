/* A record's folders in its files list — components/attachment_folders.html,
   one script for every list that shows them (the files box, a CRM record's
   Files group).

     NejumFolders.bind(listElement, {
       post: function (formData) { ... },          // send a folder `action`, swap the list in
       upload: function (files, folderId) { ... }, // upload into that folder, swap the list in
     });

   The host owns the route and the swap; this owns the clicks, the drags,
   which folders are open and which files are ticked (to move or delete
   several at once). The list is replaced whole after every
   change, so everything here is delegated from `listElement`, and the open
   folders are opened again whenever its content is swapped. */
(function () {
  if (window.NejumFolders) return;

  var FILE_TYPE = 'application/x-nejum-file';
  var FOLDER_TYPE = 'application/x-nejum-folder';

  function bind(list, host) {
    var open = {};
    // The list itself is the place outside every folder: padded, and
    // outlined while something is dragged, lit when a drop would land there.
    list.classList.add('af-root');

    function strings() {
      var el = list.querySelector('[data-af-strings]');
      return el ? el.dataset : {};
    }
    function failed() { alert(strings().tFailed || 'Failed'); }
    function act(fields) {
      var body = new FormData();
      Object.keys(fields).forEach(function (k) {
        [].concat(fields[k]).forEach(function (v) { body.append(k, v); });
      });
      // Resolves true once the list is back, false (said aloud) if not.
      return Promise.resolve()
        .then(function () { return host.post(body); })
        .then(function () { return true; }, function () { failed(); return false; });
    }
    function upload(files, folder) {
      if (!files || !files.length) return;
      open[folder] = true;
      Promise.resolve(host.upload(Array.prototype.slice.call(files), folder)).catch(failed);
    }
    function folderOf(el) { return el && el.closest('[data-af-folder]'); }

    function setOpen(folder, isOpen) {
      var body = folder.querySelector(':scope > .af-body');
      var toggle = folder.querySelector(':scope > .af-head [data-af-toggle]');
      body.hidden = !isOpen;
      folder.classList.toggle('open', isOpen);
      toggle.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
      if (isOpen) open[folder.dataset.afFolder] = true;
      else delete open[folder.dataset.afFolder];
    }
    function reopen() {
      list.querySelectorAll('[data-af-folder]').forEach(function (folder) {
        if (open[folder.dataset.afFolder] && !folder.classList.contains('open')) setOpen(folder, true);
      });
    }
    // Ticked files, by id. They stay ticked across a swap of the list (an
    // upload, a rename) and are let go once moved or deleted.
    var picked = {};
    var lastPick = null;
    function pickedIds() { return Object.keys(picked); }
    function boxes() { return Array.prototype.slice.call(list.querySelectorAll('[data-af-pick]')); }
    function syncPicks() {
      var present = {};
      boxes().forEach(function (box) {
        present[box.value] = true;
        box.checked = !!picked[box.value];
        box.closest('[data-af-file]').classList.toggle('af-picked', box.checked);
      });
      Object.keys(picked).forEach(function (id) { if (!present[id]) delete picked[id]; });
      list.querySelectorAll('[data-af-pick-folder]').forEach(function (all) {
        var inside = folderOf(all).querySelectorAll('[data-af-pick]');
        var ticked = Array.prototype.filter.call(inside, function (b) { return b.checked; }).length;
        all.checked = ticked > 0 && ticked === inside.length;
        all.indeterminate = ticked > 0 && ticked < inside.length;
      });
      var n = pickedIds().length;
      var bar = list.querySelector('.af-selbar');
      if (!bar) return;
      bar.hidden = n === 0;
      list.querySelector('.af-bar').classList.toggle('picking', n > 0);
      bar.querySelector('.af-selcount').textContent = (strings().tSelected || '{n}').replace('{n}', n);
    }
    function clearPicks() { picked = {}; lastPick = null; syncPicks(); }
    // The bar's move always lets the ticks go; a drag only when it carried
    // ticked files (one unticked row dragged leaves the others ticked).
    function moveFiles(ids, target, letGo) {
      if (target && target !== '0') open[target] = true;
      return act({ action: 'move', file: ids, folder: target }).then(function (ok) {
        if (ok && (letGo || ids.length > 1)) clearPicks();
      });
    }

    new MutationObserver(function () { reopen(); syncPicks(); }).observe(list, { childList: true });

    // A name typed in place: Enter saves, Escape (or leaving it empty) drops it.
    function nameInput(value, onSave, onCancel) {
      var input = document.createElement('input');
      input.type = 'text';
      input.className = 'af-input';
      input.maxLength = 120;
      input.value = value || '';
      input.placeholder = strings().tName || '';
      var done = false;
      function finish(save) {
        if (done) return;
        done = true;
        var name = input.value.trim();
        if (save && name && name !== (value || '')) onSave(name);
        else onCancel();
      }
      input.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') { e.preventDefault(); finish(true); }
        if (e.key === 'Escape') { e.preventDefault(); finish(false); }
      });
      input.addEventListener('blur', function () { finish(true); });
      // Clicks in the box must not reach the folder head's toggle.
      input.addEventListener('click', function (e) { e.stopPropagation(); });
      return input;
    }

    list.addEventListener('click', function (e) {
      var btn;
      // Shift-click ticks (or unticks) everything between this box and the
      // last one clicked. The box has already flipped when this runs.
      if (e.target.matches('[data-af-pick]')) {
        var all = boxes();
        if (e.shiftKey && lastPick && all.indexOf(lastPick) >= 0) {
          var a = all.indexOf(lastPick), b = all.indexOf(e.target);
          all.slice(Math.min(a, b), Math.max(a, b) + 1).forEach(function (box) {
            if (e.target.checked) picked[box.value] = true; else delete picked[box.value];
          });
        }
        lastPick = e.target;
        return;
      }
      if (e.target.closest('[data-af-clear]')) { clearPicks(); return; }
      if (e.target.closest('[data-af-bulk-delete]')) {
        var ids = pickedIds(), t0 = strings();
        var q = ids.length === 1 ? t0.tDeleteFile : (t0.tDeleteFiles || '').replace('{n}', ids.length);
        if (ids.length && confirm(q)) {
          act({ action: 'delete_files', file: ids }).then(function (ok) { if (ok) clearPicks(); });
        }
        return;
      }
      // A file's name, edited in place without its ending (.pdf), which
      // the server keeps whatever is typed. Enter puts the name up at once.
      if ((btn = e.target.closest('[data-af-rename-file]'))) {
        var frow = btn.closest('[data-af-file]');
        var link = frow.querySelector('.nf-doc-name, .od-file-name');
        if (!link || link.hidden) return;
        var full = link.textContent.trim();
        var dot = full.lastIndexOf('.');
        var ending = dot > 0 ? full.slice(dot) : '';
        var stem = ending ? full.slice(0, dot) : full;
        var closeFile = function () { fileBox.remove(); link.hidden = false; frow.draggable = true; };
        var fileBox = nameInput(stem, function (name) {
          var typedEnding = ending && name.toLowerCase().slice(-ending.length) === ending.toLowerCase();
          link.textContent = typedEnding ? name : name + ending;
          closeFile();
          frow.classList.add('af-saving');
          act({ action: 'rename_file', file: frow.dataset.afFile, name: name }).then(function (ok) {
            if (ok) return;
            link.textContent = full;
            frow.classList.remove('af-saving');
          });
        }, closeFile);
        fileBox.classList.add('af-file-input');
        fileBox.placeholder = '';
        // A draggable row would take a drag across the text for a move.
        frow.draggable = false;
        link.hidden = true;
        link.after(fileBox);
        fileBox.focus();
        fileBox.select();
        return;
      }
      if ((btn = e.target.closest('[data-af-new]'))) {
        if (list.querySelector('.af-folder.af-draft')) return;
        // The bar's button makes one at the top; a folder's, one inside it.
        var parent = btn.hasAttribute('data-af-top') ? null : folderOf(btn);
        var parentId = parent ? parent.dataset.afFolder : '';
        var draft = document.createElement('div');
        draft.className = 'af-folder af-draft';
        draft.innerHTML = '<div class="af-head"><i class="fa fa-folder af-ico"></i></div>';
        // Enter shows the folder under its name at once; the list the
        // server answers with replaces it (slow over a remote database).
        var input = nameInput('', function (name) {
          var shown = document.createElement('span');
          shown.className = 'af-name';
          shown.textContent = name;
          input.replaceWith(shown);
          draft.classList.add('af-saving');
          act({ action: 'new_folder', name: name, parent: parentId }).then(function (ok) { if (!ok) draft.remove(); });
        }, function () { draft.remove(); });
        draft.querySelector('.af-head').appendChild(input);
        if (parent) {
          setOpen(parent, true);
          parent.querySelector(':scope > .af-body').prepend(draft);
        } else {
          btn.closest('.af-bar').after(draft);
        }
        input.focus();
        return;
      }
      var folder = folderOf(e.target);
      if (!folder) return;
      var id = folder.dataset.afFolder;
      if (e.target.closest('[data-af-toggle]')) {
        setOpen(folder, !folder.classList.contains('open'));
        return;
      }
      if (e.target.closest('[data-af-rename]')) {
        // The name sits inside the toggle button, and a text box cannot:
        // the button steps aside while the box is up.
        var head = folder.querySelector(':scope > .af-head');
        var label = head.querySelector('[data-af-toggle]');
        if (label.hidden) return;
        var shown = label.querySelector('.af-name');
        var before = folder.dataset.name;
        // A draggable head would take a drag across the text for a move.
        head.draggable = false;
        function closeBox() { rename.remove(); label.hidden = false; head.draggable = true; }
        // Enter puts the new name up at once, as for a new folder; a name
        // the server refuses comes back with its list, the old name in it.
        var rename = nameInput(before, function (name) {
          shown.textContent = name;
          folder.dataset.name = name;
          closeBox();
          folder.classList.add('af-saving');
          act({ action: 'rename_folder', folder: id, name: name }).then(function (ok) {
            if (ok) return;
            shown.textContent = before;
            folder.dataset.name = before;
            folder.classList.remove('af-saving');
          });
        }, closeBox);
        label.hidden = true;
        label.after(rename);
        rename.focus();
        rename.select();
        return;
      }
      if (e.target.closest('[data-af-delete]')) {
        var t = strings();
        var holds = +folder.dataset.count || +folder.dataset.children;
        var ask = (holds ? t.tDeleteFull : t.tDelete) || '';
        if (confirm(ask.replace('{name}', folder.dataset.name))) {
          delete open[id];
          act({ action: 'delete_folder', folder: id });
        }
        return;
      }
      var adder = e.target.closest('[data-af-add]');
      if (adder) {
        var picker = document.createElement('input');
        picker.type = 'file';
        picker.multiple = true;
        // "photos" opens the phone's gallery; plain files opens its file browser.
        if (adder.dataset.afAdd === 'photos') picker.accept = 'image/*';
        picker.addEventListener('change', function () { upload(picker.files, id); });
        picker.click();
      }
    });

    list.addEventListener('change', function (e) {
      var el = e.target;
      if (el.matches('[data-af-pick]')) {
        if (el.checked) picked[el.value] = true; else delete picked[el.value];
        syncPicks();
      } else if (el.matches('[data-af-pick-folder]')) {
        folderOf(el).querySelectorAll('[data-af-pick]').forEach(function (box) {
          if (el.checked) picked[box.value] = true; else delete picked[box.value];
        });
        syncPicks();
      } else if (el.matches('[data-af-bulk-move]')) {
        var target = el.value;
        el.value = '';
        moveFiles(pickedIds(), target, true);
      }
    });

    // Dragging: a file row (with the other ticked ones) onto a folder
    // moves it there, and onto the list outside any folder takes it out. A
    // folder, dragged by its head, goes inside the folder it is dropped on,
    // or back to the top. Files from the computer dropped on a folder are
    // uploaded into it.
    var draggingFolder = null;
    function dragOn() {
      list.dataset.tRoot = strings().tRoot || '';
      list.classList.add('af-drag-on');
    }
    var dimTimer = null;
    function lightUp(folder, root) {
      clearTimeout(dimTimer);
      list.querySelectorAll('.af-folder.over').forEach(function (f) {
        if (f !== folder) f.classList.remove('over');
      });
      if (folder) folder.classList.add('over');
      list.classList.toggle('over-root', !!root);
    }
    list.addEventListener('dragstart', function (e) {
      var row = e.target.closest && e.target.closest('[data-af-file]');
      if (row) {
        // A ticked row carries every ticked file with it.
        var ids = picked[row.dataset.afFile] ? pickedIds() : [row.dataset.afFile];
        e.dataTransfer.setData(FILE_TYPE, ids.join(','));
        e.dataTransfer.effectAllowed = 'move';
        ids.forEach(function (id) {
          var moving = list.querySelector('[data-af-file="' + id + '"]');
          if (moving) moving.classList.add('af-dragging');
        });
        if (ids.length > 1) dragStack(e, row, ids.length);
        dragOn();
        return;
      }
      var head = e.target.closest && e.target.closest('.af-head');
      var folder = head && folderOf(head);
      if (!folder || folder.classList.contains('af-draft')) return;
      draggingFolder = folder;
      e.dataTransfer.setData(FOLDER_TYPE, folder.dataset.afFolder);
      e.dataTransfer.effectAllowed = 'move';
      folder.classList.add('af-dragging');
      dragOn();
    });
    list.addEventListener('dragend', function () {
      draggingFolder = null;
      list.classList.remove('af-drag-on', 'over-root');
      list.querySelectorAll('.af-dragging').forEach(function (r) { r.classList.remove('af-dragging'); });
      list.querySelectorAll('.af-folder.over').forEach(function (f) { f.classList.remove('over'); });
    });
    // What the pointer carries when several files go together: the row
    // grabbed, with cards stacked behind it and how many files are moving.
    // The browser photographs it at dragstart, so it lives off-screen
    // only for that moment.
    function dragStack(e, row, n) {
      if (!e.dataTransfer.setDragImage) return;
      var name = row.querySelector('.nf-doc-name, .od-file-name');
      var stack = document.createElement('div');
      stack.className = 'af-drag-stack';
      stack.innerHTML = '<span class="af-drag-card"><i class="fa fa-file"></i><span class="af-drag-name"></span></span>' +
        '<span class="af-drag-count"></span>';
      stack.querySelector('.af-drag-name').textContent = name ? name.textContent : '';
      stack.querySelector('.af-drag-count').textContent =
        (strings().tFiles || '{n}').replace('{n}', n);
      document.body.appendChild(stack);
      e.dataTransfer.setDragImage(stack, 16, 16);
      setTimeout(function () { stack.remove(); }, 0);
    }
    function carries(e) {
      var types = Array.prototype.slice.call(e.dataTransfer.types || []);
      return {
        row: types.indexOf(FILE_TYPE) >= 0,
        folder: types.indexOf(FOLDER_TYPE) >= 0,
        files: types.indexOf('Files') >= 0,
      };
    }
    // Where a dragged folder would land: the folder under the pointer, or
    // the top ("") — never itself or a folder inside it (null).
    function folderTarget(folder) {
      if (draggingFolder && folder && draggingFolder.contains(folder)) return null;
      return folder ? folder.dataset.afFolder : '';
    }
    function parentId(folder) {
      var up = folderOf(folder.parentElement);
      return up ? up.dataset.afFolder : '';
    }
    list.addEventListener('dragover', function (e) {
      var what = carries(e);
      var folder = folderOf(e.target);
      // Over itself, a dragged folder lands nowhere: nothing lights.
      if (what.folder && folderTarget(folder) === null) { lightUp(null, false); return; }
      if (what.row || what.folder || (what.files && folder)) {
        e.preventDefault();
        lightUp(folder, !folder && (what.row || what.folder));
      }
    });
    // Crossing from one element to the next fires a leave before the next
    // dragover, and Safari names no element it went to: the light goes out
    // only when no dragover follows, i.e. the pointer left the list.
    list.addEventListener('dragleave', function () {
      clearTimeout(dimTimer);
      dimTimer = setTimeout(function () { lightUp(null, false); }, 80);
    });
    list.addEventListener('drop', function (e) {
      var what = carries(e);
      var folder = folderOf(e.target);
      lightUp(null, false);
      if (what.row) {
        e.preventDefault();
        var files = e.dataTransfer.getData(FILE_TYPE).split(',').filter(Boolean);
        var target = folder ? folder.dataset.afFolder : '';
        // Dropped back where every one of them already is: nothing to do.
        var moving = files.some(function (id) {
          var from = folderOf(list.querySelector('[data-af-file="' + id + '"]'));
          return (from ? from.dataset.afFolder : '') !== target;
        });
        if (moving) moveFiles(files, target);
      } else if (what.folder) {
        e.preventDefault();
        var dragged = draggingFolder;
        var into = folderTarget(folder);
        if (!dragged || into === null || into === parentId(dragged)) return;
        if (into) open[into] = true;
        act({ action: 'move_folder', folder: dragged.dataset.afFolder, parent: into });
      } else if (what.files && folder) {
        e.preventDefault();
        upload(e.dataTransfer.files, folder.dataset.afFolder);
      }
    });
  }

  window.NejumFolders = { bind: bind };
})();
