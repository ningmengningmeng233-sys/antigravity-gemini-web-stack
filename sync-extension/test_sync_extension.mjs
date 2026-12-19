import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const bgSource = fs.readFileSync(path.join(__dirname, 'background.js'), 'utf-8');

function createHarness({
  initialConfig = {
    server: 'http://127.0.0.1:8083',
    token: 'tok-test',
    intervalMin: 10,
    accounts: [
      { label: 'Acc0', authuser: 0 },
      { label: 'Acc1', authuser: 1 },
    ],
  },
  initialCookies = [
    { name: 'OSID', value: 'osid-v1', domain: 'gemini.google.com', path: '/' },
    { name: '__Secure-1PSID', value: 'psid-v1', domain: '.google.com', path: '/' },
    { name: '__Secure-1PSIDTS', value: 'psidts-v1', domain: '.google.com', path: '/' },
    { name: '__Secure-1PSIDCC', value: 'psidcc-v1', domain: '.google.com', path: '/' },
    { name: '__Secure-3PSID', value: '3psid-v1', domain: '.google.com', path: '/' },
    { name: '__Secure-3PSIDTS', value: '3psidts-v1', domain: '.google.com', path: '/' },
    { name: '__Secure-3PSIDCC', value: '3psidcc-v1', domain: '.google.com', path: '/' },
    { name: 'SAPISID', value: 'sapi-v1', domain: '.google.com', path: '/' },
    { name: '__Secure-1PAPISID', value: '1papi-v1', domain: '.google.com', path: '/' },
  ],
  fetchHandler = async () => ({ ok: true, status: 200, json: async () => ({ success: true, message: 'updated' }) }),
} = {}) {
  const storage = { ...initialConfig };
  let cookies = [...initialCookies];
  const alarms = new Map();
  const listeners = {
    onInstalled: [],
    onStartup: [],
    storageOnChanged: [],
    onAlarm: [],
    cookiesOnChanged: [],
    onMessage: [],
  };
  const fetchCalls = [];

  const chromeMock = {
    storage: {
      local: {
        get: async (keys) => {
          const list = Array.isArray(keys) ? keys : [keys];
          const out = {};
          for (const k of list) {
            if (Object.prototype.hasOwnProperty.call(storage, k)) out[k] = storage[k];
          }
          return out;
        },
        set: async (obj) => {
          Object.assign(storage, obj);
        },
      },
      onChanged: {
        addListener: (fn) => listeners.storageOnChanged.push(fn),
      },
    },
    cookies: {
      getAll: async () => cookies.map((c) => ({ ...c })),
      onChanged: {
        addListener: (fn) => listeners.cookiesOnChanged.push(fn),
      },
    },
    alarms: {
      clear: async (name) => { alarms.delete(name); },
      create: (name, info) => { alarms.set(name, info); },
      onAlarm: {
        addListener: (fn) => listeners.onAlarm.push(fn),
      },
    },
    runtime: {
      onInstalled: { addListener: (fn) => listeners.onInstalled.push(fn) },
      onStartup: { addListener: (fn) => listeners.onStartup.push(fn) },
      onMessage: { addListener: (fn) => listeners.onMessage.push(fn) },
    },
  };

  const mockFetch = async (url, init) => {
    const parsedBody = init?.body ? JSON.parse(init.body) : null;
    fetchCalls.push({ url, headers: init?.headers || {}, body: parsedBody });
    return fetchHandler(url, init, parsedBody);
  };

  const context = vm.createContext({
    chrome: chromeMock,
    fetch: mockFetch,
    crypto: globalThis.crypto,
    TextEncoder: globalThis.TextEncoder,
    URL,
    Set,
    Map,
    Array,
    Object,
    String,
    Number,
    Boolean,
    JSON,
    Math,
    Date,
    Error,
    Uint8Array,
    Promise,
  });

  vm.runInContext(bgSource, context, { filename: 'background.js' });

  return {
    context,
    storage,
    alarms,
    listeners,
    fetchCalls,
    setCookies: (next) => { cookies = [...next]; },
    syncOnce: (reason, opts) => context.syncOnce(reason, opts),
  };
}

test('sync-extension: WATCHED includes all 9 key cookies including OSID/1PSIDCC/3PSID*/1PAPISID', () => {
  const h = createHarness();
  const expected = [
    'OSID',
    '__Secure-1PSID',
    '__Secure-1PSIDTS',
    '__Secure-1PSIDCC',
    '__Secure-3PSID',
    '__Secure-3PSIDTS',
    '__Secure-3PSIDCC',
    'SAPISID',
    '__Secure-1PAPISID',
  ];
  for (const name of expected) {
    h.alarms.clear();
    h.listeners.cookiesOnChanged[0]({
      removed: false,
      cookie: { name, domain: '.google.com' },
    });
    assert.equal(h.alarms.has('sync-soon'), true, `Cookie ${name} should trigger sync-soon alarm`);
  }

  // Non-google domain and removed cookies must be ignored
  h.alarms.clear();
  h.listeners.cookiesOnChanged[0]({
    removed: false,
    cookie: { name: 'OSID', domain: 'evilgoogle.com' },
  });
  assert.equal(h.alarms.has('sync-soon'), false);

  h.listeners.cookiesOnChanged[0]({
    removed: true,
    cookie: { name: 'OSID', domain: 'gemini.google.com' },
  });
  assert.equal(h.alarms.has('sync-soon'), false);
});

test('sync-extension: 30m fingerprint deduplicates periodic syncs while manual and cookie-change always force push', async () => {
  const h = createHarness();
  const t0 = 1_800_000_000_000;

  // 1) First periodic sync pushes (2 accounts = 2 fetch calls)
  const r1 = await h.syncOnce('定时', { nowMs: t0 });
  assert.equal(Boolean(r1.skipped), false);
  assert.equal(h.fetchCalls.length, 2);
  assert.ok(h.storage.lastSyncMeta?.fingerprint);
  assert.equal(JSON.stringify(h.storage.lastSyncMeta).includes('osid-v1'), false);
  assert.equal(JSON.stringify(h.storage.lastSyncMeta).includes('psid-v1'), false);

  // 2) Periodic sync 10m later with same cookies skips upstream push
  const r2 = await h.syncOnce('定时', { nowMs: t0 + 10 * 60_000 });
  assert.equal(r2.skipped, true);
  assert.equal(r2.skipReason, 'unchanged_within_30m');
  assert.equal(h.fetchCalls.length, 2);

  // 3) Manual sync within 30m ALWAYS forces push
  const r3 = await h.syncOnce('手动', { nowMs: t0 + 12 * 60_000 });
  assert.equal(Boolean(r3.skipped), false);
  assert.equal(h.fetchCalls.length, 4);

  // 4) Cookie-change sync within 30m ALWAYS forces push
  const r4 = await h.syncOnce('cookie 变化', { nowMs: t0 + 15 * 60_000 });
  assert.equal(Boolean(r4.skipped), false);
  assert.equal(h.fetchCalls.length, 6);

  // 5) Periodic sync after >30m pushes again
  const r5 = await h.syncOnce('定时', { nowMs: t0 + 46 * 60_000 });
  assert.equal(Boolean(r5.skipped), false);
  assert.equal(h.fetchCalls.length, 8);

  // 6) Periodic sync within 30m when a cookie value changes pushes immediately
  h.setCookies([
    { name: 'OSID', value: 'osid-v2', domain: 'gemini.google.com', path: '/' },
    { name: '__Secure-1PSID', value: 'psid-v1', domain: '.google.com', path: '/' },
  ]);
  const r6 = await h.syncOnce('定时', { nowMs: t0 + 50 * 60_000 });
  assert.equal(Boolean(r6.skipped), false);
  assert.equal(h.fetchCalls.length, 10);
});

test('sync-extension: single-account failure and missingOSID pinpoint /u/N and provide quick refresh URL', async () => {
  // Case A: /u/1 fails while /u/0 succeeds
  const hFail = createHarness({
    fetchHandler: async (_url, _init, body) => {
      if (body.authuser === 1) {
        return { ok: false, status: 401, json: async () => ({ success: false, error: 'cookie expired for /u/1' }) };
      }
      return { ok: true, status: 200, json: async () => ({ success: true, message: 'updated' }) };
    },
  });
  const resFail = await hFail.syncOnce('手动', { nowMs: 1_800_000_000_000 });
  assert.equal(resFail.items[0].ok, true);
  assert.equal(resFail.items[1].ok, false);
  assert.equal(resFail.items[1].authuser, 1);
  assert.equal(resFail.items[1].needsRefresh, true);
  assert.equal(resFail.items[1].refreshUrl, 'https://gemini.google.com/u/1');
  assert.ok(resFail.items[1].refreshHint.includes('https://gemini.google.com/u/1'));
  assert.deepEqual([...resFail.refreshTargets.map((t) => Number(t.authuser))], [1]);
  assert.equal(hFail.storage.lastSyncMeta, undefined, 'Partial failure must not cache dedup fingerprint');

  // Case B: missing OSID warns with /u/0 and /u/1 and provides refreshUrl per account
  const hMissingOsid = createHarness({
    initialCookies: [
      { name: '__Secure-1PSID', value: 'psid-v1', domain: '.google.com', path: '/' },
      { name: 'SAPISID', value: 'sapi-v1', domain: '.google.com', path: '/' },
    ],
  });
  const resOsid = await hMissingOsid.syncOnce('手动', { nowMs: 1_800_000_000_000 });
  assert.equal(resOsid.missingOSID, true);
  assert.ok(resOsid.warning.includes('/u/0'));
  assert.ok(resOsid.warning.includes('/u/1'));
  assert.equal(resOsid.items[0].refreshUrl, 'https://gemini.google.com/u/0');
  assert.equal(resOsid.items[1].refreshUrl, 'https://gemini.google.com/u/1');
  assert.equal(hMissingOsid.storage.lastSyncMeta, undefined);
});

test('sync-extension: parses session_owner/lease_minutes and renders single-master browser lease status in popup', async () => {
  const h = createHarness({
    fetchHandler: async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        success: true,
        message: 'updated',
        session_owner: 'browser_lease',
        lease_minutes: 25,
      }),
    }),
  });
  const t0 = 1_800_000_000_000;
  const r1 = await h.syncOnce('定时', { nowMs: t0 });
  assert.equal(r1.sessionOwner, 'browser_lease');
  assert.equal(r1.leaseMinutes, 25);
  assert.equal(r1.items[0].sessionOwner, 'browser_lease');
  assert.equal(r1.items[0].leaseMinutes, 25);

  // Preserved across 30m fingerprint dedup skip
  const r2 = await h.syncOnce('定时', { nowMs: t0 + 10 * 60_000 });
  assert.equal(r2.skipped, true);
  assert.equal(r2.sessionOwner, 'browser_lease');
  assert.equal(r2.leaseMinutes, 25);

  // Verify popup.js render() displays single-master browser lease notice cleanly
  const popupSource = fs.readFileSync(path.join(__dirname, 'popup.js'), 'utf-8');
  function makeNode(tag) {
    return {
      tag,
      className: '',
      textContent: '',
      hidden: false,
      disabled: false,
      title: '',
      children: [],
      listeners: {},
      appendChild(child) {
        this.children.push(child);
        return child;
      },
      addEventListener(evt, fn) {
        this.listeners[evt] = fn;
      },
    };
  }
  const elements = {
    summary: makeNode('div'),
    items: makeNode('ul'),
    quickLinks: makeNode('div'),
    syncNow: makeNode('button'),
    openOptions: makeNode('button'),
  };
  const popupCtx = vm.createContext({
    chrome: {
      storage: { local: { get: async () => ({ lastResult: null }) } },
      runtime: { sendMessage: async () => r1, openOptionsPage: () => {} },
      tabs: { create: () => {} },
    },
    document: {
      getElementById: (id) => elements[id],
      createElement: (tag) => makeNode(tag),
    },
    window: { open: () => {} },
    Date,
    Number,
    Array,
    Object,
    String,
    Boolean,
    Math,
    Promise,
  });
  vm.runInContext(popupSource, popupCtx, { filename: 'popup.js' });
  popupCtx.render(r1);
  assert.ok(elements.summary.textContent.includes('浏览器主控保活，网关自动跳过重复轮转'));
  assert.ok(elements.summary.textContent.includes('25 分钟'));
  const renderedItemTexts = elements.items.children.flatMap((li) => li.children.map((c) => c.textContent));
  assert.ok(renderedItemTexts.some((t) => t.includes('已同步（浏览器主控保活，网关自动跳过重复轮转')));

  // Backward compatibility: older server without session_owner renders without lease badge
  popupCtx.render({
    at: t0,
    reason: '手动',
    items: [{ label: 'Acc0', authuser: 0, ok: true, message: 'updated' }],
  });
  assert.equal(elements.summary.textContent.includes('浏览器主控保活'), false);
});
