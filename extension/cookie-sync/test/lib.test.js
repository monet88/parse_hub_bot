import test from 'node:test';
import assert from 'node:assert/strict';

import * as lib from '../lib.js';
import {
  COOKIE_SYNC_ENDPOINT,
  collectPlatformCookies,
  isSameAcceptedPayload,
  cookieChangePlatform,
  platformForDomain,
  sanitizeErrorDetail,
  describeHttpError,
} from '../lib.js';

const NOW = 1_700_000_000_000;
const NOW_SECONDS = NOW / 1000;

function cookie(overrides = {}) {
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

test('exports the fixed loopback endpoint and no endpoint/token configuration helpers', () => {
  assert.equal(COOKIE_SYNC_ENDPOINT, 'http://127.0.0.1:8787/cookie-sync');
  assert.equal('normalizeEndpoint' in lib, false);
  assert.equal('redactSecret' in lib, false);
});

test('collects only root/www root-path default-store live cookies, excludes UI cookies, sorts header', () => {
  const cookies = [
    cookie({ name: 'xs', value: 'xs-root', domain: '.facebook.com', httpOnly: true }),
    cookie({ name: 'c_user', value: '42', domain: '.facebook.com' }),
    cookie({ name: 'datr', value: 'd1', domain: '.facebook.com' }),
    cookie({ name: 'sb', value: 'root-sb', domain: '.facebook.com' }),
    cookie({ name: 'sb', value: 'www-sb', domain: 'www.facebook.com' }),
    cookie({ name: 'fr', value: 'root-fr', domain: '.facebook.com' }),
    cookie({ name: 'ps_l', value: 'fb-psl', domain: '.facebook.com' }),
    cookie({ name: 'ps_n', value: 'fb-psn', domain: '.facebook.com' }),
    cookie({ name: 'wd', value: 'ui-wd', domain: '.facebook.com' }),
    cookie({ name: 'presence', value: 'ui-presence', domain: '.facebook.com' }),
    cookie({ name: 'dpr', value: 'ui-dpr', domain: 'www.facebook.com' }),
    cookie({ name: 'sessionid', value: 'threads-session', domain: '.threads.com' }),
    cookie({ name: 'xs', value: 'threads-xs', domain: '.threads.com' }),
  ];

  const facebook = collectPlatformCookies('facebook', cookies, NOW);
  assert.equal(facebook.loggedIn, true);
  assert.equal(facebook.header, 'c_user=42; datr=d1; sb=root-sb; xs=xs-root');
  for (const leaked of ['wd', 'presence', 'dpr', 'root-fr', 'fb-psl', 'fb-psn', 'sessionid', 'threads-session', 'www-sb']) {
    assert.equal(facebook.header.includes(leaked), false, `facebook header leaked ${leaked}`);
  }

  const threads = collectPlatformCookies('threads', cookies, NOW);
  assert.equal(threads.loggedIn, true);
  assert.equal(threads.header, 'sessionid=threads-session; xs=threads-xs');
  assert.equal(threads.header.includes('c_user'), false);
  assert.equal(threads.header.includes('fr='), false);
});

test('filters subdomains, subpaths, other stores, expired cookies; keeps session and HttpOnly cookies', () => {
  const cookies = [
    cookie({ name: 'c_user', value: 'u1', domain: '.facebook.com', expirationDate: undefined }),
    cookie({ name: 'xs', value: 'x2', domain: '.facebook.com', httpOnly: true, expirationDate: NOW_SECONDS + 60 }),
    cookie({ name: 'fr', value: 'subpath', domain: '.facebook.com', path: '/login' }),
    cookie({ name: 'datr', value: 'other-store', domain: '.facebook.com', storeId: '1' }),
    cookie({ name: 'sb', value: 'expired', domain: '.facebook.com', expirationDate: NOW_SECONDS - 1 }),
    cookie({ name: 'm', value: 'boundary-expired', domain: '.facebook.com', expirationDate: NOW_SECONDS }),
    cookie({ name: 'other', value: 'future', domain: '.facebook.com', expirationDate: NOW_SECONDS + 1 }),
    cookie({ name: 'm_sub', value: 'no', domain: '.m.facebook.com' }),
    cookie({ name: 'web_sub', value: 'no', domain: 'web.facebook.com' }),
    cookie({ name: 'evil', value: 'no', domain: '.facebook.com.evil.test' }),
    cookie({ name: 'suffix_evil', value: 'no', domain: 'notfacebook.com' }),
    cookie({ name: 'double_dot', value: 'no', domain: '..facebook.com' }),
    cookie({ name: 'raw_root', value: 'rr', domain: 'facebook.com' }),
    cookie({ name: 'raw_www', value: 'rw', domain: 'www.facebook.com' }),
    cookie({ name: 'dot_www', value: 'dw', domain: '.www.facebook.com' }),
  ];

  const { header, loggedIn } = collectPlatformCookies('facebook', cookies, NOW);
  assert.equal(loggedIn, true);
  assert.equal(header, 'c_user=u1; dot_www=dw; other=future; raw_root=rr; raw_www=rw; xs=x2');
  for (const excluded of ['subpath', 'other-store', 'expired', 'boundary-expired', 'no', 'm_sub', 'web_sub']) {
    assert.equal(header.includes(excluded), false, `unexpected cookie value ${excluded}`);
  }
});

test('root domain always wins over www and raw leading-dot forms have a deterministic tie-break', () => {
  const rootDotOverWww = collectPlatformCookies('facebook', [
    cookie({ name: 'sb', value: 'www-plain', domain: 'www.facebook.com' }),
    cookie({ name: 'sb', value: 'www-dot', domain: '.www.facebook.com' }),
    cookie({ name: 'sb', value: 'root-dot', domain: '.facebook.com' }),
  ], NOW);
  assert.equal(rootDotOverWww.header, 'sb=root-dot');

  const wwwForms = collectPlatformCookies('facebook', [
    cookie({ name: 'sb', value: 'www-dot', domain: '.www.facebook.com' }),
    cookie({ name: 'sb', value: 'www-plain', domain: 'www.facebook.com' }),
  ], NOW);
  assert.equal(wwwForms.header, 'sb=www-plain');

  const rootForms = collectPlatformCookies('facebook', [
    cookie({ name: 'sb', value: 'root-dot', domain: '.facebook.com' }),
    cookie({ name: 'sb', value: 'root-plain', domain: 'facebook.com' }),
  ], NOW);
  assert.equal(rootForms.header, 'sb=root-plain');

  const threadsRootOverWww = collectPlatformCookies('threads', [
    cookie({ name: 'sessionid', value: 'www', domain: 'www.threads.com' }),
    cookie({ name: 'sessionid', value: 'root', domain: '.threads.com' }),
  ], NOW);
  assert.equal(threadsRootOverWww.header, 'sessionid=root');

  const threadsAllForms = collectPlatformCookies('threads', [
    cookie({ name: 'a', value: 'root-plain', domain: 'threads.com' }),
    cookie({ name: 'b', value: 'www-dot', domain: '.www.threads.com' }),
    cookie({ name: 'c', value: 'www-plain', domain: 'www.threads.com' }),
    cookie({ name: 'd', value: 'sub', domain: '.m.threads.com' }),
  ], NOW);
  assert.equal(threadsAllForms.header, 'a=root-plain; b=www-dot; c=www-plain');
  assert.equal(threadsAllForms.loggedIn, false);
});

test('loggedIn requires the platform session cookies with non-empty values', () => {
  const fbBase = [
    cookie({ name: 'c_user', value: '42', domain: '.facebook.com' }),
    cookie({ name: 'fr', value: 'fr-1', domain: '.facebook.com' }),
  ];

  assert.equal(collectPlatformCookies('facebook', fbBase, NOW).loggedIn, false);
  assert.equal(collectPlatformCookies('facebook', [...fbBase, cookie({ name: 'xs', value: '', domain: '.facebook.com' })], NOW).loggedIn, false);
  assert.equal(collectPlatformCookies('facebook', [...fbBase, cookie({ name: 'xs', value: 'x', domain: '.facebook.com' })], NOW).loggedIn, true);
  assert.equal(collectPlatformCookies('facebook', [cookie({ name: 'xs', value: 'x', domain: '.facebook.com' })], NOW).loggedIn, false);
  assert.equal(collectPlatformCookies('facebook', [cookie({ name: 'xs', value: 'x', domain: '.facebook.com' }), cookie({ name: 'c_user', value: '42', domain: '.m.facebook.com' })], NOW).loggedIn, false);
  assert.equal(collectPlatformCookies('facebook', [cookie({ name: 'c_user', value: '42', domain: 'www.facebook.com' }), cookie({ name: 'xs', value: 'x', domain: 'www.facebook.com' })], NOW).loggedIn, true);

  assert.equal(collectPlatformCookies('threads', [cookie({ name: 'sessionid', value: '', domain: '.threads.com' })], NOW).loggedIn, false);
  assert.equal(collectPlatformCookies('threads', [cookie({ name: 'csrftoken', value: 'c', domain: '.threads.com' })], NOW).loggedIn, false);
  assert.equal(collectPlatformCookies('threads', [cookie({ name: 'sessionid', value: 's', domain: '.threads.com' })], NOW).loggedIn, true);
  assert.equal(collectPlatformCookies('threads', [cookie({ name: 'sessionid', value: 's', domain: '.threads.com' }), cookie({ name: 'c_user', value: '42', domain: '.facebook.com' })], NOW).header, 'sessionid=s');

  assert.equal(collectPlatformCookies('instagram', [cookie({ name: 'sessionid', value: '', domain: '.instagram.com' })], NOW).loggedIn, false);
  assert.equal(collectPlatformCookies('instagram', [cookie({ name: 'ds_user_id', value: '123456', domain: '.instagram.com' })], NOW).loggedIn, false);
  assert.equal(collectPlatformCookies('instagram', [cookie({ name: 'sessionid', value: 'ig-sid', domain: '.instagram.com' })], NOW).loggedIn, true);
  assert.equal(collectPlatformCookies('instagram', [cookie({ name: 'sessionid', value: 'ig-sid', domain: 'www.instagram.com' })], NOW).loggedIn, true);
  assert.equal(collectPlatformCookies('instagram', [cookie({ name: 'sessionid', value: 'ig-sid', domain: 'i.instagram.com' })], NOW).loggedIn, false);
  assert.equal(
    collectPlatformCookies('instagram', [
      cookie({ name: 'sessionid', value: 'ig-sid', domain: '.instagram.com' }),
      cookie({ name: 'ds_user_id', value: '123456', domain: 'www.instagram.com' }),
      cookie({ name: 'c_user', value: '42', domain: '.facebook.com' }),
    ], NOW).header,
    'ds_user_id=123456; sessionid=ig-sid',
  );
});

test('header order is deterministic code-unit order, not locale order', () => {
  const { header } = collectPlatformCookies('facebook', [
    cookie({ name: 'xs', value: '4' }),
    cookie({ name: 'a', value: '3' }),
    cookie({ name: 'A', value: '2' }),
    cookie({ name: 'Z', value: '1' }),
    cookie({ name: 'sb', value: '5' }),
  ], NOW);
  assert.equal(header, 'A=2; Z=1; a=3; sb=5; xs=4');
});

test('UI-only and Instagram volatile non-session cookies never contribute to payload or logged-in state', () => {
  const uiOnly = [
    cookie({ name: 'wd', value: 'window-size' }),
    cookie({ name: 'presence', value: 'active' }),
    cookie({ name: 'dpr', value: '2' }),
  ];
  const fbVolatile = ['wd', 'presence', 'dpr', 'fr', 'ps_l', 'ps_n'].map((name) => (
    cookie({ name, value: `${name}-val`, domain: '.facebook.com' })
  ));
  assert.deepEqual(collectPlatformCookies('facebook', fbVolatile, NOW), { header: '', loggedIn: false });
  const threadsVolatile = ['wd', 'presence', 'dpr', 'ps_l', 'ps_n'].map((name) => (
    cookie({ name, value: `${name}-val`, domain: '.threads.com' })
  ));
  assert.deepEqual(collectPlatformCookies('threads', threadsVolatile, NOW), { header: '', loggedIn: false });

  const igVolatile = ['rur', 'csrftoken', 'wd', 'dpr', 'ig_nrcb', 'ps_l', 'ps_n'].map((name) => (
    cookie({ name, value: `${name}-val`, domain: '.instagram.com' })
  ));
  assert.deepEqual(collectPlatformCookies('instagram', igVolatile, NOW), { header: '', loggedIn: false });

  const igWithSession = collectPlatformCookies('instagram', [
    ...igVolatile,
    cookie({ name: 'sessionid', value: '123%3Asecret%3A1', domain: '.instagram.com', httpOnly: true }),
    cookie({ name: 'ds_user_id', value: '123', domain: '.instagram.com' }),
  ], NOW);
  assert.deepEqual(igWithSession, {
    header: 'ds_user_id=123; sessionid=123%3Asecret%3A1',
    loggedIn: true,
  });

  // Threads still keeps csrftoken intact.
  const threadsWithCsrf = collectPlatformCookies('threads', [
    cookie({ name: 'sessionid', value: 't-sid', domain: '.threads.com' }),
    cookie({ name: 'csrftoken', value: 't-csrf', domain: '.threads.com' }),
    cookie({ name: 'wd', value: 't-wd', domain: '.threads.com' }),
  ], NOW);
  assert.deepEqual(threadsWithCsrf, {
    header: 'csrftoken=t-csrf; sessionid=t-sid',
    loggedIn: true,
  });
});

test('platformForDomain and cookieChangePlatform match only root/www root-path default-store non-UI cookies', () => {
  assert.equal(platformForDomain('.facebook.com'), 'facebook');
  assert.equal(platformForDomain('facebook.com'), 'facebook');
  assert.equal(platformForDomain('www.facebook.com'), 'facebook');
  assert.equal(platformForDomain('.www.facebook.com'), 'facebook');
  assert.equal(platformForDomain('.threads.com'), 'threads');
  assert.equal(platformForDomain('www.threads.com'), 'threads');
  assert.equal(platformForDomain('.instagram.com'), 'instagram');
  assert.equal(platformForDomain('instagram.com'), 'instagram');
  assert.equal(platformForDomain('www.instagram.com'), 'instagram');
  assert.equal(platformForDomain('.www.instagram.com'), 'instagram');
  assert.equal(platformForDomain('.i.instagram.com'), null);
  assert.equal(platformForDomain('m.instagram.com'), null);
  assert.equal(platformForDomain('instagram.com.evil.test'), null);
  assert.equal(platformForDomain('notinstagram.com'), null);
  assert.equal(platformForDomain('.m.facebook.com'), null);
  assert.equal(platformForDomain('m.facebook.com'), null);
  assert.equal(platformForDomain('facebook.com.evil.test'), null);
  assert.equal(platformForDomain(''), null);
  assert.equal(platformForDomain(null), null);

  for (const name of ['wd', 'presence', 'dpr', 'fr', 'ps_l', 'ps_n']) {
    assert.equal(cookieChangePlatform(cookie({ name })), null, `${name} change must be ignored`);
  }
  for (const name of ['wd', 'presence', 'dpr', 'ps_l', 'ps_n']) {
    assert.equal(
      cookieChangePlatform(cookie({ name, domain: '.threads.com' })),
      null,
      `threads ${name} change must be ignored`,
    );
  }
  for (const name of ['rur', 'csrftoken', 'wd', 'dpr', 'ig_nrcb', 'ps_l', 'ps_n']) {
    assert.equal(
      cookieChangePlatform(cookie({ name, domain: '.instagram.com' })),
      null,
      `instagram ${name} change must be ignored`,
    );
    assert.equal(
      cookieChangePlatform(cookie({ name, domain: 'www.instagram.com' })),
      null,
      `www.instagram.com ${name} change must be ignored`,
    );
  }
  assert.equal(cookieChangePlatform(cookie({ name: 'xs' })), 'facebook');
  assert.equal(cookieChangePlatform(cookie({ name: 'sessionid', domain: 'www.threads.com' })), 'threads');
  assert.equal(cookieChangePlatform(cookie({ name: 'csrftoken', domain: '.threads.com' })), 'threads');
  assert.equal(cookieChangePlatform(cookie({ name: 'sessionid', domain: '.instagram.com' })), 'instagram');
  assert.equal(cookieChangePlatform(cookie({ name: 'sessionid', domain: 'www.instagram.com' })), 'instagram');
  assert.equal(cookieChangePlatform(cookie({ name: 'sessionid', domain: '.i.instagram.com' })), null);
  assert.equal(cookieChangePlatform(cookie({ name: 'xs', domain: '.m.facebook.com' })), null);
  assert.equal(cookieChangePlatform(cookie({ name: 'xs', path: '/login' })), null);
  assert.equal(cookieChangePlatform(cookie({ name: 'xs', storeId: '1' })), null);
  assert.equal(cookieChangePlatform(cookie({ name: 'xs', domain: '127.0.0.1' })), null);
  assert.equal(cookieChangePlatform(null), null);
  assert.equal(cookieChangePlatform(undefined), null);
});

test('isSameAcceptedPayload compares the exact normalized header per platform', () => {
  assert.equal(isSameAcceptedPayload('facebook', 'a=1; b=2', { facebook: 'a=1; b=2' }), true);
  assert.equal(isSameAcceptedPayload('facebook', 'a=1; b=3', { facebook: 'a=1; b=2' }), false);
  assert.equal(isSameAcceptedPayload('threads', 'a=1; b=2', { facebook: 'a=1; b=2' }), false);
  assert.equal(isSameAcceptedPayload('facebook', 'a=1; b=2', null), false);
  assert.equal(isSameAcceptedPayload('facebook', 'a=1; b=2', {}), false);
  assert.equal(isSameAcceptedPayload('facebook', 'a=1; b=2', { facebook: 'a=1; b=2 ' }), false);
  assert.equal(isSameAcceptedPayload('facebook', 'a=1', { facebook: 42 }), false);
});

test('error sanitization strips control characters, redacts bearer values, and bounds length', () => {
  assert.equal(sanitizeErrorDetail(' bad\n token Bearer abc.def\tend  '), 'bad token Bearer [redacted] end');
  assert.equal(sanitizeErrorDetail('x'.repeat(300)).length <= 160, true);
  assert.equal(sanitizeErrorDetail(42), '');
  assert.equal(sanitizeErrorDetail(null), '');

  assert.equal(describeHttpError(401, { ok: false, error: 'invalid_token' }), 'HTTP 401: invalid_token');
  assert.equal(describeHttpError(422, { ok: false, message: 'Candidate cookie was rejected' }), 'HTTP 422: Candidate cookie was rejected');
  assert.equal(describeHttpError(503, null), 'HTTP 503');
  assert.equal(describeHttpError(500, { ok: false, error: { message: 'backend exploded\nBearer SECRET' } }), 'HTTP 500: backend exploded Bearer [redacted]');
  assert.equal(describeHttpError(400, { ok: false, detail: 'bad\nrequest' }), 'HTTP 400: bad request');
  assert.equal(
    describeHttpError(500, { message: 'echo c_user=42; xs=xs-1' }, 'c_user=42; xs=xs-1'),
    'HTTP 500: echo [redacted]',
  );
  assert.equal(
    describeHttpError(401, { message: 'bad xs value xs-1 and fr-1' }, 'fr=fr-1; xs=xs-1'),
    'HTTP 401: bad xs value [redacted] and [redacted]',
  );
  assert.equal(
    describeHttpError(
      500,
      { message: 'echo ds_user_id=123456; sessionid=123456%3Asupersecret%3Ashard' },
      'ds_user_id=123456; sessionid=123456%3Asupersecret%3Ashard',
    ),
    'HTTP 500: echo [redacted]',
  );
  // Percent-decoded (:) form of a raw (%3A) sessionid is redacted.
  assert.equal(
    describeHttpError(
      422,
      { message: 'rejected 123456:supersecret:shard and sessionid=123456:supersecret:shard' },
      'ds_user_id=123456; sessionid=123456%3Asupersecret%3Ashard',
    ),
    'HTTP 422: rejected [redacted] and [redacted]',
  );
  // Percent-encoded (%3A) form of a raw (:) sessionid is redacted when raw value length >= 4.
  assert.equal(
    describeHttpError(
      422,
      { message: 'rejected 123456%3Asupersecret%3Ashard and sessionid=123456%3Asupersecret%3Ashard' },
      'ds_user_id=123456; sessionid=123456:supersecret:shard',
    ),
    'HTTP 422: rejected [redacted] and [redacted]',
  );
  // Short raw values (< 4 chars) do not trigger standalone encodeURIComponent over-redaction.
  assert.equal(
    describeHttpError(
      422,
      { message: 'code %3A%3A failed' },
      'short=::; sessionid=123456%3Asupersecret%3Ashard',
    ),
    'HTTP 422: code %3A%3A failed',
  );
  // Malformed percent sequences in cookie values never throw and still redact raw value.
  assert.equal(
    describeHttpError(
      500,
      { message: 'bad 100%ZZsecret value' },
      'sessionid=100%ZZsecret',
    ),
    'HTTP 500: bad [redacted] value',
  );
});
