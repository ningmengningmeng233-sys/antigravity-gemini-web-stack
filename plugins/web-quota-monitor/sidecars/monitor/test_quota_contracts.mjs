import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

import * as quotaService from './quota_service.mjs';
import * as quotaPaths from './quota_paths.mjs';
import * as quotaRateLimit from './quota_rate_limit.mjs';
import * as quotaFetcher from './quota_fetcher.mjs';
import * as uiMod from './ui.mjs';
import * as uiStyles from './ui_styles.mjs';
import * as uiClient from './ui_client.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

const PROD_SOURCE_FILES = [
  'server.mjs',
  'quota_service.mjs',
  'quota_paths.mjs',
  'quota_rate_limit.mjs',
  'quota_fetcher.mjs',
  'quota_snapshot.mjs',
  'ui.mjs',
  'ui_styles.mjs',
  'ui_client.mjs',
];

test('v3.1 zero hardcoding: production monitor modules contain no personal paths or repo literals', () => {
  const curUser = String(process.env.USERNAME || process.env.USER || '').trim();
  const forbidden = [
    /[A-Za-z]:[\\/]+AI[\\/]+tools[\\/]+/i,
    /[A-Za-z]:[\\/]+Users[\\/]+(?!<|YourName|UserName|user\b)[A-Za-z0-9._-]+/i,
    /\/Users\/(?!<|YourName|UserName|user\b)[A-Za-z0-9._-]+\//i,
  ];
  if (curUser.length >= 3) {
    forbidden.push(new RegExp(curUser.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i'));
  }
  for (const name of PROD_SOURCE_FILES) {
    const content = fs.readFileSync(path.join(__dirname, name), 'utf-8');
    for (const pat of forbidden) {
      assert.equal(pat.test(content), false, `${name} must not contain hardcoded path matching ${pat}`);
    }
  }
});

test('v3.1 resolveStackPaths works portably without WEBQUOTA_ROOT and honors env/stack-config.json', () => {
  const withoutEnv = quotaService.resolveStackPaths({});
  assert.equal(typeof withoutEnv.root, 'string');
  assert.ok(withoutEnv.root.length > 0);
  assert.equal(withoutEnv.gatewayHost, '127.0.0.1');
  assert.equal(withoutEnv.gatewayPort, 8083);
  assert.equal(withoutEnv.relayHost, '127.0.0.1');
  assert.equal(withoutEnv.relayPort, 8084);

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'wq-paths-'));
  try {
    fs.mkdirSync(path.join(tmp, 'custom-data'), { recursive: true });
    fs.writeFileSync(
      path.join(tmp, 'stack-config.json'),
      JSON.stringify({
        gateway: { host: '127.0.0.1', port: 18083, db_path: 'custom-data/test.db' },
        relay: { host: '127.0.0.1', port: 18084 },
      }),
      'utf-8',
    );
    const withEnv = quotaService.resolveStackPaths({ WEBQUOTA_ROOT: tmp });
    assert.equal(withEnv.root, path.resolve(tmp));
    assert.equal(withEnv.gatewayPort, 18083);
    assert.equal(withEnv.relayPort, 18084);
    assert.equal(withEnv.dbPath, path.resolve(tmp, 'custom-data', 'test.db'));
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('v3.1 module split contract: quota_service.mjs preserves all public exports and submodule boundaries', () => {
  const expectedExports = [
    'BROKEN_QUERY_COOLDOWN_MS',
    'DEFAULT_PREFS',
    'adaptPoolsToAccountPayload',
    'brokenQueryCacheKey',
    'createQuotaService',
    'detectAccountTier',
    'isGraphqlSchemaOrQueryError',
    'loopbackJson',
    'parseGraphqlUsage',
    'parseUsageFromPage',
    'queryLocalDbMetrics',
    'readAdminToken',
    'resolveStackPaths',
    'sanitizeAccount',
  ];
  for (const sym of expectedExports) {
    assert.notEqual(quotaService[sym], undefined, `Missing export ${sym} from quota_service.mjs`);
  }

  assert.equal(typeof quotaPaths.resolveStackPaths, 'function');
  assert.equal(typeof quotaPaths.readAdminToken, 'function');
  assert.equal(typeof quotaPaths.queryLocalDbMetrics, 'function');
  assert.equal(typeof quotaRateLimit.readRateLedger, 'function');
  assert.equal(typeof quotaRateLimit.evaluateRateGate, 'function');
  assert.equal(typeof quotaRateLimit.buildRateMeta, 'function');
  assert.equal(typeof quotaFetcher.createQuotaFetcher, 'function');
  assert.equal(typeof quotaFetcher.parseGraphqlUsage, 'function');
  assert.equal(typeof quotaFetcher.parseUsageFromPage, 'function');
});

test('v3.1 UI split contract: ui.mjs / ui_styles.mjs / ui_client.mjs render valid HTML/CSS/JS', () => {
  assert.equal(typeof uiStyles.renderMonitorStyles, 'function');
  assert.equal(typeof uiStyles.MONITOR_STYLES, 'string');
  assert.equal(typeof uiClient.renderMonitorClientScript, 'function');
  assert.equal(typeof uiClient.MONITOR_CLIENT_SCRIPT, 'string');
  assert.equal(typeof uiMod.renderMonitorHtml, 'function');

  // Verify embedded client JS compiles cleanly as a script
  new vm.Script(uiClient.renderMonitorClientScript(), { filename: 'ui_client_inline.js' });

  const html = uiMod.renderMonitorHtml();
  assert.ok(html.includes(uiStyles.renderMonitorStyles()));
  assert.ok(html.includes(uiClient.renderMonitorClientScript()));
});
