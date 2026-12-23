/*
 * Country and phone fields, as on demfirat.com (CountryPicker, PhoneInput).
 *
 * Country: <input name="country" data-country-picker> becomes a box that
 * offers the countries matching what is typed, named in the reader's
 * language, with flags. The input keeps the chosen ISO code ("TR"), so the
 * same country is never "Turkey" in one record and "Türkiye" in another.
 * A value saved before codes (an English name) is read as its code; one
 * that is neither is left as it is until someone picks a country.
 *
 * Phone: a phone box (the dynamic phone rows of the CRM forms, or any
 * <input data-phone-input>) becomes a flag that opens the calling codes,
 * the code, and the number formatted for its country as it is typed. The
 * input keeps the international number ("+905551112233"). A number nobody
 * touches is sent back exactly as it was stored.
 *
 * City: <input name="city" data-city-picker> offers the towns of the
 * form's country, in the reader's language; it keeps the English name.
 *
 * The lists are drawn on <body> (fixed), so a panel or a box with
 * overflow: hidden cannot clip them.
 */
(function () {
  'use strict';

  var CODES = ('AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS ' +
    'BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE ' +
    'EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM ' +
    'HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC ' +
    'LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA ' +
    'NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW ' +
    'SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO ' +
    'TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW').split(' ');
  var IS_CODE = {};
  CODES.forEach(function (c) { IS_CODE[c] = true; });

  function locale() {
    return (document.documentElement.lang || 'en').split('-')[0];
  }

  function flagUrl(code) {
    return (window.NEJUM_FLAGS_URL || '/static/erp/flags/') + code + '.svg';
  }

  function flagImg(code, cls) {
    var img = document.createElement('img');
    img.src = flagUrl(code);
    img.alt = '';
    img.width = 20;
    img.height = 14;
    img.loading = 'lazy';
    img.className = 'cp-flag' + (cls ? ' ' + cls : '');
    img.onerror = function () { img.style.visibility = 'hidden'; };
    return img;
  }

  var namesCache = {};
  function names(lang) {
    if (!namesCache[lang]) {
      var dn;
      try { dn = new Intl.DisplayNames([lang, 'en'], { type: 'region' }); } catch (e) { dn = null; }
      namesCache[lang] = function (code) { return (dn && dn.of(code)) || code; };
    }
    return namesCache[lang];
  }

  function countryName(code) {
    return IS_CODE[code] ? names(locale())(code) : (code || '');
  }

  // Case- and accent-blind, in the reader's casing (Turkish I → ı).
  function searchKey(text) {
    return (text || '').toLocaleLowerCase(locale()).normalize('NFD').replace(/[̀-ͯ]/g, '');
  }

  var optionsCache = {};
  function countryOptions() {
    var lang = locale();
    if (!optionsCache[lang]) {
      optionsCache[lang] = CODES.map(function (code) { return { code: code, name: names(lang)(code) }; })
        .sort(function (a, b) { return a.name.localeCompare(b.name, lang); });
    }
    return optionsCache[lang];
  }

  // A stored value as a code: a code as it is; a country's name in English
  // or in the reader's language ("Russia", "Rusya") as its code; else null.
  var byName = null;
  function toCode(value) {
    var v = (value || '').trim();
    if (!v) return '';
    if (IS_CODE[v.toUpperCase()] && v.length === 2) return v.toUpperCase();
    if (!byName) {
      byName = {};
      ['en', locale()].forEach(function (lang) {
        CODES.forEach(function (code) { byName[searchKey(names(lang)(code))] = code; });
      });
      // Names Intl spells another way.
      byName[searchKey('Turkey')] = 'TR';
    }
    return byName[searchKey(v)] || null;
  }

  // ---------------------------------------------------------------- list
  // One floating list at a time, drawn on <body> under its box.
  var openList = null;

  function closeList() {
    if (openList) {
      openList.el.remove();
      if (openList.onClose) openList.onClose();
      openList = null;
    }
  }

  function placeList(list, anchor) {
    var r = anchor.getBoundingClientRect();
    var below = window.innerHeight - r.bottom;
    list.style.minWidth = r.width + 'px';
    list.style.left = Math.max(8, Math.min(r.left, window.innerWidth - list.offsetWidth - 8)) + 'px';
    if (below < 200 && r.top > below) {
      list.style.top = '';
      list.style.bottom = (window.innerHeight - r.top + 4) + 'px';
      list.style.maxHeight = Math.min(260, r.top - 12) + 'px';
    } else {
      list.style.bottom = '';
      list.style.top = (r.bottom + 4) + 'px';
      list.style.maxHeight = Math.min(260, below - 12) + 'px';
    }
  }

  function showList(anchor, onClose) {
    closeList();
    var list = document.createElement('ul');
    list.className = 'cp-list';
    list.setAttribute('role', 'listbox');
    document.body.appendChild(list);
    openList = { el: list, anchor: anchor, onClose: onClose };
    return list;
  }

  document.addEventListener('mousedown', function (e) {
    if (openList && !openList.el.contains(e.target) && !openList.anchor.contains(e.target)) closeList();
  }, true);
  window.addEventListener('scroll', function (e) {
    if (openList && !openList.el.contains(e.target)) placeList(openList.el, openList.anchor);
  }, true);
  window.addEventListener('resize', function () {
    if (openList) placeList(openList.el, openList.anchor);
  });

  function scrollIntoList(list, i) {
    var li = list.children[i];
    if (li) li.scrollIntoView({ block: 'nearest' });
  }

  // ------------------------------------------------------------- country
  function mountCountry(input) {
    if (input.dataset.cpMounted) return;
    input.dataset.cpMounted = '1';

    var stored = input.value;
    var code = toCode(stored);
    if (code !== null) input.value = code; // a known name becomes its code

    var wrap = document.createElement('div');
    wrap.className = 'cp-picker';
    var box = document.createElement('input');
    box.type = 'text';
    box.className = input.className;
    box.id = input.id;
    input.id = '';
    box.autocomplete = 'off';
    box.setAttribute('role', 'combobox');
    box.setAttribute('aria-autocomplete', 'list');
    box.placeholder = input.placeholder || '';
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(box);
    wrap.appendChild(input);
    input.type = 'hidden';

    var chosenFlag = null;
    var query = null;      // null: not typing
    var matches = [];
    var active = 0;
    var list = null;

    function shown() {
      box.value = query !== null ? query : countryName(input.value);
      if (chosenFlag) { chosenFlag.remove(); chosenFlag = null; }
      if (query === null && IS_CODE[input.value]) {
        chosenFlag = flagImg(input.value, 'cp-chosen');
        wrap.appendChild(chosenFlag);
        box.classList.add('cp-has-flag');
      } else {
        box.classList.remove('cp-has-flag');
      }
    }

    function filter() {
      var all = countryOptions();
      if (!query) return all;
      var key = searchKey(query.trim());
      var starts = all.filter(function (o) { return searchKey(o.name).indexOf(key) === 0 || o.code.toLowerCase() === key; });
      var contains = all.filter(function (o) { return starts.indexOf(o) < 0 && searchKey(o.name).indexOf(key) > 0; });
      return starts.concat(contains);
    }

    function draw() {
      matches = filter();
      if (!list) list = showList(wrap, function () { list = null; });
      list.innerHTML = '';
      if (!matches.length) {
        var empty = document.createElement('li');
        empty.className = 'cp-empty';
        empty.textContent = '—';
        list.appendChild(empty);
      }
      matches.forEach(function (o, i) {
        var li = document.createElement('li');
        li.className = 'cp-option' + (i === active ? ' active' : '') + (o.code === input.value ? ' selected' : '');
        li.setAttribute('role', 'option');
        li.appendChild(flagImg(o.code));
        var name = document.createElement('span');
        name.className = 'cp-name';
        name.textContent = o.name;
        li.appendChild(name);
        if (o.code === input.value) {
          var check = document.createElement('i');
          check.className = 'fas fa-check cp-check';
          li.appendChild(check);
        }
        li.addEventListener('mousedown', function (e) { e.preventDefault(); choose(o.code); });
        li.addEventListener('mouseenter', function () { setActive(i); });
        list.appendChild(li);
      });
      placeList(list, wrap);
    }

    function setActive(i) {
      if (!list) return;
      var prev = list.children[active];
      if (prev) prev.classList.remove('active');
      active = i;
      var next = list.children[active];
      if (next) next.classList.add('active');
    }

    function choose(c) {
      input.value = c;
      query = null;
      closeList();
      shown();
      input.dispatchEvent(new Event('change', { bubbles: true }));
    }

    box.addEventListener('focus', function () {
      active = Math.max(0, countryOptions().findIndex(function (o) { return o.code === input.value; }));
      draw();
      scrollIntoList(list, active);
      box.select();
    });
    box.addEventListener('input', function () {
      query = box.value;
      active = 0;
      // The chosen country's flag leaves the box while a new one is sought.
      if (chosenFlag) { chosenFlag.remove(); chosenFlag = null; box.classList.remove('cp-has-flag'); }
      // Emptying the box clears the country.
      if (!query.trim()) { input.value = ''; input.dispatchEvent(new Event('change', { bubbles: true })); }
      draw();
      if (list) list.scrollTop = 0;
    });
    box.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown') { e.preventDefault(); if (!list) draw(); else { setActive(Math.min(matches.length - 1, active + 1)); scrollIntoList(list, active); } }
      else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(Math.max(0, active - 1)); scrollIntoList(list, active); }
      else if (e.key === 'Enter' && list && matches[active]) { e.preventDefault(); choose(matches[active].code); }
      else if (e.key === 'Escape') { query = null; closeList(); shown(); }
    });
    // Leaving without picking keeps the country already chosen.
    box.addEventListener('blur', function () { query = null; closeList(); shown(); });

    shown();
  }

  // ---------------------------------------------------------------- city
  // <input name="city" data-city-picker> beside a country picker becomes a
  // box offering that country's towns, named in the reader's language and
  // found by any of their names ("Харьков", "Kharkov", "Kharkiv"). The
  // input keeps the English name; a town not on the list is kept as typed.
  // The lists: erp/static/erp/cities/<CC>.json, [[english, turkish,
  // russian], ...], biggest first (operating/cities.py reads the same).
  var cityLists = {};
  function cityList(code, done) {
    if (!IS_CODE[code]) { done([]); return; }
    var entry = cityLists[code];
    if (entry && entry.rows) { done(entry.rows); return; }
    if (entry) { entry.waiting.push(done); return; }
    entry = cityLists[code] = { rows: null, waiting: [done] };
    fetch((window.NEJUM_CITIES_URL || '/static/erp/cities/') + code + '.json')
      .then(function (r) { return r.ok ? r.json() : []; })
      .catch(function () { return []; })
      .then(function (rows) {
        entry.rows = (rows || []).map(function (row) {
          return { en: row[0], tr: row[1] || '', ru: row[2] || '',
                   keys: row.filter(Boolean).map(searchKey) };
        });
        entry.waiting.forEach(function (fn) { fn(entry.rows); });
        entry.waiting = [];
      });
  }

  function cityLabel(row) {
    var lang = locale();
    return (lang === 'tr' && row.tr) || (lang === 'ru' && row.ru) || row.en;
  }

  function mountCity(input) {
    if (input.dataset.cpMounted) return;
    input.dataset.cpMounted = '1';
    var form = input.closest('form') || document;
    var countryInput = form.querySelector('input[name="country"]');

    var wrap = document.createElement('div');
    wrap.className = 'cp-picker';
    var box = document.createElement('input');
    box.type = 'text';
    box.className = input.className;
    box.id = input.id;
    input.id = '';
    box.autocomplete = 'off';
    box.setAttribute('role', 'combobox');
    box.setAttribute('aria-autocomplete', 'list');
    box.placeholder = input.placeholder || '';
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(box);
    wrap.appendChild(input);
    input.type = 'hidden';

    var rows = [];
    var query = null;      // null: not typing
    var matches = [];
    var active = 0;
    var list = null;

    function country() { return countryInput ? toCode(countryInput.value) || '' : ''; }

    function rowOf(value) {
      var key = searchKey(value);
      if (!key) return null;
      for (var i = 0; i < rows.length; i++) if (rows[i].keys.indexOf(key) >= 0) return rows[i];
      return null;
    }

    function shown() {
      var row = rowOf(input.value);
      box.value = query !== null ? query : (row && searchKey(row.en) === searchKey(input.value) ? cityLabel(row) : input.value);
    }

    function filter() {
      if (!query || !query.trim()) return rows.slice(0, 50);
      var key = searchKey(query.trim());
      var starts = [], contains = [];
      for (var i = 0; i < rows.length && starts.length < 50; i++) {
        var ks = rows[i].keys, hit = -1;
        for (var j = 0; j < ks.length; j++) {
          var at = ks[j].indexOf(key);
          if (at === 0) { hit = 0; break; }
          if (at > 0) hit = 1;
        }
        if (hit === 0) starts.push(rows[i]);
        else if (hit === 1 && contains.length < 50) contains.push(rows[i]);
      }
      return starts.concat(contains).slice(0, 50);
    }

    function draw() {
      matches = filter();
      if (!list) list = showList(wrap, function () { list = null; });
      list.innerHTML = '';
      if (!matches.length) {
        var empty = document.createElement('li');
        empty.className = 'cp-empty';
        empty.textContent = country() ? (query && query.trim() ? query.trim() : '—')
                                      : (input.dataset.noCountry || '—');
        list.appendChild(empty);
      }
      matches.forEach(function (row, i) {
        var li = document.createElement('li');
        var picked = searchKey(row.en) === searchKey(input.value);
        li.className = 'cp-option' + (i === active ? ' active' : '') + (picked ? ' selected' : '');
        li.setAttribute('role', 'option');
        var name = document.createElement('span');
        name.className = 'cp-name';
        name.textContent = cityLabel(row);
        li.appendChild(name);
        if (cityLabel(row) !== row.en) {
          var en = document.createElement('span');
          en.className = 'cp-dial-name';
          en.textContent = row.en;
          li.appendChild(en);
        }
        if (picked) {
          var check = document.createElement('i');
          check.className = 'fas fa-check cp-check';
          li.appendChild(check);
        }
        li.addEventListener('mousedown', function (e) { e.preventDefault(); choose(row.en); });
        li.addEventListener('mouseenter', function () { setActive(i); });
        list.appendChild(li);
      });
      placeList(list, wrap);
    }

    function setActive(i) {
      if (!list) return;
      var prev = list.children[active];
      if (prev) prev.classList.remove('active');
      active = i;
      var next = list.children[active];
      if (next) next.classList.add('active');
    }

    function choose(value) {
      input.value = value;
      query = null;
      closeList();
      shown();
      input.dispatchEvent(new Event('change', { bubbles: true }));
    }

    // Leaving after typing: a town the list knows by any name is stored by
    // its English name; any other text is kept as it was typed.
    function settle() {
      if (query === null) return;
      var text = query.trim();
      var row = rowOf(text);
      choose(row ? row.en : text);
    }

    // The country may be picked after the city (it sits below it): a city
    // the new country's list knows by any name is stored by its English
    // name, and any other text stays as typed.
    function load(matchKnown) {
      cityList(country(), function (loaded) {
        rows = loaded;
        var row = matchKnown && input.value ? rowOf(input.value) : null;
        if (row && row.en !== input.value) choose(row.en);
        shown();
        if (list) draw();
      });
    }

    box.addEventListener('focus', function () { active = 0; draw(); box.select(); });
    box.addEventListener('input', function () {
      query = box.value;
      active = 0;
      if (!query.trim()) { input.value = ''; input.dispatchEvent(new Event('change', { bubbles: true })); }
      draw();
      if (list) list.scrollTop = 0;
    });
    box.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown') { e.preventDefault(); if (!list) draw(); else { setActive(Math.min(matches.length - 1, active + 1)); scrollIntoList(list, active); } }
      else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(Math.max(0, active - 1)); scrollIntoList(list, active); }
      else if (e.key === 'Enter' && list) {
        e.preventDefault();
        if (matches[active]) choose(matches[active].en); else settle();
      }
      else if (e.key === 'Escape') { query = null; closeList(); shown(); }
    });
    box.addEventListener('blur', function () { settle(); closeList(); });
    if (countryInput) countryInput.addEventListener('change', function () { load(true); });

    shown();
    load(false);
  }

  // --------------------------------------------------------------- state
  // <input name="state" data-state-picker> becomes a list of the form's
  // country's states, in the reader's language, for the countries whose
  // addresses carry one (operating/states.py); its form group
  // ([data-state-group]) is hidden for every other country. The input
  // keeps the code ("CA").
  var statesData = null, statesWaiting = null;
  function stateLists(done) {
    if (statesData) { done(statesData); return; }
    if (statesWaiting) { statesWaiting.push(done); return; }
    statesWaiting = [done];
    fetch(window.NEJUM_STATES_URL || '/static/erp/states.json')
      .then(function (r) { return r.ok ? r.json() : {}; })
      .catch(function () { return {}; })
      .then(function (data) {
        statesData = data || {};
        statesWaiting.forEach(function (fn) { fn(statesData); });
        statesWaiting = null;
      });
  }

  function mountState(input) {
    if (input.dataset.cpMounted) return;
    input.dataset.cpMounted = '1';
    var form = input.closest('form') || document;
    var countryInput = form.querySelector('input[name="country"]');
    var group = input.closest('[data-state-group]');
    var select = document.createElement('select');
    select.className = input.className;
    select.id = input.id;
    input.id = '';
    input.parentNode.insertBefore(select, input);
    input.type = 'hidden';

    function draw(data) {
      var code = countryInput ? toCode(countryInput.value) || '' : '';
      var rows = data[code] || [];
      if (group) group.hidden = !rows.length;
      // A state from another country goes with it.
      if (!rows.length) { input.value = ''; return; }
      if (input.value && !rows.some(function (r) { return r[0] === input.value.toUpperCase(); })) input.value = '';
      var lang = locale();
      select.innerHTML = '';
      var blank = document.createElement('option');
      blank.value = '';
      blank.textContent = input.dataset.placeholder || '—';
      select.appendChild(blank);
      rows.map(function (r) {
        return { code: r[0], name: (lang === 'tr' && r[2]) || (lang === 'ru' && r[3]) || r[1] };
      }).sort(function (a, b) { return a.name.localeCompare(b.name, lang); })
        .forEach(function (r) {
          var o = document.createElement('option');
          o.value = r.code;
          o.textContent = r.name;
          if (r.code === input.value.toUpperCase()) o.selected = true;
          select.appendChild(o);
        });
    }

    select.addEventListener('change', function () { input.value = select.value; });
    if (countryInput) countryInput.addEventListener('change', function () { stateLists(draw); });
    if (group) group.hidden = true;
    stateLists(draw);
  }

  // --------------------------------------------------------------- phone
  function lib() { return window.libphonenumber; }

  var dialOptionsCache = {};
  function dialOptions() {
    var lang = locale();
    if (!dialOptionsCache[lang]) {
      var L = lib();
      var dialled = {};
      L.getCountries().forEach(function (c) { dialled[c] = true; });
      dialOptionsCache[lang] = countryOptions().filter(function (o) { return dialled[o.code]; })
        .map(function (o) { return { code: o.code, name: o.name, dial: '+' + L.getCountryCallingCode(o.code) }; });
    }
    return dialOptionsCache[lang];
  }

  function dialable(code) {
    try { return !!code && !!lib().getCountryCallingCode(code); } catch (e) { return false; }
  }

  // The country a new number starts with: the form's own country, else
  // the country of the book the page is in (window.NEJUM_BOOK_COUNTRY),
  // else none: the box waits for a code typed with "+" or picked.
  function formCountry(input) {
    var form = input.closest('form');
    var field = form && form.querySelector('input[name="country"]');
    var code = field && toCode(field.value);
    if (dialable(code)) return code;
    var book = (window.NEJUM_BOOK_COUNTRY || '').toUpperCase();
    return dialable(book) ? book : '';
  }

  function mountPhone(input) {
    if (input.dataset.cpMounted || !lib()) return;
    input.dataset.cpMounted = '1';
    var L = lib();

    var original = input.value.trim();
    var parsed = original ? L.parsePhoneNumberFromString(original) : undefined;
    var dial = (parsed && parsed.country) || formCountry(input);
    var digits = parsed ? parsed.nationalNumber : original.replace(/\D/g, '');
    var touched = false;
    // A calling code chosen by hand (a WhatsApp number from another
    // country) is kept when the form's country changes.
    var picked = false;
    // A stored number that does not parse ("66465958") is shown as it is,
    // with no calling code in front of it, until someone edits it.
    var unread = !!original && !parsed;

    var wrap = document.createElement('div');
    wrap.className = 'cp-phone';
    var field = document.createElement('div');
    // Outside the CRM's phone rows (which draw the border themselves) the
    // box borrows the input's own class, so it looks like its neighbours.
    field.className = 'cp-phone-field' +
      (input.closest('.dynamic-field-input-wrapper') ? '' : ' cp-phone-own ' + input.className);
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'cp-phone-country';
    btn.setAttribute('aria-haspopup', 'listbox');
    var flag = flagImg(dial || 'XX');
    // In place of the flag while the number has no country.
    var globe = document.createElement('i');
    globe.className = 'fas fa-globe cp-globe';
    btn.appendChild(globe);
    var chev = document.createElement('i');
    chev.className = 'fas fa-chevron-down cp-chev';
    btn.appendChild(flag);
    btn.appendChild(chev);
    var codeEl = document.createElement('span');
    codeEl.className = 'cp-phone-code';
    var number = document.createElement('input');
    number.type = 'tel';
    number.inputMode = 'tel';
    number.autocomplete = 'off';
    number.className = 'cp-phone-number';
    number.placeholder = input.dataset.placeholder || '555 123 45 67';
    field.appendChild(btn);
    field.appendChild(codeEl);
    field.appendChild(number);
    wrap.appendChild(field);
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    input.style.display = 'none';

    var list = null;
    var active = 0;
    var typed = { text: '', at: 0 };

    function formatted() {
      if (!digits) return '';
      return dial ? new L.AsYouType(dial).input(digits) : digits;
    }

    function shown() {
      if (dial) flag.src = flagUrl(dial);
      flag.style.display = dial ? '' : 'none';
      flag.style.visibility = '';
      globe.style.display = dial ? 'none' : '';
      codeEl.textContent = unread || !dial ? '' : '+' + L.getCountryCallingCode(dial);
      number.value = unread ? original : formatted();
    }

    function send() {
      touched = true;
      unread = false;
      var value = '';
      if (digits && dial) {
        var p = L.parsePhoneNumberFromString(digits, dial);
        value = (p && p.number) || ('+' + L.getCountryCallingCode(dial) + digits);
      } else if (digits) {
        // No country to read it by: kept as typed, as an unread number is.
        value = digits;
      }
      input.value = value;
      input.dispatchEvent(new Event('change', { bubbles: true }));
    }

    number.addEventListener('input', function () {
      var text = number.value;
      // A number pasted with its own "+code" says which country it is.
      if (text.trim().charAt(0) === '+') {
        var intl = L.parsePhoneNumberFromString(text);
        if (intl && intl.country) {
          dial = intl.country;
          picked = true;
          digits = intl.nationalNumber;
          shown(); send();
          return;
        }
      }
      var next = text.replace(/\D/g, '');
      var before = unread ? original : formatted();
      // Deleting a space the formatting put there would only see it put
      // back; take the digit before it instead.
      if (text.length < before.length && next === digits) next = digits.slice(0, -1);
      digits = next;
      shown(); send();
    });

    function setActive(i) {
      if (!list) return;
      var prev = list.children[active];
      if (prev) prev.classList.remove('active');
      active = i;
      var nx = list.children[active];
      if (nx) { nx.classList.add('active'); nx.scrollIntoView({ block: 'nearest' }); }
    }

    function choose(c) {
      dial = c;
      picked = true;
      closeList();
      shown();
      if (digits) send();
      number.focus();
    }

    function open() {
      var opts = dialOptions();
      list = showList(wrap, function () { list = null; chev.classList.remove('up'); });
      chev.classList.add('up');
      active = Math.max(0, opts.findIndex(function (o) { return o.code === dial; }));
      opts.forEach(function (o, i) {
        var li = document.createElement('li');
        li.className = 'cp-option' + (o.code === dial ? ' selected' : '') + (i === active ? ' active' : '');
        li.setAttribute('role', 'option');
        li.appendChild(flagImg(o.code));
        var d = document.createElement('span');
        d.className = 'cp-dial';
        d.textContent = o.dial;
        var n = document.createElement('span');
        n.className = 'cp-dial-name';
        n.textContent = o.name;
        li.appendChild(d);
        li.appendChild(n);
        li.addEventListener('mousedown', function (e) { e.preventDefault(); choose(o.code); });
        li.addEventListener('mouseenter', function () { setActive(i); });
        list.appendChild(li);
      });
      placeList(list, wrap);
      scrollIntoList(list, active);
    }

    btn.addEventListener('click', function () { if (list) closeList(); else open(); });
    // A click on the box, not on the flag, is a click into the number.
    field.addEventListener('mousedown', function (e) {
      if (!e.target.closest('button') && e.target !== number) { e.preventDefault(); number.focus(); }
    });

    // With the list open, letters go to the first country they start, and
    // digits to the calling code they spell ("48" → Poland, +48).
    btn.addEventListener('keydown', function (e) {
      var opts = dialOptions();
      if (!list) {
        if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); }
        return;
      }
      if (e.key === 'ArrowDown') { e.preventDefault(); setActive(Math.min(opts.length - 1, active + 1)); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(Math.max(0, active - 1)); }
      else if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); choose(opts[active].code); }
      else if (e.key === 'Escape') { e.preventDefault(); closeList(); }
      else if (e.key.length === 1) {
        var now = Date.now();
        typed = { text: (now - typed.at < 800 ? typed.text : '') + e.key, at: now };
        var text = typed.text, found = -1;
        if (/^\+?\d+$/.test(text)) {
          var ds = text.replace('+', '');
          var shared = L.getCountries().reduce(function (acc, c) {
            var cc = L.getCountryCallingCode(c);
            if (cc.indexOf(ds) === 0) (acc[cc] = acc[cc] || []).push(c);
            return acc;
          }, {});
          var smallest = Object.keys(shared).sort(function (a, b) { return Number(a) - Number(b); })[0];
          if (smallest) {
            // The country the code is chiefly: +1 the US, +7 Russia, +44 the UK.
            var main = { '1': 'US', '7': 'RU', '44': 'GB', '47': 'NO', '61': 'AU', '590': 'GP', '262': 'RE', '599': 'CW', '358': 'FI', '212': 'MA' }[smallest] || shared[smallest][0];
            found = opts.findIndex(function (o) { return o.code === main; });
          }
        } else {
          var key = searchKey(text);
          found = opts.findIndex(function (o) { return searchKey(o.name).indexOf(key) === 0; });
        }
        if (found >= 0) setActive(found);
      }
    });

    // An empty box whose code nobody chose follows the form's country.
    var form = input.closest('form');
    var countryInput = form && form.querySelector('input[name="country"]');
    if (countryInput) countryInput.addEventListener('change', function () {
      if (digits || unread || picked) return;
      dial = formCountry(input);
      shown();
    });

    // Untouched, the stored number goes back as it was, even one that
    // does not parse.
    input.value = original;
    shown();
    if (!touched) input.value = original;
  }

  // --------------------------------------------------------------- mount
  function isPhoneRow(input) {
    if (input.hasAttribute('data-phone-input')) return true;
    if (!input.classList.contains('dynamic-field-input')) return false;
    var container = input.closest('[id$="phones_container"]');
    return !!container;
  }

  // A stored number for reading: "+90 555 111 22 33"; one that does not
  // parse, as it is.
  function showPhone(el) {
    if (el.dataset.cpShown || !lib()) return;
    el.dataset.cpShown = '1';
    var p = lib().parsePhoneNumberFromString((el.textContent || '').trim());
    if (p) el.textContent = p.formatInternational();
  }

  function scan(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll('[data-phone-show]').forEach(showPhone);
    root.querySelectorAll('input[data-country-picker]').forEach(mountCountry);
    // After the countries: a city reads its form's country picker.
    root.querySelectorAll('input[data-city-picker]').forEach(mountCity);
    root.querySelectorAll('input[data-state-picker]').forEach(mountState);
    root.querySelectorAll('input[data-phone-input], input.dynamic-field-input').forEach(function (el) {
      if (isPhoneRow(el)) mountPhone(el);
    });
  }

  function start() {
    scan(document);
    new MutationObserver(function (records) {
      records.forEach(function (r) {
        r.addedNodes.forEach(function (n) { if (n.nodeType === 1) scan(n.parentNode || n); });
      });
    }).observe(document.body, { childList: true, subtree: true });
  }

  window.NejumCountryPhone = { mountCountry: mountCountry, mountCity: mountCity, mountState: mountState, mountPhone: mountPhone, countryName: countryName, toCode: toCode };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
