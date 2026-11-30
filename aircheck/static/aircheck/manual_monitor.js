(() => {
  const card = document.getElementById('manualAircheckMonitor');
  if (!card) return;
  const details = document.getElementById('manualMonitorDetails');
  const toggle = document.getElementById('manualMonitorToggle');
  const pill = document.getElementById('manualMonitorState');
  const names = {
    'he-aacv2-64': 'HE-AACv2 64 kbps', 'aac-lc-256': 'AAC-LC 256 kbps',
    'mp3-320': 'LAME MP3 320 kbps', 'flac': 'FLAC',
  };
  const status = {
    ready: 'Ready', starting: 'Starting', recording: 'Recording', post_roll: 'Post-roll',
    draining: 'Draining', staged: 'Source staged', interrupted: 'Interrupted', failed: 'Recording failed',
    awaiting_continuation: 'Waiting to continue', unavailable: 'Unavailable',
  };
  const library = {
    disabled: 'Off', pending: 'Registration pending', failed: 'Registration failed',
    registered: 'Registered', review: 'Recovered file requires review',
  };
  let polling = false;
  toggle.addEventListener('click', () => {
    const expanded = details.hidden;
    details.hidden = !expanded;
    toggle.setAttribute('aria-expanded', String(expanded));
  });

  function field(name, value) {
    const node = document.getElementById(`manualMonitor${name}`);
    const text = value ?? '—';
    if (node.textContent !== text) node.textContent = text;
  }

  function setPill(message, tone) {
    if (pill.textContent !== message) pill.textContent = message;
    const className = `mon-pill ${tone}`;
    if (pill.className !== className) pill.className = className;
  }

  function warning(data) {
    if (data.configuration_issue) return 'Check recorder configuration';
    if (data.storage_issue) return 'Check recording storage';
    if (data.encoder_issue) return 'Check recording encoder';
    if (data.cancellation_witness_issue) return 'Cancellation needs review';
    const libraryIssue = data.latest_issue?.startsWith('Library registration:');
    if (data.latest_issue && !libraryIssue) return 'Recording needs review';
    if (data.last_published?.library_state === 'failed') return 'File saved · Library registration failed';
    if (libraryIssue) return 'Check Library registration';
    if (data.authority_uncertain || ['failed', 'interrupted', 'awaiting_continuation'].includes(data.state)) return '';
    if (!data.capture_ready) return 'Check capture source';
    if (!data.reserve_ok) return 'Verify storage reserve';
    return '';
  }

  function show(data) {
    const configured = names[data.requested?.preset];
    const disabled = data.enabled === false;
    const available = !disabled && data.available;
    if (!available) {
      const message = disabled ? 'Disabled' : data.authority_uncertain ? 'Authority unconfirmed' : 'Service unavailable';
      setPill(message, disabled ? 'unknown' : 'warning');
      field('Summary', configured || '');
      field('Health', '');
      field('Notice', '');
      for (const name of ['Capture', 'Encoder', 'Storage', 'Intent', 'Continuation', 'Finalize', 'Published', 'Library']) {
        field(name);
      }
      field('Preset', configured);
      field('Issue', disabled ? 'None reported' : message);
      return;
    }

    const issue = warning(data);
    const state = data.authority_uncertain ? 'Authority unconfirmed' :
      data.ready && data.state === 'staged' ? 'Ready' : status[data.state] || 'Service available';
    const warnState = ['failed', 'interrupted', 'awaiting_continuation', 'unavailable'].includes(data.state);
    setPill(state, issue || warnState || data.authority_uncertain ? 'warning' : 'ok');

    const applied = names[data.preset];
    field('Summary', (data.intent || ['post_roll', 'draining'].includes(data.state) ? applied : configured || applied) || '');
    const captureSummary = data.capture_ready ? 'Capture ready' : 'Capture unavailable';
    const storageSummary = data.reserve_ok ? 'Storage OK' : 'Storage unverified';
    field('Health', [captureSummary, !data.storage_issue && storageSummary,
      !issue && data.pending_finalization && 'Finalizing'].filter(Boolean).join(' · '));
    field('Notice', issue);

    const geometry = data.geometry;
    const format = geometry?.rate && geometry?.channels
      ? ` · ${Number(geometry.rate).toLocaleString()} Hz · ${geometry.channels} ch · ${geometry.format || 'S16_LE'}` : '';
    const capture = data.capture_ready ? 'Ready' : `Unavailable · ${(data.capture_state || 'unknown').replaceAll('_', ' ')}`;
    field('Capture', `${capture}${format}`);
    field('Preset', configured && configured !== applied ? `${applied || '—'} · Configured ${configured}` : applied);
    field('Encoder', data.encoder_issue || (data.state === 'recording' ? 'Producing verified output' : 'Idle or awaiting output'));
    field('Storage', data.storage_issue || (data.reserve_ok ? 'Reserve available' : 'Reserve unverified'));
    field('Intent', data.intent ? `${data.intent.id} · Leg ${data.intent.current_leg_id}` : 'None');
    field('Continuation', data.state === 'awaiting_continuation' ? 'Waiting for source' :
          data.intent && data.timeline?.has_gap ? 'Active after an interruption' : 'None');
    field('Finalize', data.pending_finalization ? 'Background work pending' : 'No pending work');
    const saved = data.last_published;
    field('Published', saved ? `${saved.recovered ? 'Recovered · ' : ''}${saved.name || 'File verified'}${
      Number.isFinite(saved.duration_seconds) ? ` · ${saved.duration_seconds.toFixed(1)} s` : ''}` : 'None');
    field('Library', library[saved?.library_state] || '—');
    field('Issue', data.latest_issue || data.configuration_issue || data.cancellation_witness_issue ||
          data.encoder_issue || data.storage_issue || data.unavailable || 'None reported');
  }

  window.pollManualAircheckMonitor = async () => {
    if (polling) return;
    polling = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 2200);
    try {
      const response = await fetch(card.dataset.statusUrl, {cache: 'no-store', signal: controller.signal});
      if (!response.ok) throw new Error('unavailable');
      show(await response.json());
    } catch (_) {
      show({available: false});
    } finally {
      clearTimeout(timeout);
      polling = false;
    }
  };
})();
