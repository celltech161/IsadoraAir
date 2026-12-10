(() => {
  // r0157 (1.29): the Aircheck control runs on its own guarded timer. It is no
  // longer called from the Console's engine poll, so nothing here -- a thrown
  // render, a rejected request, a missing element, or an incompatible cached
  // copy of this script -- can stop deck/queue rendering or the connection
  // staleness fence.
  const button = document.getElementById('manualAircheckBtn');
  if (!button || window.__manualAircheckStarted) return;
  window.__manualAircheckStarted = true;
  // Optional display elements: a page without one still gets a working control.
  const caption = document.getElementById('manualAircheckState');
  const background = document.getElementById('manualAircheckBackground');
  const time = document.getElementById('manualAircheckTime');
  const DISPLAY_MS = 1000;
  const DIAGNOSTIC_MS = 30000;
  let diagnosticAt = -Infinity;
  let suppressed = 0;
  // Set while the last render failed: the control refuses commands until a
  // render succeeds again (it never acts on a state it could not display).
  let faulted = false;

  function report(where, error) {
    const now = performance.now();
    if (now - diagnosticAt < DIAGNOSTIC_MS) {
      suppressed += 1;
      return;
    }
    console.error(`Aircheck control: ${where} failed${suppressed ? ` (${suppressed} similar suppressed)` : ''}`, error);
    diagnosticAt = now;
    suppressed = 0;
  }

  // Required wiring: without the status/command endpoints and the operator the
  // control cannot act safely, so it stays disabled and never polls or sends.
  const {statusUrl, commandUrl, operator} = button.dataset;
  if (!statusUrl || !commandUrl || !operator) {
    button.disabled = true;
    button.setAttribute('aria-disabled', 'true');
    report('initialization', new Error('missing status, command or operator data'));
    return;
  }
  const storageKey = `manual-aircheck.command.${operator}`;
  const POLL_MS = 2500;
  const STALE_MS = 6500;
  // 2.1-B Release D (D2): exact hover text; the accessible name adds the state.
  const TOOLTIP = 'Toggle Aircheck recording.';
  // Ready, saved, cancelled and started notices clear after about four seconds.
  // A notice's clock starts when its text (or the recording it is about) first
  // appears, so repeated identical polls never restart it; a different notice
  // is shown in full. Elapsed time, finalizing, waiting and errors persist.
  const TRANSIENT_MS = 4000;
  const notices = new Map();
  let pending = readPending();
  let sending = false;
  let snapshot = null;
  let accessRefused = false;
  let snapshotAt = 0;
  let nextPoll = 0;
  let flight = null;
  let expected = null;
  let rejection = '';
  // D2.1: each refusal or cancellation is its own notice event, so an identical one later is shown in full.
  let rejectionEvent = 0;

  function reject(text) {
    rejection = text;
    if (text) rejectionEvent += 1;
  }

  // Corrections D7: the server's per-viewer eligibility for the recording that is open now. A Stop this
  // account may not make keeps the red cassette and elapsed time, but cannot be activated; the reason is
  // given in the caption (and the button's accessible name), never only by color.
  function stopRefusal(phase) {
    const control = snapshot?.available && !snapshot.authority_uncertain ? snapshot.control : null;
    if (pending || !control || !['recording', 'starting', 'waiting'].includes(phase)) return '';
    if (!control.root || control.root !== snapshot.intent?.id || control.can_stop !== false) return '';
    return control.reason || 'You are not authorized to stop this recording.';
  }

  function setData(name, value) {
    if (button.dataset[name] !== value) button.dataset[name] = value;
  }

  function readPending() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(storageKey));
      return saved && ['start', 'stop'].includes(saved.action) && typeof saved.command_id === 'string' ? saved : null;
    } catch (_) {
      return null;
    }
  }

  function savePending(value) {
    pending = value;
    try {
      if (value) sessionStorage.setItem(storageKey, JSON.stringify(value));
      else sessionStorage.removeItem(storageKey);
    } catch (_) { /* The same-page request can still be reconciled. */ }
  }

  function uuid() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
    return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
  }

  function clock(seconds) {
    if (!Number.isFinite(seconds)) return '--:--:--';
    const whole = Math.min(359999, Math.max(0, Math.floor(seconds)));
    const units = [Math.floor(whole / 3600), Math.floor(whole / 60) % 60, whole % 60];
    return units.map(value => String(value).padStart(2, '0')).join(':') + (seconds > 359999 ? '+' : '');
  }

  function setText(node, value) {
    if (node && node.textContent !== value) node.textContent = value;
  }

  function notice(node, text, transient, key = text) {
    if (!node) return;
    const now = performance.now();
    let entry = notices.get(node);
    if (!entry || entry.key !== key) {
      entry = {key, since: now};
      notices.set(node, entry);
    }
    const expired = transient && Boolean(text) && now - entry.since >= TRANSIENT_MS;
    setText(node, expired ? '' : text);
    node.dataset.transient = String(transient && !expired && Boolean(text));
  }

  function currentPhase(now) {
    if (accessRefused) return ['unavailable', 'Not available for this account', 'Aircheck access unavailable', 'OFF', true];
    if (pending) {
      const operation = pending.action === 'stop' ? 'Stop' : 'Start';
      return sending
        ? ['pending', `${operation} requested`, `${operation} request pending`, '…', true]
        : ['uncertain', `${operation} unconfirmed · Select to retry`, `Retry Aircheck ${operation}`, '?', false];
    }
    if (snapshot?.enabled === false) return ['disabled', 'Disabled', 'Aircheck disabled', 'OFF', true];
    if (!snapshot?.available || snapshot.authority_uncertain || now - snapshotAt > STALE_MS) {
      const message = expected?.action === 'stop' ? 'Stop confirmed · Recorder status unavailable' :
        expected?.action === 'start' ? 'Start accepted · Encoder status unavailable' : 'Status unavailable';
      return ['unavailable', message, 'Aircheck status unavailable', 'OFF', true];
    }
    if (expected?.action === 'start') return ['starting', 'Starting', 'Stop Aircheck', '…', false];
    if (expected?.action === 'stop') return ['draining', 'Stop confirmed · Checking recorder', 'Aircheck stopping', '…', true];
    switch (snapshot.state) {
      case 'recording':
        return ['recording', snapshot.timeline?.has_gap ? 'Recording continuation · Elapsed includes gap' : 'Recording',
                'Stop Aircheck recording', 'REC', false];
      case 'starting':
        return ['starting', 'Starting', 'Stop Aircheck', '…', !snapshot.intent];
      case 'awaiting_continuation':
        return ['waiting', 'Waiting to continue · Audio interrupted', 'Stop Aircheck continuation', 'II', false];
      case 'post_roll':
        return ['post_roll', 'Post-roll · Retaining additional audio', 'Aircheck retaining post-roll', '…', true];
      case 'draining':
        return ['draining', 'Draining encoder', 'Aircheck encoder finishing', '…', true];
    }
    if (snapshot.ready) return ['ready', 'Ready', 'Start Aircheck recording', 'ON', false];
    return ['unavailable', 'Recorder unavailable', 'Aircheck unavailable', 'OFF', true];
  }

  function render() {
    const now = performance.now();
    const [phase, message, name, , locked] = currentPhase(now);
    const refusal = stopRefusal(phase);
    button.disabled = locked;
    // Focusable while unavailable, so keyboard and screen-reader users reach the explanation.
    if (refusal) button.setAttribute('aria-disabled', 'true');
    else button.removeAttribute('aria-disabled');
    button.dataset.state = phase;
    const recordingUnconfirmedStop = pending?.action === 'stop' && snapshot?.state === 'recording' &&
      snapshot.available && !snapshot.authority_uncertain && now - snapshotAt <= STALE_MS;
    button.dataset.recording = String(phase === 'recording' || Boolean(recordingUnconfirmedStop));
    // Red (recording) wins over yellow (finalizing); gray is ready or inactive.
    const finalizing = ['post_roll', 'draining'].includes(phase) ||
      Boolean(snapshot?.available && !snapshot.authority_uncertain && snapshot.pending_finalization);
    button.dataset.aircheck = button.dataset.recording === 'true' ? 'recording' : finalizing ? 'finalizing' : 'idle';
    // The spindles turn only while audio is captured (recording or post-roll), whoever may stop it; they stop
    // when capture ends even if finalization continues. The attribute changes only when capture does, so a
    // poll never restarts the animation.
    const fresh = snapshot?.available && !snapshot.authority_uncertain && now - snapshotAt <= STALE_MS;
    setData('capturing', String(Boolean(fresh && ['recording', 'post_roll'].includes(snapshot.state))));
    const spoken = `${TOOLTIP} ${refusal ? 'Aircheck recording in progress · Stop unavailable' : name}${
      button.dataset.aircheck === 'finalizing' && !/finish|drain|post-roll/i.test(name) ? ' · Finalizing a recording' : ''}`;
    if (button.getAttribute('aria-label') !== spoken) button.setAttribute('aria-label', spoken);
    if (button.title !== TOOLTIP) button.title = TOOLTIP;
    // Interpolate only an authoritative running timeline. Unconfirmed Stop
    // leaves that timeline intact. A confirmed Stop freezes it immediately.
    const timeline = snapshot?.timeline;
    const live = timeline?.running && expected?.action !== 'stop' && snapshot?.available &&
                 !snapshot.authority_uncertain && now - snapshotAt <= STALE_MS;
    setText(time, clock(timeline ? timeline.elapsed_seconds + (live ? (now - snapshotAt) / 1000 : 0) : NaN));
    const scheduled = (snapshot?.available && Array.isArray(snapshot.scheduled)) ? snapshot.scheduled : [];
    const scheduledText = scheduled.length ? ` · Scheduled: ${scheduled.map(item => item.label).join(' + ')}` : '';
    // D2.1: a Start notice belongs to the recording it started, not only to its text.
    const startKey = phase === 'starting' ? expected?.root || snapshot?.intent?.id || '' : '';
    notice(caption, `Aircheck · ${message}${phase === 'recording' ? scheduledText : ''}${refusal ? ` · ${refusal}` : ''}`,
           ['ready', 'starting'].includes(phase) && !pending, `${phase}|${message}|${startKey}`);
    button.dataset.scheduled = String(phase === 'recording' && scheduled.some(item => item.role !== 'manual'));
    if (caption) caption.dataset.warning = String(['uncertain', 'unavailable', 'waiting'].includes(phase));
    const newest = snapshot?.latest;
    const latest = snapshot?.available && !snapshot.authority_uncertain
      ? (newest && newest.state !== 'writing' ? newest : snapshot.last_published) : null;
    if (background) background.dataset.recordingId = latest?.recording_id || '';
    const older = snapshot?.intent && latest?.recording_id !== snapshot.intent.id;
    const localFailure = !['recording', 'starting', 'waiting'].includes(phase) &&
                         ['failed', 'interrupted'].includes(snapshot?.state);
    let detail = rejection;
    if (!detail && latest) {
      if (['quarantined', 'missing'].includes(latest.state)) detail = 'Earlier recording needs review';
      else if (latest.state === 'published') detail = latest.recovered ? 'Recovered file saved · Incomplete source' :
        older ? 'Earlier recording saved' : 'Recording saved';
      else if (latest.state === 'recovery') detail = 'Interrupted source · Recovering';
    }
    if (!detail && localFailure) detail = 'Interrupted recording · Awaiting preservation status';
    if (!rejection && snapshot?.available && !snapshot.authority_uncertain && snapshot.pending_finalization &&
        !['recovery', 'missing', 'quarantined'].includes(latest?.state)) {
      detail = detail ? `${detail} · Background finalization pending` : 'Finalizing a recording in the background';
    }
    const transientDetail = !rejection
      ? ['Recording saved', 'Earlier recording saved'].includes(detail)
      : ['Scheduled recording continues', 'Recording continues'].includes(rejection);
    // D2.1: a publication notice belongs to its physical file (leg), so a second file of the same recording
    // gets its own full display; a refusal or cancellation notice belongs to its own event.
    notice(background, detail, transientDetail, rejection ? `${detail}|event:${rejectionEvent}` : `${detail}|${latest?.id || ''}`);
  }

  // Every render goes through here: a failure leaves the control disabled
  // (with an explanation when the caption exists) and is retried next tick.
  function safeRender() {
    try {
      render();
      if (faulted) {
        faulted = false;
        button.removeAttribute('data-fault');
      }
    } catch (error) {
      faulted = true;
      button.disabled = true;
      button.dataset.fault = 'render';
      try { setText(caption, 'Aircheck · Display error · Reload the page'); } catch (_) { /* nothing more to do */ }
      report('render', error);
    }
  }

  function acceptReceipt(receipt) {
    if (!pending || receipt?.command_id !== pending.command_id || receipt.uncertain ||
        typeof receipt.accepted !== 'boolean') return false;
    if (receipt.accepted) {
      expected = {action: pending.action, root: receipt.recording_id};
      reject('');
      if (expected.action === 'stop' && snapshot?.timeline?.root_id === expected.root) {
        const elapsed = snapshot.timeline.elapsed_seconds;
        const advance = snapshot.timeline.running ? Math.max(0, performance.now() - snapshotAt) / 1000 : 0;
        snapshot.timeline = {...snapshot.timeline, elapsed_seconds: elapsed + advance, running: false};
      }
    } else {
      reject(receipt.message || (receipt.reason === 'disabled' ? 'Recorder is disabled' :
        `${pending.action === 'stop' ? 'Stop' : 'Start'} rejected · Check recorder status`));
    }
    savePending(null);
    return true;
  }

  function reconcileExpected(data) {
    if (!expected || !data.available || data.authority_uncertain) return;
    if ((data.intent?.id && data.intent.id !== expected.root) ||
        (expected.action === 'start' && (data.intent?.id === expected.root || data.timeline?.root_id === expected.root)) ||
        (expected.action === 'stop' && data.intent?.id !== expected.root)) expected = null;
  }

  async function poll(now) {
    if (flight || now < nextPoll || sending) return;
    nextPoll = now + POLL_MS;
    const active = new AbortController();
    flight = active;
    const timeout = setTimeout(() => active.abort(), 2200);
    try {
      const url = new URL(button.dataset.statusUrl, location.href);
      if (pending) url.searchParams.set('receipt', pending.command_id);
      const response = await fetch(url, {cache: 'no-store', signal: active.signal});
      if (flight !== active || active.signal.aborted) return;
      if ([401, 403].includes(response.status) || response.redirected) {
        snapshot = null;
        accessRefused = true;
        snapshotAt = 0;
        return;
      }
      if (!response.ok) throw new Error('status unavailable');
      const data = await response.json();
      if (flight !== active || active.signal.aborted) return;
      accessRefused = false;
      acceptReceipt(data.receipt);
      reconcileExpected(data);
      // A delayed snapshot containing the old running root cannot undo Stop.
      if (!(expected?.action === 'stop' && data.intent?.id === expected.root)) {
        snapshot = data;
        snapshotAt = performance.now();
      }
    } catch (_) {
      if (flight === active && snapshot && performance.now() - snapshotAt > STALE_MS) snapshot = null;
    } finally {
      clearTimeout(timeout);
      if (flight === active) flight = null;
      safeRender();
    }
  }

  button.addEventListener('click', async () => {
    if (faulted || sending || button.disabled || button.getAttribute('aria-disabled') === 'true') return;
    const retry = Boolean(pending);
    if (!pending) {
      const target = expected?.action === 'start' ? expected.root : snapshot?.intent?.id;
      savePending({action: target ? 'stop' : 'start', command_id: uuid(), ...(target && {recording_id: target})});
    }
    if (flight) {
      flight.abort();
      flight = null;
    }
    sending = true;
    reject('');
    safeRender();
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 4000);
    try {
      const csrf = document.cookie.split('; ').find(cookie => cookie.startsWith('csrftoken='))?.slice(10) || '';
      const response = await fetch(button.dataset.commandUrl, {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': decodeURIComponent(csrf)},
        body: JSON.stringify(pending), signal: controller.signal,
      });
      if (response.ok) acceptReceipt(await response.json());
      else if (response.status === 409 && pending?.action === 'stop' && !pending.cancel_scheduled) {
        // Release B: stopping a scheduled recording cancels that occurrence only.
        const reply = await response.json().catch(() => ({}));
        if (window.confirm(reply.confirm || 'A scheduled recording is in progress! Cancel anyway?')) {
          savePending({...pending, cancel_scheduled: true});
          const confirmed = new AbortController();
          const confirmTimer = setTimeout(() => confirmed.abort(), 4000);
          try {
            const again = await fetch(button.dataset.commandUrl, {
              method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': decodeURIComponent(csrf)},
              body: JSON.stringify(pending), signal: confirmed.signal,
            });
            if (again.ok) acceptReceipt(await again.json());
            else if ([400, 401, 403, 409, 503].includes(again.status)) {
              // Refused before any command was sent (D7: authority, ownership or an update in progress).
              const refused = await again.json().catch(() => ({}));
              reject(refused.message || 'Stop refused');
              savePending(null);
            }
          } finally {
            clearTimeout(confirmTimer);
          }
        } else {
          // D7: declining an override of a manual recording leaves that recording, not a scheduled one, running.
          reject(reply.reason === 'override_confirm' ? 'Recording continues' : 'Scheduled recording continues');
          savePending(null);
        }
      }
      else if ([400, 401, 403, 503].includes(response.status)) {
        // A refusal on a retry does not settle a previously uncertain write. D7: 403 explains an ownership
        // refusal; 503 means nothing was sent (ownership unconfirmable, or the recorder is mid-update).
        const refused = await response.json().catch(() => ({}));
        const text = refused.message || (response.status === 503 ? refused.reason || 'Recording status unavailable'
          : 'Command access refused');
        reject(retry ? `${text} · Receipt remains unconfirmed` : text);
        if (!retry) savePending(null);
      }
    } catch (_) { /* The same UUID remains pending for receipt reconciliation. */ }
    finally {
      clearTimeout(timer);
      sending = false;
      nextPoll = 0;
      tick();
    }
  });

  // About once a second: refresh the display (elapsed time, notices) and start a
  // status request when one is due (every 2.5 s, single flight). Synchronous
  // exceptions and rejected promises are contained here.
  function tick() {
    safeRender();
    try {
      poll(performance.now()).catch(error => report('status request', error));
    } catch (error) {
      report('status request', error);
    }
  }

  setInterval(tick, DISPLAY_MS);
  tick();
})();
