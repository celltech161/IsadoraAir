(() => {
  const card = document.getElementById('manualAircheckMonitor');
  if (!card) return;
  const details = document.getElementById('manualMonitorDetails');
  const pill = document.getElementById('manualMonitorState');
  const names = {
    'he-aacv2-64': 'HE-AACv2 64 kbps', 'aac-lc-256': 'AAC-LC 256 kbps',
    'mp3-320': 'LAME MP3 320 kbps', 'flac': 'FLAC',
  };
  const status = {
    ready: 'Ready', starting: 'Starting', recording: 'Recording', post_roll: 'Post-roll',
    draining: 'Draining', staged: 'Source staged', interrupted: 'Interrupted', failed: 'Recording failed',
    awaiting_continuation: 'Waiting to continue', unavailable: 'Recorder unavailable',
  };
  const library = {
    disabled: 'Off', pending: 'Registration pending', failed: 'Registration failed',
    registered: 'Registered', review: 'Recovered file requires review',
  };
  let polling = false;

  function field(name, value) {
    const node = document.getElementById(`manualMonitor${name}`);
    const text = value ?? '—';
    if (node.textContent !== text) node.textContent = text;
  }

  function setPill(message, tone) {
    if (pill.textContent !== message) pill.textContent = message;
    pill.className = `mon-pill ${tone}`;
  }

  function show(data) {
    details.hidden = data.enabled === false || !data.available;
    if (data.enabled === false) return setPill('Disabled', 'unknown');
    if (!data.available) return setPill('Service unavailable', 'warning');
    const issue = data.authority_uncertain || data.configuration_issue || data.encoder_issue || data.storage_issue || data.latest_issue;
    setPill(data.authority_uncertain ? 'Authority unconfirmed' : (status[data.state] || 'Service available'),
            issue || !data.capture_ready ? 'warning' : 'ok');
    const geometry = data.geometry;
    const format = geometry?.rate && geometry?.channels
      ? ` · ${Number(geometry.rate).toLocaleString()} Hz · ${geometry.channels} ch · ${geometry.format || 'S16_LE'}` : '';
    field('Capture', data.capture_ready ? `Ready${format}` : `Unavailable · ${(data.capture_state || 'unknown').replaceAll('_', ' ')}`);
    const preset = names[data.preset] || '—';
    const requested = names[data.requested?.preset];
    field('Preset', requested && requested !== preset ? `${preset} · Requested ${requested}` : preset);
    field('Encoder', data.encoder_issue || (data.state === 'recording' ? 'Producing verified output' : 'Idle or awaiting output'));
    field('Storage', data.storage_issue || (data.reserve_ok ? 'Reserve available' : 'Reserve unverified'));
    field('Intent', data.intent ? `${data.intent.id} · Leg ${data.intent.current_leg_id}` : 'None');
    field('Finalize', data.pending_finalization ? 'Background work pending' : 'No pending work');
    const saved = data.last_published;
    field('Published', saved ? `${saved.recovered ? 'Recovered · ' : ''}${saved.name || 'File verified'}${
      Number.isFinite(saved.duration_seconds) ? ` · ${saved.duration_seconds.toFixed(1)} s` : ''}` : 'None');
    field('Library', library[saved?.library_state] || '—');
    field('Issue', data.latest_issue || data.configuration_issue || data.cancellation_witness_issue ||
          data.encoder_issue || data.unavailable || 'None reported');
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
