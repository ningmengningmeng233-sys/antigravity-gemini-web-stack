/**
 * Pure functions for WO-05 (v4.36.0 /admin/api/quota adapter, bucket math,
 * pool distribution without cross-tier averaging) and WO-06 P1 (read-only
 * model capability & sync status verification).
 * Zero I/O, zero network, zero secrets.
 */

export const QUOTA_WINDOWS = Object.freeze(['5h', 'weekly']);
export const MODEL_FAMILIES = Object.freeze(['hydrogen', 'neon', 'carbon']);
export const QUOTA_TTL_MS = 900 * 1000;
export const STALE_CACHE_MAX_AGE_MS = 60 * 60 * 1000;
export const CLOCK_SKEW_THRESHOLD_MS = 120 * 1000;
export const VERIFY_REMINDER_SEC = 30 * 60;

const BUCKET_WHITELIST_KEYS = Object.freeze([
  'localId',
  'window',
  'leftPct',
  'exactUsedPercent',
  'exactRemainingPercent',
  'lastDeltaPercent',
  'remaining',
  'capacity',
  'resetAtMs',
  'observedAtMs',
  'source',
  'fallbackReason',
  'state',
]);

export function isFiniteNum(v) {
  return typeof v === 'number' && Number.isFinite(v);
}

export function round4(v) {
  return Math.round(v * 10_000) / 10_000;
}

export function clampPct(v) {
  if (!isFiniteNum(v)) return null;
  const clamped = Math.max(0, Math.min(100, v));
  return Math.round(clamped * 100) / 100;
}

export function clampPct4(v) {
  if (!isFiniteNum(v)) return null;
  const clamped = Math.max(0, Math.min(100, v));
  return round4(clamped);
}

export function detectTierGroup(label = '', upstreamTier = null) {
  const txt = String(label || '');
  if (/\bpro\b/i.test(txt) && !/\bultra\b/i.test(txt)) return 'pro';
  if (/\bultra\b/i.test(txt)) return 'ultra';
  if (isFiniteNum(upstreamTier)) {
    const t = Math.trunc(upstreamTier);
    if (t === -1) return 'workspace';
    if (t === 1) return 'free';
    if (t > 1) return 'ultra';
  }
  return 'ultra';
}

export function parseRetryAfterMs(headerVal, nowMs = Date.now()) {
  if (headerVal === null || headerVal === undefined) return null;
  const raw = String(headerVal).trim();
  if (!raw) return null;
  if (/^\d+$/.test(raw)) {
    const sec = Number(raw);
    return Number.isFinite(sec) && sec > 0 ? sec * 1000 : null;
  }
  const parsedMs = Date.parse(raw);
  if (Number.isFinite(parsedMs)) {
    const delta = parsedMs - nowMs;
    return delta > 0 ? delta : null;
  }
  return null;
}

/**
 * Compute remaining percentage following strict priority:
 * 1) 100 - used_percent
 * 2) 100 * (1 - used_ratio)
 * 3) 100 * (remaining / capacity) when capacity > 0
 * Strictly distinguishes 0 from null/missing. Never fills missing with 100.
 */
export function computeBucketLeftPct(rawBucket) {
  if (!rawBucket || typeof rawBucket !== 'object') {
    return { leftPct: null, exactUsedPercent: null, exactRemainingPercent: null, conflict: false, candidates: [] };
  }
  const c1 = isFiniteNum(rawBucket.used_percent) ? clampPct(100 - rawBucket.used_percent) : null;
  const c2 = isFiniteNum(rawBucket.used_ratio) ? clampPct(100 * (1 - rawBucket.used_ratio)) : null;
  const c3 = (isFiniteNum(rawBucket.remaining) && isFiniteNum(rawBucket.capacity) && rawBucket.capacity > 0)
    ? clampPct(100 * (rawBucket.remaining / rawBucket.capacity))
    : null;

  const candidates = [c1, c2, c3].filter((v) => v !== null);
  if (candidates.length === 0) {
    return { leftPct: null, exactUsedPercent: null, exactRemainingPercent: null, conflict: false, candidates: [] };
  }
  const maxVal = Math.max(...candidates);
  const minVal = Math.min(...candidates);
  const conflict = candidates.length >= 2 && (maxVal - minVal) > 1;
  const leftPct = c1 ?? c2 ?? c3;

  const u1 = isFiniteNum(rawBucket.used_percent) ? clampPct4(rawBucket.used_percent) : null;
  const u2 = isFiniteNum(rawBucket.used_ratio) ? clampPct4(100 * rawBucket.used_ratio) : null;
  const u3 = (isFiniteNum(rawBucket.remaining) && isFiniteNum(rawBucket.capacity) && rawBucket.capacity > 0)
    ? clampPct4(100 * (1 - rawBucket.remaining / rawBucket.capacity))
    : null;

  let exactUsedPercent = u1 ?? u2 ?? u3;
  // When gateway provides both 2-decimal used_percent and unrounded used_ratio that agree within 0.01pp,
  // prefer the finer 0.0001% precision from used_ratio if used_percent was rounded to 2 decimals.
  if (u1 !== null && u2 !== null && Math.abs(u1 - u2) <= 0.01) {
    const u1Rounded2 = Math.round(u1 * 100) / 100;
    const u2Rounded2 = Math.round(u2 * 100) / 100;
    if (u1 === u1Rounded2 && u2 !== u2Rounded2) {
      exactUsedPercent = u2;
    }
  }
  const exactRemainingPercent = exactUsedPercent !== null ? clampPct4(100 - exactUsedPercent) : null;

  return { leftPct, exactUsedPercent, exactRemainingPercent, conflict, candidates };
}

/**
 * Compute single-turn remaining delta percentage (in 0.0001% precision) against previous fresh snapshot.
 * Negative values indicate consumption (e.g. -0.04 means 0.04% consumed since last fresh sample).
 * Returns null on first sample or invalid/non-fresh current sample; resets to 0 when window resets.
 */
export function computeBucketLastDelta(prevBucket, currBucket) {
  if (!currBucket || currBucket.state !== 'fresh' || !isFiniteNum(currBucket.exactRemainingPercent)) {
    return null;
  }
  if (!prevBucket || prevBucket.state !== 'fresh' || !isFiniteNum(prevBucket.exactRemainingPercent)) {
    return null;
  }
  if (isFiniteNum(prevBucket.observedAtMs) && isFiniteNum(currBucket.observedAtMs) && currBucket.observedAtMs <= prevBucket.observedAtMs) {
    return isFiniteNum(currBucket.lastDeltaPercent) ? round4(currBucket.lastDeltaPercent) : null;
  }

  const crossedReset = prevBucket.resetAtMs !== null
    && isFiniteNum(currBucket.observedAtMs)
    && currBucket.observedAtMs >= prevBucket.resetAtMs;
  const resetWindowRolled = prevBucket.resetAtMs !== null
    && currBucket.resetAtMs !== null
    && (currBucket.resetAtMs - prevBucket.resetAtMs) > 60_000
    && currBucket.exactRemainingPercent >= prevBucket.exactRemainingPercent;
  const zeroedUsed = currBucket.exactUsedPercent === 0
    && isFiniteNum(prevBucket.exactUsedPercent)
    && prevBucket.exactUsedPercent > 0;

  if (crossedReset || resetWindowRolled || zeroedUsed) {
    return 0;
  }

  return round4(currBucket.exactRemainingPercent - prevBucket.exactRemainingPercent);
}

export function makeWhitelistedBucket(fields) {
  const out = {};
  for (const key of BUCKET_WHITELIST_KEYS) {
    out[key] = fields[key] !== undefined ? fields[key] : null;
  }
  return out;
}

export function sanitizeUpstreamErrorCode(errText) {
  if (!errText) return null;
  const s = String(errText).toLowerCase();
  if (s.includes('workspace')) return 'workspace_unsupported';
  if (s.includes('not signed in') || s.includes('xsrf') || s.includes('login')) return 'not_signed_in';
  if (s.includes('validation_error') || s.includes('usage_query_invalid') || s.includes('persisted') || s.includes('schema') || s.includes('unknown field') || s.includes('cannot query field') || s.includes('query_signature')) return 'graphql_query_invalid';
  if (s.includes('timeout') || s.includes('deadline')) return 'timeout';
  if (s.includes('429') || s.includes('quota')) return 'rate_limited';
  if (s.includes('proxy')) return 'proxy_error';
  return 'account_fetch_failed';
}

export function normalizeQuotaBucket(localId, rawBucket, { serverNowMs, observedAtMs, nowMs, source = 'web', fallbackReason = null }) {
  const windowName = String(rawBucket?.window || '');
  const { leftPct, exactUsedPercent, exactRemainingPercent, conflict } = computeBucketLeftPct(rawBucket);
  const capacity = isFiniteNum(rawBucket?.capacity) && rawBucket.capacity > 0
    ? rawBucket.capacity
    : null;
  let remaining = isFiniteNum(rawBucket?.remaining) ? rawBucket.remaining : null;

  let resetAtMs = null;
  if (isFiniteNum(rawBucket?.resets_at) && rawBucket.resets_at > 0) {
    resetAtMs = Math.round(rawBucket.resets_at * 1000);
  } else if (isFiniteNum(rawBucket?.resets_in_seconds) && rawBucket.resets_in_seconds > 0 && isFiniteNum(serverNowMs)) {
    resetAtMs = Math.round(serverNowMs + rawBucket.resets_in_seconds * 1000);
  }

  let state = 'fresh';
  let finalLeftPct = leftPct;
  let finalExactUsed = exactUsedPercent;
  let finalExactRemaining = exactRemainingPercent;
  let finalLastDelta = isFiniteNum(rawBucket?.lastDeltaPercent) ? round4(rawBucket.lastDeltaPercent) : null;
  if (resetAtMs !== null && nowMs >= resetAtMs) {
    state = 'needs_refresh';
    finalLeftPct = null;
    finalExactUsed = null;
    finalExactRemaining = null;
    finalLastDelta = null;
  } else if (finalLeftPct === null) {
    state = 'unknown';
    finalExactUsed = null;
    finalExactRemaining = null;
    finalLastDelta = null;
  } else if (conflict) {
    state = 'conflict';
  }

  if (capacity === null && remaining === 0 && finalLeftPct !== null && finalLeftPct > 0) {
    remaining = null;
  }

  const resolvedSource = String(rawBucket?.source || source || 'web');
  const resolvedFallback = rawBucket?.fallbackReason ? String(rawBucket.fallbackReason) : (fallbackReason ? String(fallbackReason) : null);

  return makeWhitelistedBucket({
    localId: Number(localId),
    window: windowName,
    leftPct: finalLeftPct,
    exactUsedPercent: finalExactUsed,
    exactRemainingPercent: finalExactRemaining,
    lastDeltaPercent: finalLastDelta,
    remaining,
    capacity,
    resetAtMs,
    observedAtMs,
    source: resolvedSource,
    fallbackReason: resolvedFallback,
    state,
  });
}

/**
 * Adapt v4.36.0 GET /admin/api/quota JSON payload into sanitized per-account records.
 * Raw fields and raw upstream error strings are stripped here and never forwarded.
 */
export function adaptQuotaResponse(payload, { observedAtMs = Date.now(), nowMs = observedAtMs } = {}) {
  if (!payload || typeof payload !== 'object' || !Array.isArray(payload.accounts)) {
    return { valid: false, clockSkew: false, clockSkewSec: 0, serverNowMs: null, byAccount: {} };
  }

  const serverNowMs = isFiniteNum(payload.now) && payload.now > 0 ? Math.round(payload.now * 1000) : null;
  const clockSkewMs = serverNowMs !== null ? Math.abs(serverNowMs - observedAtMs) : 0;
  const clockSkew = clockSkewMs > CLOCK_SKEW_THRESHOLD_MS;
  const clockSkewSec = Math.round(clockSkewMs / 1000);

  const byAccount = {};
  for (const acc of payload.accounts) {
    if (!acc || !isFiniteNum(Number(acc.id))) continue;
    const localId = Number(acc.id);
    const tierGroup = detectTierGroup(acc.label || '', acc.tier);
    const accountError = sanitizeUpstreamErrorCode(acc.error);
    const buckets = {};
    let overageCredits = null;
    let unknownBucketCount = 0;

    const accSource = acc.source ? String(acc.source) : 'web';
    const accFallbackReason = acc.fallback_reason ? String(acc.fallback_reason) : (acc.fallbackReason ? String(acc.fallbackReason) : null);

    if (!accountError && Array.isArray(acc.buckets)) {
      for (const b of acc.buckets) {
        if (!b || typeof b !== 'object') continue;
        const w = String(b.window || '');
        if (w === '5h' || w === 'weekly') {
          buckets[w] = normalizeQuotaBucket(localId, b, {
            serverNowMs,
            observedAtMs,
            nowMs,
            source: accSource,
            fallbackReason: accFallbackReason,
          });
        } else if (w === 'overage_credits') {
          overageCredits = {
            remaining: isFiniteNum(b.remaining) ? b.remaining : null,
            observedAtMs,
          };
        } else {
          unknownBucketCount += 1;
        }
      }
    }

    byAccount[String(localId)] = {
      localId,
      tierGroup,
      observedAtMs,
      accountError,
      source: accSource,
      fallbackReason: accFallbackReason,
      brokenQueryUntilMs: isFiniteNum(acc.brokenQueryUntilMs) ? acc.brokenQueryUntilMs : null,
      buckets,
      overageCredits,
      unknownBucketCount,
    };
  }

  return {
    valid: true,
    clockSkew,
    clockSkewSec,
    serverNowMs,
    byAccount,
  };
}

/**
 * Evaluate a single account's effective webQuota view, handling:
 * - immediate clear when disabled or configGeneration changed
 * - stale fallback up to 60 min OR until resetAtMs (whichever comes first)
 * - crossed reset -> needs_refresh (never guesses 100%)
 */
export function resolveAccountWebQuota({
  account,
  cachedEntry,
  nowMs,
  configGeneration,
  quotaSource = 'local',
}) {
  const localId = Number(account.id);
  const emptyBuckets = {
    '5h': makeWhitelistedBucket({
      localId,
      window: '5h',
      leftPct: null,
      exactUsedPercent: null,
      exactRemainingPercent: null,
      lastDeltaPercent: null,
      remaining: null,
      capacity: null,
      resetAtMs: null,
      observedAtMs: null,
      source: quotaSource === 'web_preferred' ? 'none' : 'local',
      fallbackReason: null,
      state: account.status !== 'enabled' ? 'disabled' : (quotaSource === 'web_preferred' ? 'unknown' : 'local'),
    }),
    weekly: makeWhitelistedBucket({
      localId,
      window: 'weekly',
      leftPct: null,
      exactUsedPercent: null,
      exactRemainingPercent: null,
      lastDeltaPercent: null,
      remaining: null,
      capacity: null,
      resetAtMs: null,
      observedAtMs: null,
      source: quotaSource === 'web_preferred' ? 'none' : 'local',
      fallbackReason: null,
      state: account.status !== 'enabled' ? 'disabled' : (quotaSource === 'web_preferred' ? 'unknown' : 'local'),
    }),
  };

  if (account.status !== 'enabled') {
    return {
      active: false,
      purged: true,
      buckets: emptyBuckets,
      overageCredits: null,
      unknownBucketCount: 0,
      accountError: null,
      source: 'none',
      fallbackReason: null,
      brokenQueryUntilMs: null,
      observedAtMs: null,
    };
  }

  if (quotaSource !== 'web_preferred' || !cachedEntry || cachedEntry.configGeneration !== configGeneration) {
    return {
      active: quotaSource === 'web_preferred',
      purged: Boolean(cachedEntry && cachedEntry.configGeneration !== configGeneration),
      buckets: emptyBuckets,
      overageCredits: null,
      unknownBucketCount: 0,
      accountError: cachedEntry?.configGeneration === configGeneration ? (cachedEntry?.accountError || null) : null,
      source: quotaSource === 'web_preferred' ? 'none' : 'local',
      fallbackReason: null,
      brokenQueryUntilMs: null,
      observedAtMs: null,
    };
  }

  const outBuckets = {};
  for (const w of QUOTA_WINDOWS) {
    const b = cachedEntry.buckets?.[w];
    if (!b) {
      outBuckets[w] = emptyBuckets[w];
      continue;
    }

    const ageMs = isFiniteNum(b.observedAtMs) ? Math.max(0, nowMs - b.observedAtMs) : Infinity;
    const pastReset = b.resetAtMs !== null && nowMs >= b.resetAtMs;
    const pastStaleCap = ageMs > STALE_CACHE_MAX_AGE_MS;
    const pastTtl = ageMs >= QUOTA_TTL_MS;
    const isStaleSample = Boolean(cachedEntry.isStale) || pastTtl;
    const exactRemaining = isFiniteNum(b.exactRemainingPercent)
      ? clampPct4(b.exactRemainingPercent)
      : (isFiniteNum(b.leftPct) ? clampPct4(b.leftPct) : null);
    const exactUsed = isFiniteNum(b.exactUsedPercent)
      ? clampPct4(b.exactUsedPercent)
      : (exactRemaining !== null ? clampPct4(100 - exactRemaining) : null);
    const lastDelta = isFiniteNum(b.lastDeltaPercent) ? round4(b.lastDeltaPercent) : null;
    const fbReason = b.fallbackReason || cachedEntry.fallbackReason || null;

    if (pastReset) {
      outBuckets[w] = makeWhitelistedBucket({
        ...b,
        localId,
        window: w,
        leftPct: null,
        exactUsedPercent: null,
        exactRemainingPercent: null,
        lastDeltaPercent: null,
        fallbackReason: fbReason,
        source: isStaleSample ? 'web_stale' : b.source,
        state: 'needs_refresh',
      });
    } else if (pastStaleCap) {
      outBuckets[w] = makeWhitelistedBucket({
        ...b,
        localId,
        window: w,
        leftPct: null,
        exactUsedPercent: null,
        exactRemainingPercent: null,
        lastDeltaPercent: null,
        fallbackReason: fbReason,
        source: isStaleSample ? 'web_stale' : b.source,
        state: 'needs_refresh',
      });
    } else if (isStaleSample && b.leftPct !== null) {
      outBuckets[w] = makeWhitelistedBucket({
        ...b,
        localId,
        window: w,
        exactUsedPercent: exactUsed,
        exactRemainingPercent: exactRemaining,
        lastDeltaPercent: lastDelta,
        fallbackReason: fbReason,
        source: 'web_stale',
        state: 'stale',
      });
    } else {
      outBuckets[w] = makeWhitelistedBucket({
        ...b,
        localId,
        window: w,
        exactUsedPercent: exactUsed,
        exactRemainingPercent: exactRemaining,
        lastDeltaPercent: lastDelta,
        fallbackReason: fbReason,
      });
    }
  }

  return {
    active: true,
    purged: false,
    buckets: outBuckets,
    overageCredits: cachedEntry.overageCredits || null,
    unknownBucketCount: Number(cachedEntry.unknownBucketCount || 0),
    accountError: cachedEntry.accountError || null,
    source: cachedEntry.isStale ? 'web_stale' : (cachedEntry.source || 'web'),
    fallbackReason: cachedEntry.fallbackReason || null,
    brokenQueryUntilMs: isFiniteNum(cachedEntry.brokenQueryUntilMs) ? cachedEntry.brokenQueryUntilMs : null,
    observedAtMs: cachedEntry.observedAtMs || null,
  };
}

/**
 * Aggregate independent 5h / weekly pool distribution across enabled accounts.
 * NEVER averages across heterogeneous tiers and NEVER sums 5h + weekly.
 */
export function aggregateWebPoolWindow(accounts, windowName, nowMs = Date.now()) {
  const enabled = (accounts || []).filter((a) => a.status === 'enabled');
  const tierGroups = new Map();

  let knownCount = 0;
  let freshCount = 0;
  let staleCount = 0;
  let conflictCount = 0;
  let withRemainingCount = 0;
  let unknownCount = 0;

  const freshVals = [];
  const freshExactRemainingVals = [];
  const freshDeltas = [];
  const freshResets = [];
  let fallbackCount = 0;

  for (const acc of enabled) {
    const b = acc.webQuota?.buckets?.[windowName] || null;
    const tierKey = acc.tierGroup || acc.tier || 'ultra';
    if (!tierGroups.has(tierKey)) {
      tierGroups.set(tierKey, {
        tier: tierKey,
        enabledCount: 0,
        knownCount: 0,
        freshCount: 0,
        staleCount: 0,
        withRemainingCount: 0,
        unknownCount: 0,
        minLeftPct: null,
        maxLeftPct: null,
        earliestResetAtMs: null,
        _vals: [],
        _resets: [],
      });
    }
    const tg = tierGroups.get(tierKey);
    tg.enabledCount += 1;

    const notPastReset = !b || b.resetAtMs === null || nowMs < b.resetAtMs;
    const hasLeft = Boolean(b && isFiniteNum(b.leftPct));
    const isFresh = Boolean(b && b.state === 'fresh' && hasLeft && notPastReset);
    const isStale = Boolean(b && b.state === 'stale' && hasLeft && notPastReset);
    const isConflict = Boolean(b && b.state === 'conflict' && hasLeft && notPastReset);

    if (isFresh || isStale || isConflict) {
      knownCount += 1;
      tg.knownCount += 1;
      if (b.source === 'web_html_fallback' || b.fallbackReason) {
        fallbackCount += 1;
      }
      if (b.leftPct > 0) {
        withRemainingCount += 1;
        tg.withRemainingCount += 1;
      }
      if (isFresh) {
        freshCount += 1;
        tg.freshCount += 1;
        freshVals.push(b.leftPct);
        freshExactRemainingVals.push(isFiniteNum(b.exactRemainingPercent) ? b.exactRemainingPercent : b.leftPct);
        freshDeltas.push(isFiniteNum(b.lastDeltaPercent) ? b.lastDeltaPercent : null);
        tg._vals.push(b.leftPct);
        if (b.resetAtMs !== null) {
          freshResets.push(b.resetAtMs);
          tg._resets.push(b.resetAtMs);
        }
      } else if (isStale) {
        staleCount += 1;
        tg.staleCount += 1;
      } else if (isConflict) {
        conflictCount += 1;
      }
    } else {
      unknownCount += 1;
      tg.unknownCount += 1;
    }
  }

  const byTier = Array.from(tierGroups.values()).map((tg) => ({
    tier: tg.tier,
    enabledCount: tg.enabledCount,
    knownCount: tg.knownCount,
    freshCount: tg.freshCount,
    staleCount: tg.staleCount,
    withRemainingCount: tg.withRemainingCount,
    unknownCount: tg.unknownCount,
    minLeftPct: tg._vals.length ? Math.min(...tg._vals) : null,
    maxLeftPct: tg._vals.length ? Math.max(...tg._vals) : null,
    earliestResetAtMs: tg._resets.length ? Math.min(...tg._resets) : null,
  }));

  const enabledCount = enabled.length;
  return {
    window: windowName,
    enabledCount,
    knownCount,
    freshCount,
    staleCount,
    conflictCount,
    withRemainingCount,
    unknownCount,
    fallbackCount,
    minLeftPct: freshVals.length ? Math.min(...freshVals) : null,
    maxLeftPct: freshVals.length ? Math.max(...freshVals) : null,
    singleFreshExactRemainingPercent: freshCount === 1 ? freshExactRemainingVals[0] : null,
    singleFreshDeltaPercent: freshCount === 1 ? freshDeltas[0] : null,
    earliestResetAtMs: freshResets.length ? Math.min(...freshResets) : null,
    hasHeterogeneousTiers: byTier.length > 1,
    byTier,
    summaryText: `启用 ${enabledCount} · 已知 ${knownCount} · 有余量 ${withRemainingCount} · 未知 ${unknownCount}`,
  };
}

/**
 * WO-06 P1: Extract genuine sync timestamp & source verification from /admin/api/cookies record.
 * NEVER uses last_used_at (generation time) or created_at to fake sync success.
 */
export function extractSyncStatus(raw, nowSec = Math.floor(Date.now() / 1000)) {
  const pickPos = (val) => (Number(val) > 0 && Number.isFinite(Number(val)) ? Number(val) : null);

  const lastSyncAt = pickPos(raw?.synced_at)
    ?? pickPos(raw?.last_synced_at)
    ?? pickPos(raw?.last_sync_at)
    ?? pickPos(raw?.sync_at)
    ?? pickPos(raw?.cookie_synced_at)
    ?? pickPos(raw?.updated_at);

  const explicitSource = String(raw?.sync_source || raw?.source || '').trim();
  const note = String(raw?.note || '').trim();
  const syncSource = explicitSource || note || '';
  const syncSourceVerified = Boolean(lastSyncAt !== null && explicitSource);

  const lastOkAt = pickPos(raw?.last_ok_at);
  const lastUsedAt = pickPos(raw?.last_used_at);
  const lastVerifyAt = (lastSyncAt !== null && lastOkAt !== null)
    ? Math.max(lastSyncAt, lastOkAt)
    : (lastSyncAt ?? lastOkAt);

  const isEnabled = String(raw?.status || '') === 'enabled';
  const verifyAgeSec = lastVerifyAt !== null ? Math.max(0, nowSec - lastVerifyAt) : null;
  const verifyReminder = isEnabled && (lastVerifyAt === null || verifyAgeSec > VERIFY_REMINDER_SEC);

  return {
    lastSyncAt,
    syncSource: syncSource || '未知',
    syncSourceVerified,
    lastOkAt,
    lastUsedAt,
    verifyAgeSec,
    verifyReminder,
  };
}

function summarizeModelFamilyStats(modelsObj, family) {
  let total = 0;
  let ok = 0;
  const re = new RegExp(`\\b${family}\\b`, 'i');
  for (const [name, info] of Object.entries(modelsObj || {})) {
    if (!re.test(name)) continue;
    total += Number(info?.total || 0);
    ok += Number(info?.ok || 0);
  }
  return { total, ok };
}

/**
 * WO-06 P1: Read-only model capability classification for hydrogen / neon / carbon.
 * States:
 * - disabled:    手动停用 (absolute precedence; never auto-re-enables)
 * - unavailable: 暂不可用 (health error / cooldown / 0% quota / recent 0-ok failure)
 * - confirmed:   已确认   (enabled + healthy + positive ok evidence in local history)
 * - unconfirmed: 未确认   (enabled + healthy + no recent evidence yet)
 */
export function computeAccountCapabilities({ account, dbAcc, webQuota }) {
  const out = {};
  const isEnabled = account.status === 'enabled';

  if (!isEnabled) {
    for (const family of MODEL_FAMILIES) {
      out[family] = { status: 'disabled', label: '手动停用', reason: 'account_disabled' };
    }
    return out;
  }

  const health = String(account.health || 'unknown').toLowerCase();
  const badHealth = ['invalid', 'expired', 'error', 'unavailable', 'banned', 'not_signed_in'].includes(health);
  const errStr = String(account.lastError || '').toLowerCase();
  const authBroken = badHealth
    || Number(account.failCount || 0) >= 3
    || errStr.includes('not signed in')
    || errStr.includes('cookie')
    || webQuota?.accountError === 'not_signed_in';

  if (authBroken) {
    for (const family of MODEL_FAMILIES) {
      out[family] = { status: 'unavailable', label: '暂不可用', reason: 'account_unhealthy' };
    }
    return out;
  }

  const b5 = webQuota?.buckets?.['5h'];
  const b7 = webQuota?.buckets?.weekly;
  const webZero5h = Boolean(b5 && (b5.state === 'fresh' || b5.state === 'stale') && b5.leftPct === 0);
  const webZero7d = Boolean(b7 && (b7.state === 'fresh' || b7.state === 'stale') && b7.leftPct === 0);
  const poolExhausted = Boolean(dbAcc?.win5h?.cooldownActive) || webZero5h || webZero7d;

  if (poolExhausted) {
    for (const family of MODEL_FAMILIES) {
      out[family] = { status: 'unavailable', label: '暂不可用', reason: 'quota_exhausted' };
    }
    return out;
  }

  const m5All = dbAcc?.win5h?.models || {};
  const m7All = dbAcc?.win7d?.models || {};

  for (const family of MODEL_FAMILIES) {
    const s5 = summarizeModelFamilyStats(m5All, family);
    const s7 = summarizeModelFamilyStats(m7All, family);
    if (s5.total > 0 && s5.ok === 0) {
      out[family] = { status: 'unavailable', label: '暂不可用', reason: 'recent_model_failure' };
    } else if (s5.ok > 0 || s7.ok > 0) {
      out[family] = {
        status: 'confirmed',
        label: '已确认',
        reason: s5.ok > 0 ? 'recent_5h_ok' : 'recent_7d_ok',
      };
    } else {
      out[family] = { status: 'unconfirmed', label: '未确认', reason: 'no_recent_sample' };
    }
  }
  return out;
}

export const PROXY_DEGRADED_FAIL_THRESHOLD = 3;

function parseOptionalBool(val) {
  if (val === undefined || val === null) return null;
  if (typeof val === 'boolean') return val;
  if (typeof val === 'number') return val !== 0;
  const s = String(val).trim().toLowerCase();
  if (!s) return null;
  if (['false', '0', 'no', 'disabled', 'off'].includes(s)) return false;
  return true;
}

export function classifyProxyStatus({ enabled = true, failCount = 0, rawStatus = '', bound = true } = {}) {
  if (!bound) return 'unbound';
  if (!enabled) return 'disabled';
  const raw = String(rawStatus || '').trim().toLowerCase();
  if (Number(failCount || 0) >= PROXY_DEGRADED_FAIL_THRESHOLD) return 'degraded';
  if (raw && !['ok', 'healthy', 'enabled', 'active'].includes(raw)) return 'degraded';
  return 'healthy';
}

export function normalizeProxyRecord(rawProxy = {}, boundCounts = null) {
  const numId = Number(rawProxy?.id);
  const id = Number.isFinite(numId) && numId > 0 ? numId : 0;
  const name = String(rawProxy?.name || (id > 0 ? `#${id}` : '')).trim() || '未命名出口';
  const parsedEnabled = parseOptionalBool(rawProxy?.enabled);
  const enabled = parsedEnabled === null ? true : parsedEnabled;
  const failCount = Math.max(0, Number(rawProxy?.failCount ?? rawProxy?.fail_count ?? 0) || 0);
  const lastError = String(rawProxy?.lastError ?? rawProxy?.last_error ?? '');
  const status = classifyProxyStatus({
    enabled,
    failCount,
    rawStatus: rawProxy?.status,
    bound: true,
  });
  const boundCount = boundCounts instanceof Map && id > 0
    ? (boundCounts.get(id) || 0)
    : Math.max(0, Number(rawProxy?.boundCount || 0) || 0);

  return {
    id,
    name,
    enabled,
    failCount,
    status,
    lastError,
    boundCount,
  };
}

/**
 * Resolve per-account proxy binding from /admin/api/cookies fields,
 * merged proxy pool map, and read-only gemini.db accounts.proxy_id fallback.
 */
export function resolveAccountProxyBinding(rawAccount = {}, { proxyById = null, dbProxyId = null } = {}) {
  const hasRawId = rawAccount?.proxy_id !== undefined
    && rawAccount?.proxy_id !== null
    && Number.isFinite(Number(rawAccount.proxy_id));
  const rawPid = hasRawId ? Number(rawAccount.proxy_id) : null;
  const fallbackPid = dbProxyId !== undefined && dbProxyId !== null && Number.isFinite(Number(dbProxyId))
    ? Number(dbProxyId)
    : 0;
  const proxyId = hasRawId ? Math.max(0, rawPid) : Math.max(0, fallbackPid);
  const rawName = String(rawAccount?.proxy_name ?? '').trim();

  let matched = null;
  if (proxyById instanceof Map) {
    if (proxyId > 0 && proxyById.has(proxyId)) {
      matched = proxyById.get(proxyId);
    } else if (rawName) {
      for (const p of proxyById.values()) {
        if (p && p.name === rawName) {
          matched = p;
          break;
        }
      }
    }
  }

  const hasBinding = proxyId > 0 || Boolean(rawName);
  if (!hasBinding) {
    return {
      id: null,
      name: '',
      enabled: false,
      failCount: 0,
      status: 'unbound',
    };
  }

  const id = proxyId > 0 ? proxyId : (matched?.id > 0 ? matched.id : null);
  const name = rawName || matched?.name || (id ? `#${id}` : '');

  const parsedEnabled = parseOptionalBool(rawAccount?.proxy_enabled);
  const enabled = parsedEnabled !== null
    ? parsedEnabled
    : (matched ? matched.enabled !== false : true);

  const hasRawFail = rawAccount?.proxy_fail_count !== undefined
    && rawAccount?.proxy_fail_count !== null
    && Number.isFinite(Number(rawAccount.proxy_fail_count));
  const failCount = hasRawFail
    ? Math.max(0, Number(rawAccount.proxy_fail_count))
    : Math.max(0, Number(matched?.failCount || 0));

  const rawStatus = rawAccount?.proxy_status ?? matched?.status ?? '';
  const status = classifyProxyStatus({ enabled, failCount, rawStatus, bound: true });

  return {
    id,
    name,
    enabled,
    failCount,
    status,
  };
}

/**
 * Summarize proxy pool health and per-proxy bound account counts.
 * Returns { total, enabled, healthy, degraded, items } with zero secrets.
 */
export function summarizeProxyPool(rawProxies = [], accounts = []) {
  const boundCounts = new Map();
  for (const acc of accounts || []) {
    const pid = Number(acc?.proxy?.id || 0);
    if (pid > 0) {
      boundCounts.set(pid, (boundCounts.get(pid) || 0) + 1);
    }
  }

  const seenIds = new Set();
  const items = [];
  for (const raw of rawProxies || []) {
    if (!raw || typeof raw !== 'object') continue;
    const norm = normalizeProxyRecord(raw, boundCounts);
    if (norm.id > 0) {
      if (seenIds.has(norm.id)) continue;
      seenIds.add(norm.id);
    }
    items.push(norm);
  }

  return {
    total: items.length,
    enabled: items.filter((p) => p.enabled).length,
    healthy: items.filter((p) => p.enabled && p.status === 'healthy').length,
    degraded: items.filter((p) => p.enabled && p.status === 'degraded').length,
    items,
  };
}
