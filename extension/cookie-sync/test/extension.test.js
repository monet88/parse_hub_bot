import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const ENDPOINT = 'http://127.0.0.1:8787/cookie-sync';
const LEGACY_SECRET = 'legacy-secret-token';
const FB_HEADER = 'c_user=42; datr=d-1; xs=xs-1';
const THREADS_HEADER = 'csrftoken=csrf-1; sessionid=sid-1';
const IG_HEADER = 'ds_user_id=99; sessionid=99%3Aigsecret%3A1';

function makeCookie(overrides = {}) {
  return {
    name: 'fr',
    value: 'v',
    domain: '.facebook.com',
    path: '/',
    storeId: '0',
    httpOnly: false,
    secure: true,
    ...overrides,
  };
}

function fbCookies(overrides = {}) {
  return [
    makeCookie({ name: 'c_user', value: overrides.c_user ?? '42', domain: '.facebook.com' }),
    makeCookie({ name: 'xs', value: overrides.xs ?? 'xs-1', domain: '.facebook.com', httpOnly: true }),
    makeCookie({ name: 'fr', value: overrides.fr ?? 'fr-1', domain: '.facebook.com' }),
    makeCookie({ name: 'ps_l', value: overrides.ps_l ?? 'fb-psl-1', domain: '.facebook.com' }),
    makeCookie({ name: 'ps_n', value: overrides.ps_n ?? 'fb-psn-1', domain: '.facebook.com' }),
    makeCookie({ name: 'datr', value: 'd-1', domain: '.facebook.com' }),
    makeCookie({ name: 'wd', value: overrides.wd ?? 'wd-1', domain: '.facebook.com' }),
    makeCookie({ name: 'presence', value: overrides.presence ?? 'presence-1', domain: '.facebook.com' }),
    makeCookie({ name: 'dpr', value: overrides.dpr ?? 'dpr-1', domain: 'www.facebook.com' }),
  ];
}

function threadsCookies(overrides = {}) {
  return [
    makeCookie({ name: 'sessionid', value: overrides.sessionid ?? 'sid-1', domain: '.threads.com', httpOnly: true }),
    makeCookie({ name: 'csrftoken', value: 'csrf-1', domain: '.threads.com' }),
    makeCookie({ name: 'wd', value: 'threads-ui', domain: '.threads.com' }),
    makeCookie({ name: 'ps_l', value: 'threads-psl-1', domain: '.threads.com' }),
    makeCookie({ name: 'ps_n', value: 'threads-psn-1', domain: '.threads.com' }),
  ];
}

function igCookies(overrides = {}) {
  return [
    makeCookie({ name: 'sessionid', value: overrides.sessionid ?? '99%3Aigsecret%3A1', domain: '.instagram.com', httpOnly: true }),
    makeCookie({ name: 'ds_user_id', value: overrides.ds_user_id ?? '99', domain: '.instagram.com' }),
    makeCookie({ name: 'rur', value: overrides.rur ?? 'rur-1', domain: '.instagram.com' }),
    makeCookie({ name: 'csrftoken', value: overrides.csrftoken ?? 'ig-csrf-1', domain: '.instagram.com' }),
    makeCookie({ name: 'wd', value: overrides.wd ?? 'ig-wd-1', domain: '.instagram.com' }),
    makeCookie({ name: 'dpr', value: overrides.dpr ?? 'ig-dpr-1', domain: 'www.instagram.com' }),
    makeCookie({ name: 'ig_nrcb', value: overrides.ig_nrcb ?? 'ig-nrcb-1', domain: '.instagram.com' }),
    makeCookie({ name: 'ps_l', value: overrides.ps_l ?? 'ig-psl-1', domain: '.instagram.com' }),
    makeCookie({ name: 'ps_n', value: overrides.ps_n ?? 'ig-psn-1', domain: '.instagram.com' }),
  ];
}

function createEvent() {
  const listeners = [];
  return {
    listeners,
    addListener(fn) {
      listeners.push(fn);
    },
    emit(...args) {
      return listeners.map((fn) => fn(...args));
    },
  };
}

function createShared({ storage = {} } = {}) {
  return {
    storage: { ...storage },
    removeError: null,
    alarms: new Map(),
    alarmCreates: [],
    cookies: {
      facebook: fbCookies(),
      threads: threadsCookies(),
      instagram: igCookies(),
    },
    getAllCalls: [],
  };
}

function createChrome(shared = createShared()) {
  const events = {
    onInstalled: createEvent(),
    onStartup: createEvent(),
    onAlarm: createEvent(),
    onChanged: createEvent(),
    onMessage: createEvent(),
    storageChanged: createEvent(),
  };

  const storage = {
    async get(keys) {
      const list = Array.isArray(keys) ? keys : [keys];
      const out = {};
      for (const key of list) {
        if (Object.prototype.hasOwnProperty.call(shared.storage, key)) {
          out[key] = structuredClone(shared.storage[key]);
        }
      }
      return out;
    },
    async set(values) {
      const changes = {};
      for (const [key, value] of Object.entries(values)) {
        changes[key] = { oldValue: shared.storage[key], newValue: structuredClone(value) };
        shared.storage[key] = structuredClone(value);
      }
      events.storageChanged.emit(changes, 'local');
    },
    async remove(keys) {
      if (shared.removeError) throw shared.removeError;
      const list = Array.isArray(keys) ? keys : [keys];
      const changes = {};
      for (const key of list) {
        if (Object.prototype.hasOwnProperty.call(shared.storage, key)) {
          changes[key] = { oldValue: shared.storage[key] };
          delete shared.storage[key];
        }
      }
      if (Object.keys(changes).length) events.storageChanged.emit(changes, 'local');
    },
  };

  return {
    __events: events,
    __state: shared,
    runtime: {
      onInstalled: events.onInstalled,
      onStartup: events.onStartup,
      onMessage: events.onMessage,
      sendMessage(message) {
        return new Promise((resolve) => {
          let settled = false;
          const finish = (value) => {
            if (!settled) {
              settled = true;
              resolve(value);
            }
          };
          if (!events.onMessage.listeners.length) {
            finish(undefined);
            return;
          }
          let expectsAsync = false;
          for (const listener of events.onMessage.listeners) {
            if (listener(message, {}, finish) === true) expectsAsync = true;
          }
          if (!expectsAsync) finish(undefined);
        });
      },
    },
    storage: { local: storage, onChanged: events.storageChanged },
    alarms: {
      onAlarm: events.onAlarm,
      async get(name) {
        return shared.alarms.get(name);
      },
      async create(name, info) {
        shared.alarmCreates.push({ name, ...info });
        shared.alarms.set(name, { name, ...info });
      },
    },
    cookies: {
      onChanged: events.onChanged,
      async getAll(filter) {
        shared.getAllCalls.push(filter);
        if (filter && filter.domain === 'facebook.com') return structuredClone(shared.cookies.facebook);
        if (filter && filter.domain === 'threads.com') return structuredClone(shared.cookies.threads);
        if (filter && filter.domain === 'instagram.com') return structuredClone(shared.cookies.instagram);
        return [];
      },
    },
  };
}

function jsonResponse(status, body) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function createFetch() {
  const calls = [];
  let handler = async () => jsonResponse(200, { ok: true, changed: true });
  const fetchImpl = async (url, options = {}) => {
    const call = {
      url,
      options,
      body: typeof options.body === 'string' ? JSON.parse(options.body) : null,
    };
    calls.push(call);
    return await handler(url, options, call, calls.length - 1);
  };
  fetchImpl.calls = calls;
  fetchImpl.setHandler = (fn) => {
    handler = fn;
  };
  return fetchImpl;
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushAsync() {
  for (let i = 0; i < 8; i += 1) {
    await Promise.resolve();
    await new Promise((resolve) => setImmediate(resolve));
  }
}

let importSeq = 0;
async function loadWorker({ chrome, fetchImpl }) {
  globalThis.chrome = chrome;
  globalThis.fetch = fetchImpl;
  const mod = await import(`../background.js?case=${++importSeq}`);
  await flushAsync();
  return mod;
}

function callsByPlatform(fetchImpl, platform) {
  return fetchImpl.calls.filter((call) => call.body && call.body.platform === platform);
}

function changeEvent(cookie) {
  return { cookie, removed: false, cause: 'explicit' };
}

test('manifest declares the exact MV3 permissions, hosts, incognito rule, and entry files', () => {
  const manifest = JSON.parse(readFileSync(join(ROOT, 'manifest.json'), 'utf8'));
  assert.equal(manifest.manifest_version, 3);
  assert.deepEqual(manifest.permissions, ['cookies', 'alarms', 'storage']);
  assert.deepEqual(manifest.host_permissions, [
    'https://*.facebook.com/*',
    'https://*.threads.com/*',
    'https://instagram.com/*',
    'https://www.instagram.com/*',
    'http://127.0.0.1/*',
  ]);
  assert.match(manifest.description, /Instagram/);
  assert.equal(manifest.incognito, 'not_allowed');
  assert.equal(manifest.background.service_worker, 'background.js');
  assert.equal(manifest.background.type, 'module');
  assert.equal(manifest.action.default_popup, 'popup.html');

  for (const file of ['background.js', 'lib.js', 'popup.html', 'popup.css', 'popup.js']) {
    assert.equal(existsSync(join(ROOT, file)), true, `${file} must exist`);
  }
  const popup = readFileSync(join(ROOT, 'popup.html'), 'utf8');
  assert.match(popup, /<script\s+type="module"\s+src="popup\.js"><\/script>/);
});

test('registers all chrome listeners synchronously and creates the five-minute alarm only when absent', async () => {
  const shared = createShared();
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  await loadWorker({ chrome, fetchImpl });
  const { __events: events } = chrome;

  assert.equal(events.onChanged.listeners.length, 1);
  assert.equal(events.onAlarm.listeners.length, 1);
  assert.equal(events.onStartup.listeners.length, 1);
  assert.equal(events.onInstalled.listeners.length, 1);
  assert.equal(events.onMessage.listeners.length, 1);
  assert.equal(shared.alarmCreates.length, 1);
  assert.equal(shared.alarmCreates[0].periodInMinutes, 5);
  assert.equal(fetchImpl.calls.length, 0, 'loading the worker never syncs by itself');
  const alarmName = shared.alarmCreates[0].name;

  events.onInstalled.emit();
  events.onAlarm.emit({ name: 'unrelated-alarm' });
  await flushAsync();
  assert.equal(fetchImpl.calls.length, 0, 'install and unrelated alarms must not sync');

  events.onStartup.emit();
  await flushAsync();
  assert.equal(fetchImpl.calls.length, 3, 'zero-config startup syncs all three platforms');
  assert.equal(shared.alarmCreates.length, 1);

  events.onInstalled.emit();
  events.onStartup.emit();
  events.onAlarm.emit({ name: alarmName });
  await flushAsync();
  assert.equal(shared.alarmCreates.length, 1, 'existing alarm must not be recreated');
  assert.equal(fetchImpl.calls.length, 3, 'automatic triggers skip already accepted payloads');

  const secondChrome = createChrome(shared);
  const secondFetch = createFetch();
  await loadWorker({ chrome: secondChrome, fetchImpl: secondFetch });
  assert.equal(shared.alarmCreates.length, 1, 'persisted alarm must be reused after worker restart');
  assert.equal(secondFetch.calls.length, 0);
  await secondChrome.runtime.sendMessage({ type: 'getState' });
});

test('cleans legacy token and endpoint keys on install and startup, preserving other storage and ignoring cleanup failures', async () => {
  const shared = createShared({
    storage: {
      token: LEGACY_SECRET,
      endpointUrl: 'http://127.0.0.1:9999',
      unrelated: 'keep-me',
    },
  });
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  await loadWorker({ chrome, fetchImpl });
  assert.equal(shared.storage.token, LEGACY_SECRET, 'cleanup runs on extension lifecycle events');

  chrome.__events.onInstalled.emit();
  await flushAsync();
  assert.equal('token' in shared.storage, false);
  assert.equal('endpointUrl' in shared.storage, false);
  assert.equal(shared.storage.unrelated, 'keep-me');
  assert.equal(fetchImpl.calls.length, 0, 'install cleanup must not sync by itself');

  shared.storage.token = LEGACY_SECRET;
  shared.storage.endpointUrl = 'http://127.0.0.1:9999';
  chrome.__events.onStartup.emit();
  await flushAsync();
  assert.equal('token' in shared.storage, false);
  assert.equal('endpointUrl' in shared.storage, false);
  assert.equal(shared.storage.unrelated, 'keep-me');
  assert.equal(fetchImpl.calls.length, 3);
  for (const call of fetchImpl.calls) {
    assert.equal(call.url, ENDPOINT);
    assert.deepEqual(call.options.headers, { 'Content-Type': 'application/json' });
  }

  shared.storage.token = LEGACY_SECRET;
  shared.removeError = new Error('storage unavailable');
  chrome.__events.onInstalled.emit();
  await flushAsync();
  assert.equal(shared.storage.token, LEGACY_SECRET, 'failed cleanup stays best effort');
  assert.equal(shared.alarmCreates.length, 1);
});

test('startup posts each platform to the fixed loopback URL with JSON-only headers and stores only sync state', async () => {
  const shared = createShared();
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  fetchImpl.setHandler(async (url, options, call) => (
    jsonResponse(200, { ok: true, platform: call.body.platform, changed: true })
  ));
  await loadWorker({ chrome, fetchImpl });
  assert.equal(fetchImpl.calls.length, 0);

  chrome.__events.onStartup.emit();
  await flushAsync();

  assert.equal(fetchImpl.calls.length, 3);
  assert.deepEqual(shared.getAllCalls, [
    { domain: 'facebook.com' },
    { domain: 'threads.com' },
    { domain: 'instagram.com' },
  ]);
  assert.equal(callsByPlatform(fetchImpl, 'facebook').length, 1);
  assert.equal(callsByPlatform(fetchImpl, 'threads').length, 1);
  assert.equal(callsByPlatform(fetchImpl, 'instagram').length, 1);

  for (const call of fetchImpl.calls) {
    assert.equal(call.url, ENDPOINT);
    assert.equal(call.options.method, 'POST');
    assert.deepEqual(call.options.headers, { 'Content-Type': 'application/json' });
    assert.equal('Authorization' in call.options.headers, false);
    assert.deepEqual(Object.keys(call.body).sort(), ['cookies', 'platform']);
    assert.equal(call.options.signal instanceof AbortSignal, true);
  }
  assert.deepEqual(callsByPlatform(fetchImpl, 'facebook')[0].body, {
    platform: 'facebook',
    cookies: FB_HEADER,
  });
  assert.deepEqual(callsByPlatform(fetchImpl, 'threads')[0].body, {
    platform: 'threads',
    cookies: THREADS_HEADER,
  });
  assert.deepEqual(callsByPlatform(fetchImpl, 'instagram')[0].body, {
    platform: 'instagram',
    cookies: IG_HEADER,
  });
  const serializedBodies = JSON.stringify(fetchImpl.calls.map((call) => call.body));
  for (const excluded of [
    'wd-1', 'presence-1', 'dpr-1', 'fr-1', 'fb-psl-1', 'fb-psn-1',
    'threads-ui', 'threads-psl-1', 'threads-psn-1',
    'rur-1', 'ig-csrf-1', 'ig-wd-1', 'ig-dpr-1', 'ig-nrcb-1', 'ig-psl-1', 'ig-psn-1',
  ]) {
    assert.equal(serializedBodies.includes(excluded), false);
  }

  assert.deepEqual(Object.keys(shared.storage).sort(), ['lastAcceptedPayload', 'syncStatus']);
  assert.deepEqual(shared.storage.lastAcceptedPayload, {
    facebook: FB_HEADER,
    threads: THREADS_HEADER,
    instagram: IG_HEADER,
  });
  for (const platform of ['facebook', 'threads', 'instagram']) {
    const status = shared.storage.syncStatus[platform];
    assert.deepEqual(Object.keys(status).sort(), ['at', 'message', 'ok']);
    assert.equal(status.ok, true);
    assert.equal(status.message, 'Synced (updated)');
    assert.equal(typeof status.at, 'number');
  }
});

test('request timeout leaves margin above the backend worst case of two sequential 60s validations', async () => {
  const shared = createShared();
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  const timeouts = [];
  const originalTimeout = AbortSignal.timeout;
  AbortSignal.timeout = (ms) => {
    timeouts.push(ms);
    return originalTimeout.call(AbortSignal, ms);
  };
  try {
    await loadWorker({ chrome, fetchImpl });
    chrome.__events.onStartup.emit();
    await flushAsync();
  } finally {
    AbortSignal.timeout = originalTimeout;
  }
  assert.equal(fetchImpl.calls.length, 3);
  assert.deepEqual(timeouts, [135000, 135000, 135000]);
});

test('automatic dedup survives restart and UI churn while manual Sync now always POSTs', async () => {
  const shared = createShared();
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  await loadWorker({ chrome, fetchImpl });
  chrome.__events.onStartup.emit();
  await flushAsync();
  assert.equal(fetchImpl.calls.length, 3);
  const alarmName = shared.alarmCreates[0].name;

  const restartedChrome = createChrome(shared);
  const restartedFetch = createFetch();
  await loadWorker({ chrome: restartedChrome, fetchImpl: restartedFetch });
  assert.equal(restartedFetch.calls.length, 0, 'loading the worker never syncs by itself');

  restartedChrome.__events.onStartup.emit();
  await flushAsync();
  assert.equal(restartedFetch.calls.length, 0, 'identical payload from a previous worker must be skipped');

  restartedChrome.__events.onAlarm.emit({ name: alarmName });
  await flushAsync();
  assert.equal(restartedFetch.calls.length, 0, 'identical alarm payload must be skipped');

  for (const [name, value] of [['wd', 'ui-wd-changed'], ['presence', 'ui-presence-changed'], ['dpr', 'ui-dpr-changed']]) {
    const target = shared.cookies.facebook.find((c) => c.name === name);
    target.value = value;
    restartedChrome.__events.onChanged.emit(changeEvent({ ...target }));
  }
  await flushAsync();
  assert.equal(restartedFetch.calls.length, 0, 'UI-only cookie changes must not schedule a sync');
  restartedChrome.__events.onAlarm.emit({ name: alarmName });
  await flushAsync();
  assert.equal(restartedFetch.calls.length, 0, 'UI churn must not defeat duplicate-payload skipping');

  const manual = await restartedChrome.runtime.sendMessage({ type: 'syncNow' });
  assert.equal(manual.ok, true);
  assert.deepEqual(Object.keys(manual).sort(), ['ok', 'statuses']);
  assert.equal(restartedFetch.calls.length, 3, 'Sync now must POST all three platforms despite the cache');
  for (const call of restartedFetch.calls) {
    assert.equal(call.url, ENDPOINT);
    assert.deepEqual(call.options.headers, { 'Content-Type': 'application/json' });
  }
  assert.equal(callsByPlatform(restartedFetch, 'facebook')[0].body.cookies, FB_HEADER);
  assert.equal(callsByPlatform(restartedFetch, 'threads')[0].body.cookies, THREADS_HEADER);
  assert.equal(callsByPlatform(restartedFetch, 'instagram')[0].body.cookies, IG_HEADER);

  restartedFetch.calls.length = 0;
  const manualAgain = await restartedChrome.runtime.sendMessage({ type: 'syncNow' });
  assert.equal(manualAgain.ok, true);
  assert.equal(restartedFetch.calls.length, 3, 'every Sync now forces a fresh POST');
  assert.equal(JSON.stringify(manualAgain).includes('c_user=42'), false);
  assert.equal(JSON.stringify(manualAgain).includes('sessionid=sid-1'), false);
  assert.equal(JSON.stringify(manualAgain).includes('igsecret'), false);
});

test('removed settings messages are ignored and legacy endpoint/token values cannot redirect or authenticate sync', async () => {
  const shared = createShared({
    storage: {
      token: LEGACY_SECRET,
      endpointUrl: 'http://127.0.0.1:9999',
    },
  });
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  await loadWorker({ chrome, fetchImpl });

  for (const type of ['saveSettings', 'clearToken']) {
    const response = await chrome.runtime.sendMessage({
      type,
      endpointUrl: 'http://127.0.0.1:9999',
      token: 'attacker-token',
    });
    assert.equal(response, undefined, 'removed settings messages are ignored');
    assert.equal(fetchImpl.calls.length, 0);
  }

  const response = await chrome.runtime.sendMessage({ type: 'syncNow' });
  assert.equal(response.ok, true);
  assert.equal(fetchImpl.calls.length, 3);
  for (const call of fetchImpl.calls) {
    assert.equal(call.url, ENDPOINT);
    assert.deepEqual(call.options.headers, { 'Content-Type': 'application/json' });
    assert.equal(JSON.stringify(call.body).includes(LEGACY_SECRET), false);
    assert.equal(JSON.stringify(call.body).includes('attacker-token'), false);
  }
  assert.equal(JSON.stringify(response).includes(LEGACY_SECRET), false);
  assert.equal(JSON.stringify(response).includes('attacker-token'), false);
});

test('cookies.onChanged debounces relevant changes and ignores UI-only, subdomain, path, and store churn', async (t) => {
  const shared = createShared();
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  fetchImpl.setHandler(async (url, options, call) => (
    jsonResponse(200, { ok: true, platform: call.body.platform, changed: true })
  ));
  await loadWorker({ chrome, fetchImpl });
  t.mock.timers.enable({ apis: ['setTimeout'] });
  try {
    const events = chrome.__events;
    const xsCookie = shared.cookies.facebook.find((c) => c.name === 'xs');
    xsCookie.value = 'xs-2';
    events.onChanged.emit(changeEvent({ ...xsCookie }));
    await flushAsync();
    assert.equal(fetchImpl.calls.length, 0, 'no immediate fetch before the debounce');
    t.mock.timers.tick(3999);
    await flushAsync();
    assert.equal(fetchImpl.calls.length, 0, 'debounce must be at least 3 seconds');
    t.mock.timers.tick(1);
    await flushAsync();
    assert.equal(fetchImpl.calls.length, 1);
    assert.equal(callsByPlatform(fetchImpl, 'facebook')[0].body.cookies.includes('xs=xs-2'), true);
    assert.equal(callsByPlatform(fetchImpl, 'threads').length, 0);

    fetchImpl.calls.length = 0;
    for (const name of ['wd', 'presence', 'dpr', 'fr', 'ps_l', 'ps_n']) {
      const uiCookie = shared.cookies.facebook.find((c) => c.name === name);
      uiCookie.value = `${name}-churn`;
      events.onChanged.emit(changeEvent({ ...uiCookie }));
    }
    t.mock.timers.tick(10000);
    await flushAsync();
    assert.equal(fetchImpl.calls.length, 0, 'UI-only and volatile Facebook cookie changes must be ignored');

    events.onChanged.emit(changeEvent(makeCookie({ name: 'xs', value: 'sub', domain: '.m.facebook.com' })));
    t.mock.timers.tick(10000);
    await flushAsync();
    assert.equal(fetchImpl.calls.length, 0, 'subdomain changes must be ignored');

    events.onChanged.emit(changeEvent(makeCookie({ name: 'xs', value: 'subpath', path: '/login' })));
    events.onChanged.emit(changeEvent(makeCookie({ name: 'xs', value: 'other-store', storeId: '1' })));
    t.mock.timers.tick(10000);
    await flushAsync();
    assert.equal(fetchImpl.calls.length, 0, 'non-root path and non-default store changes must be ignored');

    const sessionCookie = shared.cookies.threads.find((c) => c.name === 'sessionid');
    sessionCookie.value = 'sid-2';
    events.onChanged.emit(changeEvent({ ...sessionCookie }));
    t.mock.timers.tick(4000);
    await flushAsync();
    assert.equal(fetchImpl.calls.length, 1);
    assert.equal(callsByPlatform(fetchImpl, 'threads')[0].body.cookies.includes('sessionid=sid-2'), true);
    assert.equal(callsByPlatform(fetchImpl, 'facebook').length, 0);

    fetchImpl.calls.length = 0;
    const fbXsCookie = shared.cookies.facebook.find((c) => c.name === 'xs');
    fbXsCookie.value = 'xs-A';
    events.onChanged.emit(changeEvent({ ...fbXsCookie }));
    t.mock.timers.tick(2000);
    await flushAsync();
    fbXsCookie.value = 'xs-B';
    events.onChanged.emit(changeEvent({ ...fbXsCookie }));
    t.mock.timers.tick(3999);
    await flushAsync();
    assert.equal(fetchImpl.calls.length, 0, 'newer change must reset the debounce timer');
    t.mock.timers.tick(1);
    await flushAsync();
    assert.equal(fetchImpl.calls.length, 1);
    assert.equal(callsByPlatform(fetchImpl, 'facebook')[0].body.cookies.includes('xs=xs-B'), true);
  } finally {
    t.mock.timers.reset();
  }
});

test('runs platforms independently with one in-flight request each and coalesces to the latest payload', async (t) => {
  const shared = createShared();
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  const pending = { facebook: [], threads: [], instagram: [] };
  const active = { facebook: 0, threads: 0, instagram: 0 };
  const maxActive = { facebook: 0, threads: 0, instagram: 0 };
  fetchImpl.setHandler(async (url, options) => {
    const body = JSON.parse(options.body);
    const slot = deferred();
    pending[body.platform].push({ slot, body });
    active[body.platform] += 1;
    maxActive[body.platform] = Math.max(maxActive[body.platform], active[body.platform]);
    try {
      return await slot.promise;
    } finally {
      active[body.platform] -= 1;
    }
  });

  await loadWorker({ chrome, fetchImpl });
  t.mock.timers.enable({ apis: ['setTimeout'] });
  try {
    const events = chrome.__events;
    events.onStartup.emit();
    await flushAsync();
    assert.equal(pending.facebook.length, 1);
    assert.equal(pending.threads.length, 1);
    assert.equal(pending.instagram.length, 1);
    assert.equal(maxActive.facebook, 1);
    assert.equal(maxActive.threads, 1);
    assert.equal(maxActive.instagram, 1);
    assert.equal(pending.facebook[0].body.cookies, FB_HEADER);
    assert.equal(pending.threads[0].body.cookies, THREADS_HEADER);
    assert.equal(pending.instagram[0].body.cookies, IG_HEADER);

    const xsCookie = shared.cookies.facebook.find((c) => c.name === 'xs');
    xsCookie.value = 'xs-2';
    events.onChanged.emit(changeEvent({ ...xsCookie }));
    t.mock.timers.tick(4000);
    await flushAsync();
    assert.equal(pending.facebook.length, 1, 'newer payload must wait for the in-flight request');

    xsCookie.value = 'xs-3';
    events.onChanged.emit(changeEvent({ ...xsCookie }));
    t.mock.timers.tick(4000);
    await flushAsync();
    assert.equal(pending.facebook.length, 1, 'coalesced dirty flag keeps a single in-flight request');

    pending.threads[0].slot.resolve(jsonResponse(503, { ok: false, error: 'validation_unavailable' }));
    await flushAsync();
    assert.equal(shared.storage.syncStatus.threads.ok, false);
    assert.equal(shared.storage.syncStatus.threads.message, 'HTTP 503: validation_unavailable');
    assert.equal(shared.storage.lastAcceptedPayload, undefined, 'failed response must not cache accepted payload');
    assert.equal(shared.storage.syncStatus.facebook, undefined, 'threads failure must not mark facebook failed');
    assert.equal(pending.facebook.length, 1);
    assert.equal(fetchImpl.calls.length, 3);

    pending.facebook[0].slot.resolve(jsonResponse(200, { ok: true, platform: 'facebook', changed: true }));
    await flushAsync();
    assert.equal(pending.facebook.length, 2, 'latest payload is sent after the in-flight request finishes');
    assert.equal(maxActive.facebook, 1, 'never more than one in-flight request per platform');
    assert.equal(pending.facebook[1].body.cookies.includes('xs=xs-3'), true);
    assert.equal(pending.facebook[1].body.cookies.includes('xs=xs-2'), false);
    assert.equal(fetchImpl.calls.length, 4);
    assert.equal(shared.storage.lastAcceptedPayload.facebook, FB_HEADER);
    assert.equal(shared.storage.lastAcceptedPayload.threads, undefined);

    pending.facebook[1].slot.resolve(jsonResponse(200, { ok: true, platform: 'facebook', changed: true }));
    pending.instagram[0].slot.resolve(jsonResponse(200, { ok: true, platform: 'instagram', changed: true }));
    await flushAsync();
    assert.equal(shared.storage.lastAcceptedPayload.facebook.includes('xs=xs-3'), true);
    assert.equal(shared.storage.lastAcceptedPayload.instagram, IG_HEADER);
    assert.equal(shared.storage.syncStatus.facebook.ok, true);
    assert.equal(shared.storage.syncStatus.facebook.message, 'Synced (updated)');
    assert.equal(shared.storage.syncStatus.threads.ok, false);
    assert.equal(shared.storage.syncStatus.instagram.ok, true);
    assert.equal(maxActive.facebook, 1);
    assert.equal(maxActive.threads, 1);
    assert.equal(maxActive.instagram, 1);
    assert.equal(fetchImpl.calls.length, 4);
  } finally {
    t.mock.timers.reset();
  }
});

test('sanitizes network, timeout, and non-2xx errors without caching or leaking cookie values', async () => {
  const shared = createShared();
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  let mode = 'network';
  fetchImpl.setHandler(async (url, options) => {
    const body = JSON.parse(options.body);
    if (mode === 'network') {
      if (body.platform === 'facebook') {
        throw new TypeError(`Failed to fetch ${ENDPOINT} ${body.cookies}`);
      }
      if (body.platform === 'instagram') {
        return jsonResponse(422, {
          ok: false,
          error: 'invalid_session',
          message: 'rejected 99:igsecret:1 and 99%3Aigsecret%3A1',
        });
      }
      return jsonResponse(401, {
        ok: false,
        error: 'invalid_session',
        message: `rejected Bearer SECRET cookie ${body.cookies}`,
      });
    }
    if (mode === 'html') {
      return new Response(`<html>boom ${body.cookies}</html>`, { status: 500, headers: { 'Content-Type': 'text/html' } });
    }
    if (mode === 'timeout') {
      const error = new Error(`timed out ${body.cookies}`);
      error.name = 'TimeoutError';
      throw error;
    }
    if (mode === 'created') return jsonResponse(201, { ok: true });
    if (mode === 'badjson') return new Response('not json', { status: 422 });
    if (mode === 'good') return jsonResponse(200, { ok: true, changed: false });
    throw new Error('unreachable');
  });

  await loadWorker({ chrome, fetchImpl });
  chrome.__events.onStartup.emit();
  await flushAsync();
  assert.equal(fetchImpl.calls.length, 3);
  assert.equal(shared.storage.syncStatus.facebook.ok, false);
  assert.equal(shared.storage.syncStatus.facebook.message, 'Network error: could not reach endpoint');
  assert.equal(shared.storage.syncStatus.threads.ok, false);
  assert.equal(shared.storage.syncStatus.threads.message, 'HTTP 401: rejected Bearer [redacted] cookie [redacted]');
  assert.equal(shared.storage.syncStatus.instagram.ok, false);
  assert.equal(shared.storage.syncStatus.instagram.message, 'HTTP 422: rejected [redacted] and [redacted]');
  const serializedStatus = JSON.stringify(shared.storage.syncStatus);
  for (const secret of ['SECRET', 'csrf-1', 'sid-1', 'xs-1', 'igsecret']) {
    assert.equal(serializedStatus.includes(secret), false, `status leaked ${secret}`);
  }
  assert.equal(shared.storage.lastAcceptedPayload, undefined);

  for (const call of fetchImpl.calls) {
    assert.equal(call.url, ENDPOINT);
    assert.deepEqual(call.options.headers, { 'Content-Type': 'application/json' });
    assert.deepEqual(Object.keys(call.body).sort(), ['cookies', 'platform']);
  }

  fetchImpl.calls.length = 0;
  mode = 'html';
  await chrome.runtime.sendMessage({ type: 'syncNow' });
  assert.equal(fetchImpl.calls.length, 3);
  for (const platform of ['facebook', 'threads', 'instagram']) {
    assert.equal(shared.storage.syncStatus[platform].ok, false);
    assert.equal(shared.storage.syncStatus[platform].message, 'HTTP 500');
  }
  assert.equal(shared.storage.lastAcceptedPayload, undefined);

  mode = 'created';
  const created = await chrome.runtime.sendMessage({ type: 'syncNow' });
  assert.equal(created.statuses.facebook.ok, false);
  assert.equal(created.statuses.facebook.message, 'HTTP 201');
  assert.equal(shared.storage.lastAcceptedPayload, undefined, 'only HTTP 200 may be cached');

  mode = 'badjson';
  const badjson = await chrome.runtime.sendMessage({ type: 'syncNow' });
  assert.equal(badjson.statuses.threads.ok, false);
  assert.equal(badjson.statuses.threads.message, 'HTTP 422');
  assert.equal(shared.storage.lastAcceptedPayload, undefined);

  mode = 'timeout';
  const timedOut = await chrome.runtime.sendMessage({ type: 'syncNow' });
  assert.equal(timedOut.statuses.facebook.ok, false);
  assert.equal(timedOut.statuses.facebook.message, 'Network error: request timed out');
  assert.equal(timedOut.statuses.threads.message, 'Network error: request timed out');
  assert.equal(shared.storage.lastAcceptedPayload, undefined);

  mode = 'good';
  const good = await chrome.runtime.sendMessage({ type: 'syncNow' });
  assert.equal(good.statuses.facebook.ok, true);
  assert.equal(good.statuses.facebook.message, 'Synced (unchanged)');
  assert.equal(good.statuses.threads.ok, true);
  assert.equal(good.statuses.instagram.ok, true);
  assert.deepEqual(shared.storage.lastAcceptedPayload, {
    facebook: FB_HEADER,
    threads: THREADS_HEADER,
    instagram: IG_HEADER,
  });
});

test('logged out skips POST and never caches accepted payloads', async () => {
  const shared = createShared();
  shared.cookies.facebook = fbCookies().filter((c) => c.name !== 'c_user');
  shared.cookies.threads = threadsCookies().filter((c) => c.name !== 'sessionid');
  shared.cookies.instagram = igCookies().filter((c) => c.name !== 'sessionid');
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  await loadWorker({ chrome, fetchImpl });

  chrome.__events.onStartup.emit();
  await flushAsync();
  assert.equal(fetchImpl.calls.length, 0, 'logged-out snapshots must not be posted');
  assert.equal(shared.storage.lastAcceptedPayload, undefined);
  for (const platform of ['facebook', 'threads', 'instagram']) {
    assert.equal(shared.storage.syncStatus[platform].ok, false);
    assert.match(shared.storage.syncStatus[platform].message, /Not logged in/);
    assert.equal(shared.storage.syncStatus[platform].message.includes('xs-1'), false);
    assert.equal(shared.storage.syncStatus[platform].message.includes('sid-1'), false);
    assert.equal(shared.storage.syncStatus[platform].message.includes('igsecret'), false);
  }
  assert.match(shared.storage.syncStatus.instagram.message, /Not logged in to Instagram/);

  shared.cookies.facebook = fbCookies();
  shared.cookies.threads = threadsCookies();
  shared.cookies.instagram = igCookies();
  const first = await chrome.runtime.sendMessage({ type: 'syncNow' });
  assert.equal(first.statuses.facebook.ok, true);
  assert.equal(first.statuses.threads.ok, true);
  assert.equal(first.statuses.instagram.ok, true);
  assert.equal(fetchImpl.calls.length, 3);
  assert.deepEqual(shared.storage.lastAcceptedPayload, {
    facebook: FB_HEADER,
    threads: THREADS_HEADER,
    instagram: IG_HEADER,
  });

  fetchImpl.calls.length = 0;
  shared.cookies.facebook = fbCookies().filter((c) => c.name !== 'xs');
  const loggedOutFb = await chrome.runtime.sendMessage({ type: 'syncNow' });
  assert.equal(fetchImpl.calls.length, 2, 'manual sync posts only the still-logged-in platforms');
  assert.equal(callsByPlatform(fetchImpl, 'threads').length, 1);
  assert.equal(callsByPlatform(fetchImpl, 'instagram').length, 1);
  assert.equal(callsByPlatform(fetchImpl, 'facebook').length, 0);
  assert.equal(loggedOutFb.statuses.facebook.ok, false);
  assert.match(loggedOutFb.statuses.facebook.message, /Not logged in/);
  assert.equal(loggedOutFb.statuses.threads.ok, true);
  assert.equal(loggedOutFb.statuses.instagram.ok, true);
  assert.equal(shared.storage.lastAcceptedPayload.facebook, FB_HEADER, 'logged-out snapshot must not replace the last accepted payload');
  assert.equal(shared.storage.lastAcceptedPayload.threads, THREADS_HEADER);
  assert.equal(shared.storage.lastAcceptedPayload.instagram, IG_HEADER);
  const serialized = JSON.stringify(loggedOutFb);
  for (const secret of ['c_user=42', 'xs-1', 'sessionid=sid-1', 'csrf-1', LEGACY_SECRET]) {
    assert.equal(serialized.includes(secret), false, `response leaked ${secret}`);
  }
});

test('getState and syncNow responses expose only sanitized per-platform statuses', async () => {
  const shared = createShared();
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  await loadWorker({ chrome, fetchImpl });
  chrome.__events.onStartup.emit();
  await flushAsync();

  const state = await chrome.runtime.sendMessage({ type: 'getState' });
  const synced = await chrome.runtime.sendMessage({ type: 'syncNow' });
  for (const response of [state, synced]) {
    assert.deepEqual(Object.keys(response).sort(), ['ok', 'statuses']);
    assert.equal(response.ok, true);
    assert.deepEqual(Object.keys(response.statuses).sort(), ['facebook', 'instagram', 'threads']);
    for (const platform of ['facebook', 'threads', 'instagram']) {
      assert.deepEqual(Object.keys(response.statuses[platform]).sort(), ['at', 'message', 'ok']);
      assert.equal(response.statuses[platform].ok, true);
      assert.equal(response.statuses[platform].message, 'Synced (updated)');
      assert.equal(typeof response.statuses[platform].at, 'number');
    }
    const serialized = JSON.stringify(response);
    for (const excluded of ['xs-1', 'sid-1', 'igsecret', 'c_user=42', 'sessionid=sid-1', 'lastAcceptedPayload', 'endpointUrl', 'hasToken']) {
      assert.equal(serialized.includes(excluded), false, `response exposed ${excluded}`);
    }
  }
});

test('instagram rapid volatile cookie churn, alarms, and worker restarts emit zero POSTs when sessionid is unchanged', async (t) => {
  const shared = createShared();
  const chrome = createChrome(shared);
  const fetchImpl = createFetch();
  fetchImpl.setHandler(async (url, options, call) => (
    jsonResponse(200, { ok: true, platform: call.body.platform, changed: true })
  ));
  await loadWorker({ chrome, fetchImpl });
  chrome.__events.onStartup.emit();
  await flushAsync();
  assert.equal(callsByPlatform(fetchImpl, 'instagram').length, 1);
  assert.equal(callsByPlatform(fetchImpl, 'instagram')[0].body.cookies, IG_HEADER);
  const alarmName = shared.alarmCreates[0].name;

  const restartedChrome = createChrome(shared);
  const restartedFetch = createFetch();
  restartedFetch.setHandler(async (url, options, call) => (
    jsonResponse(200, { ok: true, platform: call.body.platform, changed: true })
  ));
  await loadWorker({ chrome: restartedChrome, fetchImpl: restartedFetch });
  t.mock.timers.enable({ apis: ['setTimeout'] });
  try {
    const events = restartedChrome.__events;
    const volatileNames = ['rur', 'csrftoken', 'wd', 'dpr', 'ig_nrcb', 'ps_l', 'ps_n'];
    for (let round = 0; round < 3; round += 1) {
      for (const name of volatileNames) {
        const target = shared.cookies.instagram.find((c) => c.name === name);
        target.value = `${name}-churn-${round}`;
        events.onChanged.emit(changeEvent({ ...target }));
      }
    }
    t.mock.timers.tick(15000);
    await flushAsync();
    assert.equal(restartedFetch.calls.length, 0, 'rapid Instagram volatile churn must emit zero POSTs');

    events.onAlarm.emit({ name: alarmName });
    events.onStartup.emit();
    await flushAsync();
    assert.equal(restartedFetch.calls.length, 0, 'alarm and restart must stay no-op after Instagram volatile churn');

    // A real sessionid change on Instagram still debounces and POSTs without volatile cookies.
    const igSession = shared.cookies.instagram.find((c) => c.name === 'sessionid');
    igSession.value = '99%3Anewsecret%3A2';
    events.onChanged.emit(changeEvent({ ...igSession }));
    t.mock.timers.tick(4000);
    await flushAsync();
    assert.equal(restartedFetch.calls.length, 1);
    assert.equal(restartedFetch.calls[0].body.platform, 'instagram');
    assert.equal(restartedFetch.calls[0].body.cookies, 'ds_user_id=99; sessionid=99%3Anewsecret%3A2');
  } finally {
    t.mock.timers.reset();
  }
});
