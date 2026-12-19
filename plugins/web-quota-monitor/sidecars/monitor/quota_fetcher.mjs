/**
 * Upstream quota fetching, loopback HTTP client, GraphQL usage parsing,
 * and /usage HTML preload fallback for web-quota-monitor.
 */
import http from 'node:http';
import { readAdminToken, readPoolAccountsFromDb } from './quota_paths.mjs';
import { BROKEN_QUERY_COOLDOWN_MS, QUOTA_TIMEOUT_MS } from './quota_rate_limit.mjs';
import { detectTierGroup } from './quota_snapshot.mjs';

const USAGE_GRAPHQL_QUERY = '2/5lDNmBrHIZkSoin7wYb4bP/STTnKMgWgTsrorauoKeg=';
const USAGE_GRAPHQL_VARIABLES = Object.freeze({
  g1Request: {
    entrypoints: [
      'GEMINI_USAGE_SETTINGS_UPGRADE_BANNER',
      'GEMINI_USAGE_SETTINGS_AI_CREDITS_UPSELL_CARD',
      'GEMINI_USAGE_SETTINGS_UPGRADE_AND_CREDITS_BANNER',
    ],
  },
  workspaceRequest: {
    recommendationsForSurfaceRequests: [{
      recommendationSurface: { rpOnramp: 'GEMINI_CHAT_USAGE_LIMITS_UPSELL', version: '1' },
      maxRecommendationCount: 1,
    }],
  },
});
const GRAPHQL_CLIENT_HEADERS = Object.freeze({
  'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36',
  'Accept-Language': 'en-US,en;q=0.9',
  'Sec-CH-UA': '"Chromium";v="146", "Google Chrome";v="146", "Not?A_Brand";v="24"',
  'Sec-CH-UA-Mobile': '?0',
  'Sec-CH-UA-Platform': '"Windows"',
});
const PROXY_ENV_KEYS = ['HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy', 'ALL_PROXY', 'all_proxy'];
const GRAPHQL_POOL_MAP = Object.freeze({
  GXU_FIVE_HOURLY: { window: '5h', kind: 1 },
  GXU_WEEKLY: { window: 'weekly', kind: 2 },
  OVERAGE_CREDITS: { window: 'overage_credits', kind: 6 },
});

export function geminiBaseUrl(authuser) {
  const idx = Number(authuser || 0);
  return idx > 0 ? `https://gemini.google.com/u/${idx}` : 'https://gemini.google.com';
}

export function brokenQueryCacheKey(account) {
  return `${Number(account?.id ?? 0)}/${Number(account?.authuser ?? 0)}`;
}

export function isGraphqlSchemaOrQueryError(errOrMsg) {
  if (!errOrMsg) return false;
  if (typeof errOrMsg === 'object') {
    if (errOrMsg.code === 'USAGE_QUERY_INVALID') return true;
    if (errOrMsg.status === 404) return true;
  }
  const msg = String(typeof errOrMsg === 'object' ? (errOrMsg.message || '') : errOrMsg).toLowerCase();
  return msg.includes('validation_error')
    || msg.includes('usage_query_invalid')
    || msg.includes('persisted')
    || msg.includes('query_signature')
    || msg.includes('unknown field')
    || msg.includes('cannot query field')
    || msg.includes('schema')
    || msg.includes('getusageinfo');
}

export function parseGraphqlUsage(text) {
  const raw = String(text || '');
  const start = raw.indexOf('[');
  if (start < 0) {
    throw new Error('Gemini returned usage data that could not be read.');
  }
  const payloads = JSON.parse(raw.slice(start));
  for (const p of Array.isArray(payloads) ? payloads : []) {
    const viewer = p?.data?.viewer;
    const info = viewer?.if_can_see_usage_limits?.rpcs?.getUsageInfo ?? viewer?.rpcs?.getUsageInfo;
    if (info) {
      return {
        tier: info.subscriptionTier ?? null,
        pools: Array.isArray(info.pools) ? info.pools : [],
      };
    }
    if (Array.isArray(p?.errors) && p.errors.length > 0) {
      const firstMsg = String(p.errors[0]?.message || 'unknown error');
      const error = new Error(`Gemini rejected the usage query: ${firstMsg}`);
      if (p.errors.some((e) => e?.errorType === 'VALIDATION_ERROR') || isGraphqlSchemaOrQueryError(firstMsg)) {
        error.code = 'USAGE_QUERY_INVALID';
      }
      throw error;
    }
  }
  throw new Error('Gemini reply did not include usage data.');
}

export function parseUsageFromPage(html) {
  const chunks = new Map();
  const scripts = /<script\b[^>]*\bdata-bg3-relay-preload\b[^>]*>([\s\S]*?)<\/script>/g;
  let fallback = null;
  let corrupt = false;
  const keep = (usage) => {
    if (usage.pools.some((p) => p?.poolType === 'GXU_FIVE_HOURLY' || p?.poolType === 'GXU_WEEKLY')) {
      return usage;
    }
    if (!fallback) fallback = usage;
    return null;
  };
  for (const match of String(html || '').matchAll(scripts)) {
    let outer;
    try {
      outer = JSON.parse(match[1]);
    } catch {
      continue;
    }
    for (const event of Array.isArray(outer?.events) ? outer.events : []) {
      if (event?.kind === 'next' && event.data != null) {
        for (const payload of [{ data: event.data }, event.data]) {
          try {
            const usage = keep(parseGraphqlUsage(JSON.stringify(Array.isArray(payload) ? payload : [payload])));
            if (usage) return usage;
          } catch {
            // ignore non-usage preload event
          }
        }
      }
      if (typeof event?.chunk !== 'string') continue;
      const id = event.id ?? '';
      chunks.set(id, (chunks.get(id) || '') + event.chunk);
    }
  }
  for (const chunk of chunks.values()) {
    const start = [chunk.indexOf('['), chunk.indexOf('{')]
      .filter((i) => i >= 0)
      .sort((a, b) => a - b)[0];
    if (start === undefined) continue;
    try {
      const usage = keep(parseGraphqlUsage(chunk.slice(start)));
      if (usage) return usage;
    } catch {
      corrupt = true;
    }
  }
  if (fallback && !corrupt) return fallback;
  throw new Error('Gemini /usage page did not include readable usage data.');
}

function mapSubscriptionTierNumber(subscriptionTier, label = '') {
  const s = String(subscriptionTier || '').toUpperCase();
  if (s.includes('WORKSPACE')) return -1;
  if (s.includes('FREE') || s.includes('BASIC') || s === 'TIER0') return 1;
  if (s.includes('PRO') || s.includes('PREMIUM') || s === 'TIER1') return 2;
  if (s.includes('ULTRA') || s.includes('NEON') || s === 'TIER2') return 3;
  if (/\bpro\b/i.test(String(label || '')) && !/\bultra\b/i.test(String(label || ''))) return 2;
  return 3;
}

export function adaptPoolsToAccountPayload(account, usageResult, meta = {}) {
  const buckets = [];
  for (const p of Array.isArray(usageResult?.pools) ? usageResult.pools : []) {
    const mapped = GRAPHQL_POOL_MAP[p?.poolType];
    if (!mapped) {
      if (p && typeof p === 'object') {
        buckets.push({
          window: 'unknown',
          kind: 99,
          remaining: typeof p.remaining === 'number' ? p.remaining : 0,
        });
      }
      continue;
    }
    if (mapped.window === 'overage_credits') {
      const rem = typeof p.remaining === 'number'
        ? p.remaining
        : (typeof p.creditsRemaining === 'number' ? p.creditsRemaining : 0);
      buckets.push({ window: 'overage_credits', kind: 6, remaining: rem });
      continue;
    }
    if (typeof p?.percentageUsed !== 'number' || !(p.percentageUsed >= 0)) continue;
    const usedRatio = p.percentageUsed;
    const usedPercent = Math.min(100, Math.max(0, usedRatio * 100));
    const resetMs = Date.parse(p?.gxu?.windowRefreshesAt ?? '');
    const bucket = {
      window: mapped.window,
      kind: mapped.kind,
      used_ratio: usedRatio,
      used_percent: usedPercent,
      source: meta.source || 'web',
      fallbackReason: meta.fallbackReason || null,
    };
    if (typeof p.remaining === 'number' && Number.isFinite(p.remaining)) {
      bucket.remaining = p.remaining;
    }
    if (typeof p.capacity === 'number' && Number.isFinite(p.capacity) && p.capacity > 0) {
      bucket.capacity = p.capacity;
    }
    if (Number.isFinite(resetMs) && resetMs > 0) {
      bucket.resets_at = Math.floor(resetMs / 1000);
    }
    buckets.push(bucket);
  }
  return {
    id: Number(account.id),
    label: String(account.label || `#${account.id}`),
    tier: mapSubscriptionTierNumber(usageResult?.tier, account.label),
    source: meta.source || 'web',
    fallbackReason: meta.fallbackReason || null,
    brokenQueryUntilMs: meta.cooledDownUntilMs || null,
    buckets,
  };
}

export function resolveAccountEgress(account, { fetchFn = null, env = process.env } = {}) {
  if (fetchFn) {
    return account.proxy && account.proxyEnabled && /^https?:\/\//i.test(account.proxy) ? account.proxy : undefined;
  }
  if (account.pooled == null) {
    const err = new Error('proxy_egress_unknown');
    err.code = 'EGRESS_UNSAFE';
    throw err;
  }
  if (!account.pooled) {
    const set = PROXY_ENV_KEYS.find((k) => env[k]);
    if (set) {
      const err = new Error(`proxy_env_conflict:${set}`);
      err.code = 'EGRESS_UNSAFE';
      throw err;
    }
    return undefined;
  }
  if (!account.proxy || !account.proxyEnabled || !/^https?:\/\//i.test(account.proxy) || !globalThis.Bun) {
    const err = new Error('proxy_egress_unsupported');
    err.code = 'EGRESS_UNSAFE';
    throw err;
  }
  return account.proxy;
}

/**
 * Direct loopback HTTP request bypassing any HTTP_PROXY/HTTPS_PROXY environment variables.
 */
export function loopbackJson({ host = '127.0.0.1', port, method = 'GET', reqPath = '/', headers = {}, body = null, timeoutMs = 4000 }) {
  return new Promise((resolve, reject) => {
    const payload = body !== null && body !== undefined
      ? Buffer.from(typeof body === 'string' ? body : JSON.stringify(body), 'utf-8')
      : null;
    const reqHeaders = { ...headers };
    if (payload !== null) {
      reqHeaders['Content-Type'] = 'application/json';
      reqHeaders['Content-Length'] = String(payload.length);
    }
    const req = http.request(
      { host, port, method, path: reqPath, headers: reqHeaders, timeout: timeoutMs },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf-8');
          let parsed = null;
          try {
            parsed = text ? JSON.parse(text) : null;
          } catch {
            parsed = null;
          }
          resolve({ status: res.statusCode || 0, headers: res.headers || {}, data: parsed, text });
        });
      },
    );
    req.on('timeout', () => {
      req.destroy(new Error(`timeout after ${timeoutMs}ms`));
    });
    req.on('error', reject);
    if (payload !== null) req.write(payload);
    req.end();
  });
}

export function createQuotaFetcher({
  paths,
  httpJson = loopbackJson,
  fetchFn = null,
  quotaTransport = 'gateway',
  brokenQueryCooldownMs = BROKEN_QUERY_COOLDOWN_MS,
  brokenQueries = new Map(),
  env = process.env,
  nowFn = () => Date.now(),
}) {
  function adminHeaders() {
    const token = readAdminToken(paths.tokenCandidates);
    return token ? { Authorization: `Bearer ${token}` } : {};
  }

  async function callGateway(method, reqPath, body = null, timeoutMs = 4500) {
    return httpJson({
      host: paths.gatewayHost,
      port: paths.gatewayPort,
      method,
      reqPath,
      headers: adminHeaders(),
      body,
      timeoutMs,
    });
  }

  async function geminiWebRequest(url, account, headers, timeoutMs = QUOTA_TIMEOUT_MS) {
    const activeFetch = fetchFn || globalThis.fetch;
    if (!activeFetch) {
      throw new Error('fetch_unavailable');
    }
    const proxy = resolveAccountEgress(account, { fetchFn, env });
    const init = {
      headers: { ...GRAPHQL_CLIENT_HEADERS, ...headers, Cookie: String(account.cookie || '') },
      redirect: 'manual',
      signal: AbortSignal.timeout(Math.max(1, timeoutMs)),
    };
    if (proxy) init.proxy = proxy;
    const res = await activeFetch(url, init);
    if ((res.status >= 300 && res.status < 400) || res.status === 401 || res.status === 403) {
      const err = new Error('not signed in: cookie expired');
      err.status = res.status;
      err.code = 'AUTH_ERROR';
      throw err;
    }
    if (!res.ok) {
      const err = new Error(`Gemini returned HTTP ${res.status}`);
      err.status = res.status;
      err.retryAfter = res.headers?.get ? res.headers.get('retry-after') : (res.headers?.['retry-after'] ?? null);
      throw err;
    }
    return res.text();
  }

  async function fetchUsageFromPage(account, { timeoutMs = QUOTA_TIMEOUT_MS, cause = null } = {}) {
    const base = geminiBaseUrl(account.authuser);
    const authuser = Number(account.authuser || 0);
    try {
      const html = await geminiWebRequest(`${base}/usage`, account, {
        Accept: 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        Referer: `${base}/app`,
        ...(authuser > 0 ? { 'X-Goog-AuthUser': String(authuser) } : {}),
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'none',
        'Sec-Fetch-User': '?1',
        'Upgrade-Insecure-Requests': '1',
      }, timeoutMs);
      return parseUsageFromPage(html);
    } catch (err) {
      if (!cause) throw err;
      const wrapped = new Error(`${cause}; ${err?.message ?? err}`, { cause: err });
      if (err?.status !== undefined) wrapped.status = err.status;
      if (err?.code !== undefined) wrapped.code = err.code;
      throw wrapped;
    }
  }

  async function fetchAccountUsageWithFallback(account, { nowMs = nowFn(), timeoutMs = QUOTA_TIMEOUT_MS } = {}) {
    const started = nowMs;
    const key = brokenQueryCacheKey(account);
    const broken = brokenQueries.get(key);

    if (broken && broken.untilMs > nowMs) {
      const usage = await fetchUsageFromPage(account, { timeoutMs, cause: broken.reasonCode });
      return {
        ...usage,
        source: 'web_html_fallback',
        fallbackReason: `broken_query_cooldown:${broken.reasonCode}`,
        cooledDownUntilMs: broken.untilMs,
      };
    }

    if (broken && broken.untilMs <= nowMs) {
      brokenQueries.delete(key);
    }

    const base = geminiBaseUrl(account.authuser);
    const authuser = Number(account.authuser || 0);
    const url = `${base}/_/BardChatUi/graphql/schemas/GEMINI_WEB_GRAPHQL/executeQuery?${new URLSearchParams({
      query_signature: USAGE_GRAPHQL_QUERY,
      variables: JSON.stringify(USAGE_GRAPHQL_VARIABLES),
    })}`;

    let text;
    try {
      text = await geminiWebRequest(url, account, {
        Accept: 'application/json',
        Origin: 'https://gemini.google.com',
        Referer: `${base}/usage`,
        ...(authuser > 0 ? { 'X-Goog-AuthUser': String(authuser) } : {}),
        'Sec-Fetch-Dest': 'empty',
        'Sec-Fetch-Mode': 'cors',
        'Sec-Fetch-Site': 'same-origin',
      }, timeoutMs);
    } catch (err) {
      if (err?.status !== 404) throw err;
      return fallbackWithCooldown(account, key, authuser, 'graphql_http_404', err.message, nowMs, started, timeoutMs);
    }

    try {
      const usage = parseGraphqlUsage(text);
      return {
        ...usage,
        source: 'web',
        fallbackReason: null,
        cooledDownUntilMs: null,
      };
    } catch (err) {
      if (!isGraphqlSchemaOrQueryError(err)) throw err;
      return fallbackWithCooldown(account, key, authuser, 'graphql_validation_error', err.message, nowMs, started, timeoutMs);
    }
  }

  async function fallbackWithCooldown(account, key, authuser, reasonCode, causeMsg, nowMs, started, timeoutMs) {
    const untilMs = nowMs + brokenQueryCooldownMs;
    brokenQueries.set(key, {
      id: Number(account.id || 0),
      authuser,
      untilMs,
      reasonCode,
      triggeredAtMs: nowMs,
    });
    const elapsed = Math.max(0, nowFn() - started);
    const usage = await fetchUsageFromPage(account, {
      timeoutMs: Math.max(1, timeoutMs - elapsed),
      cause: causeMsg,
    });
    return {
      ...usage,
      source: 'web_html_fallback',
      fallbackReason: reasonCode,
      cooledDownUntilMs: untilMs,
    };
  }

  function mergeEnrichedAccount(baseAcc, rawCookie, dbAcc) {
    return {
      ...rawCookie,
      id: Number(baseAcc.id),
      label: baseAcc.label || rawCookie.label,
      cookie: rawCookie.cookie || dbAcc?.cookie || '',
      authuser: rawCookie.authuser ?? dbAcc?.authuser ?? 0,
      proxy: rawCookie.proxy ?? dbAcc?.proxy ?? null,
      proxyEnabled: rawCookie.proxyEnabled ?? dbAcc?.proxyEnabled ?? false,
      pooled: rawCookie.pooled ?? dbAcc?.pooled ?? false,
    };
  }

  async function fetchBatchGraphql(enabledRaw, nowMs) {
    const dbAccounts = readPoolAccountsFromDb(paths.dbPath);
    const accPayloads = [];
    for (const rc of enabledRaw) {
      const dbAcc = dbAccounts.get(Number(rc.id));
      const enriched = mergeEnrichedAccount(rc, rc, dbAcc);
      try {
        const usage = await fetchAccountUsageWithFallback(enriched, { nowMs, timeoutMs: QUOTA_TIMEOUT_MS });
        accPayloads.push(adaptPoolsToAccountPayload(enriched, usage, {
          source: usage.source,
          fallbackReason: usage.fallbackReason,
          cooledDownUntilMs: usage.cooledDownUntilMs,
        }));
      } catch (err) {
        if (err?.status === 429) {
          return { kind: 'error', status: 429, reason: 'rate_limited_429', retryAfter: err.retryAfter };
        }
        accPayloads.push({
          id: Number(rc.id),
          label: String(rc.label || `#${rc.id}`),
          tier: detectTierGroup(rc.label) === 'pro' ? 2 : 3,
          buckets: [],
          error: err?.message || String(err),
        });
      }
    }
    return { kind: 'ok', payload: { now: Math.floor(nowMs / 1000), accounts: accPayloads } };
  }

  async function fetchBatchGateway(rawCookies, nowMs) {
    const res = await callGateway('GET', '/admin/api/quota', null, QUOTA_TIMEOUT_MS);
    const status = Number(res?.status || 0);

    if (status === 401 || status === 403) {
      return { kind: 'error', status, reason: 'auth_error' };
    }
    if (status === 404) {
      return { kind: 'error', status, reason: 'not_supported_404' };
    }
    if (status === 429) {
      return { kind: 'error', status, reason: 'rate_limited_429', retryAfter: res?.headers?.['retry-after'] };
    }
    if (status !== 200 || !res?.data) {
      return { kind: 'error', status, reason: 'upstream_5xx' };
    }

    let rawPayloadData = res.data;
    if (Array.isArray(rawPayloadData?.accounts)) {
      const hasSchemaErr = rawPayloadData.accounts.some((acc) => acc?.error && isGraphqlSchemaOrQueryError(acc.error));
      if (hasSchemaErr && fetchFn) {
        const dbAccounts = readPoolAccountsFromDb(paths.dbPath);
        const rawById = new Map((rawCookies || []).map((c) => [Number(c.id), c]));
        const nextAccounts = [];
        for (const acc of rawPayloadData.accounts) {
          if (acc?.error && isGraphqlSchemaOrQueryError(acc.error)) {
            const rc = rawById.get(Number(acc.id)) || {};
            const dbAcc = dbAccounts.get(Number(acc.id));
            const enriched = mergeEnrichedAccount(acc, rc, dbAcc);
            if (enriched.cookie) {
              try {
                const usage = await fetchAccountUsageWithFallback(enriched, { nowMs, timeoutMs: QUOTA_TIMEOUT_MS });
                nextAccounts.push(adaptPoolsToAccountPayload(enriched, usage, {
                  source: usage.source,
                  fallbackReason: usage.fallbackReason,
                  cooledDownUntilMs: usage.cooledDownUntilMs,
                }));
                continue;
              } catch {
                // preserve original gateway account error if fallback also failed
              }
            }
          }
          nextAccounts.push(acc);
        }
        rawPayloadData = { ...rawPayloadData, accounts: nextAccounts };
      }
    }
    return { kind: 'ok', payload: rawPayloadData };
  }

  async function fetchUpstreamQuotaPayload({ rawCookies, enabledRaw, nowMs }) {
    if (quotaTransport === 'graphql' && fetchFn) {
      return fetchBatchGraphql(enabledRaw, nowMs);
    }
    return fetchBatchGateway(rawCookies, nowMs);
  }

  return {
    callGateway,
    fetchAccountUsageWithFallback,
    fetchUpstreamQuotaPayload,
  };
}
