// Popup only renders state and forwards actions; validation, storage writes,
// cookie reads, and all network work stay in the background service worker.

const PLATFORM_IDS = ['facebook', 'threads', 'instagram'];

const els = {
  message: document.getElementById('message'),
  syncNow: document.getElementById('sync-now'),
  platforms: Object.fromEntries(PLATFORM_IDS.map((platform) => [platform, {
    row: document.getElementById(`status-${platform}`),
    time: document.getElementById(`${platform}-time`),
    result: document.getElementById(`${platform}-result`),
  }])),
};

let busy = false;

function setBusy(value) {
  busy = value;
  els.syncNow.disabled = value;
}

function setMessage(text, error = false) {
  els.message.textContent = text;
  els.message.dataset.error = error ? 'true' : 'false';
}

function renderState(state) {
  for (const platform of PLATFORM_IDS) {
    const status = state.statuses && state.statuses[platform];
    const nodes = els.platforms[platform];
    if (status) {
      nodes.time.textContent = status.at ? new Date(status.at).toLocaleString() : 'Unknown time';
      nodes.result.textContent = typeof status.message === 'string' && status.message ? status.message : 'No result';
      nodes.row.dataset.ok = status.ok ? 'true' : 'false';
    } else {
      nodes.time.textContent = 'Never';
      nodes.result.textContent = 'No sync yet';
      nodes.row.dataset.ok = '';
    }
  }
}

async function refreshState() {
  try {
    const response = await chrome.runtime.sendMessage({ type: 'getState' });
    if (response && response.ok) renderState(response);
  } catch {
    setMessage('Extension background is unavailable', true);
  }
}

async function syncNow() {
  if (busy) return null;
  setBusy(true);
  setMessage('Syncing...');
  try {
    const response = await chrome.runtime.sendMessage({ type: 'syncNow' });
    if (response && response.ok) {
      renderState(response);
      setMessage('');
      return response;
    }
    const error = response && typeof response.error === 'string' && response.error;
    setMessage(error || 'Request failed', true);
    return response || null;
  } catch {
    setMessage('Extension background is unavailable', true);
    return null;
  } finally {
    setBusy(false);
  }
}

els.syncNow.addEventListener('click', syncNow);

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === 'local' && changes.syncStatus) void refreshState();
});

void refreshState();
