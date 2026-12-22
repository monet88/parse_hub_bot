import {
  PLATFORMS,
  PLATFORM_DOMAINS,
  COOKIE_SYNC_ENDPOINT,
  cookieChangePlatform,
  collectPlatformCookies,
  isSameAcceptedPayload,
  describeHttpError,
} from './lib.js';

const api = chrome;
const netFetch = (...args) => fetch(...args);

const ALARM_NAME = 'cookie-sync';
const ALARM_PERIOD_MINUTES = 5;
const CHANGE_DEBOUNCE_MS = 4000;
// Backend may run two sequential 60s validations; leave margin before aborting a permissible commit.
const REQUEST_TIMEOUT_MS = 135000;

const KEYS = Object.freeze({
  accepted: 'lastAcceptedPayload',
  status: 'syncStatus',
});
const LEGACY_KEYS = Object.freeze(['token', 'endpointUrl']);

const MESSAGE_TYPES = new Set(['getState', 'syncNow']);

const PLATFORM_LABELS = Object.freeze({
  facebook: 'Facebook',
  threads: 'Threads',
  instagram: 'Instagram',
});

const runners = Object.fromEntries(
  PLATFORMS.map((platform) => [platform, { running: false, pending: null, waiters: [] }]),
);
const debounceTimers = Object.fromEntries(PLATFORMS.map((platform) => [platform, null]));
let writeChain = Promise.resolve();
let alarmSetup = null;

function ensureAlarm() {
  if (!alarmSetup) {
    alarmSetup = (async () => {
      try {
        const existing = await api.alarms.get(ALARM_NAME);
        if (!existing) await api.alarms.create(ALARM_NAME, { periodInMinutes: ALARM_PERIOD_MINUTES });
      } catch {
        // The next wake retries; a failed alarm setup must not break other events.
      } finally {
        alarmSetup = null;
      }
    })();
  }
  return alarmSetup;
}

function serializedWrite(task) {
  const next = writeChain.then(task, task);
  writeChain = next.then(() => undefined, () => undefined);
  return next;
}

async function cleanupLegacyConfig() {
  try {
    await api.storage.local.remove(LEGACY_KEYS);
  } catch {
    // Best effort: legacy settings are ignored even if removal fails.
  }
}

async function safeStatus(platform, ok, message) {
  try {
    await serializedWrite(async () => {
      const stored = await api.storage.local.get([KEYS.status]);
      const current = stored[KEYS.status] && typeof stored[KEYS.status] === 'object' ? stored[KEYS.status] : {};
      await api.storage.local.set({
        [KEYS.status]: { ...current, [platform]: { ok, message, at: Date.now() } },
      });
    });
  } catch {
    // Storage unavailable: keep the previous status visible.
  }
}

async function rememberAccepted(platform, header) {
  await serializedWrite(async () => {
    const stored = await api.storage.local.get([KEYS.accepted]);
    const current = stored[KEYS.accepted] && typeof stored[KEYS.accepted] === 'object' ? stored[KEYS.accepted] : {};
    await api.storage.local.set({ [KEYS.accepted]: { ...current, [platform]: header } });
  });
}

async function readState() {
  const stored = await api.storage.local.get([KEYS.status]);
  const statusMap = stored[KEYS.status] && typeof stored[KEYS.status] === 'object' ? stored[KEYS.status] : {};
  return {
    statuses: Object.fromEntries(PLATFORMS.map((platform) => [platform, statusMap[platform] || null])),
  };
}

async function runOne(platform, force) {
  let stored;
  try {
    stored = await api.storage.local.get([KEYS.accepted]);
  } catch {
    await safeStatus(platform, false, 'Could not read extension storage');
    return;
  }

  let cookies;
  try {
    cookies = await api.cookies.getAll({ domain: PLATFORM_DOMAINS[platform].root });
  } catch {
    await safeStatus(platform, false, 'Could not read browser cookies');
    return;
  }

  const { header, loggedIn } = collectPlatformCookies(platform, cookies, Date.now());
  if (!loggedIn) {
    const label = PLATFORM_LABELS[platform] || platform;
    await safeStatus(platform, false, `Not logged in to ${label}: missing session cookies`);
    return;
  }
  if (!force && isSameAcceptedPayload(platform, header, stored[KEYS.accepted])) return;

  let response;
  try {
    response = await netFetch(COOKIE_SYNC_ENDPOINT, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ platform, cookies: header }),
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
  } catch (error) {
    const timedOut = error && (error.name === 'TimeoutError' || error.name === 'AbortError');
    await safeStatus(platform, false, timedOut ? 'Network error: request timed out' : 'Network error: could not reach endpoint');
    return;
  }

  if (response.status === 200) {
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null;
    }
    try {
      await rememberAccepted(platform, header);
    } catch {
      // A failed cache write must not turn an accepted sync into an error.
    }
    let message = 'Synced';
    if (data && data.changed === false) message = 'Synced (unchanged)';
    else if (data && data.changed === true) message = 'Synced (updated)';
    await safeStatus(platform, true, message);
    return;
  }

  let body = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  await safeStatus(platform, false, describeHttpError(response.status, body, header));
}

async function requestSync(platform, force) {
  const runner = runners[platform];
  if (runner.running) {
    runner.pending = {
      force: Boolean(force || (runner.pending && runner.pending.force)),
    };
    return new Promise((resolve) => runner.waiters.push(resolve));
  }

  runner.running = true;
  let job = { force: Boolean(force) };
  try {
    while (job) {
      try {
        await runOne(platform, job.force);
      } catch {
        await safeStatus(platform, false, 'Unexpected sync error');
      }
      job = runner.pending;
      runner.pending = null;
    }
  } finally {
    runner.running = false;
    for (const resolve of runner.waiters.splice(0)) resolve();
  }
}

function scheduleChangeSync(platform) {
  if (debounceTimers[platform] != null) clearTimeout(debounceTimers[platform]);
  debounceTimers[platform] = setTimeout(() => {
    debounceTimers[platform] = null;
    void requestSync(platform, false);
  }, CHANGE_DEBOUNCE_MS);
}

async function handleMessage(message) {
  switch (message && message.type) {
    case 'getState':
      return { ok: true, ...(await readState()) };
    case 'syncNow':
      await Promise.allSettled(PLATFORMS.map((platform) => requestSync(platform, true)));
      return { ok: true, ...(await readState()) };
    default:
      return { ok: false, error: 'Unknown request' };
  }
}

api.runtime.onInstalled.addListener(() => {
  void cleanupLegacyConfig();
  ensureAlarm();
});

api.runtime.onStartup.addListener(() => {
  void cleanupLegacyConfig();
  ensureAlarm();
  for (const platform of PLATFORMS) void requestSync(platform, false);
});

api.alarms.onAlarm.addListener((alarm) => {
  if (!alarm || alarm.name !== ALARM_NAME) return;
  ensureAlarm();
  for (const platform of PLATFORMS) void requestSync(platform, false);
});

api.cookies.onChanged.addListener((info) => {
  const platform = cookieChangePlatform(info && info.cookie);
  if (platform) scheduleChangeSync(platform);
});

api.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || !MESSAGE_TYPES.has(message.type)) return false;
  handleMessage(message).then(sendResponse, () => {
    sendResponse({ ok: false, error: 'Unexpected extension error' });
  });
  return true;
});

ensureAlarm();
