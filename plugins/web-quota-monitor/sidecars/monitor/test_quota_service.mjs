import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { DatabaseSync } from 'node:sqlite';
import {
  BROKEN_QUERY_COOLDOWN_MS,
  createQuotaService,
  parseGraphqlUsage,
  parseUsageFromPage,
  queryLocalDbMetrics,
} from './quota_service.mjs';
import { startStandaloneServer } from './server.mjs';

function makeTempDb(dir, nowSec) {
  const dbPath = path.join(dir, 'gemini.db');
  const db = new DatabaseSync(dbPath);
  db.exec(`
    CREATE TABLE requests (
      id INTEGER PRIMARY KEY,
      ts INTEGER,
      model TEXT,
      account_id INTEGER,
      status INTEGER,
      prompt_tokens INTEGER,
      output_tokens INTEGER
    );
  `);
  const ins = db.prepare('INSERT INTO requests (ts, model, account_id, status, prompt_tokens, output_tokens) VALUES (?, ?, ?, ?, ?, ?)');
  // Account #10: 2 successes within 5h (oldest = 2h ago -> releases in 3h), 1 failure within 5h, 1 old success 10h ago
  ins.run(nowSec - 7200, 'gemini-4-neon', 10, 200, 100000, 2000);
  ins.run(nowSec - 1800, 'gemini-4-neon', 10, 200, 200000, 3000);
  ins.run(nowSec - 900, 'gemini-3.8-flash', 10, 502, 500, 0);
  ins.run(nowSec - 36000, 'gemini-4-neon', 10, 200, 500000, 5000);
  // Account #7: 1 success 2 days ago (outside 24h, inside 7d)
  ins.run(nowSec - 172800, 'gemini-4-neon', 7, 200, 300000, 1000);
  db.close();
  return dbPath;
}

test('queryLocalDbMetrics computes exact 5h/24h/7d buckets and next release countdown', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-mon-'));
  try {
    const nowSec = 1_800_000_000;
    const dbPath = makeTempDb(tmp, nowSec);
    const res = queryLocalDbMetrics(dbPath, nowSec);
    assert.equal(res.available, true);
    assert.equal(res.hourly12h.length, 12);

    const acc10 = res.byAccount['10'];
    assert.equal(acc10.win5h.requests, 3);
    assert.equal(acc10.win5h.success, 2);
    assert.equal(acc10.win5h.failures, 1);
    assert.equal(acc10.win5h.totalTokens, 305000);
    assert.equal(acc10.win5h.nextReleaseSec, 5 * 3600 - 7200);
    assert.equal(acc10.win24h.success, 3);
    assert.equal(acc10.win7d.success, 3);
    assert.equal(acc10.win5h.models['gemini-4-neon'].ok, 2);

    const acc7 = res.byAccount['7'];
    assert.equal(acc7.win5h.success, 0);
    assert.equal(acc7.win24h.success, 0);
    assert.equal(acc7.win7d.success, 1);
    assert.equal(acc7.win7d.nextReleaseSec, 7 * 86400 - 172800);
    assert.equal(res.daily7d.length, 7);
    assert.equal(res.overall24h.total, 4);
    assert.equal(res.overall24h.ok, 3);
    assert.equal(res.overall24h.successRate, 75);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('cooldown 429 signal zeros 5h remaining quota and Pro tier scales baseline to 25%', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-cool-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    const nowSec = Math.floor(Date.now() / 1000);
    const dbPath = path.join(tmp, 'data', 'gemini.db');
    const db = new DatabaseSync(dbPath);
    db.exec(`
      CREATE TABLE requests (
        id INTEGER PRIMARY KEY,
        ts INTEGER,
        model TEXT,
        account_id INTEGER,
        status INTEGER,
        prompt_tokens INTEGER,
        output_tokens INTEGER,
        error TEXT
      );
    `);
    const ins = db.prepare('INSERT INTO requests (ts, model, account_id, status, prompt_tokens, output_tokens, error) VALUES (?, ?, ?, ?, ?, ?, ?)');
    // Acc 10 (Ultra): 30M tokens used in 5h -> 50% remaining of 60M
    ins.run(nowSec - 1200, 'gemini-4-neon', 10, 200, 30_000_000, 0, '');
    // Acc 11 (Ultra): hit 429 downgrade 2 minutes ago -> cooldownActive=true, remain5hPct=0
    ins.run(nowSec - 600, 'gemini-4-neon', 11, 200, 5_000_000, 0, '');
    ins.run(nowSec - 120, 'gemini-4-neon', 11, 429, 0, 0, 'requested 4 Neon but upstream answered with 4 Hydrogen (quota exhausted)');
    // Acc 16 (Pro): 7.5M tokens used -> 50% remaining of 15M (25% of 60M)
    ins.run(nowSec - 900, 'gemini-4-hydrogen', 16, 200, 7_500_000, 0, '');
    db.close();

    const mockHttp = async ({ port, method, reqPath }) => {
      if (port === 8084 && reqPath === '/_relay/health') {
        return { status: 200, data: { ok: true, proxy_enabled: true, context_length: 1000000 } };
      }
      if (method === 'GET' && reqPath === '/admin/api/cookies') {
        return {
          status: 200,
          data: {
            items: [
              { id: 10, label: 'Acc-Ultra', status: 'enabled', health: 'ok', authuser: 0 },
              { id: 11, label: 'Acc-Cool-Ultra', status: 'enabled', health: 'ok', authuser: 1 },
              { id: 16, label: 'Demo-Pro', status: 'enabled', health: 'ok', authuser: 2 },
            ],
          },
        };
      }
      if (method === 'POST' && reqPath === '/admin/api/cookies/10/check') {
        return { status: 200, data: { ok: true, detail: '登录态有效', took_ms: 420 } };
      }
      if (method === 'GET' && reqPath === '/admin/api/usage') return { status: 200, data: { items: [] } };
      if (method === 'GET' && reqPath === '/admin/api/config') return { status: 200, data: { config: { web_channel: true } } };
      if (method === 'GET' && reqPath === '/admin/api/proxies') return { status: 200, data: [] };
      return { status: 404, data: {} };
    };

    const svc = createQuotaService({ env: { WEBQUOTA_ROOT: tmp }, dataDir: path.join(tmp, 'prefs'), httpJson: mockHttp });
    const ov = await svc.getOverview();
    const a10 = ov.accounts.find((a) => a.id === 10);
    const a11 = ov.accounts.find((a) => a.id === 11);
    const a16 = ov.accounts.find((a) => a.id === 16);

    assert.equal(a10.tier, 'ultra');
    assert.equal(a10.estimate.remain5hPct, 50);
    assert.equal(a11.win5h.cooldownActive, true);
    assert.equal(a11.estimate.remain5hPct, 0);
    assert.equal(a16.tier, 'pro');
    assert.equal(a16.estimate.cap5hTokens, 15_000_000);
    assert.equal(a16.estimate.remain5hPct, 50);
    assert.equal(ov.summary.cooldownCount, 1);
    assert.ok(ov.summary.pool5h.remainPct >= 0 && ov.summary.pool5h.remainPct <= 100);
    assert.ok(ov.summary.pool7d.remainPct >= 0 && ov.summary.pool7d.remainPct <= 100);

    const chk = await svc.checkAccount(10);
    assert.equal(chk.ok, true);
    assert.equal(chk.tookMs, 420);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('createQuotaService never leaks admin token or cookies and supports account toggle & config patch', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-svc-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    fs.writeFileSync(path.join(tmp, 'admin-token.txt'), 'SUPER_SECRET_TOKEN_XYZ\n', 'utf-8');
    const nowSec = Math.floor(Date.now() / 1000);
    makeTempDb(path.join(tmp, 'data'), nowSec);

    const calls = [];
    const mockHttp = async ({ port, method, reqPath, headers, body }) => {
      calls.push({ port, method, reqPath, hasAuth: Boolean(headers?.Authorization), body });
      if (port === 8084 && reqPath === '/_relay/health') {
        return { status: 200, data: { ok: true, proxy_enabled: true, context_length: 1000000 } };
      }
      if (method === 'GET' && reqPath === '/admin/api/cookies') {
        return {
          status: 200,
          data: {
            items: [
              { id: 10, label: 'Alpha-Ultra', status: 'enabled', health: 'ok', has_osid: true, fail_count: 0, cookie: 'SECRET_PSID=abc' },
              { id: 7, label: 'Demo-Manual-Off', status: 'disabled', health: 'disabled', has_osid: true, fail_count: 0, cookie: 'SECRET_PSID=def' },
            ],
          },
        };
      }
      if (method === 'GET' && reqPath === '/admin/api/usage') {
        return { status: 200, data: { items: [{ inflight: 1, limit_concurrent: 16, rpm: 3, limit_rpm: 60, rph: 45, limit_rph: 1200 }] } };
      }
      if (method === 'GET' && reqPath === '/admin/api/config') {
        return { status: 200, data: { config: { web_channel: true, multi_turn: false, auto_delete_conversation: false, per_ip_concurrent: 16, per_ip_rpm: 60, per_ip_rph: 1200 } } };
      }
      if (method === 'GET' && reqPath === '/admin/api/proxies') {
        return { status: 200, data: [{ id: 1, name: '启动参数', enabled: true, fail_count: 0 }] };
      }
      if (method === 'PATCH' && reqPath === '/admin/api/cookies/7') {
        return { status: 200, data: { ok: true } };
      }
      if (method === 'PUT' && reqPath === '/admin/api/config') {
        return { status: 200, data: { config: body } };
      }
      return { status: 404, data: {} };
    };

    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      httpJson: mockHttp,
    });

    const ov = await svc.getOverview();
    const serialized = JSON.stringify(ov);
    assert.equal(ov.ok, true);
    assert.equal(ov.services.gatewayUp, true);
    assert.equal(ov.services.relayUp, true);
    assert.equal(ov.summary.enabledAccounts, 1);
    assert.equal(ov.summary.totalAccounts, 2);
    assert.ok(!serialized.includes('SUPER_SECRET_TOKEN_XYZ'), 'admin token leaked!');
    assert.ok(!serialized.includes('SECRET_PSID'), 'cookie leaked!');

    await svc.toggleAccount(7, true);
    assert.ok(calls.some((c) => c.method === 'PATCH' && c.reqPath === '/admin/api/cookies/7' && c.body?.status === 'enabled'));

    await svc.patchGatewayConfig({ autoDeleteConversation: true, perIpRph: 800 });
    const putCall = calls.find((c) => c.method === 'PUT' && c.reqPath === '/admin/api/config');
    assert.equal(putCall.body.auto_delete_conversation, true);
    assert.equal(putCall.body.per_ip_rph, 800);
    assert.equal(putCall.body.web_channel, true);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('standalone HTTP server serves UTF-8 UI HTML and JSON overview', async () => {
  const { server, port } = await startStandaloneServer({
    service: {
      getOverview: async () => ({ ok: true, services: { gatewayUp: true, relayUp: true }, accounts: [], summary: {} }),
      toggleAccount: async () => ({ ok: true }),
      patchGatewayConfig: async () => ({ ok: true }),
      resetProxies: async () => ({ ok: true, resetIds: [] }),
      refreshVideoQuota: async () => ({ ok: true, videoQuota: null }),
      savePrefs: (p) => p,
    },
  });
  try {
    const htmlRes = await fetch(`http://127.0.0.1:${port}/`);
    assert.equal(htmlRes.status, 200);
    const html = await htmlRes.text();
    assert.ok(html.includes('网页额度监控'));

    const apiRes = await fetch(`http://127.0.0.1:${port}/api/overview`, { method: 'POST', body: '{}' });
    assert.equal(apiRes.status, 200);
    const json = await apiRes.json();
    assert.equal(json.ok, true);
  } finally {
    await new Promise((r) => server.close(r));
  }
});

function createMockGateway({
  quotaHandler,
  cookies = [
    { id: 10, label: 'Acc-10-Ultra', status: 'enabled', health: 'ok', authuser: 0, has_osid: true, last_used_at: 1_799_999_900, last_ok_at: 1_799_999_500, note: '由浏览器扩展同步' },
    { id: 11, label: 'Acc-11-Ultra', status: 'enabled', health: 'ok', authuser: 1, has_osid: true, last_used_at: 1_799_999_800, last_ok_at: 1_799_999_600, note: '由浏览器扩展同步' },
    { id: 16, label: 'Demo-Pro', status: 'disabled', health: 'disabled', authuser: 2, has_osid: true, last_used_at: 0, last_ok_at: 0, note: '由浏览器扩展同步' },
    { id: 7, label: 'Demo-Manual-Off', status: 'disabled', health: 'disabled', authuser: 0, has_osid: true, last_used_at: 1_799_900_000, last_ok_at: 1_799_900_100, note: '由浏览器扩展同步' },
  ],
} = {}) {
  const calls = [];
  let currentCookies = cookies.map((c) => ({ ...c }));
  const httpJson = async ({ host, port, method, reqPath, headers, body, timeoutMs }) => {
    calls.push({ host, port, method, reqPath, headers, body, timeoutMs });
    if (port === 8084 && reqPath === '/_relay/health') {
      return { status: 200, headers: {}, data: { ok: true, proxy_enabled: true, context_length: 1000000 } };
    }
    if (port === 8084 && reqPath.includes('quota')) {
      throw new Error('FORBIDDEN: must never call 8084 for quota');
    }
    if (method === 'GET' && reqPath === '/admin/api/cookies') {
      return { status: 200, headers: {}, data: { items: currentCookies } };
    }
    if (method === 'PATCH' && reqPath.startsWith('/admin/api/cookies/')) {
      const id = Number(reqPath.split('/').pop());
      currentCookies = currentCookies.map((c) => (c.id === id ? { ...c, status: body.status } : c));
      return { status: 200, headers: {}, data: { ok: true } };
    }
    if (method === 'GET' && reqPath === '/admin/api/usage') return { status: 200, headers: {}, data: { items: [] } };
    if (method === 'GET' && reqPath === '/admin/api/config') return { status: 200, headers: {}, data: { config: { web_channel: true } } };
    if (method === 'PUT' && reqPath === '/admin/api/config') return { status: 200, headers: {}, data: { config: body } };
    if (method === 'GET' && reqPath === '/admin/api/proxies') return { status: 200, headers: {}, data: [] };
    if (method === 'GET' && reqPath === '/admin/api/quota') {
      return quotaHandler({ calls, timeoutMs, headers });
    }
    return { status: 404, headers: {}, data: {} };
  };
  return { calls, httpJson, setCookies: (next) => { currentCookies = next; } };
}

test('WO-05: default quota_source="local" issues 0 /admin/api/quota queries', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-local-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    makeTempDb(path.join(tmp, 'data'), 1_800_000_000);
    const { calls, httpJson } = createMockGateway({
      quotaHandler: async () => { throw new Error('should not be called in local mode'); },
    });
    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      rateFilePath: path.join(tmp, 'quota-rate.json'),
      httpJson,
      nowFn: () => 1_800_000_000_000,
    });
    assert.equal(svc.loadPrefs().quotaSource, 'local');
    const ov = await svc.getOverview();
    assert.equal(ov.prefs.quotaSource, 'local');
    assert.equal(ov.webQuotaMeta.mode, 'local');
    assert.equal(calls.filter((c) => c.reqPath === '/admin/api/quota').length, 0);
    const man = await svc.refreshWebQuota();
    assert.equal(man.skipped, true);
    assert.equal(man.reason, 'quota_source_local');
    assert.equal(calls.filter((c) => c.reqPath === '/admin/api/quota').length, 0);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-05: 10 concurrent getOverview/refresh requests trigger only 1 upstream /admin/api/quota batch on 8083', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-conc-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    fs.writeFileSync(path.join(tmp, 'admin-token.txt'), 'SECRET_ADMIN_TOK_8083', 'utf-8');
    const nowMs = 1_800_000_000_000;
    let quotaHits = 0;
    const { calls, httpJson } = createMockGateway({
      quotaHandler: async () => {
        quotaHits += 1;
        await new Promise((r) => setTimeout(r, 30));
        return {
          status: 200,
          headers: {},
          data: {
            now: Math.floor(nowMs / 1000),
            accounts: [
              { id: 10, label: 'Acc-10-Ultra', tier: 2, buckets: [{ window: '5h', kind: 1, remaining: 80, capacity: 100, used_percent: 20, resets_at: Math.floor(nowMs / 1000) + 3600, raw: ['RAW_SECRET'] }] },
              { id: 11, label: 'Acc-11-Ultra', tier: 2, buckets: [{ window: '5h', kind: 1, remaining: 60, capacity: 100, used_percent: 40, resets_at: Math.floor(nowMs / 1000) + 7200 }] },
            ],
          },
        };
      },
    });

    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      rateFilePath: path.join(tmp, 'quota-rate.json'),
      httpJson,
      nowFn: () => nowMs,
    });
    svc.savePrefs({ quotaSource: 'web_preferred' });

    const results = await Promise.all([
      ...Array.from({ length: 8 }, () => svc.getOverview({ visible: true })),
      ...Array.from({ length: 2 }, () => svc.refreshWebQuota({ visible: true })),
    ]);

    assert.equal(quotaHits, 1);
    const quotaCalls = calls.filter((c) => c.reqPath === '/admin/api/quota');
    assert.equal(quotaCalls.length, 1);
    assert.equal(quotaCalls[0].port, 8083);
    assert.equal(quotaCalls[0].timeoutMs, 15000);
    const serialized = JSON.stringify(results[0]);
    assert.equal(serialized.includes('SECRET_ADMIN_TOK_8083'), false);
    assert.equal(serialized.includes('RAW_SECRET'), false);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-05: background hidden for 2 hours sends 0 upstream /admin/api/quota batches', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-bg-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    let clockMs = 1_800_000_000_000;
    let quotaHits = 0;
    const { httpJson } = createMockGateway({
      quotaHandler: async () => {
        quotaHits += 1;
        return { status: 200, headers: {}, data: { now: Math.floor(clockMs / 1000), accounts: [] } };
      },
    });
    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      rateFilePath: path.join(tmp, 'quota-rate.json'),
      httpJson,
      nowFn: () => clockMs,
    });
    svc.savePrefs({ quotaSource: 'web_preferred' });

    for (let i = 0; i < 24; i++) {
      clockMs += 5 * 60_000;
      await svc.getOverview({ visible: false });
    }
    assert.equal(quotaHits, 0);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-05: 900s min interval, 3600s max 4 batches, manual refresh limit & persistence across restarts', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-rate-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    const rateFile = path.join(tmp, 'AGY-Gateway', 'quota-rate.json');
    let clockMs = 1_800_000_000_000;
    let quotaHits = 0;
    const { httpJson } = createMockGateway({
      quotaHandler: async () => {
        quotaHits += 1;
        return {
          status: 200,
          headers: {},
          data: { now: Math.floor(clockMs / 1000), accounts: [{ id: 10, label: 'Acc-10', tier: 2, buckets: [] }] },
        };
      },
    });

    const mkSvc = () => createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      rateFilePath: rateFile,
      httpJson,
      nowFn: () => clockMs,
    });

    let svc = mkSvc();
    svc.savePrefs({ quotaSource: 'web_preferred' });

    await svc.getOverview({ visible: true });
    assert.equal(quotaHits, 1);

    clockMs += 5 * 60_000;
    const blockedManual = await svc.refreshWebQuota({ visible: true });
    assert.equal(blockedManual.skipped, true);
    assert.equal(quotaHits, 1);

    clockMs += 5 * 60_000;
    svc = mkSvc();
    await svc.getOverview({ visible: true });
    assert.equal(quotaHits, 1);

    for (let k = 2; k <= 4; k++) {
      clockMs += 16 * 60_000;
      await svc.getOverview({ visible: true });
      assert.equal(quotaHits, k);
    }

    const ledgerRaw = fs.readFileSync(rateFile, 'utf-8');
    const ledger = JSON.parse(ledgerRaw);
    assert.equal(ledger.attempts.length, 4);
    assert.equal(Object.keys(ledger).includes('token'), false);
    assert.equal(Object.keys(ledger).includes('cookie'), false);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-05: rolling 3600s cap of 4 batches blocks 5th batch within 1 hour', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-cap4-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    const rateFile = path.join(tmp, 'quota-rate.json');
    let clockMs = 1_800_000_000_000;
    let quotaHits = 0;
    const { httpJson } = createMockGateway({
      quotaHandler: async () => {
        quotaHits += 1;
        return { status: 200, headers: {}, data: { now: Math.floor(clockMs / 1000), accounts: [] } };
      },
    });
    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      rateFilePath: rateFile,
      httpJson,
      nowFn: () => clockMs,
    });
    svc.savePrefs({ quotaSource: 'web_preferred' });

    await svc.getOverview();
    clockMs += 15 * 60_000;
    await svc.getOverview();
    clockMs += 15 * 60_000;
    await svc.getOverview();
    clockMs += 15 * 60_000;
    await svc.getOverview();
    assert.equal(quotaHits, 4);

    fs.writeFileSync(rateFile, JSON.stringify({
      version: 1,
      lastAttemptMs: clockMs - 16 * 60_000,
      lastSuccessMs: clockMs - 16 * 60_000,
      lastWallMs: clockMs - 16 * 60_000,
      attempts: [clockMs - 50 * 60_000, clockMs - 40 * 60_000, clockMs - 30 * 60_000, clockMs - 16 * 60_000],
      backoffUntilMs: 0,
      consecutiveFailures: 0,
      authHalted: false,
      endpointMissing: false,
    }), 'utf-8');
    const res = await svc.refreshWebQuota();
    assert.equal(res.skipped, true);
    assert.equal(res.reason, 'hourly_cap_4');
    assert.equal(quotaHits, 4);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-05: corrupted quota-rate.json and clock rollback both halt remote refresh', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-guard-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    const rateFile = path.join(tmp, 'quota-rate.json');
    let clockMs = 1_800_000_000_000;
    let quotaHits = 0;
    const { httpJson } = createMockGateway({
      quotaHandler: async () => {
        quotaHits += 1;
        return { status: 200, headers: {}, data: { now: Math.floor(clockMs / 1000), accounts: [] } };
      },
    });

    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      rateFilePath: rateFile,
      httpJson,
      nowFn: () => clockMs,
    });
    svc.savePrefs({ quotaSource: 'web_preferred' });

    fs.writeFileSync(rateFile, '{bad_json', 'utf-8');
    const ov1 = await svc.getOverview();
    assert.equal(ov1.webQuotaMeta.status, 'ledger_corrupted');
    assert.equal(quotaHits, 0);

    fs.writeFileSync(rateFile, JSON.stringify({
      version: 1,
      lastAttemptMs: clockMs + 600_000,
      lastSuccessMs: clockMs + 600_000,
      lastWallMs: clockMs + 600_000,
      attempts: [clockMs + 600_000],
      backoffUntilMs: 0,
      consecutiveFailures: 0,
      authHalted: false,
      endpointMissing: false,
    }), 'utf-8');
    const ov2 = await svc.getOverview();
    assert.equal(ov2.webQuotaMeta.status, 'clock_rollback');
    assert.equal(quotaHits, 0);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-05: 401/403 halts refresh, 404 falls back to local, 429 obeys Retry-After/1h default, 5xx backs off 15/30/60m', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-errs-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    let clockMs = 1_800_000_000_000;
    let nextResp = { status: 500, headers: {}, data: {} };
    let quotaHits = 0;

    const { httpJson } = createMockGateway({
      quotaHandler: async () => {
        quotaHits += 1;
        if (nextResp.throwErr) throw new Error('timeout after 15000ms');
        return nextResp;
      },
    });

    const rate5xx = path.join(tmp, 'rate-5xx.json');
    const svc5 = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'p1'),
      rateFilePath: rate5xx,
      httpJson,
      nowFn: () => clockMs,
    });
    svc5.savePrefs({ quotaSource: 'web_preferred' });

    nextResp = { throwErr: true };
    const r1 = await svc5.refreshWebQuota();
    assert.equal(r1.reason, 'timeout_or_network');
    assert.equal(r1.webQuotaMeta.backoffUntilMs, clockMs + 15 * 60_000);
    assert.equal(r1.webQuotaMeta.hourlyUsed, 1);

    clockMs += 15 * 60_000;
    nextResp = { status: 502, headers: {}, data: {} };
    const r2 = await svc5.refreshWebQuota();
    assert.equal(r2.webQuotaMeta.backoffUntilMs, clockMs + 30 * 60_000);

    clockMs += 20 * 60_000;
    const r2Skip = await svc5.refreshWebQuota();
    assert.equal(r2Skip.skipped, true);
    assert.equal(r2Skip.reason, 'backoff');

    clockMs += 45 * 60_000;
    const r3 = await svc5.refreshWebQuota();
    assert.equal(r3.webQuotaMeta.backoffUntilMs, clockMs + 60 * 60_000);

    const rate429 = path.join(tmp, 'rate-429.json');
    const svc429 = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'p2'),
      rateFilePath: rate429,
      httpJson,
      nowFn: () => clockMs,
    });
    svc429.savePrefs({ quotaSource: 'web_preferred' });
    nextResp = { status: 429, headers: {}, data: {} };
    const r429Default = await svc429.refreshWebQuota();
    assert.equal(r429Default.webQuotaMeta.backoffUntilMs, clockMs + 3600_000);

    clockMs += 3600_001;
    nextResp = { status: 429, headers: { 'retry-after': '5400' }, data: {} };
    const r429Header = await svc429.refreshWebQuota();
    assert.equal(r429Header.webQuotaMeta.backoffUntilMs, clockMs + 5400_000);

    const rate401 = path.join(tmp, 'rate-401.json');
    const svc401 = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'p3'),
      rateFilePath: rate401,
      httpJson,
      nowFn: () => clockMs,
    });
    svc401.savePrefs({ quotaSource: 'web_preferred' });
    nextResp = { status: 401, headers: {}, data: {} };
    const hitsBefore401 = quotaHits;
    const r401 = await svc401.refreshWebQuota();
    assert.equal(r401.reason, 'auth_error');
    clockMs += 2 * 3600_000;
    const r401Again = await svc401.refreshWebQuota();
    assert.equal(r401Again.skipped, true);
    assert.equal(quotaHits, hitsBefore401 + 1);

    const rate404 = path.join(tmp, 'rate-404.json');
    const svc404 = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'p4'),
      rateFilePath: rate404,
      httpJson,
      nowFn: () => clockMs,
    });
    svc404.savePrefs({ quotaSource: 'web_preferred' });
    nextResp = { status: 404, headers: {}, data: {} };
    const ov404 = await svc404.getOverview();
    assert.equal(ov404.prefs.quotaSource, 'local');
    assert.equal(ov404.webQuotaMeta.status, 'not_supported_404');
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-05: partial single-account failure keeps 60m stale cache, expires past reset, and purges on disable/configGen change', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-partial-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    let clockMs = 1_800_000_000_000;
    let mode = 'all_ok';

    const { httpJson } = createMockGateway({
      quotaHandler: async () => {
        const nowSec = Math.floor(clockMs / 1000);
        if (mode === 'all_ok') {
          return {
            status: 200,
            headers: {},
            data: {
              now: nowSec,
              accounts: [
                {
                  id: 10,
                  label: 'Acc-10-Ultra',
                  tier: 2,
                  buckets: [
                    { window: '5h', kind: 1, remaining: 75, capacity: 100, used_percent: 25, resets_at: Math.floor((1_800_000_000_000 + 2 * 3600_000) / 1000) },
                    { window: 'weekly', kind: 2, remaining: 90, capacity: 100, used_percent: 10, resets_at: Math.floor((1_800_000_000_000 + 5 * 86400_000) / 1000) },
                  ],
                },
                {
                  id: 11,
                  label: 'Acc-11-Ultra',
                  tier: 2,
                  buckets: [
                    { window: '5h', kind: 1, remaining: 50, capacity: 100, used_percent: 50, resets_at: Math.floor((1_800_000_000_000 + 30 * 60_000) / 1000) },
                  ],
                },
              ],
            },
          };
        }
        return {
          status: 200,
          headers: {},
          data: {
            now: nowSec,
            accounts: [
              { id: 10, label: 'Acc-10-Ultra', tier: 2, buckets: [], error: 'upstream timeout' },
              { id: 11, label: 'Acc-11-Ultra', tier: 2, buckets: [{ window: '5h', kind: 1, remaining: 40, capacity: 100, used_percent: 60, resets_at: nowSec + 3600 }] },
            ],
          },
        };
      },
    });

    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      rateFilePath: path.join(tmp, 'quota-rate.json'),
      httpJson,
      nowFn: () => clockMs,
    });
    svc.savePrefs({ quotaSource: 'web_preferred' });

    const ov0 = await svc.getOverview();
    const a10_0 = ov0.accounts.find((a) => a.id === 10);
    assert.equal(a10_0.webQuota.buckets['5h'].state, 'fresh');
    assert.equal(a10_0.webQuota.buckets['5h'].leftPct, 75);

    clockMs += 20 * 60_000;
    mode = 'partial_fail';
    const ov20 = await svc.getOverview();
    const a10_20 = ov20.accounts.find((a) => a.id === 10);
    assert.equal(a10_20.webQuota.buckets['5h'].state, 'stale');
    assert.equal(a10_20.webQuota.buckets['5h'].source, 'web_stale');
    assert.equal(a10_20.webQuota.buckets['5h'].leftPct, 75);
    assert.equal(a10_20.webQuota.buckets['5h'].observedAtMs, 1_800_000_000_000);

    await svc.toggleAccount(10, false);
    const ovDis = await svc.getOverview();
    const a10_dis = ovDis.accounts.find((a) => a.id === 10);
    assert.equal(a10_dis.webQuota.buckets['5h'].state, 'disabled');
    assert.equal(a10_dis.webQuota.buckets['5h'].leftPct, null);

    clockMs += 15 * 60_000;
    await svc.patchGatewayConfig({ webChannel: false });
    const ovCfg = await svc.getOverview({ visible: false });
    const a11_cfg = ovCfg.accounts.find((a) => a.id === 11);
    assert.equal(a11_cfg.webQuota.buckets['5h'].state, 'unknown');
    assert.equal(a11_cfg.webQuota.buckets['5h'].leftPct, null);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-05 & WO-06 P1: standalone server /api/overview?visible=false sends 0 quota queries, UI contains required labels & view switching is client-side', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-ui-'));
  let quotaHits = 0;
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    const { httpJson } = createMockGateway({
      quotaHandler: async () => {
        quotaHits += 1;
        return { status: 200, headers: {}, data: { now: 1_800_000_000, accounts: [] } };
      },
    });
    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      rateFilePath: path.join(tmp, 'quota-rate.json'),
      httpJson,
      nowFn: () => 1_800_000_000_000,
    });
    svc.savePrefs({ quotaSource: 'web_preferred' });
    const { server, port } = await startStandaloneServer({ service: svc });
    try {
      const htmlRes = await fetch(`http://127.0.0.1:${port}/`);
      const html = await htmlRes.text();
      for (const token of ['全池已知分布', '本机估算', '网页实测', '返回全池', 'web_preferred', 'hydrogen', 'neon', 'carbon', '最近同步', 'selectAccountInSnapshot']) {
        assert.ok(html.includes(token), `Missing UI label: ${token}`);
      }
      const fnBody = html.slice(html.indexOf('function selectAccountInSnapshot'), html.indexOf('function renderAccounts'));
      assert.equal(fnBody.includes('postApi'), false);
      assert.equal(fnBody.includes('fetch('), false);

      const ovHidden = await fetch(`http://127.0.0.1:${port}/api/overview`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ visible: false }),
      });
      assert.equal(ovHidden.status, 200);
      assert.equal(quotaHits, 0);
    } finally {
      await new Promise((r) => server.close(r));
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-06 P1: 2 service restarts keep disabled #7 Ultra and #16 Pro disabled with 0 PATCH/check calls', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-wo06-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    makeTempDb(path.join(tmp, 'data'), 1_800_000_000);
    const { calls, httpJson } = createMockGateway({
      quotaHandler: async () => ({ status: 200, headers: {}, data: { now: 1_800_000_000, accounts: [] } }),
    });

    for (let restart = 0; restart < 2; restart++) {
      const svc = createQuotaService({
        env: { WEBQUOTA_ROOT: tmp },
        dataDir: path.join(tmp, 'prefs'),
        rateFilePath: path.join(tmp, 'quota-rate.json'),
        httpJson,
        nowFn: () => 1_800_000_000_000,
      });
      const ov = await svc.getOverview();
      const acc7 = ov.accounts.find((a) => a.id === 7);
      const acc16 = ov.accounts.find((a) => a.id === 16);
      assert.equal(acc7.status, 'disabled');
      assert.equal(acc16.status, 'disabled');
      assert.equal(acc7.capabilities.hydrogen.status, 'disabled');
      assert.equal(acc7.capabilities.neon.status, 'disabled');
      assert.equal(acc7.capabilities.carbon.status, 'disabled');
      assert.equal(acc16.capabilities.hydrogen.status, 'disabled');
      assert.equal(acc7.syncStatus.lastSyncAt, null);
      assert.equal(acc7.syncStatus.syncSourceVerified, false);
    }

    assert.equal(calls.filter((c) => c.method === 'PATCH').length, 0);
    assert.equal(calls.filter((c) => c.reqPath.includes('/check')).length, 0);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-05: consecutive single-account failures keep stale cache within 60m and expire past 60m; whole-batch failure marks cache stale', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-consec-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    let clockMs = 1_800_000_000_000;
    let mode = 'all_ok';

    const { httpJson } = createMockGateway({
      quotaHandler: async () => {
        const nowSec = Math.floor(clockMs / 1000);
        if (mode === 'all_ok') {
          return {
            status: 200,
            headers: {},
            data: {
              now: nowSec,
              accounts: [
                {
                  id: 10,
                  label: 'Acc-10-Ultra',
                  tier: 2,
                  buckets: [
                    { window: '5h', kind: 1, remaining: 70, capacity: 100, used_percent: 30, resets_at: Math.floor((1_800_000_000_000 + 3 * 3600_000) / 1000) },
                  ],
                },
                {
                  id: 11,
                  label: 'Acc-11-Ultra',
                  tier: 2,
                  buckets: [
                    { window: '5h', kind: 1, remaining: 50, capacity: 100, used_percent: 50, resets_at: Math.floor((1_800_000_000_000 + 3 * 3600_000) / 1000) },
                  ],
                },
              ],
            },
          };
        }
        if (mode === 'partial_fail') {
          return {
            status: 200,
            headers: {},
            data: {
              now: nowSec,
              accounts: [
                { id: 10, label: 'Acc-10-Ultra', tier: 2, buckets: [], error: 'upstream timeout' },
                { id: 11, label: 'Acc-11-Ultra', tier: 2, buckets: [{ window: '5h', kind: 1, remaining: 45, capacity: 100, used_percent: 55, resets_at: nowSec + 3600 }] },
              ],
            },
          };
        }
        return { status: 502, headers: {}, data: { error: 'bad gateway' } };
      },
    });

    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      rateFilePath: path.join(tmp, 'quota-rate.json'),
      httpJson,
      nowFn: () => clockMs,
    });
    svc.savePrefs({ quotaSource: 'web_preferred' });

    // Batch 1 at t=0 -> both fresh
    const ov0 = await svc.getOverview();
    assert.equal(ov0.accounts.find((a) => a.id === 10).webQuota.buckets['5h'].state, 'fresh');

    // Batch 2 at t=+16m -> 1st single-account failure on #10 -> stale, original observedAtMs preserved
    clockMs += 16 * 60_000;
    mode = 'partial_fail';
    const ov16 = await svc.getOverview();
    const a10_16 = ov16.accounts.find((a) => a.id === 10);
    assert.equal(a10_16.webQuota.buckets['5h'].state, 'stale');
    assert.equal(a10_16.webQuota.buckets['5h'].leftPct, 70);
    assert.equal(a10_16.webQuota.buckets['5h'].observedAtMs, 1_800_000_000_000);

    // Batch 3 at t=+32m -> 2nd consecutive single-account failure on #10 (still <60m) -> MUST STILL preserve #10 stale cache!
    clockMs += 16 * 60_000;
    const ov32 = await svc.getOverview();
    const a10_32 = ov32.accounts.find((a) => a.id === 10);
    assert.equal(a10_32.webQuota.buckets['5h'].state, 'stale');
    assert.equal(a10_32.webQuota.buckets['5h'].leftPct, 70);
    assert.equal(a10_32.webQuota.buckets['5h'].observedAtMs, 1_800_000_000_000);

    // Batch 4 at t=+48m -> whole-batch 502 failure -> #11 (previously fresh at +32m) MUST flip to stale!
    clockMs += 16 * 60_000;
    mode = 'batch_502';
    const ov48 = await svc.getOverview();
    const a11_48 = ov48.accounts.find((a) => a.id === 11);
    assert.equal(a11_48.webQuota.buckets['5h'].state, 'stale');
    assert.equal(a11_48.webQuota.buckets['5h'].source, 'web_stale');
    assert.equal(ov48.webQuotaMeta.effectiveSource, 'web_stale');

    // At t=+62m (background view) -> #10 exceeded 60m cap -> needs_refresh & null!
    clockMs += 14 * 60_000;
    const ov62 = await svc.getOverview({ visible: false });
    const a10_62 = ov62.accounts.find((a) => a.id === 10);
    assert.equal(a10_62.webQuota.buckets['5h'].state, 'needs_refresh');
    assert.equal(a10_62.webQuota.buckets['5h'].leftPct, null);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-05: whitelisted web-quota-cache.json persists across sidecar restarts with 0 extra queries and zero secrets', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-cache-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    let clockMs = 1_800_000_000_000;
    let quotaHits = 0;
    const { httpJson } = createMockGateway({
      quotaHandler: async () => {
        quotaHits += 1;
        return {
          status: 200,
          headers: {},
          data: {
            now: Math.floor(clockMs / 1000),
            accounts: [
              { id: 10, label: 'SECRET_LABEL_10', tier: 3, buckets: [{ window: '5h', kind: 1, remaining: 43, capacity: 100, used_percent: 57, resets_at: Math.floor(clockMs / 1000) + 7200, raw: ['RAW_SENSITIVE'] }] },
            ],
          },
        };
      },
    });
    const dataDir = path.join(tmp, 'prefs');
    const rateFile = path.join(tmp, 'quota-rate.json');

    const svc1 = createQuotaService({ env: { WEBQUOTA_ROOT: tmp }, dataDir, rateFilePath: rateFile, httpJson, nowFn: () => clockMs });
    svc1.savePrefs({ quotaSource: 'web_preferred' });
    await svc1.getOverview({ visible: true });
    assert.equal(quotaHits, 1);

    const cacheRaw = fs.readFileSync(path.join(dataDir, 'web-quota-cache.json'), 'utf-8');
    assert.equal(cacheRaw.includes('SECRET_LABEL_10'), false);
    assert.equal(cacheRaw.includes('RAW_SENSITIVE'), false);

    // Restart within 900s -> 0 upstream queries AND preserves fresh cached 43% for #10!
    clockMs += 5 * 60_000;
    const svc2 = createQuotaService({ env: { WEBQUOTA_ROOT: tmp }, dataDir, rateFilePath: rateFile, httpJson, nowFn: () => clockMs });
    const ov2 = await svc2.getOverview({ visible: true });
    assert.equal(quotaHits, 1);
    assert.equal(ov2.accounts.find((a) => a.id === 10).webQuota.buckets['5h'].leftPct, 43);
    assert.equal(ov2.accounts.find((a) => a.id === 10).webQuota.buckets['5h'].state, 'fresh');
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

function makeUsageHtmlPreload({ used5h = 0.0004, used7d = 0.0012, resetIso = '2027-01-01T05:00:00Z', chunked = false } = {}) {
  const payload = [{
    data: {
      viewer: {
        if_can_see_usage_limits: {
          rpcs: {
            getUsageInfo: {
              subscriptionTier: 'TIER_ULTRA',
              pools: [
                { poolType: 'GXU_FIVE_HOURLY', percentageUsed: used5h, gxu: { windowRefreshesAt: resetIso } },
                { poolType: 'GXU_WEEKLY', percentageUsed: used7d, gxu: { windowRefreshesAt: '2027-01-07T00:00:00Z' } },
              ],
            },
          },
        },
      },
    },
  }];
  if (!chunked) {
    return `<html><body><script data-bg3-relay-preload>${JSON.stringify({ events: [{ kind: 'next', data: payload[0].data }] })}</script></body></html>`;
  }
  const jsonStr = ")]}'\n" + JSON.stringify(payload);
  const mid = Math.floor(jsonStr.length / 2);
  return `<html><body>
    <script data-bg3-relay-preload>${JSON.stringify({ events: [{ id: 'q1', chunk: jsonStr.slice(0, mid) }] })}</script>
    <script data-bg3-relay-preload>${JSON.stringify({ events: [{ id: 'q1', chunk: jsonStr.slice(mid) }] })}</script>
  </body></html>`;
}

test('501NoClue: parseGraphqlUsage & parseUsageFromPage parse GraphQL, VALIDATION_ERROR, and chunked /usage HTML', () => {
  const okGql = parseGraphqlUsage(")]}'\n" + JSON.stringify([{
    data: {
      viewer: {
        if_can_see_usage_limits: {
          rpcs: {
            getUsageInfo: {
              subscriptionTier: 'TIER_ULTRA',
              pools: [{ poolType: 'GXU_FIVE_HOURLY', percentageUsed: 0.0004 }],
            },
          },
        },
      },
    },
  }]));
  assert.equal(okGql.tier, 'TIER_ULTRA');
  assert.equal(okGql.pools[0].percentageUsed, 0.0004);

  assert.throws(
    () => parseGraphqlUsage(JSON.stringify([{ errors: [{ errorType: 'VALIDATION_ERROR', message: 'persisted query invalid' }] }])),
    (err) => err.code === 'USAGE_QUERY_INVALID',
  );

  const fromNext = parseUsageFromPage(makeUsageHtmlPreload({ used5h: 0.025, chunked: false }));
  assert.equal(fromNext.pools[0].percentageUsed, 0.025);

  const fromChunks = parseUsageFromPage(makeUsageHtmlPreload({ used5h: 0.0008, chunked: true }));
  assert.equal(fromChunks.tier, 'TIER_ULTRA');
  assert.equal(fromChunks.pools[0].percentageUsed, 0.0008);
});

test('501NoClue: brokenQueries triggers 10m cooldown, skips GraphQL during cooldown, recovers after expiry, and never relaxes 15m TTL/4h cap', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-bq-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    let clockMs = 1_800_000_000_000;
    let gqlShouldFail = true;
    let gqlHits = 0;
    let htmlHits = 0;

    const { httpJson } = createMockGateway({
      cookies: [
        { id: 10, label: 'Acc-10-Ultra', status: 'enabled', health: 'ok', authuser: 0, has_osid: true, cookie: 'SECRET_COOKIE_10' },
      ],
      quotaHandler: async () => {
        throw new Error('gateway /admin/api/quota should not be called in graphql transport');
      },
    });

    const mockFetch = async (url) => {
      if (String(url).includes('executeQuery')) {
        gqlHits += 1;
        if (gqlShouldFail) {
          return {
            ok: true,
            status: 200,
            text: async () => JSON.stringify([{ errors: [{ errorType: 'VALIDATION_ERROR', message: 'Unknown field getUsageInfo on Viewer' }] }]),
          };
        }
        return {
          ok: true,
          status: 200,
          text: async () => ")]}'\n" + JSON.stringify([{
            data: {
              viewer: {
                if_can_see_usage_limits: {
                  rpcs: {
                    getUsageInfo: {
                      subscriptionTier: 'TIER_ULTRA',
                      pools: [
                        { poolType: 'GXU_FIVE_HOURLY', percentageUsed: 0.0008, gxu: { windowRefreshesAt: new Date(clockMs + 3600_000).toISOString() } },
                        { poolType: 'GXU_WEEKLY', percentageUsed: 0.0020, gxu: { windowRefreshesAt: new Date(clockMs + 86400_000).toISOString() } },
                      ],
                    },
                  },
                },
              },
            },
          }]),
        };
      }
      if (String(url).includes('/usage')) {
        htmlHits += 1;
        return {
          ok: true,
          status: 200,
          text: async () => makeUsageHtmlPreload({
            used5h: 0.0004,
            used7d: 0.0010,
            resetIso: new Date(clockMs + 3600_000).toISOString(),
            chunked: true,
          }),
        };
      }
      throw new Error(`Unexpected URL: ${url}`);
    };

    const dataDir = path.join(tmp, 'prefs');
    const rateFile = path.join(tmp, 'quota-rate.json');
    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir,
      rateFilePath: rateFile,
      httpJson,
      fetchFn: mockFetch,
      quotaTransport: 'graphql',
      nowFn: () => clockMs,
    });
    svc.savePrefs({ quotaSource: 'web_preferred' });

    // Batch 1 at t=0: GraphQL fails with VALIDATION_ERROR -> falls back once to /usage HTML, records 10m brokenQueries
    const ov0 = await svc.getOverview({ visible: true });
    assert.equal(gqlHits, 1);
    assert.equal(htmlHits, 1);
    const acc0 = ov0.accounts.find((a) => a.id === 10);
    assert.equal(acc0.webQuota.source, 'web_html_fallback');
    assert.equal(acc0.webQuota.fallbackReason, 'graphql_validation_error');
    assert.equal(acc0.webQuota.buckets['5h'].source, 'web_html_fallback');
    assert.equal(acc0.webQuota.buckets['5h'].exactUsedPercent, 0.04);
    assert.equal(acc0.webQuota.buckets['5h'].exactRemainingPercent, 99.96);
    assert.equal(acc0.webQuota.buckets['5h'].lastDeltaPercent, null);
    assert.equal(ov0.webQuotaMeta.brokenQueryCount, 1);
    assert.equal(ov0.webQuotaMeta.brokenQueries[0].untilMs, clockMs + BROKEN_QUERY_COOLDOWN_MS);

    // At t=+5m (inside both 10m brokenQueries & 15m TTL): getOverview MUST obey 15m TTL and send 0 requests!
    clockMs += 5 * 60_000;
    const ov5 = await svc.getOverview({ visible: true });
    assert.equal(gqlHits, 1);
    assert.equal(htmlHits, 1);
    assert.equal(ov5.webQuotaMeta.status, 'ok');

    // Direct per-account fetch during 10m cooldown (t=+5m) MUST skip GraphQL completely and hit /usage HTML directly!
    const directDuringCooldown = await svc.fetchAccountUsageWithFallback(
      { id: 10, authuser: 0, cookie: 'SECRET_COOKIE_10' },
      { nowMs: clockMs },
    );
    assert.equal(gqlHits, 1, 'GraphQL must NOT be hit during 10m brokenQueries cooldown');
    assert.equal(htmlHits, 2);
    assert.equal(directDuringCooldown.source, 'web_html_fallback');
    assert.equal(directDuringCooldown.fallbackReason, 'broken_query_cooldown:graphql_validation_error');

    // Confirm brokenQueries persists across restart within 10m without leaking cookies
    const cacheRaw = fs.readFileSync(path.join(dataDir, 'web-quota-cache.json'), 'utf-8');
    assert.equal(cacheRaw.includes('SECRET_COOKIE_10'), false);
    const svcRestart = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir,
      rateFilePath: rateFile,
      httpJson,
      fetchFn: mockFetch,
      quotaTransport: 'graphql',
      nowFn: () => clockMs,
    });
    const directAfterRestart = await svcRestart.fetchAccountUsageWithFallback(
      { id: 10, authuser: 0, cookie: 'SECRET_COOKIE_10' },
      { nowMs: clockMs },
    );
    assert.equal(gqlHits, 1, 'Cooldown restored from disk must still skip GraphQL');
    assert.equal(htmlHits, 3);
    assert.equal(directAfterRestart.fallbackReason, 'broken_query_cooldown:graphql_validation_error');

    // At t=+16m (> 10m brokenQueries cooldown AND > 15m TTL): GraphQL recovers & computes -0.04% delta!
    clockMs += 11 * 60_000;
    gqlShouldFail = false;
    const ov16 = await svcRestart.getOverview({ visible: true });
    assert.equal(gqlHits, 2);
    assert.equal(htmlHits, 3);
    const acc16 = ov16.accounts.find((a) => a.id === 10);
    assert.equal(acc16.webQuota.source, 'web');
    assert.equal(acc16.webQuota.fallbackReason, null);
    assert.equal(acc16.webQuota.buckets['5h'].exactUsedPercent, 0.08);
    assert.equal(acc16.webQuota.buckets['5h'].exactRemainingPercent, 99.92);
    assert.equal(acc16.webQuota.buckets['5h'].lastDeltaPercent, -0.04);
    assert.equal(ov16.webQuotaMeta.brokenQueryCount, 0);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('501NoClue + Unnori: gateway per-account schema error triggers HTML fallback and multi-batch delta resets to 0 on window reset', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-gw-fb-'));
  try {
    fs.mkdirSync(path.join(tmp, 'data'), { recursive: true });
    let clockMs = 1_800_000_000_000;
    let mode = 'gw_schema_err';
    let gqlHits = 0;
    let htmlHits = 0;

    const { httpJson } = createMockGateway({
      cookies: [
        { id: 10, label: 'Acc-10-Ultra', status: 'enabled', health: 'ok', authuser: 0, has_osid: true, cookie: 'SECRET_COOKIE_10' },
      ],
      quotaHandler: async () => {
        const nowSec = Math.floor(clockMs / 1000);
        if (mode === 'gw_schema_err') {
          return {
            status: 200,
            headers: {},
            data: {
              now: nowSec,
              accounts: [
                { id: 10, label: 'Acc-10-Ultra', tier: 3, buckets: [], error: 'VALIDATION_ERROR: query_signature expired' },
              ],
            },
          };
        }
        if (mode === 'gw_ok_same') {
          return {
            status: 200,
            headers: {},
            data: {
              now: nowSec,
              accounts: [
                {
                  id: 10,
                  label: 'Acc-10-Ultra',
                  tier: 3,
                  buckets: [
                    { window: '5h', kind: 1, used_ratio: 0.0004, used_percent: 0.04, resets_at: Math.floor((1_800_000_000_000 + 20 * 60_000) / 1000) },
                  ],
                },
              ],
            },
          };
        }
        return {
          status: 200,
          headers: {},
          data: {
            now: nowSec,
            accounts: [
              {
                id: 10,
                label: 'Acc-10-Ultra',
                tier: 3,
                buckets: [
                  { window: '5h', kind: 1, used_ratio: 0, used_percent: 0, resets_at: nowSec + 5 * 3600 },
                ],
              },
            ],
          },
        };
      },
    });

    const mockFetch = async (url) => {
      if (String(url).includes('executeQuery')) {
        gqlHits += 1;
        return { ok: false, status: 404, text: async () => 'Not Found' };
      }
      if (String(url).includes('/usage')) {
        htmlHits += 1;
        return {
          ok: true,
          status: 200,
          text: async () => makeUsageHtmlPreload({
            used5h: 0.0004,
            resetIso: new Date(1_800_000_000_000 + 20 * 60_000).toISOString(),
          }),
        };
      }
      throw new Error(`Unexpected URL: ${url}`);
    };

    const svc = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs'),
      rateFilePath: path.join(tmp, 'quota-rate.json'),
      httpJson,
      fetchFn: mockFetch,
      nowFn: () => clockMs,
    });
    svc.savePrefs({ quotaSource: 'web_preferred' });

    // Batch 1 (t=0): 8083 returns schema error -> fallback runs GraphQL (404) -> /usage HTML
    const ov0 = await svc.getOverview({ visible: true });
    assert.equal(gqlHits, 1);
    assert.equal(htmlHits, 1);
    const b0 = ov0.accounts.find((a) => a.id === 10).webQuota.buckets['5h'];
    assert.equal(b0.source, 'web_html_fallback');
    assert.equal(b0.fallbackReason, 'graphql_http_404');
    assert.equal(b0.exactRemainingPercent, 99.96);
    assert.equal(b0.lastDeltaPercent, null);

    // Batch 2 (t=+15m): 8083 returns same 0.04% -> lastDeltaPercent === 0
    clockMs += 15 * 60_000;
    mode = 'gw_ok_same';
    const ov15 = await svc.getOverview({ visible: true });
    const b15 = ov15.accounts.find((a) => a.id === 10).webQuota.buckets['5h'];
    assert.equal(b15.lastDeltaPercent, 0);

    // Batch 3 (t=+30m, crossed resetAtMs at +20m): window reset to 0% used -> lastDeltaPercent resets to 0
    clockMs += 15 * 60_000;
    mode = 'gw_reset';
    const ov30 = await svc.getOverview({ visible: true });
    const b30 = ov30.accounts.find((a) => a.id === 10).webQuota.buckets['5h'];
    assert.equal(b30.exactUsedPercent, 0);
    assert.equal(b30.exactRemainingPercent, 100);
    assert.equal(b30.lastDeltaPercent, 0);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('UI: renderMonitorHtml includes 0.0001% precision, restrained delta chips, and fallback badges without breaking client-side switching', async () => {
  const { server, port } = await startStandaloneServer({
    service: {
      getOverview: async () => ({ ok: true, services: { gatewayUp: true, relayUp: true }, accounts: [], summary: {} }),
      toggleAccount: async () => ({ ok: true }),
      patchGatewayConfig: async () => ({ ok: true }),
      resetProxies: async () => ({ ok: true, resetIds: [] }),
      refreshVideoQuota: async () => ({ ok: true, videoQuota: null }),
      savePrefs: (p) => p,
    },
  });
  try {
    const htmlRes = await fetch(`http://127.0.0.1:${port}/`);
    const html = await htmlRes.text();
    for (const token of ['delta5hTag', 'delta7dTag', 'fmtDeltaPct', 'setDeltaTag', '页面兜底', '本轮 ', 'fmtPctDisplay']) {
      assert.ok(html.includes(token), `Missing UI delta/fallback token: ${token}`);
    }
    const fnBody = html.slice(html.indexOf('function selectAccountInSnapshot'), html.indexOf('function renderAccounts'));
    assert.equal(fnBody.includes('postApi'), false);
    assert.equal(fnBody.includes('fetch('), false);
  } finally {
    await new Promise((r) => server.close(r));
  }
});

