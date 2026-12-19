/**
 * Pure Node stdlib data & control service for the Gemini Web Quota Monitor sidecar.
 * Orchestrates path/DB queries, rate-limited upstream quota fetches, cache lifecycle,
 * and local loopback 8083/8084 controls with zero secrets leaked.
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {
  adaptPoolsToAccountPayload,
  brokenQueryCacheKey,
  createQuotaFetcher,
  isGraphqlSchemaOrQueryError,
  loopbackJson,
  parseGraphqlUsage,
  parseUsageFromPage,
} from './quota_fetcher.mjs';
import {
  DEFAULT_PREFS,
  FIVE_HOURS_SEC,
  loadPrefsFromDisk,
  normalizeQuotaSource,
  queryLocalDbMetrics,
  queryLocalDbProxyState,
  readAdminToken,
  resolveDefaultRateFilePath,
  resolveStackPaths,
  writeJsonAtomic,
} from './quota_paths.mjs';
import {
  applyRate429Backoff,
  applyRateFailureBackoff,
  applyRateSuccess,
  BROKEN_QUERY_COOLDOWN_MS,
  buildRateMeta,
  evaluateRateGate,
  readRateLedger,
  recordRateAttempt,
  writeRateLedgerAtomic,
} from './quota_rate_limit.mjs';
import {
  adaptQuotaResponse,
  aggregateWebPoolWindow,
  computeAccountCapabilities,
  computeBucketLastDelta,
  detectTierGroup,
  extractSyncStatus,
  makeWhitelistedBucket,
  normalizeProxyRecord,
  resolveAccountProxyBinding,
  resolveAccountWebQuota,
  summarizeProxyPool,
} from './quota_snapshot.mjs';

export {
  BROKEN_QUERY_COOLDOWN_MS,
  DEFAULT_PREFS,
  adaptPoolsToAccountPayload,
  brokenQueryCacheKey,
  isGraphqlSchemaOrQueryError,
  loopbackJson,
  parseGraphqlUsage,
  parseUsageFromPage,
  queryLocalDbMetrics,
  queryLocalDbProxyState,
  readAdminToken,
  resolveStackPaths,
};

const PRO_TIER_RATIO = 0.25;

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

  const proxy = resolveAccountProxyBinding(raw, {
    proxyById: opts.proxyById || null,
    dbProxyId: opts.dbProxyId ?? null,
  });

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
    proxyName: proxy.name || String(raw.proxy_name || ''),
    proxy,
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
      reqPct: used5hReqPct,
      tokPct: used5hTokPct,
      pressurePct: used5hPct,
      pressureLevel,
      soft5hRequests: cap5hReq,
      soft5hTokensM: Math.round((cap5hTok / 1_000_000) * 10) / 10,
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

function summarizePoolQuotas(accounts, enabledAccounts, dbMetrics) {
  const sum = (list, fn) => list.reduce((s, a) => s + fn(a), 0);
  const enabledCount = enabledAccounts.length;

  const pool5hCapTokens = sum(enabledAccounts, (a) => a.estimate.cap5hTokens);
  const pool5hRemainTokens = sum(enabledAccounts, (a) => a.estimate.remain5hTokens);
  const pool5hCapRequests = sum(enabledAccounts, (a) => a.estimate.cap5hRequests);
  const pool5hRemainRequests = sum(enabledAccounts, (a) => a.estimate.remain5hRequests);
  const pool5hUsedTokens = sum(enabledAccounts, (a) => a.win5h.totalTokens);
  const pool5hUsedRequests = sum(enabledAccounts, (a) => a.win5h.success);
  const pool5hRemainPct = pool5hCapTokens > 0
    ? Math.round(sum(enabledAccounts, (a) => a.estimate.remain5hPct * a.estimate.cap5hTokens) / pool5hCapTokens)
    : 0;

  const pool7dCapTokens = sum(enabledAccounts, (a) => a.estimate.cap7dTokens);
  const pool7dRemainTokens = sum(enabledAccounts, (a) => a.estimate.remain7dTokens);
  const pool7dCapRequests = sum(enabledAccounts, (a) => a.estimate.cap7dRequests);
  const pool7dRemainRequests = sum(enabledAccounts, (a) => a.estimate.remain7dRequests);
  const pool7dUsedTokens = sum(enabledAccounts, (a) => a.win7d.totalTokens);
  const pool7dUsedRequests = sum(enabledAccounts, (a) => a.win7d.success);
  const pool7dRemainPct = pool7dCapTokens > 0
    ? Math.round(sum(enabledAccounts, (a) => a.estimate.remain7dPct * a.estimate.cap7dTokens) / pool7dCapTokens)
    : 0;

  const rel5 = enabledAccounts.map((a) => a.win5h.nextReleaseSec).filter((v) => v !== null && v !== undefined);
  const rel7 = enabledAccounts.map((a) => a.win7d.nextReleaseSec).filter((v) => v !== null && v !== undefined);

  return {
    totalAccounts: accounts.length,
    enabledAccounts: enabledCount,
    activeUltraCount: enabledAccounts.filter((a) => a.tier === 'ultra').length,
    activeProCount: enabledAccounts.filter((a) => a.tier === 'pro').length,
    cooldownCount: enabledAccounts.filter((a) => a.win5h.cooldownActive).length,
    total5hSuccess: sum(accounts, (a) => a.win5h.success),
    total5hTokens: sum(accounts, (a) => a.win5h.totalTokens),
    total24hSuccess: sum(accounts, (a) => a.win24h.success),
    total7dSuccess: sum(accounts, (a) => a.win7d.success),
    total7dTokens: sum(accounts, (a) => a.win7d.totalTokens),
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
      earliestReleaseSec: rel5.length ? Math.min(...rel5) : null,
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
      earliestReleaseSec: rel7.length ? Math.min(...rel7) : null,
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
    || resolveDefaultRateFilePath({ env, dataDir });

  let videoCache = null;
  let configEpoch = 0;
  let writeSeq = 0;
  let inFlightQuotaPromise = null;
  const webQuotaCache = new Map();
  const brokenQueries = new Map();
  let lastClockSkew = { clockSkew: false, clockSkewSec: 0 };
  let lastQuotaFetchStatus = 'idle';

  const fetcher = createQuotaFetcher({
    paths,
    httpJson,
    fetchFn,
    quotaTransport,
    brokenQueryCooldownMs,
    brokenQueries,
    env,
    nowFn,
  });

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
      writeJsonAtomic(webCachePath, { version: 1, configEpoch, clockSkew: lastClockSkew, entries, brokenQueries: bqOut }, ++writeSeq);
    } catch {
      // Ignore optional display cache write failure
    }
  }

  loadWebQuotaCacheFromDisk();

  function loadPrefs() {
    return loadPrefsFromDisk(prefsPath, env);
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
      writeJsonAtomic(prefsPath, next, ++writeSeq);
    }
    if (nextSource !== cur.quotaSource) {
      configEpoch += 1;
      webQuotaCache.clear();
      saveWebQuotaCacheAtomic();
      if (nextSource === 'web_preferred') {
        const nowMs = nowFn();
        const r = readRateLedger(ratePath, nowMs);
        if (r.ok && r.ledger.endpointMissing) {
          r.ledger.endpointMissing = false;
          writeRateLedgerAtomic(ratePath, r.ledger, ++writeSeq);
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

  function applyAdaptedAccountsToCache(adapted, rawCookies, genById) {
    lastClockSkew = { clockSkew: adapted.clockSkew, clockSkewSec: adapted.clockSkewSec };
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
        webQuotaCache.set(numId, { ...entry, buckets: nextBuckets, configGeneration: expectedGen, isStale: false });
      } else if (prev && prev.configGeneration === expectedGen && prev.buckets && Object.keys(prev.buckets).length > 0) {
        webQuotaCache.set(numId, { ...prev, isStale: true, accountError: entry.accountError });
      } else {
        webQuotaCache.set(numId, { ...entry, configGeneration: expectedGen, isStale: false });
      }
    }
    for (const [cachedId, prev] of webQuotaCache.entries()) {
      if (!seenIds.has(cachedId) && genById.has(cachedId) && prev.configGeneration === genById.get(cachedId)) {
        webQuotaCache.set(cachedId, { ...prev, isStale: true });
      }
    }
    void rawCookies;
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
      const readRes = readRateLedger(ratePath, nowMs);
      if (!readRes.ok) {
        lastQuotaFetchStatus = readRes.reason;
        return { executed: false, reason: readRes.reason };
      }
      const ledger = readRes.ledger;
      const gate = evaluateRateGate(ledger, nowMs);
      if (!gate.allowed) {
        lastQuotaFetchStatus = gate.reason;
        return { executed: false, reason: gate.reason };
      }

      // Atomic persistence BEFORE issuing the upstream call (timeout/cancel still consumes budget)
      recordRateAttempt(ledger, gate.recent, nowMs);
      writeRateLedgerAtomic(ratePath, ledger, ++writeSeq);

      const globalGen = globalConfigGen(prefs);
      const genById = new Map();
      for (const rc of rawCookies || []) {
        genById.set(Number(rc.id), accountConfigGen(rc, globalGen));
      }

      try {
        const fetchRes = await fetcher.fetchUpstreamQuotaPayload({ rawCookies, enabledRaw, nowMs });
        if (fetchRes.kind === 'error') {
          if (fetchRes.reason === 'auth_error') {
            ledger.authHalted = true;
            ledger.consecutiveFailures += 1;
            writeRateLedgerAtomic(ratePath, ledger, ++writeSeq);
            markAllCachedStale();
            lastQuotaFetchStatus = 'auth_error';
            return { executed: true, ok: false, status: fetchRes.status, reason: 'auth_error' };
          }
          if (fetchRes.reason === 'not_supported_404') {
            ledger.endpointMissing = true;
            ledger.consecutiveFailures += 1;
            writeRateLedgerAtomic(ratePath, ledger, ++writeSeq);
            markAllCachedStale();
            lastQuotaFetchStatus = 'not_supported_404';
            savePrefs({ quotaSource: 'local' });
            return { executed: true, ok: false, status: 404, reason: 'not_supported_404' };
          }
          if (fetchRes.reason === 'rate_limited_429') {
            applyRate429Backoff(ledger, fetchRes.retryAfter, nowMs);
            writeRateLedgerAtomic(ratePath, ledger, ++writeSeq);
            markAllCachedStale();
            lastQuotaFetchStatus = 'rate_limited_429';
            return { executed: true, ok: false, status: 429, reason: 'rate_limited_429' };
          }
          applyRateFailureBackoff(ledger, nowMs);
          writeRateLedgerAtomic(ratePath, ledger, ++writeSeq);
          markAllCachedStale();
          lastQuotaFetchStatus = 'backoff';
          return { executed: true, ok: false, status: fetchRes.status, reason: 'upstream_5xx' };
        }

        const adapted = adaptQuotaResponse(fetchRes.payload, { observedAtMs: nowMs, nowMs });
        if (!adapted.valid) {
          applyRateFailureBackoff(ledger, nowMs);
          writeRateLedgerAtomic(ratePath, ledger, ++writeSeq);
          markAllCachedStale();
          lastQuotaFetchStatus = 'backoff';
          return { executed: true, ok: false, status: 200, reason: 'invalid_payload' };
        }

        applyAdaptedAccountsToCache(adapted, rawCookies, genById);
        applyRateSuccess(ledger, nowMs);
        writeRateLedgerAtomic(ratePath, ledger, ++writeSeq);
        saveWebQuotaCacheAtomic();
        lastQuotaFetchStatus = 'ok';
        return { executed: true, ok: true, status: 200 };
      } catch {
        applyRateFailureBackoff(ledger, nowMs);
        writeRateLedgerAtomic(ratePath, ledger, ++writeSeq);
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

  function purgeStaleAccountCaches(rawCookies, prefs) {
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
  }

  function rateMetaFor(nowMs, quotaSource) {
    return buildRateMeta({
      ratePath,
      nowMs,
      quotaSource,
      lastQuotaFetchStatus,
      lastClockSkew,
      brokenQueries,
      webQuotaCache,
    });
  }

  async function getOverview({ visible = true } = {}) {
    const nowMs = nowFn();
    const nowSec = Math.floor(nowMs / 1000);
    let prefs = loadPrefs();

    const [relayRes, cookiesRes, usageRes, cfgRes, proxiesRes] = await Promise.allSettled([
      httpJson({ host: paths.relayHost, port: paths.relayPort, method: 'GET', reqPath: '/_relay/health', timeoutMs: 2500 }),
      fetcher.callGateway('GET', '/admin/api/cookies', null, 3500),
      fetcher.callGateway('GET', '/admin/api/usage', null, 3500),
      fetcher.callGateway('GET', '/admin/api/config', null, 3500),
      fetcher.callGateway('GET', '/admin/api/proxies', null, 3500),
    ]);

    const relayUp = relayRes.status === 'fulfilled' && relayRes.value.status === 200 && relayRes.value.data?.ok === true;
    const gatewayUp = cookiesRes.status === 'fulfilled' && cookiesRes.value.status === 200;

    const dbMetrics = queryLocalDbMetrics(paths.dbPath, nowSec);
    const dbProxyState = queryLocalDbProxyState(paths.dbPath);
    const rawCookies = gatewayUp ? (cookiesRes.value.data?.items || []) : [];

    const gatewayProxiesOk = proxiesRes.status === 'fulfilled' && proxiesRes.value.status === 200;
    const rawProxies = gatewayProxiesOk
      ? (Array.isArray(proxiesRes.value.data) ? proxiesRes.value.data : (proxiesRes.value.data?.items || proxiesRes.value.data?.proxies || []))
      : dbProxyState.proxies;
    const baseProxies = rawProxies.map((p) => {
      const norm = normalizeProxyRecord(p);
      return {
        id: p.id ?? norm.id,
        name: norm.name,
        enabled: norm.enabled,
        failCount: norm.failCount,
        status: norm.status === 'healthy' ? 'ok' : norm.status,
        lastError: norm.lastError,
      };
    });
    const proxyById = new Map();
    for (const p of rawProxies) {
      const norm = normalizeProxyRecord(p);
      if (norm.id > 0) proxyById.set(norm.id, norm);
    }

    purgeStaleAccountCaches(rawCookies, prefs);

    if (prefs.quotaSource === 'web_preferred' && visible !== false && gatewayUp) {
      await maybeFetchWebQuota(rawCookies, prefs);
      prefs = loadPrefs();
    }

    const postGen = globalConfigGen(prefs);
    const accounts = rawCookies
      .map((item) => {
        const accGen = accountConfigGen(item, postGen);
        const cached = item.status === 'enabled' ? webQuotaCache.get(Number(item.id)) : null;
        const dbProxyId = dbProxyState.accountBindings[String(item.id)] ?? null;
        return sanitizeAccount(item, dbMetrics.byAccount[String(item.id)], prefs, {
          nowSec,
          nowMs,
          cachedEntry: cached,
          configGeneration: accGen,
          quotaSource: prefs.quotaSource,
          proxyById,
          dbProxyId,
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

    const proxies = baseProxies;
    const proxyPool = summarizeProxyPool(rawProxies, accounts);

    const enabledAccounts = accounts.filter((a) => a.status === 'enabled');
    const poolSummary = summarizePoolQuotas(accounts, enabledAccounts, dbMetrics);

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
        ...poolSummary,
        webPool5h: aggregateWebPoolWindow(accounts, '5h', nowMs),
        webPool7d: aggregateWebPoolWindow(accounts, 'weekly', nowMs),
      },
      webQuotaMeta: rateMetaFor(nowMs, prefs.quotaSource),
      accounts,
      usage: usageItems,
      proxies,
      proxyPool,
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
      return { ok: false, skipped: true, reason: 'quota_source_local', webQuotaMeta: rateMetaFor(nowMs, prefs.quotaSource) };
    }
    if (visible === false) {
      return { ok: false, skipped: true, reason: 'hidden_background', webQuotaMeta: rateMetaFor(nowMs, prefs.quotaSource) };
    }
    const cookiesRes = await fetcher.callGateway('GET', '/admin/api/cookies', null, 3500);
    if (cookiesRes.status !== 200) {
      return { ok: false, skipped: true, reason: 'gateway_unavailable', webQuotaMeta: rateMetaFor(nowMs, prefs.quotaSource) };
    }
    const rawCookies = cookiesRes.data?.items || [];
    const res = await maybeFetchWebQuota(rawCookies, prefs);
    const updatedPrefs = loadPrefs();
    return {
      ok: Boolean(res?.ok),
      skipped: !res?.executed,
      reason: res?.reason || null,
      webQuotaMeta: rateMetaFor(nowFn(), updatedPrefs.quotaSource),
    };
  }

  function resetWebQuotaAuth() {
    const nowMs = nowFn();
    const r = readRateLedger(ratePath, nowMs);
    if (!r.ok) {
      return { ok: false, reason: r.reason };
    }
    r.ledger.authHalted = false;
    r.ledger.backoffUntilMs = 0;
    r.ledger.consecutiveFailures = 0;
    writeRateLedgerAtomic(ratePath, r.ledger, ++writeSeq);
    lastQuotaFetchStatus = 'idle';
    return { ok: true, webQuotaMeta: rateMetaFor(nowMs, loadPrefs().quotaSource) };
  }

  async function toggleAccount(accountId, enabled) {
    const id = Number(accountId);
    if (!Number.isInteger(id) || id <= 0) {
      throw new Error('无效的账号编号');
    }
    const status = enabled ? 'enabled' : 'disabled';
    const res = await fetcher.callGateway('PATCH', `/admin/api/cookies/${id}`, { status }, 6000);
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
    const res = await fetcher.callGateway('POST', `/admin/api/cookies/${id}/check`, {}, 25000);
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
    const curRes = await fetcher.callGateway('GET', '/admin/api/config', null, 5000);
    if (curRes.status !== 200 || !curRes.data?.config) {
      throw new Error(`读取网关配置失败 (HTTP ${curRes.status})`);
    }
    const nextCfg = { ...curRes.data.config };
    const allowedBool = { webChannel: 'web_channel', autoDeleteConversation: 'auto_delete_conversation' };
    for (const [k, target] of Object.entries(allowedBool)) {
      if (typeof patch[k] === 'boolean') nextCfg[target] = patch[k];
    }
    const allowedInt = {
      perIpConcurrent: ['per_ip_concurrent', 1, 1000],
      perIpRpm: ['per_ip_rpm', 1, 10000],
      perIpRph: ['per_ip_rph', 1, 100000],
    };
    for (const [k, [target, minV, maxV]] of Object.entries(allowedInt)) {
      if (patch[k] !== undefined && patch[k] !== null) {
        const v = Number(patch[k]);
        if (Number.isFinite(v)) nextCfg[target] = Math.min(maxV, Math.max(minV, Math.round(v)));
      }
    }
    const putRes = await fetcher.callGateway('PUT', '/admin/api/config', nextCfg, 6000);
    if (putRes.status < 200 || putRes.status >= 300) {
      throw new Error(putRes.data?.error || `保存网关配置失败 (HTTP ${putRes.status})`);
    }
    configEpoch += 1;
    webQuotaCache.clear();
    saveWebQuotaCacheAtomic();
    return { ok: true };
  }

  async function resetProxies() {
    const listRes = await fetcher.callGateway('GET', '/admin/api/proxies', null, 5000);
    if (listRes.status !== 200) {
      throw new Error(`获取代理池失败 (HTTP ${listRes.status})`);
    }
    const items = Array.isArray(listRes.data)
      ? listRes.data
      : (listRes.data?.items || listRes.data?.proxies || []);
    const resetIds = [];
    for (const p of items) {
      if (p && p.id !== undefined && p.enabled !== false) {
        const r = await fetcher.callGateway('POST', `/admin/api/proxies/${p.id}/reset`, '', 5000);
        if (r.status >= 200 && r.status < 300) resetIds.push(p.id);
      }
    }
    return { ok: true, resetIds };
  }

  async function refreshVideoQuota() {
    const res = await fetcher.callGateway('GET', '/admin/api/video-quota', null, 30000);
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
    fetchAccountUsageWithFallback: fetcher.fetchAccountUsageWithFallback,
    toggleAccount,
    checkAccount,
    patchGatewayConfig,
    resetProxies,
    refreshVideoQuota,
    loadPrefs,
    savePrefs,
  };
}
