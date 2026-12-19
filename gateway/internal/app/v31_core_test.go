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

func makeSyntheticStreamFrame(hexID, modelName, reasoning, answer string) string {
	fields := make([]any, 43)
	fields[1] = []any{"c_v31", "r_v31"}
	cand := make([]any, 38)
	cand[0] = "rc_v31"
	if answer != "" {
		cand[1] = []any{answer}
	}
	if reasoning != "" {
		cand[37] = []any{[]any{reasoning}}
	}
	if answer != "" || reasoning != "" {
		fields[4] = []any{cand}
	}
	if hexID != "" || modelName != "" {
		h := hexID
		if h == "" {
			h = hexFlashLite
		}
		fields[39] = h
		fields[40] = nil
		fields[41] = nil
		fields[42] = modelName
	}
	pBytes, _ := json.Marshal(fields)
	lineBytes, _ := json.Marshal([][]any{{"wrb.fr", nil, string(pBytes)}})
	return string(lineBytes) + "\n"
}

// 1. 工具解析前先清 [cite]：覆盖开/闭围栏粘连 [cite]、单行围栏、工具名混入 [cite]、二次编码参数及保留参数内 [cite] 与嵌套代码块。
func TestV31StripCiteBeforeToolParse(t *testing.T) {
	// Case A: 开围栏行首粘连 [cite_start] + 行尾粘连 [cite: 1]，参数同时含字面量 [cite: 1] 与内层 ```bash 代码块
	fencedContentJSON := "{\"path\": \"run.sh\", \"content\": \"```bash\\ngrep '[cite: 1]' a.txt\\n```\"}"
	multiLine := "[cite_start]准备执行 [cite: 1]\n" +
		"[cite_start]```tool_call[cite: 2]\n" +
		`[cite_start]{"name": "[cite_start]write_file[cite: 1]", "arguments": [cite_start]` + fencedContentJSON + `[cite_end]}[cite: 3]` + "\n" +
		"[cite_end]```[cite: 4]\n" +
		"已完成[cite: 5]。"

	text, calls, diags := parseToolCallsDiag(multiLine)
	if len(diags) != 0 || len(calls) != 1 {
		t.Fatalf("expected 1 parsed tool call and 0 diags, got calls=%+v diags=%+v text=%q", calls, diags, text)
	}
	if calls[0].Function.Name != "write_file" {
		t.Fatalf("expected cleaned tool name write_file, got %q", calls[0].Function.Name)
	}
	var args map[string]string
	if err := json.Unmarshal([]byte(calls[0].Function.Arguments), &args); err != nil {
		t.Fatalf("unmarshal tool arguments: %v", err)
	}
	wantContent := "```bash\ngrep '[cite: 1]' a.txt\n```"
	if args["content"] != wantContent {
		t.Fatalf("in-string cite or inner fence corrupted: got %q, want %q", args["content"], wantContent)
	}
	if strings.Contains(text, "[cite") || text != "准备执行\n\n已完成。" {
		t.Fatalf("prose cite cleanup mismatch: got %q", text)
	}

	// Case B: 单行围栏 + 二次编码 arguments 字符串外层带 [cite_start] 且内部参数保留 [cite: 9]
	singleLine := `[cite_start]好的[cite: 1] ` + "```tool_call " +
		`{"name":"bash","arguments":"[cite_start]{\"command\":\"echo '[cite: 9]'\"}"}[cite: 2] ` +
		"```[cite_end]"
	text2, calls2, diags2 := parseToolCallsDiag(singleLine)
	if len(diags2) != 0 || len(calls2) != 1 || calls2[0].Function.Name != "bash" {
		t.Fatalf("single-line tool call parse failed: calls=%+v diags=%+v text=%q", calls2, diags2, text2)
	}
	var args2 map[string]string
	if err := json.Unmarshal([]byte(calls2[0].Function.Arguments), &args2); err != nil {
		t.Fatalf("unmarshal double-encoded args: %v", err)
	}
	if args2["command"] != "echo '[cite: 9]'" {
		t.Fatalf("expected in-string '[cite: 9]' preserved, got %q", args2["command"])
	}
	if text2 != "好的" {
		t.Fatalf("expected clean prose '好的', got %q", text2)
	}
}

// 2. 账号身份/套餐权限/降级错误（401/403/429/1061/ModelDowngraded）绝不连坐触发代理熔断。
func TestV31AccountErrorsNeverTripProxyCircuitBreaker(t *testing.T) {
	savedCfg := cfg
	savedRT := rtCfg()
	cfg.RetryAttempts = 2
	cfg.RetryDelaySec = 0
	cfg.GeminiBLAuto = false
	cfg.AnonFirst = false
	cfg.StrictModel = true
	cfg.FallbackDirect = false
	initRuntimeConfig()
	t.Cleanup(func() {
		cfg = savedCfg
		rtMu.Lock()
		rtVal = savedRT
		rtMu.Unlock()
		geminiRoundTrip = doGeminiRequestStop
	})

	getDB()
	_, _ = getDB().Exec(`DELETE FROM proxies`)
	_, _ = getDB().Exec(`DELETE FROM accounts`)
	resetDowngrades(t)

	cookie := "SID=s; HSID=h; SSID=ss; APISID=a; SAPISID=sap_cb; __Secure-1PSID=p_cb; OSID=o_cb"
	acctID, err := accountAdd("cb-acct", cookie, "")
	if err != nil {
		t.Fatal(err)
	}
	proxyID, err := proxyCreate("cb-healthy-proxy", "http://127.0.0.1:17890", 1)
	if err != nil {
		t.Fatal(err)
	}
	bindAccountProxy(acctID, proxyID)
	putXSRF := func() {
		xsrfMu.Lock()
		xsrfCache[xsrfKey(cookie, 0)] = xsrfEntry{token: "tok-cb", fetched: time.Now()}
		xsrfMu.Unlock()
		tierMu.Lock()
		tierCache[xsrfKey(cookie, 0)] = tierEntry{tier: 6, fetched: time.Now(), ttl: tierTTL}
		tierMu.Unlock()
	}
	putXSRF()
	t.Cleanup(func() {
		invalidateXSRF(cookie)
		tierMu.Lock()
		delete(tierCache, xsrfKey(cookie, 0))
		tierMu.Unlock()
		_ = accountDelete(acctID)
		_, _ = getDB().Exec(`DELETE FROM proxies`)
		loadProxies()
	})

	var stubStatus int
	var stubRaw []byte
	var stubErr error
	geminiRoundTrip = func(ctx context.Context, endpoint, body string, headers map[string]string, proxyURL string, onLine func(string) error, stop *atomic.Bool) (int, []byte, int64, []string, error) {
		return stubStatus, stubRaw, 5, nil, stubErr
	}

	raw1061 := []byte(")]}'\n\n" + `[["wrb.fr",null,null,null,null,[7,null,[["type.googleapis.com/assistant.boq.bard.application.BardErrorInfo",[1061,null,"Gemini isn't available for your account. (1061)"]]]]]]`)
	rawDowngraded := []byte(makeSyntheticStreamFrame(hexFlashLite, "Helium", "", "downgraded answer"))

	scenarios := []struct {
		name   string
		status int
		raw    []byte
		err    error
	}{
		{"HTTP 401 auth error", 401, []byte("Unauthorized"), nil},
		{"HTTP 403 permission error", 403, []byte("Forbidden"), nil},
		{"HTTP 429 account quota", 429, []byte(`{"error":"RESOURCE_EXHAUSTED"}`), nil},
		{"HTTP 400 bad request", 400, []byte(`{"error":"INVALID_ARGUMENT"}`), nil},
		{"BardError 1061 no gemini", 200, raw1061, nil},
		{"ModelDowngraded in body", 200, rawDowngraded, nil},
		{"ModelDowngraded error", 200, nil, &ModelDowngradedError{Requested: "4 Neon", Reported: "Helium", AccountID: acctID}},
	}

	mc := Models["gemini-4-neon"]
	for _, sc := range scenarios {
		// 确保账号始终处于启用且无冷却状态以走完请求
		_, _ = getDB().Exec(`UPDATE accounts SET status='enabled', fail_count=0 WHERE id=?`, acctID)
		downgradeMu.Lock()
		downgradeUntil = map[downgradeKey]time.Time{}
		downgradeMu.Unlock()
		putXSRF()

		stubStatus, stubRaw, stubErr = sc.status, sc.raw, sc.err
		for i := 0; i < 3; i++ {
			_, _ = getDB().Exec(`UPDATE accounts SET status='enabled', fail_count=0 WHERE id=?`, acctID)
			_, _ = streamGenerateOnce(context.Background(), "hello", promptCtx{Latest: "hello"}, mc, nil, nil, nil, nil, map[int64]bool{})
			_, _ = streamGenerateConv(context.Background(), "hello", mc, &convState{
				cookie: cookie, sapisid: "sap_cb", isLogin: true, accountID: acctID, proxyID: proxyID,
			}, nil, nil)
		}
		if fc := proxyFailCount(proxyID); fc != 0 {
			t.Fatalf("%s wrongly incremented proxy fail_count to %d", sc.name, fc)
		}
		if !proxyUsableByID(proxyID) {
			t.Fatalf("%s wrongly tripped proxy circuit breaker", sc.name)
		}
	}

	// 对照验证：Google /sorry IP 封禁必须正常计入代理 fail_count
	_, _ = getDB().Exec(`UPDATE accounts SET status='enabled', fail_count=0 WHERE id=?`, acctID)
	putXSRF()
	stubStatus, stubRaw, stubErr = 302, []byte("Redirecting to https://www.google.com/sorry/index"), nil
	_, _ = streamGenerateOnce(context.Background(), "hello", promptCtx{Latest: "hello"}, mc, nil, nil, nil, nil, map[int64]bool{})
	if fc := proxyFailCount(proxyID); fc == 0 {
		t.Fatal("expected /sorry IP block to increment proxy fail_count")
	}
}

// 3. 空闲 302 不误停 1PSIDTS 轮转：账号已有未被拒绝的有效 XSRF token 时，偶发空闲登录跳转不得停用账号或中断 1PSIDTS 轮转。
func TestV31Idle302KeepsXSRFAnd1PSIDTSRotation(t *testing.T) {
	oldFetchApp := fetchAppTokensFn
	oldFetchPage := fetchPageTokensFn
	t.Cleanup(func() {
		fetchAppTokensFn = oldFetchApp
		fetchPageTokensFn = oldFetchPage
	})

	getDB()
	_, _ = getDB().Exec(`DELETE FROM accounts`)

	cookie := "SID=s; OSID=os_idle; SAPISID=sap_idle; __Secure-1PSID=psid_idle; __Secure-1PSIDTS=ts_old"
	acct := addRotateTestAccount(t, cookie)
	key := xsrfKey(cookie, 0)
	xsrfMu.Lock()
	xsrfCache[key] = xsrfEntry{
		token:   "valid-unrejected-xsrf",
		pushID:  "push-keep-123",
		pctx:    "pctx-keep-456",
		fetched: time.Now().Add(-xsrfTTL - 5*time.Minute), // 即使已过 TTL
	}
	xsrfMu.Unlock()
	t.Cleanup(func() { invalidateXSRF(cookie) })

	login302 := appPageError(302, "https://accounts.google.com/ServiceLogin?passive=1209600", cookie)
	fetchAppTokensFn = func(string, int, string) (xsrfEntry, error) {
		return xsrfEntry{}, login302
	}
	fetchPageTokensFn = func(string, int, string) (xsrfEntry, error) {
		return xsrfEntry{}, login302
	}

	// 连续超过停用阈值触发空闲 302（覆盖 getXSRF、getUploadTokens、markXSRFFailure、checkAccountCookie）
	for i := 0; i < maxCookieAuthFailures+3; i++ {
		tok, err := getXSRF(cookie, 0, "")
		if err != nil || tok != "valid-unrejected-xsrf" {
			t.Fatalf("iter %d: getXSRF failed on idle 302: tok=%q err=%v", i, tok, err)
		}
		pushID, pctx, uerr := getUploadTokens(cookie, 0, "")
		if uerr != nil || pushID != "push-keep-123" || pctx != "pctx-keep-456" {
			t.Fatalf("iter %d: getUploadTokens failed to retain cached pushID across idle 302: pushID=%q err=%v", i, pushID, uerr)
		}
		markXSRFFailure(acct.ID, login302)
		chk := checkAccountCookie(*accountByID(acct.ID))
		if chk.Dead {
			t.Fatalf("iter %d: checkAccountCookie marked account dead while valid XSRF token exists: %+v", i, chk)
		}
	}

	cur := accountByID(acct.ID)
	if cur == nil || cur.Status != "enabled" || cur.FailCount != 0 {
		t.Fatalf("account should remain enabled with fail_count=0, got %+v", cur)
	}

	// 验证后续定时 1PSIDTS 轮转照常运行并成功更新 __Secure-1PSIDTS
	fakeUp := &fakeRotateUpstream{sentinelStatus: 200}
	useFakeRotateUpstream(t, fakeUp)
	_ = rotateAllAccounts()

	after := accountByID(acct.ID)
	if after == nil || after.Status != "enabled" || !strings.Contains(after.Cookie, "__Secure-1PSIDTS=newts") {
		t.Fatalf("expected 1PSIDTS rotation to continue and refresh cookie, got %+v", after)
	}
}

// 4. 非流式（stream=false）与流式（stream=true）单号/多号降级换号一致性（含 4 号池与早到思考帧防提前锁流）。
func TestV31StrictModelStreamAndNonStreamAccountFailover(t *testing.T) {
	savedCfg := cfg
	savedRT := rtCfg()
	cfg.RetryAttempts = 1
	cfg.RetryDelaySec = 0
	cfg.GeminiBLAuto = false
	cfg.AnonFirst = false
	cfg.StrictModel = true
	cfg.StrictModelCooldownMin = 120
	cfg.MultiTurn = false
	initRuntimeConfig()
	t.Cleanup(func() {
		cfg = savedCfg
		rtMu.Lock()
		rtVal = savedRT
		rtMu.Unlock()
		geminiRoundTrip = doGeminiRequestStop
	})

	getDB()
	_, _ = getDB().Exec(`DELETE FROM proxies`)
	_, _ = getDB().Exec(`DELETE FROM accounts`)
	resetDowngrades(t)

	// 建 4 个启用账号（模拟生产 #12~#15 4 号池）：前 3 个被静默降级为 Helium High（且先推思考帧再报模型名），第 4 个健康返回 Neon High
	acctIDs := make([]int64, 4)
	healthyCookie := ""
	for i := 0; i < 4; i++ {
		ck := fmt.Sprintf("SID=s%d; OSID=o%d; SAPISID=sap_fo_%d; __Secure-1PSID=p_fo_%d", i, i, i, i)
		id, err := accountAdd(fmt.Sprintf("pool-%d", i+1), ck, "")
		if err != nil {
			t.Fatal(err)
		}
		acctIDs[i] = id
		if i == 3 {
			healthyCookie = ck
		}
		xsrfMu.Lock()
		xsrfCache[xsrfKey(ck, 0)] = xsrfEntry{token: "tok-fo", fetched: time.Now()}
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
	}

	geminiRoundTrip = func(ctx context.Context, endpoint, body string, headers map[string]string, proxyURL string, onLine func(string) error, stop *atomic.Bool) (int, []byte, int64, []string, error) {
		isHealthy := headers["Cookie"] == healthyCookie
		var lines []string
		if !isHealthy {
			// 被降级账号：前两帧只有思考链、不含模型显示名，第三帧才报出降级名 "Helium High"
			lines = []string{
				makeSyntheticStreamFrame("", "", "WRONG_DOWNGRADED_THOUGHT_1", ""),
				makeSyntheticStreamFrame("", "", "WRONG_DOWNGRADED_THOUGHT_1_2", ""),
				makeSyntheticStreamFrame(hexFlashLite, "Helium High", "WRONG_DOWNGRADED_THOUGHT_1_2", "WRONG_ANSWER"),
			}
		} else {
			lines = []string{
				makeSyntheticStreamFrame("", "", "NEON_REAL_THOUGHT", ""),
				makeSyntheticStreamFrame(hexFlashLite, "Neon High", "NEON_REAL_THOUGHT", "NEON_REAL_ANSWER"),
			}
		}
		var full strings.Builder
		for _, l := range lines {
			full.WriteString(l)
			if onLine != nil {
				if err := onLine(strings.TrimSuffix(l, "\n")); err != nil {
					return 200, []byte(full.String()), 5, nil, err
				}
			}
		}
		return 200, []byte(full.String()), 5, nil, nil
	}

	for _, streamMode := range []bool{false, true} {
		// 重置冷却与使用时间戳，让两种模式都在完全相同的 4 号初始池上从第 1 个降级号开始试起
		downgradeMu.Lock()
		downgradeUntil = map[downgradeKey]time.Time{}
		downgradeMu.Unlock()
		_, _ = getDB().Exec(`UPDATE accounts SET last_used_at=0`)

		reqPayload, _ := json.Marshal(map[string]any{
			"model":    "gemini-4-neon-thinking",
			"stream":   streamMode,
			"messages": []map[string]any{{"role": "user", "content": "solve puzzle"}},
		})
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(reqPayload))
		rec := httptest.NewRecorder()
		handleChatCompletions(rec, req)

		if rec.Code != 200 {
			t.Fatalf("stream=%v: expected failover to 4th healthy account with HTTP 200, got %d: %s",
				streamMode, rec.Code, rec.Body.String())
		}
		respBody := rec.Body.String()
		if strings.Contains(respBody, "WRONG_DOWNGRADED_THOUGHT") || strings.Contains(respBody, "WRONG_ANSWER") {
			t.Fatalf("stream=%v: leaked downgraded account output into client response: %s", streamMode, respBody)
		}
		if !strings.Contains(respBody, "NEON_REAL_ANSWER") || !strings.Contains(respBody, "NEON_REAL_THOUGHT") {
			t.Fatalf("stream=%v: missing healthy account output: %s", streamMode, respBody)
		}
		// 前 3 个降级账号必须均已被记入冷却
		cooling, _ := coolingAccounts(Models["gemini-4-neon-thinking"])
		for i := 0; i < 3; i++ {
			if !cooling[acctIDs[i]] {
				t.Fatalf("stream=%v: downgraded account #%d was not marked cooling", streamMode, acctIDs[i])
			}
		}
		if cooling[acctIDs[3]] {
			t.Fatalf("stream=%v: healthy 4th account #%d should not be cooling", streamMode, acctIDs[3])
		}
	}
}

// 5. 动态同槽位模型改名防误杀（4.x 版本号演进 + otAQ7b 动态目录）与跨族防降级铁律。
func TestV31DynamicSlotRenameAndCrossFamilyGuardrail(t *testing.T) {
	resetModelCatalogCache()
	oldFetchCatalog := fetchModelCatalogFn
	t.Cleanup(func() {
		fetchModelCatalogFn = oldFetchCatalog
		resetModelCatalogCache()
	})

	// 5a. 静态同代号 4.x 小版本号演进放行
	if modelDowngraded(Models["gemini-4-neon"], "4.1 Neon") || modelDowngraded(Models["gemini-4-neon-thinking"], "Gemini 4.2 Neon High") {
		t.Fatal("expected 4.x Neon version bump to pass")
	}
	if modelDowngraded(Models["gemini-4-carbon"], "4.1 Carbon") || modelDowngraded(Models["gemini-4-helium"], "4.1 Helium") {
		t.Fatal("expected 4.x Carbon/Helium version bump to pass")
	}
	// Argon 思考档边界在 4.x 下仍然严格保持（普通档拒收 High 档）
	if err := validateArgonIdentity(makeSyntheticArgonFrame(hexArgon4, "4.1 Carbon", "OK"), argonDisplayNames(thinkingNormal)); err != nil {
		t.Fatalf("expected 4.1 Carbon to pass Argon normal tier: %v", err)
	}
	if err := validateArgonIdentity(makeSyntheticArgonFrame(hexArgon4, "4.1 Carbon High", "NO"), argonDisplayNames(thinkingNormal)); err == nil {
		t.Fatal("expected 4.1 Carbon High to be rejected on Argon normal tier")
	}

	// 5b. 模拟 otAQ7b 响应：合法将 Neon 槽位改名 "Krypton"、Carbon 槽位改名 "Boron"，
	// 同时故意混入恶意跨族污染项（试图把 "Helium" / "3.5 Flash-Lite" / "Fast" 塞进 Neon 槽位）检验铁律拦截！
	otPayload, _ := json.Marshal([]any{
		[]any{
			[]any{[]any{hexNeon4, hexPro31}, "Krypton", "Deeper analysis", "Krypton4p0", "Helium", "3.5 Flash-Lite", "4 Fast"},
			[]any{hexArgon4, "Boron", "Most complex work", "Boron4p0"},
		},
	})
	otLine, _ := json.Marshal([][]any{{"wrb.fr", "otAQ7b", string(otPayload), nil, nil, nil, "generic"}})
	parsed := parseModelCatalog(")]}'\n\n" + string(otLine))

	if !strings.Contains(strings.Join(parsed[hexNeon4], ","), "Krypton") {
		t.Fatalf("expected Krypton extracted for hexNeon4, got %+v", parsed[hexNeon4])
	}
	for _, forbidden := range []string{"Helium", "3.5 Flash-Lite", "4 Fast", "Deeper analysis", "Krypton4p0"} {
		for _, got := range parsed[hexNeon4] {
			if got == forbidden {
				t.Fatalf("cross-family or non-display string %q leaked into hexNeon4 catalog: %+v", forbidden, parsed[hexNeon4])
			}
		}
	}

	var catalogCalls atomic.Int32
	fetchModelCatalogFn = func(int64) (map[string][]string, bool) {
		catalogCalls.Add(1)
		return parsed, true
	}

	// 已知跨族降级（Neon -> Helium / Hydrogen / Flash / Fast）绝不查目录、100% 拦截
	for _, cross := range []string{"Helium", "Helium High", "4 Hydrogen", "Hydrogen", "3.8 Flash", "3.6 Flash", "3.5 Flash-Lite", "4 Fast", "Carbon"} {
		if !modelDowngraded(Models["gemini-4-neon"], cross) {
			t.Fatalf("CROSS-FAMILY VIOLATION: gemini-4-neon allowed %q", cross)
		}
	}
	for _, cross := range []string{"Helium", "4 Hydrogen", "Neon", "3.8 Flash", "3.5 Flash-Lite", "Fast"} {
		if !modelDowngraded(Models["gemini-4-carbon"], cross) {
			t.Fatalf("CROSS-FAMILY VIOLATION: gemini-4-carbon allowed %q", cross)
		}
	}
	if catalogCalls.Load() != 0 {
		t.Fatalf("known cross-family names should be rejected immediately without querying otAQ7b, got %d calls", catalogCalls.Load())
	}

	// otAQ7b 权威确认的新同槽位代号放行（含 Argon 身份层）+ singleflight 并发合并验证
	releaseCat := make(chan struct{})
	fetchModelCatalogFn = func(int64) (map[string][]string, bool) {
		catalogCalls.Add(1)
		<-releaseCat
		return parsed, true
	}
	var sfWG sync.WaitGroup
	sfResults := make([]bool, 6)
	for i := 0; i < 6; i++ {
		sfWG.Add(1)
		go func(idx int) {
			defer sfWG.Done()
			sfResults[idx] = modelDowngraded(Models["gemini-4-neon"], "Krypton")
		}(i)
	}
	time.Sleep(25 * time.Millisecond)
	close(releaseCat)
	sfWG.Wait()
	for i, down := range sfResults {
		if down {
			t.Fatalf("concurrent caller %d: expected Krypton not downgraded", i)
		}
	}
	if modelDowngraded(Models["gemini-4-neon-thinking"], "Krypton High") {
		t.Fatal("expected otAQ7b-confirmed same-slot rename Krypton High to pass for Neon")
	}
	if catalogCalls.Load() != 1 {
		t.Fatalf("expected singleflight to coalesce 6 concurrent callers into 1 otAQ7b fetch, got %d", catalogCalls.Load())
	}
	if modelDowngraded(Models["gemini-4-carbon"], "Boron") {
		t.Fatal("expected otAQ7b-confirmed same-slot rename Boron to pass for Carbon")
	}
	if err := validateArgonIdentity(makeSyntheticArgonFrame(hexArgon4, "Boron", "OK"), argonDisplayNames(thinkingNormal)); err != nil {
		t.Fatalf("expected Boron to pass Argon identity check via dynamic catalog: %v", err)
	}

	// 请求 Helium/Hydrogen 绝不放行未在该槽位登记的未知 Free-only 降级或旧 Flash
	for _, bad := range []string{"Freebie Lite", "Unknown Free", "3.8 Flash", "3.5 Flash-Lite"} {
		if !modelDowngraded(Models["gemini-4-helium"], bad) || !modelDowngraded(Models["gemini-4-hydrogen"], bad) {
			t.Fatalf("expected Helium/Hydrogen to reject %q", bad)
		}
	}
}

// 6. 精准冷却重置时间解析（保护上下限 + 高水位 0.90 识别 + viaSlot 代理出口路由）。
func TestV31QuotaResetBoundsAndViaSlot(t *testing.T) {
	now := time.Now().Truncate(time.Second)
	// 下限保护：已过期或过近的 reset 至少冷却 minQuotaResetCooldown
	if got := clampQuotaResetUntil(now, now.Add(-10*time.Minute)); !got.Equal(now.Add(minQuotaResetCooldown)) {
		t.Fatalf("min clamp failed: got %v, want %v", got, now.Add(minQuotaResetCooldown))
	}
	// 上限保护：异常超远时间戳封顶 maxQuotaResetCooldown
	if got := clampQuotaResetUntil(now, now.Add(30*24*time.Hour)); !got.Equal(now.Add(maxQuotaResetCooldown)) {
		t.Fatalf("max clamp failed: got %v, want %v", got, now.Add(maxQuotaResetCooldown))
	}
	// 正常区间：精确等于 reset + quotaResetMargin
	normalReset := now.Add(35 * time.Minute)
	if got := clampQuotaResetUntil(now, normalReset); !got.Equal(normalReset.Add(quotaResetMargin)) {
		t.Fatalf("normal reset altered: got %v, want %v", got, normalReset.Add(quotaResetMargin))
	}

	// 高水位（used=0.94）单桶兜底能被识别提取重置时间
	highWaterBody := `[["wrb.fr","jSf9Qc","[6,[[720,0.94,1,[[1796198677,0]],null,null,12000]],false]",null,null,null,"generic"]]`
	if rst, ok := exhaustedQuotaReset(highWaterBody); !ok || rst.Unix() != 1796198677 {
		t.Fatalf("expected 0.94 high-water bucket to report reset 1796198677, got %v ok=%v", rst, ok)
	}

	// [Major 回归] 5h 桶已用完（1796198677）+ 周桶高水位 used=0.92（1796709877，4 天后）：
	// 周桶还剩 8% 没用完，必须返回真用完的 5h 桶重置时间，绝不能取周桶锁死 24h！
	fiveHourExhaustedWeeklyHigh := `[["wrb.fr","jSf9Qc","[6,[[19353,0.92,2,[[1796709877,0]],null,null,241920],[0,1,1,[[1796198677,0]],null,null,12000]],false]",null,null,null,"generic"]]`
	if rst, ok := exhaustedQuotaReset(fiveHourExhaustedWeeklyHigh); !ok || rst.Unix() != 1796198677 {
		t.Fatalf("5h exhausted + weekly 0.92 must return 5h reset 1796198677, got %v (unix=%d) ok=%v", rst, rst.Unix(), ok)
	}

	// 两桶均未到 0.99 但均处高水位（5h 0.94 @ 1796198677 + 周 0.91 @ 1796709877）：兜底必须取最早的 5h 桶重置时间
	bothHighWater := `[["wrb.fr","jSf9Qc","[6,[[21772,0.91,2,[[1796709877,0]],null,null,241920],[720,0.94,1,[[1796198677,0]],null,null,12000]],false]",null,null,null,"generic"]]`
	if rst, ok := exhaustedQuotaReset(bothHighWater); !ok || rst.Unix() != 1796198677 {
		t.Fatalf("two high-water buckets must fallback to earliest reset 1796198677, got %v (unix=%d) ok=%v", rst, rst.Unix(), ok)
	}

	// 验证 accountQuotaReset 在账号未绑固定 ProxyID (ProxyID==0) 时经 viaSlot 走代理池出口
	getDB()
	_, _ = getDB().Exec(`DELETE FROM proxies`)
	proxyURL := "http://127.0.0.1:18899"
	pid, err := proxyCreate("quota-slot-proxy", proxyURL, 1)
	if err != nil {
		t.Fatal(err)
	}
	ck := "SID=sq; OSID=oq; SAPISID=sap_qr; __Secure-1PSID=p_qr"
	aid, err := accountAdd("qr-unbound", ck, "")
	if err != nil {
		t.Fatal(err)
	}
	xsrfMu.Lock()
	xsrfCache[xsrfKey(ck, 0)] = xsrfEntry{token: "tok-qr", fetched: time.Now()}
	xsrfMu.Unlock()
	oldFetchUsage := fetchUsageFn
	var seenProxy string
	fetchUsageFn = func(cookie, sapisid, xsrf, pURL string, authuser int) (string, error) {
		seenProxy = pURL
		return highWaterBody, nil
	}
	t.Cleanup(func() {
		fetchUsageFn = oldFetchUsage
		invalidateXSRF(ck)
		_ = accountDelete(aid)
		_ = proxyDelete(pid)
	})

	rst, ok := accountQuotaReset(aid)
	if !ok || rst.Unix() != 1796198677 {
		t.Fatalf("accountQuotaReset failed: rst=%v ok=%v", rst, ok)
	}
	if seenProxy != proxyURL {
		t.Fatalf("expected accountQuotaReset to route through proxy pool %q, got %q", proxyURL, seenProxy)
	}
}

// 7. cookie_pool least-in-flight 并发均衡选号、Pin/exclude/cooldown 兼容及 defer 零泄漏验证。
func TestV31CookiePoolLeastInFlightAndZeroLeak(t *testing.T) {
	savedCfg := cfg
	savedRT := rtCfg()
	cfg.RetryAttempts = 1
	cfg.RetryDelaySec = 0
	cfg.GeminiBLAuto = false
	cfg.AnonFirst = false
	cfg.StrictModel = true
	cfg.StrictModelCooldownMin = 120
	initRuntimeConfig()
	t.Cleanup(func() {
		cfg = savedCfg
		rtMu.Lock()
		rtVal = savedRT
		rtMu.Unlock()
		geminiRoundTrip = doGeminiRequestStop
	})

	getDB()
	_, _ = getDB().Exec(`DELETE FROM proxies`)
	_, _ = getDB().Exec(`DELETE FROM accounts`)
	resetDowngrades(t)

	ids := make([]int64, 4)
	cookies := make([]string, 4)
	for i := 0; i < 4; i++ {
		ck := fmt.Sprintf("SID=sl%d; OSID=ol%d; SAPISID=sap_lif_%d; __Secure-1PSID=p_lif_%d", i, i, i, i)
		id, err := accountAdd(fmt.Sprintf("lif-%d", i), ck, "")
		if err != nil {
			t.Fatal(err)
		}
		ids[i] = id
		cookies[i] = ck
		xsrfMu.Lock()
		xsrfCache[xsrfKey(ck, 0)] = xsrfEntry{token: "tok-lif", fetched: time.Now()}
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
	}

	// 7a. 即使 ids[3] 的 last_used_at 最新，只要 ids[0..2] 有在途请求，必须优先挑 inFlight=0 的 ids[3]
	_, _ = getDB().Exec(`UPDATE accounts SET last_used_at=100 WHERE id IN (?,?,?)`, ids[0], ids[1], ids[2])
	_, _ = getDB().Exec(`UPDATE accounts SET last_used_at=999 WHERE id=?`, ids[3])
	rel0a := acquireAccountInFlight(ids[0])
	rel0b := acquireAccountInFlight(ids[0])
	rel1 := acquireAccountInFlight(ids[1])
	rel2 := acquireAccountInFlight(ids[2])

	picked, rel3, ok := acquireCookieAccountExcept(nil)
	if !ok || picked.ID != ids[3] {
		t.Fatalf("expected least-in-flight account #%d (inFlight=0), got %+v", ids[3], picked)
	}
	if accountInFlight(ids[0]) != 2 || accountInFlight(ids[3]) != 1 {
		t.Fatalf("unexpected inFlight counts: #0=%d #3=%d", accountInFlight(ids[0]), accountInFlight(ids[3]))
	}
	// 验证 exclude 与 cooldown 不被 least-in-flight 破坏
	rel3() // 现在 ids[3] 回到 inFlight=0
	markDowngraded(ids[3], Models["gemini-4-neon"])
	picked2, relPicked2, _, err := acquireAccountForModel(Models["gemini-4-neon"], map[int64]bool{ids[1]: true})
	if err != nil || picked2 == nil || picked2.ID != ids[2] {
		t.Fatalf("expected cooling #3 and excluded #1 skipped, picking #2 (inFlight=1 < #0's 2), got %+v err=%v", picked2, err)
	}
	// 幂等双调 release 验证不会扣成负数
	relPicked2()
	relPicked2()
	rel0a()
	rel0b()
	rel1()
	rel2()
	for _, id := range ids {
		if n := accountInFlight(id); n != 0 {
			t.Fatalf("account #%d leaked inFlight=%d after release", id, n)
		}
	}
	downgradeMu.Lock()
	downgradeUntil = map[downgradeKey]time.Time{}
	downgradeMu.Unlock()

	// 7b. 4 路真实并发请求同时进入 streamGenerateWithFiles：验证 4 路各自落到不同健康账号（零撞号），且结束/取消后 100% 零泄漏
	_, _ = getDB().Exec(`UPDATE accounts SET last_used_at=?`, time.Now().Unix())
	entered := make(chan string, 4)
	unblock := make(chan struct{})
	geminiRoundTrip = func(ctx context.Context, endpoint, body string, headers map[string]string, proxyURL string, onLine func(string) error, stop *atomic.Bool) (int, []byte, int64, []string, error) {
		entered <- headers["Cookie"]
		select {
		case <-unblock:
			frame := makeSyntheticStreamFrame(hexFlashLite, "Neon", "", "CONCURRENT_OK")
			if onLine != nil {
				_ = onLine(strings.TrimSuffix(frame, "\n"))
			}
			return 200, []byte(frame), 5, nil, nil
		case <-ctx.Done():
			return 0, nil, 0, nil, ctx.Err()
		}
	}

	var wg sync.WaitGroup
	errs := make([]error, 4)
	usedAccts := make([]int64, 4)
	ctx3, cancel3 := context.WithCancel(context.Background())
	defer cancel3()
	done3 := make(chan struct{})
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			reqCtx := context.Background()
			if idx == 3 {
				reqCtx = ctx3
				defer close(done3)
			}
			mc := Models["gemini-4-neon"]
			res, rerr := streamGenerateWithFiles(reqCtx, "hi", promptCtx{Latest: "hi"}, mc, nil, nil, nil, nil)
			errs[idx] = rerr
			if res != nil {
				usedAccts[idx] = res.AccountID
			}
		}(i)
	}

	// 等待 4 路并发全部同时在飞
	seenCookies := map[string]bool{}
	for i := 0; i < 4; i++ {
		select {
		case ck := <-entered:
			seenCookies[ck] = true
		case <-time.After(3 * time.Second):
			t.Fatal("timed out waiting for 4 concurrent requests to enter transport")
		}
	}
	if len(seenCookies) != 4 {
		t.Fatalf("expected 4 concurrent requests to spread across all 4 accounts, got %d unique cookies", len(seenCookies))
	}
	for _, id := range ids {
		if n := accountInFlight(id); n != 1 {
			t.Errorf("while 4 requests in flight, expected account #%d inFlight=1, got %d", id, n)
		}
	}

	// 确定性触发第 4 路客户端取消，验证取消路径立刻释放 inFlight，其余 3 路照常完成
	cancel3()
	<-done3
	close(unblock)
	wg.Wait()

	for i := 0; i < 3; i++ {
		if errs[i] != nil {
			t.Fatalf("request %d failed: %v", i, errs[i])
		}
	}
	if !errors.Is(errs[3], context.Canceled) {
		t.Fatalf("expected request 3 to fail with context.Canceled, got %v", errs[3])
	}

	// 测试 PinAccountID 请求结束后同样零泄漏
	pinMC := Models["gemini-4-neon"]
	pinMC.PinAccountID = ids[1]
	if _, err := streamGenerateWithFiles(context.Background(), "pin", promptCtx{Latest: "pin"}, pinMC, nil, nil, nil, nil); err != nil {
		t.Fatalf("pinned request failed: %v", err)
	}

	// 终极零泄漏断言：所有账号 inFlight 全部归零，内部 map 无残留键
	for _, id := range ids {
		if n := accountInFlight(id); n != 0 {
			t.Fatalf("inFlight leak on account #%d: got %d, want 0", id, n)
		}
	}
	inFlightMu.RLock()
	mapLen := len(accountFlight)
	inFlightMu.RUnlock()
	if mapLen != 0 {
		t.Fatalf("expected accountFlight map empty after all requests done, got len=%d", mapLen)
	}
}
