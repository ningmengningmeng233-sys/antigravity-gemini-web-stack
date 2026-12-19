import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import vm from 'node:vm';

import {
  collectCrossPlatformRootCandidates,
  queryLocalDbProxyState,
  resolveDefaultRateFilePath,
  resolveStackPaths,
} from './quota_paths.mjs';
import { createQuotaService, sanitizeAccount } from './quota_service.mjs';
import {
  classifyProxyStatus,
  resolveAccountProxyBinding,
  summarizeProxyPool,
} from './quota_snapshot.mjs';
import { renderMonitorHtml } from './ui.mjs';
import { renderMonitorClientScript } from './ui_client.mjs';

function makeRequestsTable(db, nowSec) {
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
  db.prepare('INSERT INTO requests (ts, model, account_id, status, prompt_tokens, output_tokens) VALUES (?, ?, ?, ?, ?, ?)')
    .run(nowSec - 600, 'gemini-4-neon', 10, 200, 10000, 500);
}

test('WO-03: queryLocalDbProxyState reads proxies & accounts.proxy_id read-only without leaking proxy URLs', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-proxy-db-'));
  try {
    const dbPath = path.join(tmp, 'gemini.db');
    const db = new DatabaseSync(dbPath);
    db.exec(`
      CREATE TABLE proxies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        weight INTEGER NOT NULL DEFAULT 1,
        fail_count INTEGER NOT NULL DEFAULT 0,
        last_used INTEGER,
        last_error TEXT,
        created_at INTEGER NOT NULL
      );
      CREATE TABLE accounts (
        id INTEGER PRIMARY KEY,
        label TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'enabled',
        proxy_id INTEGER NOT NULL DEFAULT 0
      );
    `);
    db.prepare('INSERT INTO proxies (id, name, url, enabled, weight, fail_count, last_used, last_error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)')
      .run(1, 'Tokyo-01', 'http://secret_user:secret_pass@127.0.0.1:7890', 1, 2, 0, 1800000000, '', 1790000000);
    db.prepare('INSERT INTO proxies (id, name, url, enabled, weight, fail_count, last_used, last_error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)')
      .run(2, 'US-West', 'socks5://user2:pass2@127.0.0.1:7891', 1, 1, 4, 1800000100, '502 bad gateway', 1790000000);
    db.prepare('INSERT INTO proxies (id, name, url, enabled, weight, fail_count, last_used, last_error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)')
      .run(3, 'EU-Disabled', 'http://127.0.0.1:7892', 0, 1, 0, null, '', 1790000000);

    db.prepare('INSERT INTO accounts (id, label, status, proxy_id) VALUES (?, ?, ?, ?)').run(10, 'Acc-10', 'enabled', 1);
    db.prepare('INSERT INTO accounts (id, label, status, proxy_id) VALUES (?, ?, ?, ?)').run(11, 'Acc-11', 'enabled', 2);
    db.prepare('INSERT INTO accounts (id, label, status, proxy_id) VALUES (?, ?, ?, ?)').run(12, 'Acc-12', 'enabled', 0);
    db.close();

    const state = queryLocalDbProxyState(dbPath);
    assert.equal(state.available, true);
    assert.equal(state.hasProxiesTable, true);
    assert.equal(state.error, null);
    assert.equal(state.proxies.length, 3);
    assert.equal(state.proxies[0].name, 'Tokyo-01');
    assert.equal(state.proxies[1].failCount, 4);
    assert.equal(state.proxies[2].enabled, false);
    assert.equal(state.accountBindings['10'], 1);
    assert.equal(state.accountBindings['11'], 2);
    assert.equal(state.accountBindings['12'], 0);

    const serialized = JSON.stringify(state);
    assert.equal(serialized.includes('secret_user'), false);
    assert.equal(serialized.includes('secret_pass'), false);
    assert.equal(serialized.includes('pass2'), false);
    assert.equal(serialized.includes('7890'), false);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-03: queryLocalDbProxyState gracefully degrades when legacy DB lacks proxies table or proxy_id column', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-proxy-legacy-'));
  try {
    const dbPath = path.join(tmp, 'gemini.db');
    const db = new DatabaseSync(dbPath);
    db.exec(`
      CREATE TABLE accounts (
        id INTEGER PRIMARY KEY,
        label TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'enabled'
      );
    `);
    db.prepare('INSERT INTO accounts (id, label, status) VALUES (?, ?, ?)').run(1, 'Legacy-Acc', 'enabled');
    db.close();

    const legacy = queryLocalDbProxyState(dbPath);
    assert.equal(legacy.available, true);
    assert.equal(legacy.hasProxiesTable, false);
    assert.deepEqual(legacy.proxies, []);
    assert.deepEqual(legacy.accountBindings, {});
    assert.equal(legacy.error, null);

    const missing = queryLocalDbProxyState(path.join(tmp, 'nonexistent.db'));
    assert.equal(missing.available, false);
    assert.deepEqual(missing.proxies, []);
    assert.equal(missing.error, 'database_missing');
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-03: snapshot proxy binding & pool summarization cover /admin/api/cookies incremental fields and degraded states', () => {
  assert.equal(classifyProxyStatus({ bound: false }), 'unbound');
  assert.equal(classifyProxyStatus({ enabled: false }), 'disabled');
  assert.equal(classifyProxyStatus({ enabled: true, failCount: 3 }), 'degraded');
  assert.equal(classifyProxyStatus({ enabled: true, failCount: 0, rawStatus: 'cooling' }), 'degraded');
  assert.equal(classifyProxyStatus({ enabled: true, failCount: 1, rawStatus: 'ok' }), 'healthy');

  const proxyById = new Map([
    [1, { id: 1, name: 'Tokyo-01', enabled: true, failCount: 0, status: 'healthy' }],
    [2, { id: 2, name: 'US-West', enabled: true, failCount: 4, status: 'degraded' }],
    [3, { id: 3, name: 'EU-Off', enabled: false, failCount: 0, status: 'disabled' }],
  ]);

  // Incremental fields from /admin/api/cookies take precedence
  const fromCookies = resolveAccountProxyBinding(
    { id: 10, proxy_id: 1, proxy_name: 'Tokyo-01-Live', proxy_enabled: true, proxy_fail_count: 3 },
    { proxyById },
  );
  assert.deepEqual(fromCookies, {
    id: 1,
    name: 'Tokyo-01-Live',
    enabled: true,
    failCount: 3,
    status: 'degraded',
  });

  // Fallback to DB proxy_id when /admin/api/cookies omits proxy_id
  const fromDbFallback = resolveAccountProxyBinding({ id: 11 }, { proxyById, dbProxyId: 2 });
  assert.deepEqual(fromDbFallback, {
    id: 2,
    name: 'US-West',
    enabled: true,
    failCount: 4,
    status: 'degraded',
  });

  // Explicit proxy_id=0 clears stale DB binding
  const explicitUnbound = resolveAccountProxyBinding({ id: 12, proxy_id: 0 }, { proxyById, dbProxyId: 1 });
  assert.deepEqual(explicitUnbound, {
    id: null,
    name: '',
    enabled: false,
    failCount: 0,
    status: 'unbound',
  });

  const accs = [
    sanitizeAccount({ id: 10, label: 'A10', status: 'enabled', proxy_id: 1, proxy_name: 'Tokyo-01', proxy_enabled: true, proxy_fail_count: 0 }, null, undefined, { proxyById }),
    sanitizeAccount({ id: 11, label: 'A11', status: 'enabled', proxy_id: 2, proxy_name: 'US-West', proxy_enabled: true, proxy_fail_count: 4 }, null, undefined, { proxyById }),
    sanitizeAccount({ id: 12, label: 'A12', status: 'enabled', proxy_id: 0 }, null, undefined, { proxyById }),
  ];

  const pool = summarizeProxyPool(
    [
      { id: 1, name: 'Tokyo-01', url: 'http://user:pass@127.0.0.1:7890', enabled: true, fail_count: 0 },
      { id: 2, name: 'US-West', url: 'http://user:pass@127.0.0.1:7891', enabled: true, fail_count: 4 },
      { id: 3, name: 'EU-Off', url: 'http://127.0.0.1:7892', enabled: false, fail_count: 0 },
    ],
    accs,
  );
  assert.equal(pool.total, 3);
  assert.equal(pool.enabled, 2);
  assert.equal(pool.healthy, 1);
  assert.equal(pool.degraded, 1);
  assert.equal(pool.items[0].boundCount, 1);
  assert.equal(pool.items[1].boundCount, 1);
  assert.equal(pool.items[2].boundCount, 0);
  assert.equal(JSON.stringify(pool).includes('pass'), false);
  assert.equal(JSON.stringify(pool).includes('7890'), false);
});

test('WO-03: getOverview merges DB & 8083 proxy data with zero quota queries and degrades cleanly on legacy DB', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-svc-proxy-'));
  let quotaCalls = 0;
  try {
    const dataDir = path.join(tmp, 'data');
    fs.mkdirSync(dataDir, { recursive: true });
    const nowSec = Math.floor(Date.now() / 1000);
    const dbPath = path.join(dataDir, 'gemini.db');
    const db = new DatabaseSync(dbPath);
    makeRequestsTable(db, nowSec);
    db.exec(`
      CREATE TABLE proxies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        weight INTEGER NOT NULL DEFAULT 1,
        fail_count INTEGER NOT NULL DEFAULT 0,
        last_used INTEGER,
        last_error TEXT,
        created_at INTEGER NOT NULL
      );
      CREATE TABLE accounts (
        id INTEGER PRIMARY KEY,
        label TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'enabled',
        proxy_id INTEGER NOT NULL DEFAULT 0
      );
    `);
    db.prepare('INSERT INTO proxies (id, name, url, enabled, weight, fail_count, last_used, last_error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)')
      .run(1, 'Node-JP', 'http://u:p@127.0.0.1:7890', 1, 1, 0, nowSec, '', nowSec - 100);
    db.prepare('INSERT INTO proxies (id, name, url, enabled, weight, fail_count, last_used, last_error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)')
      .run(2, 'Node-US', 'http://u:p@127.0.0.1:7891', 1, 1, 5, nowSec, 'timeout', nowSec - 100);
    db.prepare('INSERT INTO accounts (id, label, status, proxy_id) VALUES (?, ?, ?, ?)').run(10, 'Acc-10', 'enabled', 1);
    db.prepare('INSERT INTO accounts (id, label, status, proxy_id) VALUES (?, ?, ?, ?)').run(11, 'Acc-11', 'enabled', 2);
    db.close();

    // Case 1: 8083 /admin/api/proxies fails (404), falls back to read-only DB proxies & accounts.proxy_id
    const svcFallback = createQuotaService({
      env: { WEBQUOTA_ROOT: tmp },
      dataDir: path.join(tmp, 'prefs1'),
      rateFilePath: path.join(tmp, 'rate1.json'),
      httpJson: async ({ port, reqPath }) => {
        if (port === 8084 && reqPath === '/_relay/health') return { status: 200, data: { ok: true } };
        if (reqPath === '/admin/api/quota') {
          quotaCalls += 1;
          return { status: 200, data: {} };
        }
        if (reqPath === '/admin/api/cookies') {
          return {
            status: 200,
            data: {
              items: [
                { id: 10, label: 'Acc-10', status: 'enabled', health: 'ok', authuser: 0 },
                { id: 11, label: 'Acc-11', status: 'enabled', health: 'ok', authuser: 1, proxy_id: 2, proxy_name: 'Node-US', proxy_enabled: true, proxy_fail_count: 5 },
              ],
            },
          };
        }
        if (reqPath === '/admin/api/usage') return { status: 200, data: { items: [] } };
        if (reqPath === '/admin/api/config') return { status: 200, data: { config: { web_channel: true } } };
        if (reqPath === '/admin/api/proxies') return { status: 404, data: {} };
        return { status: 404, data: {} };
      },
    });

    const ov1 = await svcFallback.getOverview();
    assert.equal(quotaCalls, 0, 'Must never issue upstream /admin/api/quota requests in local mode');
    assert.equal(ov1.proxyPool.total, 2);
    assert.equal(ov1.proxyPool.enabled, 2);
    assert.equal(ov1.proxyPool.healthy, 1);
    assert.equal(ov1.proxyPool.degraded, 1);
    assert.deepEqual(ov1.accounts.find((a) => a.id === 10).proxy, {
      id: 1,
      name: 'Node-JP',
      enabled: true,
      failCount: 0,
      status: 'healthy',
    });
    assert.deepEqual(ov1.accounts.find((a) => a.id === 11).proxy, {
      id: 2,
      name: 'Node-US',
      enabled: true,
      failCount: 5,
      status: 'degraded',
    });

    // Case 2: Legacy DB with no proxies table and empty /admin/api/proxies
    const legacyDir = path.join(tmp, 'legacy');
    fs.mkdirSync(path.join(legacyDir, 'data'), { recursive: true });
    const legacyDb = new DatabaseSync(path.join(legacyDir, 'data', 'gemini.db'));
    makeRequestsTable(legacyDb, nowSec);
    legacyDb.close();

    const svcLegacy = createQuotaService({
      env: { WEBQUOTA_ROOT: legacyDir },
      dataDir: path.join(tmp, 'prefs2'),
      rateFilePath: path.join(tmp, 'rate2.json'),
      httpJson: async ({ port, reqPath }) => {
        if (port === 8084 && reqPath === '/_relay/health') return { status: 200, data: { ok: true } };
        if (reqPath === '/admin/api/cookies') {
          return { status: 200, data: { items: [{ id: 10, label: 'Acc-10', status: 'enabled', health: 'ok', authuser: 0 }] } };
        }
        if (reqPath === '/admin/api/usage') return { status: 200, data: { items: [] } };
        if (reqPath === '/admin/api/config') return { status: 200, data: { config: {} } };
        if (reqPath === '/admin/api/proxies') return { status: 200, data: { items: [] } };
        return { status: 404, data: {} };
      },
    });
    const ov2 = await svcLegacy.getOverview();
    assert.deepEqual(ov2.proxyPool, {
      total: 0,
      enabled: 0,
      healthy: 0,
      degraded: 0,
      items: [],
    });
    assert.deepEqual(ov2.accounts[0].proxy, {
      id: null,
      name: '',
      enabled: false,
      failCount: 0,
      status: 'unbound',
    });
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-03: cross-platform path resolution supports darwin, linux, and win32 portably', () => {
  const macCandidates = collectCrossPlatformRootCandidates({ HOME: '/Users/user' }, 'darwin');
  assert.ok(macCandidates.some((p) => p.includes('Library') && p.includes('Application Support')));

  const linuxCandidates = collectCrossPlatformRootCandidates(
    { HOME: '/home/user', XDG_DATA_HOME: '/home/user/.local/share' },
    'linux',
  );
  assert.ok(linuxCandidates.some((p) => p.includes('.local') && p.includes('gemini-web2api-go')));

  const winCandidates = collectCrossPlatformRootCandidates(
    { USERPROFILE: 'D:\\mock_profile', LOCALAPPDATA: 'D:\\mock_profile\\AppData\\Local' },
    'win32',
  );
  assert.ok(winCandidates.some((p) => p.includes('AppData') && p.includes('gemini-web2api-go')));

  const macRate = resolveDefaultRateFilePath({ env: { HOME: '/Users/user' }, platform: 'darwin' });
  assert.ok(macRate.includes('Library') && macRate.includes('Caches') && macRate.endsWith('quota-rate.json'));

  const linuxRate = resolveDefaultRateFilePath({ env: { HOME: '/home/user', XDG_CACHE_HOME: '/tmp/xdg-cache' }, platform: 'linux' });
  assert.ok(linuxRate.startsWith(path.join('/tmp/xdg-cache', 'AGY-Gateway')));

  // resolveStackPaths honors tilde expansion when HOME is set
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-tilde-'));
  try {
    fs.mkdirSync(path.join(tmp, 'stack', 'data'), { recursive: true });
    fs.writeFileSync(path.join(tmp, 'stack', 'stack-config.json'), JSON.stringify({ gateway: { port: 18083 } }), 'utf-8');
    const resolved = resolveStackPaths({ HOME: tmp, WEBQUOTA_ROOT: '~/stack' });
    assert.equal(resolved.root, path.resolve(tmp, 'stack'));
    assert.equal(resolved.gatewayPort, 18083);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('WO-03: UI renders per-account proxy badges, degraded alert badges, and keeps single/empty proxy UI clean', () => {
  const html = renderMonitorHtml();
  for (const token of ['svcProxyPool', 'proxyPoolStrip', 'formatAccountProxyBadge', '出口: ', '未绑定', '出口异常', '出口停用']) {
    assert.ok(html.includes(token), `Missing UI proxy token: ${token}`);
  }

  // Execute client script helpers in an isolated VM with lightweight DOM stubs
  const elements = new Map();
  const makeEl = (id) => {
    const el = {
      id,
      innerHTML: '',
      textContent: '',
      className: '',
      title: '',
      value: '',
      hidden: false,
      disabled: false,
      style: { setProperty() {} },
      classList: {
        _set: new Set(),
        toggle(c, f) { if (f) this._set.add(c); else this._set.delete(c); },
        contains(c) { return this._set.has(c); },
        add(c) { this._set.add(c); },
        remove(c) { this._set.delete(c); },
      },
      setAttribute() {},
      addEventListener() {},
      querySelectorAll() { return []; },
      getBoundingClientRect() { return { width: 640 }; },
    };
    elements.set(id, el);
    return el;
  };

  for (const id of [
    'protoTag', 'svcGw', 'svcRelay', 'svcPool', 'svcProxyPool', 'updatedAt', 'alertSlot',
    'calibrationDrawer', 'in5hTok', 'in5hReq', 'in7dTok', 'in7dReq', 'inSec', 'inQuotaSource',
    'accountList', 'accCountSub', 'trendSvg', 'chartTooltip', 'chartSub', 'rateList',
    'proxyHealthTag', 'proxyPoolStrip', 'btnWebChannel', 'btnAutoDel', 'videoBody',
    'viewModeTag', 'sourceModeTag', 'rateLimitMeta', 'clockSkewTag', 'btnClearSelection',
    'btnRefreshWebQuota', 'btnResetWebAuth', 'tag5h', 'tag7d', 'tierPills5h', 'tierPills7d',
    'val5hPct', 'delta5hTag', 'cap5hHint', 'bar5hFill', 'bar5hTrack', 'lbl5hStat1', 'stat5hTok',
    'lbl5hStat2', 'stat5hReq', 'lbl5hStat3', 'stat5hReset', 'val7dPct', 'delta7dTag', 'cap7dHint',
    'bar7dFill', 'bar7dTrack', 'lbl7dStat1', 'stat7dTok', 'lbl7dStat2', 'stat24hRate', 'lbl7dStat3', 'stat7dReset',
    'btnRefresh', 'btnSettings', 'btnClosePrefs', 'btnResetPrefs', 'btnSavePrefs',
    'btnPresetNormal', 'btnPresetHigh', 'btnResetProxy', 'btnVideoQuota', 'toast',
  ]) {
    makeEl(id);
  }

  const sandbox = {
    location: { search: '' },
    URLSearchParams,
    document: {
      hidden: true,
      getElementById(id) { return elements.get(id) || makeEl(id); },
      querySelectorAll() { return []; },
      addEventListener() {},
    },
    window: {},
    fetch: async () => ({ ok: true, json: async () => ({ ok: true }) }),
    AbortSignal: { timeout: () => undefined },
    setTimeout: () => 0,
    clearTimeout: () => {},
    Date,
    Math,
    Number,
    String,
    Array,
    Object,
  };
  vm.runInNewContext(renderMonitorClientScript(), sandbox);

  // Scenario 1: Multi-proxy with healthy + degraded + disabled + unbound
  sandbox.render({
    ok: true,
    nowMs: 1_800_000_000_000,
    services: { gatewayUp: true, relayUp: true },
    config: { webChannel: true, autoDeleteConversation: true },
    summary: { enabledAccounts: 3, totalAccounts: 4, pool5h: { remainPct: 80, tone: 'ok' }, pool7d: { remainPct: 90, tone: 'ok' } },
    prefs: { quotaSource: 'local', refreshSec: 10, soft5hTokensM: 60, soft5hRequests: 600, soft7dTokensM: 350, soft7dRequests: 3500 },
    proxies: [
      { id: 1, name: 'Tokyo-01', enabled: true, failCount: 0, status: 'ok' },
      { id: 2, name: 'US-West', enabled: true, failCount: 4, status: 'degraded' },
      { id: 3, name: 'EU-Off', enabled: false, failCount: 0, status: 'disabled' },
    ],
    proxyPool: {
      total: 3,
      enabled: 2,
      healthy: 1,
      degraded: 1,
      items: [
        { id: 1, name: 'Tokyo-01', enabled: true, failCount: 0, status: 'healthy', boundCount: 1 },
        { id: 2, name: 'US-West', enabled: true, failCount: 4, status: 'degraded', boundCount: 1 },
        { id: 3, name: 'EU-Off', enabled: false, failCount: 0, status: 'disabled', boundCount: 1 },
      ],
    },
    accounts: [
      { id: 10, label: 'A10', status: 'enabled', health: 'ok', authuser: 0, tier: 'ultra', proxy: { id: 1, name: 'Tokyo-01', enabled: true, failCount: 0, status: 'healthy' }, estimate: {} },
      { id: 11, label: 'A11', status: 'enabled', health: 'ok', authuser: 1, tier: 'ultra', proxy: { id: 2, name: 'US-West', enabled: true, failCount: 4, status: 'degraded' }, estimate: {} },
      { id: 12, label: 'A12', status: 'enabled', health: 'ok', authuser: 2, tier: 'pro', proxy: { id: 3, name: 'EU-Off', enabled: false, failCount: 0, status: 'disabled' }, estimate: {} },
      { id: 13, label: 'A13', status: 'disabled', health: 'disabled', authuser: 3, tier: 'ultra', proxy: { id: null, name: '', enabled: false, failCount: 0, status: 'unbound' }, estimate: {} },
    ],
  });

  assert.equal(elements.get('svcProxyPool').hidden, false);
  assert.ok(elements.get('svcProxyPool').textContent.includes('出口池 1/2 健康（1 异常）'));
  assert.equal(elements.get('proxyPoolStrip').hidden, false);
  assert.ok(elements.get('proxyHealthTag').textContent.includes('代理异常 1/2'));
  const accHtml = elements.get('accountList').innerHTML;
  assert.ok(accHtml.includes('出口: Tokyo-01'));
  assert.ok(accHtml.includes('出口异常 · US-West'));
  assert.ok(accHtml.includes('出口停用 · EU-Off'));
  assert.ok(accHtml.includes('未绑定'));

  // Scenario 2: No multi-proxy / legacy DB -> top strip & bottom strip remain hidden & uncluttered
  sandbox.render({
    ok: true,
    nowMs: 1_800_000_000_000,
    services: { gatewayUp: true, relayUp: true },
    config: { webChannel: true, autoDeleteConversation: true },
    summary: { enabledAccounts: 1, totalAccounts: 1, pool5h: { remainPct: 95, tone: 'ok' }, pool7d: { remainPct: 98, tone: 'ok' } },
    prefs: { quotaSource: 'local', refreshSec: 10 },
    proxies: [],
    proxyPool: { total: 0, enabled: 0, healthy: 0, degraded: 0, items: [] },
    accounts: [
      { id: 10, label: 'A10', status: 'enabled', health: 'ok', authuser: 0, tier: 'ultra', proxy: { id: null, name: '', enabled: false, failCount: 0, status: 'unbound' }, estimate: {} },
    ],
  });

  assert.equal(elements.get('svcProxyPool').hidden, true);
  assert.equal(elements.get('proxyPoolStrip').hidden, true);
  assert.equal(elements.get('proxyHealthTag').textContent, '代理健康');
  assert.equal(elements.get('accountList').innerHTML.includes('未绑定'), false);
});
