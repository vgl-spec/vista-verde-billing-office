/* Progressive enhancement only: every page works without this file except the readings-grid
   keyboard helper. Loaded synchronously in <head> so the theme is set before first paint. */
(() => {
  'use strict';

  const root = document.documentElement;
  const THEME_KEY = 'bms-theme';
  const prefersDark = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;

  root.classList.add('js');

  /* ---- Theme: stored choice wins, otherwise follow the OS. Storage can throw (private mode). ---- */

  function storedTheme() {
    try {
      const value = localStorage.getItem(THEME_KEY);
      return value === 'light' || value === 'dark' ? value : null;
    } catch (error) {
      return null;
    }
  }

  function resolveTheme() {
    return storedTheme() || (prefersDark && prefersDark.matches ? 'dark' : 'light');
  }

  function applyTheme() {
    root.dataset.theme = resolveTheme();
  }

  function toggleTheme() {
    const next = resolveTheme() === 'dark' ? 'light' : 'dark';
    try {
      localStorage.setItem(THEME_KEY, next);
    } catch (error) {
      /* Choice still applies for this page view; it just will not be remembered. */
    }
    root.dataset.theme = next;
  }

  applyTheme();
  if (prefersDark && prefersDark.addEventListener) prefersDark.addEventListener('change', applyTheme);

  /* ---- Double-submit guard: one press on a POST form is one request. ---- */

  const submitButtons = (form) => form.querySelectorAll('button[type="submit"], button:not([type])');

  // A form that saves nothing (data-read-only, e.g. a comparison that downloads an Excel file) may answer with a download,
  // which never replaces the page: it unlocks again after a while, since pressing it twice changes nothing.
  const READ_ONLY_UNLOCK_MS = 8000;

  function lockForm(form) {
    form.dataset.pending = 'true';
    const isReadOnly = form.hasAttribute('data-read-only');
    // Deferred so the browser has already serialised the clicked button's name/value.
    window.setTimeout(() => {
      submitButtons(form).forEach((button) => {
        button.dataset.saving = 'true';
        button.savedChildren = Array.from(button.childNodes);
        button.replaceChildren(document.createTextNode(isReadOnly ? 'Working…' : 'Saving…'));
        button.disabled = true;
      });
    }, 0);
    if (isReadOnly) window.setTimeout(() => unlockForm(form), READ_ONLY_UNLOCK_MS);
  }

  function unlockForm(form) {
    delete form.dataset.pending;
    submitButtons(form).forEach((button) => {
      if (button.dataset.saving !== 'true') return;
      delete button.dataset.saving;
      button.disabled = false;
      if (button.savedChildren) button.replaceChildren(...button.savedChildren);
    });
  }

  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || (form.getAttribute('method') || '').toLowerCase() !== 'post') return;
    if (form.dataset.pending === 'true') {
      event.preventDefault();
      return;
    }
    lockForm(form);
  });

  // Back/forward cache restores the page with the form still locked.
  window.addEventListener('pageshow', () => {
    document.querySelectorAll('form[data-pending]').forEach(unlockForm);
  });

  /* ---- In-page confirmation (never window.confirm / alert). ---- */

  let confirmPanel = null;

  function buildConfirmPanel() {
    const panel = document.createElement('dialog');
    panel.className = 'confirm-panel';
    panel.setAttribute('aria-labelledby', 'confirm-text');

    const text = document.createElement('p');
    text.className = 'confirm-text';
    text.id = 'confirm-text';

    const actions = document.createElement('div');
    actions.className = 'confirm-actions';

    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn btn-secondary';
    cancel.textContent = 'Go back';
    cancel.addEventListener('click', () => panel.close());

    const accept = document.createElement('button');
    accept.type = 'button';
    accept.className = 'btn btn-danger';

    actions.append(cancel, accept);
    panel.append(text, actions);
    document.body.append(panel);
    return { panel, text, cancel, accept };
  }

  function askToConfirm(message, acceptLabel, onAccept) {
    if (!confirmPanel) confirmPanel = buildConfirmPanel();
    const { panel, text, cancel, accept } = confirmPanel;
    if (panel.open) return;

    text.textContent = message;
    accept.textContent = acceptLabel;
    accept.disabled = false;
    accept.onclick = () => {
      accept.disabled = true; // a second click on Confirm must not re-run the action
      panel.close();
      onAccept();
    };

    if (typeof panel.showModal === 'function') panel.showModal();
    else panel.setAttribute('open', '');
    cancel.focus(); // the safe choice is the default one
  }

  document.addEventListener('click', (event) => {
    const trigger = event.target instanceof Element ? event.target.closest('[data-confirm]') : null;
    if (!trigger) return;
    if (trigger.dataset.confirmed === 'true') {
      delete trigger.dataset.confirmed; // second pass: let the real click through
      return;
    }
    event.preventDefault();
    // A form the browser would refuse (a missing reason, months that do not add up) says so first; asking "Continue?"
    // and then refusing reads as if the save went wrong.
    if (trigger.form && !trigger.form.reportValidity()) return;
    const label = trigger.textContent.trim() || 'Confirm';
    askToConfirm(trigger.dataset.confirm, label, () => {
      trigger.dataset.confirmed = 'true';
      trigger.click();
    });
  });

  /* ---- Everything below needs the page to be parsed. ---- */

  function setupMenuSheet() {
    const sheet = document.getElementById('menu-sheet');
    if (!sheet) return;
    let opener = null;

    function close() {
      sheet.classList.remove('is-open');
      root.classList.remove('sheet-open');
      if (opener) opener.focus();
    }

    function open(trigger) {
      opener = trigger;
      sheet.classList.add('is-open');
      root.classList.add('sheet-open');
      const first = sheet.querySelector('a[href]:not([data-sheet-close]), button');
      if (first) first.focus();
    }

    document.querySelectorAll('[data-sheet-open]').forEach((trigger) => {
      trigger.addEventListener('click', (event) => {
        event.preventDefault();
        open(trigger);
      });
    });

    sheet.querySelectorAll('[data-sheet-close]').forEach((control) => {
      control.addEventListener('click', (event) => {
        event.preventDefault();
        close();
      });
    });

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && sheet.classList.contains('is-open')) close();
    });

    // Rotating a tablet past the breakpoint hides the sheet; do not leave scroll locked.
    window.matchMedia('(min-width: 768px)').addEventListener('change', (query) => {
      if (query.matches) {
        sheet.classList.remove('is-open');
        root.classList.remove('sheet-open');
      }
    });
  }

  /* ---- Navigation highlight moves on click, not when the next page arrives. ----
     Without this the old item stayed orange until the server answered, so two items looked selected. */
  function setupInstantNav() {
    document.addEventListener('click', (event) => {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const link = event.target instanceof Element ? event.target.closest('a.nav-link, a.tab, a.sheet-link, a.nav-sublink, a.subnav-link') : null;
      if (!link || link.target === '_blank' || link.origin !== window.location.origin) return;
      // A section page only moves the mark among its own group; the section itself stays marked.
      const group = link.closest('.nav-sub, .subnav') || link.closest('nav') || document;
      group.querySelectorAll(':scope > [aria-current="page"]').forEach((item) => item.removeAttribute('aria-current'));
      link.setAttribute('aria-current', 'page');
    });
  }

  /* ---- Loading bar: from the press until the next page arrives (see app.css html.is-loading). ---- */
  const LOADING_GIVE_UP_MS = 15000;  // a download (Excel export) never replaces the page: do not leave the bar running
  let loadingTimer = 0;

  function showLoading() {
    root.classList.add('is-loading');
    window.clearTimeout(loadingTimer);
    loadingTimer = window.setTimeout(() => root.classList.remove('is-loading'), LOADING_GIVE_UP_MS);
  }

  function setupLoadingBar() {
    document.addEventListener('click', (event) => {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const link = event.target instanceof Element ? event.target.closest('a[href]') : null;
      if (!link || link.target || link.hasAttribute('download') || link.origin !== window.location.origin) return;
      if (link.pathname === window.location.pathname && link.search === window.location.search && link.hash) return;  // same-page jump
      showLoading();
    });
    // Registered after the double-submit guard, so a blocked second press shows nothing new.
    document.addEventListener('submit', (event) => { if (!event.defaultPrevented) showLoading(); });
    window.addEventListener('pageshow', () => root.classList.remove('is-loading'));
  }

  // Enter moves down a readings column; Shift+Enter moves up. On the last input it lands on Save.
  function setupGridKeys() {
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' || event.isComposing) return;
      const input = event.target;
      if (!(input instanceof HTMLInputElement) || !input.hasAttribute('data-grid')) return;

      event.preventDefault();
      const column = Array.from(document.querySelectorAll('input[data-grid]'))
        .filter((candidate) => candidate.dataset.grid === input.dataset.grid && !candidate.disabled);
      const index = column.indexOf(input) + (event.shiftKey ? -1 : 1);

      if (column[index]) {
        column[index].focus();
        column[index].select();
      } else if (!event.shiftKey && input.form) {
        const save = input.form.querySelector('button[type="submit"], button:not([type])');
        if (save) save.focus();
      }
    });
  }

  // A meter replaced this month: the old meter's last m³ are billed with what the new one ran, so they are added here too.
  function oldMeterUse(input) {
    return parseFloat(input.dataset.oldUse || '0');
  }

  // Readings grid: show consumption as the person types. The server recalculates on save.
  function setupLiveConsumption() {
    const pattern = /^\d{1,9}(\.\d{1,2})?$/;
    document.addEventListener('input', (event) => {
      const input = event.target;
      if (!(input instanceof HTMLInputElement) || input.dataset.grid !== 'present') return;
      const row = input.closest('tr');
      const output = row ? row.querySelector('[data-use]') : null;
      if (!output) return;
      const typedPrevious = row.querySelector('[data-prev-input]');
      const previousText = (typedPrevious ? typedPrevious.value : input.dataset.prev || '').trim();
      const presentText = input.value.trim();
      output.classList.remove('is-bad');
      if (!pattern.test(presentText) || !pattern.test(previousText)) {
        output.textContent = '';
        return;
      }
      const used = (Math.round(parseFloat(presentText) * 100) - Math.round(parseFloat(previousText) * 100)) / 100;
      if (used < 0) {
        output.textContent = 'Lower than before';
        output.classList.add('is-bad');
      } else {
        output.textContent = String(Math.round((used + oldMeterUse(input)) * 100) / 100);
      }
    });
  }

  // Cash drawer count: each line's amount and the total as the cashier types. A guide only: the server counts again
  // on save and shows the confirmed total on the review page.
  function setupCashCount() {
    const piecesPattern = /^\d{1,5}$/;
    const pesosPattern = /^(\d+|\d{1,3}(,\d{3})+)(\.\d{1,2})?$/;
    const peso = (cents) => '₱' + (cents / 100).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    document.addEventListener('input', (event) => {
      const input = event.target;
      if (!(input instanceof HTMLInputElement) || !input.form || !input.form.hasAttribute('data-cash-count')) return;
      let total = 0;
      let valid = true;
      input.form.querySelectorAll('input[data-cash-pieces]').forEach((box) => {
        const text = box.value.trim().replace(/,/g, '');
        const pieces = text === '' ? 0 : piecesPattern.test(text) ? parseInt(text, 10) : NaN;
        const cents = pieces * parseInt(box.dataset.cashPieces, 10);
        const row = box.closest('tr');
        const line = row ? row.querySelector('[data-cash-line]') : null;
        if (line) line.textContent = Number.isNaN(cents) ? 'Check this number' : peso(cents);
        if (Number.isNaN(cents)) valid = false; else total += cents;
      });
      input.form.querySelectorAll('input[data-cash-coins]').forEach((box) => {
        const text = box.value.trim().replace(/^₱\s*/, '');
        if (text === '') return;
        if (pesosPattern.test(text)) total += Math.round(parseFloat(text.replace(/,/g, '')) * 100); else valid = false;
      });
      const output = input.form.querySelector('[data-cash-total]');
      if (output) output.textContent = valid ? peso(total) : 'Check the boxes marked above';
    });
  }

  // Cashier: the total of the boxes as the cashier types, and the boxes of only what is ticked under "What is being paid?".
  // A guide only: the server works out every amount again on save.
  function setupPaySum() {
    const pesosPattern = /^(\d+|\d{1,3}(,\d{3})+)(\.\d{1,2})?$/;
    const peso = (cents) => '₱' + (cents / 100).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const refresh = (form) => {
      form.querySelectorAll('[data-if]').forEach((block) => {
        // data-if="pay_dues": shown while that box is ticked. data-if="method=check,bank": shown while that list holds one of the values.
        const [name, values] = block.dataset.if.split('=');
        if (values !== undefined) {
          const list = form.querySelector(`select[name="${name}"]`);
          block.hidden = list === null || !values.split(',').includes(list.value);
        } else {
          const box = form.querySelector(`input[type="checkbox"][name="${name}"]`);
          block.hidden = box !== null && !box.checked;
        }
        // A hidden required box would stop the save without a word; a disabled one is not checked and not sent.
        block.querySelectorAll('input').forEach((input) => { input.disabled = block.hidden; });
      });
      const ticks = [...form.querySelectorAll('[data-tick-one] input[type="checkbox"]')];
      if (ticks.length) ticks[0].setCustomValidity(ticks.some((tick) => tick.checked) ? '' : 'Tick what is being paid.');
      const output = form.querySelector('[data-sum-total]');
      if (!output) return;
      let valid = true;
      const centsOf = (box) => {
        const text = box && !box.disabled ? box.value.trim().replace(/^₱\s*/, '') : '';
        if (text === '') return 0;
        if (pesosPattern.test(text)) return Math.round(parseFloat(text.replace(/,/g, '')) * 100);
        valid = false;
        return 0;
      };
      const sum = (selector) => [...form.querySelectorAll(selector)].reduce((total, box) => total + centsOf(box), 0);
      // An amount of dues typed instead of months wins over From and To, as it does on save.
      const dues = centsOf(form.querySelector('input[data-sum-dues]')) || duesRangeCents(form);
      const parts = [['water', sum('input[data-sum-pesos]:not([data-fee])')], ['dues', dues], ['miscellaneous', sum('input[data-fee]')]]
        .filter(([, cents]) => cents > 0);
      const total = parts.reduce((all, [, cents]) => all + cents, 0);
      if (!valid) output.textContent = 'Check the amounts above';
      else output.textContent = peso(total) + (parts.length > 1 ? ` (${parts.map(([name, cents]) => `${name} ${peso(cents)}`).join(', ')})` : '');
    };
    const onChange = (event) => {
      const form = event.target instanceof Element ? event.target.closest('form[data-sum]') : null;
      if (form) refresh(form);
    };
    document.addEventListener('input', onChange);
    document.addEventListener('change', onChange);
    document.querySelectorAll('form[data-sum]').forEach(refresh);
  }

  // What the months in From and To cost, 0 while the dues are not being paid or a month there cannot be.
  function duesRangeCents(form) {
    const block = form.querySelector('[data-dues-range][data-dues-costs]');
    const from = block && block.querySelector('input[name="dues_from"]');
    const to = block && block.querySelector('input[name="dues_to"]');
    if (!from || !to || from.disabled || !from.value || !to.value) return 0;
    const chosen = Object.entries(JSON.parse(block.dataset.duesCosts)).filter(([month]) => month >= from.value && month <= to.value);
    return chosen.some(([, cost]) => cost === null) ? 0 : chosen.reduce((total, [, cost]) => total + cost, 0);
  }

  // The cashier's From and To of dues (month calendars, YYYY-MM): the summary of months and amount, and To kept in From's year
  // (one receipt covers one year, Jorell 2026-12-05). The server works the months and the amount out again on save.
  function setupDuesRange() {
    const peso = (cents) => '₱' + (cents / 100).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const monthsBetween = (first, last) => {
      const months = [];
      let [year, month] = first.split('-').map(Number);
      while (months.length < 240) {
        const value = `${year}-${String(month).padStart(2, '0')}`;
        if (value > last) break;
        months.push(value);
        month += 1;
        if (month > 12) { month = 1; year += 1; }
      }
      return months;
    };
    const setValue = (input, value) => {
      input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new Event('change', { bubbles: true }));
    };
    const refresh = (block) => {
      const from = block.querySelector('input[name="dues_from"]');
      const to = block.querySelector('input[name="dues_to"]');
      const output = block.querySelector('[data-dues-summary]');
      if (!from || !to || !output) return;
      to.setCustomValidity('');
      if (!from.value || !to.value) { output.textContent = 'Choose From and To'; return; }
      if (to.value < from.value) { output.textContent = 'The month in To is before the month in From'; return; }
      if (to.hasAttribute('data-same-year') && to.value.slice(0, 4) !== from.value.slice(0, 4)) {
        output.textContent = 'From and To must be in the same year';
        return;
      }
      let chosen = monthsBetween(from.value, to.value);
      // Changing the months of a receipt: as many months as it paid, checked while the person picks (and on save).
      const needed = Number(block.dataset.duesCount || 0);
      if (needed) {
        const words = (count) => `${count} month${count === 1 ? '' : 's'}`;
        const fits = chosen.length === needed;
        output.textContent = fits ? `${words(needed)}, as the receipt paid`
          : `${words(chosen.length)} chosen. This receipt paid ${words(needed)}: choose ${words(needed)}.`;
        output.classList.toggle('is-wrong', !fits);
        if (!fits) to.setCustomValidity(`This receipt paid ${words(needed)} of dues. Choose ${words(needed)} (From and To both count).`);
        return;
      }
      const costs = JSON.parse(block.dataset.duesCosts);
      // Reconnecting water: months already charged or paid are left out instead of refused.
      if (block.hasAttribute('data-dues-skip')) chosen = chosen.filter((month) => costs[month]);
      if (chosen.some((month) => costs[month] === null || costs[month] === undefined)) {
        output.textContent = 'A month here is already paid or is on a water statement';
        return;
      }
      const total = chosen.reduce((sum, month) => sum + costs[month], 0);
      output.textContent = `${chosen.length} month${chosen.length === 1 ? '' : 's'}, ${peso(total)}`;
    };
    const onChange = (event) => {
      if (!(event.target instanceof HTMLInputElement)) return;
      const block = event.target.closest('[data-dues-range]');
      if (!block) return;
      const needed = Number(block.dataset.duesCount || 0);
      if (event.type === 'change' && event.target.name === 'dues_from' && event.target.value && needed) {
        // Changing the months of a receipt: To follows From, so the count stays what the receipt paid.
        const to = block.querySelector('input[name="dues_to"]');
        const [year, month] = event.target.value.split('-').map(Number);
        const end = new Date(Date.UTC(year, month - 1 + needed - 1, 1));
        const last = `${end.getUTCFullYear()}-${String(end.getUTCMonth() + 1).padStart(2, '0')}`;
        if (to && to.value !== last) setValue(to, last);
      } else if (event.type === 'change' && event.target.name === 'dues_from' && event.target.value) {
        const to = block.querySelector('input[name="dues_to"]');
        const year = event.target.value.slice(0, 4);
        // A new year in From moves To to December of that year (or the last month offered).
        if (to && (to.value.slice(0, 4) !== year || to.value < event.target.value)) {
          const december = `${year}-12`;
          setValue(to, to.max && december > to.max ? to.max : december);
        }
      }
      refresh(block);
    };
    document.addEventListener('input', onChange);
    document.addEventListener('change', onChange);
    document.querySelectorAll('[data-dues-range]').forEach(refresh);
  }

  // Ticking clock showing the SERVER's time in Manila (UTC+8, no daylight saving), never the laptop's: the server
  // stamps every payment, so its clock is the one staff must check. The laptop only measures time passing since load.
  function setupLiveClock() {
    const clock = document.querySelector('[data-server-now]');
    const serverMs = clock ? Date.parse(clock.dataset.serverNow) : NaN;
    if (Number.isNaN(serverMs)) return;
    const offsetMs = serverMs - Date.now();
    const manilaDay = (moment) => moment.toISOString().slice(0, 10);
    const startDay = manilaDay(new Date(serverMs + 8 * 3600000));
    const tick = () => {
      // Shifting by 8 hours and reading the UTC fields gives Manila time whatever zone the laptop is set to.
      const manila = new Date(Date.now() + offsetMs + 8 * 3600000);
      // The date printed above the clock came from the server; after midnight it is stale, so fetch the new day.
      if (manilaDay(manila) !== startDay) { window.location.reload(); return; }
      const hours = manila.getUTCHours();
      const pad = (value) => String(value).padStart(2, '0');
      clock.textContent = `${hours % 12 || 12}:${pad(manila.getUTCMinutes())}:${pad(manila.getUTCSeconds())} ${hours < 12 ? 'AM' : 'PM'}`;
    };
    tick();
    window.setInterval(tick, 1000);
  }

  /* ---- Tables: sort and search unpaged tables in the page; copy buttons on key values. ----
     Paged tables are sorted by the server (their headers are links), because sorting one page here
     would hide rows that sit on the other pages. */

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const ICONS = {
    sort: 'M8 10l4-4 4 4M8 14l4 4 4-4',
    asc: 'M8 14l4-4 4 4',
    desc: 'M8 10l4 4 4-4',
    copy: 'M9 9h11v11H9zM5 15H4V4h11v1',
    check: 'M5 12.5l4.5 4.5L19 7',
    search: 'M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4',
  };

  function icon(name) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', 'ico');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', ICONS[name]);
    svg.append(path);
    return svg;
  }

  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
  const NUMBER = /^-?\d+(\.\d+)?%?$/;
  const ISO_DATE = /^\d{4}-\d{2}(-\d{2})?([ T]\d{2}:\d{2})?$/;
  const WORD_DATE = /^[A-Z][a-z]{2,8}\.?( \d{1,2},)? \d{4}( \d{1,2}:\d{2} [AP]M)?$/; // "Nov 2026", "November 11, 2026 2:06 PM"

  // What a person reads in a cell. textContent also holds every <option> of a drop-down and the invisible
  // option labels that size a themed one, so a row with a "Save as" list of 800 homeowners matched any name.
  const cellText = (cell) => {
    if (!cell) return '';
    const text = cell.querySelector('select') ? readableText(cell) : cell.textContent;
    return text.replace(/\s+/g, ' ').trim();
  };
  function readableText(node) {
    if (node.nodeType === Node.TEXT_NODE) return node.nodeValue;
    if (node.nodeType !== Node.ELEMENT_NODE || node.classList.contains('dd-sizer')) return '';
    // A themed select shows its choice in .dd-value beside it; a plain one only through its selected option.
    if (node.tagName === 'SELECT') return node.classList.contains('dd-native') ? '' : ` ${node.selectedOptions[0]?.text || ''} `;
    let text = '';
    for (const child of node.childNodes) text += readableText(child);
    return text;
  }
  const isBlank = (text) => text === '' || text === '—';
  const toNumber = (text) => text.replace(/[₱,\s]|m³/g, '').replace(/^−/, '-');

  // One type per column, so "10" never sorts between "1" and "2" and money sorts by value.
  function columnKind(texts) {
    const filled = texts.filter((text) => !isBlank(text));
    if (filled.length && filled.every((text) => NUMBER.test(toNumber(text)))) return 'number';
    if (filled.length && filled.every((text) => ISO_DATE.test(text) || (WORD_DATE.test(text) && !Number.isNaN(Date.parse(text))))) return 'date';
    return 'text';
  }

  function sortKey(text, kind) {
    if (kind === 'number') return parseFloat(toNumber(text));
    if (kind === 'date') return ISO_DATE.test(text) ? text : new Date(Date.parse(text)).toISOString();
    return text;
  }

  function sortTable(table, column, button, keepDirection = false) {
    const body = table.tBodies[0];
    const rows = Array.from(body.rows).filter((row) => !row.hasAttribute('data-no-match'));
    const header = button.closest('th');
    const current = header.getAttribute('aria-sort');
    const descending = keepDirection ? current === 'descending' : current === 'ascending';
    table.liveSort = () => sortTable(table, column, button, true);
    const texts = rows.map((row) => cellText(row.cells[column]));
    const kind = columnKind(texts);
    const keyed = rows.map((row, index) => ({ row, blank: isBlank(texts[index]), key: sortKey(texts[index], kind) }));

    keyed.sort((a, b) => {
      if (a.blank !== b.blank) return a.blank ? 1 : -1; // empty cells stay at the bottom both ways
      const order = kind === 'text' ? collator.compare(a.key, b.key) : a.key < b.key ? -1 : a.key > b.key ? 1 : 0;
      return descending ? -order : order;
    });
    body.append(...keyed.map((item) => item.row));

    table.querySelectorAll('thead th').forEach((th) => {
      th.removeAttribute('aria-sort');
      const ico = th.querySelector('.sort-ico');
      if (ico) ico.replaceChildren(icon('sort'));
    });
    header.setAttribute('aria-sort', descending ? 'descending' : 'ascending');
    button.querySelector('.sort-ico').replaceChildren(icon(descending ? 'desc' : 'asc'));
  }

  function makeSortable(table) {
    const headers = table.tHead ? Array.from(table.tHead.rows[0].cells) : [];
    headers.forEach((th, column) => {
      const label = th.textContent.trim();
      // Columns of buttons or tick boxes have no header text and nothing to sort by.
      if (!label || th.querySelector('a, button')) return;
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'sort-link';
      const ico = document.createElement('span');
      ico.className = 'sort-ico';
      ico.setAttribute('aria-hidden', 'true');
      ico.append(icon('sort'));
      button.append(document.createTextNode(label), ico);
      button.addEventListener('click', () => sortTable(table, column, button));
      th.replaceChildren(button);
    });
  }

  function makeSearchable(table, index) {
    const body = table.tBodies[0];
    const rows = Array.from(body.rows);
    const wrap = table.closest('.table-wrap') || table;

    const tools = document.createElement('div');
    tools.className = 'table-tools';
    const label = document.createElement('label');
    label.className = 'table-search';
    const input = document.createElement('input');
    input.type = 'search';
    input.autocomplete = 'off';
    input.placeholder = 'Search this table';
    input.id = `table-search-${index}`;
    input.setAttribute('aria-label', 'Search this table');
    label.append(icon('search'), input);
    const count = document.createElement('span');
    count.className = 'table-count';
    count.setAttribute('aria-live', 'polite');
    tools.append(label, count);
    wrap.before(tools);

    const noMatch = document.createElement('tr');
    noMatch.setAttribute('data-no-match', '');
    noMatch.hidden = true;
    const noMatchCell = document.createElement('td');
    noMatchCell.colSpan = table.tHead.rows[0].cells.length;
    noMatchCell.className = 'table-empty';
    noMatchCell.textContent = 'No rows match this search.';
    noMatch.append(noMatchCell);
    body.append(noMatch);

    // Rows are read each time, so rows a live update added are searched too.
    const currentRows = () => Array.from(body.rows).filter((row) => !row.hasAttribute('data-no-match') && !row.hasAttribute('data-live-gone'));
    const showCount = (shown, total) => {
      count.textContent = shown === total ? `${total.toLocaleString()} rows` : `${shown.toLocaleString()} of ${total.toLocaleString()} rows`;
    };

    const filter = () => {
      const terms = input.value.toLowerCase().split(/\s+/).filter(Boolean);
      const present = currentRows();
      let shown = 0;
      present.forEach((row) => {
        const match = terms.every((term) => cellText(row).toLowerCase().includes(term));
        row.hidden = !match;
        if (match) shown += 1;
      });
      noMatch.hidden = shown !== 0;
      body.append(noMatch); // keep the message last after a re-sort
      showCount(shown, present.length);
    };
    input.addEventListener('input', filter);
    table.liveFilter = filter;
    // Enter in this box must never submit a form the table sits in.
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') event.preventDefault();
    });
    showCount(rows.length, rows.length);
  }

  function setupTables() {
    document.querySelectorAll('table[data-sortable]').forEach(makeSortable);
    document.querySelectorAll('table[data-searchable]').forEach(makeSearchable);
    document.querySelectorAll('table.ledger').forEach((table) => {
      table.liveRefresh = () => {
        if (table.liveSort) table.liveSort();
        if (table.liveFilter) table.liveFilter();
      };
    });
  }

  // navigator.clipboard exists only on https or localhost; the office opens the system over plain http on the LAN.
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise((resolve, reject) => {
      const scratch = document.createElement('textarea');
      scratch.value = text;
      scratch.setAttribute('readonly', '');
      scratch.className = 'copy-scratch';
      document.body.append(scratch);
      scratch.select();
      const copied = document.execCommand('copy');
      scratch.remove();
      if (copied) resolve();
      else reject(new Error('copy refused'));
    });
  }

  function setupCopy() {
    let status = null;
    document.addEventListener('click', (event) => {
      const button = event.target instanceof Element ? event.target.closest('[data-copy]') : null;
      if (!button) return;
      event.preventDefault();
      if (!status) {
        status = document.createElement('p');
        status.className = 'sr';
        status.setAttribute('aria-live', 'polite');
        document.body.append(status);
      }
      const value = button.dataset.copy;
      copyText(value).then(() => {
        button.classList.add('is-copied');
        button.title = 'Copied';
        button.replaceChildren(icon('check'));
        status.textContent = `Copied ${value}`;
        window.clearTimeout(button.copyTimer);
        button.copyTimer = window.setTimeout(() => {
          button.classList.remove('is-copied');
          button.title = 'Copy';
          button.replaceChildren(icon('copy'));
        }, 1500);
      }).catch(() => {
        status.textContent = 'Could not copy. Select the text and press Ctrl+C.';
      });
    });
  }

  /* Issuing bills: "Select all" takes every draft of the list, on all its pages (the server finds them by the hidden
     scope), not only the rows on screen. Ticking one box by hand goes back to just the ticked ones. */
  function setupSelectAll() {
    const boxesOf = (form) => [...form.querySelectorAll('input.tick[type="checkbox"]:not(:disabled)')];
    const show = (form, scope, count) => {
      const several = scope !== 'ticked';
      form.elements.namedItem('scope').value = scope;
      form.elements.namedItem('scope_count').value = several ? String(count) : '';
      const selected = several ? count : boxesOf(form).filter((box) => box.checked).length;
      const number = selected.toLocaleString('en-US');
      const words = `${number} draft bill${selected === 1 ? '' : 's'}`;
      form.querySelector('[data-select-status]').textContent = several
        ? `${words} selected, on all pages${scope === 'not_flagged' ? ' (not flagged)' : ''}.`
        : `${words} selected on this page.`;
      const issue = form.querySelector('button[type="submit"]');
      issue.textContent = `Issue ${words}`;
      issue.dataset.confirm = `Issue ${words}${several ? ', on all pages' : ''}? Their charges go onto each homeowner\u2019s account.`;
    };
    const refresh = () => document.querySelectorAll('[data-select-status]').forEach((line) => show(line.closest('form'), 'ticked'));
    document.addEventListener('click', (event) => {
      const button = event.target.closest('[data-select]');
      const form = button && button.closest('form');
      if (!form) return;
      const choice = button.dataset.select;
      boxesOf(form).forEach((box) => {
        box.checked = choice === 'all' || choice === 'page' || (choice === 'not_flagged' && !box.hasAttribute('data-flagged'));
      });
      const several = choice === 'all' || choice === 'not_flagged';
      show(form, several ? choice : 'ticked', Number(button.dataset.count));
    });
    document.addEventListener('change', (event) => {
      const form = event.target.closest('form');
      if (event.target.matches('input.tick[name="bill[]"]') && form && form.querySelector('[data-select-status]')) show(form, 'ticked');
    });
    window.addEventListener('pageshow', refresh); // a browser that keeps the form across Back must not keep "all pages"
    refresh();
  }

  // A filter drop-down applies as soon as a choice is made; dates and the search box wait for the button,
  // because a date range needs both ends before it means anything.
  function setupFilterAutoApply() {
    document.addEventListener('change', (event) => {
      const select = event.target;
      if (!(select instanceof HTMLSelectElement)) return;
      const form = select.closest('form.filters');
      if (!form || (form.getAttribute('method') || 'get').toLowerCase() !== 'get') return;
      if (typeof form.requestSubmit === 'function') form.requestSubmit();
      else form.submit();
    });
  }

  /* ---- Review window (readings): every saved reading of the month, plus what is typed but not saved. ---- */

  const READING = /^\d{1,9}(\.\d{1,2})?$/;

  // Rows on this page whose present reading was typed or changed since the page loaded.
  function unsavedReadings() {
    return Array.from(document.querySelectorAll('#readings-grid input[data-grid="present"]'))
      .filter((input) => !input.disabled && input.value.trim() !== input.defaultValue.trim() && input.value.trim() !== '')
      .map((input) => {
        const row = input.closest('tr');
        const typedPrevious = row ? row.querySelector('[data-prev-input]') : null;
        const previous = (typedPrevious ? typedPrevious.value : input.dataset.prev || '').trim();
        const present = input.value.trim();
        let problem = '';
        let used = '';
        if (!READING.test(present)) problem = 'Not a number';
        else if (!READING.test(previous)) problem = 'Previous reading missing';
        else {
          const value = (Math.round(parseFloat(present) * 100) - Math.round(parseFloat(previous) * 100)) / 100;
          const total = Math.round((value + oldMeterUse(input)) * 100) / 100;
          if (value < 0) problem = 'Lower than before';
          else if (total === 0) problem = 'Zero use';
          used = String(total);
        }
        const name = row ? (row.querySelector('.grid-name') || {}).textContent || '' : '';
        const account = row ? cellText(row.cells[0]) : '';
        return { account, name: name.trim(), previous, present, used, problem, input };
      });
  }

  function fillUnsaved(dialog) {
    const section = dialog.querySelector('[data-review-unsaved]');
    const list = dialog.querySelector('[data-review-unsaved-list]');
    if (!section || !list) return;
    const rows = unsavedReadings();
    section.hidden = rows.length === 0;
    const table = document.createElement('table');
    table.className = 'ledger review-unsaved-table';
    const head = document.createElement('tr');
    ['Account', 'Name', 'Previous', 'Typed', 'Used (m³)', 'Check'].forEach((label, index) => {
      const th = document.createElement('th');
      th.scope = 'col';
      th.textContent = label;
      if (index >= 2 && index <= 4) th.className = 'num';
      head.append(th);
    });
    const thead = document.createElement('thead');
    thead.append(head);
    const body = document.createElement('tbody');
    rows.forEach((item) => {
      const tr = document.createElement('tr');
      [item.account, item.name, item.previous, item.present, item.used, item.problem || 'Looks fine'].forEach((text, index) => {
        const td = document.createElement('td');
        td.textContent = text;
        if (index >= 2 && index <= 4) td.className = 'num';
        if (index === 5) td.className = item.problem ? 'review-problem' : 'review-ok';
        tr.append(td);
      });
      // Clicking a row takes the person back to that input to fix it.
      tr.addEventListener('click', () => {
        dialog.close();
        item.input.focus();
        item.input.select();
      });
      body.append(tr);
    });
    table.append(thead, body);
    list.replaceChildren(table);
  }

  function setupDialogs() {
    document.addEventListener('click', (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (!target) return;
      const opener = target.closest('[data-dialog-open]');
      if (opener) {
        const dialog = document.getElementById(opener.dataset.dialogOpen);
        if (!(dialog instanceof HTMLDialogElement)) return;
        fillUnsaved(dialog);
        if (!dialog.open) dialog.showModal();
        return;
      }
      if (target.closest('[data-dialog-close]')) {
        const dialog = target.closest('dialog');
        if (dialog) dialog.close();
        return;
      }
      if (target.closest('[data-review-save]')) {
        const form = document.querySelector('#readings-grid form[method="post"]');
        const dialog = target.closest('dialog');
        if (dialog) dialog.close();
        if (form && typeof form.requestSubmit === 'function') form.requestSubmit(); // the double-submit guard applies
        return;
      }
      // A click on the dim area around the window (the dialog itself, not its content) closes it.
      if (target instanceof HTMLDialogElement && target.classList.contains('review-panel')) target.close();
    });
  }

  /* ---- Live updates: what another computer saves appears here without reloading. ----
     The server says when records changed (/live, routes/live.py). This page then fetches its own address again
     (same filters, same page of the table: the server runs only that page's query) and moves the differences in:
     new rows slide in, changed rows glow, removed rows fade out, figures update. Rows someone is typing in are
     never touched. One request at a time; paused while the tab is hidden; slower after errors. */
  const LIVE_MIN_GAP_MS = 400;        // between two long polls on the office server
  const LIVE_DEBOUNCE_MS = 250;       // a burst of saves becomes one refresh
  const LIVE_MAX_BACKOFF_MS = 30000;
  const LIVE_REGIONS = '.table-wrap, .empty, .figures, dl.facts, .pager';
  const liveBaseline = new WeakMap(); // region -> a copy of it as the server last drew it
  const adopt = (node) => Array.from(node.childNodes).map((child) => document.importNode(child, true));

  function rowIsBusy(row) {
    if (row.contains(document.activeElement) && document.activeElement !== document.body) return true;
    return Array.from(row.querySelectorAll('input, select, textarea')).some((control) => {
      if (control.type === 'checkbox' || control.type === 'radio') return control.checked !== control.defaultChecked;
      if (control.tagName === 'SELECT') return Array.from(control.options).some((option) => option.selected !== option.defaultSelected);
      return control.value !== control.defaultValue;
    });
  }

  function announceContent(node) {
    // Lets select.js and datepicker.js dress any dropdown or date box that just arrived.
    node.dispatchEvent(new CustomEvent('bms:content', { bubbles: true }));
  }

  function glow(node, className) {
    node.classList.remove('live-new', 'live-changed');
    void node.offsetWidth; // restart the animation if it is already running
    node.classList.add(className);
    window.setTimeout(() => node.classList.remove(className), 2600);
  }

  function fadeOut(row) {
    row.classList.add('live-gone');
    row.setAttribute('data-live-gone', '');
    window.setTimeout(() => row.remove(), 320);
  }

  // Returns false when the change cannot be shown safely in place (the caller then offers a refresh).
  function reconcileTable(current, next) {
    const body = current.tBodies[0];
    const nextBody = next.tBodies[0];
    if (!body || !nextBody) return false;
    if (body.dataset.v === nextBody.dataset.v) return true;
    const rows = Array.from(body.rows).filter((row) => !row.hasAttribute('data-no-match') && !row.hasAttribute('data-live-gone'));
    const nextRows = Array.from(nextBody.rows);
    const keyed = rows.every((row) => row.dataset.key) && nextRows.every((row) => row.dataset.key)
      && new Set(nextRows.map((row) => row.dataset.key)).size === nextRows.length;
    if (!keyed) {
      if (rows.some(rowIsBusy)) return false;
      body.replaceChildren(...nextRows.map((row) => document.importNode(row, true)));
      body.dataset.v = nextBody.dataset.v;
      Array.from(body.rows).forEach((row) => glow(row, 'live-changed'));
      announceContent(body);
    } else {
      const byKey = new Map(rows.map((row) => [row.dataset.key, row]));
      const wanted = new Set(nextRows.map((row) => row.dataset.key));
      rows.forEach((row) => { if (!wanted.has(row.dataset.key) && !rowIsBusy(row)) fadeOut(row); });
      let previous = null;
      nextRows.forEach((nextRow) => {
        let row = byKey.get(nextRow.dataset.key);
        if (!row) {
          row = document.importNode(nextRow, true);
          glow(row, 'live-new');
          if (previous) previous.after(row); else body.prepend(row);
          announceContent(row);
        } else {
          if (row.dataset.v !== nextRow.dataset.v && !rowIsBusy(row)) {
            row.replaceChildren(...adopt(nextRow));
            row.dataset.v = nextRow.dataset.v;
            glow(row, 'live-changed');
            announceContent(row);
          }
          const inPlace = previous ? previous.nextElementSibling === row : body.firstElementChild === row;
          if (!inPlace && !rowIsBusy(row)) { if (previous) previous.after(row); else body.prepend(row); }
        }
        previous = row;
      });
      body.dataset.v = nextBody.dataset.v;
    }
    const foot = current.tFoot;
    if (foot && next.tFoot && !foot.isEqualNode(next.tFoot)) {
      foot.replaceChildren(...adopt(next.tFoot));
      glow(foot.rows[0], 'live-changed');
    }
    if (current.liveRefresh) current.liveRefresh(); // keep the table's own search and sort as the person set them
    return true;
  }

  function sameKind(a, b) {
    return a.classList.contains('table-wrap') === b.classList.contains('table-wrap') && a.tagName === b.tagName
      && a.className.split(' ')[0] === b.className.split(' ')[0];
  }

  // Returns false when the page changed shape (a table appeared, a section was added): the caller offers a refresh.
  function applyLive(main, nextMain) {
    const regions = Array.from(main.querySelectorAll(LIVE_REGIONS));
    const nextRegions = Array.from(nextMain.querySelectorAll(LIVE_REGIONS));
    if (regions.length !== nextRegions.length) return false;
    let shown = true;
    regions.forEach((region, index) => {
      const next = nextRegions[index];
      if (!sameKind(region, next)) {
        if (Array.from(region.querySelectorAll('tr')).some(rowIsBusy)) { shown = false; return; }
        const fresh = document.importNode(next, true);
        region.replaceWith(fresh);
        glow(fresh, 'live-new');
        fresh.querySelectorAll('table[data-sortable]').forEach(makeSortable);
        fresh.querySelectorAll('table[data-searchable]').forEach((table, n) => makeSearchable(table, `live-${Date.now()}-${n}`));
        announceContent(fresh);
        return;
      }
      if (region.classList.contains('table-wrap')) {
        const table = region.querySelector('table');
        const nextTable = next.querySelector('table');
        if (!table || !nextTable || !reconcileTable(table, nextTable)) shown = false;
        return;
      }
      const before = liveBaseline.has(region) ? liveBaseline.get(region) : region;
      if (!before.isEqualNode(next)) {
        region.replaceChildren(...adopt(next));
        glow(region, 'live-changed');
        announceContent(region);
      }
      liveBaseline.set(region, next.cloneNode(true));
    });
    return shown;
  }

  function offerRefresh() {
    if (document.querySelector('.live-pill')) return;
    const pill = document.createElement('button');
    pill.type = 'button';
    pill.className = 'live-pill';
    pill.textContent = 'New changes from another computer. Show them';
    pill.addEventListener('click', () => window.location.reload());
    document.body.append(pill);
  }

  function setupLive() {
    const main = document.querySelector('main[data-live]');
    if (!main || !window.fetch || !window.DOMParser) return;
    const watched = main.dataset.live === '*' ? null : new Set(main.dataset.live.split(','));
    let seq = Number(main.dataset.liveSeq) || 0;
    let controller = null;
    let pollTimer = 0;
    let refreshTimer = 0;
    let failures = 0;
    let refreshing = false;
    let refreshAgain = false;
    let stopped = false;

    const matters = (tables) => tables.length > 0 && (!watched || tables.includes('*') || tables.some((t) => watched.has(t)));

    async function refresh() {
      if (refreshing) { refreshAgain = true; return; }
      // A save is on its way: the page is about to be replaced anyway.
      if (document.querySelector('form[data-pending]')) return;
      refreshing = true;
      try {
        const response = await fetch(window.location.href, { cache: 'no-store', redirect: 'manual', headers: { 'X-Live': '1' } });
        if (!response.ok) return;
        const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
        const nextMain = doc.querySelector('main');
        if (!nextMain) return;
        if (!applyLive(main, nextMain)) offerRefresh();
        const bell = document.querySelector('.topbar .bell');
        const nextBell = doc.querySelector('.topbar .bell');
        if (bell && nextBell && bell.outerHTML !== nextBell.outerHTML) bell.replaceWith(document.importNode(nextBell, true));
      } catch (error) {
        /* The next change tries again. */
      } finally {
        refreshing = false;
        if (refreshAgain) { refreshAgain = false; refresh(); }
      }
    }

    function scheduleRefresh() {
      window.clearTimeout(refreshTimer);
      refreshTimer = window.setTimeout(refresh, LIVE_DEBOUNCE_MS);
    }

    function schedulePoll(delay) {
      window.clearTimeout(pollTimer);
      pollTimer = window.setTimeout(poll, delay);
    }

    async function poll() {
      if (stopped || document.hidden || controller) return; // never two requests at once
      controller = new AbortController();
      try {
        const response = await fetch(`/live?since=${seq}`, { cache: 'no-store', redirect: 'manual', signal: controller.signal, headers: { 'X-Live': '1' } });
        if (response.type === 'opaqueredirect' || response.status === 401 || response.status === 403) { stopped = true; return; } // signed out
        if (!response.ok) throw new Error(`live ${response.status}`);
        const data = await response.json();
        failures = 0;
        if (data.seq !== seq) {
          const relevant = data.seq > seq ? matters(data.tables) : true; // a smaller number: the database was restored
          seq = data.seq;
          if (relevant) scheduleRefresh();
        }
        controller = null;
        schedulePoll(Math.max(data.retry_ms || 0, LIVE_MIN_GAP_MS));
      } catch (error) {
        const aborted = error && error.name === 'AbortError';
        controller = null;
        if (!aborted) {
          failures += 1;
          schedulePoll(Math.min(LIVE_MAX_BACKOFF_MS, 1000 * 2 ** failures));
        }
      }
    }

    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        window.clearTimeout(pollTimer);
        if (controller) controller.abort();
      } else {
        schedulePoll(0); // catch up at once: the server answers straight away if anything changed meanwhile
      }
    });
    window.addEventListener('pagehide', () => { stopped = true; if (controller) controller.abort(); });
    schedulePoll(LIVE_MIN_GAP_MS);
  }

  /* ---- Edit locks (app/bms/editing.py): one person edits a record at a time. ----
     The editing page renews its short lease every few seconds and gives it back when it closes; a page that
     found the record busy checks until it frees, then opens for editing by itself. */
  const LOCK_WAIT_POLL_MS = 5000;

  function lockRequestBody(entity, entityId, csrf) {
    const data = new FormData();
    data.append('csrf', csrf);
    data.append('entity', entity);
    data.append('entity_id', entityId);
    return data;
  }

  function setupEditLocks() {
    const hold = document.querySelector('input[data-lock-hold]');
    if (hold) {
      const form = hold.closest('form');
      const csrf = form ? (form.querySelector('input[name="csrf"]') || {}).value : '';
      const { entity, entityId } = hold.dataset;
      const every = (Number(hold.dataset.renewSeconds) || 30) * 1000;
      let saving = false;
      let renewing = false;
      if (form) form.addEventListener('submit', () => { saving = true; }); // the save itself gives the lease back
      const renew = async () => {
        if (renewing || saving || document.hidden) return;
        renewing = true;
        try {
          const response = await fetch('/locks/renew', { method: 'POST', body: lockRequestBody(entity, entityId, csrf), redirect: 'manual' });
          if (!response.ok) return;
          const data = await response.json();
          if (!data.held && form && !form.dataset.lockLost) {
            form.dataset.lockLost = 'true';
            const lost = document.createElement('p');
            lost.className = 'notice notice-warn';
            lost.setAttribute('role', 'alert');
            lost.textContent = `${data.holder} took over editing this record. Your changes cannot be saved here; copy anything you need, then open it again.`;
            form.before(lost);
            form.querySelectorAll('input, select, textarea, button').forEach((control) => { control.disabled = true; });
          }
        } catch (error) {
          /* Offline for a moment: the next renewal tries again before the lease runs out. */
        } finally {
          renewing = false;
        }
      };
      window.setInterval(renew, every);
      document.addEventListener('visibilitychange', () => { if (!document.hidden) renew(); });
      window.addEventListener('pagehide', () => {
        if (!saving && navigator.sendBeacon) navigator.sendBeacon('/locks/release', lockRequestBody(entity, entityId, csrf));
      });
    }

    const wait = document.querySelector('[data-lock-wait]');
    if (wait) {
      const { entity, entityId } = wait.dataset;
      const check = async () => {
        if (document.hidden) return;
        try {
          const response = await fetch(`/locks/status?entity=${encodeURIComponent(entity)}&entity_id=${encodeURIComponent(entityId)}`,
            { cache: 'no-store', redirect: 'manual' });
          if (!response.ok) return;
          const data = await response.json();
          if (data.free) window.location.reload(); // free now: reopening takes the lease for this person
        } catch (error) {
          /* Try again on the next tick. */
        }
      };
      window.setInterval(check, LOCK_WAIT_POLL_MS);
    }
  }

  // Typed readings live only in the page until Save; a sort link or Next would throw them away.
  // Add homeowner: choosing the phase puts its next account number in the box (office, 2026-12-10), unless the person
  // typed a number of their own. The server still refuses a number already used in the phase.
  function setupNextAccountNo() {
    const phase = document.querySelector('select[data-next-numbers]');
    const box = phase && phase.form ? phase.form.querySelector('input[name="account_no"]') : null;
    if (!box) return;
    const numbers = JSON.parse(phase.getAttribute('data-next-numbers'));
    let suggested = '';
    phase.addEventListener('change', () => {
      if (box.value.trim() !== '' && box.value !== suggested) return;
      suggested = numbers[phase.value] || '';
      box.value = suggested;
    });
  }

  // Cashier, miscellaneous: each kind of fee has its own amount box. At least one is needed, a kind that says nothing by
  // itself needs its details once it has an amount, and details need an amount. A guide only: the server asks for the
  // same on save (payments._typed_fees, cashier.MISC_NEEDS_DETAILS).
  function setupMiscFees() {
    const forms = new Set([...document.querySelectorAll('input[data-fee]')].map((box) => box.form));
    forms.forEach((form) => {
      const amounts = [...form.querySelectorAll('input[data-fee]')];
      const refresh = () => {
        const isAnyTyped = amounts.some((box) => box.value.trim() !== '');
        amounts.forEach((box, index) => {
          const details = form.querySelector(`input[name="misc_details_${box.getAttribute('data-fee')}"]`);
          const hasAmount = box.value.trim() !== '';
          details.required = hasAmount && details.hasAttribute('data-fee-needs-details');
          let problem = '';
          if (!hasAmount && details.value.trim() !== '') problem = 'Type the amount paid, or clear the box beside it.';
          else if (!isAnyTyped && index === 0) problem = 'Type the amount beside what is paid.';
          box.setCustomValidity(problem);
        });
      };
      form.addEventListener('input', refresh);
      refresh();
    });
  }

  function setupUnsavedGuard() {
    let dirty = false;
    document.addEventListener('input', (event) => {
      if (event.target instanceof HTMLInputElement && event.target.closest('form[method="post"]') && event.target.hasAttribute('data-grid')) dirty = true;
    });
    document.addEventListener('submit', () => { dirty = false; });
    window.addEventListener('beforeunload', (event) => {
      if (!dirty) return;
      event.preventDefault();
      event.returnValue = '';
    });
  }

  // "Go back" returns to where the person was (Jorell, 2026-12-05): a search, its filters, page and sort are not typed
  // again. Each page's last address in this browser tab is kept, and every breadcrumb to that page goes back to it.
  // The Back link goes to the page the person came from; after a Back press it follows the breadcrumb, so two pages
  // never send the person back and forth between each other.
  const PLACES_KEY = 'bms:places';
  const VIA_BACK_KEY = 'bms:via-back';
  const MAX_PLACES = 60;

  function readStored(key, fallback) {
    try {
      const value = JSON.parse(sessionStorage.getItem(key));
      return value === null ? fallback : value;
    } catch (error) {
      return fallback; // private window or blocked storage: links stay as the server wrote them
    }
  }

  function writeStored(key, value) {
    try {
      sessionStorage.setItem(key, JSON.stringify(value));
    } catch (error) { /* as above */ }
  }

  function setupReturnPlaces() {
    const places = readStored(PLACES_KEY, {});
    const here = window.location.pathname;
    const heading = document.querySelector('main h1');
    delete places[here]; // re-added last: the oldest place is dropped first
    places[here] = { url: here + window.location.search, title: heading ? heading.textContent.trim() : '' };
    Object.keys(places).slice(0, -MAX_PLACES).forEach((path) => { delete places[path]; });
    writeStored(PLACES_KEY, places);

    const cameBack = readStored(VIA_BACK_KEY, false);
    writeStored(VIA_BACK_KEY, false);
    document.querySelectorAll('.crumbs a').forEach((link) => {
      const target = new URL(link.getAttribute('href'), window.location.href);
      const place = places[target.pathname];
      if (target.origin === window.location.origin && !target.search && place) link.setAttribute('href', place.url);
      link.addEventListener('click', () => writeStored(VIA_BACK_KEY, true));
    });

    const back = document.querySelector('.crumbs-back');
    if (!back || cameBack || !document.referrer) return;
    let from;
    try {
      from = new URL(document.referrer);
    } catch (error) {
      return;
    }
    const place = places[from.pathname];
    if (from.origin !== window.location.origin || from.pathname === here || !place || !place.title) return;
    back.setAttribute('href', from.pathname + from.search);
    back.lastChild.textContent = 'Back to ' + place.title;
  }

  // A tab is a link to the same page with another section, so the browser opened it at the top and the person had to
  // scroll back down to the tabs after every press (office, 2026-12-05). The tab bar keeps its place on the screen.
  const TAB_PLACE_KEY = 'bms:tab-place';
  const TAB_PLACE_FRESH_MS = 15000;

  function setupTabPlace() {
    const tabs = document.querySelector('main .tabs');
    if (!tabs) return;
    tabs.addEventListener('click', (event) => {
      const link = event.target.closest('a[href]');
      if (!link) return;
      writeStored(TAB_PLACE_KEY, { path: window.location.pathname, top: tabs.getBoundingClientRect().top, at: Date.now() });
    });
    const saved = readStored(TAB_PLACE_KEY, null);
    writeStored(TAB_PLACE_KEY, null);
    if (!saved || saved.path !== window.location.pathname || Date.now() - saved.at > TAB_PLACE_FRESH_MS) return;
    const keepTabsInPlace = () => window.scrollTo(0, window.scrollY + tabs.getBoundingClientRect().top - saved.top);
    keepTabsInPlace();
    const placed = window.scrollY;
    // Fonts and pictures can still move the page; follow them unless the person has scrolled meanwhile.
    window.addEventListener('load', () => { if (window.scrollY === placed) keepTabsInPlace(); }, { once: true });
  }

  /* ---- Areas of a phase (Homeowners > Areas) ----
     Dragging is a shorter way to press the page's own buttons: a dropped homeowner is ticked, the area chosen and the form
     sent. The page comes back at the same place, with the same search. */
  const AREA_PLACE_KEY = 'bms:area-place';
  const AREA_PLACE_FRESH_MS = 15000;

  function setupAreaRows() {
    const list = document.querySelector('[data-area-rows]');
    if (!list) return;
    const rowOf = (node) => node.closest('[data-area-row]');
    const shownRows = () => Array.from(list.querySelectorAll('[data-area-row]:not([data-area-spare])'));
    const add = document.querySelector('[data-area-add]');
    const showAdd = () => { add.disabled = !list.querySelector('[data-area-spare]'); };
    let dragged = null;

    add.addEventListener('click', () => {
      const spare = list.querySelector('[data-area-spare]');
      const last = shownRows().pop();
      spare.removeAttribute('data-area-spare');
      if (last) last.after(spare);
      showAdd();
      spare.querySelector('.area-name input').focus();
    });
    list.addEventListener('click', (event) => {
      const row = rowOf(event.target);
      const shift = event.target.closest('[data-area-shift]');
      if (event.target.closest('[data-area-remove]')) row.remove();
      if (!shift) return;
      const rows = shownRows();
      const other = rows[rows.indexOf(row) + (shift.dataset.areaShift === 'up' ? -1 : 1)];
      if (!other) return;
      if (shift.dataset.areaShift === 'up') other.before(row);
      else other.after(row);
      shift.focus();
    });
    list.addEventListener('input', (event) => {
      if (event.target.hasAttribute('data-own-colour')) event.target.previousElementSibling.querySelector('input').checked = true;
    });
    // Only the grip starts a drag, so the text in the boxes can still be selected with the mouse.
    list.addEventListener('pointerdown', (event) => {
      if (event.target.closest('[data-area-grip]')) rowOf(event.target).draggable = true;
    });
    list.addEventListener('pointerup', () => shownRows().forEach((row) => { row.draggable = false; }));
    list.addEventListener('dragstart', (event) => {
      dragged = rowOf(event.target);
      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setData('text/plain', '');
      dragged.classList.add('is-dragged');
    });
    list.addEventListener('dragover', (event) => {
      if (!dragged) return;
      event.preventDefault();
      const over = rowOf(event.target);
      if (!over || over === dragged) return;
      const box = over.getBoundingClientRect();
      if (event.clientY < box.top + box.height / 2) over.before(dragged);
      else over.after(dragged);
    });
    list.addEventListener('drop', (event) => event.preventDefault());
    list.addEventListener('dragend', () => {
      if (!dragged) return;
      dragged.classList.remove('is-dragged');
      dragged.draggable = false;
      dragged = null;
    });
    showAdd();
  }

  function setupAreaBoard() {
    const board = document.querySelector('[data-area-board]');
    if (!board) return;
    const form = board.closest('form');
    const find = form.querySelector('[data-area-find]');
    const count = form.querySelector('[data-area-count]');
    const target = form.elements.namedItem('to_area');
    const columns = Array.from(board.querySelectorAll('[data-area-column]'));
    const cards = Array.from(board.querySelectorAll('[data-area-card]'));
    const words = new Map(cards.map((card) => [card, card.textContent.toLowerCase()]));
    const boxOf = (card) => card.querySelector('input');
    const ticked = () => cards.filter((card) => boxOf(card).checked);
    let isDragging = false;

    const showCount = () => {
      const chosen = ticked();
      const unseen = chosen.filter((card) => card.hidden).length;
      count.textContent = chosen.length
        ? `${chosen.length.toLocaleString('en-US')} ticked${unseen ? `, ${unseen.toLocaleString('en-US')} of them not shown by the search` : ''}`
        : 'Nobody is ticked';
    };
    const filter = () => {
      const wanted = find.value.toLowerCase().split(/\s+/).filter(Boolean);
      cards.forEach((card) => { card.hidden = !wanted.every((word) => words.get(card).includes(word)); });
      columns.forEach((column) => {
        const all = column.querySelectorAll('[data-area-card]');
        const shown = Array.from(all).filter((card) => !card.hidden).length;
        column.querySelector('[data-area-total]').textContent = wanted.length
          ? `${shown.toLocaleString('en-US')} of ${all.length.toLocaleString('en-US')}` : all.length.toLocaleString('en-US');
      });
      showCount();
    };
    const tick = (chosen, isTicked) => {
      chosen.forEach((card) => { boxOf(card).checked = isTicked; });
      showCount();
    };

    find.addEventListener('input', filter);
    find.addEventListener('keydown', (event) => { if (event.key === 'Enter') event.preventDefault(); }); // Enter must not send the form
    form.querySelector('[data-area-tick]').addEventListener('click', () => tick(cards.filter((card) => !card.hidden), true));
    form.querySelector('[data-area-untick]').addEventListener('click', () => tick(cards, false));
    board.addEventListener('change', showCount);

    board.addEventListener('dragstart', (event) => {
      const card = event.target.closest('[data-area-card]');
      if (!card || form.dataset.pending) { event.preventDefault(); return; }
      if (!boxOf(card).checked) { // dragging somebody who is not ticked moves that one only
        tick(cards, false);
        tick([card], true);
      }
      isDragging = true;
      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setData('text/plain', '');
      ticked().forEach((each) => each.classList.add('is-dragged'));
    });
    board.addEventListener('dragover', (event) => {
      const column = event.target.closest('[data-area-column]');
      if (!isDragging || !column) return;
      event.preventDefault();
      columns.forEach((each) => each.classList.toggle('is-over', each === column));
    });
    board.addEventListener('dragend', () => {
      isDragging = false;
      cards.forEach((card) => card.classList.remove('is-dragged'));
      columns.forEach((column) => column.classList.remove('is-over'));
    });
    board.addEventListener('drop', (event) => {
      const column = event.target.closest('[data-area-column]');
      if (!isDragging || !column) return;
      event.preventDefault();
      isDragging = false;
      if (ticked().every((card) => column.contains(card))) return; // dropped where they already are
      target.value = column.dataset.areaColumn;
      target.dispatchEvent(new Event('change', { bubbles: true }));
      form.requestSubmit();
    });

    form.addEventListener('submit', () => writeStored(AREA_PLACE_KEY, {
      path: window.location.pathname, at: Date.now(), find: find.value, top: window.scrollY, left: board.scrollLeft,
      columns: columns.map((column) => [column.dataset.areaColumn, column.querySelector('[data-area-cards]').scrollTop]),
    }));
    const saved = readStored(AREA_PLACE_KEY, null);
    writeStored(AREA_PLACE_KEY, null);
    const isBack = saved && saved.path === window.location.pathname && Date.now() - saved.at < AREA_PLACE_FRESH_MS;
    if (isBack) find.value = saved.find;
    filter();
    if (!isBack) return;
    const tops = new Map(saved.columns);
    columns.forEach((column) => { column.querySelector('[data-area-cards]').scrollTop = tops.get(column.dataset.areaColumn) || 0; });
    board.scrollLeft = saved.left;
    window.scrollTo(0, saved.top);
  }

  /* ---- Receipt layout editor (Admin > Receipt printing) ----
     The number boxes under "Exact numbers" are the only state: dragging, the arrows and the size buttons write them,
     and the sample receipt is redrawn from them. layout.css drew it at the SAVED values, so each detail is moved by
     the difference between its box and the box's saved value (the value attribute). */
  const RP_MOVE_LIMIT = 40;
  const RP_OFFSET_LIMIT = 30;
  const RP_SIZE_RANGE = [60, 160];
  const MM_PER_PX = 25.4 / 96;

  function setupReceiptEditor() {
    const editor = document.querySelector('[data-rp-editor]');
    if (!editor) return;
    const form = editor.closest('form');
    const page = editor.querySelector('.rp-page');
    const content = editor.querySelector('.rp-content');
    const pick = editor.querySelector('[data-rp-pick]');
    const step = editor.querySelector('[data-rp-step]');
    const readout = editor.querySelector('[data-rp-readout]');
    const box = (name) => form.querySelector(`[name="${name}"]`);
    const value = (name) => { const parsed = parseFloat(box(name).value); return Number.isFinite(parsed) ? parsed : 0; };
    const saved = (name) => { const parsed = parseFloat(box(name).getAttribute('value')); return Number.isFinite(parsed) ? parsed : 0; };
    const details = Array.from(pick.options).map((option) => option.value).filter((key) => key !== 'all');
    const labelOf = (key) => pick.querySelector(`option[value="${key}"]`).textContent;
    const clamp = (number, low, high) => Math.min(high, Math.max(low, number));
    const round = (number) => Math.round(number * 10) / 10;
    let changed = false;

    function write(name, number) {
      box(name).value = String(round(number));
      changed = true;
    }

    function redraw() {
      const scaleX = value('scale_x') / 100 || 1;
      const scaleY = value('scale_y') / 100 || 1;
      content.style.setProperty('transform', `translate(${value('offset_x')}mm, ${value('offset_y')}mm) scale(${scaleX}, ${scaleY})`);
      details.forEach((key) => {
        const dx = value(`fx_${key}`) - saved(`fx_${key}`);
        const dy = value(`fy_${key}`) - saved(`fy_${key}`);
        content.querySelectorAll(`[data-detail="${key}"]`).forEach((element) => {
          element.style.setProperty('translate', `${round(dx)}mm ${round(dy)}mm`);
          element.style.setProperty('--rp-size', String(value(`fs_${key}`) / 100));
        });
      });
      const chosen = pick.value;
      content.querySelectorAll('[data-detail]').forEach((element) => {
        element.classList.toggle('is-chosen', element.dataset.detail === chosen);
      });
      page.classList.toggle('is-all-chosen', chosen === 'all');
      readout.textContent = chosen === 'all'
        ? `Everything together: ${describe(value('offset_x'), value('offset_y'))}.`
        : `${labelOf(chosen)}: ${describe(value(`fx_${chosen}`), value(`fy_${chosen}`))}, letters ${value(`fs_${chosen}`)}%.`;
    }

    function describe(x, y) {
      const across = x === 0 ? 'not moved across' : `${Math.abs(x)} mm ${x > 0 ? 'right' : 'left'}`;
      const down = y === 0 ? 'not moved up or down' : `${Math.abs(y)} mm ${y > 0 ? 'down' : 'up'}`;
      return `${across}, ${down}`;
    }

    function move(key, x, y) {
      if (key === 'all') {
        write('offset_x', clamp(x, -RP_OFFSET_LIMIT, RP_OFFSET_LIMIT));
        write('offset_y', clamp(y, -RP_OFFSET_LIMIT, RP_OFFSET_LIMIT));
      } else {
        write(`fx_${key}`, clamp(x, -RP_MOVE_LIMIT, RP_MOVE_LIMIT));
        write(`fy_${key}`, clamp(y, -RP_MOVE_LIMIT, RP_MOVE_LIMIT));
      }
      redraw();
    }

    function position(key) {
      return key === 'all' ? [value('offset_x'), value('offset_y')] : [value(`fx_${key}`), value(`fy_${key}`)];
    }

    function nudge(across, down) {
      const distance = parseFloat(step.value) || 0.5;
      const [x, y] = position(pick.value);
      move(pick.value, x + across * distance, y + down * distance);
    }

    function resize(delta) {
      (pick.value === 'all' ? details : [pick.value]).forEach((key) => {
        write(`fs_${key}`, clamp(value(`fs_${key}`) + delta, RP_SIZE_RANGE[0], RP_SIZE_RANGE[1]));
      });
      redraw();
    }

    editor.querySelectorAll('[data-rp-nudge]').forEach((button) => {
      const [across, down] = button.dataset.rpNudge.split(',').map(Number);
      button.addEventListener('click', () => nudge(across, down));
    });
    editor.querySelectorAll('[data-rp-size]').forEach((button) => {
      button.addEventListener('click', () => resize(Number(button.dataset.rpSize)));
    });
    pick.addEventListener('change', redraw);

    // Drag: a detail moves itself, the paper around the details moves everything together.
    let drag = null;
    page.addEventListener('pointerdown', (event) => {
      const detail = event.target.closest('[data-detail]');
      pick.value = detail ? detail.dataset.detail : 'all';
      const [x, y] = position(pick.value);
      // Inside the stretched content a screen pixel is less (or more) than a millimetre of the receipt.
      const scaleX = detail ? value('scale_x') / 100 || 1 : 1;
      const scaleY = detail ? value('scale_y') / 100 || 1 : 1;
      drag = { key: pick.value, startX: event.clientX, startY: event.clientY, x, y, scaleX, scaleY };
      page.setPointerCapture(event.pointerId);
      event.preventDefault();
      redraw();
    });
    page.addEventListener('pointermove', (event) => {
      if (!drag) return;
      const zoom = page.getBoundingClientRect().width / page.offsetWidth || 1;  // browser zoom of the page
      const dx = ((event.clientX - drag.startX) / zoom) * MM_PER_PX / drag.scaleX;
      const dy = ((event.clientY - drag.startY) / zoom) * MM_PER_PX / drag.scaleY;
      move(drag.key, drag.x + dx, drag.y + dy);
    });
    const endDrag = () => { drag = null; };
    page.addEventListener('pointerup', endDrag);
    page.addEventListener('pointercancel', endDrag);

    // Arrow keys nudge while the receipt has the focus.
    page.tabIndex = 0;
    page.setAttribute('aria-label', 'Receipt layout: arrow keys move what is chosen');
    page.addEventListener('keydown', (event) => {
      const arrows = { ArrowUp: [0, -1], ArrowDown: [0, 1], ArrowLeft: [-1, 0], ArrowRight: [1, 0] };
      if (!arrows[event.key]) return;
      event.preventDefault();
      nudge(...arrows[event.key]);
    });

    editor.querySelector('[data-rp-grid]').addEventListener('change', (event) => {
      page.classList.toggle('rp-grid', event.target.checked);
    });
    editor.querySelector('[data-rp-paper]').addEventListener('change', (event) => {
      const [width, height] = event.target.value.split('x');
      write('width', Number(width));
      write('height', Number(height));
    });
    editor.querySelector('[data-rp-reset]').addEventListener('click', () => {
      form.querySelectorAll('[data-rp-input]').forEach((input) => { input.value = input.dataset.default; });
      const paper = editor.querySelector('[data-rp-paper]');
      paper.value = `${box('width').value}x${box('height').value}`;
      changed = true;
      redraw();
      readout.textContent = 'Measured positions put back on the screen. Press Save to keep them.';
    });
    form.querySelectorAll('[data-rp-input]').forEach((input) => {
      input.addEventListener('input', () => { changed = true; redraw(); });
    });
    form.addEventListener('submit', () => { changed = false; });
    window.addEventListener('beforeunload', (event) => {
      if (!changed) return;
      event.preventDefault();
      event.returnValue = '';
    });
    redraw();
  }

  document.addEventListener('DOMContentLoaded', () => {
    setupReceiptEditor();
    setupReturnPlaces();
    setupTabPlace();
    setupAreaRows();
    setupAreaBoard();
    setupTables();
    setupCopy();
    setupFilterAutoApply();
    setupDialogs();
    setupUnsavedGuard();
    setupSelectAll();
    setupNextAccountNo();
    setupMiscFees();
    document.querySelectorAll('[data-print]').forEach((button) => {
      button.addEventListener('click', () => window.print());
    });
    setupLiveConsumption();
    setupCashCount();
    setupPaySum();
    setupDuesRange();
    setupLiveClock();
    document.querySelectorAll('[data-theme-toggle]').forEach((button) => {
      button.addEventListener('click', toggleTheme);
    });
    document.querySelectorAll('[data-go-back]').forEach((button) => {
      button.addEventListener('click', () => window.history.back());
    });
    setupMenuSheet();
    setupInstantNav();
    setupLoadingBar();
    setupLive();
    setupEditLocks();
    setupGridKeys();
  });
})();
