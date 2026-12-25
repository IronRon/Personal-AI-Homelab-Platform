(() => {
  const panel = document.getElementById('guided-status');
  if (!panel || !panel.dataset.statusUrl) return;
  const text = document.getElementById('guided-status-text');
  const live = document.getElementById('guided-status-live');
  const progress = document.getElementById('guided-progress');
  const label = document.getElementById('guided-progress-label');
  let state = panel.dataset.state;
  let previous = '';
  async function poll() {
    try {
      const response = await fetch(panel.dataset.statusUrl, {credentials: 'same-origin', cache: 'no-store'});
      if (!response.ok) return;
      const data = await response.json();
      panel.querySelectorAll('input[name="revision"]').forEach(input => {
        input.value = data.revision;
      });
      const active = data.phases.find(phase => phase.status === 'running');
      const summary = `${data.status} — ${data.message}${active ? ` (${active.name})` : ''}`;
      text.textContent = summary;
      if (previous && summary !== previous) live.textContent = summary;
      previous = summary;
      if (data.progress === null) {
        progress.removeAttribute('value');
        label.textContent = 'Progress not available';
      } else {
        progress.value = data.progress;
        label.textContent = `${data.progress}%`;
      }
      if (data.status !== state && !['queued', 'running'].includes(data.status)) {
        window.location.reload();
        return;
      }
      state = data.status;
      if (['queued', 'running'].includes(state)) window.setTimeout(poll, 5000);
    } catch (_) {
      // Manual refresh remains available; never manufacture progress.
    }
  }
  window.setTimeout(poll, 5000);
})();
