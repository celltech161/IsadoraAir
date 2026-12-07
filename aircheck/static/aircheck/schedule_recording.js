/* 2.1-B Release B: the Schedule page cassette. Marks each hour that a recording
 * rule selects and opens a dialog to add, inspect or except rules there.
 *
 *   solid cassette   an explicit rule records this position (weekly or one date)
 *   dashed cassette  a Rotation or Playlist rule records what is scheduled here
 *   struck cassette  an exception stops a rule from recording here
 *
 * Rules target a schedule position or content, never a log item or a title.
 * Text is set through textContent only. */
(() => {
  const config = document.getElementById('recordingScheduleConfig');
  if (!config) return;
  const MARKS_URL = config.dataset.marksUrl;
  const RULES_URL = config.dataset.rulesUrl;
  const WORKSPACE_URL = config.dataset.workspaceUrl;
  const DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
  const ICON = 'M2 4h20v16H2zM4 6v8h16V6zM8.5 12a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zm7 0a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zM7 20l2-4h6l2 4';
  let state = {visible: false, can_edit: false, rules: []};
  let observerTimer = null;

  const el = (tag, attrs = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === 'class') node.className = value;
      else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? '' : value);
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  };
  const icon = () => {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute('d', ICON);
    svg.append(path);
    return svg;
  };
  const csrf = () => decodeURIComponent((document.cookie.split('; ').find(c => c.startsWith('csrftoken=')) || '').slice(10));
  const pad = n => String(n).padStart(2, '0');
  const timeText = minute => {
    const h = Math.floor(minute / 60), m = minute % 60;
    return `${h % 12 || 12}:${pad(m)} ${h < 12 ? 'AM' : 'PM'}`;
  };
  const isoWeekday = iso => (new Date(`${iso}T12:00:00Z`).getUTCDay() + 6) % 7;     // Monday = 0
  const today = () => (typeof stationIsoDate === 'function' ? stationIsoDate() : new Date().toISOString().slice(0, 10));
  const nextDateFor = weekday => {
    const start = today();
    const base = new Date(`${start}T12:00:00Z`);
    const offset = (weekday - isoWeekday(start) + 7) % 7;
    return new Date(base.getTime() + offset * 86400000).toISOString().slice(0, 10);
  };

  async function send(url, method, body) {
    const response = await fetch(url, {method, headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf()},
                                       body: body === undefined ? undefined : JSON.stringify(body)});
    const reply = await response.json().catch(() => ({}));
    if (!response.ok) {
      const fields = reply.fields ? Object.values(reply.fields).flat().join(' ') : '';
      throw new Error([reply.error || `Request failed (${response.status})`, fields].filter(Boolean).join(' '));
    }
    return reply;
  }

  async function loadMarks() {
    try {
      const response = await fetch(MARKS_URL, {cache: 'no-store'});
      if (!response.ok) return;
      state = await response.json();
    } catch (_) {
      return;                                    // the Schedule works without recording marks
    }
    decorate();
  }

  // --- what applies to one position ---------------------------------------
  function contentAt(day, hour, date) {
    if (date) {
      const row = document.querySelector(`.date-hour-row[data-date="${date}"][data-hour="${hour}"]`);
      return row && row.dataset.contentKind ? {kind: row.dataset.contentKind, contentId: Number(row.dataset.contentId),
                                               contentName: row.dataset.contentName} : null;
    }
    try { return (cellRotations[day] || {})[hour] || null; } catch (_) { return null; }  // global from the Schedule page
  }

  function rulesAt(ctx) {
    const inHour = minute => minute != null && Math.floor(minute / 60) === ctx.hour;
    const content = contentAt(ctx.day, ctx.hour, ctx.date);
    const found = [];
    for (const rule of state.rules) {
      if (rule.parent) continue;
      let applies = false;
      if (rule.kind === 'weekly') applies = rule.weekday === ctx.day && inHour(rule.start_minute);
      else if (rule.kind === 'occurrence') {
        applies = inHour(rule.start_minute) && (ctx.date ? rule.date === ctx.date : rule.date >= today() && isoWeekday(rule.date) === ctx.day);
      } else if (rule.kind === 'date') applies = !!ctx.date && rule.date === ctx.date;
      else if (content && (rule.kind === 'rotation' || rule.kind === 'playlist')) {
        applies = content.kind === rule.kind && Number(content.contentId) === rule[rule.kind];
      }
      if (!applies) continue;
      const exceptions = state.rules.filter(r => r.parent === rule.id && (
        (r.kind === 'weekly' && r.weekday === ctx.day && inHour(r.start_minute)) ||
        (r.kind === 'occurrence' && inHour(r.start_minute) && (!ctx.date || r.date === ctx.date)) ||
        (r.kind === 'date' && (ctx.date ? r.date === ctx.date : r.date >= today() && isoWeekday(r.date) === ctx.day))));
      found.push({rule, exceptions});
    }
    return found;
  }

  function markFor(ctx) {
    const found = rulesAt(ctx);
    const records = found.filter(f => f.rule.action === 'record' && f.rule.enabled);
    const excluded = found.some(f => f.rule.action === 'skip' && f.rule.enabled)
      || records.some(f => f.exceptions.some(e => e.enabled && (e.kind !== 'date' || ctx.date)));
    const live = records.filter(f => !f.exceptions.some(e => e.enabled && (e.kind !== 'date' || ctx.date)));
    if (live.some(f => f.rule.level === 'explicit')) return {mark: 'explicit', text: 'Scheduled: recorded by a rule for this position'};
    if (live.length) return {mark: 'recurring', text: `Inherited: recorded by a ${live[0].rule.kind} rule`};
    if (excluded) return {mark: 'excluded', text: 'Excluded: a recording rule is excepted here'};
    return {mark: found.length ? 'paused' : 'none', text: 'Recording rules'};
  }

  // --- decoration -----------------------------------------------------------
  function contexts() {
    const list = [];
    for (const cell of document.querySelectorAll('.grid-cell[data-day][data-hour]')) {
      list.push({node: cell, host: cell, day: Number(cell.dataset.day), hour: Number(cell.dataset.hour), place: 'grid'});
    }
    for (const row of document.querySelectorAll('.mobile-hour-cell[data-day][data-hour]')) {
      list.push({node: row, host: row, day: Number(row.dataset.day), hour: Number(row.dataset.hour), place: 'mobile'});
    }
    for (const row of document.querySelectorAll('.date-hour-row[data-date][data-hour]')) {
      list.push({node: row, host: row.querySelector('.date-hour-actions') || row, date: row.dataset.date,
                 day: isoWeekday(row.dataset.date), hour: Number(row.dataset.hour), place: 'date'});
    }
    return list;
  }

  function decorate() {
    if (!state.visible) return;
    for (const ctx of contexts()) {
      let button = ctx.host.querySelector(':scope > .rec-cassette');
      if (!button) {
        button = el('button', {type: 'button', class: 'rec-cassette', onclick: event => {
          event.stopPropagation();
          openDialog({day: ctx.day, hour: ctx.hour, date: ctx.date || null});
        }}, icon());
        button.addEventListener('contextmenu', event => event.stopPropagation());
        ctx.host.append(button);
      }
      const {mark, text} = markFor(ctx);
      const className = `rec-cassette rec-${ctx.place} mark-${mark}`;
      if (button.className !== className) button.className = className;
      const where = ctx.date ? `${ctx.date} ${timeText(ctx.hour * 60)}` : `${DAY_NAMES[ctx.day]} ${timeText(ctx.hour * 60)}`;
      const label = `${text} — ${where}`;
      if (button.title !== label) {
        button.title = label;
        button.setAttribute('aria-label', label);
      }
    }
  }

  // --- dialog ---------------------------------------------------------------
  let dialog = null;

  function ensureDialog() {
    if (dialog) return dialog;
    dialog = el('dialog', {class: 'rec-dialog', 'aria-labelledby': 'recDialogTitle'});
    document.body.append(dialog);
    return dialog;
  }

  function radio(name, value, text, checked) {
    return el('label', {class: 'rec-choice'}, el('input', {type: 'radio', name, value, checked}), el('span', {}, text));
  }

  function openDialog(ctx) {
    const box = ensureDialog();
    const content = contentAt(ctx.day, ctx.hour, ctx.date);
    const status = el('p', {class: 'rec-dialog-status', role: 'status'});
    const where = ctx.date ? `${new Date(`${ctx.date}T12:00:00Z`).toLocaleDateString([], {weekday: 'long', month: 'short', day: 'numeric', timeZone: 'UTC'})}`
                           : `every ${DAY_NAMES[ctx.day]}`;
    const minute = el('select', {name: 'minute', 'aria-label': 'Program start minute'},
      ...Array.from({length: 60}, (_, m) => el('option', {value: m}, `:${pad(m)}`)));
    const body = [];
    body.push(el('h2', {id: 'recDialogTitle'}, `Recording — ${timeText(ctx.hour * 60)} hour, ${where}`));
    if (content) body.push(el('p', {class: 'rec-dialog-help'}, `Scheduled here: ${content.contentName || content.kind}`));

    const existing = rulesAt(ctx);
    const list = el('div', {class: 'rec-dialog-rules'});
    if (!existing.length) list.append(el('p', {class: 'rec-dialog-help'}, 'No recording rule selects this hour.'));
    for (const {rule, exceptions} of existing) list.append(ruleBlock(rule, exceptions, ctx, status));
    body.push(el('h3', {}, 'Rules here'), list);

    if (state.can_edit) {
      const form = el('form', {class: 'rec-dialog-form', method: 'dialog'});
      const occurrenceDate = el('input', {type: 'date', name: 'date', value: ctx.date || nextDateFor(ctx.day), 'aria-label': 'Date'});
      const scopes = [radio('scope', 'weekly', `Every ${DAY_NAMES[ctx.day]} at this position`, !ctx.date),
                      el('div', {class: 'rec-choice-row'}, radio('scope', 'occurrence', 'Only on', !!ctx.date), occurrenceDate)];
      if (content && (content.kind === 'rotation' || content.kind === 'playlist')) {
        scopes.push(radio('scope', content.kind, `Every airing of ${content.kind === 'rotation' ? 'Rotation' : 'Playlist'} “${content.contentName}”`, false));
      }
      // Release D (D4): the Program Name defaults to "<Rotation or Playlist> - YYYY-MM-DD".
      // An untouched default is sent as no label at all, so the server keeps it
      // generated and names every airing of a recurring rule by its own date;
      // only a name the operator typed is stored as a custom name.
      const programName = content && content.contentName ? content.contentName : '';
      const nameInput = el('input', {name: 'label', class: 'rec-name', maxlength: '60', 'aria-describedby': 'recNameHelp',
                                     placeholder: programName ? '' : 'Program name (optional)'});
      const nameHelp = el('p', {class: 'rec-dialog-help', id: 'recNameHelp'});
      let generatedName = true;
      const defaultName = () => {
        if (!programName) return '';
        const scope = form.scope ? form.scope.value : (ctx.date ? 'occurrence' : 'weekly');
        const date = scope === 'occurrence' ? occurrenceDate.value : (ctx.date || nextDateFor(ctx.day));
        return date ? `${programName} - ${date}` : programName;
      };
      const refreshName = (keepText = false) => {
        const recurring = form.scope && form.scope.value !== 'occurrence';
        if (generatedName && !keepText) nameInput.value = defaultName();
        nameHelp.textContent = !programName ? 'Leave blank to name files after the program that airs.'
          : generatedName ? (recurring ? 'Default name — each airing is named with its own date.' : 'Default name.')
          : 'Custom name — kept exactly as typed.';
      };
      nameInput.addEventListener('input', () => {
        const typed = nameInput.value.trim();
        generatedName = !typed || typed === defaultName();
        refreshName(true);
      });
      form.addEventListener('change', event => {
        if (event.target === nameInput) return;
        refreshName();
      });
      form.append(
        el('h3', {}, 'Add a recording'),
        el('fieldset', {}, el('legend', {}, 'Record'), ...scopes),
        el('label', {class: 'rec-inline'}, 'Program starts at ', el('span', {}, String(ctx.hour % 12 || 12)), minute,
          el('span', {}, ctx.hour < 12 ? 'AM' : 'PM')),
        el('fieldset', {}, el('legend', {}, 'Timing'),
          radio('mode', 'program', 'Follow program — from its first audio to its last, however long it actually airs, with the station pre-roll and post-roll', true),
          radio('mode', 'clock', 'Follow clock — the scheduled window, with the station pre-roll and post-roll', false)),
        el('label', {class: 'rec-inline'}, 'Add to Library ',
          el('select', {name: 'library'}, el('option', {value: 'inherit'}, 'Station setting'),
             el('option', {value: 'on'}, 'Yes'), el('option', {value: 'off'}, 'No'))),
        el('label', {class: 'rec-inline'}, 'Program Name ', nameInput),
        nameHelp,
        el('div', {class: 'rec-dialog-actions'},
          el('button', {type: 'submit', class: 'primary'}, 'Add recording'),
          el('button', {type: 'button', onclick: () => box.close()}, 'Close')));
      refreshName();
      form.addEventListener('submit', async event => {
        event.preventDefault();
        const scope = form.scope.value;
        const start = ctx.hour * 60 + Number(form.minute.value);
        const label = generatedName ? '' : nameInput.value.trim();
        const payload = {kind: scope, action: 'record', mode: form.mode.value, library: form.library.value, label};
        if (scope === 'weekly') Object.assign(payload, {weekday: ctx.day, start_minute: start});
        if (scope === 'occurrence') Object.assign(payload, {date: occurrenceDate.value, start_minute: start});
        if (scope === 'rotation' || scope === 'playlist') payload[scope] = Number(content.contentId);
        try {
          await send(RULES_URL, 'POST', payload);
          await loadMarks();
          openDialog(ctx);
        } catch (e) {
          status.textContent = e.message;
        }
      });
      body.push(form);
    } else {
      body.push(el('p', {class: 'rec-dialog-help'}, 'Changing recording rules needs Schedule editing and Aircheck control.'),
                el('div', {class: 'rec-dialog-actions'}, el('button', {type: 'button', onclick: () => box.close()}, 'Close')));
    }
    body.push(status, el('p', {class: 'rec-dialog-help'},
      'Rules follow what airs, whichever schedule profile is active. ',
      el('a', {href: WORKSPACE_URL}, 'Open Recordings'), ' for upcoming recordings, history and all rules.'));
    box.replaceChildren(...body);
    if (!box.open) box.showModal();
  }

  function ruleBlock(rule, exceptions, ctx, status) {
    // Release D (D3): visible scope only; rule.level and precedence are unchanged.
    const scope = rule.action === 'skip' ? 'excluded' : rule.level === 'explicit' ? 'scheduled' : 'inherited';
    const tag = {scheduled: 'Scheduled', inherited: 'Inherited', excluded: 'Excluded'}[scope];
    const actions = [];
    const refresh = async () => { await loadMarks(); openDialog(ctx); };
    if (state.can_edit) {
      if (rule.action === 'record' && rule.kind !== 'occurrence') {
        const date = el('input', {type: 'date', value: ctx.date || nextDateFor(ctx.day), 'aria-label': 'Date to skip'});
        actions.push(el('span', {class: 'rec-choice-row'}, date, el('button', {type: 'button', onclick: async () => {
          try { await send(RULES_URL, 'POST', {kind: 'date', action: 'skip', date: date.value, parent: rule.id}); await refresh(); }
          catch (e) { status.textContent = e.message; }
        }}, 'Skip that date')));
        if (rule.kind === 'rotation' || rule.kind === 'playlist') {
          const minute = rule.start_minute ?? ctx.hour * 60;
          actions.push(el('button', {type: 'button', onclick: async () => {
            try {
              await send(RULES_URL, 'POST', {kind: 'weekly', action: 'skip', weekday: ctx.day, start_minute: minute, parent: rule.id});
              await refresh();
            } catch (e) { status.textContent = e.message; }
          }}, `Not at ${DAY_NAMES[ctx.day].slice(0, 3)} ${timeText(minute)}`));
        }
      }
      actions.push(el('button', {type: 'button', class: 'danger', onclick: async () => {
        if (!window.confirm(`Delete this rule and its exceptions?\n${rule.description}`)) return;
        try { await send(`${RULES_URL}${rule.id}/`, 'DELETE'); await refresh(); } catch (e) { status.textContent = e.message; }
      }}, 'Delete rule'));
    }
    const exceptionRows = exceptions.map(e => el('li', {}, el('span', {class: 'rec-tag rec-tag-excluded'}, 'Excluded'), ' ',
                                                 e.description, state.can_edit ? el('button', {type: 'button', class: 'link', onclick: async () => {
      try { await send(`${RULES_URL}${e.id}/`, 'DELETE'); await refresh(); } catch (err) { status.textContent = err.message; }
    }}, 'Remove exception') : null));
    return el('div', {class: `rec-dialog-rule level-${rule.level}${rule.enabled ? '' : ' paused'}`},
      el('div', {}, el('span', {class: `rec-tag rec-tag-${scope}`}, tag), ' ', rule.description, rule.enabled ? '' : ' (paused)'),
      el('div', {class: 'rec-dialog-help'}, rule.action === 'record'
        ? `${rule.mode === 'clock' ? 'Follows clock' : 'Follows program'} · Library: ${{inherit: 'station setting', on: 'yes', off: 'no'}[rule.library]}`
        : 'Excluded — no recording here'),
      exceptionRows.length ? el('ul', {class: 'rec-dialog-exceptions'}, ...exceptionRows) : null,
      actions.length ? el('div', {class: 'rec-dialog-actions'}, ...actions) : null);
  }

  // Redraw marks whenever the Schedule redraws its cells (idempotent: only
  // attributes change after the first pass, and attributes are not observed).
  const observer = new MutationObserver(() => {
    clearTimeout(observerTimer);
    observerTimer = setTimeout(decorate, 50);
  });
  for (const id of ['scheduleGrid', 'mobileHours', 'dateHourList']) {
    const node = document.getElementById(id);
    if (node) observer.observe(node, {childList: true, subtree: true});
  }
  loadMarks();
  setInterval(() => { if (!document.hidden) loadMarks(); }, 60000);
})();
