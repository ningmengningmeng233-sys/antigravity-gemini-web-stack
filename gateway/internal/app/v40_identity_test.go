package app

import (
	"bufio"
	"context"
	"crypto/tls"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	tls_client "github.com/bogdanfinn/tls-client"
)

func resetV40IdentityPool(t *testing.T) {
	t.Helper()
	getDB()
	savedCfg := cfg
	savedRT := rtCfg()
	savedLease := extSyncLeaseMin()

	_, _ = getDB().Exec(`DELETE FROM proxies`)
	_, _ = getDB().Exec(`DELETE FROM accounts`)
	_, _ = getDB().Exec(`DELETE FROM kv WHERE k LIKE 'ext_sync_ts:%' OR k IN ('strict_model_cooldowns','ext_sync_lease_min')`)
	loadProxies()

	downgradeMu.Lock()
	downgradeUntil = map[downgradeKey]time.Time{}
	downgradeMu.Unlock()

	extSyncMu.Lock()
	extSyncAtCache = map[int64]time.Time{}
	extSyncLoaded = map[int64]bool{}
	extSyncMu.Unlock()

	_ = setExtSyncLeaseMin(defaultExtSyncLeaseMin, false)

	t.Cleanup(func() {
		_, _ = getDB().Exec(`DELETE FROM proxies`)
		_, _ = getDB().Exec(`DELETE FROM accounts`)
		_, _ = getDB().Exec(`DELETE FROM kv WHERE k LIKE 'ext_sync_ts:%' OR k IN ('strict_model_cooldowns','ext_sync_lease_min')`)
		loadProxies()

		downgradeMu.Lock()
		downgradeUntil = map[downgradeKey]time.Time{}
		downgradeMu.Unlock()

		extSyncMu.Lock()
		extSyncAtCache = map[int64]time.Time{}
		extSyncLoaded = map[int64]bool{}
		extSyncMu.Unlock()

		slotsMu.Lock()
		slots = map[int64]*ipSlot{}
		slotsMu.Unlock()

		cfg = savedCfg
		rtMu.Lock()
		rtVal = savedRT
		rtMu.Unlock()
		_ = setExtSyncLeaseMin(savedLease, false)
	})
}

func addV40Account(t *testing.T, idx int) CookieAccount {
	t.Helper()
	cookie := fmt.Sprintf("SID=sid_%d; HSID=h_%d; SSID=ss_%d; APISID=ap_%d; SAPISID=sap_%d; __Secure-1PSID=psid_%d; __Secure-1PSIDTS=ts_%d; OSID=os_%d",
		idx, idx, idx, idx, idx, idx, idx, idx)
	id, err := accountAdd(fmt.Sprintf("v40-acct-%d", idx), cookie, "")
	if err != nil {
		t.Fatalf("accountAdd #%d: %v", idx, err)
	}
	t.Cleanup(func() {
		forgetSessionProof(id)
		psidtsMu.Lock()
		delete(psidtsLastAt, id)
		psidtsMu.Unlock()
		sidccMu.Lock()
		delete(sidccResumeAt, id)
		sidccMu.Unlock()
	})
	a := accountByID(id)
	if a == nil {
		t.Fatalf("accountByID(%d) returned nil", id)
	}
	return *a
}

// 1. 验证配置了代理池时，rotateAccount / rotateDo 绝对不会回退空 proxyURL 直连本机 IP。
func TestV40IdentityRotateNeverLeaksDirectIPWhenProxyPoolConfigured(t *testing.T) {
	resetV40IdentityPool(t)

	p1, err := proxyCreate("v40-exit-1", "http://127.0.0.1:19401", 1)
	if err != nil {
		t.Fatal(err)
	}
	p2, err := proxyCreate("v40-exit-2", "http://127.0.0.1:19402", 1)
	if err != nil {
		t.Fatal(err)
	}

	var calls int
	var seenProxies []string
	oldTransport := rotateTransport
	rotateTransport = func(method, u string, _ map[string]string, body []byte, proxyURL string) (int, []string, []byte, error) {
		calls++
		seenProxies = append(seenProxies, proxyURL)
		if proxyURL == "" {
			t.Errorf("CRITICAL: rotateTransport called with empty proxyURL (direct IP leak!) for %s %s", method, u)
		}
		return 200, []string{"__Secure-1PSIDTS=rotated_ts; Domain=.google.com; Secure; HttpOnly"}, []byte(")]}'\n"), nil
	}
	t.Cleanup(func() { rotateTransport = oldTransport })

	// (A) strict_proxy_binding=true 且账号未绑定 (ProxyID=0) -> 必须跳过本轮保活，0 网络调用
	rtMu.Lock()
	rtVal.StrictProxyBinding = true
	rtVal.ProxyCooldownMin = 120
	rtMu.Unlock()

	acctUnbound := addV40Account(t, 1)
	if _, _, err := rotateAccount(acctUnbound); err == nil {
		t.Fatal("expected skip error when StrictProxyBinding=true and account ProxyID=0")
	}
	if calls != 0 {
		t.Fatalf("expected 0 rotateTransport calls for unbound account under strict mode, got %d", calls)
	}

	// (B) strict_proxy_binding=true 且绑定的代理已被停用 -> 必须跳过本轮保活，0 网络调用
	off := false
	if err := proxyUpdate(p1, "", "", &off, nil); err != nil {
		t.Fatal(err)
	}
	acctDisabledProxy := addV40Account(t, 2)
	bindAccountProxy(acctDisabledProxy.ID, p1)
	if _, _, err := rotateAccount(*accountByID(acctDisabledProxy.ID)); err == nil {
		t.Fatal("expected skip error when bound proxy is disabled under strict mode")
	}
	if calls != 0 {
		t.Fatalf("expected 0 rotateTransport calls when bound proxy disabled under strict mode, got %d", calls)
	}

	// (C) strict_proxy_binding=true 且绑定的代理处于熔断冷却中（落库持久化 fail_count>=5）-> 必须跳过，绝不直连也绝不跨出口漂移到 p2
	on := true
	_ = proxyUpdate(p1, "", "", &on, nil)
	for i := 0; i < proxyFailThreshold; i++ {
		recordProxyResult(p1, false, "upstream 429")
	}
	if _, _, err := rotateAccount(*accountByID(acctDisabledProxy.ID)); err == nil {
		t.Fatal("expected skip error when bound proxy is cooling under strict mode")
	}
	if calls != 0 {
		t.Fatalf("expected 0 rotateTransport calls when bound proxy cooling under strict mode, got %d", calls)
	}

	// (D) strict_proxy_binding=false 且账号未绑定、池中有健康代理 p2 -> 先自动分配并绑定 p2，再走 p2 发保活
	rtMu.Lock()
	rtVal.StrictProxyBinding = false
	rtMu.Unlock()
	if _, names, err := rotateAccount(*accountByID(acctUnbound.ID)); err != nil || len(names) == 0 {
		t.Fatalf("expected non-strict unbound account to bind healthy proxy p2 and rotate, got names=%v err=%v", names, err)
	}
	if gotBind := accountByID(acctUnbound.ID).ProxyID; gotBind != p2 {
		t.Fatalf("expected account #%d bound to healthy proxy #%d, got #%d", acctUnbound.ID, p2, gotBind)
	}
	if calls != 1 || seenProxies[0] != "http://127.0.0.1:19402" {
		t.Fatalf("expected 1 proxied rotate call via p2, got calls=%d seen=%v", calls, seenProxies)
	}

	// (E) strict_proxy_binding=false 但所有代理均不可用（p1 熔断冷却 + p2 停用） -> 必须跳过且 rotateDo 硬拦截空 proxyURL
	_ = proxyUpdate(p2, "", "", &off, nil)
	acctNoHealthy := addV40Account(t, 3)
	if _, _, err := rotateAccount(acctNoHealthy); err == nil {
		t.Fatal("expected skip error when all proxies are unavailable even with StrictProxyBinding=false")
	}
	if calls != 1 {
		t.Fatalf("expected no additional transport calls when all proxies unavailable, got %d", calls)
	}
	if _, _, _, err := rotateDo("POST", rotatePostURL, nil, []byte(rotate1PSIDTSBody), ""); err == nil {
		t.Fatal("rotateDo must hard-reject empty proxyURL whenever proxy pool is configured")
	}
}

// 2. 验证默认严格绑定配置、多代理不漂移、weight=3 vs weight=1 真实约 3 倍权重分配、检测不改绑已有 ProxyID、proxyDelete 清理快照。
func TestV40IdentityStrictProxyBindingDefaultAndWeightedAllocation(t *testing.T) {
	resetV40IdentityPool(t)

	def := defaultConfig()
	if !def.StrictProxyBinding {
		t.Fatal("defaultConfig().StrictProxyBinding must default to true")
	}
	if def.ExtSyncLeaseMin != 25 {
		t.Fatalf("defaultConfig().ExtSyncLeaseMin = %d, want 25", def.ExtSyncLeaseMin)
	}

	// 验证 /admin/api/config 对 ext_sync_lease_min (0..180) 的读写与越界拦截，且未传字段时不误清零
	rtMu.Lock()
	rtVal = RuntimeConfig{
		RetryAttempts:          3,
		RetryDelaySec:          2,
		RequestTimeout:         180,
		DefaultModel:           "gemini-3.6-flash",
		PerIPConcurrent:        50,
		PerIPRPM:               500,
		PerIPRPH:               5000,
		RetentionDays:          30,
		Impersonate:            "chrome_146",
		GeminiBL:               def.GeminiBL,
		ProxyCooldownMin:       120,
		StrictProxyBinding:     true,
		StrictModelCooldownMin: 300,
	}
	rtMu.Unlock()

	recBad := httptest.NewRecorder()
	badBody, _ := json.Marshal(map[string]any{
		"retry_attempts":     3,
		"request_timeout_sec": 180,
		"default_model":      "gemini-3.6-flash",
		"retention_days":     30,
		"impersonate":        "chrome_146",
		"gemini_bl":          def.GeminiBL,
		"ext_sync_lease_min": 181,
	})
	handleAdminConfig(recBad, httptest.NewRequest(http.MethodPut, "/admin/api/config", strings.NewReader(string(badBody))))
	if recBad.Code != 400 {
		t.Fatalf("expected 400 for ext_sync_lease_min=181, got %d %s", recBad.Code, recBad.Body.String())
	}

	okCfgMap := map[string]any{
		"retry_attempts":            3,
		"retry_delay_sec":           2,
		"request_timeout_sec":       180,
		"default_model":             "gemini-3.6-flash",
		"per_ip_concurrent":         50,
		"per_ip_rpm":                500,
		"per_ip_rph":                5000,
		"retention_days":            30,
		"impersonate":               "chrome_146",
		"gemini_bl":                 def.GeminiBL,
		"proxy_cooldown_min":        120,
		"strict_proxy_binding":      true,
		"strict_model_cooldown_min": 300,
		"ext_sync_lease_min":        40,
	}
	okBody, _ := json.Marshal(okCfgMap)
	recOK := httptest.NewRecorder()
	handleAdminConfig(recOK, httptest.NewRequest(http.MethodPut, "/admin/api/config", strings.NewReader(string(okBody))))
	if recOK.Code != 200 || extSyncLeaseMin() != 40 {
		t.Fatalf("PUT /admin/api/config failed: code=%d lease=%d body=%s", recOK.Code, extSyncLeaseMin(), recOK.Body.String())
	}
	// 模拟旧面板 PUT 未携带 ext_sync_lease_min：必须保持 40 不被零值覆盖
	delete(okCfgMap, "ext_sync_lease_min")
	omitBody, _ := json.Marshal(okCfgMap)
	recOmit := httptest.NewRecorder()
	handleAdminConfig(recOmit, httptest.NewRequest(http.MethodPut, "/admin/api/config", strings.NewReader(string(omitBody))))
	if recOmit.Code != 200 || extSyncLeaseMin() != 40 {
		t.Fatalf("PUT without ext_sync_lease_min wiped value: code=%d lease=%d", recOmit.Code, extSyncLeaseMin())
	}
	_ = setExtSyncLeaseMin(25, true)

	// 建立两条代理：pHeavy (weight=3) 与 pLight (weight=1)
	pHeavy, err := proxyCreate("heavy-w3", "http://127.0.0.1:19411", 3)
	if err != nil {
		t.Fatal(err)
	}
	pLight, err := proxyCreate("light-w1", "http://127.0.0.1:19412", 1)
	if err != nil {
		t.Fatal(err)
	}

	// (A) 严格绑定下 pickProxyPreferring 在绑定出口冷却时绝不漂移到另一条健康代理
	setProxyField(pLight, func(p *Proxy) {
		p.FailCount = proxyFailThreshold
		p.LastUsed = time.Now().Unix()
	})
	if picked, ok, reason := pickProxyPreferring(pLight); ok || reason != "cooling" {
		t.Fatalf("strict pickProxyPreferring drifted or returned wrong reason: picked=%+v ok=%v reason=%q", picked, ok, reason)
	}
	_ = proxyResetFailures(pLight)

	// (B) 未绑定轮询选择：40 次选择中 weight=3 应获得 30 次、weight=1 获得 10 次（精确 3:1）
	winCounts := map[int64]int{}
	for i := 0; i < 40; i++ {
		p, ok, err := acquireSlot(0)
		if !ok || err != nil {
			t.Fatalf("iter %d acquireSlot(0) failed: ok=%v err=%v", i, ok, err)
		}
		winCounts[p.ID]++
		releaseSlot(p.ID)
	}
	if winCounts[pHeavy] != 30 || winCounts[pLight] != 10 {
		t.Fatalf("weighted round-robin expected 30:10 (3x), got heavy=%d light=%d", winCounts[pHeavy], winCounts[pLight])
	}

	// (C) rebalance 分配：12 个启用账号按权重分配，weight=3 应分得 9 个、weight=1 分得 3 个（精确 3:1）
	var accts []CookieAccount
	for i := 1; i <= 12; i++ {
		accts = append(accts, addV40Account(t, 100+i))
	}
	rb := rebalanceAccountProxies(true)
	if rb.ProxyCounts[pHeavy] != 9 || rb.ProxyCounts[pLight] != 3 {
		t.Fatalf("weighted rebalance expected 9:3 (3x), got counts=%+v", rb.ProxyCounts)
	}

	// (D) checkAccountCookie 绝不擅自改绑已有 ProxyID（即使 StrictProxyBinding=false 且原代理满载借用了另一条出口）
	targetAcct := *accountByID(accts[0].ID)
	bindAccountProxy(targetAcct.ID, pLight)
	targetAcct.ProxyID = pLight

	rtMu.Lock()
	rtVal.StrictProxyBinding = false
	rtVal.PerIPConcurrent = 1
	rtMu.Unlock()

	// 占满 pLight，迫使非严格模式下的检测借用 pHeavy
	slotLight := getSlot(pLight)
	slotLight.mu.Lock()
	slotLight.inflight = 1
	slotLight.mu.Unlock()

	oldFetch := fetchAppTokensFn
	fetchAppTokensFn = func(cookie string, _ int, _ string) (xsrfEntry, error) {
		return xsrfEntry{token: "tok-v40", fetched: time.Now()}, nil
	}
	t.Cleanup(func() {
		fetchAppTokensFn = oldFetch
		slotLight.mu.Lock()
		slotLight.inflight = 0
		slotLight.mu.Unlock()
	})

	chk := checkAccountCookie(targetAcct)
	if !chk.OK {
		t.Fatalf("checkAccountCookie failed: %+v", chk)
	}
	if after := accountByID(targetAcct.ID); after.ProxyID != pLight {
		t.Fatalf("checkAccountCookie mutated existing ProxyID from %d to %d!", pLight, after.ProxyID)
	}

	// (E) proxyDelete 同步清理 proxyHealthSnap
	oldProbe := proxyProbeFunc
	proxyProbeFunc = func(ctx context.Context, pURL string) (int, error) { return 204, nil }
	t.Cleanup(func() { proxyProbeFunc = oldProbe })

	if _, code := checkProxyConnectivity(context.Background(), pLight, false); code != 200 {
		t.Fatalf("checkProxyConnectivity code=%d", code)
	}
	if _, ok := proxyCheckSnapshotByID(pLight); !ok {
		t.Fatal("expected proxyHealthSnap entry before delete")
	}
	if err := proxyDelete(pLight); err != nil {
		t.Fatal(err)
	}
	if _, ok := proxyCheckSnapshotByID(pLight); ok {
		t.Fatal("proxyDelete failed to purge proxyHealthSnap entry")
	}
}

// 3. 验证浏览器扩展单主控保活租约（持久化、租约期内跳过、超时自动恢复）、±30% 随机抖动与错峰、mergeSetCookie 字典序确定性。
func TestV40IdentityExtSyncLeaseJitterAndDeterministicMergeSetCookie(t *testing.T) {
	resetV40IdentityPool(t)

	baseNow := time.Unix(1790000000, 0)
	curNow := baseNow
	oldNowFn := identityNowFn
	identityNowFn = func() time.Time { return curNow }
	t.Cleanup(func() { identityNowFn = oldNowFn })

	_ = setExtSyncLeaseMin(25, true)

	// 通过 /admin/api/cookies/sync 同步账号，验证回执增量字段与 kv 持久化
	syncPayload := `{"label":"lease@example.com","authuser":0,"cookie":"SID=s1; SAPISID=sap_lease; __Secure-1PSID=psid_lease; __Secure-1PSIDTS=ts_0; OSID=os_1"}`
	w := httptest.NewRecorder()
	handleAdminCookieSync(w, httptest.NewRequest(http.MethodPost, "/admin/api/cookies/sync", strings.NewReader(syncPayload)))
	if w.Code != 200 {
		t.Fatalf("sync status=%d body=%s", w.Code, w.Body.String())
	}
	var syncResp map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &syncResp); err != nil {
		t.Fatal(err)
	}
	if syncResp["session_owner"] != "browser_lease" || int(syncResp["lease_minutes"].(float64)) != 25 {
		t.Fatalf("unexpected sync lease fields: %+v", syncResp)
	}
	acctID := int64(syncResp["id"].(float64))
	if raw := kvGet(extSyncKVKey(acctID)); raw != strconv.FormatInt(baseNow.Unix(), 10) {
		t.Fatalf("expected persisted kv ext_sync_ts=%d, got %q", baseNow.Unix(), raw)
	}

	// 清空内存缓存模拟进程重启，确认从 SQLite kv 恢复租约状态
	extSyncMu.Lock()
	extSyncAtCache = map[int64]time.Time{}
	extSyncLoaded = map[int64]bool{}
	extSyncMu.Unlock()

	rotateHits := 0
	oldTransport := rotateTransport
	rotateTransport = func(method, u string, _ map[string]string, body []byte, _ string) (int, []string, []byte, error) {
		rotateHits++
		return 200, []string{"__Secure-1PSIDTS=ts_gateway; Domain=.google.com; Secure; HttpOnly"}, []byte(")]}'\n"), nil
	}
	t.Cleanup(func() { rotateTransport = oldTransport })

	// 租约期内（+10 分钟、+24 分钟）：跳过主动 RotateCookies
	for _, mins := range []time.Duration{10 * time.Minute, 24 * time.Minute} {
		curNow = baseNow.Add(mins)
		if _, names, err := rotateAccount(*accountByID(acctID)); err != nil || len(names) != 0 {
			t.Fatalf("at +%s expected lease skip without error, got names=%v err=%v", mins, names, err)
		}
		if rotateHits != 0 {
			t.Fatalf("at +%s expected 0 RotateCookies hits during browser lease, got %d", mins, rotateHits)
		}
	}

	// 浏览器离线超过 25 分钟租约期（+26 分钟）：网关自动接管恢复保活
	curNow = baseNow.Add(26 * time.Minute)
	if _, names, err := rotateAccount(*accountByID(acctID)); err != nil || len(names) == 0 {
		t.Fatalf("at +26m expected gateway takeover rotation, got names=%v err=%v", names, err)
	}
	if rotateHits != 1 {
		t.Fatalf("expected 1 RotateCookies hit after lease expiry, got %d", rotateHits)
	}

	// 验证 scheduler ±30% 确定性抖动边界与多账号随机错峰延迟
	seq := []float64{0.0, 0.5, 1.0, 0.2, 0.8}
	seqIdx := 0
	oldRand := rotateRandFloat64
	oldSleep := rotateSleepFn
	var staggerSleeps []time.Duration
	rotateRandFloat64 = func() float64 {
		v := seq[seqIdx%len(seq)]
		seqIdx++
		return v
	}
	rotateSleepFn = func(d time.Duration) {
		staggerSleeps = append(staggerSleeps, d)
	}
	t.Cleanup(func() {
		rotateRandFloat64 = oldRand
		rotateSleepFn = oldSleep
	})

	if got := jitterRotateInterval(10 * time.Minute); got != 7*time.Minute {
		t.Fatalf("u=0.0 jitter = %s, want 7m (-30%%)", got)
	}
	if got := jitterRotateInterval(10 * time.Minute); got != 10*time.Minute {
		t.Fatalf("u=0.5 jitter = %s, want 10m (0%%)", got)
	}
	if got := jitterRotateInterval(10 * time.Minute); got != 13*time.Minute {
		t.Fatalf("u=1.0 jitter = %s, want 13m (+30%%)", got)
	}

	// 新增两个非租约账号（共 3 个启用账号均已过租约或无租约），跑一轮 rotateAllAccounts 验证账号间错峰 2 次
	_ = addV40Account(t, 201)
	_ = addV40Account(t, 202)
	_ = rotateAllAccounts()
	if len(staggerSleeps) != 2 {
		t.Fatalf("expected 2 inter-account stagger delays for 3 rotated accounts, got %v", staggerSleeps)
	}
	for i, d := range staggerSleeps {
		if d < minRotateAccountStagger || d > maxRotateAccountStagger {
			t.Fatalf("stagger[%d]=%s outside [%s, %s]", i, d, minRotateAccountStagger, maxRotateAccountStagger)
		}
	}

	// 验证 mergeSetCookie 新增多个 Cookie 键时输出 100% 字典序稳定
	const baseCookie = "SID=base; SAPISID=sap"
	setHeaders := []string{
		"__Secure-3PSIDCC=cc3; Path=/; Secure",
		"NID=nid1; Path=/",
		"__Secure-1PSIDCC=cc1; Path=/; Secure",
		"AEC=aec1; Path=/",
	}
	const wantMerged = "SID=base; SAPISID=sap; AEC=aec1; NID=nid1; __Secure-1PSIDCC=cc1; __Secure-3PSIDCC=cc3"
	for i := 0; i < 50; i++ {
		if got := mergeSetCookie(baseCookie, setHeaders); got != wantMerged {
			t.Fatalf("iter %d mergeSetCookie non-deterministic:\n got: %q\nwant: %q", i, got, wantMerged)
		}
	}
}

// 4. 验证 downgradeUntil 持久化到 SQLite kv（重启恢复 + 过期清理）、Retry-After 标准正整数头、requests.request_id 幂等迁移与落库。
func TestV40IdentityDowngradeCooldownPersistenceRetryAfterAndRequestID(t *testing.T) {
	resetV40IdentityPool(t)

	rtMu.Lock()
	rtVal.StrictModel = true
	rtVal.StrictModelCooldownMin = 120
	rtMu.Unlock()

	a1 := addV40Account(t, 301)
	argon := Models["gemini-4-argon"]

	// 写入一条有效冷却 + 注入一条已过期冷却，模拟重启加载
	markDowngraded(a1.ID, argon)
	rawBefore := kvGet(kvStrictModelCooldowns)
	if rawBefore == "" {
		t.Fatal("expected markDowngraded to persist strict_model_cooldowns in SQLite kv")
	}

	var stored []persistedDowngradeEntry
	if err := json.Unmarshal([]byte(rawBefore), &stored); err != nil {
		t.Fatal(err)
	}
	stored = append(stored, persistedDowngradeEntry{
		AccountID: 999999,
		Model:     argon.Upstream,
		UntilMs:   time.Now().Add(-10 * time.Minute).UnixMilli(),
	})
	withExpiredBytes, _ := json.Marshal(stored)
	_ = kvSet(kvStrictModelCooldowns, string(withExpiredBytes))

	// 清空内存冷却表，模拟进程重启后重新加载
	downgradeMu.Lock()
	downgradeUntil = map[downgradeKey]time.Time{}
	downgradeMu.Unlock()

	loadPersistedDowngrades()

	_, _, pickErr := pickAccountForModel(argon, nil)
	var mde *ModelDowngradedError
	if !errors.As(pickErr, &mde) || mde.RetryAfter <= 0 {
		t.Fatalf("expected persisted cooldown to block a1 after restart, got err=%v", pickErr)
	}
	downgradeMu.Lock()
	_, staleExists := downgradeUntil[downgradeKey{accountID: 999999, model: argon.Upstream}]
	downgradeMu.Unlock()
	if staleExists {
		t.Fatal("expired cooldown entry was not pruned on loadPersistedDowngrades")
	}
	if strings.Contains(kvGet(kvStrictModelCooldowns), "999999") {
		t.Fatal("expired cooldown entry was not cleaned from persisted kv JSON")
	}

	// 验证 writeModelDowngraded 在全池冷却及末次尝试 (RetryAfter=0) 两种路径均输出 >=1 的标准整数 Retry-After 头
	for _, tc := range []struct {
		name string
		err  *ModelDowngradedError
	}{
		{"pool-cooldown", mde},
		{"last-attempt-zero-duration", &ModelDowngradedError{Requested: argon.Upstream, Reported: "3.5 Flash-Lite", AccountID: a1.ID, RetryAfter: 0}},
		{"subsecond-duration", &ModelDowngradedError{Requested: "Unknown", Reported: "Lite", AccountID: a1.ID, RetryAfter: 150 * time.Millisecond}},
	} {
		rec := httptest.NewRecorder()
		writeModelDowngraded(rec, tc.err)
		if rec.Code != 429 {
			t.Fatalf("%s: status=%d, want 429", tc.name, rec.Code)
		}
		ra := rec.Header().Get("Retry-After")
		sec, convErr := strconv.Atoi(ra)
		if convErr != nil || sec < 1 {
			t.Fatalf("%s: invalid Retry-After header %q (err=%v)", tc.name, ra, convErr)
		}
		var body map[string]map[string]string
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || body["error"]["code"] != "model_downgraded" {
			t.Fatalf("%s: unexpected JSON error shape: %s", tc.name, rec.Body.String())
		}
	}

	// 验证 requests.request_id 幂等迁移与 recordRequestWithID 落库 + /admin/api/requests 查询
	const traceID = "req-v40-identity-0001"
	recordRequestWithID(RequestRecord{
		Endpoint: "chat.completions",
		Model:    "gemini-3.6-flash",
		Prompt:   "hello v40",
		Response: "world v40",
		Result:   &StreamResult{AccountID: a1.ID, AccountLabel: a1.Label, TotalMs: 42, TTFBMs: 12, UpstreamModel: "3.6 Flash"},
		Status:   200,
		Stream:   true,
	}, traceID)

	deadline := time.Now().Add(3 * time.Second)
	found := false
	for time.Now().Before(deadline) {
		var gotModel string
		var gotStatus int
		if err := getDB().QueryRow(`SELECT model, status FROM requests WHERE request_id=?`, traceID).Scan(&gotModel, &gotStatus); err == nil {
			if gotModel != "gemini-3.6-flash" || gotStatus != 200 {
				t.Fatalf("unexpected row for request_id=%s: model=%s status=%d", traceID, gotModel, gotStatus)
			}
			found = true
			break
		}
		time.Sleep(15 * time.Millisecond)
	}
	if !found {
		t.Fatalf("recordRequestWithID row with request_id=%q did not land in SQLite", traceID)
	}

	adminRec := httptest.NewRecorder()
	handleAdminRequests(adminRec, httptest.NewRequest(http.MethodGet, "/admin/api/requests?limit=5", nil))
	if adminRec.Code != 200 || !strings.Contains(adminRec.Body.String(), traceID) {
		t.Fatalf("GET /admin/api/requests missing request_id %q: %d %s", traceID, adminRec.Code, adminRec.Body.String())
	}
}

func isTLSGreaseValue(v uint16) bool {
	return (v&0x0f0f) == 0x0a0a && (v>>8) == (v&0xff)
}

// startLocalHTTPConnectProxy 启动一个真实的本机 HTTP CONNECT 隧道代理用于验证代理链路端到端 uTLS + H2。
func startLocalHTTPConnectProxy(t *testing.T, connectCount *atomic.Int64) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	srv := &http.Server{
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodConnect {
				http.Error(w, "CONNECT required", http.StatusMethodNotAllowed)
				return
			}
			connectCount.Add(1)
			upConn, err := net.DialTimeout("tcp", r.Host, 5*time.Second)
			if err != nil {
				http.Error(w, err.Error(), http.StatusBadGateway)
				return
			}
			hj, ok := w.(http.Hijacker)
			if !ok {
				_ = upConn.Close()
				http.Error(w, "hijack unsupported", http.StatusInternalServerError)
				return
			}
			clientConn, buf, err := hj.Hijack()
			if err != nil {
				_ = upConn.Close()
				return
			}
			_, _ = clientConn.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n"))
			if buf != nil && buf.Reader.Buffered() > 0 {
				pre := make([]byte, buf.Reader.Buffered())
				n, _ := buf.Read(pre)
				if n > 0 {
					_, _ = upConn.Write(pre[:n])
				}
			}
			go func() {
				defer upConn.Close()
				defer clientConn.Close()
				_, _ = io.Copy(upConn, clientConn)
			}()
			go func() {
				defer clientConn.Close()
				defer upConn.Close()
				_, _ = io.Copy(clientConn, upConn)
			}()
		}),
	}
	go func() { _ = srv.Serve(ln) }()
	t.Cleanup(func() {
		_ = srv.Close()
		_ = ln.Close()
	})
	return "http://" + ln.Addr().String()
}

// startLocalSOCKS5Proxy 启动一个最小 RFC 1928 SOCKS5 CONNECT 隧道代理用于验证 SOCKS5 代理链路 uTLS + H2。
func startLocalSOCKS5Proxy(t *testing.T, socksCount *atomic.Int64) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })

	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				br := bufio.NewReader(conn)
				ver, err := br.ReadByte()
				if err != nil || ver != 0x05 {
					_ = conn.Close()
					return
				}
				nm, err := br.ReadByte()
				if err != nil {
					_ = conn.Close()
					return
				}
				if _, err := io.CopyN(io.Discard, br, int64(nm)); err != nil {
					_ = conn.Close()
					return
				}
				_, _ = conn.Write([]byte{0x05, 0x00}) // NO AUTH

				hdr := make([]byte, 4)
				if _, err := io.ReadFull(br, hdr); err != nil || hdr[1] != 0x01 {
					_ = conn.Close()
					return
				}
				var host string
				switch hdr[3] {
				case 0x01:
					ip := make([]byte, 4)
					if _, err := io.ReadFull(br, ip); err != nil {
						_ = conn.Close()
						return
					}
					host = net.IP(ip).String()
				case 0x03:
					dlen, err := br.ReadByte()
					if err != nil {
						_ = conn.Close()
						return
					}
					dom := make([]byte, int(dlen))
					if _, err := io.ReadFull(br, dom); err != nil {
						_ = conn.Close()
						return
					}
					host = string(dom)
				case 0x04:
					ip := make([]byte, 16)
					if _, err := io.ReadFull(br, ip); err != nil {
						_ = conn.Close()
						return
					}
					host = net.IP(ip).String()
				default:
					_ = conn.Close()
					return
				}
				portBuf := make([]byte, 2)
				if _, err := io.ReadFull(br, portBuf); err != nil {
					_ = conn.Close()
					return
				}
				port := strconv.Itoa(int(binary.BigEndian.Uint16(portBuf)))
				socksCount.Add(1)

				up, err := net.DialTimeout("tcp", net.JoinHostPort(host, port), 5*time.Second)
				if err != nil {
					_, _ = conn.Write([]byte{0x05, 0x05, 0x00, 0x01, 0, 0, 0, 0, 0, 0})
					_ = conn.Close()
					return
				}
				_, _ = conn.Write([]byte{0x05, 0x00, 0x00, 0x01, 127, 0, 0, 1, 0, 0})
				go func() {
					defer up.Close()
					defer conn.Close()
					_, _ = io.Copy(up, br)
				}()
				go func() {
					defer conn.Close()
					defer up.Close()
					_, _ = io.Copy(conn, up)
				}()
			}(c)
		}
	}()
	return "socks5://" + ln.Addr().String()
}

// 5. 验证代理链路（HTTP CONNECT 与 SOCKS5）真实握手出 Chrome uTLS ClientHello (含 GREASE) + ALPN HTTP/2，
//    按 (impersonate, proxyURL, timeout) 缓存复用，且流式取消毫秒级断开无泄漏。
func TestV40IdentityProxiedUTLSAndHTTP2WithStreamCancel(t *testing.T) {
	resetV40IdentityPool(t)

	clientCacheMu.Lock()
	prevExtra := tlsClientExtraOpts
	tlsClientExtraOpts = []tls_client.HttpClientOption{tls_client.WithInsecureSkipVerify()}
	clientCacheMu.Unlock()
	t.Cleanup(func() {
		clientCacheMu.Lock()
		tlsClientExtraOpts = prevExtra
		proxyTLSClientCache = map[string]tls_client.HttpClient{}
		clientCacheMu.Unlock()
	})

	rtMu.Lock()
	rtVal.Impersonate = "chrome_146"
	rtVal.FirefoxFingerprint = false
	rtVal.RequestTimeout = 15
	rtMu.Unlock()

	var helloMu sync.Mutex
	var lastSuites []uint16
	var lastALPN []string
	streamCanceled := make(chan struct{})

	upstream := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/stream" {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(200)
			_, _ = w.Write([]byte("data: chunk-1\n\n"))
			if f, ok := w.(http.Flusher); ok {
				f.Flush()
			}
			select {
			case <-r.Context().Done():
				select {
				case <-streamCanceled:
				default:
					close(streamCanceled)
				}
			case <-time.After(8 * time.Second):
			}
			return
		}
		w.Header().Set("X-Seen-Proto", r.Proto)
		w.WriteHeader(200)
		_, _ = w.Write([]byte(r.Proto))
	}))
	upstream.EnableHTTP2 = true
	upstream.StartTLS()
	origTLS := upstream.TLS.Clone()
	origGetCfg := origTLS.GetConfigForClient
	upstream.TLS.GetConfigForClient = func(chi *tls.ClientHelloInfo) (*tls.Config, error) {
		helloMu.Lock()
		lastSuites = append([]uint16(nil), chi.CipherSuites...)
		lastALPN = append([]string(nil), chi.SupportedProtos...)
		helloMu.Unlock()
		if origGetCfg != nil {
			return origGetCfg(chi)
		}
		return origTLS, nil
	}
	t.Cleanup(upstream.Close)

	var httpConnects, socksConnects atomic.Int64
	httpProxyURL := startLocalHTTPConnectProxy(t, &httpConnects)
	socksProxyURL := startLocalSOCKS5Proxy(t, &socksConnects)

	// (A) 缓存复用校验：同 (impersonate, proxyURL, timeout) 返回同一实例，任一维度变化返回新实例
	c1 := getStdlibClient(httpProxyURL)
	c2 := getStdlibClient(httpProxyURL)
	if c1 != c2 {
		t.Fatal("expected identical *http.Client for same (impersonate, proxyURL, timeout)")
	}
	cStream := getStdlibStreamClient(httpProxyURL)
	if c1 == cStream {
		t.Fatal("expected distinct *http.Client when timeout differs (15 vs 0)")
	}
	rtMu.Lock()
	rtVal.Impersonate = "firefox_147"
	rtMu.Unlock()
	cFirefox := getStdlibClient(httpProxyURL)
	if c1 == cFirefox {
		t.Fatal("expected distinct *http.Client when impersonate changes")
	}
	rtMu.Lock()
	rtVal.Impersonate = "chrome_146"
	rtMu.Unlock()

	// (B) 经 HTTP CONNECT 与 SOCKS5 两条代理隧道访问 HTTPS 上游：均应协商出 HTTP/2.0 且携带 uTLS GREASE 套件（Go 标准库 crypto/tls 绝不会发 GREASE）
	for _, tc := range []struct {
		name     string
		proxyURL string
		counter  *atomic.Int64
	}{
		{"http-connect", httpProxyURL, &httpConnects},
		{"socks5", socksProxyURL, &socksConnects},
	} {
		req, err := http.NewRequest(http.MethodGet, upstream.URL+"/fingerprint", nil)
		if err != nil {
			t.Fatal(err)
		}
		applyChromeHeaders(req)
		resp, err := getStdlibClient(tc.proxyURL).Do(req)
		if err != nil {
			t.Fatalf("%s proxy request failed: %v", tc.name, err)
		}
		body, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()

		if tc.counter.Load() == 0 {
			t.Fatalf("%s: request bypassed proxy tunnel (counter=0)", tc.name)
		}
		if resp.StatusCode != 200 || string(body) != "HTTP/2.0" || resp.Proto != "HTTP/2.0" {
			t.Fatalf("%s: expected HTTP/2.0 over proxy, got status=%d body=%q resp.Proto=%q",
				tc.name, resp.StatusCode, string(body), resp.Proto)
		}

		helloMu.Lock()
		suites := append([]uint16(nil), lastSuites...)
		alpn := append([]string(nil), lastALPN...)
		helloMu.Unlock()

		hasGrease := false
		for _, cs := range suites {
			if isTLSGreaseValue(cs) {
				hasGrease = true
				break
			}
		}
		if !hasGrease {
			t.Fatalf("%s: ClientHello lacked Chrome uTLS GREASE cipher suite (fell back to stdlib TLS!): suites=%x", tc.name, suites)
		}
		hasH2 := false
		for _, p := range alpn {
			if p == "h2" {
				hasH2 = true
				break
			}
		}
		if !hasH2 {
			t.Fatalf("%s: ClientHello ALPN missing h2: %v", tc.name, alpn)
		}
	}

	// (C) 经代理流式读取中途取消 Context：立即中断 H2 流且无 goroutine 暴涨泄漏
	baseG := runtime.NumGoroutine()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	sreq, err := http.NewRequestWithContext(ctx, http.MethodGet, upstream.URL+"/stream", nil)
	if err != nil {
		t.Fatal(err)
	}
	sresp, err := getStdlibStreamClient(httpProxyURL).Do(sreq)
	if err != nil {
		t.Fatalf("proxied stream open failed: %v", err)
	}
	buf := make([]byte, 64)
	n, err := sresp.Body.Read(buf)
	if err != nil || !strings.Contains(string(buf[:n]), "chunk-1") {
		t.Fatalf("expected first stream chunk, got n=%d err=%v data=%q", n, err, string(buf[:n]))
	}

	tCancel := time.Now()
	cancel()
	_, readErr := sresp.Body.Read(buf)
	_ = sresp.Body.Close()
	if !errors.Is(readErr, context.Canceled) {
		t.Fatalf("expected context.Canceled on aborted proxied stream read, got %v", readErr)
	}
	if elapsed := time.Since(tCancel); elapsed > time.Second {
		t.Fatalf("proxied stream cancel took too long: %s", elapsed)
	}
	select {
	case <-streamCanceled:
	case <-time.After(2 * time.Second):
		t.Fatal("upstream HTTP/2 stream did not observe cancellation")
	}

	c1.CloseIdleConnections()
	cStream.CloseIdleConnections()
	cFirefox.CloseIdleConnections()
	getStdlibClient(socksProxyURL).CloseIdleConnections()
	time.Sleep(80 * time.Millisecond)
	if afterG := runtime.NumGoroutine(); afterG > baseG+12 {
		t.Fatalf("potential goroutine leak after closing proxied TLS clients: before=%d after=%d", baseG, afterG)
	}
}
