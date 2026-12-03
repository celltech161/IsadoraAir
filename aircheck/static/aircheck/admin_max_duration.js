// Live label and storage estimate for the maximum recording duration slider.
// Mirrors aircheck/manual/estimate.py.
(() => {
  const init = () => {
    const slider = document.getElementById('id_max_duration_minutes');
    const preset = document.getElementById('id_preset');
    if (!slider || !preset) return;
    const row = slider.closest('.form-row') || slider.parentElement;
    let output = row.querySelector('.help');
    if (!output) {
      output = document.createElement('div');
      output.className = 'help';
      row.appendChild(output);
    }
    output.setAttribute('aria-live', 'polite');
    const bitrates = JSON.parse(slider.dataset.bitrates);
    const rate = Number(slider.dataset.rate) || 0;
    const size = (bytes) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(2)} GB` : `${(bytes / 1e6).toFixed(1)} MB`);
    const update = () => {
      const minutes = Number(slider.value);
      const hours = Math.floor(minutes / 60);
      const rest = minutes % 60;
      const label = [hours ? `${hours} h` : '', rest ? `${rest} min` : ''].filter(Boolean).join(' ');
      let text = `${label} (${minutes} minutes). `;
      const bitrate = bitrates[preset.value];
      if (bitrate) {
        text += `About ${size(bitrate / 8 * minutes * 60)} per recording at this preset's `
          + `${bitrate / 1000} kbps, plus container overhead.`;
      } else {
        text += 'FLAC is compressed and its size varies with the audio, so there is no fixed estimate. ';
        text += rate
          ? `For reference only, uncompressed ${rate} Hz stereo PCM of this length is `
            + `${size(rate * 4 * minutes * 60)}; that is not a FLAC size or a guaranteed maximum.`
          : 'The uncompressed PCM reference needs the station sample rate.';
      }
      output.textContent = text;
    };
    slider.addEventListener('input', update);
    preset.addEventListener('change', update);
    update();
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
