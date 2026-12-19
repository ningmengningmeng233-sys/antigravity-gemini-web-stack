import assert from 'node:assert/strict';
import test from 'node:test';
import {
  adaptQuotaResponse,
  aggregateWebPoolWindow,
  computeAccountCapabilities,
  computeBucketLastDelta,
  computeBucketLeftPct,
  detectTierGroup,
  extractSyncStatus,
  normalizeQuotaBucket,
  parseRetryAfterMs,
  resolveAccountWebQuota,
  round4,
} from './quota_snapshot.mjs';

test('WO-05: priority 1 uses 100 - used_percent when present', () => {
  const res = computeBucketLeftPct({ used_percent: 32.5, used_ratio: 0.325, remaining: 67.5, capacity: 100 });
  assert.equal(res.leftPct, 67.5);
  assert.equal(res.conflict, false);
});

test('WO-05: priority 2 uses 100 * (1 - used_ratio) when used_percent is missing or null', () => {
  const res = computeBucketLeftPct({ used_percent: null, used_ratio: 0.25, remaining: 75, capacity: 100 });
  assert.equal(res.leftPct, 75);
  assert.equal(res.conflict, false);
});

test('WO-05: priority 3 uses 100 * remaining / capacity when only remaining and positive capacity exist', () => {
  const res = computeBucketLeftPct({ remaining: 30, capacity: 120 });
  assert.equal(res.leftPct, 25);
  assert.equal(res.conflict, false);
});

test('WO-05: zero remaining and 100% used are preserved as 0 rather than missing', () => {
  assert.equal(computeBucketLeftPct({ used_percent: 100, remaining: 0, capacity: 100 }).leftPct, 0);
  assert.equal(computeBucketLeftPct({ remaining: 0, capacity: 100 }).leftPct, 0);
});

test('WO-05: null or missing bucket metrics return null and never default to 100%', () => {
  assert.equal(computeBucketLeftPct({ used_percent: null, used_ratio: null, remaining: null, capacity: null }).leftPct, null);
  assert.equal(computeBucketLeftPct({}).leftPct, null);
});

test('WO-05: capacity <= 0 safely returns null without dividing by zero', () => {
  assert.equal(computeBucketLeftPct({ remaining: 10, capacity: 0 }).leftPct, null);
  assert.equal(computeBucketLeftPct({ remaining: 10, capacity: -5 }).leftPct, null);
});

test('WO-05: conflict is flagged iff formula divergence exceeds 1 percentage point', () => {
  const conflict = computeBucketLeftPct({ used_percent: 20, used_ratio: 0.25, remaining: 80, capacity: 100 });
  assert.equal(conflict.conflict, true);
  assert.equal(conflict.leftPct, 80);

  const withinTol = computeBucketLeftPct({ used_percent: 20, used_ratio: 0.205, remaining: 80, capacity: 100 });
  assert.equal(withinTol.conflict, false);
});

test('WO-05: normalizeQuotaBucket converts Unix seconds to ms and handles resets_in_seconds fallback', () => {
  const observedAtMs = 1_800_000_000_000;
  const fromUnix = normalizeQuotaBucket(
    10,
    { window: '5h', remaining: 40, capacity: 100, used_percent: 60, resets_at: 1_800_003_600 },
    { serverNowMs: observedAtMs, observedAtMs, nowMs: observedAtMs },
  );
  assert.equal(fromUnix.resetAtMs, 1_800_003_600_000);
  assert.equal(fromUnix.state, 'fresh');

  const fromRel = normalizeQuotaBucket(
    10,
    { window: 'weekly', remaining: 70, capacity: 100, used_ratio: 0.3, resets_in_seconds: 7200 },
    { serverNowMs: observedAtMs, observedAtMs, nowMs: observedAtMs },
  );
  assert.equal(fromRel.resetAtMs, observedAtMs + 7_200_000);
});

test('WO-05: normalizeQuotaBucket maps upstream capacity=0 & remaining=0 with used_percent<100 to null counters', () => {
  const observedAtMs = 1_800_000_000_000;
  const noAbs = normalizeQuotaBucket(
    10,
    { window: '5h', remaining: 0, capacity: 0, used_percent: 20, resets_at: 1_800_003_600 },
    { serverNowMs: observedAtMs, observedAtMs, nowMs: observedAtMs },
  );
  assert.equal(noAbs.leftPct, 80);
  assert.equal(noAbs.capacity, null);
  assert.equal(noAbs.remaining, null);

  const realZero = normalizeQuotaBucket(
    10,
    { window: '5h', remaining: 0, capacity: 0, used_percent: 100, resets_at: 1_800_003_600 },
    { serverNowMs: observedAtMs, observedAtMs, nowMs: observedAtMs },
  );
  assert.equal(realZero.leftPct, 0);
  assert.equal(realZero.capacity, null);
  assert.equal(realZero.remaining, 0);
});

test('WO-05: normalizeQuotaBucket marks past-reset bucket as needs_refresh and never guesses 100%', () => {
  const observedAtMs = 1_800_000_000_000;
  const crossed = normalizeQuotaBucket(
    10,
    { window: '5h', remaining: 40, capacity: 100, used_percent: 60, resets_at: 1_800_003_600 },
    { serverNowMs: observedAtMs, observedAtMs, nowMs: 1_800_003_600_001 },
  );
  assert.equal(crossed.state, 'needs_refresh');
  assert.equal(crossed.leftPct, null);
});

test('WO-05: normalizeQuotaBucket strictly enforces output whitelist keys and strips raw', () => {
  const observedAtMs = 1_800_000_000_000;
  const b = normalizeQuotaBucket(
    11,
    { window: 'weekly', remaining: 70, capacity: 100, used_ratio: 0.3, resets_in_seconds: 7200, raw: ['SECRET'] },
    { serverNowMs: observedAtMs, observedAtMs, nowMs: observedAtMs },
  );
  assert.deepEqual(Object.keys(b).sort(), [
    'capacity',
    'exactRemainingPercent',
    'exactUsedPercent',
    'fallbackReason',
    'lastDeltaPercent',
    'leftPct',
    'localId',
    'observedAtMs',
    'remaining',
    'resetAtMs',
    'source',
    'state',
    'window',
  ]);
  assert.equal('raw' in b, false);
});

test('WO-05: adaptQuotaResponse treats overage_credits as balance only and excludes from 5h/weekly', () => {
  const observedAtMs = 1_800_000_000_000;
  const res = adaptQuotaResponse(
    {
      now: 1_800_000_000,
      accounts: [
        {
          id: 10,
          label: 'Acc-Ultra',
          tier: 2,
          buckets: [
            { window: '5h', kind: 1, remaining: 80, capacity: 100, used_percent: 20, resets_at: 1_800_010_000 },
            { window: 'overage_credits', kind: 6, remaining: 15, raw: [15, 0, 6] },
          ],
        },
      ],
    },
    { observedAtMs, nowMs: observedAtMs },
  );
  const acc = res.byAccount['10'];
  assert.equal(acc.buckets['5h'].leftPct, 80);
  assert.equal(acc.buckets.weekly, undefined);
  assert.deepEqual(acc.overageCredits, { remaining: 15, observedAtMs });
  assert.equal(JSON.stringify(acc).includes('raw'), false);
});

test('WO-05: adaptQuotaResponse isolates unknown buckets without merging into 5h/weekly', () => {
  const observedAtMs = 1_800_000_000_000;
  const res = adaptQuotaResponse(
    {
      now: 1_800_000_000,
      accounts: [
        {
          id: 10,
          label: 'Acc-Ultra',
          tier: 2,
          buckets: [{ window: 'unknown', kind: 99, remaining: 5, raw: [5, 0, 99] }],
        },
      ],
    },
    { observedAtMs, nowMs: observedAtMs },
  );
  const acc = res.byAccount['10'];
  assert.equal(acc.unknownBucketCount, 1);
  assert.equal(acc.buckets['5h'], undefined);
  assert.equal(acc.buckets.weekly, undefined);
});

test('WO-05: adaptQuotaResponse detects >120s clock skew and ignores <=120s jitter', () => {
  const observedAtMs = 1_800_000_000_000;
  const skewed = adaptQuotaResponse({ now: 1_800_000_121, accounts: [] }, { observedAtMs, nowMs: observedAtMs });
  assert.equal(skewed.clockSkew, true);
  assert.equal(skewed.clockSkewSec, 121);

  const normal = adaptQuotaResponse({ now: 1_800_000_120, accounts: [] }, { observedAtMs, nowMs: observedAtMs });
  assert.equal(normal.clockSkew, false);
});

test('WO-05: adaptQuotaResponse sanitizes raw upstream errors into safe error codes', () => {
  const observedAtMs = 1_800_000_000_000;
  const res = adaptQuotaResponse(
    {
      now: 1_800_000_000,
      accounts: [
        { id: 12, label: 'WS', tier: 0, buckets: [], error: 'Workspace account: secret COOKIE_ABC failed' },
        { id: 13, label: 'Auth', tier: 2, buckets: [], error: 'not signed in: XSRF token bad' },
      ],
    },
    { observedAtMs, nowMs: observedAtMs },
  );
  assert.equal(res.byAccount['12'].accountError, 'workspace_unsupported');
  assert.equal(res.byAccount['13'].accountError, 'not_signed_in');
  assert.equal(JSON.stringify(res).includes('COOKIE_ABC'), false);
});

test('WO-05: resolveAccountWebQuota preserves stale cache within 60m and before resetAtMs', () => {
  const t0 = 1_800_000_000_000;
  const acc = { id: 10, status: 'enabled' };
  const cached = {
    configGeneration: 'g1',
    isStale: true,
    observedAtMs: t0,
    buckets: {
      '5h': { localId: 10, window: '5h', leftPct: 55, remaining: 55, capacity: 100, resetAtMs: t0 + 90 * 60_000, observedAtMs: t0, source: 'web', state: 'fresh' },
    },
  };
  const at30m = resolveAccountWebQuota({ account: acc, cachedEntry: cached, nowMs: t0 + 30 * 60_000, configGeneration: 'g1', quotaSource: 'web_preferred' });
  assert.equal(at30m.buckets['5h'].state, 'stale');
  assert.equal(at30m.buckets['5h'].source, 'web_stale');
  assert.equal(at30m.buckets['5h'].leftPct, 55);
  assert.equal(at30m.buckets['5h'].observedAtMs, t0);
});

test('WO-05: resolveAccountWebQuota expires stale cache past 60m even if resetAtMs is later', () => {
  const t0 = 1_800_000_000_000;
  const cached = {
    configGeneration: 'g1',
    isStale: true,
    observedAtMs: t0,
    buckets: {
      '5h': { localId: 10, window: '5h', leftPct: 55, remaining: 55, capacity: 100, resetAtMs: t0 + 90 * 60_000, observedAtMs: t0, source: 'web', state: 'fresh' },
    },
  };
  const at61m = resolveAccountWebQuota({ account: { id: 10, status: 'enabled' }, cachedEntry: cached, nowMs: t0 + 61 * 60_000, configGeneration: 'g1', quotaSource: 'web_preferred' });
  assert.equal(at61m.buckets['5h'].state, 'needs_refresh');
  assert.equal(at61m.buckets['5h'].leftPct, null);
});

test('WO-05: resolveAccountWebQuota enforces 900s TTL -> stale and >60m -> needs_refresh even when isStale is false', () => {
  const t0 = 1_800_000_000_000;
  const cached = {
    configGeneration: 'g1',
    isStale: false,
    observedAtMs: t0,
    buckets: {
      weekly: { localId: 10, window: 'weekly', leftPct: 88, remaining: null, capacity: null, resetAtMs: t0 + 5 * 86400_000, observedAtMs: t0, source: 'web', state: 'fresh' },
    },
  };
  const at10m = resolveAccountWebQuota({ account: { id: 10, status: 'enabled' }, cachedEntry: cached, nowMs: t0 + 10 * 60_000, configGeneration: 'g1', quotaSource: 'web_preferred' });
  assert.equal(at10m.buckets.weekly.state, 'fresh');
  assert.equal(at10m.buckets.weekly.source, 'web');

  const at20m = resolveAccountWebQuota({ account: { id: 10, status: 'enabled' }, cachedEntry: cached, nowMs: t0 + 20 * 60_000, configGeneration: 'g1', quotaSource: 'web_preferred' });
  assert.equal(at20m.buckets.weekly.state, 'stale');
  assert.equal(at20m.buckets.weekly.source, 'web_stale');
  assert.equal(at20m.buckets.weekly.leftPct, 88);

  const at2h = resolveAccountWebQuota({ account: { id: 10, status: 'enabled' }, cachedEntry: cached, nowMs: t0 + 2 * 3600_000, configGeneration: 'g1', quotaSource: 'web_preferred' });
  assert.equal(at2h.buckets.weekly.state, 'needs_refresh');
  assert.equal(at2h.buckets.weekly.leftPct, null);

  const poolAt2h = aggregateWebPoolWindow([{ id: 10, status: 'enabled', tierGroup: 'ultra', webQuota: at2h }], 'weekly', t0 + 2 * 3600_000);
  assert.equal(poolAt2h.freshCount, 0);
  assert.equal(poolAt2h.unknownCount, 1);
  assert.equal(poolAt2h.maxLeftPct, null);
});

test('WO-05: resolveAccountWebQuota expires stale cache at resetAtMs when earlier than 60m', () => {
  const t0 = 1_800_000_000_000;
  const cached = {
    configGeneration: 'g1',
    isStale: true,
    observedAtMs: t0,
    buckets: {
      weekly: { localId: 10, window: 'weekly', leftPct: 90, remaining: 90, capacity: 100, resetAtMs: t0 + 40 * 60_000, observedAtMs: t0, source: 'web', state: 'fresh' },
    },
  };
  const at45m = resolveAccountWebQuota({ account: { id: 10, status: 'enabled' }, cachedEntry: cached, nowMs: t0 + 45 * 60_000, configGeneration: 'g1', quotaSource: 'web_preferred' });
  assert.equal(at45m.buckets.weekly.state, 'needs_refresh');
  assert.equal(at45m.buckets.weekly.leftPct, null);
});

test('WO-05: resolveAccountWebQuota purges cache immediately when disabled or configGeneration changed', () => {
  const t0 = 1_800_000_000_000;
  const cached = {
    configGeneration: 'g1',
    isStale: false,
    observedAtMs: t0,
    buckets: { '5h': { localId: 10, window: '5h', leftPct: 80, observedAtMs: t0, resetAtMs: t0 + 3600_000, state: 'fresh', source: 'web' } },
  };
  const dis = resolveAccountWebQuota({ account: { id: 10, status: 'disabled' }, cachedEntry: cached, nowMs: t0 + 1000, configGeneration: 'g1', quotaSource: 'web_preferred' });
  assert.equal(dis.purged, true);
  assert.equal(dis.buckets['5h'].leftPct, null);

  const genChanged = resolveAccountWebQuota({ account: { id: 10, status: 'enabled' }, cachedEntry: cached, nowMs: t0 + 1000, configGeneration: 'g2', quotaSource: 'web_preferred' });
  assert.equal(genChanged.purged, true);
  assert.equal(genChanged.buckets['5h'].leftPct, null);
});

test('WO-05: aggregateWebPoolWindow computes 5h and weekly independently without summing', () => {
  const nowMs = 1_800_000_000_000;
  const accounts = [
    {
      id: 10, status: 'enabled', tierGroup: 'ultra',
      webQuota: { buckets: { '5h': { leftPct: 80, state: 'fresh', resetAtMs: nowMs + 3600_000 }, weekly: { leftPct: 30, state: 'fresh', resetAtMs: nowMs + 86400_000 } } },
    },
  ];
  const p5 = aggregateWebPoolWindow(accounts, '5h', nowMs);
  const p7 = aggregateWebPoolWindow(accounts, 'weekly', nowMs);
  assert.equal(p5.maxLeftPct, 80);
  assert.equal(p7.maxLeftPct, 30);
});

test('WO-05: aggregateWebPoolWindow groups heterogeneous tiers separately without cross-tier averaging', () => {
  const nowMs = 1_800_000_000_000;
  const accounts = [
    { id: 10, status: 'enabled', tierGroup: 'ultra', webQuota: { buckets: { '5h': { leftPct: 80, state: 'fresh', resetAtMs: nowMs + 3600_000 } } } },
    { id: 16, status: 'enabled', tierGroup: 'pro', webQuota: { buckets: { '5h': { leftPct: 20, state: 'fresh', resetAtMs: nowMs + 1800_000 } } } },
  ];
  const p5 = aggregateWebPoolWindow(accounts, '5h', nowMs);
  assert.equal(p5.hasHeterogeneousTiers, true);
  assert.equal(p5.byTier.length, 2);
  assert.equal(p5.byTier[0].minLeftPct, 80);
  assert.equal(p5.byTier[1].minLeftPct, 20);
  assert.equal('avgPct' in p5, false);
});

test('WO-05: aggregateWebPoolWindow distinguishes 0 from null in known/withRemaining/unknown counts', () => {
  const nowMs = 1_800_000_000_000;
  const accounts = [
    { id: 10, status: 'enabled', tierGroup: 'ultra', webQuota: { buckets: { '5h': { leftPct: 0, state: 'fresh', resetAtMs: nowMs + 1000 } } } },
    { id: 11, status: 'enabled', tierGroup: 'ultra', webQuota: { buckets: { '5h': { leftPct: null, state: 'unknown', resetAtMs: null } } } },
    { id: 12, status: 'enabled', tierGroup: 'ultra', webQuota: { buckets: { '5h': { leftPct: 50, state: 'fresh', resetAtMs: nowMs + 2000 } } } },
  ];
  const p5 = aggregateWebPoolWindow(accounts, '5h', nowMs);
  assert.equal(p5.enabledCount, 3);
  assert.equal(p5.knownCount, 2);
  assert.equal(p5.withRemainingCount, 1);
  assert.equal(p5.unknownCount, 1);
  assert.equal(p5.summaryText, '启用 3 · 已知 2 · 有余量 1 · 未知 1');
});

test('WO-05: aggregateWebPoolWindow derives max/min/earliestReset only from fresh valid samples', () => {
  const nowMs = 1_800_000_000_000;
  const accounts = [
    { id: 10, status: 'enabled', tierGroup: 'ultra', webQuota: { buckets: { '5h': { leftPct: 60, state: 'fresh', resetAtMs: nowMs + 5000 } } } },
    { id: 11, status: 'enabled', tierGroup: 'ultra', webQuota: { buckets: { '5h': { leftPct: 99, state: 'stale', resetAtMs: nowMs + 1000 } } } },
    { id: 12, status: 'enabled', tierGroup: 'ultra', webQuota: { buckets: { '5h': { leftPct: 5, state: 'conflict', resetAtMs: nowMs + 500 } } } },
  ];
  const p5 = aggregateWebPoolWindow(accounts, '5h', nowMs);
  assert.equal(p5.maxLeftPct, 60);
  assert.equal(p5.minLeftPct, 60);
  assert.equal(p5.earliestResetAtMs, nowMs + 5000);
});

test('WO-05: parseRetryAfterMs parses integer seconds, HTTP date, and returns null when omitted', () => {
  const nowMs = 1_800_000_000_000;
  assert.equal(parseRetryAfterMs('5400', nowMs), 5_400_000);
  assert.equal(parseRetryAfterMs(new Date(nowMs + 4200_000).toUTCString(), nowMs), 4_200_000);
  assert.equal(parseRetryAfterMs('', nowMs), null);
  assert.equal(parseRetryAfterMs(null, nowMs), null);
});

test('WO-05: detectTierGroup aligns with v4.36.0 tier.go (-1=workspace, 1=free, >1=paid/ultra, Pro label=pro)', () => {
  assert.equal(detectTierGroup('Demo-Pro', 2), 'pro');
  assert.equal(detectTierGroup('Beta-Ultra', 6), 'ultra');
  assert.equal(detectTierGroup('Alpha UltraUser', 3), 'ultra');
  assert.equal(detectTierGroup('Free-User', 1), 'free');
  assert.equal(detectTierGroup('Workspace-User', -1), 'workspace');
});

test('WO-06 P1: extractSyncStatus never substitutes last_used_at for lastSyncAt and flags >30m verify reminder gently', () => {
  const nowSec = 1_800_000_000;
  const missingSync = extractSyncStatus({
    id: 10,
    status: 'enabled',
    note: '由浏览器扩展同步',
    last_used_at: nowSec - 60,
    last_ok_at: nowSec - 2400,
  }, nowSec);
  assert.equal(missingSync.lastSyncAt, null);
  assert.equal(missingSync.syncSourceVerified, false);
  assert.equal(missingSync.lastUsedAt, nowSec - 60);
  assert.equal(missingSync.verifyReminder, true);

  const verifiedSync = extractSyncStatus({
    id: 11,
    status: 'enabled',
    synced_at: nowSec - 300,
    sync_source: 'ego-extension',
    last_used_at: nowSec - 10,
    last_ok_at: nowSec - 300,
  }, nowSec);
  assert.equal(verifiedSync.lastSyncAt, nowSec - 300);
  assert.equal(verifiedSync.syncSourceVerified, true);
  assert.equal(verifiedSync.syncSource, 'ego-extension');
  assert.equal(verifiedSync.verifyReminder, false);
});

test('WO-06 P1: 8 account states x 3 models (hydrogen / neon / carbon) = 24 read-only capability assertions', () => {
  const cases = [
    {
      name: '1. 手动停用 Ultra (#7) 即使有历史成功记录也必须保持手动停用',
      account: { id: 7, status: 'disabled', health: 'ok', failCount: 0, lastError: '' },
      dbAcc: { win5h: { cooldownActive: false, models: { 'gemini-4-neon': { total: 5, ok: 5 }, 'gemini-4-hydrogen': { total: 3, ok: 3 } } }, win7d: { models: {} } },
      webQuota: { buckets: { '5h': { state: 'fresh', leftPct: 90 } } },
      expected: { hydrogen: 'disabled', neon: 'disabled', carbon: 'disabled' },
    },
    {
      name: '2. 手动停用 Pro (#16) 无历史也保持手动停用',
      account: { id: 16, status: 'disabled', health: 'disabled', failCount: 0, lastError: '' },
      dbAcc: { win5h: { cooldownActive: false, models: {} }, win7d: { models: {} } },
      webQuota: null,
      expected: { hydrogen: 'disabled', neon: 'disabled', carbon: 'disabled' },
    },
    {
      name: '3. 启用健康 Ultra 三模型均已确认',
      account: { id: 10, status: 'enabled', health: 'ok', failCount: 0, lastError: '' },
      dbAcc: {
        win5h: {
          cooldownActive: false,
          models: {
            'gemini-4-hydrogen': { total: 4, ok: 4 },
            'gemini-4-neon': { total: 8, ok: 7 },
          },
        },
        win7d: {
          models: {
            'gemini-4-carbon': { total: 2, ok: 2 },
          },
        },
      },
      webQuota: { buckets: { '5h': { state: 'fresh', leftPct: 75 }, weekly: { state: 'fresh', leftPct: 80 } } },
      expected: { hydrogen: 'confirmed', neon: 'confirmed', carbon: 'confirmed' },
    },
    {
      name: '4. 启用健康 Ultra 仅部分模型有确认样本',
      account: { id: 11, status: 'enabled', health: 'ok', failCount: 0, lastError: '' },
      dbAcc: {
        win5h: { cooldownActive: false, models: { 'gemini-4-neon-thinking': { total: 3, ok: 3 } } },
        win7d: { models: {} },
      },
      webQuota: { buckets: { '5h': { state: 'fresh', leftPct: 60 } } },
      expected: { hydrogen: 'unconfirmed', neon: 'confirmed', carbon: 'unconfirmed' },
    },
    {
      name: '5. 启用新同步 Ultra 尚无历史样本 -> 全未确认',
      account: { id: 12, status: 'enabled', health: 'unknown', failCount: 0, lastError: '' },
      dbAcc: { win5h: { cooldownActive: false, models: {} }, win7d: { models: {} } },
      webQuota: null,
      expected: { hydrogen: 'unconfirmed', neon: 'unconfirmed', carbon: 'unconfirmed' },
    },
    {
      name: '6. 启用 Ultra 处于降级冷却或 5h 配额归零 -> 全暂不可用',
      account: { id: 13, status: 'enabled', health: 'ok', failCount: 0, lastError: '' },
      dbAcc: {
        win5h: { cooldownActive: true, models: { 'gemini-4-neon': { total: 5, ok: 4 } } },
        win7d: { models: { 'gemini-4-hydrogen': { total: 2, ok: 2 } } },
      },
      webQuota: { buckets: { '5h': { state: 'fresh', leftPct: 0 } } },
      expected: { hydrogen: 'unavailable', neon: 'unavailable', carbon: 'unavailable' },
    },
    {
      name: '7. 启用账号登录态/健康异常 -> 全暂不可用',
      account: { id: 14, status: 'enabled', health: 'invalid', failCount: 3, lastError: 'not signed in' },
      dbAcc: { win5h: { cooldownActive: false, models: { 'gemini-4-neon': { total: 1, ok: 1 } } }, win7d: { models: {} } },
      webQuota: null,
      expected: { hydrogen: 'unavailable', neon: 'unavailable', carbon: 'unavailable' },
    },
    {
      name: '8. 启用 Pro 单模型成功/单模型连续失败/单模型未测混合状态',
      account: { id: 15, status: 'enabled', health: 'ok', failCount: 1, lastError: '' },
      dbAcc: {
        win5h: {
          cooldownActive: false,
          models: {
            'gemini-4-hydrogen': { total: 3, ok: 3 },
            'gemini-4-neon': { total: 2, ok: 0 },
          },
        },
        win7d: { models: {} },
      },
      webQuota: { buckets: { '5h': { state: 'fresh', leftPct: 50 } } },
      expected: { hydrogen: 'confirmed', neon: 'unavailable', carbon: 'unconfirmed' },
    },
  ];

  let assertions = 0;
  for (const c of cases) {
    const caps = computeAccountCapabilities({
      account: c.account,
      dbAcc: c.dbAcc,
      webQuota: c.webQuota,
    });
    for (const model of ['hydrogen', 'neon', 'carbon']) {
      assert.equal(caps[model].status, c.expected[model], `${c.name} -> ${model}`);
      assertions += 1;
    }
  }
  assert.equal(assertions, 24);
});

test('Unnori precision: exactUsedPercent & exactRemainingPercent retain 0.0001% (4 decimals) and prefer unrounded used_ratio', () => {
  const r1 = computeBucketLeftPct({ used_percent: 0.04, used_ratio: 0.000437 });
  assert.equal(r1.leftPct, 99.96);
  assert.equal(r1.exactUsedPercent, 0.0437);
  assert.equal(r1.exactRemainingPercent, 99.9563);

  const r2 = computeBucketLeftPct({ used_percent: 32.5123 });
  assert.equal(r2.leftPct, 67.49);
  assert.equal(r2.exactUsedPercent, 32.5123);
  assert.equal(r2.exactRemainingPercent, 67.4877);

  const r3 = computeBucketLeftPct({ remaining: 1, capacity: 3 });
  assert.equal(r3.exactUsedPercent, 66.6667);
  assert.equal(r3.exactRemainingPercent, 33.3333);
  assert.equal(round4(r3.exactUsedPercent + r3.exactRemainingPercent), 100);

  const rZero = computeBucketLeftPct({ used_percent: 0, used_ratio: 0 });
  assert.equal(rZero.exactUsedPercent, 0);
  assert.equal(rZero.exactRemainingPercent, 100);
});

test('Unnori delta: computeBucketLastDelta computes -0.04% consumption, 0 unchanged, null first sample, and resets to 0 on window reset', () => {
  const t0 = 1_800_000_000_000;
  const reset0 = t0 + 3600_000;
  const b0 = normalizeQuotaBucket(10, { window: '5h', used_ratio: 0, resets_at: Math.floor(reset0 / 1000) }, { serverNowMs: t0, observedAtMs: t0, nowMs: t0 });
  assert.equal(computeBucketLastDelta(null, b0), null);

  const t1 = t0 + 900_000;
  const b1 = normalizeQuotaBucket(10, { window: '5h', used_ratio: 0.0004, resets_at: Math.floor(reset0 / 1000) }, { serverNowMs: t1, observedAtMs: t1, nowMs: t1 });
  assert.equal(b1.exactUsedPercent, 0.04);
  assert.equal(b1.exactRemainingPercent, 99.96);
  assert.equal(computeBucketLastDelta(b0, b1), -0.04);

  const t2 = t1 + 900_000;
  const b2 = normalizeQuotaBucket(10, { window: '5h', used_ratio: 0.000412, resets_at: Math.floor(reset0 / 1000) }, { serverNowMs: t2, observedAtMs: t2, nowMs: t2 });
  assert.equal(computeBucketLastDelta(b1, b2), -0.0012);

  // Unchanged -> 0
  const t3 = t2 + 900_000;
  const b3 = normalizeQuotaBucket(10, { window: '5h', used_ratio: 0.000412, resets_at: Math.floor(reset0 / 1000) }, { serverNowMs: t3, observedAtMs: t3, nowMs: t3 });
  assert.equal(computeBucketLastDelta(b2, b3), 0);

  // Crossed reset -> resets delta to 0 instead of positive jump
  const tReset = reset0 + 60_000;
  const reset1 = tReset + 5 * 3600_000;
  const bReset = normalizeQuotaBucket(10, { window: '5h', used_ratio: 0, resets_at: Math.floor(reset1 / 1000) }, { serverNowMs: tReset, observedAtMs: tReset, nowMs: tReset });
  assert.equal(bReset.exactUsedPercent, 0);
  assert.equal(bReset.exactRemainingPercent, 100);
  assert.equal(computeBucketLastDelta(b3, bReset), 0);

  // Zeroed used before previous reset timestamp (rolled window) -> also resets to 0
  const bRolled = normalizeQuotaBucket(10, { window: '5h', used_ratio: 0, resets_at: Math.floor((reset0 + 5 * 3600_000) / 1000) }, { serverNowMs: t3 + 1000, observedAtMs: t3 + 1000, nowMs: t3 + 1000 });
  assert.equal(computeBucketLastDelta(b3, bRolled), 0);
});

test('resolveAccountWebQuota preserves exact precision, lastDeltaPercent, and fallbackReason until needs_refresh', () => {
  const t0 = 1_800_000_000_000;
  const cached = {
    configGeneration: 'g1',
    isStale: false,
    observedAtMs: t0,
    source: 'web_html_fallback',
    fallbackReason: 'graphql_validation_error',
    buckets: {
      '5h': {
        localId: 10,
        window: '5h',
        leftPct: 99.96,
        exactUsedPercent: 0.0412,
        exactRemainingPercent: 99.9588,
        lastDeltaPercent: -0.0412,
        remaining: null,
        capacity: null,
        resetAtMs: t0 + 3600_000,
        observedAtMs: t0,
        source: 'web_html_fallback',
        fallbackReason: 'graphql_validation_error',
        state: 'fresh',
      },
    },
  };
  const fresh = resolveAccountWebQuota({ account: { id: 10, status: 'enabled' }, cachedEntry: cached, nowMs: t0 + 60_000, configGeneration: 'g1', quotaSource: 'web_preferred' });
  assert.equal(fresh.source, 'web_html_fallback');
  assert.equal(fresh.fallbackReason, 'graphql_validation_error');
  assert.equal(fresh.buckets['5h'].exactUsedPercent, 0.0412);
  assert.equal(fresh.buckets['5h'].exactRemainingPercent, 99.9588);
  assert.equal(fresh.buckets['5h'].lastDeltaPercent, -0.0412);

  const expired = resolveAccountWebQuota({ account: { id: 10, status: 'enabled' }, cachedEntry: cached, nowMs: t0 + 3600_001, configGeneration: 'g1', quotaSource: 'web_preferred' });
  assert.equal(expired.buckets['5h'].state, 'needs_refresh');
  assert.equal(expired.buckets['5h'].exactRemainingPercent, null);
  assert.equal(expired.buckets['5h'].lastDeltaPercent, null);
});
