package app

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func makeSyntheticArgonFrame(hexID string, modelName string, answer string) []byte {
	fields := make([]any, 43)
	if answer != "" {
		fields[4] = answer
	}
	if hexID != "" {
		fields[39] = hexID
		fields[40] = nil
		fields[41] = nil
		fields[42] = modelName
	}
	payloadBytes, _ := json.Marshal(fields)
	row := []any{"wrb.fr", "rpc1", string(payloadBytes), nil}
	rows := [][]any{row}
	lineBytes, _ := json.Marshal(rows)
	return append(lineBytes, '\n')
}

func TestArgonValidateIdentity(t *testing.T) {
	// 1. Correct hex and name passes (including upstream's hexFlashLite placeholder slot with Argon name)
	validFrame1 := makeSyntheticArgonFrame(hexArgon4, "4 Argon", "ARGON_OK")
	if err := validateArgonIdentity(validFrame1, argonDisplayNames(thinkingNormal)); err != nil {
		t.Fatalf("expected valid Argon frame to pass, got: %v", err)
	}

	validFrame2 := makeSyntheticArgonFrame(hexArgon4, "Gemini 4 Argon", "ARGON_OK")
	if err := validateArgonIdentity(validFrame2, argonDisplayNames(thinkingNormal)); err != nil {
		t.Fatalf("expected valid Gemini 4 Argon frame to pass, got: %v", err)
	}

	validPlaceholderHex := makeSyntheticArgonFrame(hexFlashLite, "4 Argon", "ARGON_OK")
	if err := validateArgonIdentity(validPlaceholderHex, argonDisplayNames(thinkingNormal)); err != nil {
		t.Fatalf("expected valid Argon frame with placeholder hex to pass, got: %v", err)
	}

	// 1b. Shortened family names without leading "4 " (2026-12-19 upstream rename) must pass
	for _, tc := range []struct {
		think int
		name  string
	}{
		{thinkingNormal, "Carbon"},
		{thinkingNormal, "Gemini Carbon"},
		{thinkingNormal, "Argon"},
		{thinkingMedium, "Carbon Medium"},
		{thinkingMedium, "Gemini Carbon Medium"},
		{thinkingMedium, "Argon Medium"},
		{thinkingExtended, "Carbon High"},
		{thinkingExtended, "Gemini Carbon High"},
		{thinkingExtended, "Argon High"},
	} {
		f := makeSyntheticArgonFrame(hexArgon4, tc.name, "CARBON_OK")
		if err := validateArgonIdentity(f, argonDisplayNames(tc.think)); err != nil {
			t.Fatalf("expected shortened Carbon/Argon name %q (think=%d) to pass, got: %v", tc.name, tc.think, err)
		}
	}
	// Cross-family shortened names must still be rejected
	for _, bad := range []string{"Neon", "Gemini Neon", "Hydrogen", "Gemini Hydrogen"} {
		f := makeSyntheticArgonFrame(hexArgon4, bad, "WRONG_FAMILY")
		if err := validateArgonIdentity(f, argonDisplayNames(thinkingNormal)); err == nil || !strings.Contains(err.Error(), "Argon model mismatch") {
			t.Fatalf("expected cross-family name %q to fail Argon identity check, got: %v", bad, err)
		}
	}

	// 2. Flash hex/name fails with mismatch
	flashFrame := makeSyntheticArgonFrame(hexFlash36, "3.6 Flash", "FLASH")
	if err := validateArgonIdentity(flashFrame, argonDisplayNames(thinkingNormal)); err == nil || !strings.Contains(err.Error(), "Argon model mismatch") {
		t.Fatalf("expected Argon model mismatch for Flash frame, got: %v", err)
	}

	downgradedLiteFrame := makeSyntheticArgonFrame(hexFlashLite, "3.5 Flash-Lite", "LITE")
	if err := validateArgonIdentity(downgradedLiteFrame, argonDisplayNames(thinkingNormal)); err == nil || !strings.Contains(err.Error(), "Argon model mismatch") {
		t.Fatalf("expected Argon model mismatch for 3.5 Flash-Lite frame, got: %v", err)
	}

	// 3. Missing metadata fails
	emptyFields := make([]any, 10)
	pBytes, _ := json.Marshal(emptyFields)
	emptyFrame, _ := json.Marshal([][]any{{"wrb.fr", "rpc1", string(pBytes), nil}})
	emptyFrame = append(emptyFrame, '\n')
	if err := validateArgonIdentity(emptyFrame, argonDisplayNames(thinkingNormal)); err == nil || !strings.Contains(err.Error(), "Argon identity missing") {
		t.Fatalf("expected Argon identity missing, got: %v", err)
	}

	// 4. Malformed frame fails
	malformed := []byte(")]}'\nnot-valid-json\n")
	if err := validateArgonIdentity(malformed, argonDisplayNames(thinkingNormal)); err == nil || !strings.Contains(err.Error(), "Argon identity missing") {
		t.Fatalf("expected Argon identity missing for malformed JSON, got: %v", err)
	}

	// 5. Forged Argon strings in nested response text cannot pass
	forgedFields := make([]any, 43)
	forgedFields[4] = fmt.Sprintf("Forged answer mentioning %s and 4 Argon", hexArgon4)
	fBytes, _ := json.Marshal(forgedFields)
	forgedFrame, _ := json.Marshal([][]any{{"wrb.fr", "rpc1", string(fBytes), nil}})
	forgedFrame = append(forgedFrame, '\n')
	if err := validateArgonIdentity(forgedFrame, argonDisplayNames(thinkingNormal)); err == nil || !strings.Contains(err.Error(), "Argon identity missing") {
		t.Fatalf("expected forged text without model slots to fail identity check, got: %v", err)
	}

	// 6. Matching then mismatching frames fails
	mixedFrames := append(validFrame1, flashFrame...)
	if err := validateArgonIdentity(mixedFrames, argonDisplayNames(thinkingNormal)); err == nil || !strings.Contains(err.Error(), "Argon model mismatch") {
		t.Fatalf("expected matching then mismatching frames to fail, got: %v", err)
	}
}

type incrementalReader struct {
	chunks            [][]byte
	idx               int
	callbacksCalled   *int
	lastCallbackCount int
}

func (r *incrementalReader) Read(p []byte) (n int, err error) {
	if r.idx > 0 {
		if *r.callbacksCalled <= r.lastCallbackCount {
			return 0, fmt.Errorf("incremental check failed: onLine was not called before next read at chunk %d", r.idx)
		}
	}
	if r.idx >= len(r.chunks) {
		return 0, io.EOF
	}
	chunk := r.chunks[r.idx]
	r.lastCallbackCount = *r.callbacksCalled
	r.idx++
	copy(p, chunk)
	return len(chunk), nil
}

type truncatedReader struct {
	delivered bool
}

func (r *truncatedReader) Read(p []byte) (n int, err error) {
	if !r.delivered {
		r.delivered = true
		copy(p, []byte("data: partial\n"))
		return 14, nil
	}
	return 0, io.ErrUnexpectedEOF
}

func TestCarbonIdentityAliases(t *testing.T) {
	cases := []struct {
		think int
		name  string
	}{
		{thinkingNormal, "4 Carbon"},
		{thinkingMedium, "4 Carbon Medium"},
		{thinkingExtended, "4 Carbon High"},
		// mode-8 request slots can intentionally disable the requested thinking tier.
		{thinkingExtended, "4 Carbon"},
		{thinkingMedium, "4 Carbon"},
	}
	for _, tc := range cases {
		frame := makeSyntheticArgonFrame(hexFlashLite, tc.name, "CARBON_OK")
		if err := validateArgonIdentity(frame, argonDisplayNames(tc.think)); err != nil {
			t.Errorf("think=%d name=%q: expected Carbon alias to pass, got %v", tc.think, tc.name, err)
		}
	}
}

func TestReadModelCheckedBody(t *testing.T) {
	argonHeader := fmt.Sprintf(`[1,null,null,null,"%s"]`, hexArgon4)
	flashHeader := fmt.Sprintf(`[1,null,null,null,"%s"]`, hexFlash36)

	// 1. Valid Argon delivers callbacks
	validFrame := makeSyntheticArgonFrame(hexArgon4, "4 Argon", "OK")
	var callbacks []string
	raw, _, err := readModelCheckedBody(bytes.NewReader(validFrame), func(line string) error {
		callbacks = append(callbacks, line)
		return nil
	}, time.Now(), 200, argonHeader)

	if err != nil {
		t.Fatalf("unexpected error for valid Argon body: %v", err)
	}
	if len(callbacks) == 0 {
		t.Fatal("expected callbacks for valid Argon body")
	}
	if !bytes.Equal(raw, validFrame) {
		t.Fatal("raw body does not match")
	}

	// 2. Mismatch/missing -> err and zero callbacks
	flashFrame := makeSyntheticArgonFrame(hexFlash36, "3.6 Flash", "OK")
	callbacks = nil
	_, _, err = readModelCheckedBody(bytes.NewReader(flashFrame), func(line string) error {
		callbacks = append(callbacks, line)
		return nil
	}, time.Now(), 200, argonHeader)

	if err == nil {
		t.Fatal("expected error on mismatched model for Argon header")
	}
	if len(callbacks) != 0 {
		t.Fatalf("expected 0 callbacks on mismatch, got %d", len(callbacks))
	}

	// 3. Non-200 Argon preserves status-body read with zero callbacks, no identity error
	errorBody := []byte(`{"error":"bad request"}` + "\n")
	callbacks = nil
	rawErr, _, err := readModelCheckedBody(bytes.NewReader(errorBody), func(line string) error {
		callbacks = append(callbacks, line)
		return nil
	}, time.Now(), 400, argonHeader)

	if err != nil {
		t.Fatalf("expected no error from readModelCheckedBody on non-200 status, got: %v", err)
	}
	if len(callbacks) != 0 {
		t.Fatalf("expected zero callbacks on non-200 status, got %d", len(callbacks))
	}
	if !bytes.Equal(rawErr, errorBody) {
		t.Fatal("expected status body to be preserved")
	}

	// 4. Ordinary model remains incremental
	callbackCount := 0
	incReader := &incrementalReader{
		chunks: [][]byte{
			[]byte("line 1\n"),
			[]byte("line 2\n"),
			[]byte("line 3\n"),
		},
		callbacksCalled: &callbackCount,
	}

	rawOrd, _, err := readModelCheckedBody(incReader, func(line string) error {
		callbackCount++
		return nil
	}, time.Now(), 200, flashHeader)

	if err != nil {
		t.Fatalf("incremental ordinary model read failed: %v", err)
	}
	if callbackCount != 3 {
		t.Fatalf("expected 3 incremental callbacks, got %d", callbackCount)
	}
	if !bytes.Equal(rawOrd, []byte("line 1\nline 2\nline 3\n")) {
		t.Fatal("raw body mismatch for ordinary model")
	}

	// 5. Truncated reader errors, no Argon callbacks
	callbacks = nil
	trunc := &truncatedReader{}
	_, _, err = readModelCheckedBody(trunc, func(line string) error {
		callbacks = append(callbacks, line)
		return nil
	}, time.Now(), 200, argonHeader)

	if !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Fatalf("expected io.ErrUnexpectedEOF, got: %v", err)
	}
	if len(callbacks) != 0 {
		t.Fatalf("expected zero callbacks on truncated read, got %d", len(callbacks))
	}
}

func TestReadModelCheckedBodyWithIdle(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte(")]}'\n"))
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	}))
	defer srv.Close()
	client := srv.Client()
	client.Timeout = 3 * time.Second
	resp, err := client.Get(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()

	callbacks := 0
	header := fmt.Sprintf(`[1,null,null,null,"%s"]`, hexArgon4)
	_, _, err = readModelCheckedBodyWithIdle(resp.Body, func(string) error {
		callbacks++
		return nil
	}, time.Now(), 200, header, 100*time.Millisecond)
	if !errors.Is(err, errIdleTimeout) {
		t.Fatalf("expected combined Argon/idle reader to report errIdleTimeout, got %v", err)
	}
	if callbacks != 0 {
		t.Fatalf("unverified Argon output must remain buffered, got %d callbacks", callbacks)
	}
}

func TestArgonModelNeedsLoginAndAvailable(t *testing.T) {
	mc, ok := Models["gemini-4-argon"]
	if !ok {
		t.Fatal("gemini-4-argon missing in Models map")
	}
	if !modelNeedsLogin(mc) {
		t.Fatal("gemini-4-argon should require login")
	}

	if _, ok := availableModels()["gemini-4-argon"]; ok {
		t.Fatal("gemini-4-argon should not be available without cookie")
	}

	withPoolCookie(t)
	if _, ok := availableModels()["gemini-4-argon"]; !ok {
		t.Fatal("gemini-4-argon should be available when pool cookie exists")
	}
}

func TestArgonIdentityByThinkTier(t *testing.T) {
	low := Models["gemini-4-argon"]
	med := Models["gemini-4-argon-thinking-medium"]
	high := Models["gemini-4-argon-thinking"]
	if low.Thinking || !high.Thinking || high.HexID != hexArgon4 || high.Mode != 8 || med.ThinkWire != thinkingMedium {
		t.Fatalf("unexpected Argon model table: low=%+v med=%+v high=%+v", low, med, high)
	}
	lowHeader := buildModelHeader(low.HexID, low.Mode, thinkingNormal, "uuid-x")
	medHeader := buildModelHeader(med.HexID, med.Mode, thinkingMedium, "uuid-x")
	highHeader := buildModelHeader(high.HexID, high.Mode, thinkingExtended, "uuid-x")

	cases := []struct {
		header, name string
		ok           bool
	}{
		{lowHeader, "4 Argon", true},
		{medHeader, "4 Argon", true},
		{medHeader, "4 Argon Medium", true},
		{highHeader, "4 Argon High", true},
		{highHeader, "Gemini 4 Argon High", true},
		{lowHeader, "4 Argon High", false},
		{medHeader, "4 Argon High", false},
		{highHeader, "4 Argon", false},
	}
	for _, c := range cases {
		frame := makeSyntheticArgonFrame(hexArgon4, c.name, "ok")
		var got []string
		_, _, err := readModelCheckedBody(bytes.NewReader(frame), func(l string) error {
			got = append(got, l)
			return nil
		}, time.Now(), 200, c.header)
		if c.ok && (err != nil || len(got) == 0) {
			t.Errorf("%q with header %s: want pass, err=%v lines=%d", c.name, c.header, err, len(got))
		}
		if !c.ok && (err == nil || !strings.Contains(err.Error(), "Argon model mismatch") || len(got) != 0) {
			t.Errorf("%q with header %s: want mismatch and no output, err=%v lines=%d", c.name, c.header, err, len(got))
		}
		if _, _, err := readModelCheckedBody(bytes.NewReader(frame), nil, time.Now(), 200, c.header); (err == nil) != c.ok {
			t.Errorf("%q non-stream with header %s: ok=%v err=%v", c.name, c.header, c.ok, err)
		}
	}
}

func TestArgonIdentityWithStrictModel(t *testing.T) {
	setStrictModel(t, true)
	low := Models["gemini-4-argon"]
	med := Models["gemini-4-argon-thinking-medium"]
	high := Models["gemini-4-argon-thinking"]

	type tc struct {
		mc             ModelConfig
		name           string
		wantPass       bool
		wantDowngraded bool
	}
	cases := []tc{
		{low, "4 Argon", true, false},
		{low, "Gemini 4 Argon", true, false},
		{med, "4 Argon", true, false},
		{med, "Gemini 4 Argon", true, false},
		{med, "4 Argon Medium", true, false},
		{med, "Gemini 4 Argon Medium", true, false},
		{high, "4 Argon High", true, false},
		{high, "Gemini 4 Argon High", true, false},
		{low, "4 Argon High", false, false},
		{low, "Gemini 4 Argon High", false, false},
		{med, "4 Argon High", false, false},
		{med, "Gemini 4 Argon High", false, false},
		{high, "4 Argon", false, false},
		{high, "Gemini 4 Argon", false, false},
		{low, "3.5 Flash-Lite", false, true},
		{low, "Gemini 3.5 Flash-Lite", false, true},
		{low, "4 Hydrogen", false, true},
		{med, "3.5 Flash-Lite", false, true},
		{high, "3.6 Flash", false, true},
	}

	for _, c := range cases {
		header := buildModelHeader(c.mc.HexID, c.mc.Mode, c.mc.thinkWire(), "uuid-x")
		frame := makeSyntheticArgonFrame(hexFlashLite, c.name, "ok")

		for _, mode := range []string{"once", "conv"} {
			strictCheck := strictLineCheck(c.mc, func() int64 { return 42 })
			var cb func(string) error
			if mode == "once" {
				lh := newLineHandler(nil, nil, nil, strictCheck)
				cb = lh.cb
			} else {
				cb = func(line string) error {
					if strictCheck != nil {
						if err := strictCheck(line); err != nil {
							return err
						}
					}
					return nil
				}
			}

			_, _, err := readModelCheckedBody(bytes.NewReader(frame), cb, time.Now(), 200, header)
			err, stop := absorbArgonIdentity(err, c.mc, 42, strictCheck != nil)

			if c.wantPass {
				if err != nil || stop {
					t.Errorf("[%s] %q (think=%d): expected pass under strict_model, got %v stop=%v", mode, c.name, c.mc.thinkWire(), err, stop)
				}
				continue
			}
			if err == nil || !stop {
				t.Errorf("[%s] %q (think=%d): identity fault must stop same-account retry, got %v stop=%v", mode, c.name, c.mc.thinkWire(), err, stop)
				continue
			}
			var mde *ModelDowngradedError
			isDowngraded := errors.As(err, &mde)
			if isDowngraded != c.wantDowngraded {
				t.Errorf("[%s] %q (think=%d): wantDowngraded=%v, got err=%T (%v)", mode, c.name, c.mc.thinkWire(), c.wantDowngraded, err, err)
			}
		}
	}
}

func TestOfflineO200kTokenizerPreserved(t *testing.T) {
	initTokenizer()
	if !tokenizerOK || tokenizer == nil {
		t.Fatal("embedded offline o200k_base tokenizer failed to initialize")
	}
	if n := countTokens("Hello, Gemini 4 Carbon! 你好，离线分词器验证。"); n <= 0 {
		t.Fatalf("unexpected token count: %d", n)
	}
}

func TestAdminCookiesBindProxyBeforeCheck(t *testing.T) {
	getDB()
	_, _ = getDB().Exec(`DELETE FROM proxies`)
	_, _ = getDB().Exec(`DELETE FROM accounts`)
	t.Cleanup(func() {
		_, _ = getDB().Exec(`DELETE FROM proxies`)
		_, _ = getDB().Exec(`DELETE FROM accounts`)
		loadProxies()
	})

	idA, err := proxyCreate("proxy-a", "http://127.0.0.1:18080", 1)
	if err != nil {
		t.Fatalf("proxyCreate A: %v", err)
	}
	idB, err := proxyCreate("proxy-b", "http://127.0.0.1:18081", 1)
	if err != nil {
		t.Fatalf("proxyCreate B: %v", err)
	}

	reqBody, _ := json.Marshal(map[string]any{
		"label":    "Magpie",
		"cookie":   "SID=s; HSID=h; SSID=ss; APISID=a; SAPISID=sap; __Secure-1PSID=p",
		"note":     "Added by Magpie",
		"proxy_id": idB,
	})
	req := httptest.NewRequest(http.MethodPost, "/admin/api/cookies", bytes.NewReader(reqBody))
	rec := httptest.NewRecorder()
	handleAdminCookies(rec, req)
	if rec.Code != 200 {
		t.Fatalf("POST /admin/api/cookies status=%d body=%s", rec.Code, rec.Body.String())
	}
	var added struct {
		ID int64 `json:"id"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &added); err != nil || added.ID <= 0 {
		t.Fatalf("unexpected response: %s", rec.Body.String())
	}

	accts := accountList()
	if len(accts) != 1 || accts[0].ProxyID != idB {
		t.Fatalf("expected account bound to proxy B (%d), got %+v (proxy A=%d)", idB, accts, idA)
	}

	picked, ok, err := acquireSlot(accts[0].ProxyID)
	if !ok || err != nil {
		t.Fatalf("acquireSlot failed: ok=%v err=%v", ok, err)
	}
	slotRelease(picked.ID)
	if picked.ID != idB {
		t.Fatalf("first check slot picked proxy %d (%s), want proxy B %d", picked.ID, picked.Name, idB)
	}
}

func TestGeneratePathsDoNotChargeProxyForArgonIdentity(t *testing.T) {
	savedCfg := cfg
	savedRT := rtCfg()
	cfg.RetryAttempts = 3
	cfg.RetryDelaySec = 0
	cfg.GeminiBLAuto = false
	cfg.WebChannel = false
	cfg.AnonFirst = false
	cfg.StrictModel = false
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
	if _, err := getDB().Exec(`DELETE FROM proxies`); err != nil {
		t.Fatal(err)
	}
	cookie := "SID=s; HSID=h; SSID=ss; APISID=a; SAPISID=sap; __Secure-1PSID=p"
	acctID, err := accountAdd("identity", cookie, "")
	if err != nil {
		t.Fatal(err)
	}
	proxyID, err := proxyCreate("identity-proxy", "http://identity-proxy.invalid", 1)
	if err != nil {
		t.Fatal(err)
	}
	bindAccountProxy(acctID, proxyID)
	xsrfMu.Lock()
	xsrfCache[xsrfKey(cookie, 0)] = xsrfEntry{token: "tok", fetched: time.Now()}
	xsrfMu.Unlock()
	tierMu.Lock()
	tierCache[xsrfKey(cookie, 0)] = tierEntry{tier: 6, fetched: time.Now(), ttl: tierTTL}
	tierMu.Unlock()
	t.Cleanup(func() {
		invalidateXSRF(cookie)
		tierMu.Lock()
		delete(tierCache, xsrfKey(cookie, 0))
		tierMu.Unlock()
		_ = accountDelete(acctID)
		_, _ = getDB().Exec(`DELETE FROM proxies`)
		loadProxies()
		geminiRoundTrip = doGeminiRequestStop
	})

	mc := Models["gemini-4-argon-thinking-medium"]
	mismatch := &argonIdentityError{name: "4 Hydrogen", id: hexFlashLite}
	var calls atomic.Int32
	var tripErr error
	geminiRoundTrip = func(ctx context.Context, endpoint, body string, headers map[string]string, proxyURL string, onLine func(string) error, stop *atomic.Bool) (int, []byte, int64, []string, error) {
		calls.Add(1)
		return 200, nil, 1, nil, tripErr
	}
	failCount := func() int {
		t.Helper()
		var n int
		if err := getDB().QueryRow(`SELECT fail_count FROM proxies WHERE id=?`, proxyID).Scan(&n); err != nil {
			t.Fatal(err)
		}
		return n
	}
	resetProxy := func() {
		t.Helper()
		if _, err := getDB().Exec(`UPDATE proxies SET fail_count=0, last_error='' WHERE id=?`, proxyID); err != nil {
			t.Fatal(err)
		}
		loadProxies()
	}
	both := func(t *testing.T) (onceCalls int32, onceErr error, convCalls int32, convErr error) {
		t.Helper()
		calls.Store(0)
		_, onceErr = streamGenerateOnce(context.Background(), "hi", promptCtx{}, mc, nil, nil, nil, nil, map[int64]bool{})
		onceCalls = calls.Load()
		calls.Store(0)
		_, convErr = streamGenerateConv(context.Background(), "hi", mc, &convState{
			cookie: cookie, isLogin: true, accountID: acctID, authuser: 0, proxyID: proxyID,
		}, nil, nil)
		convCalls = calls.Load()
		if onceCalls == 0 || convCalls == 0 {
			t.Fatalf("generation path did not reach the transport (once=%d conv=%d onceErr=%v convErr=%v)", onceCalls, convCalls, onceErr, convErr)
		}
		return onceCalls, onceErr, convCalls, convErr
	}

	resetProxy()
	tripErr = mismatch
	onceCalls, onceErr, convCalls, convErr := both(t)
	if onceCalls != 1 || convCalls != 1 {
		t.Fatalf("identity mismatch retried the same account: once=%d conv=%d", onceCalls, convCalls)
	}
	var mde *ModelDowngradedError
	if errors.As(onceErr, &mde) || errors.As(convErr, &mde) || !errors.As(onceErr, &mismatch) || !errors.As(convErr, &mismatch) {
		t.Fatalf("strict off should keep the identity error, once=%v conv=%v", onceErr, convErr)
	}
	if n := failCount(); n != 0 {
		t.Fatalf("identity mismatch fail_count=%d", n)
	}

	resetProxy()
	tripErr = errArgonIdentityMissing
	onceCalls, onceErr, convCalls, convErr = both(t)
	if onceCalls != 1 || convCalls != 1 || !errors.Is(onceErr, errArgonIdentityMissing) || !errors.Is(convErr, errArgonIdentityMissing) {
		t.Fatalf("missing identity once=%d/%v conv=%d/%v", onceCalls, onceErr, convCalls, convErr)
	}
	if n := failCount(); n != 0 {
		t.Fatalf("missing identity fail_count=%d", n)
	}

	resetProxy()
	tripErr = errors.New("dial tcp 127.0.0.1:7890: connect: connection refused")
	onceCalls, _, convCalls, _ = both(t)
	if onceCalls != 3 || convCalls != 3 {
		t.Fatalf("network error should use every retry, once=%d conv=%d", onceCalls, convCalls)
	}
	if n := failCount(); n != 6 {
		t.Fatalf("network error fail_count=%d, want 6 (3 per path)", n)
	}

	resetProxy()
	rtMu.Lock()
	rtVal.StrictModel = true
	rtMu.Unlock()
	tripErr = mismatch
	onceCalls, onceErr, convCalls, convErr = both(t)
	if onceCalls != 1 || convCalls != 1 || !errors.As(onceErr, &mde) || !errors.As(convErr, &mde) {
		t.Fatalf("strict downgrade once=%d/%v conv=%d/%v", onceCalls, onceErr, convCalls, convErr)
	}
	if n := failCount(); n != 0 {
		t.Fatalf("strict downgrade fail_count=%d", n)
	}
}
