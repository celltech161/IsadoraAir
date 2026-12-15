/* 2.1-B Release B: the Recordings workspace (/recording/). Text only through textContent. */
(() => {
  const root = document.getElementById('recordingRoot');
  if (!root) return;
  const canEdit = root.dataset.canEdit === 'true';
  const CONFIRM = root.dataset.confirm;
  const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const LABELS = {
    active: 'Recording', waiting: 'Waiting for air', upcoming: 'Scheduled', scheduled: 'Scheduled',
    completed: 'Completed', combined: 'Combined', partial: 'Partial', interrupted: 'Interrupted',
    missed: 'Missed', cancelled: 'Cancelled', failed: 'Failed', excluded: 'Excluded',
  };
  const REASONS = {
    not_aired: 'the program did not air', recorder_disabled: 'Aircheck was disabled',
    not_recorded: 'nothing recorded it', not_captured: 'no audio was captured for it',
    operator_cancelled: 'cancelled by an operator', operator_stopped_recording: 'stopped by an operator',
    duration_limit: 'the maximum recording duration was reached', disabled: 'Aircheck was disabled',
    schedule_or_rules_changed: 'the schedule or rules changed',
  };
  let data = null;
  // Corrections D5.5: History polls every 10 s. Unchanged rows stay the same DOM nodes, and a preview player
  // is kept (moved, never recreated) while its recording's publication is unchanged, so playback position,
  // play/pause state and focus survive a poll. A player whose publication disappears or changes is revoked.
  const rowCache = new Map();          // key -> {json, node}; rebuilt each render from what was used
  const players = new Map();           // occurrence|leg|publication -> <audio>
  let usedRows = new Map();
  let usedPlayers = new Map();
  let overviewRequest = 0;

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

  // Release D (D3): operator-facing rule scope. Internal levels are unchanged:
  // explicit -> SCHEDULED (blue), recurring -> INHERITED (gray), skip -> EXCLUDED (amber).
  const RULE_BADGES = {scheduled: 'Scheduled', inherited: 'Inherited', excluded: 'Excluded'};
  const ruleScope = rule => rule.action === 'skip' ? 'excluded' : rule.level === 'explicit' ? 'scheduled' : 'inherited';
  const ruleBadge = rule => {
    const scope = ruleScope(rule);
    return el('span', {class: `tag rule-${scope}`, title: `${RULE_BADGES[scope]} recording rule`}, RULE_BADGES[scope]);
  };
  const csrf = () => decodeURIComponent((document.cookie.split('; ').find(c => c.startsWith('csrftoken=')) || '').slice(10));
  const when = iso => iso ? new Date(iso).toLocaleString([], {weekday: 'short', month: 'short', day: 'numeric',
                                                            hour: 'numeric', minute: '2-digit'}) : '—';
  const time = iso => iso ? new Date(iso).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit', second: '2-digit'}) : '—';
  const hhmm = iso => iso ? new Date(iso).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'}) : '—';
  const minutes = seconds => seconds == null ? '' : `${Math.floor(seconds / 60)}:${String(Math.round(seconds % 60)).padStart(2, '0')}`;
  const pill = (state, text) => el('span', {class: `pill s-${state}`}, text || LABELS[state] || state);
  const modeText = mode => mode === 'clock' ? 'Follows clock' : 'Follows program';

  async function send(url, method, body) {
    const response = await fetch(url, {method, headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf()},
                                       body: body === undefined ? undefined : JSON.stringify(body)});
    const reply = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(reply.error || reply.message || reply.reason || `Request failed (${response.status})`);
      error.reply = reply;
      throw error;
    }
    return reply;
  }

  // History polling owns the page warning. Each file action owns only its file's notice.
  const NOTICE_MS = 4000;
  const fileNotices = new Map();
  const fileActions = new Map();
  const fileName = file => file.name || `File ${(file.ordinal || 0) + 1}`;

  function clearFileNotice(id) {
    const notice = fileNotices.get(id);
    if (!notice) return;
    clearTimeout(notice.timer);
    notice.node.remove();
    fileNotices.delete(id);
  }

  function showFileNotice(file, text, kind) {
    if (!text) return;
    const name = fileName(file);
    const node = el('div', {class: `rec-notice-item n-${kind}`, 'data-file': file.id},
      el('strong', {}, `${name}: `), el('span', {}, text),
      kind === 'success' ? null : el('button', {class: 'btn-small', type: 'button',
                                                'aria-label': `Dismiss the message about ${name}`,
                                                onclick: () => clearFileNotice(file.id)}, 'Dismiss'));
    const notice = {node, kind, timer: null};
    if (kind === 'success') {
      notice.timer = setTimeout(() => {
        if (fileNotices.get(file.id) === notice) clearFileNotice(file.id);
      }, NOTICE_MS);
    }
    fileNotices.set(file.id, notice);
    document.getElementById('recNotice').append(node);
  }

  function beginFileAction(file) {
    const action = Symbol();
    fileActions.set(file.id, action);
    clearFileNotice(file.id);
    return (text, kind) => {
      if (fileActions.get(file.id) === action) {
        fileActions.delete(file.id);
        showFileNotice(file, text, kind);
      }
      // Even an older request may change durable Library or deletion state.
      load();
    };
  }

  // An unfinished-deletion notice stays only while History still shows that deletion unfinished.
  function retireFinishedDeletions() {
    const current = new Map();
    for (const item of [...(data.active || []), ...(data.history || [])]) {
      for (const file of item.files || []) current.set(String(file.id), file);
    }
    for (const [id, notice] of fileNotices) {
      if (notice.kind !== 'pending') continue;
      const file = current.get(String(id));
      // Kept while History does not yet show this deletion, or shows it unfinished; kept until dismissed for a
      // file not on this page of History.
      if (!file || !file.deleted) continue;
      if (file.deletion_retry || ['pending', 'unlinking'].includes(file.deleted.file)) continue;
      clearFileNotice(id);
    }
  }

  function problem(text) {
    const node = document.getElementById('recProblem');
    node.hidden = !text;
    node.textContent = text || '';
  }

  async function cancelOccurrence(key, active) {
    if (!window.confirm(active ? CONFIRM : 'Skip this scheduled recording? Later airings are not affected.')) return;
    try { await send(root.dataset.cancelUrl, 'POST', {key}); problem(''); } catch (e) { problem(e.message); }
    load();
  }

  function occurrenceRow(item, {upcoming = false} = {}) {
    const state = upcoming ? item.state === 'excluded' ? 'excluded' : (item.state === 'cancelled' ? 'cancelled' : 'upcoming') : item.display;
    const badges = [pill(state)];
    if (item.recovered) badges.push(pill('recovered', 'Recovered'));
    if (item.combined && state !== 'combined') badges.push(pill('combined', 'Combined'));
    if (item.manual) badges.push(el('span', {class: 'tag'}, 'Manual recording covered part'));
    const rule = item.rule;
    const details = [];
    if (upcoming) {
      details.push(`${when(item.start)} – ${hhmm(item.end)}`, modeText(item.mode));
      if (rule) details.push(ruleBadge(rule), rule.description);
      if (item.rule_ids.length > 1) details.push(`${item.rule_ids.length} rules select this airing (recorded once)`);
      if (item.excluded_by.length) details.push(`Excluded by rule #${item.excluded_by.join(', #')}`);
      if (item.notes.includes('provenance_unavailable')) details.push('Built before program tracking: recorded by the schedule clock');
      if (item.library !== 'inherit') details.push(item.library === 'on' ? 'Adds to Library' : 'Not added to Library');
    } else {
      details.push(`Scheduled ${when(item.nominal_start)} – ${hhmm(item.nominal_end)}`, modeText(item.mode));
      if (item.actual_start) details.push(`On air ${time(item.actual_start)}${item.actual_end ? ` – ${time(item.actual_end)}` : ''}`);
      if (item.captured) {
        details.push(`Captured ${minutes(item.captured.covered_seconds)} of ${minutes(item.captured.wanted_seconds)}`);
        if (item.captured.gaps?.length) details.push(`${item.captured.gaps.length} gap${item.captured.gaps.length > 1 ? 's' : ''}`);
      }
      if (item.reason) details.push(REASONS[item.reason] || item.reason.replaceAll('_', ' '));
      if (item.limit_reached) details.push('Stopped at the maximum duration');
      if (item.cancelled_by) details.push(`by ${item.cancelled_by}`);
      if (item.notes.includes('capture_timing_unverified')) details.push('Capture timing unverified');
      if (item.notes.includes('end_not_observed')) details.push('Program end not observed: recorded to 30 min past the scheduled end');
    }
    const actions = [];
    if (upcoming && item.state === 'scheduled' && item.rule) {
      actions.push(el('button', {class: 'btn-small', type: 'button', onclick: () => cancelOccurrence(item.key, false)}, 'Skip this one'));
    }
    if (!upcoming && ['active', 'waiting'].includes(item.display)) {
      actions.push(el('button', {class: 'btn-small danger', type: 'button', onclick: () => cancelOccurrence(item.key, item.display === 'active')}, 'Cancel'));
    }
    const files = (item.files || []).map(file => fileRow(file, item));
    return el('article', {class: `rec-row${state === 'excluded' ? ' excluded' : ''}`},
      el('div', {}, el('h3', {}, item.label, ...badges)), el('div', {class: 'actions'}, ...actions),
      el('div', {class: 'detail'}, ...details.map(d => d instanceof Node ? d : el('span', {}, d))),
      files.length ? el('ul', {class: 'rec-files', 'aria-label': `Recorded files for ${item.label}`}, ...files) : null);
  }

  // Release D (D5): one entry per published file (continuation and recovered legs are separate files).
  // Buttons are offered from the server's own action flags; the server re-checks every request.
  // The file's presentation (aircheck.manual.acknowledge): the same answer the History views select by.
  const PRESENTATION = {
    available: null, unverified: 'File needs verification', missing: 'File missing',
    replaced: 'File replaced by another file',
    deleted: 'File deleted', deleting: 'Deletion not finished', unknown: 'File location unknown',
    unconfirmed: 'Deletion not confirmed', unconfirmed_storage: 'Recording storage not confirmed',
  };
  const KEPT = {
    retained_recent: 'the file changed within the last minute', retained_busy: 'another operation held the file',
    retained_live_owner: 'another Library entry uses the file', retained_replaced: 'a different file now has its name',
    retained_shared: 'the file has another name (shared)', retained_unverified: 'the file could not be verified',
    retained_invalid_path: 'the file is not at a canonical Library path', failed: 'removing the file failed',
  };
  const LIBRARY = {
    registered: 'In Library', pending: 'Adding to Library…', review: 'Recovered: needs review before the Library',
    failed: 'Library registration failed', disabled: 'Not in Library', skipped: 'Not in Library',
    removed: 'Library entry removed', deleted_with_file: 'Library entry deleted', stale: 'Library entry points elsewhere',
  };

  async function addToLibrary(file) {
    let reviewed = false;
    if (file.actions.review_required) {
      reviewed = window.confirm(`${file.name} was recovered after an interruption and may be incomplete.\n\n` +
                                'Add it to the Library anyway? Confirm only after listening to it.');
      if (!reviewed) return;
    }
    const finish = beginFileAction(file);
    try {
      await send(`${root.dataset.filesUrl}${file.id}/library/`, 'POST', {name: file.name, reviewed});
      finish('Being added to the Library.', 'success');
    } catch (e) { finish(e.message, 'error'); }
  }

  async function deleteFile(file, {resume = false} = {}) {
    const part = file.continuation ? ` (part ${file.ordinal + 1} of its recording)` : '';
    const lines = resume
      ? [`Finish deleting the file "${file.name}"?`, '',
         'Only the original recording is removed: a file that is no longer exactly that recording is kept.']
      : [`Delete the file "${file.name}"${part}?`, ''];
    if (!resume) {
      // Corrections D5 (minor): name exactly which physical file goes and every program it holds. D4.1: a
      // program whose placement in this file cannot be confirmed is named as such, never as certainly held.
      const unknown = new Set(file.covers_unknown || []);
      const named = file.covers.map(label => (unknown.has(label) ? `${label} (not confirmed)` : label));
      if (file.handles_only) lines.push('It holds only handle audio from around a program, not the program itself.');
      else lines.push(named.length > 1
        ? `This one physical file holds ${named.length} programs: ${named.join(', ')}. All of them lose this file.`
        : `It holds: ${named.join(', ') || 'this program'}.`);
      if (file.continuation || file.ordinal === 0) lines.push('Other parts of the recording are separate files and are not deleted.');
      lines.push('', file.library === 'registered'
        ? 'Its Library entry is deleted too, using the Library\'s own checks (refused while the entry is in a rotation, playlist or log, loaded or queued for air, or recently played).'
        : 'It is not in the Library, so no Library entry changes.');
      lines.push('', 'The recording history stays: these airings remain recorded, not missed. This cannot be undone.');
    }
    if (!window.confirm(lines.join('\n'))) return;
    const finish = beginFileAction(file);
    try {
      const reply = await send(`${root.dataset.filesUrl}${file.id}/delete/`, 'POST',
                               {confirm: 'delete', name: file.name, library_track: resume ? null : file.library_track});
      if (reply.file === 'removed' && !reply.original_unlink_uncertain) finish(reply.message, 'success');
      else finish(reply.message || 'The file was kept.', reply.retry ? 'pending' : 'warning');
    } catch (e) {
      const reply = e.reply || {};
      finish(e.message, reply.pending || reply.retry ? 'pending' : 'error');
    }
  }

  function player(file, item) {
    const key = `${item.id}|${file.id}|${file.publication || ''}`;
    let node = players.get(key);
    if (!node || node.getAttribute('src') !== file.url) {
      node = el('audio', {controls: true, preload: 'none', src: file.url, 'aria-label': `Play ${file.name}`,
                          'data-leg': file.id, 'data-publication': file.publication || ''});
      players.set(key, node);
    }
    usedPlayers.set(key, node);
    return node;
  }

  function deletedText(file) {
    const deleted = file.deleted;
    const claimed = file.presentation === 'unconfirmed' && ['removed', 'absent'].includes(deleted.file);
    const parts = [`${claimed ? 'Deletion recorded by' : 'Deleted by'} ${deleted.by || 'an operator'}${deleted.at ? ` on ${when(deleted.at)}` : ''}`];
    if (deleted.file === 'retained' || deleted.file === 'failed') {
      if (deleted.track_deleted) parts.push('Library entry deleted');
      parts.push(`File kept: ${KEPT[deleted.cleanup] || 'its removal was refused'}`);
    } else if (deleted.file === 'absent') parts.push('the file was already gone');
    else if (['pending', 'unlinking'].includes(deleted.file)) parts.push('not finished');
    if (deleted.original_unlink_uncertain) parts.push('Original file removal could not be confirmed');
    return parts.join(' · ');
  }

  function fileRow(file, item) {
    const flags = [];
    if (file.continuation) flags.push(el('span', {class: 'tag'}, `Part ${file.ordinal + 1}`));
    if (file.recovered) flags.push(pill('recovered', 'Recovered'));
    if (file.covers.length > 1) flags.push(el('span', {class: 'tag', title: file.covers.join(', ')}, `Holds ${file.covers.length} programs`));
    // D4.1: this row's own relation to the file, from the shared per-file membership.
    const membership = file.membership || {};
    if (file.handles_only) {
      flags.push(el('span', {class: 'tag', title: 'This file holds handle audio only, not the program itself.'}, 'Handles only'));
    } else if (membership.status === 'unknown') {
      flags.push(el('span', {class: 'tag', title: 'This program\'s placement in this file cannot be confirmed from the recorded timing.'},
                    'Placement not confirmed'));
    } else if (membership.extent === 'partial') {
      flags.push(el('span', {class: 'tag', title: 'This file holds part of this program.'}, 'Part of program'));
    }
    const facts = [];
    if (file.state !== 'published') facts.push(`Not published (${file.state})`);
    if (file.duration_seconds) facts.push(minutes(file.duration_seconds));
    const presentation = PRESENTATION[file.presentation];
    if (file.state === 'published' && presentation) facts.push(el('span', {class: `file-state f-${file.presentation}`}, presentation));
    if (file.state === 'published') {
      facts.push(el('span', {class: `file-state l-${file.library}`}, LIBRARY[file.library] || `Library: ${file.library}`));
    }
    if (file.deleted) facts.push(el('span', {class: 'file-deleted'}, deletedText(file)));
    if (file.problem) {
      facts.push(el('span', {class: file.acknowledged ? 'file-acknowledged' : 'file-problem'}, file.problem));
    }
    if (file.acknowledged) {
      facts.push(el('span', {class: 'file-acknowledged'},
                    `Issue acknowledged by ${file.acknowledged.by} on ${when(file.acknowledged.at)}`));
    }
    const actions = [];
    if (file.url) {
      actions.push(player(file, item));
      actions.push(el('a', {class: 'btn-small', href: `${file.url}?download=1`}, 'Download'));
    }
    if (file.verify_url) {
      actions.push(el('button', {class: 'btn-small', type: 'button', onclick: async () => {
        const finish = beginFileAction(file);
        try {
          await send(`${file.verify_url}?verify=1`, 'GET');
          finish('File verified.', 'success');
        } catch (e) { finish(e.message, 'error'); }
      }}, 'Verify file'));
    }
    if (file.track_url) actions.push(el('a', {class: 'btn-small', href: file.track_url}, 'Open in Library'));
    if (file.actions.add_to_library) {
      actions.push(el('button', {class: 'btn-small', type: 'button', onclick: () => addToLibrary(file)},
                      file.actions.review_required ? 'Review and add to Library' : 'Add to Library'));
    }
    if (file.actions.delete) {
      actions.push(el('button', {class: 'btn-small danger', type: 'button', 'aria-label': `Delete ${file.name}`,
                                 onclick: () => deleteFile(file)}, 'Delete'));
    }
    if (file.deletion_retry) {
      actions.push(el('button', {class: 'btn-small danger', type: 'button', 'aria-label': `Finish deleting ${file.name}`,
                                 onclick: () => deleteFile(file, {resume: true})}, 'Finish deletion'));
    }
    return el('li', {class: 'rec-file', 'data-file': file.id},
      el('div', {class: 'file-name'}, el('span', {}, file.name || `File ${file.ordinal + 1}`), ...flags),
      el('div', {class: 'detail'}, ...facts.map(f => f instanceof Node ? f : el('span', {}, f))),
      actions.length ? el('div', {class: 'actions'}, ...actions) : null);
  }

  function ruleRow(rule) {
    const actions = [];
    if (canEdit) {
      actions.push(el('button', {class: 'btn-small', type: 'button', onclick: async () => {
        try { await send(`${root.dataset.rulesUrl}${rule.id}/`, 'POST', {enabled: !rule.enabled}); } catch (e) { problem(e.message); }
        load();
      }}, rule.enabled ? 'Pause' : 'Resume'));
      if (rule.action === 'record' && ['rotation', 'playlist', 'weekly', 'clock'].includes(rule.kind) && !(rule.kind === 'clock' && rule.date)) {
        actions.push(el('button', {class: 'btn-small', type: 'button', onclick: async () => {
          const day = window.prompt('Do not record on which date? (YYYY-MM-DD)');
          if (!day) return;
          try { await send(root.dataset.rulesUrl, 'POST', {kind: 'date', action: 'skip', date: day, parent: rule.id}); problem(''); }
          catch (e) { problem(e.message); }
          load();
        }}, 'Add exception'));
      }
      actions.push(el('button', {class: 'btn-small danger', type: 'button', onclick: async () => {
        if (!window.confirm(`Delete this rule?\n${rule.description}`)) return;
        try { await send(`${root.dataset.rulesUrl}${rule.id}/`, 'DELETE'); } catch (e) { problem(e.message); }
        load();
      }}, 'Delete'));
    }
    const details = [ruleBadge(rule)];
    if (rule.action === 'record') {
      details.push(modeText(rule.mode));
      details.push(rule.library === 'inherit' ? 'Library: station setting' : rule.library === 'on' ? 'Adds to Library' : 'Not added to Library');
    }
    if (rule.created_by) details.push(`Created by ${rule.created_by}`);
    return el('article', {class: 'rec-row'}, el('div', {}, el('h3', {}, rule.description, rule.enabled ? null : pill('cancelled', 'Paused'))),
      el('div', {class: 'actions'}, ...actions), el('div', {class: 'detail'}, ...details.map(d => d instanceof Node ? d : el('span', {}, d))));
  }

  // A row is rebuilt only when its data changed; otherwise the very same node is reused.
  function cached(key, value, build) {
    const json = JSON.stringify(value);
    const hit = rowCache.get(key);
    const node = hit && hit.json === json ? hit.node : build();
    if (hit && hit.json === json) {
      for (const audio of node.querySelectorAll('audio[data-leg]')) {
        for (const [playerKey, playerNode] of players) if (playerNode === audio) usedPlayers.set(playerKey, audio);
      }
    }
    usedRows.set(key, {json, node});
    return node;
  }

  // Touch only positions whose node changed: an unchanged node is never removed and re-inserted.
  function fill(id, rows, empty) {
    const list = document.getElementById(`list-${id}`);
    const wanted = rows.length ? rows : [list.querySelector(':scope > .rec-empty') || el('p', {class: 'rec-empty'}, empty)];
    if (!rows.length) wanted[0].textContent = empty;
    wanted.forEach((node, index) => {
      if (list.children[index] !== node) list.insertBefore(node, list.children[index] || null);
    });
    while (list.children.length > wanted.length) list.lastElementChild.remove();
    document.getElementById(`count-${id}`).textContent = rows.length ? `(${rows.length})` : '';
  }

  function render() {
    const focused = document.activeElement;
    usedRows = new Map();
    usedPlayers = new Map();
    const config = data.configuration || {};
    document.getElementById('recStatus').textContent = config.enabled
      ? `Aircheck enabled · recordings keep ${config.pre_roll} s before and ${config.post_roll} s after the program · limit ${config.max_duration_minutes} min`
      : 'Aircheck is disabled: scheduled recordings will be missed';
    fill('now', data.active.map(o => cached(`now:${o.id}`, o, () => occurrenceRow(o))),
         'Nothing scheduled is being recorded now.');
    fill('upcoming', data.upcoming.map(o => cached(`upcoming:${o.key}`, o, () => occurrenceRow(o, {upcoming: true}))),
         'No scheduled recordings in the next 7 days.');
    fill('history', data.history.map(o => cached(`history:${o.id}`, o, () => occurrenceRow(o))),
         data.history_view && data.history_view.filter !== 'all'
           ? 'No scheduled recordings match this view.' : 'No scheduled recordings yet.');
    document.getElementById('historyNote').textContent = historyNote(data.history_view);
    fill('rules', data.rules.map(r => cached(`rule:${r.id}`, r, () => ruleRow(r))),
         'No recording rules. Use the cassette on the Schedule, or add one here.');
    rowCache.clear();
    for (const [key, value] of usedRows) rowCache.set(key, value);
    // Revoke previews whose publication was removed, replaced or deleted: stop them and release the stream.
    for (const [key, node] of players) {
      if (usedPlayers.has(key)) continue;
      players.delete(key);
      node.pause();
      node.removeAttribute('src');
      node.load();
      node.remove();
    }
    if (focused && focused !== document.body && focused.isConnected && document.activeElement !== focused) {
      focused.focus({preventScroll: true});
    }
    problem(data.upcoming_problem);
    retireFinishedDeletions();
  }

  const historyView = document.getElementById('historyView');
  try {
    const saved = sessionStorage.getItem('recording.historyView');
    if ([...historyView.options].some(o => o.value === saved)) historyView.value = saved;
  } catch (_) { /* optional */ }
  historyView.addEventListener('change', () => {
    try { sessionStorage.setItem('recording.historyView', historyView.value); } catch (_) { /* optional */ }
    load();
  });

  // Says how far back the rows reach, so a short list is never read as the whole archive.
  function historyNote(view) {
    if (!view) return '';
    if (view.filter === 'all') {
      return view.older ? `The ${view.shown} most recent scheduled recordings; older ones are not shown.` : '';
    }
    const reach = view.older
      ? `the ${view.searched} most recent scheduled recordings; older ones are not searched`
      : `all ${view.searched} scheduled recordings`;
    return view.shown >= view.limit ? `The first ${view.shown} matches in ${reach}.` : `${view.shown} matching in ${reach}.`;
  }

  async function load() {
    const request = ++overviewRequest;
    try {
      const query = historyView.value === 'all' ? '' : `?history=${encodeURIComponent(historyView.value)}`;
      const response = await fetch(`${root.dataset.overviewUrl}${query}`, {cache: 'no-store'});
      if (request !== overviewRequest) return;
      if ([401, 403].includes(response.status) || response.redirected) {
        data = {active: [], upcoming: [], history: [], rules: []};
        render();
        document.getElementById('recStatus').textContent = 'Recordings are unavailable for this account';
        return;
      }
      if (!response.ok) throw new Error(`Recordings are unavailable (${response.status})`);
      const updated = await response.json();
      if (request !== overviewRequest) return;
      data = updated;
      render();
    } catch (e) {
      if (request === overviewRequest) problem(e.message);
    }
  }

  for (const tab of root.querySelectorAll('[role="tab"]')) {
    tab.addEventListener('click', () => {
      for (const other of root.querySelectorAll('[role="tab"]')) {
        const selected = other === tab;
        other.setAttribute('aria-selected', String(selected));
        document.getElementById(other.getAttribute('aria-controls')).hidden = !selected;
      }
      try { sessionStorage.setItem('recording.tab', tab.id); } catch (_) { /* optional */ }
    });
  }
  try {
    const saved = sessionStorage.getItem('recording.tab');
    if (saved && document.getElementById(saved)) document.getElementById(saved).click();
  } catch (_) { /* optional */ }

  const form = document.getElementById('ruleForm');
  if (form) {
    const sync = () => {
      const kind = form.kind.value;
      for (const node of form.querySelectorAll('[data-for]')) {
        const target = node.dataset.for;
        node.hidden = !(target === kind || (target === 'program' && kind !== 'clock'));
      }
    };
    form.kind.addEventListener('change', sync);
    sync();
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const kind = form.kind.value;
      const body = {kind, action: 'record', library: form.library.value, label: form.label.value,
                    mode: kind === 'clock' ? 'clock' : form.mode.value};
      if (kind === 'rotation') body.rotation = Number(form.rotation.value);
      if (kind === 'playlist') body.playlist = Number(form.playlist.value);
      if (kind === 'clock') {
        Object.assign(body, {clock_start: form.clock_start.value, clock_end: form.clock_end.value,
                             date: form.date.value || null,
                             weekdays: [...form.querySelectorAll('input[name="weekdays"]:checked')].map(i => Number(i.value))});
      }
      const status = document.getElementById('ruleFormStatus');
      try {
        await send(root.dataset.rulesUrl, 'POST', body);
        status.textContent = 'Rule added.';
        form.reset();
        sync();
      } catch (e) {
        status.textContent = e.message;
      }
      load();
    });
  }

  load();
  setInterval(() => { if (!document.hidden) load(); }, 10000);
})();
