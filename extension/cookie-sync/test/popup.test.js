import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const NOW = 1_700_000_000_000;

function createElement(id) {
  const listeners = new Map();
  return {
    id,
    textContent: '',
    disabled: false,
    dataset: {},
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    async dispatch(type, event = {}) {
      for (const fn of listeners.get(type) || []) {
        await fn({ preventDefault() {}, ...event });
      }
    },
  };
}

function createPopupChrome(responses) {
  const ids = [
    'message', 'sync-now',
    'status-facebook', 'facebook-time', 'facebook-result',
    'status-threads', 'threads-time', 'threads-result',
    'status-instagram', 'instagram-time', 'instagram-result',
  ];
  const elements = Object.fromEntries(ids.map((id) => [id, createElement(id)]));
  const sent = [];
  const storageListeners = [];
  const chrome = {
    runtime: {
      async sendMessage(message) {
        sent.push(structuredClone(message));
        const next = responses.shift();
        if (next instanceof Error) throw next;
        return await (typeof next === 'function' ? next(message) : next);
      },
    },
    storage: {
      onChanged: {
        addListener(fn) {
          storageListeners.push(fn);
        },
      },
      emitChanged(changes = {}) {
        return storageListeners.map((fn) => fn(changes, 'local'));
      },
    },
  };
  const document = {
    getElementById(id) {
      return elements[id] || null;
    },
  };
  return { chrome, document, elements, sent, storageListeners };
}

let importSeq = 0;
async function loadPopup({ chrome, document }) {
  globalThis.chrome = chrome;
  globalThis.document = document;
  await import(`../popup.js?case=${++importSeq}`);
  await flushAsync();
}

async function flushAsync() {
  for (let i = 0; i < 8; i += 1) {
    await Promise.resolve();
    await new Promise((resolve) => setImmediate(resolve));
  }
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

function state({
  facebook = { ok: true, message: 'Synced (updated)', at: NOW },
  threads = { ok: false, message: 'HTTP 503: validation_unavailable', at: NOW + 1000 },
  instagram = { ok: true, message: 'Synced (unchanged)', at: NOW + 1500 },
  ...rest
} = {}) {
  return {
    ok: true,
    statuses: { facebook, threads, instagram },
    ...rest,
  };
}

test('popup markup is tokenless and exposes only Sync now plus last-sync status rows', () => {
  const html = readFileSync(join(ROOT, 'popup.html'), 'utf8');
  assert.match(html, /<h1>Cookie sync<\/h1>/);
  assert.match(html, /<p class="sub">/);
  assert.equal(/<form\b|<input\b|<label\b/i.test(html), false);
  assert.equal((html.match(/<button\b/gi) || []).length, 1);
  assert.match(html, /<button id="sync-now" type="button" class="primary">Sync now<\/button>/);
  for (const id of [
    'message',
    'status-facebook', 'facebook-time', 'facebook-result',
    'status-threads', 'threads-time', 'threads-result',
    'status-instagram', 'instagram-time', 'instagram-result',
  ]) {
    assert.equal(html.includes(`id="${id}"`), true, `missing #${id}`);
  }
  const lower = html.toLowerCase();
  for (const removed of ['endpoint', 'token', 'save settings', 'clear token']) {
    assert.equal(lower.includes(removed), false, `popup markup still mentions ${removed}`);
  }
});

test('popup refreshes via background, delegates Sync now, and renders only statuses', async () => {
  const pending = deferred();
  const mock = createPopupChrome([
    state({
      token: 'must-not-be-rendered',
      endpointUrl: 'http://127.0.0.1:9999',
    }),
    pending.promise,
    state({
      facebook: { ok: true, message: 'Synced (unchanged)', at: NOW + 2000 },
      threads: { ok: false, message: 'Network error: could not reach endpoint', at: NOW + 3000 },
      instagram: { ok: false, message: 'Not logged in to Instagram: missing session cookies', at: NOW + 3500 },
    }),
  ]);
  const originalFetch = globalThis.fetch;
  let fetchCalls = 0;
  globalThis.fetch = async () => {
    fetchCalls += 1;
    throw new Error('popup must not use fetch');
  };
  try {
    await loadPopup(mock);
    const els = mock.elements;
    assert.equal(mock.storageListeners.length, 1);
    assert.equal('local' in mock.chrome.storage, false, 'popup must not touch storage credentials');
    assert.deepEqual(mock.sent, [{ type: 'getState' }]);
    assert.equal(els['facebook-result'].textContent, 'Synced (updated)');
    assert.equal(els['threads-result'].textContent, 'HTTP 503: validation_unavailable');
    assert.equal(els['instagram-result'].textContent, 'Synced (unchanged)');
    assert.match(els['facebook-time'].textContent, /\d/);
    assert.notEqual(els['threads-time'].textContent, 'Never');
    assert.notEqual(els['instagram-time'].textContent, 'Never');
    assert.equal(els['status-facebook'].dataset.ok, 'true');
    assert.equal(els['status-threads'].dataset.ok, 'false');
    assert.equal(els['status-instagram'].dataset.ok, 'true');
    assert.equal(els.message.textContent, '');
    assert.equal(fetchCalls, 0);

    mock.sent.length = 0;
    const click = els['sync-now'].dispatch('click');
    await flushAsync();
    assert.deepEqual(mock.sent, [{ type: 'syncNow' }]);
    assert.equal(els['sync-now'].disabled, true);
    assert.equal(els.message.textContent, 'Syncing...');
    assert.equal(els.message.dataset.error, 'false');

    pending.resolve(state({
      facebook: { ok: true, message: 'Synced (unchanged)', at: NOW + 2000 },
      threads: { ok: true, message: 'Synced (updated)', at: NOW + 3000 },
      instagram: { ok: true, message: 'Synced (updated)', at: NOW + 3200 },
    }));
    await click;
    assert.equal(els['sync-now'].disabled, false);
    assert.equal(els.message.textContent, '');
    assert.equal(els['facebook-result'].textContent, 'Synced (unchanged)');
    assert.equal(els['threads-result'].textContent, 'Synced (updated)');
    assert.equal(els['instagram-result'].textContent, 'Synced (updated)');
    assert.equal(els['status-threads'].dataset.ok, 'true');
    assert.equal(els['status-instagram'].dataset.ok, 'true');
    assert.equal(fetchCalls, 0);

    mock.chrome.storage.emitChanged({ syncStatus: {} });
    await flushAsync();
    assert.deepEqual(mock.sent[mock.sent.length - 1], { type: 'getState' });
    assert.equal(els['threads-result'].textContent, 'Network error: could not reach endpoint');
    assert.equal(els['instagram-result'].textContent, 'Not logged in to Instagram: missing session cookies');
    assert.equal(els['status-instagram'].dataset.ok, 'false');
    assert.match(els['threads-time'].textContent, /\d/);
    assert.equal(fetchCalls, 0);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('popup reports background failures and re-enables Sync now', async () => {
  const initialError = createPopupChrome([new Error('offline')]);
  await loadPopup(initialError);
  assert.equal(initialError.elements.message.textContent, 'Extension background is unavailable');
  assert.equal(initialError.elements.message.dataset.error, 'true');
  assert.equal(initialError.elements['sync-now'].disabled, false);

  const mock = createPopupChrome([
    state(),
    { ok: false, error: 'Unexpected extension error' },
    new Error('port closed'),
  ]);
  await loadPopup(mock);
  const els = mock.elements;
  mock.sent.length = 0;

  await els['sync-now'].dispatch('click');
  assert.deepEqual(mock.sent.shift(), { type: 'syncNow' });
  assert.equal(els.message.textContent, 'Unexpected extension error');
  assert.equal(els.message.dataset.error, 'true');
  assert.equal(els['sync-now'].disabled, false);

  await els['sync-now'].dispatch('click');
  assert.deepEqual(mock.sent.shift(), { type: 'syncNow' });
  assert.equal(els.message.textContent, 'Extension background is unavailable');
  assert.equal(els.message.dataset.error, 'true');
  assert.equal(els['sync-now'].disabled, false);
  assert.equal(mock.sent.length, 0);
});
