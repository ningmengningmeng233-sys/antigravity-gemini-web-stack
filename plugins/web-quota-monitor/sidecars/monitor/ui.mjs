/**
 * High-craft UI HTML shell for the Gemini Web Quota Monitor sidecar pane.
 * Assembles modular styles (ui_styles.mjs) and client logic (ui_client.mjs).
 */
import { renderMonitorClientScript } from './ui_client.mjs';
import { renderMonitorStyles } from './ui_styles.mjs';

export function renderMonitorHtml() {
  return `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="description" content="查看 Gemini 网页版账号池 5 小时与 7 天周剩余额度、回充倒计时与本地网关运行状态。" />
  <title>网页额度监控</title>
  <script src="/preload.js" defer></script>
  <style>${renderMonitorStyles()}
  </style>
</head>
<body>
  <main class="app">
    <header class="topbar">
      <div class="topbar-left">
        <div class="title-row">
          <h1 class="page-title">网页额度监控</h1>
          <span class="tag" id="protoTag">读取中</span>
        </div>
        <div class="meta-strip" id="metaStrip">
          <span class="meta-item" id="svcGw">网关检测中</span>
          <span class="meta-item" id="svcRelay">中转检测中</span>
          <span class="meta-item num" id="svcPool">在线池 --</span>
          <span class="meta-item num" id="svcProxyPool" hidden>出口池 --</span>
          <span class="meta-item num" id="updatedAt">更新 --:--:--</span>
        </div>
      </div>
      <div class="topbar-actions">
        <button class="btn sm outline has-leading-icon" id="btnSettings" type="button" aria-expanded="false" aria-controls="calibrationDrawer">
          <svg class="icon icon-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <line x1="4" y1="21" x2="4" y2="14"></line><line x1="4" y1="10" x2="4" y2="3"></line>
            <line x1="12" y1="21" x2="12" y2="12"></line><line x1="12" y1="8" x2="12" y2="3"></line>
            <line x1="20" y1="21" x2="20" y2="16"></line><line x1="20" y1="12" x2="20" y2="3"></line>
            <line x1="2" y1="14" x2="6" y2="14"></line><line x1="10" y1="8" x2="14" y2="8"></line><line x1="18" y1="16" x2="22" y2="16"></line>
          </svg>
          <span>校准基准</span>
        </button>
        <button class="btn sm primary has-leading-icon" id="btnRefresh" type="button">
          <svg class="icon icon-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M21 12a9 9 0 1 1-2.64-6.36"></path><polyline points="21 3 21 9 15 9"></polyline>
          </svg>
          <span>刷新</span>
        </button>
      </div>
    </header>

    <div id="alertSlot" aria-live="polite"></div>

    <!-- Calibration Drawer -->
    <section class="surface drawer" id="calibrationDrawer" aria-label="额度估算基准校准">
      <div class="section-head">
        <div class="section-title-group">
          <h2 class="section-title">单号 Ultra 额度基准校准</h2>
          <span class="section-sub">Pro 号自动按 25% 折算</span>
        </div>
        <button class="btn sm ghost" id="btnResetPrefs" type="button">恢复实测默认</button>
      </div>
      <div class="drawer-grid">
        <div class="field">
          <label for="in5hTok">5 小时参考 Token 上限（百万 M）</label>
          <input class="field-input num" id="in5hTok" type="number" min="5" max="1000" step="5" />
        </div>
        <div class="field">
          <label for="in5hReq">5 小时参考请求上限（次）</label>
          <input class="field-input num" id="in5hReq" type="number" min="20" max="5000" step="20" />
        </div>
        <div class="field">
          <label for="in7dTok">周额度参考 Token 上限（百万 M）</label>
          <input class="field-input num" id="in7dTok" type="number" min="20" max="10000" step="25" />
        </div>
        <div class="field">
          <label for="in7dReq">周额度参考请求上限（次）</label>
          <input class="field-input num" id="in7dReq" type="number" min="100" max="50000" step="100" />
        </div>
        <div class="field">
          <label for="inSec">自动刷新间隔（秒）</label>
          <input class="field-input num" id="inSec" type="number" min="5" max="120" step="5" />
        </div>
        <div class="field">
          <label for="inQuotaSource">额度数据源（默认安全本机估算）</label>
          <select class="field-input" id="inQuotaSource">
            <option value="local">local（本机估算，零上游查询）</option>
            <option value="web_preferred">web_preferred（网页实测，15 分钟限频）</option>
          </select>
        </div>
      </div>
      <div class="drawer-foot">
        <span class="section-sub">仅影响侧栏显示与本地估算，绝不改动网关路由与账号启停。</span>
        <div class="topbar-actions">
          <button class="btn sm ghost" id="btnClosePrefs" type="button">取消</button>
          <button class="btn sm primary" id="btnSavePrefs" type="button">保存基准</button>
        </div>
      </div>
    </section>

    <!-- Hero Dual Quota Windows: 5-Hour & Weekly -->
    <section aria-label="整池剩余额度总览">
      <div class="hero-toolbar" id="heroToolbar">
        <div class="hero-toolbar-left">
          <span class="tag accent" id="viewModeTag">全池已知分布</span>
          <span class="tag" id="sourceModeTag">本机估算</span>
          <span class="meta-item num" id="rateLimitMeta">本小时 0/4 批，仅本机估算</span>
          <span class="tag warn" id="clockSkewTag" hidden>时钟偏差</span>
        </div>
        <div class="hero-toolbar-right">
          <button class="btn sm ghost" id="btnClearSelection" type="button" hidden>返回全池</button>
          <button class="btn sm outline" id="btnResetWebAuth" type="button" hidden>重试授权</button>
          <button class="btn sm outline" id="btnRefreshWebQuota" type="button" hidden>刷新网页额度</button>
        </div>
      </div>
    </section>

    <section class="hero-grid" aria-label="5小时与周额度双卡">
      <article class="surface quota-hero">
        <div class="quota-head">
          <h2 class="quota-title" id="title5h">5 小时滚动额度</h2>
          <span class="tag" id="tag5h">计算中</span>
        </div>
        <div class="quota-figure-row">
          <div class="quota-figure-main">
            <div class="quota-big num">
              <span id="val5hPct">--</span><span class="quota-pct-sign">%</span>
            </div>
            <span class="tag delta-chip num" id="delta5hTag" hidden></span>
          </div>
          <span class="quota-caption" id="cap5hHint">预计剩余可用比例</span>
        </div>
        <div class="meter-track" role="progressbar" aria-label="5 小时剩余额度" aria-valuemin="0" aria-valuemax="100" id="bar5hTrack">
          <div class="meter-fill" id="bar5hFill" style="--p:0"></div>
        </div>
        <div class="tier-pills" id="tierPills5h" hidden></div>
        <div class="quota-stats">
          <div class="stat-col">
            <span class="stat-label" id="lbl5hStat1">已用 / 基准</span>
            <span class="stat-val num" id="stat5hTok">--</span>
          </div>
          <div class="stat-col">
            <span class="stat-label" id="lbl5hStat2">5h 成功请求</span>
            <span class="stat-val num" id="stat5hReq">--</span>
          </div>
          <div class="stat-col">
            <span class="stat-label" id="lbl5hStat3">最早回充</span>
            <span class="stat-val num" id="stat5hReset">--</span>
          </div>
        </div>
      </article>

      <article class="surface quota-hero">
        <div class="quota-head">
          <h2 class="quota-title" id="title7d">周额度（7 天滚动）</h2>
          <span class="tag" id="tag7d">计算中</span>
        </div>
        <div class="quota-figure-row">
          <div class="quota-figure-main">
            <div class="quota-big num">
              <span id="val7dPct">--</span><span class="quota-pct-sign">%</span>
            </div>
            <span class="tag delta-chip num" id="delta7dTag" hidden></span>
          </div>
          <span class="quota-caption" id="cap7dHint">预计本周剩余比例</span>
        </div>
        <div class="meter-track" role="progressbar" aria-label="周额度剩余比例" aria-valuemin="0" aria-valuemax="100" id="bar7dTrack">
          <div class="meter-fill accent" id="bar7dFill" style="--p:0"></div>
        </div>
        <div class="tier-pills" id="tierPills7d" hidden></div>
        <div class="quota-stats">
          <div class="stat-col">
            <span class="stat-label" id="lbl7dStat1">7 天已用 / 基准</span>
            <span class="stat-val num" id="stat7dTok">--</span>
          </div>
          <div class="stat-col">
            <span class="stat-label" id="lbl7dStat2">24h 成功率</span>
            <span class="stat-val num" id="stat24hRate">--</span>
          </div>
          <div class="stat-col">
            <span class="stat-label" id="lbl7dStat3">最早周释放</span>
            <span class="stat-val num" id="stat7dReset">--</span>
          </div>
        </div>
      </article>
    </section>

    <p class="basis-note" id="basisNote">
      口径说明：默认采用本机估算（零上游额度查询）；切换到网页实测模式后由服务端单飞限频访问 8083 只读额度接口，异构套餐分列统计、绝不平均或把 5h 与周额度相加。
    </p>

    <!-- Account Pool Per-Account Dual Remaining -->
    <section aria-label="账号池分号余量">
      <div class="section-head section-head-spaced">
        <div class="section-title-group">
          <h2 class="section-title">账号池余量明细</h2>
          <span class="section-sub num" id="accCountSub">--</span>
        </div>
        <div class="segmented" role="group" aria-label="筛选账号状态">
          <button class="seg-btn" data-filter="all" aria-pressed="true" type="button">全部</button>
          <button class="seg-btn" data-filter="enabled" aria-pressed="false" type="button">启用中</button>
          <button class="seg-btn" data-filter="disabled" aria-pressed="false" type="button">已停用</button>
        </div>
      </div>
      <div class="account-grid" id="accountList">
        <div class="surface empty-state">正在读取账号池与本地账单…</div>
      </div>
    </section>

    <!-- Trend Chart (12h / 7d switcher, refined inline SVG with diagonal hatch) -->
    <section class="surface" aria-label="消耗趋势图">
      <div class="section-head">
        <div class="section-title-group">
          <h2 class="section-title" id="chartTitle">消耗趋势</h2>
          <span class="section-sub num" id="chartSub">悬停柱体查看精确明细</span>
        </div>
        <div class="segmented" role="group" aria-label="趋势时间范围">
          <button class="seg-btn" data-chart="12h" aria-pressed="true" type="button">近 12 小时</button>
          <button class="seg-btn" data-chart="7d" aria-pressed="false" type="button">近 7 天</button>
        </div>
      </div>
      <div class="chart-shell">
        <div class="chart-tooltip num" id="chartTooltip" role="status"></div>
        <svg class="chart-svg" id="trendSvg" viewBox="0 0 640 148" preserveAspectRatio="xMidYMid meet" aria-label="请求与 Token 趋势柱图"></svg>
      </div>
      <div class="legend-row">
        <span class="legend-item"><i class="swatch"></i> 成功请求</span>
        <span class="legend-item"><i class="swatch bad"></i> 失败请求</span>
        <span class="legend-item"><i class="swatch hatch"></i> 峰值容量对照</span>
      </div>
    </section>

    <!-- Gateway Controls & On-Demand Video Quota -->
    <section class="ops-grid" aria-label="网关闸门与按需工具">
      <article class="surface">
        <div class="section-head">
          <h2 class="section-title">本地闸门与协议</h2>
          <span class="tag" id="proxyHealthTag">代理检测中</span>
        </div>
        <div class="rate-list" id="rateList">
          <div class="meter-block">
            <div class="meter-row"><span class="meter-name">并发占用</span><span class="meter-pct num">- / -</span></div>
            <div class="meter-track sm"><div class="meter-fill accent" style="--p:0"></div></div>
          </div>
          <div class="meter-block">
            <div class="meter-row"><span class="meter-name">每分钟（RPM）</span><span class="meter-pct num">- / -</span></div>
            <div class="meter-track sm"><div class="meter-fill accent" style="--p:0"></div></div>
          </div>
          <div class="meter-block">
            <div class="meter-row"><span class="meter-name">每小时（RPH）</span><span class="meter-pct num">- / -</span></div>
            <div class="meter-track sm"><div class="meter-fill accent" style="--p:0"></div></div>
          </div>
        </div>
        <div class="proxy-pool-strip" id="proxyPoolStrip" hidden></div>
        <div class="action-group">
          <button class="btn sm ghost" id="btnPresetNormal" type="button">日常 8/30/400</button>
          <button class="btn sm ghost" id="btnPresetHigh" type="button">多任务 16/60/1200</button>
          <button class="btn sm ghost" id="btnResetProxy" type="button">重置代理冷却</button>
          <button class="btn sm" id="btnWebChannel" type="button">WebChannel：开</button>
          <button class="btn sm" id="btnAutoDel" type="button">自动删会话：开</button>
        </div>
      </article>

      <article class="surface">
        <div class="section-head">
          <h2 class="section-title">视频 5 小时额度</h2>
          <button class="btn sm has-leading-icon" id="btnVideoQuota" type="button">
            <svg class="icon icon-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <polygon points="23 7 16 12 23 17 23 7"></polygon><rect x="1" y="5" width="15" height="14" rx="2" ry="2"></rect>
            </svg>
            <span>按需探测</span>
          </button>
        </div>
        <div id="videoBody" class="empty-state">
          默认不后台轮询，需要查看各号 Veo 视频 5 小时剩余次数时点右上角「按需探测」（约 10 秒）。
        </div>
      </article>
    </section>
  </main>

  <div class="toast" id="toast" role="status" aria-live="polite"></div>

  <script>${renderMonitorClientScript()}
  </script>
</body>
</html>`;
}
