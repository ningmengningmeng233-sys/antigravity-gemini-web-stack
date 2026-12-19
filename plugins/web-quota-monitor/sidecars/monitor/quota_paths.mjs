/**
 * Stack path resolution, atomic JSON persistence, admin token lookup,
 * and read-only SQLite telemetry/account queries for web-quota-monitor.
 * Zero hardcoded personal paths or secrets.
 */
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

export const FIVE_HOURS_SEC = 5 * 3600;
export const DAY_SEC = 24 * 3600;
export const WEEK_SEC = 7 * 24 * 3600;
export const COOLDOWN_LOOKBACK_SEC = 15 * 60;

export const DEFAULT_PREFS = Object.freeze({
  schemaVersion: 2,
  soft5hRequests: 600,
  soft5hTokensM: 60,
  soft7dRequests: 3500,
  soft7dTokensM: 350,
  refreshSec: 10,
  quotaSource: 'local',
});

const STACK_MARKERS = ['stack-config.json', path.join('data', 'gemini.db'), 'admin-token.txt', path.join('tools', 'admin-token.txt')];

function hasStackMarker(dir) {
  if (!dir || !fs.existsSync(dir)) return false;
  return STACK_MARKERS.some((rel) => fs.existsSync(path.join(dir, rel)));
}

function collectAncestorCandidates(startDir, maxDepth = 8) {
  const out = [];
  let cur = path.resolve(startDir);
  for (let i = 0; i <= maxDepth; i++) {
    out.push(cur);
    const parent = path.dirname(cur);
    if (!parent || parent === cur) break;
    cur = parent;
  }
  return out;
}

export function resolveStackPaths(env = process.env) {
  let root = process.cwd();
  const explicitRoot = typeof env?.WEBQUOTA_ROOT === 'string' ? env.WEBQUOTA_ROOT.trim() : '';

  if (explicitRoot) {
    root = fs.existsSync(explicitRoot) ? path.resolve(explicitRoot) : explicitRoot;
  } else {
    const seen = new Set();
    const candidates = [
      ...collectAncestorCandidates(process.cwd()),
      ...collectAncestorCandidates(__dirname),
    ];
    for (const cand of candidates) {
      if (seen.has(cand)) continue;
      seen.add(cand);
      if (hasStackMarker(cand)) {
        root = cand;
        break;
      }
    }
  }

  let gatewayHost = '127.0.0.1';
  let gatewayPort = 8083;
  let relayHost = '127.0.0.1';
  let relayPort = 8084;
  let dbPath = path.join(root, 'data', 'gemini.db');

  const stackCfgPath = env?.WEBQUOTA_CONFIG || path.join(root, 'stack-config.json');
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

  if (env?.WEBQUOTA_GATEWAY_PORT && Number(env.WEBQUOTA_GATEWAY_PORT) > 0) {
    gatewayPort = Number(env.WEBQUOTA_GATEWAY_PORT);
  }
  if (env?.WEBQUOTA_RELAY_PORT && Number(env.WEBQUOTA_RELAY_PORT) > 0) {
    relayPort = Number(env.WEBQUOTA_RELAY_PORT);
  }
  if (env?.WEBQUOTA_DB_PATH) {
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

export function writeJsonAtomic(filePath, data, seq = 0) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const tmp = `${filePath}.${process.pid}.${seq}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(data, null, 2), 'utf-8');
  fs.renameSync(tmp, filePath);
}

export function normalizeQuotaSource(val, fallback = 'local') {
  if (val === 'web_preferred' || val === 'local') return val;
  return fallback;
}

export function loadPrefsFromDisk(prefsPath, env = process.env) {
  const envSource = normalizeQuotaSource(env?.WEBQUOTA_QUOTA_SOURCE, 'local');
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

export function readPoolAccountsFromDb(dbPath) {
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

function buildEmptyAccountBucket(accId) {
  return {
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
        byAccount[key] = buildEmptyAccountBucket(accId);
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

    const loadModelCounts = (sinceTs, winKey) => {
      const rows = db.prepare(`
        SELECT account_id, model, COUNT(*) AS cnt, SUM(CASE WHEN status = 200 THEN 1 ELSE 0 END) AS ok_cnt
        FROM requests
        WHERE ts >= ? AND account_id IS NOT NULL
        GROUP BY account_id, model
        ORDER BY cnt DESC
      `).all(sinceTs);
      for (const row of rows) {
        const acc = ensureAcc(row.account_id);
        acc[winKey].models[String(row.model || 'unknown')] = {
          total: Number(row.cnt || 0),
          ok: Number(row.ok_cnt || 0),
        };
      }
    };
    loadModelCounts(since5h, 'win5h');
    loadModelCounts(since7d, 'win7d');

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
