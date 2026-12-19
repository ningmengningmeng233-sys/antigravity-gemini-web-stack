/**
 * Client-side interaction, polling, SVG chart rendering, and state management
 * for the Gemini Web Quota Monitor sidecar UI.
 */
export const MONITOR_CLIENT_SCRIPT = `
    const urlParams = new URLSearchParams(location.search);
    let lastState = null;
    let pollTimer = null;
    let busy = false;
    let accountFilter = 'all';
    let chartMode = '12h';
    let selectedAccountId = null;

    function esc(s) {
      return String(s ?? '').replace(/[&<>"']/g, (c) => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
      }[c]));
    }

    function showToast(msg) {
      const el = document.getElementById('toast');
      el.textContent = msg;
      el.classList.add('show');
      clearTimeout(el._t);
      el._t = setTimeout(() => el.classList.remove('show'), 2600);
    }

    async function postApi(path, body = {}, timeoutMs = 15000) {
      const headers = { 'Content-Type': 'application/json' };
      const token = urlParams.get('token') || window.sidecar?.token || '';
      if (token) headers['X-Sidecar-Token'] = token;
      const fetcher = window.sidecar?.fetch || fetch;
      const res = await fetcher(path, {
        method: 'POST',
        headers,
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(timeoutMs),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.error || ('HTTP ' + res.status));
      }
      return data;
    }

    function fmtTokens(n) {
      const v = Number(n || 0);
      if (v >= 1_000_000_000) return (v / 1_000_000_000).toFixed(2) + 'B';
      if (v >= 1_000_000) return (v / 1_000_000).toFixed(1) + 'M';
      if (v >= 1_000) return (v / 1_000).toFixed(1) + 'K';
      return String(v);
    }

    function fmtDuration(sec) {
      if (sec === null || sec === undefined) return '当前满额';
      const s = Math.max(0, Math.floor(sec));
      const d = Math.floor(s / 86400);
      const h = Math.floor((s % 86400) / 3600);
      const m = Math.floor((s % 3600) / 60);
      if (d > 0) return d + ' 天 ' + h + ' 小时后';
      if (h > 0) return h + ' 小时 ' + m + ' 分后';
      return Math.max(1, m) + ' 分钟后';
    }

    function fmtClock(tsSec) {
      if (!tsSec) return '无记录';
      const d = new Date(tsSec * 1000);
      const pad = (x) => String(x).padStart(2, '0');
      return pad(d.getHours()) + ':' + pad(d.getMinutes());
    }

    function fmtClockMs(tsMs, withDate = false) {
      if (!tsMs) return '未知';
      const d = new Date(tsMs);
      const pad = (x) => String(x).padStart(2, '0');
      const hhmm = pad(d.getHours()) + ':' + pad(d.getMinutes());
      if (!withDate) return hhmm;
      const now = new Date();
      if (d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()) {
        return hhmm;
      }
      return (d.getMonth() + 1) + '/' + d.getDate() + ' ' + hhmm;
    }

    function fmtClockSecFull(tsMs) {
      if (!tsMs) return '无样本';
      const d = new Date(tsMs);
      const pad = (x) => String(x).padStart(2, '0');
      return pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
    }

    function fmtRemainMs(resetAtMs, nowMs) {
      if (!resetAtMs) return '未知';
      const diffSec = Math.floor((resetAtMs - (nowMs || Date.now())) / 1000);
      if (diffSec <= 0) return '已到重置点';
      return fmtDuration(diffSec);
    }

    function fmtPctDisplay(exactVal, fallbackLeftPct) {
      if (exactVal !== null && exactVal !== undefined && Number.isFinite(Number(exactVal))) {
        return String(Number(Number(exactVal).toFixed(4)));
      }
      if (fallbackLeftPct !== null && fallbackLeftPct !== undefined && Number.isFinite(Number(fallbackLeftPct))) {
        return String(fallbackLeftPct);
      }
      return '--';
    }

    function fmtDeltaPct(delta) {
      if (delta === null || delta === undefined || !Number.isFinite(Number(delta))) return '';
      const rounded = Math.round(Number(delta) * 10000) / 10000;
      if (rounded === 0) return '';
      return (rounded > 0 ? '+' : '') + Number(rounded.toFixed(4)) + '%';
    }

    function setDeltaTag(el, delta) {
      if (!el) return;
      const txt = fmtDeltaPct(delta);
      if (!txt) {
        el.hidden = true;
        el.textContent = '';
        el.className = 'tag delta-chip num';
        return;
      }
      el.hidden = false;
      el.className = 'tag delta-chip num ' + (Number(delta) < 0 ? 'warn' : 'ok');
      el.textContent = '本轮 ' + txt;
      el.title = '较上一次新鲜采样的单轮变化';
    }

    function fmtFallbackReason(reason) {
      if (!reason) return '';
      const s = String(reason);
      if (s.startsWith('broken_query_cooldown')) return 'GraphQL 冷却期直接走 /usage 兜底';
      if (s === 'graphql_http_404') return 'GraphQL 404 已降级 /usage';
      if (s === 'graphql_validation_error') return 'GraphQL 校验失效已降级 /usage';
      return s;
    }

    function webBucketBadge(b) {
      if (!b) return { cls: '', text: '本机估算', title: '' };
      if (b.state === 'fresh') {
        if (b.source === 'web_html_fallback') {
          return { cls: 'accent', text: '页面兜底', title: fmtFallbackReason(b.fallbackReason) };
        }
        return { cls: 'ok', text: '网页实测', title: '' };
      }
      if (b.state === 'stale') return { cls: 'warn', text: '旧缓存 (' + fmtClockMs(b.observedAtMs) + ')', title: fmtFallbackReason(b.fallbackReason) };
      if (b.state === 'conflict') return { cls: 'warn', text: '口径冲突', title: '' };
      if (b.state === 'needs_refresh') return { cls: 'warn', text: '待刷新', title: '' };
      if (b.state === 'disabled') return { cls: '', text: '手动停用', title: '' };
      if (b.state === 'unknown') return { cls: '', text: '未知', title: '' };
      return { cls: '', text: '本机估算', title: '' };
    }

    function pctTone(pct) {
      if (pct === null || pct === undefined) return '';
      if (pct <= 15) return 'bad';
      if (pct <= 40) return 'warn';
      return 'ok';
    }

    function capBadgeCls(status) {
      if (status === 'confirmed') return 'ok';
      if (status === 'unavailable') return 'warn';
      return '';
    }

    function fmtBucketCapacityHint(b) {
      if (!b) return '无容量字段';
      if (b.remaining !== null && b.capacity !== null && b.capacity > 0) {
        return '余量 ' + b.remaining + ' / ' + b.capacity;
      }
      if (b.remaining !== null && !(b.remaining === 0 && b.leftPct !== null && b.leftPct > 0)) {
        return '余量 ' + b.remaining;
      }
      return '按比例计（无绝对容量）';
    }

    function formatAccountProxyBadge(acc, proxyPool) {
      const p = acc?.proxy || null;
      const name = String(p?.name || acc?.proxyName || '').trim();
      const status = p?.status || (name ? 'healthy' : 'unbound');
      const failCount = Number(p?.failCount || 0);
      const hasPool = Number(proxyPool?.total || 0) > 0;

      if (status === 'degraded') {
        const text = name ? ('出口异常 · ' + name) : '出口异常';
        const title = '出口代理异常' + (failCount > 0 ? ('（连续失败 ' + failCount + ' 次）') : '');
        return '<span class="tag bad proxy-badge" title="' + esc(title) + '">' + esc(text) + '</span>';
      }
      if (status === 'disabled') {
        const text = name ? ('出口停用 · ' + name) : '出口停用';
        return '<span class="tag warn proxy-badge" title="绑定的出口代理已停用">' + esc(text) + '</span>';
      }
      if (name) {
        const title = '绑定出口：' + name + (failCount > 0 ? ('（近期计错 ' + failCount + ' 次）') : '（健康）');
        return '<span class="tag proxy-badge" title="' + esc(title) + '">出口: ' + esc(name) + '</span>';
      }
      if (hasPool) {
        return '<span class="tag proxy-badge is-unbound" title="未固定绑定出口，将按代理池轮询">未绑定</span>';
      }
      return '';
    }

    function selectAccountInSnapshot(id) {
      selectedAccountId = selectedAccountId === id ? null : id;
      if (lastState) {
        renderHero(lastState);
        renderAccounts(lastState);
      }
    }

    function toneLabel(tone, enabledCount) {
      if (enabledCount === 0) return { cls: 'bad', text: '无可用号' };
      if (tone === 'bad') return { cls: 'bad', text: '余量紧张' };
      if (tone === 'warn') return { cls: 'warn', text: '余量偏紧' };
      return { cls: 'ok', text: '余量充裕' };
    }

    function setMeter(fillEl, trackEl, pct, toneCls) {
      const clamped = Math.max(0, Math.min(100, Number(pct || 0)));
      fillEl.style.setProperty('--p', (clamped / 100).toFixed(4));
      fillEl.className = 'meter-fill' + (toneCls ? (' ' + toneCls) : '');
      if (trackEl) trackEl.setAttribute('aria-valuenow', String(clamped));
    }

    function renderAccounts(data) {
      const listEl = document.getElementById('accountList');
      const allAccs = data.accounts || [];
      const proxyPool = data.proxyPool || null;
      const quotaSource = data.prefs?.quotaSource || 'local';
      const nowMs = data.nowMs || Date.now();
      const enabledCnt = allAccs.filter((a) => a.status === 'enabled').length;
      document.getElementById('accCountSub').textContent = enabledCnt + ' 启用 / ' + allAccs.length + ' 总计';

      const accs = allAccs.filter((a) => {
        if (accountFilter === 'enabled') return a.status === 'enabled';
        if (accountFilter === 'disabled') return a.status !== 'enabled';
        return true;
      });

      if (!accs.length) {
        const emptyText = allAccs.length === 0
          ? '暂无已同步账号。请打开 ego (lite) 登录 gemini.google.com，扩展会自动同步。'
          : '当前筛选条件下没有匹配账号。';
        listEl.innerHTML = '<div class="surface empty-state">' + esc(emptyText) + '</div>';
        return;
      }

      listEl.innerHTML = accs.map((a) => {
        const isEnabled = a.status === 'enabled';
        const isSelected = selectedAccountId === a.id;
        const est = a.estimate || {};
        const wq = a.webQuota || {};
        const b5 = wq.buckets?.['5h'] || null;
        const b7 = wq.buckets?.weekly || null;
        const useWeb = quotaSource === 'web_preferred' && isEnabled && b5 && b7;

        const r5 = useWeb ? (b5.leftPct !== null && b5.leftPct !== undefined ? b5.leftPct : null) : (est.remain5hPct ?? 100);
        const r7 = useWeb ? (b7.leftPct !== null && b7.leftPct !== undefined ? b7.leftPct : null) : (est.remain7dPct ?? 100);
        const t5 = useWeb ? (pctTone(r5) || 'ok') : (est.remain5hTone || 'ok');
        const t7 = useWeb ? (pctTone(r7) || 'ok') : (est.remain7dTone || 'ok');
        const cooldown = Boolean(a.win5h?.cooldownActive);

        let statusTag = '<span class="tag">手动停用</span>';
        if (isEnabled) {
          if (cooldown) {
            statusTag = '<span class="tag bad">降级冷却</span>';
          } else if (a.health === 'ok' || a.health === 'unknown') {
            statusTag = '<span class="tag ok">可用</span>';
          } else {
            statusTag = '<span class="tag bad">' + esc(a.health) + '</span>';
          }
        }

        const tierTag = a.tier === 'pro'
          ? '<span class="tag">Pro</span>'
          : '<span class="tag accent">Ultra</span>';

        const b5Badge = useWeb ? webBucketBadge(b5) : { cls: '', text: '本机估算' };
        const b7Badge = useWeb ? webBucketBadge(b7) : { cls: '', text: '本机估算' };

        const r5LeftText = useWeb
          ? fmtBucketCapacityHint(b5)
          : ('已用 ' + fmtTokens(a.win5h?.totalTokens || 0) + ' / ' + fmtTokens(est.cap5hTokens || 0) + '（' + (a.win5h?.success || 0) + ' 次）');

        const r7LeftText = useWeb
          ? fmtBucketCapacityHint(b7)
          : ('7天已用 ' + fmtTokens(a.win7d?.totalTokens || 0) + ' / ' + fmtTokens(est.cap7dTokens || 0) + '（' + (a.win7d?.success || 0) + ' 次）');

        const r5Hint = useWeb
          ? (b5.resetAtMs ? ('重置 ' + fmtClockMs(b5.resetAtMs, true)) : b5Badge.text)
          : (cooldown
            ? '触发降级，约 ' + fmtDuration(a.win5h.cooldownRemainingSec) + '恢复'
            : (est.overBaseline5h
              ? '超默认参考线但仍健康'
              : (a.win5h?.nextReleaseSec !== null && a.win5h?.nextReleaseSec !== undefined
                ? '回充 ' + fmtDuration(a.win5h.nextReleaseSec)
                : '近 5h 满额')));

        const r7Hint = useWeb
          ? (b7.resetAtMs ? ('重置 ' + fmtClockMs(b7.resetAtMs, true)) : b7Badge.text)
          : (a.win7d?.nextReleaseSec !== null && a.win7d?.nextReleaseSec !== undefined
            ? '最早周释放 ' + fmtDuration(a.win7d.nextReleaseSec)
            : '本周无消耗');

        const caps = a.capabilities || {};
        const capHtml = '<div class="cap-row">' +
          ['hydrogen', 'neon', 'carbon'].map((m) => {
            const c = caps[m] || { status: 'unconfirmed', label: '未确认' };
            const name = m.charAt(0).toUpperCase() + m.slice(1);
            return '<span class="tag ' + capBadgeCls(c.status) + '">' + name + ' · ' + esc(c.label) + '</span>';
          }).join('') +
          (wq.overageCredits ? '<span class="tag accent num">AI积分 ' + esc(wq.overageCredits.remaining ?? '--') + '</span>' : '') +
          (wq.unknownBucketCount > 0 ? '<span class="tag">未知桶 ×' + wq.unknownBucketCount + '</span>' : '') +
        '</div>';

        const sync = a.syncStatus || {};
        const syncTimeText = sync.lastSyncAt ? fmtClockMs(sync.lastSyncAt * 1000, true) : '未知';
        const syncVerifyText = sync.syncSourceVerified ? '已核实' : '未核实';
        const syncHtml = '<div class="sync-line num">' +
          '<span>最近同步：' + esc(syncTimeText) + '</span>' +
          '<span>来源：' + esc(sync.syncSource || '未知') + '（' + syncVerifyText + '）</span>' +
          '<span>最近生成：' + fmtClock(a.lastUsedAt) + '</span>' +
          (sync.verifyReminder ? '<span class="tag warn">超过 30 分钟未验证更新</span>' : '') +
        '</div>';

        const modelEntries = Object.entries(a.win5h?.models || {}).slice(0, 4);
        const modelHtml = modelEntries.length
          ? '<div class="model-row">' + modelEntries.map(([m, info]) => {
              const shortName = m.replace(/^gemini-/, '');
              return '<span class="model-chip num">' + esc(shortName) + ' ' + info.ok + '次</span>';
            }).join('') + '</div>'
          : '';

        const errHtml = a.lastError
          ? '<div class="acc-error">最近异常：' + esc(a.lastError.slice(0, 140)) + '（可点右上角「检测」确认登录态）</div>'
          : '';

        const fill5Cls = t5 === 'bad' ? 'bad' : (t5 === 'warn' ? 'warn' : '');
        const fill7Cls = t7 === 'bad' ? 'bad' : (t7 === 'warn' ? 'warn' : 'accent');
        const r5Bar = r5 !== null ? (r5 / 100).toFixed(4) : '0';
        const r7Bar = r7 !== null ? (r7 / 100).toFixed(4) : '0';

        const delta5Txt = useWeb ? fmtDeltaPct(b5?.lastDeltaPercent) : '';
        const delta7Txt = useWeb ? fmtDeltaPct(b7?.lastDeltaPercent) : '';
        const delta5Html = delta5Txt
          ? '<span class="delta-inline ' + (Number(b5.lastDeltaPercent) < 0 ? 'is-neg' : 'is-pos') + '" title="本轮单次变化">' + esc(delta5Txt) + '</span>'
          : '';
        const delta7Html = delta7Txt
          ? '<span class="delta-inline ' + (Number(b7.lastDeltaPercent) < 0 ? 'is-neg' : 'is-pos') + '" title="本轮单次变化">' + esc(delta7Txt) + '</span>'
          : '';

        const proxyBadgeHtml = formatAccountProxyBadge(a, proxyPool);

        return '<article class="account-card ' + (isEnabled ? '' : 'is-disabled') + (isSelected ? ' is-selected' : '') + '" data-acc-card="' + a.id + '">' +
          '<div class="acc-header">' +
            '<div class="acc-identity">' +
              '<div class="acc-name-line">' +
                '<span class="acc-name" title="' + esc(a.label) + '">' + esc(a.label) + '</span>' +
                tierTag +
                statusTag +
              '</div>' +
              '<div class="acc-sub-line num">' +
                '<span>#' + a.id + '</span>' +
                '<span>序号 /u/' + esc(a.authuser) + '</span>' +
                '<span>最近验证 ' + fmtClock(a.lastOkAt) + '</span>' +
                proxyBadgeHtml +
              '</div>' +
            '</div>' +
            '<div class="acc-controls">' +
              '<button class="btn sm ' + (isSelected ? 'active' : 'ghost') + '" type="button" data-select-id="' + a.id + '" title="在顶部双卡查看该号精确余量">' + (isSelected ? '已选中' : '双桶') + '</button>' +
              '<button class="btn sm ghost" type="button" data-check-id="' + a.id + '" title="实时检测该账号登录态">检测</button>' +
              '<label class="switch" title="' + (isEnabled ? '点击暂时停用该账号' : '点击启用该账号') + '">' +
                '<input type="checkbox" aria-label="切换账号 ' + esc(a.label) + ' 启用状态" data-acc-id="' + a.id + '" ' + (isEnabled ? 'checked' : '') + ' />' +
                '<span class="switch-track"></span>' +
              '</label>' +
            '</div>' +
          '</div>' +

          '<div class="dual-meters">' +
            '<div class="meter-block">' +
              '<div class="meter-row">' +
                '<span class="meter-name" title="' + esc(b5Badge.title || '') + '">5 小时剩余 · ' + esc(b5Badge.text) + '</span>' +
                '<span class="meter-pct-group num">' + delta5Html + '<span class="meter-pct">' + (r5 !== null ? (fmtPctDisplay(b5?.exactRemainingPercent, r5) + '%') : '--%') + '</span></span>' +
              '</div>' +
              '<div class="meter-track sm"><div class="meter-fill ' + fill5Cls + '" style="--p:' + r5Bar + '"></div></div>' +
              '<div class="meter-detail num">' +
                '<span>' + esc(r5LeftText) + '</span>' +
                '<span>' + esc(r5Hint) + '</span>' +
              '</div>' +
            '</div>' +

            '<div class="meter-block">' +
              '<div class="meter-row">' +
                '<span class="meter-name" title="' + esc(b7Badge.title || '') + '">周额度剩余 · ' + esc(b7Badge.text) + '</span>' +
                '<span class="meter-pct-group num">' + delta7Html + '<span class="meter-pct">' + (r7 !== null ? (fmtPctDisplay(b7?.exactRemainingPercent, r7) + '%') : '--%') + '</span></span>' +
              '</div>' +
              '<div class="meter-track sm"><div class="meter-fill ' + fill7Cls + '" style="--p:' + r7Bar + '"></div></div>' +
              '<div class="meter-detail num">' +
                '<span>' + esc(r7LeftText) + '</span>' +
                '<span>' + esc(r7Hint) + '</span>' +
              '</div>' +
            '</div>' +
          '</div>' +

          capHtml +
          syncHtml +
          modelHtml +
          errHtml +
        '</article>';
      }).join('');

      listEl.querySelectorAll('article[data-acc-card]').forEach((card) => {
        card.addEventListener('click', (ev) => {
          if (ev.target.closest('button, label, input, select, a')) return;
          selectAccountInSnapshot(Number(card.dataset.accCard));
        });
      });

      listEl.querySelectorAll('button[data-select-id]').forEach((btn) => {
        btn.addEventListener('click', (ev) => {
          ev.stopPropagation();
          selectAccountInSnapshot(Number(btn.dataset.selectId));
        });
      });

      listEl.querySelectorAll('input[data-acc-id]').forEach((input) => {
        input.addEventListener('click', (ev) => ev.stopPropagation());
        input.addEventListener('change', async (ev) => {
          const el = ev.currentTarget;
          const id = Number(el.dataset.accId);
          const targetEnabled = el.checked;
          el.disabled = true;
          try {
            await postApi('/api/account/toggle', { id, enabled: targetEnabled });
            showToast('账号 #' + id + (targetEnabled ? ' 已启用' : ' 已暂时停用'));
            await loadOverview(true);
          } catch (err) {
            el.checked = !targetEnabled;
            showToast('切换失败：' + err.message);
          } finally {
            el.disabled = false;
          }
        });
      });

      listEl.querySelectorAll('button[data-check-id]').forEach((btn) => {
        btn.addEventListener('click', async (ev) => {
          ev.stopPropagation();
          const el = ev.currentTarget;
          const id = Number(el.dataset.checkId);
          el.disabled = true;
          const prevText = el.textContent;
          el.textContent = '检测中';
          try {
            const res = await postApi('/api/account/check', { id }, 30000);
            showToast('账号 #' + id + '：' + res.detail + (res.tookMs ? '（' + res.tookMs + 'ms）' : ''));
            await loadOverview(true);
          } catch (err) {
            showToast('账号 #' + id + ' 检测失败：' + err.message);
          } finally {
            el.disabled = false;
            el.textContent = prevText;
          }
        });
      });
    }

    function renderTrendChart(data) {
      const svg = document.getElementById('trendSvg');
      const tipEl = document.getElementById('chartTooltip');
      const subEl = document.getElementById('chartSub');
      tipEl.classList.remove('visible');

      const series = chartMode === '7d'
        ? (data.daily7d || []).map((d) => ({
            label: d.label,
            title: d.date,
            total: d.total || 0,
            ok: d.ok || 0,
            fail: d.fail || 0,
            tokens: d.tokens || 0,
          }))
        : (data.hourly12h || []).map((h) => {
            const dt = new Date(h.bucket * 1000);
            const hr = String(dt.getHours()).padStart(2, '0');
            return {
              label: hr + '时',
              title: hr + ':00 – ' + hr + ':59',
              total: h.total || 0,
              ok: h.ok || 0,
              fail: h.fail || 0,
              tokens: h.tokens || 0,
            };
          });

      const sumOk = series.reduce((s, x) => s + x.ok, 0);
      const sumTok = series.reduce((s, x) => s + x.tokens, 0);
      subEl.textContent = (chartMode === '7d' ? '近 7 天累计 ' : '近 12 小时累计 ') + sumOk + ' 次成功  ' + fmtTokens(sumTok) + ' tok';

      const measuredW = Math.round(svg.getBoundingClientRect().width || 640);
      const W = Math.max(300, Math.min(960, measuredW));
      const H = 148;
      svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
      const padL = 36;
      const padR = 8;
      const padT = 12;
      const padB = 24;
      const plotW = W - padL - padR;
      const plotH = H - padT - padB;

      const maxTotal = Math.max(4, ...series.map((s) => s.total));
      const ceilMax = maxTotal <= 10
        ? Math.ceil(maxTotal / 2) * 2
        : Math.ceil(maxTotal / 10) * 10;

      const n = Math.max(1, series.length);
      const step = plotW / n;
      const barW = Math.min(28, Math.max(10, Math.floor(step * 0.56)));

      const gridLines = [0, 0.5, 1].map((f) => {
        const y = (padT + plotH * (1 - f)).toFixed(1);
        const val = Math.round(ceilMax * f);
        return '<line class="chart-grid-line" x1="' + padL + '" y1="' + y + '" x2="' + (W - padR) + '" y2="' + y + '"></line>' +
          '<text class="chart-axis-text" x="' + (padL - 6) + '" y="' + (Number(y) + 3.5).toFixed(1) + '" text-anchor="end">' + val + '</text>';
      }).join('');

      const bars = series.map((s, idx) => {
        const cx = padL + idx * step + step / 2;
        const x = (cx - barW / 2).toFixed(1);
        const okH = s.ok > 0 ? Math.max(2, (s.ok / ceilMax) * plotH) : 0;
        const failH = s.fail > 0 ? Math.max(2, (s.fail / ceilMax) * plotH) : 0;
        const okY = (padT + plotH - okH).toFixed(1);
        const failY = (padT + plotH - okH - failH).toFixed(1);
        const hitX = (padL + idx * step).toFixed(1);
        const labelStep = n > 10 ? (idx % 2 === 0 || idx === n - 1) : true;
        return '<g class="chart-group" data-idx="' + idx + '">' +
          '<rect class="chart-cap-bar" x="' + x + '" y="' + padT + '" width="' + barW + '" height="' + plotH + '" rx="3"></rect>' +
          (okH > 0 ? '<rect class="chart-ok-bar" x="' + x + '" y="' + okY + '" width="' + barW + '" height="' + okH.toFixed(1) + '" rx="3"></rect>' : '') +
          (failH > 0 ? '<rect class="chart-fail-bar" x="' + x + '" y="' + failY + '" width="' + barW + '" height="' + failH.toFixed(1) + '" rx="2"></rect>' : '') +
          (labelStep ? '<text class="chart-axis-text" x="' + cx.toFixed(1) + '" y="' + (H - 6) + '" text-anchor="middle">' + esc(s.label) + '</text>' : '') +
          '<rect class="chart-hit" x="' + hitX + '" y="' + padT + '" width="' + step.toFixed(1) + '" height="' + plotH + '" tabindex="0" aria-label="' + esc(s.title + ' 成功 ' + s.ok + ' 次 失败 ' + s.fail + ' 次') + '"></rect>' +
        '</g>';
      }).join('');

      svg.innerHTML =
        '<defs>' +
          '<pattern id="capHatch" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">' +
            '<line x1="0" y1="0" x2="0" y2="8" stroke="var(--hatch)" stroke-width="2" />' +
          '</pattern>' +
        '</defs>' +
        gridLines +
        bars;

      svg.querySelectorAll('.chart-group').forEach((g) => {
        const idx = Number(g.dataset.idx);
        const item = series[idx];
        const show = () => {
          tipEl.textContent = item.title + '  成功 ' + item.ok + ' 次  失败 ' + item.fail + ' 次  ' + fmtTokens(item.tokens) + ' tok';
          tipEl.classList.add('visible');
        };
        const hide = () => tipEl.classList.remove('visible');
        g.addEventListener('mouseenter', show);
        g.addEventListener('mouseleave', hide);
        g.addEventListener('focusin', show);
        g.addEventListener('focusout', hide);
      });
    }

    function renderTierPills(el, wp) {
      const groups = wp?.byTier || [];
      if (!groups.length) {
        el.hidden = true;
        el.innerHTML = '';
        return;
      }
      el.hidden = false;
      el.innerHTML = groups.map((g) => {
        const range = g.minLeftPct !== null && g.maxLeftPct !== null
          ? (g.minLeftPct === g.maxLeftPct ? (g.minLeftPct + '%') : (g.minLeftPct + '–' + g.maxLeftPct + '%'))
          : '未知';
        return '<span class="tag num">' + esc(g.tier.toUpperCase()) + ' · 已知 ' + g.knownCount + '/' + g.enabledCount + ' · 有余量 ' + g.withRemainingCount + ' · ' + esc(range) + '</span>';
      }).join('');
    }

    function renderHero(data) {
      const sum = data.summary || {};
      const p5 = sum.pool5h || {};
      const p7 = sum.pool7d || {};
      const wp5 = sum.webPool5h || {};
      const wp7 = sum.webPool7d || {};
      const meta = data.webQuotaMeta || {};
      const quotaSource = data.prefs?.quotaSource || 'local';
      const nowMs = data.nowMs || Date.now();

      const accounts = data.accounts || [];
      let selectedAcc = selectedAccountId !== null
        ? accounts.find((a) => a.id === selectedAccountId) || null
        : null;
      if (selectedAccountId !== null && !selectedAcc) {
        selectedAccountId = null;
      }

      const viewTag = document.getElementById('viewModeTag');
      const srcTag = document.getElementById('sourceModeTag');
      const rateMeta = document.getElementById('rateLimitMeta');
      const skewTag = document.getElementById('clockSkewTag');
      const btnClear = document.getElementById('btnClearSelection');
      const btnRefreshWeb = document.getElementById('btnRefreshWebQuota');
      const btnResetAuth = document.getElementById('btnResetWebAuth');

      btnClear.hidden = !selectedAcc;
      btnRefreshWeb.hidden = quotaSource !== 'web_preferred';
      btnResetAuth.hidden = meta.status !== 'auth_error';

      if (selectedAcc) {
        viewTag.className = 'tag accent';
        viewTag.textContent = '单号精确视角 · #' + selectedAcc.id + ' ' + selectedAcc.label;
      } else {
        viewTag.className = 'tag accent';
        viewTag.textContent = '全池已知分布';
      }

      if (quotaSource === 'local') {
        srcTag.className = 'tag';
        srcTag.textContent = meta.status === 'not_supported_404' ? '404 已回落本机估算' : '本机估算';
        rateMeta.textContent = '仅本机账单估算（零上游额度查询）';
      } else {
        const srcMap = {
          ok: { cls: 'ok', text: '网页实测' },
          ready: { cls: 'ok', text: '网页实测就绪' },
          cooldown: { cls: 'ok', text: '网页实测缓存中' },
          backoff: { cls: 'warn', text: '退避冷却中' },
          hourly_limited: { cls: 'warn', text: '本小时已达 4 批上限' },
          auth_error: { cls: 'bad', text: '授权失败停刷' },
          not_supported_404: { cls: 'warn', text: '404 已回落本地' },
          ledger_corrupted: { cls: 'bad', text: '限频账本异常停刷' },
          clock_rollback: { cls: 'bad', text: '时钟回拨停刷' },
        };
        const st = srcMap[meta.status] || { cls: '', text: '网页实测' };
        srcTag.className = 'tag ' + st.cls;
        srcTag.textContent = st.text;
        const nextText = meta.nextRefreshAtMs
          ? (meta.nextRefreshAtMs <= nowMs ? '现在可刷新' : ('下次可刷 ' + fmtClockMs(meta.nextRefreshAtMs)))
          : '已暂停';
        rateMeta.textContent = '本小时 ' + (meta.hourlyUsed ?? 0) + '/' + (meta.hourlyLimit ?? 4) + ' 批 · ' + nextText;
      }

      if (meta.clockSkew) {
        skewTag.hidden = false;
        skewTag.textContent = '时钟偏差 ' + (meta.clockSkewSec || 0) + 's';
      } else {
        skewTag.hidden = true;
      }

      const tag5h = document.getElementById('tag5h');
      const tag7d = document.getElementById('tag7d');
      const tier5El = document.getElementById('tierPills5h');
      const tier7El = document.getElementById('tierPills7d');

      if (selectedAcc) {
        const est = selectedAcc.estimate || {};
        if (quotaSource === 'web_preferred' && selectedAcc.status === 'enabled') {
          const b5 = selectedAcc.webQuota?.buckets?.['5h'];
          const b7 = selectedAcc.webQuota?.buckets?.weekly;
          const badge5 = webBucketBadge(b5);
          const badge7 = webBucketBadge(b7);

          tag5h.className = 'tag ' + badge5.cls;
          tag5h.textContent = badge5.text;
          const pct5 = b5?.leftPct ?? null;
          document.getElementById('val5hPct').textContent = fmtPctDisplay(b5?.exactRemainingPercent, pct5);
          setDeltaTag(document.getElementById('delta5hTag'), b5?.lastDeltaPercent);
          document.getElementById('cap5hHint').textContent = fmtBucketCapacityHint(b5) +
            (selectedAcc.webQuota?.overageCredits ? (' · AI 积分余额 ' + selectedAcc.webQuota.overageCredits.remaining) : '');
          setMeter(document.getElementById('bar5hFill'), document.getElementById('bar5hTrack'), pct5 ?? 0, pctTone(pct5));
          tier5El.hidden = true;
          document.getElementById('lbl5hStat1').textContent = '来源状态';
          document.getElementById('stat5hTok').textContent = b5?.fallbackReason
            ? (badge5.text + ' · ' + fmtFallbackReason(b5.fallbackReason))
            : badge5.text;
          document.getElementById('lbl5hStat2').textContent = '采样时刻';
          document.getElementById('stat5hReq').textContent = fmtClockSecFull(b5?.observedAtMs);
          document.getElementById('lbl5hStat3').textContent = '重置时刻';
          document.getElementById('stat5hReset').textContent = b5?.resetAtMs ? (fmtClockMs(b5.resetAtMs, true) + ' · ' + fmtRemainMs(b5.resetAtMs, nowMs)) : '未知';

          tag7d.className = 'tag ' + badge7.cls;
          tag7d.textContent = badge7.text;
          const pct7 = b7?.leftPct ?? null;
          document.getElementById('val7dPct').textContent = fmtPctDisplay(b7?.exactRemainingPercent, pct7);
          setDeltaTag(document.getElementById('delta7dTag'), b7?.lastDeltaPercent);
          document.getElementById('cap7dHint').textContent = fmtBucketCapacityHint(b7);
          setMeter(document.getElementById('bar7dFill'), document.getElementById('bar7dTrack'), pct7 ?? 0, pctTone(pct7) || 'accent');
          tier7El.hidden = true;
          document.getElementById('lbl7dStat1').textContent = '来源状态';
          document.getElementById('stat7dTok').textContent = b7?.fallbackReason
            ? (badge7.text + ' · ' + fmtFallbackReason(b7.fallbackReason))
            : badge7.text;
          document.getElementById('lbl7dStat2').textContent = '采样时刻';
          document.getElementById('stat24hRate').textContent = fmtClockSecFull(b7?.observedAtMs);
          document.getElementById('lbl7dStat3').textContent = '重置时刻';
          document.getElementById('stat7dReset').textContent = b7?.resetAtMs ? (fmtClockMs(b7.resetAtMs, true) + ' · ' + fmtRemainMs(b7.resetAtMs, nowMs)) : '未知';
        } else {
          const isDis = selectedAcc.status !== 'enabled';
          tag5h.className = 'tag ' + (isDis ? '' : (est.remain5hTone || 'ok'));
          tag5h.textContent = isDis ? '手动停用' : '本机估算';
          const p5Val = isDis ? null : (est.remain5hPct ?? 0);
          document.getElementById('val5hPct').textContent = p5Val !== null ? String(p5Val) : '--';
          setDeltaTag(document.getElementById('delta5hTag'), null);
          document.getElementById('cap5hHint').textContent = isDis ? '账号已停用（不参与轮询）' : ('约余 ' + fmtTokens(est.remain5hTokens || 0) + ' tok（本机估算）');
          setMeter(document.getElementById('bar5hFill'), document.getElementById('bar5hTrack'), p5Val ?? 0, isDis ? '' : est.remain5hTone);
          tier5El.hidden = true;
          document.getElementById('lbl5hStat1').textContent = '5h 已用 / 基准';
          document.getElementById('stat5hTok').textContent = fmtTokens(selectedAcc.win5h?.totalTokens || 0) + ' / ' + fmtTokens(est.cap5hTokens || 0);
          document.getElementById('lbl5hStat2').textContent = '5h 成功请求';
          document.getElementById('stat5hReq').textContent = (selectedAcc.win5h?.success || 0) + ' / ' + (est.cap5hRequests || 0) + ' 次';
          document.getElementById('lbl5hStat3').textContent = '最早回充';
          document.getElementById('stat5hReset').textContent = fmtDuration(selectedAcc.win5h?.nextReleaseSec);

          tag7d.className = 'tag ' + (isDis ? '' : (est.remain7dTone || 'ok'));
          tag7d.textContent = isDis ? '手动停用' : '本机估算';
          const p7Val = isDis ? null : (est.remain7dPct ?? 0);
          document.getElementById('val7dPct').textContent = p7Val !== null ? String(p7Val) : '--';
          setDeltaTag(document.getElementById('delta7dTag'), null);
          document.getElementById('cap7dHint').textContent = isDis ? '账号已停用' : ('约余 ' + fmtTokens(est.remain7dTokens || 0) + ' tok（本机估算）');
          setMeter(document.getElementById('bar7dFill'), document.getElementById('bar7dTrack'), p7Val ?? 0, isDis ? '' : (est.remain7dTone === 'ok' ? 'accent' : est.remain7dTone));
          tier7El.hidden = true;
          document.getElementById('lbl7dStat1').textContent = '7天已用 / 基准';
          document.getElementById('stat7dTok').textContent = fmtTokens(selectedAcc.win7d?.totalTokens || 0) + ' / ' + fmtTokens(est.cap7dTokens || 0);
          document.getElementById('lbl7dStat2').textContent = '最近生成';
          document.getElementById('stat24hRate').textContent = fmtClock(selectedAcc.lastUsedAt);
          document.getElementById('lbl7dStat3').textContent = '最早周释放';
          document.getElementById('stat7dReset').textContent = fmtDuration(selectedAcc.win7d?.nextReleaseSec);
        }
        return;
      }

      if (quotaSource === 'web_preferred') {
        const renderPoolWebCard = (wp, prefix, defaultFillCls) => {
          const tEl = document.getElementById('tag' + prefix);
          if ((wp.enabledCount || 0) === 0) {
            tEl.className = 'tag bad';
            tEl.textContent = '无可用号';
          } else if (wp.freshCount > 0) {
            tEl.className = 'tag ok';
            tEl.textContent = '网页实测';
          } else if (wp.staleCount > 0) {
            tEl.className = 'tag warn';
            tEl.textContent = '含旧缓存';
          } else {
            tEl.className = 'tag';
            tEl.textContent = '待刷新 / 未知';
          }

          const valEl = document.getElementById('val' + prefix + 'Pct');
          if (wp.freshCount === 1 && wp.singleFreshExactRemainingPercent !== null && wp.singleFreshExactRemainingPercent !== undefined) {
            valEl.textContent = fmtPctDisplay(wp.singleFreshExactRemainingPercent, wp.minLeftPct);
          } else if (wp.minLeftPct !== null && wp.maxLeftPct !== null) {
            valEl.textContent = wp.minLeftPct === wp.maxLeftPct ? String(wp.minLeftPct) : (wp.minLeftPct + '–' + wp.maxLeftPct);
          } else {
            valEl.textContent = '--';
          }
          setDeltaTag(document.getElementById('delta' + prefix + 'Tag'), wp.singleFreshDeltaPercent);
          document.getElementById('cap' + prefix + 'Hint').textContent = (wp.summaryText || '启用 0 · 已知 0 · 有余量 0 · 未知 0') + ' · 有余量 ≠ 可用所有模型';
          setMeter(
            document.getElementById('bar' + prefix + 'Fill'),
            document.getElementById('bar' + prefix + 'Track'),
            wp.minLeftPct ?? 0,
            wp.minLeftPct !== null ? (pctTone(wp.minLeftPct) === 'ok' ? defaultFillCls : pctTone(wp.minLeftPct)) : '',
          );
          renderTierPills(document.getElementById('tierPills' + prefix), wp);

          document.getElementById('lbl' + prefix + 'Stat1').textContent = '最高 / 最低';
          document.getElementById('stat' + prefix + 'Tok').textContent =
            (wp.maxLeftPct !== null ? wp.maxLeftPct + '%' : '--') + ' / ' + (wp.minLeftPct !== null ? wp.minLeftPct + '%' : '--');
          document.getElementById('lbl' + prefix + 'Stat2').textContent = '已知 / 未知';
          if (prefix === '5h') {
            document.getElementById('stat5hReq').textContent = (wp.knownCount ?? 0) + ' / ' + (wp.unknownCount ?? 0);
          } else {
            document.getElementById('stat24hRate').textContent = (wp.knownCount ?? 0) + ' / ' + (wp.unknownCount ?? 0);
          }
          document.getElementById('lbl' + prefix + 'Stat3').textContent = '最早重置';
          document.getElementById('stat' + prefix + 'Reset').textContent = wp.earliestResetAtMs
            ? (fmtClockMs(wp.earliestResetAtMs, true) + ' · ' + fmtRemainMs(wp.earliestResetAtMs, nowMs))
            : '未知';
        };
        renderPoolWebCard(wp5, '5h', '');
        renderPoolWebCard(wp7, '7d', 'accent');
        return;
      }

      // Default local estimation pool view
      const r5Pct = p5.remainPct ?? 0;
      const l5 = toneLabel(p5.tone, sum.enabledAccounts ?? 0);
      tag5h.className = 'tag ' + l5.cls;
      tag5h.textContent = l5.text + ' · 本机估算';
      document.getElementById('val5hPct').textContent = String(r5Pct);
      setDeltaTag(document.getElementById('delta5hTag'), null);
      document.getElementById('cap5hHint').textContent = '启用 ' + (sum.enabledAccounts ?? 0) + ' 号 · 约余 ' + fmtTokens(p5.remainTokens || 0) + ' tok（本机估算）';
      setMeter(
        document.getElementById('bar5hFill'),
        document.getElementById('bar5hTrack'),
        r5Pct,
        p5.tone === 'bad' ? 'bad' : (p5.tone === 'warn' ? 'warn' : ''),
      );
      tier5El.hidden = true;
      document.getElementById('lbl5hStat1').textContent = '已用 / 基准';
      document.getElementById('stat5hTok').textContent = fmtTokens(p5.usedTokens || 0) + ' / ' + fmtTokens(p5.capTokens || 0);
      document.getElementById('lbl5hStat2').textContent = '5h 成功请求';
      document.getElementById('stat5hReq').textContent = (p5.usedRequests || 0) + ' / ' + (p5.capRequests || 0) + ' 次';
      document.getElementById('lbl5hStat3').textContent = '最早回充';
      document.getElementById('stat5hReset').textContent = fmtDuration(p5.earliestReleaseSec);

      const r7Pct = p7.remainPct ?? 0;
      const l7 = toneLabel(p7.tone, sum.enabledAccounts ?? 0);
      tag7d.className = 'tag ' + l7.cls;
      tag7d.textContent = l7.text + ' · 本机估算';
      document.getElementById('val7dPct').textContent = String(r7Pct);
      setDeltaTag(document.getElementById('delta7dTag'), null);
      document.getElementById('cap7dHint').textContent = '约余 ' + fmtTokens(p7.remainTokens || 0) + ' tok（' + (p7.remainRequests || 0) + ' 次）';
      setMeter(
        document.getElementById('bar7dFill'),
        document.getElementById('bar7dTrack'),
        r7Pct,
        p7.tone === 'bad' ? 'bad' : (p7.tone === 'warn' ? 'warn' : 'accent'),
      );
      tier7El.hidden = true;
      document.getElementById('lbl7dStat1').textContent = '7 天已用 / 基准';
      document.getElementById('stat7dTok').textContent = fmtTokens(p7.usedTokens || 0) + ' / ' + fmtTokens(p7.capTokens || 0);
      document.getElementById('lbl7dStat2').textContent = '24h 成功率';
      document.getElementById('stat24hRate').textContent = sum.successRate24h !== null && sum.successRate24h !== undefined
        ? sum.successRate24h.toFixed(1) + '%'
        : '暂无记录';
      document.getElementById('lbl7dStat3').textContent = '最早周释放';
      document.getElementById('stat7dReset').textContent = fmtDuration(p7.earliestReleaseSec);
    }

    function render(data) {
      lastState = data;
      const svc = data.services || {};
      const cfg = data.config || {};
      const sum = data.summary || {};
      const meta = data.webQuotaMeta || {};

      // Header status
      const protoTag = document.getElementById('protoTag');
      if (!svc.gatewayUp) {
        protoTag.className = 'tag bad';
        protoTag.textContent = '网关离线';
      } else if (cfg.webChannel) {
        protoTag.className = 'tag ok';
        protoTag.textContent = 'WebChannel 在线';
      } else {
        protoTag.className = 'tag warn';
        protoTag.textContent = '旧协议在线';
      }

      document.getElementById('svcGw').textContent = '网关 ' + (svc.gatewayUp ? '正常' : '离线');
      document.getElementById('svcRelay').textContent = '中转 ' + (svc.relayUp ? '正常' : '离线');
      document.getElementById('svcPool').textContent = '在线池 ' + (sum.enabledAccounts ?? 0) + ' / ' + (sum.totalAccounts ?? 0);

      const proxyPool = data.proxyPool || null;
      const proxies = data.proxies || [];
      const poolItems = proxyPool?.items || proxies;
      const totalProxies = Number(proxyPool?.total ?? poolItems.length);
      const enabledProxies = Number(proxyPool?.enabled ?? poolItems.filter((p) => p.enabled).length);
      const healthyProxies = Number(proxyPool?.healthy ?? poolItems.filter((p) => p.enabled && p.failCount < 3 && p.status !== 'degraded').length);
      const degradedProxies = Number(proxyPool?.degraded ?? poolItems.filter((p) => p.enabled && (p.failCount >= 3 || p.status === 'degraded')).length);

      const svcProxyPoolEl = document.getElementById('svcProxyPool');
      if (svcProxyPoolEl) {
        if (totalProxies >= 2 || degradedProxies > 0 || (totalProxies === 1 && enabledProxies === 0)) {
          svcProxyPoolEl.hidden = false;
          if (degradedProxies > 0) {
            svcProxyPoolEl.className = 'meta-item num is-warn';
            svcProxyPoolEl.textContent = '出口池 ' + healthyProxies + '/' + enabledProxies + ' 健康（' + degradedProxies + ' 异常）';
          } else if (enabledProxies === 0 && totalProxies > 0) {
            svcProxyPoolEl.className = 'meta-item num is-warn';
            svcProxyPoolEl.textContent = '出口池已全停用';
          } else {
            svcProxyPoolEl.className = 'meta-item num';
            svcProxyPoolEl.textContent = '出口池 ' + healthyProxies + '/' + enabledProxies + ' 正常';
          }
          svcProxyPoolEl.title = poolItems.map((p) => {
            const st = !p.enabled ? '停用' : ((p.status === 'degraded' || p.failCount >= 3) ? ('异常·失败' + (p.failCount || 0) + '次') : '正常');
            return p.name + '：' + st;
          }).join(' | ');
        } else {
          svcProxyPoolEl.hidden = true;
          svcProxyPoolEl.className = 'meta-item num';
          svcProxyPoolEl.textContent = '';
          svcProxyPoolEl.title = '';
        }
      }

      document.getElementById('updatedAt').textContent = '更新 ' + new Date().toTimeString().slice(0, 8);

      // Alert banners with clear recovery actions
      const alertSlot = document.getElementById('alertSlot');
      const alerts = [];
      if (!svc.gatewayUp || !svc.relayUp) {
        alerts.push('<div class="alert-banner bad">本机网页版额度网关或中转未运行。请双击桌面「反重力Lab（网页版额度）」重新拉起服务，随后点击右上角刷新。</div>');
      } else if ((sum.enabledAccounts ?? 0) === 0) {
        alerts.push('<div class="alert-banner warn">当前没有启用中的 Google 账号。请在下方账号列表开启至少 1 个账号，或在 ego (lite) 保持 Gemini 登录等待自动同步。</div>');
      } else if ((sum.cooldownCount ?? 0) > 0) {
        alerts.push('<div class="alert-banner warn">当前有 ' + sum.cooldownCount + ' 个启用账号处于降级冷却期，网关会自动跳过并轮询其余健康账号。</div>');
      }
      if (meta.status === 'auth_error') {
        alerts.push('<div class="alert-banner bad">8083 额度接口授权校验失败（401/403），已暂停网页实测刷新；请核对 admin-token 后点击「重试授权」。</div>');
      } else if (meta.status === 'not_supported_404') {
        alerts.push('<div class="alert-banner warn">当前 8083 网关暂未提供 /admin/api/quota（404），已自动回落本机估算模式。</div>');
      } else if (meta.status === 'ledger_corrupted' || meta.status === 'clock_rollback') {
        alerts.push('<div class="alert-banner bad">检测到限频账本异常或系统时钟回拨，已安全暂停远端网页额度刷新。</div>');
      }
      if ((meta.brokenQueryCount || 0) > 0) {
        alerts.push('<div class="alert-banner warn">检测到 ' + meta.brokenQueryCount + ' 个账号的 GraphQL 查询 ID 失效，已自动切换 /usage 页面解析兜底（10 分钟冷却防重打）。</div>');
      }
      alertSlot.innerHTML = alerts.join('');

      renderHero(data);

      // Sync calibration inputs when drawer is closed
      const drawer = document.getElementById('calibrationDrawer');
      if (!drawer.classList.contains('open') && data.prefs) {
        document.getElementById('in5hTok').value = data.prefs.soft5hTokensM;
        document.getElementById('in5hReq').value = data.prefs.soft5hRequests;
        document.getElementById('in7dTok').value = data.prefs.soft7dTokensM;
        document.getElementById('in7dReq').value = data.prefs.soft7dRequests;
        document.getElementById('inSec').value = data.prefs.refreshSec;
        document.getElementById('inQuotaSource').value = data.prefs.quotaSource || 'local';
      }

      // Accounts & Chart
      renderAccounts(data);
      renderTrendChart(data);

      // Gateway rate gauges
      const u = (data.usage || [])[0] || {
        inflight: 0, limit_concurrent: cfg.perIpConcurrent || 0,
        rpm: 0, limit_rpm: cfg.perIpRpm || 0,
        rph: 0, limit_rph: cfg.perIpRph || 0,
      };
      const mkRate = (label, cur, lim) => {
        const pct = lim > 0 ? Math.min(100, Math.round((cur / lim) * 100)) : 0;
        const fillCls = pct >= 90 ? 'bad' : (pct >= 70 ? 'warn' : 'accent');
        return '<div class="meter-block">' +
          '<div class="meter-row"><span class="meter-name">' + label + '</span><span class="meter-pct num">' + cur + ' / ' + (lim || '不限') + '</span></div>' +
          '<div class="meter-track sm"><div class="meter-fill ' + fillCls + '" style="--p:' + (pct / 100).toFixed(4) + '"></div></div>' +
        '</div>';
      };
      document.getElementById('rateList').innerHTML =
        mkRate('并发占用', u.inflight || 0, u.limit_concurrent || 0) +
        mkRate('每分钟（RPM）', u.rpm || 0, u.limit_rpm || 0) +
        mkRate('每小时（RPH）', u.rph || 0, u.limit_rph || 0);

      // Proxy tag & compact multi-proxy strip
      const pTag = document.getElementById('proxyHealthTag');
      const badProxy = poolItems.find((p) => p.enabled && (p.failCount >= 3 || (p.status && p.status !== 'ok' && p.status !== 'healthy')));
      if (!svc.gatewayUp) {
        pTag.className = 'tag bad';
        pTag.textContent = '状态未知';
      } else if (degradedProxies > 0 || badProxy) {
        pTag.className = 'tag warn';
        pTag.textContent = degradedProxies > 0
          ? ('代理异常 ' + degradedProxies + '/' + (enabledProxies || totalProxies))
          : ('代理计错 ' + badProxy.failCount);
      } else if (totalProxies >= 2) {
        pTag.className = 'tag ok';
        pTag.textContent = '代理池 ' + healthyProxies + '/' + totalProxies + ' 健康';
      } else {
        pTag.className = 'tag ok';
        pTag.textContent = '代理健康';
      }

      const poolStripEl = document.getElementById('proxyPoolStrip');
      if (poolStripEl) {
        if (svc.gatewayUp && poolItems.length >= 2) {
          poolStripEl.hidden = false;
          poolStripEl.innerHTML = poolItems.map((p) => {
            const isDeg = p.enabled && (p.status === 'degraded' || p.failCount >= 3);
            const cls = !p.enabled ? '' : (isDeg ? 'warn' : 'ok');
            const stText = !p.enabled ? '停用' : (isDeg ? ('异常·' + (p.failCount || 0) + '错') : '健康');
            const boundHint = Number(p.boundCount || 0) > 0 ? (' · ' + p.boundCount + '号') : '';
            const title = p.name + '：' + stText + (p.lastError ? (' · ' + p.lastError) : '');
            return '<span class="tag num ' + cls + '" title="' + esc(title) + '">' + esc(p.name) + boundHint + ' · ' + stText + '</span>';
          }).join('');
        } else {
          poolStripEl.hidden = true;
          poolStripEl.innerHTML = '';
        }
      }

      // Gateway toggle buttons
      const btnWc = document.getElementById('btnWebChannel');
      btnWc.className = 'btn sm ' + (cfg.webChannel ? 'active' : 'ghost');
      btnWc.textContent = 'WebChannel：' + (cfg.webChannel ? '开' : '关');

      const btnAd = document.getElementById('btnAutoDel');
      btnAd.className = 'btn sm ' + (cfg.autoDeleteConversation ? 'active' : 'ghost');
      btnAd.textContent = '自动删会话：' + (cfg.autoDeleteConversation ? '开' : '关');

      if (data.videoQuota) {
        renderVideoQuota(data.videoQuota);
      }

      schedulePoll(data.prefs?.refreshSec || 10);
    }

    function renderVideoQuota(vq) {
      const body = document.getElementById('videoBody');
      const items = vq.accounts || [];
      if (!items.length) {
        body.innerHTML = '<div class="empty-state">当前没有启用账号可查视频额度。</div>';
        return;
      }
      const rows = items.map((x) => {
        const ok = x.status === 'available';
        const used = Number(x.videos_last_5h ?? 0);
        const rem = Math.max(0, 8 - used);
        return '<div class="video-row">' +
          '<span>' + esc(x.label || ('#' + x.id)) + '</span>' +
          '<span class="num video-meta">' +
            '<span class="tag ' + (ok ? 'ok' : 'warn') + '">' + (ok ? '可用' : esc(x.status)) + '</span>' +
            '<span class="video-rem">约余 ' + rem + ' / 8</span>' +
          '</span>' +
        '</div>';
      }).join('');
      body.innerHTML = '<div class="video-list">' + rows + '</div>' +
        '<div class="section-sub num video-foot">上次探测 ' + fmtClock(vq.fetchedAt) + '</div>';
    }

    async function loadOverview(silent = false) {
      if (busy || document.hidden) return;
      busy = true;
      const btn = document.getElementById('btnRefresh');
      if (!silent) btn.disabled = true;
      try {
        const data = await postApi('/api/overview', { visible: !document.hidden }, 10000);
        render(data);
      } catch (err) {
        document.getElementById('alertSlot').innerHTML =
          '<div class="alert-banner bad">连接本机监控服务失败：' + esc(err.message) + '。请确认插件服务运行正常后点右上角「刷新」。</div>';
      } finally {
        busy = false;
        btn.disabled = false;
      }
    }

    function schedulePoll(sec) {
      clearTimeout(pollTimer);
      const ms = Math.max(5, Number(sec) || 10) * 1000;
      pollTimer = setTimeout(() => {
        if (!document.hidden) loadOverview(true);
        else schedulePoll(sec);
      }, ms);
    }

    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) loadOverview(true);
    });

    document.getElementById('btnRefresh').addEventListener('click', () => loadOverview(false));

    document.getElementById('btnClearSelection').addEventListener('click', () => {
      selectedAccountId = null;
      if (lastState) {
        renderHero(lastState);
        renderAccounts(lastState);
      }
    });

    document.getElementById('btnRefreshWebQuota').addEventListener('click', async (ev) => {
      const btn = ev.currentTarget;
      btn.disabled = true;
      try {
        const res = await postApi('/api/web-quota/refresh', { visible: !document.hidden }, 18000);
        if (res.skipped) {
          showToast('限频保护中（' + esc(res.reason || '稍后再试') + '）');
        } else if (res.ok) {
          showToast('网页实测额度已刷新');
        } else {
          showToast('网页额度刷新失败（' + esc(res.reason || '已退避') + '）');
        }
        await loadOverview(true);
      } catch (err) {
        showToast('刷新失败：' + err.message);
      } finally {
        btn.disabled = false;
      }
    });

    document.getElementById('btnResetWebAuth').addEventListener('click', async () => {
      try {
        await postApi('/api/web-quota/reset-auth', {});
        showToast('已解除授权停刷，将按限频重新尝试');
        await loadOverview(true);
      } catch (err) {
        showToast('操作失败：' + err.message);
      }
    });

    function setDrawerOpen(open) {
      const drawer = document.getElementById('calibrationDrawer');
      const btn = document.getElementById('btnSettings');
      drawer.classList.toggle('open', open);
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    document.getElementById('btnSettings').addEventListener('click', () => {
      const isOpen = document.getElementById('calibrationDrawer').classList.contains('open');
      setDrawerOpen(!isOpen);
    });
    document.getElementById('btnClosePrefs').addEventListener('click', () => setDrawerOpen(false));

    document.getElementById('btnResetPrefs').addEventListener('click', () => {
      document.getElementById('in5hTok').value = 60;
      document.getElementById('in5hReq').value = 600;
      document.getElementById('in7dTok').value = 350;
      document.getElementById('in7dReq').value = 3500;
      document.getElementById('inSec').value = 10;
      document.getElementById('inQuotaSource').value = 'local';
    });

    document.getElementById('btnSavePrefs').addEventListener('click', async () => {
      try {
        await postApi('/api/prefs', {
          soft5hTokensM: Number(document.getElementById('in5hTok').value),
          soft5hRequests: Number(document.getElementById('in5hReq').value),
          soft7dTokensM: Number(document.getElementById('in7dTok').value),
          soft7dRequests: Number(document.getElementById('in7dReq').value),
          refreshSec: Number(document.getElementById('inSec').value),
          quotaSource: document.getElementById('inQuotaSource').value,
        });
        setDrawerOpen(false);
        showToast('基准与数据源参数已更新');
        await loadOverview(true);
      } catch (err) {
        showToast('保存失败：' + err.message);
      }
    });

    document.querySelectorAll('button[data-filter]').forEach((btn) => {
      btn.addEventListener('click', () => {
        accountFilter = btn.dataset.filter;
        document.querySelectorAll('button[data-filter]').forEach((b) => {
          b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
        });
        if (lastState) renderAccounts(lastState);
      });
    });

    document.querySelectorAll('button[data-chart]').forEach((btn) => {
      btn.addEventListener('click', () => {
        chartMode = btn.dataset.chart;
        document.querySelectorAll('button[data-chart]').forEach((b) => {
          b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
        });
        if (lastState) renderTrendChart(lastState);
      });
    });

    document.getElementById('btnPresetNormal').addEventListener('click', async () => {
      try {
        await postApi('/api/config/patch', { perIpConcurrent: 8, perIpRpm: 30, perIpRph: 400 });
        showToast('已切换为日常档（8 / 30 / 400）');
        await loadOverview(true);
      } catch (err) {
        showToast('切换失败：' + err.message);
      }
    });

    document.getElementById('btnPresetHigh').addEventListener('click', async () => {
      try {
        await postApi('/api/config/patch', { perIpConcurrent: 16, perIpRpm: 60, perIpRph: 1200 });
        showToast('已切换为多任务档（16 / 60 / 1200）');
        await loadOverview(true);
      } catch (err) {
        showToast('切换失败：' + err.message);
      }
    });

    document.getElementById('btnResetProxy').addEventListener('click', async () => {
      try {
        const res = await postApi('/api/proxies/reset', {});
        showToast('已重置代理冷却（' + (res.resetIds?.length || 0) + ' 个）');
        await loadOverview(true);
      } catch (err) {
        showToast('重置失败：' + err.message);
      }
    });

    document.getElementById('btnWebChannel').addEventListener('click', async () => {
      if (!lastState) return;
      const next = !lastState.config?.webChannel;
      try {
        await postApi('/api/config/patch', { webChannel: next });
        showToast('WebChannel 已' + (next ? '开启' : '关闭'));
        await loadOverview(true);
      } catch (err) {
        showToast('切换失败：' + err.message);
      }
    });

    document.getElementById('btnAutoDel').addEventListener('click', async () => {
      if (!lastState) return;
      const next = !lastState.config?.autoDeleteConversation;
      try {
        await postApi('/api/config/patch', { autoDeleteConversation: next });
        showToast('自动删会话已' + (next ? '开启' : '关闭'));
        await loadOverview(true);
      } catch (err) {
        showToast('切换失败：' + err.message);
      }
    });

    document.getElementById('btnVideoQuota').addEventListener('click', async (ev) => {
      const btn = ev.currentTarget;
      btn.disabled = true;
      const labelSpan = btn.querySelector('span');
      if (labelSpan) labelSpan.textContent = '探测中…';
      try {
        const res = await postApi('/api/video-quota/refresh', {}, 35000);
        if (res.videoQuota) renderVideoQuota(res.videoQuota);
        showToast('视频 5 小时额度已更新');
      } catch (err) {
        showToast('视频探测失败：' + err.message);
      } finally {
        btn.disabled = false;
        if (labelSpan) labelSpan.textContent = '按需探测';
      }
    });

    if (typeof ResizeObserver !== 'undefined') {
      let resizeRaf = 0;
      const ro = new ResizeObserver(() => {
        if (!lastState) return;
        cancelAnimationFrame(resizeRaf);
        resizeRaf = requestAnimationFrame(() => renderTrendChart(lastState));
      });
      ro.observe(document.getElementById('trendSvg'));
    }

    loadOverview(false);`;

export function renderMonitorClientScript() {
  return MONITOR_CLIENT_SCRIPT;
}
