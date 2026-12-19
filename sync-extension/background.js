// 把浏览器当前的 gemini.google.com cookie 推给 gemini-web2api-go 的 /admin/api/cookies/sync。
//
// 浏览器开着时它自己在轮转 __Secure-1PSIDTS（Chrome 的 DBSC 也是浏览器内部做的），
// 所以「定时读浏览器当前的 cookie 推上去」对 Firefox 和 Chrome 导出的号都有效。
// 只发往用户在设置页填的服务器地址，不连任何别的地址，绝不做激进后台静默刷号。

const api = globalThis.browser ?? globalThis.chrome;

const GEMINI_URL = "https://gemini.google.com/";
const SYNC_PATH = "/admin/api/cookies/sync";
const ALARM_PERIODIC = "periodic-sync";
const ALARM_SOON = "sync-soon";
const FINGERPRINT_DEDUP_MS = 30 * 60 * 1000;

// 关键登录态 Cookie 任一变化时触发 30 秒防抖强制同步。
const WATCHED = new Set([
  "OSID",
  "__Secure-1PSID",
  "__Secure-1PSIDTS",
  "__Secure-1PSIDCC",
  "__Secure-3PSID",
  "__Secure-3PSIDTS",
  "__Secure-3PSIDCC",
  "SAPISID",
  "__Secure-1PAPISID",
]);

const DEFAULTS = {
  server: "",
  token: "",
  intervalMin: 10,
  accounts: [{ label: "", authuser: 0 }],
};

function geminiAccountUrl(authuser) {
  const idx = Math.max(0, Number(authuser) || 0);
  return `https://gemini.google.com/u/${idx}`;
}

async function loadConfig() {
  const c = await api.storage.local.get(Object.keys(DEFAULTS));
  const accounts = Array.isArray(c.accounts) && c.accounts.length ? c.accounts : DEFAULTS.accounts;
  return { ...DEFAULTS, ...c, accounts };
}

function syncURL(server) {
  return server.replace(/\/+$/, "") + SYNC_PATH;
}

// 读 gemini.google.com 这个地址会带上的全部 cookie（含 .google.com 域的和 OSID 这种主机专属的）。
// 以 JSON 数组发，服务端按 domain 再过滤一遍，同名时取更具体的域。
async function readGeminiCookies() {
  const list = await api.cookies.getAll({ url: GEMINI_URL });
  return list.map((c) => ({ name: c.name, value: c.value, domain: c.domain, path: c.path }));
}

function fallbackHash(text) {
  let h1 = 0x811c9dc5;
  let h2 = 0x9e3779b9;
  for (let i = 0; i < text.length; i++) {
    const ch = text.charCodeAt(i);
    h1 ^= ch;
    h1 = Math.imul(h1, 0x01000193) >>> 0;
    h2 ^= ch + ((i + 1) & 0xff);
    h2 = Math.imul(h2, 0x85ebca6b) >>> 0;
  }
  return `${h1.toString(16).padStart(8, "0")}${h2.toString(16).padStart(8, "0")}`;
}

async function computeSyncFingerprint(cfg, cookies) {
  const normalizedServer = syncURL(String(cfg.server || ""));
  const normalizedAccounts = (cfg.accounts || []).map((a) => ({
    label: String(a.label || ""),
    authuser: Math.max(0, Number(a.authuser) || 0),
  }));
  const sortedCookies = [...(cookies || [])]
    .map((c) => `${c.domain || ""}|${c.path || ""}|${c.name || ""}=${c.value || ""}`)
    .sort();
  const payload = JSON.stringify({
    server: normalizedServer,
    accounts: normalizedAccounts,
    cookies: sortedCookies,
  });
  if (globalThis.crypto?.subtle && typeof TextEncoder !== "undefined") {
    const bytes = new TextEncoder().encode(payload);
    const digest = await globalThis.crypto.subtle.digest("SHA-256", bytes);
    return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
  }
  return fallbackHash(payload);
}

function buildRefreshTargets(accounts) {
  const seen = new Set();
  const targets = [];
  for (const acc of accounts || []) {
    const authuser = Math.max(0, Number(acc?.authuser) || 0);
    if (seen.has(authuser)) continue;
    seen.add(authuser);
    targets.push({
      label: String(acc?.label || ""),
      authuser,
      url: geminiAccountUrl(authuser),
    });
  }
  return targets;
}

async function syncOnce(reason = "手动", opts = {}) {
  const cfg = await loadConfig();
  const startedAt = Number.isFinite(opts.nowMs) ? opts.nowMs : Date.now();
  const forcePush = opts.force === true || reason === "手动" || reason === "cookie 变化";
  const result = { at: startedAt, reason, items: [] };

  try {
    if (!cfg.server) throw new Error("还没填服务器地址");
    const cookies = await readGeminiCookies();
    const names = new Set(cookies.map((c) => c.name));
    if (!names.has("__Secure-1PSID")) {
      result.refreshTargets = buildRefreshTargets(cfg.accounts);
      throw new Error("浏览器里没有 Google 登录 cookie，请先打开对应 /u/N 页面登录 gemini.google.com");
    }

    const missingOSID = !names.has("OSID");
    const fingerprint = await computeSyncFingerprint(cfg, cookies);
    const stored = await api.storage.local.get(["lastSyncMeta", "lastResult"]);
    const prevMeta = stored?.lastSyncMeta;

    if (
      !forcePush
      && prevMeta
      && prevMeta.fingerprint === fingerprint
      && Number.isFinite(prevMeta.at)
      && startedAt >= prevMeta.at
      && (startedAt - prevMeta.at) < FINGERPRINT_DEDUP_MS
    ) {
      const skippedResult = {
        at: startedAt,
        reason,
        skipped: true,
        skipReason: "unchanged_within_30m",
        message: "Cookie 指纹未变化（30 分钟内已同步），已跳过重复推送",
        items: Array.isArray(stored?.lastResult?.items) ? stored.lastResult.items : [],
      };
      if (stored?.lastResult?.warning) skippedResult.warning = stored.lastResult.warning;
      if (stored?.lastResult?.refreshTargets) skippedResult.refreshTargets = stored.lastResult.refreshTargets;
      if (stored?.lastResult?.sessionOwner) skippedResult.sessionOwner = stored.lastResult.sessionOwner;
      if (Number.isFinite(stored?.lastResult?.leaseMinutes) && stored.lastResult.leaseMinutes > 0) {
        skippedResult.leaseMinutes = stored.lastResult.leaseMinutes;
      }
      await api.storage.local.set({ lastResult: skippedResult });
      return skippedResult;
    }

    const failedOrMissingAccounts = [];
    for (const acc of cfg.accounts) {
      const authuser = Math.max(0, Number(acc.authuser) || 0);
      const refreshUrl = geminiAccountUrl(authuser);
      const item = { label: acc.label, authuser };
      try {
        const resp = await fetch(syncURL(cfg.server), {
          method: "POST",
          headers: cfg.token
            ? { "Content-Type": "application/json", Authorization: "Bearer " + cfg.token }
            : { "Content-Type": "application/json" },
          body: JSON.stringify({ label: acc.label, authuser, cookie: cookies }),
          credentials: "omit",
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.success === false) {
          throw new Error(data.error || "HTTP " + resp.status);
        }
        item.ok = true;
        item.message = data.message || data.action || "已同步";
        const sessionOwner = typeof data.session_owner === "string" ? data.session_owner.trim() : "";
        const leaseMinutes =
          Number.isFinite(Number(data.lease_minutes)) && Number(data.lease_minutes) > 0
            ? Math.floor(Number(data.lease_minutes))
            : 0;
        if (sessionOwner) {
          item.sessionOwner = sessionOwner;
        }
        if (leaseMinutes > 0) {
          item.leaseMinutes = leaseMinutes;
        }
        if (missingOSID) {
          item.missingOSID = true;
          item.needsRefresh = true;
          item.refreshUrl = refreshUrl;
          item.refreshHint = `缺 OSID：请打开 ${refreshUrl} 刷新 Gemini 登录`;
          failedOrMissingAccounts.push(acc);
        }
      } catch (e) {
        item.ok = false;
        item.message = String(e.message || e);
        item.needsRefresh = true;
        item.refreshUrl = refreshUrl;
        item.refreshHint = `请打开 ${refreshUrl} 刷新登录态后重试`;
        failedOrMissingAccounts.push(acc);
      }
      result.items.push(item);
    }

    const allOk = result.items.length > 0 && result.items.every((i) => i.ok);
    const leaseItems = result.items.filter((i) => i.ok && i.sessionOwner === "browser_lease");
    if (leaseItems.length > 0) {
      result.sessionOwner = "browser_lease";
      const minLease = leaseItems
        .map((i) => Number(i.leaseMinutes) || 0)
        .filter((v) => v > 0)
        .reduce((acc, v) => (acc === 0 ? v : Math.min(acc, v)), 0);
      if (minLease > 0) {
        result.leaseMinutes = minLease;
      }
    }
    if (missingOSID) {
      const targets = buildRefreshTargets(cfg.accounts);
      result.missingOSID = true;
      result.refreshTargets = targets;
      const pathsText = targets.map((t) => `/u/${t.authuser}`).join("、");
      result.warning = `缺 OSID（${pathsText}）：请打开对应 gemini.google.com/u/N 刷新登录`;
    } else if (failedOrMissingAccounts.length > 0) {
      result.refreshTargets = buildRefreshTargets(failedOrMissingAccounts);
    }

    const nextStorage = { lastResult: result };
    if (allOk && !missingOSID) {
      nextStorage.lastSyncMeta = { fingerprint, at: startedAt };
    }
    await api.storage.local.set(nextStorage);
    return result;
  } catch (e) {
    result.error = String(e.message || e);
    await api.storage.local.set({ lastResult: result });
    return result;
  }
}

async function schedule() {
  const cfg = await loadConfig();
  const period = Math.max(1, Number(cfg.intervalMin) || DEFAULTS.intervalMin);
  await api.alarms.clear(ALARM_PERIODIC);
  api.alarms.create(ALARM_PERIODIC, { delayInMinutes: 0.5, periodInMinutes: period });
}

if (api?.runtime?.onInstalled) api.runtime.onInstalled.addListener(schedule);
if (api?.runtime?.onStartup) api.runtime.onStartup.addListener(schedule);

if (api?.storage?.onChanged) {
  api.storage.onChanged.addListener((changes, area) => {
    if (area === "local" && (changes.intervalMin || changes.server)) schedule();
  });
}

if (api?.alarms?.onAlarm) {
  api.alarms.onAlarm.addListener((alarm) => {
    if (alarm.name === ALARM_PERIODIC || alarm.name === ALARM_SOON) {
      syncOnce(alarm.name === ALARM_SOON ? "cookie 变化" : "定时");
    }
  });
}

// cookie 一轮转可能连着变好几项，用一个 30 秒后的闹钟合并成一次推送。
if (api?.cookies?.onChanged) {
  api.cookies.onChanged.addListener(({ cookie, removed }) => {
    if (removed || !WATCHED.has(cookie.name)) return;
    const host = String(cookie.domain || "").replace(/^\./, "").toLowerCase();
    if (host !== "google.com" && !host.endsWith(".google.com")) return;
    api.alarms.create(ALARM_SOON, { delayInMinutes: 0.5 });
  });
}

if (api?.runtime?.onMessage) {
  api.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg && msg.type === "sync-now") {
      syncOnce("手动", { force: true }).then(sendResponse);
      return true;
    }
    return false;
  });
}
