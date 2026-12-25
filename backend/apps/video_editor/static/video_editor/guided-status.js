(() => {
  const panel = document.getElementById('guided-status');
  if (!panel || !panel.dataset.statusUrl) return;

  const byId = id => document.getElementById(id);
  const text = byId('guided-status-text');
  const live = byId('guided-status-live');
  const progress = byId('guided-progress');
  const label = byId('guided-progress-label');
  const error = byId('guided-status-error');
  const warnings = byId('guided-warnings');
  const warningsList = byId('guided-warnings-list');
  const phases = byId('guided-phases');
  const controlsNotice = byId('guided-controls-notice');
  const decisionNotice = byId('guided-decision-notice');
  const download = byId('guided-download');
  const tracks = byId('guided-tracks');
  const cancel = byId('guided-cancel');
  const retry = byId('guided-retry');
  const decision = byId('guided-decision');
  const terminalStates = ['completed', 'failed', 'cancelled'];
  const interval = 15000;
  const maxDelay = 120000;
  const requestTimeout = 30000;
  let state = panel.dataset.state;
  let delay = interval;
  let timer = null;
  let inFlight = false;
  let refreshAfterFlight = false;
  let previous = '';
  let unavailable = false;

  // Never remove a focused link. Apply the pending visibility change on blur.
  function show(element, visible) {
    element.dataset.visible = visible ? 'yes' : 'no';
    if (visible || !element.contains(document.activeElement)) element.hidden = !visible;
  }
  [controlsNotice, decisionNotice, download, tracks].forEach(element => {
    element.addEventListener('focusout', () => {
      window.setTimeout(() => {
        if (element.dataset.visible === 'no' && !element.contains(document.activeElement)) {
          element.hidden = true;
        }
      }, 0);
    });
  });

  function list(element, entries) {
    element.replaceChildren(...entries.map(value => {
      const item = document.createElement('li');
      item.textContent = value;
      return item;
    }));
  }

  function formMatches(form, revision) {
    if (!form) return false;
    const input = form.querySelector('input[name="revision"]');
    // Large JSON integers can lose precision in JavaScript: err on the side of
    // displaying the current-page link, never change the submitted value.
    return input && Number.isSafeInteger(revision) && input.value === String(revision);
  }

  function render(data) {
    const summary = `${data.status} — ${data.message}`;
    text.textContent = summary;
    if (summary !== previous || unavailable) live.textContent = `Status updated. ${summary}`;
    previous = summary;
    unavailable = false;
    if (data.progress === null) {
      progress.removeAttribute('value');
      label.textContent = 'Progress not available';
    } else {
      progress.value = data.progress;
      label.textContent = `${data.progress}%`;
    }
    error.textContent = data.error || '';
    error.hidden = !data.error;
    list(warningsList, data.warnings);
    warnings.hidden = data.warnings.length === 0;
    list(phases, data.phases.map(phase =>
      `${phase.name} — ${phase.status}${phase.message ? `: ${phase.message}` : ''}${phase.error ? `: ${phase.error}` : ''}`
    ));

    // Forms and their CSRF/revision values are never modified or replaced.
    const controlsChanged =
      (data.flags.can_cancel ? !formMatches(cancel, data.revision) : !!cancel) ||
      (data.flags.can_retry ? !formMatches(retry, data.revision) : !!retry);
    show(controlsNotice, controlsChanged);
    const needsDecision = data.status === 'awaiting_decision' && data.decision &&
      ['roles', 'sources'].includes(data.decision.kind);
    show(decisionNotice, needsDecision ? !formMatches(decision, data.revision) : !!decision);
    show(download, data.status === 'completed' && data.flags.has_recorded_output);
    show(tracks, data.flags.can_edit_tracks);
    state = data.status;
  }

  function schedule(wait) {
    if (timer !== null) window.clearTimeout(timer);
    timer = null;
    if (!document.hidden && !terminalStates.includes(state)) {
      timer = window.setTimeout(() => {
        timer = null;
        poll();
      }, wait);
      if (unavailable) {
        live.textContent = 'Status unavailable; displayed information may be stale. Retrying automatically. Use Refresh status to refresh manually.';
      }
    } else if (unavailable && !inFlight) {
      live.textContent = 'Status unavailable; displayed information may be stale. Automatic refresh is paused while this page is hidden. Use Refresh status to refresh manually.';
    }
  }

  function markUnavailable(timedOut = false) {
    delay = Math.min(delay * 2, maxDelay);
    unavailable = true;
    live.textContent = timedOut ?
      'Status request timed out; displayed information may be stale. Waiting for the request to end before retrying. Use Refresh status to refresh manually.' :
      'Status unavailable; displayed information may be stale. Use Refresh status to refresh manually.';
  }

  async function poll() {
    if (document.hidden || terminalStates.includes(state)) return;
    if (inFlight) {
      refreshAfterFlight = true;
      return;
    }
    inFlight = true;
    if (unavailable) {
      live.textContent = 'Checking status again; displayed information may be stale. Use Refresh status to refresh manually.';
    }
    let deadline = null;
    let timedOut = false;
    try {
      const controller = new AbortController();
      deadline = window.setTimeout(() => {
        timedOut = true;
        markUnavailable(true);
        controller.abort();
      }, requestTimeout);
      const response = await fetch(panel.dataset.statusUrl, {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
      });
      if (timedOut) return;
      if (!response.ok) throw new Error('Status unavailable');
      const data = await response.json();
      if (timedOut) return;
      render(data);
      delay = interval;
    } catch (_) {
      if (!timedOut) markUnavailable();
    } finally {
      if (deadline !== null) window.clearTimeout(deadline);
      // Abort is a cancellation request, not proof of settlement. Keep the
      // lock until fetch/body actually settles, and ignore any late response.
      inFlight = false;
      const immediate = refreshAfterFlight && !timedOut;
      refreshAfterFlight = false;
      schedule(immediate ? 0 : delay);
    }
  }

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (timer !== null) window.clearTimeout(timer);
      timer = null;
      if (unavailable && !inFlight) schedule(0);
    } else if (!terminalStates.includes(state)) {
      if (inFlight) refreshAfterFlight = true;
      else schedule(0);
    }
  });
  schedule(interval);
})();
