#!/usr/bin/env node
/**
 * Antigravity Sidecar entrypoint for web-quota-monitor.
 * Uses native `sidecar_sdk` inside Antigravity Lab, and cleanly supports standalone mode for tests.
 */
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createQuotaService } from './quota_service.mjs';
import { renderMonitorHtml } from './ui.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function resolveDataDir(env = process.env, platform = process.platform, homeDir = os.homedir()) {
  if (env.ANTIGRAVITY_SIDECAR_DATA_DIR) {
    return env.ANTIGRAVITY_SIDECAR_DATA_DIR;
  }
  const sub = ['AGY Lab', 'gemini', 'agy-lab', 'sidecar_data', 'web-quota-monitor', 'monitor', 'data'];
  if (platform === 'win32' && env.APPDATA) {
    return path.join(env.APPDATA, ...sub);
  }
  if (platform === 'darwin' && homeDir) {
    return path.join(homeDir, 'Library', 'Application Support', ...sub);
  }
  if (platform !== 'win32' && (env.XDG_CONFIG_HOME || homeDir)) {
    const cfgHome = env.XDG_CONFIG_HOME || path.join(homeDir, '.config');
    return path.join(cfgHome, ...sub);
  }
  return path.join(__dirname, '.data');
}

function registerHandlers(app, service, html, ResponseCtor) {
  const htmlResp = () => (ResponseCtor
    ? new ResponseCtor(html, { contentType: 'text/html; charset=utf-8' })
    : html);

  app.page('/', htmlResp);
  app.page('/full', htmlResp);
  app.page('/ui.html', htmlResp);
  app.api('/api/health', () => ({ ok: true, service: 'web-quota-monitor' }), 'GET');
  app.api('/api/overview', (data) => service.getOverview({ visible: data?.visible !== false && data?.background !== true }), 'GET');
  app.api('/api/overview', (data) => service.getOverview({ visible: data?.visible !== false && data?.background !== true }), 'POST');
  app.api('/api/web-quota/refresh', (data) => service.refreshWebQuota({ visible: data?.visible !== false && data?.background !== true }), 'POST');
  app.api('/api/web-quota/reset-auth', () => service.resetWebQuotaAuth(), 'POST');
  app.api('/api/account/toggle', (data) => service.toggleAccount(data?.id, Boolean(data?.enabled)), 'POST');
  app.api('/api/account/check', (data) => service.checkAccount(data?.id), 'POST');
  app.api('/api/config/patch', (data) => service.patchGatewayConfig(data || {}), 'POST');
  app.api('/api/proxies/reset', () => service.resetProxies(), 'POST');
  app.api('/api/video-quota/refresh', () => service.refreshVideoQuota(), 'POST');
  app.api('/api/prefs', (data) => ({ ok: true, prefs: service.savePrefs(data || {}) }), 'POST');
}

export async function startStandaloneServer({ port = 0, service } = {}) {
  const svc = service || createQuotaService({ dataDir: resolveDataDir() });
  const html = renderMonitorHtml();
  const routes = new Map();
  const pages = new Map();
  const fakeApp = {
    page(p, fn) { pages.set(p, fn); },
    api(p, fn, m = 'POST') {
      if (!routes.has(p)) routes.set(p, new Map());
      routes.get(p).set(m.toUpperCase(), fn);
    },
  };
  registerHandlers(fakeApp, svc, html, null);

  const server = http.createServer((req, res) => {
    const url = new URL(req.url || '/', 'http://127.0.0.1');
    if (req.method === 'GET' && url.pathname === '/preload.js') {
      res.writeHead(200, { 'Content-Type': 'application/javascript; charset=utf-8' });
      res.end('// standalone preload stub\n');
      return;
    }
    if (req.method === 'GET' && pages.has(url.pathname)) {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      res.end(pages.get(url.pathname)());
      return;
    }
    const methodMap = routes.get(url.pathname);
    if (methodMap && methodMap.has(req.method)) {
      const chunks = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', async () => {
        try {
          const raw = Buffer.concat(chunks).toString('utf-8');
          const parsedBody = raw ? JSON.parse(raw) : {};
          const data = req.method === 'GET' && url.searchParams.has('visible')
            ? { ...parsedBody, visible: url.searchParams.get('visible') !== 'false' }
            : parsedBody;
          const out = await methodMap.get(req.method)(data);
          res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
          res.end(JSON.stringify(out));
        } catch (err) {
          res.writeHead(500, { 'Content-Type': 'application/json; charset=utf-8' });
          res.end(JSON.stringify({ ok: false, error: err?.message || String(err) }));
        }
      });
      return;
    }
    res.writeHead(404, { 'Content-Type': 'application/json; charset=utf-8' });
    res.end(JSON.stringify({ ok: false, error: 'Not Found' }));
  });

  await new Promise((resolve) => server.listen(port, '127.0.0.1', resolve));
  return { server, port: server.address().port, service: svc };
}

async function main() {
  const service = createQuotaService({ dataDir: resolveDataDir() });
  const html = renderMonitorHtml();

  if (process.env.ANTIGRAVITY_SIDECAR_WEB_PORT && process.env.ANTIGRAVITY_LS_ADDRESS) {
    const { SidecarApp, Response } = await import('sidecar_sdk');
    const app = new SidecarApp();
    registerHandlers(app, service, html, Response);
    await app.run();
    const stop = async () => {
      try { await app.close(); } catch {}
      process.exit(0);
    };
    process.once('SIGINT', stop);
    process.once('SIGTERM', stop);
    return;
  }

  const envPort = Number(process.env.PORT || 0);
  const { server, port } = await startStandaloneServer({ port: Number.isFinite(envPort) ? envPort : 0, service });
  console.log(`[web-quota-monitor] standalone listening on http://127.0.0.1:${port}/`);
  const stop = () => { server.close(() => process.exit(0)); };
  process.once('SIGINT', stop);
  process.once('SIGTERM', stop);
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  main().catch((err) => {
    console.error('[web-quota-monitor] fatal:', err);
    process.exit(1);
  });
}
