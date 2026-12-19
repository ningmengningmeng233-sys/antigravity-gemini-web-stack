const api = globalThis.browser ?? globalThis.chrome;

const $ = (id) => document.getElementById(id);

function geminiAccountUrl(authuser) {
  const idx = Math.max(0, Number(authuser) || 0);
  return `https://gemini.google.com/u/${idx}`;
}

function openRefreshTab(url) {
  if (api?.tabs?.create) {
    api.tabs.create({ url });
    return;
  }
  window.open(url, "_blank", "noopener,noreferrer");
}

function createRefreshButton(target) {
  const authuser = Math.max(0, Number(target?.authuser) || 0);
  const url = target?.url || target?.refreshUrl || geminiAccountUrl(authuser);
  const labelPrefix = target?.label ? `${target.label} ` : "";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "refresh-link";
  btn.textContent = `打开 ${labelPrefix}/u/${authuser} 刷新`;
  btn.title = url;
  btn.addEventListener("click", () => openRefreshTab(url));
  return btn;
}

function formatLeaseHint(sessionOwner, leaseMinutes) {
  if (sessionOwner !== "browser_lease") return "";
  const mins = Number.isFinite(Number(leaseMinutes)) && Number(leaseMinutes) > 0
    ? Math.floor(Number(leaseMinutes))
    : 0;
  return mins > 0
    ? `已同步（浏览器主控保活，网关自动跳过重复轮转；租约 ${mins} 分钟）`
    : "已同步（浏览器主控保活，网关自动跳过重复轮转）";
}

function render(r) {
  const items = $("items");
  const quickLinks = $("quickLinks");
  items.textContent = "";
  quickLinks.textContent = "";
  quickLinks.hidden = true;

  if (!r) {
    $("summary").textContent = "还没同步过";
    return;
  }

  const when = new Date(r.at).toLocaleString();
  const summaryLease = !r.error && !r.missingOSID ? formatLeaseHint(r.sessionOwner, r.leaseMinutes) : "";
  if (r.error) {
    $("summary").textContent = `${when} 同步失败：${r.error}`;
  } else if (r.skipped) {
    const base = `${when}（${r.reason}：${r.message || "30 分钟内指纹未变，已跳过"}）`;
    $("summary").textContent = summaryLease ? `${base} · ${summaryLease}` : base;
  } else {
    const base = `${when}（${r.reason}）`;
    $("summary").textContent = summaryLease ? `${base} · ${summaryLease}` : base;
  }

  for (const i of r.items || []) {
    const li = document.createElement("li");
    li.className = i.ok && !i.missingOSID ? "ok" : "fail";

    const line = document.createElement("div");
    line.className = "item-line";
    line.textContent = `${i.label || "未命名"} /u/${i.authuser}：${i.message}`;
    li.appendChild(line);

    if (i.ok && !i.missingOSID && i.sessionOwner === "browser_lease") {
      const leaseDiv = document.createElement("div");
      leaseDiv.className = "item-lease";
      leaseDiv.textContent = formatLeaseHint(i.sessionOwner, i.leaseMinutes);
      li.appendChild(leaseDiv);
    }

    if (!i.ok || i.missingOSID || i.needsRefresh) {
      const hint = document.createElement("div");
      hint.className = "item-hint";
      const hintText = document.createElement("span");
      hintText.textContent = i.refreshHint || `请打开 ${geminiAccountUrl(i.authuser)} 刷新登录`;
      hint.appendChild(hintText);
      hint.appendChild(createRefreshButton(i));
      li.appendChild(hint);
    }

    items.appendChild(li);
  }

  if (r.warning) {
    const li = document.createElement("li");
    li.className = "fail";
    li.textContent = r.warning;
    items.appendChild(li);
  }

  const targets = Array.isArray(r.refreshTargets) ? r.refreshTargets : [];
  if ((r.error || r.warning) && targets.length > 0 && !(r.items && r.items.length > 0 && !r.error)) {
    quickLinks.hidden = false;
    const tip = document.createElement("div");
    tip.className = "hint";
    tip.textContent = "快捷打开对应 Gemini 账号页刷新登录：";
    quickLinks.appendChild(tip);
    const wrap = document.createElement("div");
    wrap.className = "quick-actions";
    for (const t of targets) {
      wrap.appendChild(createRefreshButton(t));
    }
    quickLinks.appendChild(wrap);
  }
}

$("syncNow").addEventListener("click", async () => {
  $("syncNow").disabled = true;
  $("summary").textContent = "同步中…";
  try {
    render(await api.runtime.sendMessage({ type: "sync-now" }));
  } finally {
    $("syncNow").disabled = false;
  }
});
$("openOptions").addEventListener("click", () => api.runtime.openOptionsPage());

api.storage.local.get("lastResult").then((c) => render(c.lastResult));
