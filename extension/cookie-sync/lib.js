// Pure helpers shared by the service worker and its zero-dependency checks.

export const PLATFORMS = Object.freeze(['facebook', 'threads', 'instagram']);

export const UI_ONLY_COOKIES = new Set(['wd', 'presence', 'dpr']);

export const FACEBOOK_VOLATILE_COOKIES = new Set([
  'wd',
  'presence',
  'dpr',
  'fr',
  'ps_l',
  'ps_n',
]);

export const THREADS_VOLATILE_COOKIES = new Set([
  'wd',
  'presence',
  'dpr',
  'ps_l',
  'ps_n',
]);

export const INSTAGRAM_VOLATILE_COOKIES = new Set([
  'rur',
  'csrftoken',
  'wd',
  'dpr',
  'ig_nrcb',
  'ps_l',
  'ps_n',
]);

export const PLATFORM_VOLATILE_COOKIES = Object.freeze({
  facebook: FACEBOOK_VOLATILE_COOKIES,
  threads: THREADS_VOLATILE_COOKIES,
  instagram: INSTAGRAM_VOLATILE_COOKIES,
});

export const REQUIRED_SESSION_COOKIES = Object.freeze({
  facebook: Object.freeze(['c_user', 'xs']),
  threads: Object.freeze(['sessionid']),
  instagram: Object.freeze(['sessionid']),
});

export const PLATFORM_DOMAINS = Object.freeze({
  facebook: Object.freeze({ root: 'facebook.com', www: 'www.facebook.com' }),
  threads: Object.freeze({ root: 'threads.com', www: 'www.threads.com' }),
  instagram: Object.freeze({ root: 'instagram.com', www: 'www.instagram.com' }),
});

export const COOKIE_SYNC_ENDPOINT = 'http://127.0.0.1:8787/cookie-sync';

export function platformForDomain(domain) {
  if (typeof domain !== 'string' || !domain) return null;
  const bare = domain.toLowerCase().replace(/^\./, '');
  for (const platform of PLATFORMS) {
    const { root, www } = PLATFORM_DOMAINS[platform];
    if (bare === root || bare === www) return platform;
  }
  return null;
}

function isVolatileCookie(platform, name) {
  const excluded = PLATFORM_VOLATILE_COOKIES[platform];
  return Boolean(excluded && excluded.has(name));
}

export function cookieChangePlatform(cookie) {
  if (!cookie || typeof cookie !== 'object') return null;
  if (typeof cookie.name !== 'string' || !cookie.name) return null;
  if (cookie.path !== '/' || cookie.storeId !== '0') return null;
  const platform = platformForDomain(cookie.domain);
  if (!platform || isVolatileCookie(platform, cookie.name)) return null;
  return platform;
}

// Lower rank wins: root domain before www, then host-only before leading-dot.
function isPreferred(candidate, current) {
  if (candidate.rank !== current.rank) return candidate.rank < current.rank;
  if (candidate.dotted !== current.dotted) return candidate.dotted < current.dotted;
  return candidate.value < current.value;
}

export function collectPlatformCookies(platform, cookies, nowMs = Date.now()) {
  const domains = PLATFORM_DOMAINS[platform];
  if (!domains) throw new Error('Unsupported platform');
  const nowSeconds = nowMs / 1000;
  const chosen = new Map();

  for (const cookie of Array.isArray(cookies) ? cookies : []) {
    if (!cookie || typeof cookie.name !== 'string' || cookie.name === '') continue;
    if (isVolatileCookie(platform, cookie.name)) continue;
    if (cookie.path !== '/' || cookie.storeId !== '0') continue;
    if (cookie.expirationDate != null && !(cookie.expirationDate > nowSeconds)) continue;
    if (typeof cookie.domain !== 'string') continue;

    const raw = cookie.domain.toLowerCase();
    const bare = raw.startsWith('.') ? raw.slice(1) : raw;
    let rank;
    if (bare === domains.root) rank = 0;
    else if (bare === domains.www) rank = 1;
    else continue;

    const candidate = {
      name: cookie.name,
      value: cookie.value == null ? '' : String(cookie.value),
      rank,
      dotted: raw.startsWith('.') ? 1 : 0,
    };
    const current = chosen.get(cookie.name);
    if (!current || isPreferred(candidate, current)) chosen.set(cookie.name, candidate);
  }

  const list = Array.from(chosen.values()).sort((a, b) => (
    a.name < b.name ? -1 : a.name > b.name ? 1 : 0
  ));
  const header = list.map(({ name, value }) => `${name}=${value}`).join('; ');
  const byName = new Map(list.map(({ name, value }) => [name, value]));
  const loggedIn = REQUIRED_SESSION_COOKIES[platform].every((name) => (byName.get(name) || '') !== '');
  return { header, loggedIn };
}

export function isSameAcceptedPayload(platform, header, lastAcceptedPayload) {
  if (!header || !lastAcceptedPayload || typeof lastAcceptedPayload !== 'object') return false;
  return typeof lastAcceptedPayload[platform] === 'string' && lastAcceptedPayload[platform] === header;
}

export function sanitizeErrorDetail(text, maxLength = 160) {
  if (typeof text !== 'string') return '';
  const cleaned = text
    .replace(/[\u0000-\u001f\u007f]+/g, ' ')
    .replace(/\bBearer\s+\S+/gi, 'Bearer [redacted]')
    .replace(/\s+/g, ' ')
    .trim();
  return cleaned.length > maxLength ? `${cleaned.slice(0, maxLength - 3)}...` : cleaned;
}

function safeDecodeURIComponent(value) {
  try {
    return decodeURIComponent(value);
  } catch {
    return null;
  }
}

function redactCookieHeader(text, cookieHeader) {
  if (typeof text !== 'string' || typeof cookieHeader !== 'string' || !cookieHeader) return text;
  const tokens = new Set([cookieHeader]);
  const decodedHeader = safeDecodeURIComponent(cookieHeader);
  if (decodedHeader) tokens.add(decodedHeader);
  for (const pair of cookieHeader.split('; ')) {
    if (!pair) continue;
    tokens.add(pair);
    const separator = pair.indexOf('=');
    const name = separator >= 0 ? pair.slice(0, separator) : '';
    const value = separator >= 0 ? pair.slice(separator + 1) : '';
    const decodedValue = value ? safeDecodeURIComponent(value) : null;
    if (name && decodedValue && decodedValue !== value) {
      tokens.add(`${name}=${decodedValue}`);
    }
    if (value.length >= 4) {
      tokens.add(value);
      if (decodedValue && decodedValue.length >= 4) {
        tokens.add(decodedValue);
      }
      const encodedValue = encodeURIComponent(value);
      if (encodedValue && encodedValue.length >= 4) {
        tokens.add(encodedValue);
      }
      if (name && encodedValue && encodedValue !== value) {
        tokens.add(`${name}=${encodedValue}`);
      }
    }
  }
  let cleaned = text;
  for (const token of [...tokens].filter(Boolean).sort((a, b) => b.length - a.length)) {
    cleaned = cleaned.split(token).join('[redacted]');
  }
  return cleaned;
}

export function describeHttpError(status, body, cookieHeader = '') {
  const candidates = [];
  if (body && typeof body === 'object') {
    candidates.push(body.message);
    candidates.push(typeof body.error === 'string' ? body.error : body.error && body.error.message);
    candidates.push(body.detail);
  }
  const raw = candidates.find((value) => typeof value === 'string' && value.trim() !== '');
  const detail = sanitizeErrorDetail(redactCookieHeader(raw || '', cookieHeader));
  return detail ? `HTTP ${status}: ${detail}` : `HTTP ${status}`;
}
