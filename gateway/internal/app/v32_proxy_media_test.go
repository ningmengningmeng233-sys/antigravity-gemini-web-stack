package app

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func setupV32CleanPool(t *testing.T) {
	t.Helper()
	getDB()
	_, _ = getDB().Exec(`DELETE FROM proxies`)
	_, _ = getDB().Exec(`DELETE FROM accounts`)
	loadProxies()
	resetDowngrades(t)
	videoCooldownMu.Lock()
	videoCooldown = map[int64]int64{}
	videoCooldownMu.Unlock()
	inFlightMu.Lock()
	accountFlight = map[int64]int{}
	inFlightMu.Unlock()
	t.Cleanup(func() {
		_, _ = getDB().Exec(`DELETE FROM proxies`)
		_, _ = getDB().Exec(`DELETE FROM accounts`)
		loadProxies()
		videoCooldownMu.Lock()
		videoCooldown = map[int64]int64{}
		videoCooldownMu.Unlock()
		inFlightMu.Lock()
		accountFlight = map[int64]int{}
		inFlightMu.Unlock()
	})
}

func addV32Account(t *testing.T, idx int, label string) (int64, string) {
	t.Helper()
	ck := fmt.Sprintf("SID=s%d; HSID=h%d; SSID=ss%d; APISID=a%d; SAPISID=sap_v32_%d; __Secure-1PSID=psid_v32_%d; OSID=osid_v32_%d",
		idx, idx, idx, idx, idx, idx, idx)
	id, err := accountAdd(label, ck, "")
	if err != nil {
		t.Fatalf("accountAdd(%s): %v", label, err)
	}
	xsrfMu.Lock()
	xsrfCache[xsrfKey(ck, 0)] = xsrfEntry{token: "tok-v32", fetched: time.Now()}
	xsrfMu.Unlock()
	tierMu.Lock()
	tierCache[xsrfKey(ck, 0)] = tierEntry{tier: 6, fetched: time.Now(), ttl: tierTTL}
	tierMu.Unlock()
	t.Cleanup(func() {
		invalidateXSRF(ck)
		tierMu.Lock()
		delete(tierCache, xsrfKey(ck, 0))
		tierMu.Unlock()
		_ = accountDelete(id)
	})
	return id, ck
}

// 1. 账号绑定/清除 proxy_id（PUT & PATCH）、非法 proxy_id 400 拒绝，以及 GET /admin/api/cookies 只读代理摘要字段。
func TestV32AccountProxyBindingAndCookieListSummary(t *testing.T) {
	setupV32CleanPool(t)
	savedCfg := cfg
	cfg.AdminEnabled = true
	cfg.AdminToken = "v32-admin-secret-token"
	t.Cleanup(func() { cfg = savedCfg })

	p1, err := proxyCreate("exit-alpha", "http://127.0.0.1:19001", 2)
	if err != nil {
		t.Fatal(err)
	}
	p2, err := proxyCreate("exit-beta", "socks5://127.0.0.1:19002", 1)
	if err != nil {
		t.Fatal(err)
	}
	// 让 p1 产生 2 次历史失败，p2 设为停用，检验列表摘要字段精准映射
	recordProxyResult(p1, false, "transient timeout 1")
	recordProxyResult(p1, false, "transient timeout 2")
	disabled := false
	if err := proxyUpdate(p2, "", "", &disabled, nil); err != nil {
		t.Fatal(err)
	}

	a1, _ := addV32Account(t, 1, "acct-1")
	a2, _ := addV32Account(t, 2, "acct-2")
	a3, _ := addV32Account(t, 3, "acct-3")

	mux := buildHTTPMux()
	adminReq := func(method, path, body string) *httptest.ResponseRecorder {
		var reader *strings.Reader
		if body != "" {
			reader = strings.NewReader(body)
		} else {
			reader = strings.NewReader("")
		}
		req := httptest.NewRequest(method, path, reader)
		req.Header.Set("Authorization", "Bearer "+cfg.AdminToken)
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req)
		return rec
	}

	// 未鉴权访问管理接口必须 401
	unauthRec := httptest.NewRecorder()
	mux.ServeHTTP(unauthRec, httptest.NewRequest(http.MethodPut, fmt.Sprintf("/admin/api/cookies/%d", a1), strings.NewReader(`{"proxy_id":0}`)))
	if unauthRec.Code != 401 {
		t.Fatalf("expected 401 without admin token, got %d", unauthRec.Code)
	}

	// PUT 绑定 p1 到 a1，PATCH 绑定 p2 到 a2
	if rec := adminReq(http.MethodPut, fmt.Sprintf("/admin/api/cookies/%d", a1), fmt.Sprintf(`{"proxy_id":%d}`, p1)); rec.Code != 200 {
		t.Fatalf("PUT bind proxy failed: %d %s", rec.Code, rec.Body.String())
	}
	if rec := adminReq(http.MethodPatch, fmt.Sprintf("/admin/api/cookies/%d", a2), fmt.Sprintf(`{"proxy_id":%d}`, p2)); rec.Code != 200 {
		t.Fatalf("PATCH bind proxy failed: %d %s", rec.Code, rec.Body.String())
	}

	// 非法/不存在的 proxy_id 必须明确返回 400 且不改变既有绑定
	for _, badBody := range []string{`{"proxy_id":-1}`, `{"proxy_id":999999}`, `{"proxy_id":"not-int"}`} {
		rec := adminReq(http.MethodPut, fmt.Sprintf("/admin/api/cookies/%d", a1), badBody)
		if rec.Code != 400 {
			t.Fatalf("expected 400 for body %s, got %d: %s", badBody, rec.Code, rec.Body.String())
		}
		if cur := accountByID(a1); cur == nil || cur.ProxyID != p1 {
			t.Fatalf("invalid proxy_id altered existing binding: %+v", cur)
		}
	}

	// POST 新增账号携带不存在的 proxy_id 也必须返回 400
	badPost := `{"label":"bad-acct","cookie":"SID=s; SAPISID=sap_bad; __Secure-1PSID=p; OSID=o","proxy_id":888888}`
	if rec := adminReq(http.MethodPost, "/admin/api/cookies", badPost); rec.Code != 400 {
		t.Fatalf("expected 400 when creating account with non-existent proxy_id, got %d: %s", rec.Code, rec.Body.String())
	}

	// 不存在的账号 ID 返回 404
	if rec := adminReq(http.MethodPut, "/admin/api/cookies/777777", `{"proxy_id":0}`); rec.Code != 404 {
		t.Fatalf("expected 404 for non-existent account, got %d", rec.Code)
	}

	// 核验 GET /admin/api/cookies 返回增量代理摘要字段且不破坏原有字段
	listRec := adminReq(http.MethodGet, "/admin/api/cookies", "")
	if listRec.Code != 200 {
		t.Fatalf("GET /admin/api/cookies: %d %s", listRec.Code, listRec.Body.String())
	}
	var listPayload struct {
		Items   []map[string]any `json:"items"`
		Total   int              `json:"total"`
		Enabled int              `json:"enabled"`
	}
	if err := json.Unmarshal(listRec.Body.Bytes(), &listPayload); err != nil {
		t.Fatal(err)
	}
	if listPayload.Total != 3 || len(listPayload.Items) != 3 {
		t.Fatalf("unexpected cookie list count: %+v", listPayload)
	}
	byID := map[int64]map[string]any{}
	for _, it := range listPayload.Items {
		id := int64(it["id"].(float64))
		byID[id] = it
		// 确保既有核心字段完整存在
		for _, legacyKey := range []string{"id", "label", "status", "health", "fail_count", "sapisid_tail", "authuser"} {
			if _, ok := it[legacyKey]; !ok {
				t.Fatalf("legacy field %q missing in item: %+v", legacyKey, it)
			}
		}
	}
	// a1 -> p1 (enabled=true, fail_count=2)
	if int64(byID[a1]["proxy_id"].(float64)) != p1 || byID[a1]["proxy_name"] != "exit-alpha" ||
		byID[a1]["proxy_enabled"] != true || int(byID[a1]["proxy_fail_count"].(float64)) != 2 {
		t.Fatalf("a1 proxy summary mismatch: %+v", byID[a1])
	}
	// a2 -> p2 (enabled=false, fail_count=0)
	if int64(byID[a2]["proxy_id"].(float64)) != p2 || byID[a2]["proxy_name"] != "exit-beta" ||
		byID[a2]["proxy_enabled"] != false || int(byID[a2]["proxy_fail_count"].(float64)) != 0 {
		t.Fatalf("a2 proxy summary mismatch: %+v", byID[a2])
	}
	// a3 -> unbound (proxy_id=0, proxy_name="", proxy_enabled=false, proxy_fail_count=0)
	if int64(byID[a3]["proxy_id"].(float64)) != 0 || byID[a3]["proxy_name"] != "" ||
		byID[a3]["proxy_enabled"] != false || int(byID[a3]["proxy_fail_count"].(float64)) != 0 {
		t.Fatalf("a3 unbound proxy summary mismatch: %+v", byID[a3])
	}

	// PUT proxy_id=0 清除绑定
	if rec := adminReq(http.MethodPut, fmt.Sprintf("/admin/api/cookies/%d", a1), `{"proxy_id":0}`); rec.Code != 200 {
		t.Fatalf("PUT clear proxy failed: %d %s", rec.Code, rec.Body.String())
	}
	if cur := accountByID(a1); cur == nil || cur.ProxyID != 0 {
		t.Fatalf("expected proxy_id cleared to 0, got %+v", cur)
	}
}

// 2. POST /admin/api/proxies/{id}/check：连通成功、超时中止、内存健康快照更新与 fail_count 保护/显式 reset_on_ok。
func TestV32ProxyCheckConnectivityAndTimeout(t *testing.T) {
	setupV32CleanPool(t)
	savedCfg := cfg
	cfg.AdminEnabled = true
	cfg.AdminToken = "v32-check-token"
	oldProbe := proxyProbeFunc
	oldTimeout := proxyCheckTimeout
	t.Cleanup(func() {
		cfg = savedCfg
		proxyProbeFunc = oldProbe
		proxyCheckTimeout = oldTimeout
	})

	pid, err := proxyCreate("probe-node", "http://127.0.0.1:19100", 1)
	if err != nil {
		t.Fatal(err)
	}
	recordProxyResult(pid, false, "historical error")
	recordProxyResult(pid, false, "historical error 2")

	mux := buildHTTPMux()
	callCheck := func(path, body, token string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, req)
		return rec
	}

	// 未鉴权必须被 requireAuth 拦下返回 401
	if rec := callCheck(fmt.Sprintf("/admin/api/proxies/%d/check", pid), "", ""); rec.Code != 401 {
		t.Fatalf("expected 401 without auth, got %d", rec.Code)
	}
	// 不存在的代理 ID 返回 404
	if rec := callCheck("/admin/api/proxies/999111/check", "", cfg.AdminToken); rec.Code != 404 {
		t.Fatalf("expected 404 for unknown proxy, got %d", rec.Code)
	}

	// Case A: 探测连通成功（204），默认不破坏已有 fail_count(=2)，更新内存快照并给出建议
	var seenProxyURL string
	proxyProbeFunc = func(ctx context.Context, pURL string) (int, error) {
		seenProxyURL = pURL
		time.Sleep(5 * time.Millisecond)
		return http.StatusNoContent, nil
	}
	rec := callCheck(fmt.Sprintf("/admin/api/proxies/%d/check", pid), "", cfg.AdminToken)
	if rec.Code != 200 {
		t.Fatalf("check failed: %d %s", rec.Code, rec.Body.String())
	}
	var chk ProxyCheckResult
	if err := json.Unmarshal(rec.Body.Bytes(), &chk); err != nil {
		t.Fatal(err)
	}
	if !chk.OK || chk.StatusCode != 204 || chk.Error != "" || seenProxyURL != "http://127.0.0.1:19100" {
		t.Fatalf("unexpected check result: %+v (url=%q)", chk, seenProxyURL)
	}
	if chk.FailCount != 2 || chk.ResetApplied || chk.Suggestion == "" {
		t.Fatalf("expected historical fail_count=2 preserved with suggestion, got %+v", chk)
	}
	if snap, ok := proxyCheckSnapshotByID(pid); !ok || !snap.OK || snap.StatusCode != 204 {
		t.Fatalf("memory health snapshot not updated: ok=%v snap=%+v", ok, snap)
	}

	// Case B: 显式传 reset_on_ok=true 时，探测成功清零历史 fail_count
	recReset := callCheck(fmt.Sprintf("/admin/api/proxies/%d/check", pid), `{"reset_on_ok":true}`, cfg.AdminToken)
	if recReset.Code != 200 {
		t.Fatalf("check with reset_on_ok failed: %d %s", recReset.Code, recReset.Body.String())
	}
	var chkReset ProxyCheckResult
	_ = json.Unmarshal(recReset.Body.Bytes(), &chkReset)
	if !chkReset.OK || chkReset.FailCount != 0 || !chkReset.ResetApplied || proxyFailCount(pid) != 0 {
		t.Fatalf("expected fail_count reset to 0 on reset_on_ok=true, got %+v (db/cache=%d)", chkReset, proxyFailCount(pid))
	}

	// Case C: 探测超时自动掐断，返回 ok=false 与超时错误信息，且不误增 fail_count
	proxyCheckTimeout = 35 * time.Millisecond
	proxyProbeFunc = func(ctx context.Context, pURL string) (int, error) {
		<-ctx.Done()
		return 0, ctx.Err()
	}
	recTimeout := callCheck(fmt.Sprintf("/admin/api/proxies/%d/check", pid), "", cfg.AdminToken)
	if recTimeout.Code != 200 {
		t.Fatalf("timeout check HTTP status=%d, want 200 with ok=false: %s", recTimeout.Code, recTimeout.Body.String())
	}
	var chkTimeout ProxyCheckResult
	_ = json.Unmarshal(recTimeout.Body.Bytes(), &chkTimeout)
	if chkTimeout.OK || chkTimeout.StatusCode != 0 || !strings.Contains(chkTimeout.Error, "deadline exceeded") {
		t.Fatalf("expected timeout failure payload, got %+v", chkTimeout)
	}
	if proxyFailCount(pid) != 0 {
		t.Fatalf("manual probe timeout must not increment proxy fail_count, got %d", proxyFailCount(pid))
	}
}

// 3. POST /admin/api/proxies/rebalance：按“绑定启用账号数最少 → 权重更高”均匀分配，保留停用账号不动，支持 force=true。
func TestV32ProxyRebalanceLeastAssignedAndWeight(t *testing.T) {
	setupV32CleanPool(t)
	savedCfg := cfg
	cfg.AdminEnabled = true
	cfg.AdminToken = "v32-rebalance-token"
	t.Cleanup(func() { cfg = savedCfg })

	p1, _ := proxyCreate("node-w1-a", "http://127.0.0.1:19201", 1)
	p2, _ := proxyCreate("node-w3", "http://127.0.0.1:19202", 3)
	p3, _ := proxyCreate("node-w2", "http://127.0.0.1:19203", 2)
	p4, _ := proxyCreate("node-w1-b", "http://127.0.0.1:19204", 1)
	pDisabled, _ := proxyCreate("node-off", "http://127.0.0.1:19205", 10)
	off := false
	_ = proxyUpdate(pDisabled, "", "", &off, nil)

	a1, _ := addV32Account(t, 1, "en-1")
	a2, _ := addV32Account(t, 2, "en-2")
	a3, _ := addV32Account(t, 3, "en-3")
	a4, _ := addV32Account(t, 4, "en-4")
	aOff, _ := addV32Account(t, 5, "dis-5")
	_ = accountSetStatus(aOff, "disabled")
	bindAccountProxy(aOff, p1) // 停用账号的原绑定绝不能被改动，也不得挤占启用账号的 1:1 槽位

	// a1 已预绑 p1；a2 原绑在已停用的 pDisabled 上（应被重新分配）；a3、a4 未绑定
	bindAccountProxy(a1, p1)
	bindAccountProxy(a2, pDisabled)

	mux := buildHTTPMux()
	// 未鉴权 401
	unauth := httptest.NewRecorder()
	mux.ServeHTTP(unauth, httptest.NewRequest(http.MethodPost, "/admin/api/proxies/rebalance", nil))
	if unauth.Code != 401 {
		t.Fatalf("expected 401 without token, got %d", unauth.Code)
	}

	// force=false（空 body 合法）：a1 保留 p1，a2/a3/a4 依次分到 p2(w=3)、p3(w=2)、p4(w=1)，实现 4 号 1:1 独立出口
	req := httptest.NewRequest(http.MethodPost, "/admin/api/proxies/rebalance", nil)
	req.Header.Set("Authorization", "Bearer "+cfg.AdminToken)
	rec := httptest.NewRecorder()
	mux.ServeHTTP(rec, req)
	if rec.Code != 200 {
		t.Fatalf("rebalance failed: %d %s", rec.Code, rec.Body.String())
	}
	var res ProxyRebalanceResult
	if err := json.Unmarshal(rec.Body.Bytes(), &res); err != nil {
		t.Fatal(err)
	}
	if !res.OK || res.Assigned != 3 || res.Unchanged != 1 || res.EnabledAccounts != 4 || res.EnabledProxies != 4 {
		t.Fatalf("unexpected rebalance summary: %+v", res)
	}
	seenProxies := map[int64]bool{}
	for _, aid := range []int64{a1, a2, a3, a4} {
		pid := accountByID(aid).ProxyID
		if pid == 0 || pid == pDisabled {
			t.Fatalf("account #%d assigned invalid proxy %d", aid, pid)
		}
		seenProxies[pid] = true
	}
	if len(seenProxies) != 4 || accountByID(a1).ProxyID != p1 {
		t.Fatalf("expected 4 distinct 1:1 proxies with a1 keeping p1, got seen=%v a1=%d", seenProxies, accountByID(a1).ProxyID)
	}
	// 停用账号绝不被碰
	if dis := accountByID(aOff); dis.Status != "disabled" || dis.ProxyID != p1 {
		t.Fatalf("disabled account was mutated: %+v", dis)
	}

	// 再新增第 5 个启用账号并用 force=true 全局重排：前 4 个号占满 4 个代理各 1 个后，第 5 个号必须落到权重最高的 p2(w=3)
	a5, _ := addV32Account(t, 6, "en-6")
	reqForce := httptest.NewRequest(http.MethodPost, "/admin/api/proxies/rebalance", strings.NewReader(`{"force":true}`))
	reqForce.Header.Set("Authorization", "Bearer "+cfg.AdminToken)
	recForce := httptest.NewRecorder()
	mux.ServeHTTP(recForce, reqForce)
	if recForce.Code != 200 {
		t.Fatalf("force rebalance failed: %d %s", recForce.Code, recForce.Body.String())
	}
	var resForce ProxyRebalanceResult
	_ = json.Unmarshal(recForce.Body.Bytes(), &resForce)
	if resForce.ProxyCounts[p2] != 2 || resForce.ProxyCounts[p1] != 1 || resForce.ProxyCounts[p3] != 1 || resForce.ProxyCounts[p4] != 1 {
		t.Fatalf("expected weight=3 proxy p2 to take the 5th account (count=2), got counts=%+v (a5=%d)",
			resForce.ProxyCounts, accountByID(a5).ProxyID)
	}
}

// 4. 全链路媒体 / 视频 / MCP / 对话混跑并发 inFlight 均衡、视频换号/续写单次计数与取消零泄漏。
func TestV32MediaVideoMCPInFlightAndZeroLeak(t *testing.T) {
	setupV32CleanPool(t)
	savedCfg := cfg
	savedRT := rtCfg()
	oldRoundTrip := geminiRoundTrip
	oldPoll := pollHistoryFn
	oldDL := downloadBytesFn
	oldGIFInterval := gifPollInterval
	cfg.RetryAttempts = 1
	cfg.RetryDelaySec = 0
	cfg.GeminiBLAuto = false
	cfg.AnonFirst = false
	cfg.StrictModel = true
	initRuntimeConfig()
	t.Cleanup(func() {
		cfg = savedCfg
		rtMu.Lock()
		rtVal = savedRT
		rtMu.Unlock()
		geminiRoundTrip = oldRoundTrip
		pollHistoryFn = oldPoll
		downloadBytesFn = oldDL
		gifPollInterval = oldGIFInterval
	})

	ids := make([]int64, 4)
	cookieToID := map[string]int64{}
	for i := 0; i < 4; i++ {
		id, ck := addV32Account(t, 10+i, fmt.Sprintf("media-pool-%d", i))
		ids[i] = id
		cookieToID[ck] = id
	}
	// 所有账号初始 last_used_at 相同，全靠 inFlight 实现并发分流
	_, _ = getDB().Exec(`UPDATE accounts SET last_used_at=500`)

	entered := make(chan int64, 8)
	releaseTransport := make(chan struct{})
	const fakeImgURL = "https://lh3.googleusercontent.com/gg-dl/V32_FAKE_IMG"
	downloadBytesFn = func(rawURL, cookie, proxyURL, defaultMime string, authuser int) (string, []byte, error) {
		// 最小合法 PNG 头（RGB+alpha, colorType=6）
		png := append([]byte("\x89PNG\r\n\x1a\n"), make([]byte, 24)...)
		png[25] = 6
		return "image/png", png, nil
	}

	geminiRoundTrip = func(ctx context.Context, endpoint, body string, headers map[string]string, proxyURL string, onLine func(string) error, stop *atomic.Bool) (int, []byte, int64, []string, error) {
		aid := cookieToID[headers["Cookie"]]
		entered <- aid
		<-releaseTransport
		// 若为生图请求则返回含图片占位链与 CDN 链的帧；文本请求返回 Neon 帧
		if strings.Contains(headers["Referer"], "/image") || strings.Contains(body, "draw image") {
			innerBytes, _ := json.Marshal([]any{
				nil,
				[]any{"c_img", "r_img"},
				nil,
				nil,
				[]any{[]any{"rc_img", []any{"here is image"}, []any{"http://googleusercontent.com/image_generation_content/1", fakeImgURL}}},
			})
			lineBytes, _ := json.Marshal([][]any{{"wrb.fr", nil, string(innerBytes)}})
			return 200, append(lineBytes, '\n'), 5, nil, nil
		}
		frame := makeSyntheticStreamFrame(hexFlashLite, "Neon", "", "CHAT_OK")
		if onLine != nil {
			_ = onLine(strings.TrimSuffix(frame, "\n"))
		}
		return 200, []byte(frame), 5, nil, nil
	}

	// 让 videoCall 在走真链路前也能被替换为可控阻塞桩，先测 2 路视频 + 1 路 MCP 生图 + 1 路对话 4 路异构并发
	oldVideoCall := videoCall
	t.Cleanup(func() { videoCall = oldVideoCall })
	videoCall = func(ctx context.Context, prompt string, pc promptCtx, mc ModelConfig, tools []map[string]interface{}, images []pendingUpload, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
		// 验证外层 callOnVideoAccount 已经持有了 inFlight=1，且进入 streamGenerateOnce 不会双倍加到 2
		if got := accountInFlight(mc.PinAccountID); got != 1 {
			return "", nil, nil, fmt.Errorf("expected video account #%d inFlight=1 on entry, got %d", mc.PinAccountID, got)
		}
		entered <- mc.PinAccountID
		<-releaseTransport
		if got := accountInFlight(mc.PinAccountID); got != 1 {
			return "", nil, nil, fmt.Errorf("expected video account #%d inFlight=1 while running, got %d", mc.PinAccountID, got)
		}
		return "", nil, &StreamResult{
			AccountID: mc.PinAccountID,
			ConvCID:   "c_vid", ConvRID: "r_vid", ConvRCID: "rc_vid",
			Artifacts: []MediaArtifact{{Mime: "video/mp4", Data: []byte{0, 0, 0, 0x18, 'f', 't', 'y', 'p', 'm', 'p', '4', '2'}}},
		}, nil
	}

	var wg sync.WaitGroup
	errs := make(chan error, 4)

	// 并发启动 2 路视频任务
	for v := 0; v < 2; v++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			j := &videoJob{ID: fmt.Sprintf("video_v32_%d", idx), Model: "gemini-video", Status: "queued", CreatedAt: time.Now().Unix(), Prompt: "ocean", Size: "1280x720"}
			putVideoJob(j)
			runVideoJob(j, nil)
			if j.Status != "completed" {
				errs <- fmt.Errorf("video job %d failed: %s", idx, j.Error)
			}
		}(v)
	}
	// 并发启动 1 路 MCP generate_image
	wg.Add(1)
	go func() {
		defer wg.Done()
		if _, err := mcpGenerateMediaCtx(context.Background(), "gemini-image", "draw image", nil, imageGenOptions{Aspect: "1:1"}); err != nil {
			errs <- fmt.Errorf("mcpGenerateMediaCtx: %w", err)
		}
	}()
	// 并发启动 1 路对话请求
	wg.Add(1)
	go func() {
		defer wg.Done()
		if _, _, _, err := callGemini(context.Background(), "hello", promptCtx{Latest: "hello"}, Models["gemini-4-neon"], nil, nil, nil, nil); err != nil {
			errs <- fmt.Errorf("callGemini chat: %w", err)
		}
	}()

	distinct := map[int64]bool{}
	for i := 0; i < 4; i++ {
		select {
		case aid := <-entered:
			distinct[aid] = true
		case <-time.After(3 * time.Second):
			t.Fatal("timed out waiting for 4 heterogeneous requests (2 video + 1 MCP image + 1 chat)")
		}
	}
	if len(distinct) != 4 {
		t.Fatalf("expected 4 heterogeneous requests to balance across all 4 accounts, got %v", distinct)
	}
	for _, id := range ids {
		if n := accountInFlight(id); n != 1 {
			t.Fatalf("account #%d expected inFlight=1 (no blind spot and no double count), got %d", id, n)
		}
	}

	close(releaseTransport)
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatal(err)
	}

	// 验证视频换号（首号报额度耗尽，立即释放首号 inFlight 并切换到次号）与 extend（pin > 0）零泄漏
	step := 0
	var firstAcct int64
	videoCall = func(ctx context.Context, prompt string, pc promptCtx, mc ModelConfig, tools []map[string]interface{}, images []pendingUpload, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
		step++
		if step == 1 {
			firstAcct = mc.PinAccountID
			if accountInFlight(firstAcct) != 1 {
				t.Errorf("step 1 expected inFlight=1, got %d", accountInFlight(firstAcct))
			}
			return "", nil, &StreamResult{AccountID: firstAcct}, fmt.Errorf("wrapped: %w", errVideoQuotaUsed)
		}
		if firstAcct > 0 && accountInFlight(firstAcct) != 0 {
			t.Errorf("exhausted first account #%d leaked inFlight=%d during failover", firstAcct, accountInFlight(firstAcct))
		}
		if accountInFlight(mc.PinAccountID) != 1 {
			t.Errorf("step %d expected pinned account #%d inFlight=1, got %d", step, mc.PinAccountID, accountInFlight(mc.PinAccountID))
		}
		return "", nil, &StreamResult{
			AccountID: mc.PinAccountID,
			Artifacts: []MediaArtifact{{Mime: "video/mp4", Data: []byte("mp4")}},
		}, nil
	}
	failoverJob := &videoJob{ID: "video_v32_fo", Model: "gemini-video", Status: "queued", CreatedAt: time.Now().Unix(), Prompt: "fox", Size: "1280x720"}
	putVideoJob(failoverJob)
	runVideoJob(failoverJob, nil)
	if failoverJob.Status != "completed" {
		t.Fatalf("failover video job failed: %s", failoverJob.Error)
	}
	extJob := &videoJob{ID: "video_v32_ext", Model: "gemini-video", Status: "queued", CreatedAt: time.Now().Unix(), Prompt: "continue", Size: "1280x720"}
	putVideoJob(extJob)
	runVideoJobWith(extJob, nil, ids[2], &ConvRef{CID: "c1", RID: "r1", RCID: "rc1", Turn: 1})
	if extJob.Status != "completed" {
		t.Fatalf("extend video job failed: %s", extJob.Error)
	}

	// 验证媒体 GIF 轮询中途取消 ctx 立即退出并释放 accountFlight 零泄漏
	gifPollInterval = 5 * time.Second
	pollStarted := make(chan struct{}, 1)
	geminiRoundTrip = func(ctx context.Context, endpoint, body string, headers map[string]string, proxyURL string, onLine func(string) error, stop *atomic.Bool) (int, []byte, int64, []string, error) {
		select {
		case pollStarted <- struct{}{}:
		default:
		}
		innerBytes, _ := json.Marshal([]any{
			nil,
			[]any{"c_gif_cancel", "r_gif_cancel"},
			nil,
			nil,
			[]any{[]any{"rc_g", []any{""}, []any{"正在生成GIF", []any{"video_generation"}}}},
		})
		lineBytes, _ := json.Marshal([][]any{{"wrb.fr", nil, string(innerBytes)}})
		return 200, append(lineBytes, '\n'), 5, nil, nil
	}
	// 关掉临时对话以免 GIF 提前拒收，确保真正进入 fetchGIFArtifactsCtx 的 sleepCtx
	rtMu.Lock()
	rtVal.TemporaryChat = false
	rtMu.Unlock()

	gifCtx, cancelGIF := context.WithCancel(context.Background())
	gifDone := make(chan error, 1)
	go func() {
		_, _, _, gerr := callGemini(gifCtx, "make gif", promptCtx{Latest: "make gif"}, Models["gemini-gif"], nil, nil, nil, nil)
		gifDone <- gerr
	}()
	<-pollStarted
	time.Sleep(20 * time.Millisecond)
	cancelGIF()
	select {
	case gerr := <-gifDone:
		if gerr == nil {
			t.Fatal("expected cancelled GIF polling to return error")
		}
	case <-time.After(1 * time.Second):
		t.Fatal("GIF media polling did not abort promptly on context cancellation")
	}

	// 终极零泄漏断言
	for _, id := range ids {
		if n := accountInFlight(id); n != 0 {
			t.Fatalf("account #%d leaked inFlight=%d", id, n)
		}
	}
	inFlightMu.RLock()
	left := len(accountFlight)
	inFlightMu.RUnlock()
	if left != 0 {
		t.Fatalf("expected accountFlight map empty, got %d entries", left)
	}
}

// 5. /v1/responses 与 /v1beta/models/* 全鉴权形态（Bearer 大小写 / x-api-key / x-goog-api-key / ?key=）与上下文取消透传验证。
func TestV32ResponsesAndV1BetaAuthAndCancelPropagation(t *testing.T) {
	setupV32CleanPool(t)
	savedCfg := cfg
	savedRT := rtCfg()
	savedKey := getAPIKey()
	oldRoundTrip := geminiRoundTrip
	const testKey = "sk-gemini-v32-auth-verify-0123456789"
	apiKeyRuntime.Store(testKey)
	cfg.RetryAttempts = 1
	cfg.RetryDelaySec = 0
	cfg.GeminiBLAuto = false
	cfg.AnonFirst = false
	cfg.MultiTurn = false
	initRuntimeConfig()
	t.Cleanup(func() {
		apiKeyRuntime.Store(savedKey)
		cfg = savedCfg
		rtMu.Lock()
		rtVal = savedRT
		rtMu.Unlock()
		geminiRoundTrip = oldRoundTrip
	})

	aid, _ := addV32Account(t, 99, "proto-acct")

	geminiRoundTrip = func(ctx context.Context, endpoint, body string, headers map[string]string, proxyURL string, onLine func(string) error, stop *atomic.Bool) (int, []byte, int64, []string, error) {
		frame := makeSyntheticStreamFrame(hexFlashLite, "Helium", "", "PROTO_OK")
		if onLine != nil {
			_ = onLine(strings.TrimSuffix(frame, "\n"))
		}
		return 200, []byte(frame), 5, nil, nil
	}

	mux := buildHTTPMux()

	authSetters := []struct {
		name string
		set  func(*http.Request)
	}{
		{"Bearer", func(r *http.Request) { r.Header.Set("Authorization", "Bearer "+testKey) }},
		{"bearer-lowercase", func(r *http.Request) { r.Header.Set("Authorization", "bearer "+testKey) }},
		{"x-api-key", func(r *http.Request) { r.Header.Set("x-api-key", testKey) }},
		{"x-goog-api-key", func(r *http.Request) { r.Header.Set("x-goog-api-key", testKey) }},
		{"query-key", func(r *http.Request) {
			if r.URL.RawQuery != "" {
				r.URL.RawQuery += "&key=" + testKey
			} else {
				r.URL.RawQuery = "key=" + testKey
			}
		}},
	}

	endpoints := []struct {
		method string
		target string
		body   string
		expect string
	}{
		{http.MethodPost, "/v1/responses", `{"model":"gemini-4-helium","input":"ping"}`, `"PROTO_OK"`},
		{http.MethodGet, "/v1beta/models", "", `"models/gemini-4-helium"`},
		{http.MethodPost, "/v1beta/models/gemini-4-helium:generateContent", `{"contents":[{"role":"user","parts":[{"text":"ping"}]}]}`, `"PROTO_OK"`},
		{http.MethodPost, "/v1beta/models/gemini-4-helium:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"ping"}]}]}`, `"PROTO_OK"`},
		{http.MethodPost, "/v1beta/models/gemini-4-helium:countTokens", `{"contents":[{"role":"user","parts":[{"text":"hello world"}]}]}`, `"totalTokens"`},
	}

	for _, ep := range endpoints {
		// 无鉴权 -> 401
		noAuth := httptest.NewRecorder()
		mux.ServeHTTP(noAuth, httptest.NewRequest(ep.method, ep.target, strings.NewReader(ep.body)))
		if noAuth.Code != 401 {
			t.Fatalf("%s %s without key expected 401, got %d", ep.method, ep.target, noAuth.Code)
		}
		// 错误密钥 -> 401
		badReq := httptest.NewRequest(ep.method, ep.target, strings.NewReader(ep.body))
		badReq.Header.Set("x-goog-api-key", "wrong-key")
		badRec := httptest.NewRecorder()
		mux.ServeHTTP(badRec, badReq)
		if badRec.Code != 401 {
			t.Fatalf("%s %s with wrong key expected 401, got %d", ep.method, ep.target, badRec.Code)
		}
		// 全部合法鉴权形态 -> 200
		for _, as := range authSetters {
			req := httptest.NewRequest(ep.method, ep.target, strings.NewReader(ep.body))
			as.set(req)
			rec := httptest.NewRecorder()
			mux.ServeHTTP(rec, req)
			if rec.Code != 200 || !strings.Contains(rec.Body.String(), ep.expect) {
				t.Fatalf("%s %s with %s failed: code=%d body=%s", ep.method, ep.target, as.name, rec.Code, rec.Body.String())
			}
		}
	}

	// 验证 /v1/responses 与 /v1beta/...:streamGenerateContent 在中途取消 r.Context() 时立即传播到上游并释放 inFlight
	cancelCases := []struct {
		name   string
		target string
		body   string
	}{
		{"responses-stream", "/v1/responses", `{"model":"gemini-4-helium","stream":true,"input":"cancel-resp-v32"}`},
		{"v1beta-stream-sse", "/v1beta/models/gemini-4-helium:streamGenerateContent?alt=sse", `{"contents":[{"role":"user","parts":[{"text":"cancel-v1beta-v32"}]}]}`},
	}

	for _, tc := range cancelCases {
		inUpstream := make(chan struct{})
		upstreamCancelled := make(chan error, 1)
		geminiRoundTrip = func(ctx context.Context, endpoint, body string, headers map[string]string, proxyURL string, onLine func(string) error, stop *atomic.Bool) (int, []byte, int64, []string, error) {
			close(inUpstream)
			<-ctx.Done()
			upstreamCancelled <- ctx.Err()
			return 0, nil, 0, nil, ctx.Err()
		}

		ctx, cancel := context.WithCancel(context.Background())
		req := httptest.NewRequest(http.MethodPost, tc.target, bytes.NewBufferString(tc.body)).WithContext(ctx)
		req.Header.Set("Authorization", "Bearer "+testKey)
		rec := httptest.NewRecorder()
		handlerDone := make(chan struct{})
		go func() {
			defer close(handlerDone)
			mux.ServeHTTP(rec, req)
		}()

		select {
		case <-inUpstream:
		case <-time.After(2 * time.Second):
			t.Fatalf("%s: timed out entering upstream", tc.name)
		}
		if n := accountInFlight(aid); n != 1 {
			t.Fatalf("%s: expected account inFlight=1 while streaming, got %d", tc.name, n)
		}
		cancel()

		select {
		case uerr := <-upstreamCancelled:
			if !errors.Is(uerr, context.Canceled) {
				t.Fatalf("%s: expected context.Canceled in upstream, got %v", tc.name, uerr)
			}
		case <-time.After(1 * time.Second):
			t.Fatalf("%s: upstream did not receive cancellation", tc.name)
		}
		select {
		case <-handlerDone:
		case <-time.After(1 * time.Second):
			t.Fatalf("%s: HTTP handler hung after context cancel", tc.name)
		}
		if n := accountInFlight(aid); n != 0 {
			t.Fatalf("%s: inFlight leaked after cancel: %d", tc.name, n)
		}
	}
}
