/**
 * Pure Node stdlib data & control service for the Gemini Web Quota Monitor sidecar.
 * Reads local 127.0.0.1:8083 / 8084 loopback endpoints and read-only SQLite telemetry.
 * Zero upstream Google quota consumption during normal polling; secrets never leave this module.
 */
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { DatabaseSync } from 'node:sqlite';
import {
  adaptQuotaResponse,
  aggregateWebPoolWindow,
  computeAccountCapabilities,
  computeBucketLastDelta,
  detectTierGroup,
  extractSyncStatus,
  makeWhitelistedBucket,
  parseRetryAfterMs,
  resolveAccountWebQuota,
} from './quota_snapshot.mjs';

const FIVE_HOURS_SEC = 5 * 3600;
const DAY_SEC = 24 * 3600;
const WEEK_SEC = 7 * 24 * 3600;
const COOLDOWN_LOOKBACK_SEC = 15 * 60;

const QUOTA_TTL_MS = 900 * 1000;
const QUOTA_MIN_INTERVAL_MS = 900 * 1000;
const QUOTA_HOURLY_WINDOW_MS = 3600 * 1000;
const QUOTA_HOURLY_MAX = 4;
const QUOTA_TIMEOUT_MS = 15 * 1000;
const QUOTA_429_DEFAULT_MS = 3600 * 1000;
const QUOTA_BACKOFF_MS = [15 * 60 * 1000, 30 * 60 * 1000, 60 * 60 * 1000];
export const BROKEN_QUERY_COOLDOWN_MS = 10 * 60 * 1000;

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

function geminiBaseUrl(authuser) {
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

function readPoolAccountsFromDb(dbPath) {
  const byId = new Map();
  if (!dbPath || !fs.existsSync(dbPath)) return byId;
  let db = null;
  try {
    db = new DatabaseSync(dbPath, { readOnly: true });
    const hasAccounts = db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").get();
    if (!hasAccounts) return byId;
    const accCols = new Set(db.prepare('PRAGMA table_info(accounts)').all().map((c) => String(c.name || '').toLowerCase()));
    const hasProxies = Boolean(db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='proxies'").get());
    const authSel = accCols.has('authuser') ? 'a.authuser' : '0 AS authuser';
    const cookieSel = accCols.has('cookie') ? 'a.cookie' : "'' AS cookie";
    const sql = hasProxies && accCols.has('proxy_id')
      ? `SELECT a.id, ${cookieSel}, ${authSel}, p.url AS proxy, p.enabled AS proxyEnabled, EXISTS (SELECT 1 FROM proxies) AS pooled
         FROM accounts a LEFT JOIN proxies p ON p.id = a.proxy_id WHERE a.status = 'enabled'`
      : `SELECT a.id, ${cookieSel}, ${authSel}, NULL AS proxy, 0 AS proxyEnabled, 0 AS pooled FROM accounts a WHERE a.status = 'enabled'`;
    for (const row of db.prepare(sql).all()) {
      byId.set(Number(row.id), {
        id: Number(row.id),
        cookie: String(row.cookie || ''),
        authuser: Number(row.authuser ?? 0),
        proxy: row.proxy ? String(row.proxy) : null,
        proxyEnabled: Boolean(row.proxyEnabled),
        pooled: Boolean(row.pooled),
      });
    }
  } catch {
    // ignore read-only DB lookup failures
  } finally {
    if (db) {
      try { db.close(); } catch {}
    }
  }
  return byId;
}

function resolveAccountEgress(account, { fetchFn = null, env = process.env } = {}) {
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

export const DEFAULT_PREFS = Object.freeze({
  schemaVersion: 2,
  soft5hRequests: 600,
  soft5hTokensM: 60,
  soft7dRequests: 3500,
  soft7dTokensM: 350,
  refreshSec: 10,
  quotaSource: 'local',
});

const PRO_TIER_RATIO = 0.25;

export function resolveStackPaths(env = process.env) {
  const thisDir = path.dirname(fileURLToPath(import.meta.url));
  const repoAncestor = path.resolve(thisDir, '..', '..', '..', '..');
  const candidates = [
    env.WEBQUOTA_ROOT,
    fs.existsSync(path.join(repoAncestor, 'tools', 'runtime_config.py')) ? repoAncestor : '',
    process.cwd(),
  ].filter(Boolean);

  let root = candidates[0] || process.cwd();
  for (const cand of candidates) {
    if (fs.existsSync(cand)) {
      root = path.resolve(cand);
      break;
    }
  }

  let gatewayHost = '127.0.0.1';
  let gatewayPort = 8083;
  let relayHost = '127.0.0.1';
  let relayPort = 8084;
  let dbPath = path.join(root, 'data', 'gemini.db');

  const stackCfgPath = env.WEBQUOTA_CONFIG || path.join(root, 'stack-config.json');
  if (fs.existsSync(stackCfgPath)) {
    try {
      const cfg = JSON.parse(fs.readFileSync(stackCfgPath, 'utf-8'));
      if (cfg?.gateway?.host) gatewayHost = String(cfg.gateway.host);
      if (Number(cfg?.gateway?.port) > 0) gatewayPort = Number(cfg.gateway.port);
      if (cfg?.gateway?.db_path) {
        dbPath = path.isAbsolute(cfg.gateway.db_path)
          ? cfg.gateway.db_path
          : path.resolve(root, cfg.gateway.db_path);
      }
      if (cfg?.relay?.host) relayHost = String(cfg.relay.host);
      if (Number(cfg?.relay?.port) > 0) relayPort = Number(cfg.relay.port);
    } catch {
      // Ignore invalid optional stack-config.json and fall back to defaults.
    }
  }

  if (env.WEBQUOTA_GATEWAY_PORT && Number(env.WEBQUOTA_GATEWAY_PORT) > 0) {
    gatewayPort = Number(env.WEBQUOTA_GATEWAY_PORT);
  }
  if (env.WEBQUOTA_RELAY_PORT && Number(env.WEBQUOTA_RELAY_PORT) > 0) {
    relayPort = Number(env.WEBQUOTA_RELAY_PORT);
  }
  if (env.WEBQUOTA_DB_PATH) {
    dbPath = path.resolve(env.WEBQUOTA_DB_PATH);
  }

  return {
    root,
    gatewayHost,
    gatewayPort,
    relayHost,
    relayPort,
    dbPath,
    tokenCandidates: [
      path.join(root, 'admin-token.txt'),
      path.join(root, 'tools', 'admin-token.txt'),
    ],
  };
}

export function readAdminToken(tokenCandidates) {
  for (const fp of tokenCandidates || []) {
    try {
      if (fs.existsSync(fp)) {
        const val = fs.readFileSync(fp, 'utf-8').trim();
        if (val) return val;
      }
    } catch {
      // ignore
    }
  }
  return '';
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

function formatLocalDayKey(sec) {
  const d = new Date(sec * 1000);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function formatLocalDayLabel(sec) {
  const d = new Date(sec * 1000);
  return `${d.getMonth() + 1}/${d.getDate()}`;
}

/**
 * Compute per-account 5h / 24h / 7d usage, downgrade cooldown signals,
 * 12h hourly chart, and 7d daily chart directly from read-only gemini.db.
 */
export function queryLocalDbMetrics(dbPath, nowSec = Math.floor(Date.now() / 1000)) {
  const empty = {
    available: false,
    byAccount: {},
    hourly12h: [],
    daily7d: [],
    overall24h: { total: 0, ok: 0, fail: 0, successRate: null },
    error: null,
  };
  if (!dbPath || !fs.existsSync(dbPath)) {
    return { ...empty, error: 'database_missing' };
  }

  let db = null;
  try {
    db = new DatabaseSync(dbPath, { readOnly: true });
    const since5h = nowSec - FIVE_HOURS_SEC;
    const since24h = nowSec - DAY_SEC;
    const since7d = nowSec - WEEK_SEC;
    const since12h = nowSec - 12 * 3600;

    const colRows = db.prepare('PRAGMA table_info(requests)').all();
    const colNames = new Set(colRows.map((c) => String(c.name || '').toLowerCase()));
    const hasErrorCol = colNames.has('error');

    const byAccount = {};
    const ensureAcc = (accId) => {
      const key = String(accId);
      if (!byAccount[key]) {
        byAccount[key] = {
          accountId: Number(accId),
          win5h: {
            requests: 0,
            success: 0,
            failures: 0,
            promptTokens: 0,
            outputTokens: 0,
            totalTokens: 0,
            oldestTs: null,
            latestOkTs: null,
            nextReleaseSec: null,
            rateLimitedAt: null,
            cooldownActive: false,
            cooldownRemainingSec: 0,
            models: {},
          },
          win24h: { requests: 0, success: 0, totalTokens: 0 },
          win7d: {
            requests: 0,
            success: 0,
            totalTokens: 0,
            oldestTs: null,
            nextReleaseSec: null,
            downgradeCount: 0,
            models: {},
          },
        };
      }
      return byAccount[key];
    };

    const rateLimitCond = hasErrorCol
      ? "(status = 429 OR error LIKE '%downgraded%' OR error LIKE '%quota exhausted%' OR error LIKE '%exhausted%')"
      : 'status = 429';

    const aggRows = db.prepare(`
      SELECT
        account_id,
        SUM(CASE WHEN ts >= ? THEN 1 ELSE 0 END) AS r5,
        SUM(CASE WHEN ts >= ? AND status = 200 THEN 1 ELSE 0 END) AS ok5,
        SUM(CASE WHEN ts >= ? AND status != 200 THEN 1 ELSE 0 END) AS err5,
        SUM(CASE WHEN ts >= ? AND status = 200 THEN COALESCE(prompt_tokens, 0) ELSE 0 END) AS pt5,
        SUM(CASE WHEN ts >= ? AND status = 200 THEN COALESCE(output_tokens, 0) ELSE 0 END) AS ot5,
        MIN(CASE WHEN ts >= ? AND status = 200 THEN ts ELSE NULL END) AS oldest5,
        MAX(CASE WHEN ts >= ? AND status = 200 THEN ts ELSE NULL END) AS latest_ok5,
        MAX(CASE WHEN ts >= ? AND ${rateLimitCond} THEN ts ELSE NULL END) AS last_rl5,
        SUM(CASE WHEN ts >= ? THEN 1 ELSE 0 END) AS r24,
        SUM(CASE WHEN ts >= ? AND status = 200 THEN 1 ELSE 0 END) AS ok24,
        SUM(CASE WHEN ts >= ? AND status = 200 THEN COALESCE(prompt_tokens, 0) + COALESCE(output_tokens, 0) ELSE 0 END) AS tok24,
        COUNT(*) AS r7,
        SUM(CASE WHEN status = 200 THEN 1 ELSE 0 END) AS ok7,
        SUM(CASE WHEN status = 200 THEN COALESCE(prompt_tokens, 0) + COALESCE(output_tokens, 0) ELSE 0 END) AS tok7,
        MIN(CASE WHEN status = 200 THEN ts ELSE NULL END) AS oldest7,
        SUM(CASE WHEN ${rateLimitCond} THEN 1 ELSE 0 END) AS rl7
      FROM requests
      WHERE ts >= ? AND account_id IS NOT NULL
      GROUP BY account_id
    `).all(
      since5h, since5h, since5h, since5h, since5h, since5h, since5h, since5h,
      since24h, since24h, since24h,
      since7d,
    );

    for (const row of aggRows) {
      const acc = ensureAcc(row.account_id);
      const pt5 = Number(row.pt5 || 0);
      const ot5 = Number(row.ot5 || 0);
      const oldest5 = row.oldest5 !== null && row.oldest5 !== undefined ? Number(row.oldest5) : null;
      const latestOk5 = row.latest_ok5 !== null && row.latest_ok5 !== undefined ? Number(row.latest_ok5) : null;
      const lastRl5 = row.last_rl5 !== null && row.last_rl5 !== undefined ? Number(row.last_rl5) : null;
      const oldest7 = row.oldest7 !== null && row.oldest7 !== undefined ? Number(row.oldest7) : null;

      const cooldownUntil = lastRl5 !== null ? lastRl5 + COOLDOWN_LOOKBACK_SEC : 0;
      const cooldownActive = lastRl5 !== null
        && cooldownUntil > nowSec
        && (latestOk5 === null || lastRl5 >= latestOk5);

      acc.win5h.requests = Number(row.r5 || 0);
      acc.win5h.success = Number(row.ok5 || 0);
      acc.win5h.failures = Number(row.err5 || 0);
      acc.win5h.promptTokens = pt5;
      acc.win5h.outputTokens = ot5;
      acc.win5h.totalTokens = pt5 + ot5;
      acc.win5h.oldestTs = oldest5;
      acc.win5h.latestOkTs = latestOk5;
      acc.win5h.nextReleaseSec = oldest5 !== null ? Math.max(0, oldest5 + FIVE_HOURS_SEC - nowSec) : null;
      acc.win5h.rateLimitedAt = lastRl5;
      acc.win5h.cooldownActive = cooldownActive;
      acc.win5h.cooldownRemainingSec = cooldownActive ? Math.max(0, cooldownUntil - nowSec) : 0;

      acc.win24h.requests = Number(row.r24 || 0);
      acc.win24h.success = Number(row.ok24 || 0);
      acc.win24h.totalTokens = Number(row.tok24 || 0);

      acc.win7d.requests = Number(row.r7 || 0);
      acc.win7d.success = Number(row.ok7 || 0);
      acc.win7d.totalTokens = Number(row.tok7 || 0);
      acc.win7d.oldestTs = oldest7;
      acc.win7d.nextReleaseSec = oldest7 !== null ? Math.max(0, oldest7 + WEEK_SEC - nowSec) : null;
      acc.win7d.downgradeCount = Number(row.rl7 || 0);
    }

    const modelRows = db.prepare(`
      SELECT account_id, model, COUNT(*) AS cnt, SUM(CASE WHEN status = 200 THEN 1 ELSE 0 END) AS ok_cnt
      FROM requests
      WHERE ts >= ? AND account_id IS NOT NULL
      GROUP BY account_id, model
      ORDER BY cnt DESC
    `).all(since5h);

    for (const row of modelRows) {
      const acc = ensureAcc(row.account_id);
      const m = String(row.model || 'unknown');
      acc.win5h.models[m] = {
        total: Number(row.cnt || 0),
        ok: Number(row.ok_cnt || 0),
      };
    }

    const modelRows7d = db.prepare(`
      SELECT account_id, model, COUNT(*) AS cnt, SUM(CASE WHEN status = 200 THEN 1 ELSE 0 END) AS ok_cnt
      FROM requests
      WHERE ts >= ? AND account_id IS NOT NULL
      GROUP BY account_id, model
      ORDER BY cnt DESC
    `).all(since7d);

    for (const row of modelRows7d) {
      const acc = ensureAcc(row.account_id);
      const m = String(row.model || 'unknown');
      acc.win7d.models[m] = {
        total: Number(row.cnt || 0),
        ok: Number(row.ok_cnt || 0),
      };
    }

    // Continuous 12-hour bucket timeline aligned to clock hours
    const currentBucket = Math.floor(nowSec / 3600) * 3600;
    const bucketMap = new Map();
    for (let i = 11; i >= 0; i--) {
      const b = currentBucket - i * 3600;
      bucketMap.set(b, { bucket: b, total: 0, ok: 0, fail: 0, tokens: 0 });
    }
    const hourRows = db.prepare(`
      SELECT
        CAST(ts / 3600 AS INTEGER) * 3600 AS bkt,
        COUNT(*) AS total,
        SUM(CASE WHEN status = 200 THEN 1 ELSE 0 END) AS ok,
        SUM(CASE WHEN status != 200 THEN 1 ELSE 0 END) AS fail,
        SUM(CASE WHEN status = 200 THEN COALESCE(prompt_tokens, 0) + COALESCE(output_tokens, 0) ELSE 0 END) AS tokens
      FROM requests
      WHERE ts >= ?
      GROUP BY bkt
      ORDER BY bkt ASC
    `).all(since12h - 3600);

    for (const row of hourRows) {
      const b = Number(row.bkt);
      if (bucketMap.has(b)) {
        bucketMap.set(b, {
          bucket: b,
          total: Number(row.total || 0),
          ok: Number(row.ok || 0),
          fail: Number(row.fail || 0),
          tokens: Number(row.tokens || 0),
        });
      }
    }

    // Continuous 7-day local calendar timeline
    const dayMap = new Map();
    const todayMid = new Date(nowSec * 1000);
    todayMid.setHours(12, 0, 0, 0);
    for (let i = 6; i >= 0; i--) {
      const dSec = Math.floor(todayMid.getTime() / 1000) - i * DAY_SEC;
      const key = formatLocalDayKey(dSec);
      dayMap.set(key, {
        date: key,
        label: formatLocalDayLabel(dSec),
        total: 0,
        ok: 0,
        fail: 0,
        tokens: 0,
      });
    }
    const dayRows = db.prepare(`
      SELECT
        ts,
        status,
        COALESCE(prompt_tokens, 0) + COALESCE(output_tokens, 0) AS tok
      FROM requests
      WHERE ts >= ?
    `).all(since7d - DAY_SEC);

    for (const row of dayRows) {
      const key = formatLocalDayKey(Number(row.ts || 0));
      const slot = dayMap.get(key);
      if (!slot) continue;
      slot.total += 1;
      if (Number(row.status) === 200) {
        slot.ok += 1;
        slot.tokens += Number(row.tok || 0);
      } else {
        slot.fail += 1;
      }
    }

    const overallRow = db.prepare(`
      SELECT
        COUNT(*) AS total,
        SUM(CASE WHEN status = 200 THEN 1 ELSE 0 END) AS ok,
        SUM(CASE WHEN status != 200 THEN 1 ELSE 0 END) AS fail
      FROM requests
      WHERE ts >= ?
    `).get(since24h);
    const ovTotal = Number(overallRow?.total || 0);
    const ovOk = Number(overallRow?.ok || 0);
    const ovFail = Number(overallRow?.fail || 0);

    return {
      available: true,
      byAccount,
      hourly12h: Array.from(bucketMap.values()),
      daily7d: Array.from(dayMap.values()),
      overall24h: {
        total: ovTotal,
        ok: ovOk,
        fail: ovFail,
        successRate: ovTotal > 0 ? Math.round((ovOk / ovTotal) * 1000) / 10 : null,
      },
      error: null,
    };
  } catch (err) {
    return { ...empty, error: err?.message || String(err) };
  } finally {
    if (db) {
      try {
        db.close();
      } catch {
        // ignore
      }
    }
  }
}

export function detectAccountTier(label = '') {
  const txt = String(label || '');
  if (/\bpro\b/i.test(txt) && !/\bultra\b/i.test(txt)) {
    return 'pro';
  }
  return 'ultra';
}

function remainTone(remainPct) {
  if (remainPct <= 15) return 'bad';
  if (remainPct <= 40) return 'warn';
  return 'ok';
}

export function sanitizeAccount(raw, dbAcc, prefs = DEFAULT_PREFS, opts = {}) {
  const label = String(raw.label || `账号 #${raw.id}`);
  const tier = detectAccountTier(label);
  const ratio = tier === 'pro' ? PRO_TIER_RATIO : 1;
  const nowSec = Number.isFinite(opts.nowSec) ? opts.nowSec : Math.floor(Date.now() / 1000);
  const nowMs = Number.isFinite(opts.nowMs) ? opts.nowMs : nowSec * 1000;
  const cachedEntry = opts.cachedEntry || null;
  const configGeneration = opts.configGeneration || 'default';
  const quotaSource = opts.quotaSource || prefs.quotaSource || 'local';

  const safe = {
    id: Number(raw.id),
    label,
    tier,
    tierGroup: cachedEntry?.tierGroup || detectTierGroup(label),
    status: String(raw.status || 'unknown'),
    health: String(raw.health || 'unknown'),
    authuser: raw.authuser ?? 0,
    hasOsid: Boolean(raw.has_osid),
    failCount: Number(raw.fail_count || 0),
    lastError: String(raw.last_error || ''),
    lastOkAt: raw.last_ok_at ? Number(raw.last_ok_at) : null,
    lastUsedAt: raw.last_used_at ? Number(raw.last_used_at) : null,
    proxyName: String(raw.proxy_name || ''),
    note: String(raw.note || ''),
  };

  const win5h = dbAcc?.win5h || {
    requests: 0,
    success: 0,
    failures: 0,
    promptTokens: 0,
    outputTokens: 0,
    totalTokens: 0,
    oldestTs: null,
    latestOkTs: null,
    nextReleaseSec: null,
    rateLimitedAt: null,
    cooldownActive: false,
    cooldownRemainingSec: 0,
    models: {},
  };
  const win24h = dbAcc?.win24h || { requests: 0, success: 0, totalTokens: 0 };
  const win7d = dbAcc?.win7d || {
    requests: 0,
    success: 0,
    totalTokens: 0,
    oldestTs: null,
    nextReleaseSec: null,
    downgradeCount: 0,
    models: {},
  };

  const base5hReq = Math.max(20, Number(prefs.soft5hRequests) || DEFAULT_PREFS.soft5hRequests);
  const base5hTokM = Math.max(1, Number(prefs.soft5hTokensM) || DEFAULT_PREFS.soft5hTokensM);
  const base7dReq = Math.max(100, Number(prefs.soft7dRequests) || DEFAULT_PREFS.soft7dRequests);
  const base7dTokM = Math.max(10, Number(prefs.soft7dTokensM) || DEFAULT_PREFS.soft7dTokensM);

  const cap5hReq = Math.max(20, Math.round(base5hReq * ratio));
  const cap5hTok = Math.max(2_000_000, Math.round(base5hTokM * 1_000_000 * ratio));
  const cap7dReq = Math.max(100, Math.round(base7dReq * ratio));
  const cap7dTok = Math.max(10_000_000, Math.round(base7dTokM * 1_000_000 * ratio));

  const used5hReqPct = Math.min(100, Math.round((win5h.success / cap5hReq) * 100));
  const used5hTokPct = Math.min(100, Math.round((win5h.totalTokens / cap5hTok) * 100));
  const overBaseline5h = !win5h.cooldownActive && (win5h.success > cap5hReq || win5h.totalTokens > cap5hTok);
  const used5hPct = win5h.cooldownActive ? 100 : Math.max(used5hReqPct, used5hTokPct);
  const remain5hPct = Math.max(0, 100 - used5hPct);

  const used7dReqPct = Math.min(100, Math.round((win7d.success / cap7dReq) * 100));
  const used7dTokPct = Math.min(100, Math.round((win7d.totalTokens / cap7dTok) * 100));
  const overBaseline7d = win7d.success > cap7dReq || win7d.totalTokens > cap7dTok;
  const used7dPct = Math.max(used7dReqPct, used7dTokPct);
  const remain7dPct = Math.max(0, 100 - used7dPct);

  let pressureLevel = 'low';
  if (used5hPct >= 85) pressureLevel = 'high';
  else if (used5hPct >= 60) pressureLevel = 'medium';

  const webQuota = resolveAccountWebQuota({
    account: safe,
    cachedEntry,
    nowMs,
    configGeneration,
    quotaSource,
  });
  const syncStatus = extractSyncStatus(raw, nowSec);
  const capabilities = computeAccountCapabilities({
    account: safe,
    dbAcc: { win5h, win7d },
    webQuota,
  });

  return {
    ...safe,
    win5h,
    win24h,
    win7d,
    webQuota,
    syncStatus,
    capabilities,
    estimate: {
      // Legacy fields kept for compatibility
      reqPct: used5hReqPct,
      tokPct: used5hTokPct,
      pressurePct: used5hPct,
      pressureLevel,
      soft5hRequests: cap5hReq,
      soft5hTokensM: Math.round((cap5hTok / 1_000_000) * 10) / 10,
      // New dual-window remaining quota fields
      used5hPct,
      remain5hPct,
      remain5hTone: win5h.cooldownActive ? 'bad' : remainTone(remain5hPct),
      cap5hRequests: cap5hReq,
      cap5hTokens: cap5hTok,
      remain5hRequests: win5h.cooldownActive ? 0 : Math.max(0, cap5hReq - win5h.success),
      remain5hTokens: win5h.cooldownActive ? 0 : Math.max(0, cap5hTok - win5h.totalTokens),
      overBaseline5h,
      used7dPct,
      remain7dPct,
      remain7dTone: remainTone(remain7dPct),
      cap7dRequests: cap7dReq,
      cap7dTokens: cap7dTok,
      remain7dRequests: Math.max(0, cap7dReq - win7d.success),
      remain7dTokens: Math.max(0, cap7dTok - win7d.totalTokens),
      overBaseline7d,
    },
  };
}

export function createQuotaService({
  env = process.env,
  dataDir = null,
  httpJson = loopbackJson,
  fetchFn = null,
  quotaTransport = 'gateway',
  brokenQueryCooldownMs = BROKEN_QUERY_COOLDOWN_MS,
  rateFilePath = null,
  nowFn = () => Date.now(),
} = {}) {
  const paths = resolveStackPaths(env);
  const prefsPath = dataDir ? path.join(dataDir, 'prefs.json') : null;
  const webCachePath = dataDir ? path.join(dataDir, 'web-quota-cache.json') : null;
  const ratePath = rateFilePath
    || env.WEBQUOTA_RATE_FILE
    || path.join(env.LOCALAPPDATA || dataDir || os.tmpdir(), 'AGY-Gateway', 'quota-rate.json');

  let videoCache = null;
  let configEpoch = 0;
  let writeSeq = 0;
  let inFlightQuotaPromise = null;
  const webQuotaCache = new Map();
  const brokenQueries = new Map();
  let lastClockSkew = { clockSkew: false, clockSkewSec: 0 };
  let lastQuotaFetchStatus = 'idle';

  function loadWebQuotaCacheFromDisk() {
    if (!webCachePath || !fs.existsSync(webCachePath)) return;
    try {
      const parsed = JSON.parse(fs.readFileSync(webCachePath, 'utf-8'));
      if (!parsed || parsed.version !== 1 || !parsed.entries || typeof parsed.entries !== 'object') return;
      if (Number.isInteger(parsed.configEpoch) && parsed.configEpoch >= 0) {
        configEpoch = parsed.configEpoch;
      }
      if (parsed.clockSkew && typeof parsed.clockSkew === 'object') {
        lastClockSkew = {
          clockSkew: Boolean(parsed.clockSkew.clockSkew),
          clockSkewSec: Number(parsed.clockSkew.clockSkewSec || 0),
        };
      }
      for (const [idStr, entry] of Object.entries(parsed.entries)) {
        const numId = Number(idStr);
        if (!Number.isInteger(numId) || !entry || typeof entry !== 'object') continue;
        webQuotaCache.set(numId, {
          localId: numId,
          tierGroup: String(entry.tierGroup || 'ultra'),
          observedAtMs: Number(entry.observedAtMs || 0) || null,
          accountError: entry.accountError ? String(entry.accountError) : null,
          source: entry.source ? String(entry.source) : 'web',
          fallbackReason: entry.fallbackReason ? String(entry.fallbackReason) : null,
          brokenQueryUntilMs: Number(entry.brokenQueryUntilMs || 0) || null,
          buckets: entry.buckets && typeof entry.buckets === 'object' ? entry.buckets : {},
          overageCredits: entry.overageCredits || null,
          unknownBucketCount: Number(entry.unknownBucketCount || 0),
          configGeneration: String(entry.configGeneration || ''),
          isStale: Boolean(entry.isStale),
        });
      }
      if (parsed.brokenQueries && typeof parsed.brokenQueries === 'object') {
        const curNow = nowFn();
        for (const [k, bq] of Object.entries(parsed.brokenQueries)) {
          if (!bq || typeof bq !== 'object') continue;
          const untilMs = Number(bq.untilMs || 0);
          if (Number.isFinite(untilMs) && untilMs > curNow) {
            brokenQueries.set(String(k), {
              id: Number(bq.id || 0),
              authuser: Number(bq.authuser || 0),
              untilMs,
              reasonCode: String(bq.reasonCode || 'graphql_validation_error'),
              triggeredAtMs: Number(bq.triggeredAtMs || 0) || curNow,
            });
          }
        }
      }
    } catch {
      // Ignore corrupt optional display cache
    }
  }

  function saveWebQuotaCacheAtomic() {
    if (!webCachePath) return;
    try {
      const entries = {};
      for (const [id, e] of webQuotaCache.entries()) {
        entries[String(id)] = {
          localId: Number(e.localId ?? id),
          tierGroup: String(e.tierGroup || 'ultra'),
          observedAtMs: e.observedAtMs ?? null,
          accountError: e.accountError || null,
          source: e.source ? String(e.source) : 'web',
          fallbackReason: e.fallbackReason ? String(e.fallbackReason) : null,
          brokenQueryUntilMs: e.brokenQueryUntilMs ?? null,
          buckets: e.buckets || {},
          overageCredits: e.overageCredits || null,
          unknownBucketCount: Number(e.unknownBucketCount || 0),
          configGeneration: String(e.configGeneration || ''),
          isStale: Boolean(e.isStale),
        };
      }
      const curNow = nowFn();
      const bqOut = {};
      for (const [k, bq] of brokenQueries.entries()) {
        if (bq && bq.untilMs > curNow) {
          bqOut[k] = {
            id: Number(bq.id || 0),
            authuser: Number(bq.authuser || 0),
            untilMs: Number(bq.untilMs),
            reasonCode: String(bq.reasonCode || 'graphql_validation_error'),
            triggeredAtMs: Number(bq.triggeredAtMs || 0),
          };
        }
      }
      fs.mkdirSync(path.dirname(webCachePath), { recursive: true });
      const tmp = `${webCachePath}.${process.pid}.${++writeSeq}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify({ version: 1, configEpoch, clockSkew: lastClockSkew, entries, brokenQueries: bqOut }, null, 2), 'utf-8');
      fs.renameSync(tmp, webCachePath);
    } catch {
      // Ignore optional display cache write failure
    }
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
      const reasonCode = 'graphql_http_404';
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
        cause: err.message,
      });
      return {
        ...usage,
        source: 'web_html_fallback',
        fallbackReason: reasonCode,
        cooledDownUntilMs: untilMs,
      };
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
      const reasonCode = 'graphql_validation_error';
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
        cause: err.message,
      });
      return {
        ...usage,
        source: 'web_html_fallback',
        fallbackReason: reasonCode,
        cooledDownUntilMs: untilMs,
      };
    }
  }

  loadWebQuotaCacheFromDisk();

  function emptyRateLedger() {
    return {
      version: 1,
      lastAttemptMs: 0,
      lastSuccessMs: 0,
      lastWallMs: 0,
      attempts: [],
      backoffUntilMs: 0,
      consecutiveFailures: 0,
      authHalted: false,
      endpointMissing: false,
    };
  }

  function validateLedgerShape(raw) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return false;
    if (raw.version !== 1) return false;
    const numKeys = ['lastAttemptMs', 'lastSuccessMs', 'lastWallMs', 'backoffUntilMs', 'consecutiveFailures'];
    for (const k of numKeys) {
      if (typeof raw[k] !== 'number' || !Number.isFinite(raw[k]) || raw[k] < 0) return false;
    }
    if (typeof raw.authHalted !== 'boolean' || typeof raw.endpointMissing !== 'boolean') return false;
    if (!Array.isArray(raw.attempts)) return false;
    for (const t of raw.attempts) {
      if (typeof t !== 'number' || !Number.isFinite(t) || t < 0) return false;
    }
    return true;
  }

  function readRateLedger(nowMs) {
    if (!fs.existsSync(ratePath)) {
      return { ok: true, ledger: emptyRateLedger() };
    }
    try {
      const parsed = JSON.parse(fs.readFileSync(ratePath, 'utf-8'));
      if (!validateLedgerShape(parsed)) {
        return { ok: false, reason: 'ledger_corrupted', ledger: null };
      }
      const maxRecorded = Math.max(
        parsed.lastAttemptMs,
        parsed.lastSuccessMs,
        parsed.lastWallMs,
        ...(parsed.attempts.length ? parsed.attempts : [0]),
      );
      if (maxRecorded > 0 && nowMs + 1000 < maxRecorded) {
        return { ok: false, reason: 'clock_rollback', ledger: parsed };
      }
      return { ok: true, ledger: parsed };
    } catch {
      return { ok: false, reason: 'ledger_corrupted', ledger: null };
    }
  }

  function writeRateLedgerAtomic(ledger) {
    const clean = {
      version: 1,
      lastAttemptMs: Number(ledger.lastAttemptMs || 0),
      lastSuccessMs: Number(ledger.lastSuccessMs || 0),
      lastWallMs: Number(ledger.lastWallMs || 0),
      attempts: (ledger.attempts || []).map((t) => Number(t)).filter((t) => Number.isFinite(t) && t >= 0),
      backoffUntilMs: Number(ledger.backoffUntilMs || 0),
      consecutiveFailures: Math.max(0, Math.floor(Number(ledger.consecutiveFailures || 0))),
      authHalted: Boolean(ledger.authHalted),
      endpointMissing: Boolean(ledger.endpointMissing),
    };
    fs.mkdirSync(path.dirname(ratePath), { recursive: true });
    const tmp = `${ratePath}.${process.pid}.${++writeSeq}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(clean, null, 2), 'utf-8');
    fs.renameSync(tmp, ratePath);
    return clean;
  }

  function normalizeQuotaSource(val, fallback = 'local') {
    if (val === 'web_preferred' || val === 'local') return val;
    return fallback;
  }

  function loadPrefs() {
    const envSource = normalizeQuotaSource(env.WEBQUOTA_QUOTA_SOURCE, 'local');
    if (!prefsPath || !fs.existsSync(prefsPath)) return { ...DEFAULT_PREFS, quotaSource: envSource };
    try {
      const raw = JSON.parse(fs.readFileSync(prefsPath, 'utf-8'));
      const isLegacyDefaults = !raw.schemaVersion
        && Number(raw.soft5hRequests) === 180
        && Number(raw.soft5hTokensM) === 25;
      return {
        schemaVersion: 2,
        soft5hRequests: isLegacyDefaults
          ? DEFAULT_PREFS.soft5hRequests
          : Math.min(5000, Math.max(20, Number(raw.soft5hRequests) || DEFAULT_PREFS.soft5hRequests)),
        soft5hTokensM: isLegacyDefaults
          ? DEFAULT_PREFS.soft5hTokensM
          : Math.min(1000, Math.max(1, Number(raw.soft5hTokensM) || DEFAULT_PREFS.soft5hTokensM)),
        soft7dRequests: Math.min(50000, Math.max(100, Number(raw.soft7dRequests) || DEFAULT_PREFS.soft7dRequests)),
        soft7dTokensM: Math.min(10000, Math.max(10, Number(raw.soft7dTokensM) || DEFAULT_PREFS.soft7dTokensM)),
        refreshSec: Math.min(120, Math.max(5, Number(raw.refreshSec) || DEFAULT_PREFS.refreshSec)),
        quotaSource: normalizeQuotaSource(raw.quotaSource, envSource),
      };
    } catch {
      return { ...DEFAULT_PREFS, quotaSource: envSource };
    }
  }

  function savePrefs(patch = {}) {
    const cur = loadPrefs();
    const nextSource = normalizeQuotaSource(patch.quotaSource ?? cur.quotaSource, cur.quotaSource);
    const next = {
      schemaVersion: 2,
      soft5hRequests: Math.min(5000, Math.max(20, Number(patch.soft5hRequests ?? cur.soft5hRequests) || cur.soft5hRequests)),
      soft5hTokensM: Math.min(1000, Math.max(1, Number(patch.soft5hTokensM ?? cur.soft5hTokensM) || cur.soft5hTokensM)),
      soft7dRequests: Math.min(50000, Math.max(100, Number(patch.soft7dRequests ?? cur.soft7dRequests) || cur.soft7dRequests)),
      soft7dTokensM: Math.min(10000, Math.max(10, Number(patch.soft7dTokensM ?? cur.soft7dTokensM) || cur.soft7dTokensM)),
      refreshSec: Math.min(120, Math.max(5, Number(patch.refreshSec ?? cur.refreshSec) || cur.refreshSec)),
      quotaSource: nextSource,
    };
    if (prefsPath) {
      fs.mkdirSync(path.dirname(prefsPath), { recursive: true });
      const tmp = `${prefsPath}.${process.pid}.${++writeSeq}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(next, null, 2), 'utf-8');
      fs.renameSync(tmp, prefsPath);
    }
    if (nextSource !== cur.quotaSource) {
      configEpoch += 1;
      webQuotaCache.clear();
      saveWebQuotaCacheAtomic();
      if (nextSource === 'web_preferred') {
        const nowMs = nowFn();
        const r = readRateLedger(nowMs);
        if (r.ok && r.ledger.endpointMissing) {
          r.ledger.endpointMissing = false;
          writeRateLedgerAtomic(r.ledger);
        }
      }
    }
    return next;
  }

  function globalConfigGen(prefs) {
    return `${paths.root}|${paths.gatewayHost}:${paths.gatewayPort}|${prefs.quotaSource}|${configEpoch}`;
  }

  function accountConfigGen(rawAcc, globalGen) {
    const label = String(rawAcc?.label || '');
    return `${globalGen}:${String(rawAcc?.status || 'unknown')}:${rawAcc?.authuser ?? 0}:${rawAcc?.has_osid ? 1 : 0}:${detectTierGroup(label)}`;
  }

  function buildRateMeta(nowMs, quotaSource) {
    if (quotaSource !== 'web_preferred') {
      return {
        mode: 'local',
        effectiveSource: 'local',
        hourlyUsed: 0,
        hourlyLimit: QUOTA_HOURLY_MAX,
        nextRefreshAtMs: null,
        lastAttemptMs: null,
        lastSuccessMs: null,
        backoffUntilMs: null,
        status: lastQuotaFetchStatus === 'not_supported_404' ? 'not_supported_404' : 'local_only',
        clockSkew: false,
        clockSkewSec: 0,
        rateFilePath: ratePath,
      };
    }

    const r = readRateLedger(nowMs);
    if (!r.ok) {
      return {
        mode: 'web_preferred',
        effectiveSource: 'local',
        hourlyUsed: 0,
        hourlyLimit: QUOTA_HOURLY_MAX,
        nextRefreshAtMs: null,
        lastAttemptMs: r.ledger?.lastAttemptMs || null,
        lastSuccessMs: r.ledger?.lastSuccessMs || null,
        backoffUntilMs: null,
        status: r.reason,
        clockSkew: lastClockSkew.clockSkew,
        clockSkewSec: lastClockSkew.clockSkewSec,
        rateFilePath: ratePath,
      };
    }

    const ledger = r.ledger;
    const recent = ledger.attempts
      .filter((t) => t > nowMs - QUOTA_HOURLY_WINDOW_MS && t <= nowMs + 1000)
      .sort((a, b) => a - b);

    let status = 'idle';
    let nextRefreshAtMs = nowMs;
    if (ledger.authHalted) {
      status = 'auth_error';
      nextRefreshAtMs = null;
    } else if (ledger.endpointMissing) {
      status = 'not_supported_404';
      nextRefreshAtMs = null;
    } else {
      const gates = [nowMs];
      if (ledger.lastAttemptMs > 0) gates.push(ledger.lastAttemptMs + QUOTA_MIN_INTERVAL_MS);
      if (ledger.lastSuccessMs > 0) gates.push(ledger.lastSuccessMs + QUOTA_TTL_MS);
      if (ledger.backoffUntilMs > 0) gates.push(ledger.backoffUntilMs);
      if (recent.length >= QUOTA_HOURLY_MAX) gates.push(recent[0] + QUOTA_HOURLY_WINDOW_MS);
      nextRefreshAtMs = Math.max(...gates);

      if (ledger.backoffUntilMs > nowMs) {
        status = 'backoff';
      } else if (recent.length >= QUOTA_HOURLY_MAX) {
        status = 'hourly_limited';
      } else if (nextRefreshAtMs > nowMs) {
        status = ledger.lastSuccessMs > 0 ? 'ok' : 'cooldown';
      } else if (ledger.lastSuccessMs > 0) {
        status = 'ready';
      }
    }

    const activeBrokenQueries = [];
    for (const [k, bq] of brokenQueries.entries()) {
      if (bq && bq.untilMs > nowMs) {
        activeBrokenQueries.push({
          key: k,
          accountId: bq.id,
          authuser: bq.authuser,
          untilMs: bq.untilMs,
          reasonCode: bq.reasonCode,
        });
      } else {
        brokenQueries.delete(k);
      }
    }

    const fallbackAccounts = [];
    let effectiveSource = 'local';
    for (const entry of webQuotaCache.values()) {
      const ageMs = entry?.observedAtMs ? Math.max(0, nowMs - entry.observedAtMs) : Infinity;
      if (!entry?.isStale && ageMs < QUOTA_TTL_MS) {
        effectiveSource = 'web';
      } else if (effectiveSource === 'local' && ageMs <= 60 * 60 * 1000) {
        effectiveSource = 'web_stale';
      }
      if (entry?.fallbackReason || entry?.source === 'web_html_fallback') {
        fallbackAccounts.push({
          accountId: entry.localId,
          source: entry.source || 'web_html_fallback',
          fallbackReason: entry.fallbackReason || null,
        });
      }
    }

    return {
      mode: 'web_preferred',
      effectiveSource,
      hourlyUsed: recent.length,
      hourlyLimit: QUOTA_HOURLY_MAX,
      nextRefreshAtMs,
      lastAttemptMs: ledger.lastAttemptMs || null,
      lastSuccessMs: ledger.lastSuccessMs || null,
      backoffUntilMs: ledger.backoffUntilMs > nowMs ? ledger.backoffUntilMs : null,
      status,
      clockSkew: lastClockSkew.clockSkew,
      clockSkewSec: lastClockSkew.clockSkewSec,
      brokenQueryCount: activeBrokenQueries.length,
      brokenQueries: activeBrokenQueries,
      fallbackAccounts,
      rateFilePath: ratePath,
    };
  }

  function markAllCachedStale() {
    let changed = false;
    for (const [id, entry] of webQuotaCache.entries()) {
      if (entry && !entry.isStale) {
        webQuotaCache.set(id, { ...entry, isStale: true });
        changed = true;
      }
    }
    if (changed) saveWebQuotaCacheAtomic();
  }

  async function maybeFetchWebQuota(rawCookies, prefs) {
    if (prefs.quotaSource !== 'web_preferred') {
      return { executed: false, reason: 'quota_source_local' };
    }
    const enabledRaw = (rawCookies || []).filter((a) => a.status === 'enabled');
    if (enabledRaw.length === 0) {
      return { executed: false, reason: 'no_enabled_accounts' };
    }

    if (inFlightQuotaPromise) {
      return inFlightQuotaPromise;
    }

    const run = async () => {
      const nowMs = nowFn();
      const readRes = readRateLedger(nowMs);
      if (!readRes.ok) {
        lastQuotaFetchStatus = readRes.reason;
        return { executed: false, reason: readRes.reason };
      }

      const ledger = readRes.ledger;
      if (ledger.authHalted) {
        lastQuotaFetchStatus = 'auth_error';
        return { executed: false, reason: 'auth_error' };
      }
      if (ledger.endpointMissing) {
        lastQuotaFetchStatus = 'not_supported_404';
        return { executed: false, reason: 'not_supported_404' };
      }
      if (ledger.backoffUntilMs > nowMs) {
        lastQuotaFetchStatus = 'backoff';
        return { executed: false, reason: 'backoff' };
      }
      if (ledger.lastAttemptMs > 0 && (nowMs - ledger.lastAttemptMs) < QUOTA_MIN_INTERVAL_MS) {
        lastQuotaFetchStatus = 'min_interval_900s';
        return { executed: false, reason: 'min_interval_900s' };
      }
      if (ledger.lastSuccessMs > 0 && (nowMs - ledger.lastSuccessMs) < QUOTA_TTL_MS) {
        lastQuotaFetchStatus = 'ttl_900s';
        return { executed: false, reason: 'ttl_900s' };
      }

      const recent = ledger.attempts
        .filter((t) => t > nowMs - QUOTA_HOURLY_WINDOW_MS && t <= nowMs + 1000)
        .sort((a, b) => a - b);
      if (recent.length >= QUOTA_HOURLY_MAX) {
        lastQuotaFetchStatus = 'hourly_cap_4';
        return { executed: false, reason: 'hourly_cap_4' };
      }

      // Atomic persistence BEFORE issuing the upstream call (timeout/cancel still consumes budget)
      recent.push(nowMs);
      ledger.attempts = recent;
      ledger.lastAttemptMs = nowMs;
      ledger.lastWallMs = nowMs;
      writeRateLedgerAtomic(ledger);

      const globalGen = globalConfigGen(prefs);
      const genById = new Map();
      for (const rc of rawCookies || []) {
        genById.set(Number(rc.id), accountConfigGen(rc, globalGen));
      }

      try {
        let rawPayloadData = null;

        if (quotaTransport === 'graphql' && fetchFn) {
          const dbAccounts = readPoolAccountsFromDb(paths.dbPath);
          const accPayloads = [];
          for (const rc of enabledRaw) {
            const dbAcc = dbAccounts.get(Number(rc.id));
            const enriched = {
              ...rc,
              cookie: rc.cookie || dbAcc?.cookie || '',
              authuser: rc.authuser ?? dbAcc?.authuser ?? 0,
              proxy: rc.proxy ?? dbAcc?.proxy ?? null,
              proxyEnabled: rc.proxyEnabled ?? dbAcc?.proxyEnabled ?? false,
              pooled: rc.pooled ?? dbAcc?.pooled ?? false,
            };
            try {
              const usage = await fetchAccountUsageWithFallback(enriched, { nowMs, timeoutMs: QUOTA_TIMEOUT_MS });
              accPayloads.push(adaptPoolsToAccountPayload(enriched, usage, {
                source: usage.source,
                fallbackReason: usage.fallbackReason,
                cooledDownUntilMs: usage.cooledDownUntilMs,
              }));
            } catch (err) {
              if (err?.status === 429) {
                const retryMs = parseRetryAfterMs(err.retryAfter, nowMs);
                const waitMs = retryMs !== null ? Math.max(QUOTA_MIN_INTERVAL_MS, retryMs) : QUOTA_429_DEFAULT_MS;
                ledger.consecutiveFailures += 1;
                ledger.backoffUntilMs = nowMs + waitMs;
                writeRateLedgerAtomic(ledger);
                markAllCachedStale();
                lastQuotaFetchStatus = 'rate_limited_429';
                return { executed: true, ok: false, status: 429, reason: 'rate_limited_429' };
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
          rawPayloadData = { now: Math.floor(nowMs / 1000), accounts: accPayloads };
        } else {
          const res = await callGateway('GET', '/admin/api/quota', null, QUOTA_TIMEOUT_MS);
          const status = Number(res?.status || 0);

          if (status === 401 || status === 403) {
            ledger.authHalted = true;
            ledger.consecutiveFailures += 1;
            writeRateLedgerAtomic(ledger);
            markAllCachedStale();
            lastQuotaFetchStatus = 'auth_error';
            return { executed: true, ok: false, status, reason: 'auth_error' };
          }

          if (status === 404) {
            ledger.endpointMissing = true;
            ledger.consecutiveFailures += 1;
            writeRateLedgerAtomic(ledger);
            markAllCachedStale();
            lastQuotaFetchStatus = 'not_supported_404';
            savePrefs({ quotaSource: 'local' });
            return { executed: true, ok: false, status, reason: 'not_supported_404' };
          }

          if (status === 429) {
            const retryMs = parseRetryAfterMs(res?.headers?.['retry-after'], nowMs);
            const waitMs = retryMs !== null ? Math.max(QUOTA_MIN_INTERVAL_MS, retryMs) : QUOTA_429_DEFAULT_MS;
            ledger.consecutiveFailures += 1;
            ledger.backoffUntilMs = nowMs + waitMs;
            writeRateLedgerAtomic(ledger);
            markAllCachedStale();
            lastQuotaFetchStatus = 'rate_limited_429';
            return { executed: true, ok: false, status, reason: 'rate_limited_429' };
          }

          if (status !== 200 || !res?.data) {
            ledger.consecutiveFailures += 1;
            const idx = Math.min(ledger.consecutiveFailures - 1, QUOTA_BACKOFF_MS.length - 1);
            ledger.backoffUntilMs = nowMs + QUOTA_BACKOFF_MS[idx];
            writeRateLedgerAtomic(ledger);
            markAllCachedStale();
            lastQuotaFetchStatus = 'backoff';
            return { executed: true, ok: false, status, reason: 'upstream_5xx' };
          }

          rawPayloadData = res.data;

          // Per-account GraphQL/schema error fallback when a safe fetchFn/egress & cookie are available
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
                  const enriched = {
                    ...rc,
                    id: Number(acc.id),
                    label: acc.label || rc.label,
                    cookie: rc.cookie || dbAcc?.cookie || '',
                    authuser: rc.authuser ?? dbAcc?.authuser ?? 0,
                    proxy: rc.proxy ?? dbAcc?.proxy ?? null,
                    proxyEnabled: rc.proxyEnabled ?? dbAcc?.proxyEnabled ?? false,
                    pooled: rc.pooled ?? dbAcc?.pooled ?? false,
                  };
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
        }

        const adapted = adaptQuotaResponse(rawPayloadData, { observedAtMs: nowMs, nowMs });
        if (!adapted.valid) {
          ledger.consecutiveFailures += 1;
          const idx = Math.min(ledger.consecutiveFailures - 1, QUOTA_BACKOFF_MS.length - 1);
          ledger.backoffUntilMs = nowMs + QUOTA_BACKOFF_MS[idx];
          writeRateLedgerAtomic(ledger);
          markAllCachedStale();
          lastQuotaFetchStatus = 'backoff';
          return { executed: true, ok: false, status: 200, reason: 'invalid_payload' };
        }

        lastClockSkew = {
          clockSkew: adapted.clockSkew,
          clockSkewSec: adapted.clockSkewSec,
        };

        const seenIds = new Set();
        for (const [idStr, entry] of Object.entries(adapted.byAccount)) {
          const numId = Number(idStr);
          seenIds.add(numId);
          const expectedGen = genById.get(numId);
          if (!expectedGen) continue;
          const prev = webQuotaCache.get(numId);
          if (!entry.accountError) {
            const nextBuckets = {};
            const prevValid = prev && !prev.isStale && prev.configGeneration === expectedGen;
            for (const [w, b] of Object.entries(entry.buckets || {})) {
              const prevBucket = prevValid ? prev.buckets?.[w] : null;
              const lastDeltaPercent = computeBucketLastDelta(prevBucket, b);
              nextBuckets[w] = makeWhitelistedBucket({ ...b, lastDeltaPercent });
            }
            webQuotaCache.set(numId, {
              ...entry,
              buckets: nextBuckets,
              configGeneration: expectedGen,
              isStale: false,
            });
          } else if (prev && prev.configGeneration === expectedGen && prev.buckets && Object.keys(prev.buckets).length > 0) {
            // Partial single-account failure (including consecutive failures): preserve original buckets & observedAtMs
            webQuotaCache.set(numId, {
              ...prev,
              isStale: true,
              accountError: entry.accountError,
            });
          } else {
            webQuotaCache.set(numId, {
              ...entry,
              configGeneration: expectedGen,
              isStale: false,
            });
          }
        }

        // Enabled accounts omitted from this batch must also transition to stale
        for (const [cachedId, prev] of webQuotaCache.entries()) {
          if (!seenIds.has(cachedId) && genById.has(cachedId) && prev.configGeneration === genById.get(cachedId)) {
            webQuotaCache.set(cachedId, { ...prev, isStale: true });
          }
        }

        ledger.lastSuccessMs = nowMs;
        ledger.consecutiveFailures = 0;
        ledger.backoffUntilMs = 0;
        ledger.authHalted = false;
        ledger.endpointMissing = false;
        writeRateLedgerAtomic(ledger);
        saveWebQuotaCacheAtomic();
        lastQuotaFetchStatus = 'ok';
        return { executed: true, ok: true, status: 200 };
      } catch {
        ledger.consecutiveFailures += 1;
        const idx = Math.min(ledger.consecutiveFailures - 1, QUOTA_BACKOFF_MS.length - 1);
        ledger.backoffUntilMs = nowMs + QUOTA_BACKOFF_MS[idx];
        writeRateLedgerAtomic(ledger);
        markAllCachedStale();
        lastQuotaFetchStatus = 'backoff';
        return { executed: true, ok: false, status: 0, reason: 'timeout_or_network' };
      }
    };

    inFlightQuotaPromise = run().finally(() => {
      inFlightQuotaPromise = null;
    });
    return inFlightQuotaPromise;
  }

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

  async function getOverview({ visible = true } = {}) {
    const nowMs = nowFn();
    const nowSec = Math.floor(nowMs / 1000);
    let prefs = loadPrefs();

    const [relayRes, cookiesRes, usageRes, cfgRes, proxiesRes] = await Promise.allSettled([
      httpJson({ host: paths.relayHost, port: paths.relayPort, method: 'GET', reqPath: '/_relay/health', timeoutMs: 2500 }),
      callGateway('GET', '/admin/api/cookies', null, 3500),
      callGateway('GET', '/admin/api/usage', null, 3500),
      callGateway('GET', '/admin/api/config', null, 3500),
      callGateway('GET', '/admin/api/proxies', null, 3500),
    ]);

    const relayUp = relayRes.status === 'fulfilled' && relayRes.value.status === 200 && relayRes.value.data?.ok === true;
    const gatewayUp = cookiesRes.status === 'fulfilled' && cookiesRes.value.status === 200;

    const dbMetrics = queryLocalDbMetrics(paths.dbPath, nowSec);
    const rawCookies = gatewayUp ? (cookiesRes.value.data?.items || []) : [];

    // Purge disabled or stale-generation account caches before potentially refreshing
    const preGen = globalConfigGen(prefs);
    const activeIds = new Set();
    let purgedAny = false;
    for (const item of rawCookies) {
      const id = Number(item.id);
      activeIds.add(id);
      if (item.status !== 'enabled') {
        if (webQuotaCache.delete(id)) purgedAny = true;
      } else {
        const expected = accountConfigGen(item, preGen);
        const cached = webQuotaCache.get(id);
        if (cached && cached.configGeneration !== expected) {
          webQuotaCache.delete(id);
          purgedAny = true;
        }
      }
    }
    for (const cachedId of webQuotaCache.keys()) {
      if (!activeIds.has(cachedId)) {
        webQuotaCache.delete(cachedId);
        purgedAny = true;
      }
    }
    if (purgedAny) saveWebQuotaCacheAtomic();

    if (prefs.quotaSource === 'web_preferred' && visible !== false && gatewayUp) {
      await maybeFetchWebQuota(rawCookies, prefs);
      prefs = loadPrefs();
    }

    const postGen = globalConfigGen(prefs);
    const accounts = rawCookies
      .map((item) => {
        const accGen = accountConfigGen(item, postGen);
        const cached = item.status === 'enabled' ? webQuotaCache.get(Number(item.id)) : null;
        return sanitizeAccount(item, dbMetrics.byAccount[String(item.id)], prefs, {
          nowSec,
          nowMs,
          cachedEntry: cached,
          configGeneration: accGen,
          quotaSource: prefs.quotaSource,
        });
      })
      .sort((a, b) => {
        if (a.status !== b.status) return a.status === 'enabled' ? -1 : 1;
        return Number(a.authuser ?? 99) - Number(b.authuser ?? 99);
      });

    const usageItems = usageRes.status === 'fulfilled' && usageRes.value.status === 200
      ? (usageRes.value.data?.items || [])
      : [];

    const rawCfg = cfgRes.status === 'fulfilled' && cfgRes.value.status === 200
      ? (cfgRes.value.data?.config || {})
      : {};

    const safeConfig = {
      webChannel: Boolean(rawCfg.web_channel),
      multiTurn: Boolean(rawCfg.multi_turn),
      autoDeleteConversation: Boolean(rawCfg.auto_delete_conversation),
      strictModel: Boolean(rawCfg.strict_model),
      proxyCooldownMin: Number(rawCfg.proxy_cooldown_min ?? 1),
      perIpConcurrent: Number(rawCfg.per_ip_concurrent ?? 0),
      perIpRpm: Number(rawCfg.per_ip_rpm ?? 0),
      perIpRph: Number(rawCfg.per_ip_rph ?? 0),
    };

    const rawProxies = proxiesRes.status === 'fulfilled' && proxiesRes.value.status === 200
      ? (Array.isArray(proxiesRes.value.data) ? proxiesRes.value.data : (proxiesRes.value.data?.items || proxiesRes.value.data?.proxies || []))
      : [];
    const proxies = rawProxies.map((p) => ({
      id: p.id,
      name: String(p.name || `#${p.id}`),
      enabled: p.enabled !== false,
      failCount: Number(p.fail_count || 0),
      status: String(p.status || 'ok'),
      lastError: String(p.last_error || ''),
    }));

    const enabledAccounts = accounts.filter((a) => a.status === 'enabled');
    const enabledCount = enabledAccounts.length;
    const total5hSuccess = accounts.reduce((s, a) => s + a.win5h.success, 0);
    const total5hTokens = accounts.reduce((s, a) => s + a.win5h.totalTokens, 0);
    const total24hSuccess = accounts.reduce((s, a) => s + a.win24h.success, 0);
    const total7dSuccess = accounts.reduce((s, a) => s + a.win7d.success, 0);
    const total7dTokens = accounts.reduce((s, a) => s + a.win7d.totalTokens, 0);

    // Weighted pool remaining quotas across enabled accounts
    const pool5hCapTokens = enabledAccounts.reduce((s, a) => s + a.estimate.cap5hTokens, 0);
    const pool5hRemainTokens = enabledAccounts.reduce((s, a) => s + a.estimate.remain5hTokens, 0);
    const pool5hCapRequests = enabledAccounts.reduce((s, a) => s + a.estimate.cap5hRequests, 0);
    const pool5hRemainRequests = enabledAccounts.reduce((s, a) => s + a.estimate.remain5hRequests, 0);
    const pool5hUsedTokens = enabledAccounts.reduce((s, a) => s + a.win5h.totalTokens, 0);
    const pool5hUsedRequests = enabledAccounts.reduce((s, a) => s + a.win5h.success, 0);
    const pool5hRemainPct = pool5hCapTokens > 0
      ? Math.round(enabledAccounts.reduce((s, a) => s + (a.estimate.remain5hPct * a.estimate.cap5hTokens), 0) / pool5hCapTokens)
      : 0;

    const pool7dCapTokens = enabledAccounts.reduce((s, a) => s + a.estimate.cap7dTokens, 0);
    const pool7dRemainTokens = enabledAccounts.reduce((s, a) => s + a.estimate.remain7dTokens, 0);
    const pool7dCapRequests = enabledAccounts.reduce((s, a) => s + a.estimate.cap7dRequests, 0);
    const pool7dRemainRequests = enabledAccounts.reduce((s, a) => s + a.estimate.remain7dRequests, 0);
    const pool7dUsedTokens = enabledAccounts.reduce((s, a) => s + a.win7d.totalTokens, 0);
    const pool7dUsedRequests = enabledAccounts.reduce((s, a) => s + a.win7d.success, 0);
    const pool7dRemainPct = pool7dCapTokens > 0
      ? Math.round(enabledAccounts.reduce((s, a) => s + (a.estimate.remain7dPct * a.estimate.cap7dTokens), 0) / pool7dCapTokens)
      : 0;

    const release5hCandidates = enabledAccounts
      .map((a) => a.win5h.nextReleaseSec)
      .filter((v) => v !== null && v !== undefined);
    const earliest5hReleaseSec = release5hCandidates.length ? Math.min(...release5hCandidates) : null;

    const release7dCandidates = enabledAccounts
      .map((a) => a.win7d.nextReleaseSec)
      .filter((v) => v !== null && v !== undefined);
    const earliest7dReleaseSec = release7dCandidates.length ? Math.min(...release7dCandidates) : null;

    const activeUltraCount = enabledAccounts.filter((a) => a.tier === 'ultra').length;
    const activeProCount = enabledAccounts.filter((a) => a.tier === 'pro').length;
    const cooldownCount = enabledAccounts.filter((a) => a.win5h.cooldownActive).length;

    const webPool5h = aggregateWebPoolWindow(accounts, '5h', nowMs);
    const webPool7d = aggregateWebPoolWindow(accounts, 'weekly', nowMs);
    const webQuotaMeta = buildRateMeta(nowMs, prefs.quotaSource);

    return {
      ok: true,
      nowSec,
      nowMs,
      services: {
        gatewayUp,
        relayUp,
        proxyEnabled: relayUp ? Boolean(relayRes.value.data?.proxy_enabled) : true,
        contextLength: relayUp ? Number(relayRes.value.data?.context_length || 1000000) : 1000000,
        dbAvailable: dbMetrics.available,
      },
      summary: {
        totalAccounts: accounts.length,
        enabledAccounts: enabledCount,
        activeUltraCount,
        activeProCount,
        cooldownCount,
        total5hSuccess,
        total5hTokens,
        total24hSuccess,
        total7dSuccess,
        total7dTokens,
        successRate24h: dbMetrics.overall24h.successRate,
        pool5h: {
          remainPct: pool5hRemainPct,
          tone: enabledCount === 0 ? 'bad' : remainTone(pool5hRemainPct),
          usedTokens: pool5hUsedTokens,
          capTokens: pool5hCapTokens,
          remainTokens: pool5hRemainTokens,
          usedRequests: pool5hUsedRequests,
          capRequests: pool5hCapRequests,
          remainRequests: pool5hRemainRequests,
          earliestReleaseSec: earliest5hReleaseSec,
        },
        pool7d: {
          remainPct: pool7dRemainPct,
          tone: enabledCount === 0 ? 'bad' : remainTone(pool7dRemainPct),
          usedTokens: pool7dUsedTokens,
          capTokens: pool7dCapTokens,
          remainTokens: pool7dRemainTokens,
          usedRequests: pool7dUsedRequests,
          capRequests: pool7dCapRequests,
          remainRequests: pool7dRemainRequests,
          earliestReleaseSec: earliest7dReleaseSec,
        },
        webPool5h,
        webPool7d,
      },
      webQuotaMeta,
      accounts,
      usage: usageItems,
      proxies,
      config: safeConfig,
      hourly12h: dbMetrics.hourly12h,
      daily7d: dbMetrics.daily7d,
      videoQuota: videoCache,
      prefs,
    };
  }

  async function refreshWebQuota({ visible = true } = {}) {
    const nowMs = nowFn();
    const prefs = loadPrefs();
    if (prefs.quotaSource !== 'web_preferred') {
      return { ok: false, skipped: true, reason: 'quota_source_local', webQuotaMeta: buildRateMeta(nowMs, prefs.quotaSource) };
    }
    if (visible === false) {
      return { ok: false, skipped: true, reason: 'hidden_background', webQuotaMeta: buildRateMeta(nowMs, prefs.quotaSource) };
    }
    const cookiesRes = await callGateway('GET', '/admin/api/cookies', null, 3500);
    if (cookiesRes.status !== 200) {
      return { ok: false, skipped: true, reason: 'gateway_unavailable', webQuotaMeta: buildRateMeta(nowMs, prefs.quotaSource) };
    }
    const rawCookies = cookiesRes.data?.items || [];
    const res = await maybeFetchWebQuota(rawCookies, prefs);
    const updatedPrefs = loadPrefs();
    return {
      ok: Boolean(res?.ok),
      skipped: !res?.executed,
      reason: res?.reason || null,
      webQuotaMeta: buildRateMeta(nowFn(), updatedPrefs.quotaSource),
    };
  }

  function resetWebQuotaAuth() {
    const nowMs = nowFn();
    const r = readRateLedger(nowMs);
    if (!r.ok) {
      return { ok: false, reason: r.reason };
    }
    r.ledger.authHalted = false;
    r.ledger.backoffUntilMs = 0;
    r.ledger.consecutiveFailures = 0;
    writeRateLedgerAtomic(r.ledger);
    lastQuotaFetchStatus = 'idle';
    return { ok: true, webQuotaMeta: buildRateMeta(nowMs, loadPrefs().quotaSource) };
  }

  async function toggleAccount(accountId, enabled) {
    const id = Number(accountId);
    if (!Number.isInteger(id) || id <= 0) {
      throw new Error('无效的账号编号');
    }
    const status = enabled ? 'enabled' : 'disabled';
    const res = await callGateway('PATCH', `/admin/api/cookies/${id}`, { status }, 6000);
    if (res.status < 200 || res.status >= 300) {
      throw new Error(res.data?.error || `切换账号状态失败 (HTTP ${res.status})`);
    }
    webQuotaCache.delete(id);
    for (const k of brokenQueries.keys()) {
      if (k.startsWith(`${id}/`)) brokenQueries.delete(k);
    }
    saveWebQuotaCacheAtomic();
    return { ok: true, id, status };
  }

  async function checkAccount(accountId) {
    const id = Number(accountId);
    if (!Number.isInteger(id) || id <= 0) {
      throw new Error('无效的账号编号');
    }
    const res = await callGateway('POST', `/admin/api/cookies/${id}/check`, {}, 25000);
    if (res.status < 200 || res.status >= 300 || !res.data) {
      throw new Error(res.data?.error || `检测失败 (HTTP ${res.status})`);
    }
    return {
      ok: Boolean(res.data.ok),
      id,
      detail: String(res.data.detail || (res.data.ok ? '登录态有效' : '登录态异常')),
      proxyName: String(res.data.proxy_name || ''),
      tookMs: Number(res.data.took_ms || 0),
    };
  }

  async function patchGatewayConfig(patch = {}) {
    const curRes = await callGateway('GET', '/admin/api/config', null, 5000);
    if (curRes.status !== 200 || !curRes.data?.config) {
      throw new Error(`读取网关配置失败 (HTTP ${curRes.status})`);
    }
    const nextCfg = { ...curRes.data.config };
    const allowedBool = {
      webChannel: 'web_channel',
      autoDeleteConversation: 'auto_delete_conversation',
    };
    for (const [k, target] of Object.entries(allowedBool)) {
      if (typeof patch[k] === 'boolean') {
        nextCfg[target] = patch[k];
      }
    }
    const allowedInt = {
      perIpConcurrent: ['per_ip_concurrent', 1, 1000],
      perIpRpm: ['per_ip_rpm', 1, 10000],
      perIpRph: ['per_ip_rph', 1, 100000],
    };
    for (const [k, [target, minV, maxV]] of Object.entries(allowedInt)) {
      if (patch[k] !== undefined && patch[k] !== null) {
        const v = Number(patch[k]);
        if (Number.isFinite(v)) {
          nextCfg[target] = Math.min(maxV, Math.max(minV, Math.round(v)));
        }
      }
    }
    const putRes = await callGateway('PUT', '/admin/api/config', nextCfg, 6000);
    if (putRes.status < 200 || putRes.status >= 300) {
      throw new Error(putRes.data?.error || `保存网关配置失败 (HTTP ${putRes.status})`);
    }
    configEpoch += 1;
    webQuotaCache.clear();
    saveWebQuotaCacheAtomic();
    return { ok: true };
  }

  async function resetProxies() {
    const listRes = await callGateway('GET', '/admin/api/proxies', null, 5000);
    if (listRes.status !== 200) {
      throw new Error(`获取代理池失败 (HTTP ${listRes.status})`);
    }
    const items = Array.isArray(listRes.data)
      ? listRes.data
      : (listRes.data?.items || listRes.data?.proxies || []);
    const resetIds = [];
    for (const p of items) {
      if (p && p.id !== undefined && p.enabled !== false) {
        const r = await callGateway('POST', `/admin/api/proxies/${p.id}/reset`, '', 5000);
        if (r.status >= 200 && r.status < 300) {
          resetIds.push(p.id);
        }
      }
    }
    return { ok: true, resetIds };
  }

  async function refreshVideoQuota() {
    const res = await callGateway('GET', '/admin/api/video-quota', null, 30000);
    if (res.status !== 200 || !res.data) {
      throw new Error(res.data?.error || `视频额度查询失败 (HTTP ${res.status})`);
    }
    videoCache = {
      fetchedAt: Math.floor(Date.now() / 1000),
      accounts: Array.isArray(res.data.accounts) ? res.data.accounts : [],
      note: String(res.data.note || ''),
      windowSeconds: Number(res.data.window_seconds || FIVE_HOURS_SEC),
    };
    return { ok: true, videoQuota: videoCache };
  }

  return {
    paths,
    ratePath,
    getOverview,
    refreshWebQuota,
    resetWebQuotaAuth,
    fetchAccountUsageWithFallback,
    toggleAccount,
    checkAccount,
    patchGatewayConfig,
    resetProxies,
    refreshVideoQuota,
    loadPrefs,
    savePrefs,
  };
}
