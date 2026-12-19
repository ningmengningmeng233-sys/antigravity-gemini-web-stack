/**
 * Persistent rate-limiting ledger and cooldown/backoff guard for web-quota-monitor.
 * Enforces 15m min interval, rolling 1h <= 4 batch cap, clock rollback halt, and 429/5xx backoff.
 */
import fs from 'node:fs';
import { writeJsonAtomic } from './quota_paths.mjs';
import { parseRetryAfterMs } from './quota_snapshot.mjs';

export const QUOTA_TTL_MS = 900 * 1000;
export const QUOTA_MIN_INTERVAL_MS = 900 * 1000;
export const QUOTA_HOURLY_WINDOW_MS = 3600 * 1000;
export const QUOTA_HOURLY_MAX = 4;
export const QUOTA_TIMEOUT_MS = 15 * 1000;
export const QUOTA_429_DEFAULT_MS = 3600 * 1000;
export const QUOTA_BACKOFF_MS = Object.freeze([15 * 60 * 1000, 30 * 60 * 1000, 60 * 60 * 1000]);
export const BROKEN_QUERY_COOLDOWN_MS = 10 * 60 * 1000;

export function emptyRateLedger() {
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

export function validateLedgerShape(raw) {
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

export function readRateLedger(ratePath, nowMs) {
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

export function writeRateLedgerAtomic(ratePath, ledger, seq = 0) {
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
  writeJsonAtomic(ratePath, clean, seq);
  return clean;
}

export function getRecentHourlyAttempts(ledger, nowMs) {
  return (ledger.attempts || [])
    .filter((t) => t > nowMs - QUOTA_HOURLY_WINDOW_MS && t <= nowMs + 1000)
    .sort((a, b) => a - b);
}

export function evaluateRateGate(ledger, nowMs) {
  if (ledger.authHalted) return { allowed: false, reason: 'auth_error' };
  if (ledger.endpointMissing) return { allowed: false, reason: 'not_supported_404' };
  if (ledger.backoffUntilMs > nowMs) return { allowed: false, reason: 'backoff' };
  if (ledger.lastAttemptMs > 0 && (nowMs - ledger.lastAttemptMs) < QUOTA_MIN_INTERVAL_MS) {
    return { allowed: false, reason: 'min_interval_900s' };
  }
  if (ledger.lastSuccessMs > 0 && (nowMs - ledger.lastSuccessMs) < QUOTA_TTL_MS) {
    return { allowed: false, reason: 'ttl_900s' };
  }
  const recent = getRecentHourlyAttempts(ledger, nowMs);
  if (recent.length >= QUOTA_HOURLY_MAX) {
    return { allowed: false, reason: 'hourly_cap_4' };
  }
  return { allowed: true, recent };
}

export function recordRateAttempt(ledger, recent, nowMs) {
  recent.push(nowMs);
  ledger.attempts = recent;
  ledger.lastAttemptMs = nowMs;
  ledger.lastWallMs = nowMs;
  return ledger;
}

export function applyRate429Backoff(ledger, retryAfterHeader, nowMs) {
  const retryMs = parseRetryAfterMs(retryAfterHeader, nowMs);
  const waitMs = retryMs !== null ? Math.max(QUOTA_MIN_INTERVAL_MS, retryMs) : QUOTA_429_DEFAULT_MS;
  ledger.consecutiveFailures += 1;
  ledger.backoffUntilMs = nowMs + waitMs;
  return ledger;
}

export function applyRateFailureBackoff(ledger, nowMs) {
  ledger.consecutiveFailures += 1;
  const idx = Math.min(ledger.consecutiveFailures - 1, QUOTA_BACKOFF_MS.length - 1);
  ledger.backoffUntilMs = nowMs + QUOTA_BACKOFF_MS[idx];
  return ledger;
}

export function applyRateSuccess(ledger, nowMs) {
  ledger.lastSuccessMs = nowMs;
  ledger.consecutiveFailures = 0;
  ledger.backoffUntilMs = 0;
  ledger.authHalted = false;
  ledger.endpointMissing = false;
  return ledger;
}

export function buildRateMeta({
  ratePath,
  nowMs,
  quotaSource,
  lastQuotaFetchStatus,
  lastClockSkew,
  brokenQueries,
  webQuotaCache,
}) {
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

  const r = readRateLedger(ratePath, nowMs);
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
  const recent = getRecentHourlyAttempts(ledger, nowMs);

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
