package app

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

type sseParsedEvent struct {
	Event string
	Data  string
}

func parseSSEEvents(raw string) []sseParsedEvent {
	var out []sseParsedEvent
	blocks := strings.Split(strings.ReplaceAll(raw, "\r\n", "\n"), "\n\n")
	for _, blk := range blocks {
		blk = strings.TrimSpace(blk)
		if blk == "" {
			continue
		}
		var ev sseParsedEvent
		var dataLines []string
		for _, ln := range strings.Split(blk, "\n") {
			if strings.HasPrefix(ln, "event:") {
				ev.Event = strings.TrimSpace(strings.TrimPrefix(ln, "event:"))
			} else if strings.HasPrefix(ln, "data:") {
				dataLines = append(dataLines, strings.TrimSpace(strings.TrimPrefix(ln, "data:")))
			}
		}
		ev.Data = strings.Join(dataLines, "\n")
		if ev.Event != "" || ev.Data != "" {
			out = append(out, ev)
		}
	}
	return out
}

func withMockAPIKey(t *testing.T, key string) {
	t.Helper()
	saved := getAPIKey()
	apiKeyRuntime.Store(key)
	t.Cleanup(func() { apiKeyRuntime.Store(saved) })
}

func captureRecordedRequests(t *testing.T) *[]struct {
	Rec   RequestRecord
	ReqID string
} {
	t.Helper()
	var mu sync.Mutex
	records := &[]struct {
		Rec   RequestRecord
		ReqID string
	}{}
	orig := persistRequestRow
	persistRequestRow = func(rec RequestRecord, reqID string) {
		mu.Lock()
		*records = append(*records, struct {
			Rec   RequestRecord
			ReqID string
		}{Rec: rec, ReqID: reqID})
		mu.Unlock()
	}
	t.Cleanup(func() { persistRequestRow = orig })
	return records
}

func TestV40AnthropicAuthMethodsAndRequestID(t *testing.T) {
	withMockAPIKey(t, "sk-v40-test-secret-0123456789")
	mux := buildHTTPMux()

	// 1. OPTIONS 放行 CORS 预检并带 X-Request-ID
	reqOpt := httptest.NewRequest("OPTIONS", "/v1/messages", nil)
	reqOpt.Header.Set("X-Request-ID", "opt_trace-01")
	wOpt := httptest.NewRecorder()
	mux.ServeHTTP(wOpt, reqOpt)
	if wOpt.Code != 204 {
		t.Fatalf("OPTIONS /v1/messages got %d, want 204", wOpt.Code)
	}
	if got := wOpt.Header().Get("X-Request-ID"); got != "opt_trace-01" {
		t.Fatalf("OPTIONS X-Request-ID got %q, want opt_trace-01", got)
	}

	// 2. 缺密钥 -> 401 标准 Anthropic 错误信封
	reqNoKey := httptest.NewRequest("POST", "/v1/messages", strings.NewReader(`{"model":"gemini-3.6-flash","messages":[{"role":"user","content":"hi"}]}`))
	wNoKey := httptest.NewRecorder()
	mux.ServeHTTP(wNoKey, reqNoKey)
	if wNoKey.Code != 401 {
		t.Fatalf("missing key got %d, want 401", wNoKey.Code)
	}
	var errEnv map[string]interface{}
	if err := json.Unmarshal(wNoKey.Body.Bytes(), &errEnv); err != nil {
		t.Fatalf("unmarshal 401 body: %v", err)
	}
	if errEnv["type"] != "error" {
		t.Fatalf("401 envelope type=%v, want error", errEnv["type"])
	}
	inner, _ := errEnv["error"].(map[string]interface{})
	if inner["type"] != "authentication_error" {
		t.Fatalf("401 inner type=%v, want authentication_error", inner["type"])
	}
	if rid := wNoKey.Header().Get("X-Request-ID"); len(rid) != 32 {
		t.Fatalf("auto-generated X-Request-ID=%q, want 32 hex chars", rid)
	}

	// 3. GET -> 405 (用 x-api-key 鉴权通过后再判方法)
	reqGet := httptest.NewRequest("GET", "/v1/messages", nil)
	reqGet.Header.Set("x-api-key", "sk-v40-test-secret-0123456789")
	wGet := httptest.NewRecorder()
	mux.ServeHTTP(wGet, reqGet)
	if wGet.Code != 405 {
		t.Fatalf("GET /v1/messages got %d, want 405", wGet.Code)
	}

	// 4. Bearer 鉴权同样生效 + 非法 X-Request-ID 注入被拒绝并重生成
	origRun := runAnthropicCall
	t.Cleanup(func() { runAnthropicCall = origRun })
	runAnthropicCall = func(a *anthropicCall, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
		return "hello via bearer", nil, &StreamResult{UpstreamModel: "3.6 Flash"}, nil
	}
	records := captureRecordedRequests(t)

	reqBearer := httptest.NewRequest("POST", "/v1/messages", strings.NewReader(`{
		"model":"gemini-3.6-flash",
		"max_tokens":256,
		"messages":[{"role":"user","content":"ping"}]
	}`))
	reqBearer.Header.Set("Authorization", "Bearer sk-v40-test-secret-0123456789")
	reqBearer.Header.Set("X-Request-ID", "bad/id with spaces!")
	wBearer := httptest.NewRecorder()
	mux.ServeHTTP(wBearer, reqBearer)
	if wBearer.Code != 200 {
		t.Fatalf("Bearer POST /v1/messages got %d body=%s", wBearer.Code, wBearer.Body.String())
	}
	gotRID := wBearer.Header().Get("X-Request-ID")
	if len(gotRID) != 32 || !isValidRequestID(gotRID) {
		t.Fatalf("invalid incoming X-Request-ID should be replaced by 32-hex, got %q", gotRID)
	}
	if len(*records) == 0 || (*records)[0].ReqID != gotRID {
		t.Fatalf("recorded request_id mismatch: got %+v, want %q", *records, gotRID)
	}
}

func TestV40AnthropicNonStreamingProtocolComplete(t *testing.T) {
	withMockAPIKey(t, "")
	records := captureRecordedRequests(t)
	origRun := runAnthropicCall
	t.Cleanup(func() { runAnthropicCall = origRun })

	var captured *anthropicCall
	runAnthropicCall = func(a *anthropicCall, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
		captured = a
		return "检查完成[cite: 1]。", []ToolCall{{
			ID:   "toolu_abc123",
			Type: "function",
			Function: ToolCallFunction{
				Name:      "read_file",
				Arguments: `{"path":"README.md"}`,
			},
		}}, &StreamResult{
			Reasoning:     "先核对文件[cite: 2]",
			UpstreamModel: "3.6 Flash",
		}, nil
	}

	payload := map[string]interface{}{
		"model":      "gemini-3.6-flash",
		"max_tokens": 1024,
		"system": []interface{}{
			map[string]interface{}{"type": "text", "text": "x-anthropic-billing-header: cc_version=1.0\n你是严谨的代码助手。"},
		},
		"thinking": map[string]interface{}{"type": "enabled", "budget_tokens": 4096},
		"metadata": map[string]interface{}{"user_id": "u_golden_1"},
		"tools": []interface{}{
			map[string]interface{}{"type": "web_search_20250305", "name": "web_search"},
			map[string]interface{}{"type": "web_fetch_20250910", "name": "web_fetch"},
			map[string]interface{}{
				"name":        "read_file",
				"description": "Read a file",
				"input_schema": map[string]interface{}{
					"type":       "object",
					"properties": map[string]interface{}{"path": map[string]interface{}{"type": "string"}},
				},
			},
		},
		"tool_choice": map[string]interface{}{"type": "tool", "name": "read_file"},
		"messages": []interface{}{
			map[string]interface{}{
				"role": "user",
				"content": []interface{}{
					map[string]interface{}{"type": "text", "text": "帮我看看文件"},
				},
			},
			map[string]interface{}{
				"role": "assistant",
				"content": []interface{}{
					map[string]interface{}{"type": "thinking", "thinking": "准备读"},
					map[string]interface{}{"type": "tool_use", "id": "tu_1", "name": "read_file", "input": map[string]interface{}{"path": "a.txt"}},
				},
			},
			map[string]interface{}{
				"role": "user",
				"content": []interface{}{
					map[string]interface{}{"type": "tool_result", "tool_use_id": "tu_1", "content": "file body", "is_error": false},
					map[string]interface{}{"type": "text", "text": "继续读 README.md"},
				},
			},
		},
	}
	rawBody, _ := json.Marshal(payload)
	req := httptest.NewRequest("POST", "/v1/messages", bytes.NewReader(rawBody))
	req.Header.Set("X-Request-ID", "anth-nonstream-001")
	w := httptest.NewRecorder()
	buildHTTPMux().ServeHTTP(w, req)

	if w.Code != 200 {
		t.Fatalf("POST /v1/messages got %d body=%s", w.Code, w.Body.String())
	}
	if captured == nil {
		t.Fatal("runAnthropicCall was not invoked")
	}
	// 服务端工具 web_search_* / web_fetch_* 必须被过滤，只剩 read_file
	if len(captured.tools) != 1 {
		t.Fatalf("expected 1 client tool after filtering server tools, got %d: %+v", len(captured.tools), captured.tools)
	}
	// system 计费头应被剥离，保留正常指令
	if strings.Contains(captured.prompt, "x-anthropic-billing-header") {
		t.Fatalf("billing header leaked into prompt")
	}
	if !strings.Contains(captured.prompt, "你是严谨的代码助手") {
		t.Fatalf("legitimate system instruction lost")
	}

	var resp map[string]interface{}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("unmarshal response: %v", err)
	}
	if resp["type"] != "message" || resp["role"] != "assistant" || resp["stop_reason"] != "tool_use" {
		t.Fatalf("unexpected anthropic message envelope: %+v", resp)
	}
	blocks, _ := resp["content"].([]interface{})
	if len(blocks) != 3 {
		t.Fatalf("want 3 blocks (thinking+text+tool_use), got %d: %+v", len(blocks), blocks)
	}
	b0, _ := blocks[0].(map[string]interface{})
	b1, _ := blocks[1].(map[string]interface{})
	b2, _ := blocks[2].(map[string]interface{})
	if b0["type"] != "thinking" || strings.Contains(fmt.Sprint(b0["thinking"]), "[cite") {
		t.Fatalf("thinking block invalid or cite not stripped: %+v", b0)
	}
	if b1["type"] != "text" || b1["text"] != "检查完成。" {
		t.Fatalf("text block invalid or cite not stripped: %+v", b1)
	}
	if b2["type"] != "tool_use" || b2["name"] != "read_file" || b2["id"] != "toolu_abc123" {
		t.Fatalf("tool_use block invalid: %+v", b2)
	}
	if len(*records) != 1 || (*records)[0].ReqID != "anth-nonstream-001" {
		t.Fatalf("request_id not recorded properly: %+v", *records)
	}
}

func TestV40AnthropicStreamingSequenceLateThinkingDropAndCiteStrip(t *testing.T) {
	withMockAPIKey(t, "")
	_ = captureRecordedRequests(t)
	origRun := runAnthropicCall
	t.Cleanup(func() { runAnthropicCall = origRun })

	runAnthropicCall = func(a *anthropicCall, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
		// 正常前期思考
		if onReasoning != nil {
			onReasoning("思考一步[cite: 1]")
		}
		// 进入正文（带跨 chunk 的 [cite: 2] 残片）
		if onDelta != nil {
			onDelta("答案部分A [ci")
			onDelta("te: 2] 部分B")
		}
		// 晚到思考帧 —— 必须被彻底丢弃！
		if onReasoning != nil {
			onReasoning("晚到的思考碎片_MUST_DROP")
		}
		calls := []ToolCall{{
			ID:       "toolu_stream_1",
			Type:     "function",
			Function: ToolCallFunction{Name: "read_file", Arguments: `{"path":"main.go"}`},
		}}
		return "答案部分A  部分B", calls, &StreamResult{
			Emitted:          "答案部分A  部分B",
			Reasoning:        "思考一步 晚到的思考碎片_MUST_DROP",
			EmittedReasoning: "思考一步",
			UpstreamModel:    "3.6 Flash",
		}, nil
	}

	req := httptest.NewRequest("POST", "/v1/messages", strings.NewReader(`{
		"model":"gemini-3.6-flash",
		"stream":true,
		"thinking":{"type":"enabled","budget_tokens":4096},
		"tools":[{"name":"read_file","input_schema":{"type":"object","properties":{"path":{"type":"string"}}}}],
		"messages":[{"role":"user","content":"stream please"}]
	}`))
	req.Header.Set("X-Request-ID", "anth-stream-002")
	w := httptest.NewRecorder()
	buildHTTPMux().ServeHTTP(w, req)

	if w.Code != 200 {
		t.Fatalf("stream got %d body=%s", w.Code, w.Body.String())
	}
	if !strings.HasPrefix(w.Header().Get("Content-Type"), "text/event-stream") {
		t.Fatalf("unexpected content-type: %s", w.Header().Get("Content-Type"))
	}
	raw := w.Body.String()
	if strings.Contains(raw, "MUST_DROP") {
		t.Fatalf("late thinking leaked into SSE stream:\n%s", raw)
	}
	if strings.Contains(raw, "[cite") {
		t.Fatalf("cite marker leaked into SSE stream:\n%s", raw)
	}

	events := parseSSEEvents(raw)
	if len(events) < 8 {
		t.Fatalf("too few SSE events (%d):\n%s", len(events), raw)
	}
	if events[0].Event != "message_start" {
		t.Fatalf("first event=%s, want message_start", events[0].Event)
	}
	if events[len(events)-2].Event != "message_delta" || events[len(events)-1].Event != "message_stop" {
		t.Fatalf("tail events=%s,%s want message_delta,message_stop", events[len(events)-2].Event, events[len(events)-1].Event)
	}

	thinkingStarts, textStarts, toolStarts := 0, 0, 0
	var gotStopReason string
	for _, ev := range events {
		var m map[string]interface{}
		_ = json.Unmarshal([]byte(ev.Data), &m)
		if ev.Event == "content_block_start" {
			cb, _ := m["content_block"].(map[string]interface{})
			switch cb["type"] {
			case "thinking":
				thinkingStarts++
			case "text":
				textStarts++
			case "tool_use":
				toolStarts++
			}
		}
		if ev.Event == "message_delta" {
			d, _ := m["delta"].(map[string]interface{})
			gotStopReason = fmt.Sprint(d["stop_reason"])
		}
	}
	if thinkingStarts != 1 || textStarts != 1 || toolStarts != 1 {
		t.Fatalf("block starts mismatch: thinking=%d text=%d tool=%d", thinkingStarts, textStarts, toolStarts)
	}
	if gotStopReason != "tool_use" {
		t.Fatalf("stop_reason=%q, want tool_use", gotStopReason)
	}
}

func TestV40AnthropicCancelAndPreStreamError(t *testing.T) {
	withMockAPIKey(t, "")
	records := captureRecordedRequests(t)
	origRun := runAnthropicCall
	t.Cleanup(func() { runAnthropicCall = origRun })

	// 1. 毫秒取消穿透
	runAnthropicCall = func(a *anthropicCall, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
		<-a.ctx.Done()
		return "", nil, &StreamResult{}, a.ctx.Err()
	}

	ctx, cancel := context.WithCancel(context.Background())
	req := httptest.NewRequest("POST", "/v1/messages", strings.NewReader(`{
		"model":"gemini-3.6-flash","stream":true,"messages":[{"role":"user","content":"cancel me"}]
	}`)).WithContext(ctx)
	req.Header.Set("X-Request-ID", "anth-cancel-003")
	w := httptest.NewRecorder()

	start := time.Now()
	go func() {
		time.Sleep(20 * time.Millisecond)
		cancel()
	}()
	buildHTTPMux().ServeHTTP(w, req)
	elapsed := time.Since(start)
	if elapsed > 500*time.Millisecond {
		t.Fatalf("cancel took too long: %v", elapsed)
	}
	if len(*records) == 0 || (*records)[len(*records)-1].Rec.Status != statusClientClosed {
		t.Fatalf("expected status 499 recorded on cancel, got %+v", *records)
	}

	// 2. 开流前发生模型降级 -> 429 + Retry-After + Anthropic rate_limit_error（绝不锁死 200）
	runAnthropicCall = func(a *anthropicCall, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
		return "", nil, &StreamResult{}, &ModelDowngradedError{
			Requested:  "4 Neon",
			RetryAfter: 12500 * time.Millisecond,
		}
	}
	req429 := httptest.NewRequest("POST", "/v1/messages", strings.NewReader(`{
		"model":"gemini-3.6-flash","stream":true,"messages":[{"role":"user","content":"downgraded"}]
	}`))
	w429 := httptest.NewRecorder()
	buildHTTPMux().ServeHTTP(w429, req429)
	if w429.Code != 429 {
		t.Fatalf("pre-stream downgrade got %d, want 429", w429.Code)
	}
	if ra := w429.Header().Get("Retry-After"); ra != "13" {
		t.Fatalf("Retry-After=%q, want 13", ra)
	}
	var env map[string]interface{}
	_ = json.Unmarshal(w429.Body.Bytes(), &env)
	inner, _ := env["error"].(map[string]interface{})
	if env["type"] != "error" || inner["type"] != "rate_limit_error" {
		t.Fatalf("unexpected 429 envelope: %+v", env)
	}
}

func TestV40FourProtocolsGoldenPlayback(t *testing.T) {
	withMockAPIKey(t, "")
	records := captureRecordedRequests(t)
	mux := buildHTTPMux()

	// 1. OpenAI /v1/chat/completions（流式）
	origChat := runChatCall
	t.Cleanup(func() { runChatCall = origChat })
	runChatCall = func(ctx context.Context, multiTurn bool, messages []map[string]interface{}, prompt string, pc promptCtx,
		mc ModelConfig, tools []map[string]interface{}, toolChoice interface{}, images []pendingUpload,
		onDelta, onReasoning func(string), scope string) (string, []ToolCall, *StreamResult, error) {
		if onDelta != nil {
			onDelta("hello chat")
		}
		return "hello chat", nil, &StreamResult{Emitted: "hello chat", UpstreamModel: "3.6 Flash"}, nil
	}
	reqChat := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{
		"model":"gemini-3.6-flash","stream":true,"messages":[{"role":"user","content":"hi"}]
	}`))
	reqChat.Header.Set("X-Request-ID", "golden-chat-1")
	wChat := httptest.NewRecorder()
	mux.ServeHTTP(wChat, reqChat)
	if wChat.Code != 200 || !strings.Contains(wChat.Body.String(), "hello chat") || !strings.Contains(wChat.Body.String(), "[DONE]") {
		t.Fatalf("chat golden failed: code=%d body=%s", wChat.Code, wChat.Body.String())
	}
	if wChat.Header().Get("X-Request-ID") != "golden-chat-1" {
		t.Fatalf("chat X-Request-ID=%q", wChat.Header().Get("X-Request-ID"))
	}

	// 2. OpenAI /v1/responses（流式 + 工具）
	origResp := runResponsesCall
	t.Cleanup(func() { runResponsesCall = origResp })
	runResponsesCall = func(ctx context.Context, multiTurn bool, messages []map[string]interface{}, prompt string, pc promptCtx,
		mc ModelConfig, tools []map[string]interface{}, toolChoice interface{}, images []pendingUpload,
		onDelta func(string), scope string) (string, []ToolCall, *StreamResult, error) {
		return "", []ToolCall{{ID: "fc_1", Type: "function", Function: ToolCallFunction{Name: "list_dir", Arguments: `{"path":"."}`}}},
			&StreamResult{UpstreamModel: "3.6 Flash"}, nil
	}
	reqResp := httptest.NewRequest("POST", "/v1/responses", strings.NewReader(`{
		"model":"gemini-3.6-flash","stream":true,"input":"list files",
		"tools":[{"type":"function","name":"list_dir","parameters":{"type":"object"}}]
	}`))
	reqResp.Header.Set("X-Request-ID", "golden-resp-2")
	wResp := httptest.NewRecorder()
	mux.ServeHTTP(wResp, reqResp)
	if wResp.Code != 200 || !strings.Contains(wResp.Body.String(), "response.completed") || !strings.Contains(wResp.Body.String(), "list_dir") {
		t.Fatalf("responses golden failed: code=%d body=%s", wResp.Code, wResp.Body.String())
	}
	if wResp.Header().Get("X-Request-ID") != "golden-resp-2" {
		t.Fatalf("responses X-Request-ID=%q", wResp.Header().Get("X-Request-ID"))
	}

	// 3. Google GenAI /v1beta/models/...:generateContent & streamGenerateContent?alt=sse
	origGem := runGeminiCall
	t.Cleanup(func() { runGeminiCall = origGem })
	runGeminiCall = func(g *geminiCall, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
		if onDelta != nil {
			onDelta("hello genai")
		}
		return "hello genai", nil, &StreamResult{Emitted: "hello genai", UpstreamModel: "3.6 Flash"}, nil
	}
	reqGem := httptest.NewRequest("POST", "/v1beta/models/gemini-3.6-flash:streamGenerateContent?alt=sse",
		strings.NewReader(`{"contents":[{"role":"user","parts":[{"text":"hi genai"}]}]}`))
	reqGem.Header.Set("X-Request-ID", "golden-genai-3")
	wGem := httptest.NewRecorder()
	mux.ServeHTTP(wGem, reqGem)
	if wGem.Code != 200 || !strings.Contains(wGem.Body.String(), "hello genai") {
		t.Fatalf("genai golden failed: code=%d body=%s", wGem.Code, wGem.Body.String())
	}
	if wGem.Header().Get("X-Request-ID") != "golden-genai-3" {
		t.Fatalf("genai X-Request-ID=%q", wGem.Header().Get("X-Request-ID"))
	}

	// 4. Anthropic /v1/messages（非流式）
	origAnth := runAnthropicCall
	t.Cleanup(func() { runAnthropicCall = origAnth })
	runAnthropicCall = func(a *anthropicCall, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
		return "hello anthropic", nil, &StreamResult{UpstreamModel: "3.6 Flash"}, nil
	}
	reqAnth := httptest.NewRequest("POST", "/v1/messages", strings.NewReader(`{
		"model":"gemini-3.6-flash","max_tokens":128,"messages":[{"role":"user","content":"hi claude"}]
	}`))
	reqAnth.Header.Set("X-Request-ID", "golden-anth-4")
	wAnth := httptest.NewRecorder()
	mux.ServeHTTP(wAnth, reqAnth)
	if wAnth.Code != 200 || !strings.Contains(wAnth.Body.String(), "hello anthropic") {
		t.Fatalf("anthropic golden failed: code=%d body=%s", wAnth.Code, wAnth.Body.String())
	}
	if wAnth.Header().Get("X-Request-ID") != "golden-anth-4" {
		t.Fatalf("anthropic X-Request-ID=%q", wAnth.Header().Get("X-Request-ID"))
	}

	// 核验四条请求全部把 X-Request-ID 传到了持久化层
	seen := map[string]bool{}
	for _, rec := range *records {
		seen[rec.ReqID] = true
	}
	for _, want := range []string{"golden-chat-1", "golden-resp-2", "golden-genai-3", "golden-anth-4"} {
		if !seen[want] {
			t.Fatalf("missing recorded X-Request-ID %q in %+v", want, seen)
		}
	}
}

func makeToolTurn(callID, toolName, argsJSON, resultText string) []map[string]interface{} {
	return []map[string]interface{}{
		{
			"role":    "assistant",
			"content": nil,
			"tool_calls": []interface{}{
				map[string]interface{}{
					"id":   callID,
					"type": "function",
					"function": map[string]interface{}{
						"name":      toolName,
						"arguments": argsJSON,
					},
				},
			},
		},
		{
			"role":         "tool",
			"tool_call_id": callID,
			"name":         toolName,
			"content":      resultText,
		},
	}
}

func TestV40BudgetReadOnlyWhitelistProtectedSetAndSkipHeader(t *testing.T) {
	bigOK := strings.Repeat("line ok payload content 0123456789\n", 1200) // ~42KB
	bigErr := "Traceback (most recent call last):\n  File \"x.py\", line 1\nValueError: boom\n" + strings.Repeat("ctx\n", 4000)
	bigDiff := "diff --git a/a.go b/a.go\n@@ -1,3 +1,4 @@\n+added\n" + strings.Repeat("diff\n", 4000)
	bigCN := strings.Repeat("中文核心配置记录内容\n", 1500)

	var msgs []map[string]interface{}
	// Turn 0 (首轮目标 -> 必须死保)
	msgs = append(msgs, map[string]interface{}{"role": "user", "content": "首轮目标：分析整体架构"})
	msgs = append(msgs, makeToolTurn("c_turn0", "read_file", `{"path":"turn0.go"}`, bigOK)...)

	// Turn 1: 可折叠纯只读查询
	msgs = append(msgs, map[string]interface{}{"role": "user", "content": "第二轮看旧模块"})
	msgs = append(msgs, makeToolTurn("c_foldable", "read_file", `{"path":"old_module.go"}`, bigOK)...)
	// 写工具（camelCase writeFile -> 必须死保）
	msgs = append(msgs, makeToolTurn("c_write", "writeFile", `{"path":"out.go"}`, bigOK)...)
	// 未知工具 -> 必须死保
	msgs = append(msgs, makeToolTurn("c_unknown", "custom_operation", `{"path":"x.go"}`, bigOK)...)
	// 混合并行组（read_file + apply_patch -> 整组死保）
	msgs = append(msgs,
		map[string]interface{}{
			"role": "assistant",
			"tool_calls": []interface{}{
				map[string]interface{}{"id": "c_mix_r", "type": "function", "function": map[string]interface{}{"name": "read_file", "arguments": `{"path":"mix_r.go"}`}},
				map[string]interface{}{"id": "c_mix_w", "type": "function", "function": map[string]interface{}{"name": "apply_patch", "arguments": `{"path":"mix_w.go"}`}},
			},
		},
		map[string]interface{}{"role": "tool", "tool_call_id": "c_mix_r", "name": "read_file", "content": bigOK},
		map[string]interface{}{"role": "tool", "tool_call_id": "c_mix_w", "name": "apply_patch", "content": bigOK},
	)
	// 报错工具输出 -> 死保
	msgs = append(msgs, makeToolTurn("c_err", "read_file", `{"path":"err.log"}`, bigErr)...)
	// diff 工具输出 -> 死保
	msgs = append(msgs, makeToolTurn("c_diff", "read_file", `{"path":"patch.txt"}`, bigDiff)...)
	// 中文文件名 + 跨轮续接引用 -> 死保
	msgs = append(msgs, makeToolTurn("c_cn", "read_file", `{"path":"docs/核心配置说明.md"}`, bigCN)...)
	// 未闭环调用（缺 tool_result）-> 死保
	msgs = append(msgs, map[string]interface{}{
		"role": "assistant",
		"tool_calls": []interface{}{
			map[string]interface{}{"id": "c_unclosed", "type": "function", "function": map[string]interface{}{"name": "read_file", "arguments": `{"path":"pending.go"}`}},
		},
	})

	// 补足中间轮次，让 Turn 1 位于近期窗口之外
	for i := 2; i <= 5; i++ {
		msgs = append(msgs, map[string]interface{}{"role": "user", "content": fmt.Sprintf("第 %d 轮常规检查", i)})
		msgs = append(msgs, makeToolTurn(fmt.Sprintf("c_mid_%d", i), "grep_search", fmt.Sprintf(`{"path":"mid_%d.go"}`, i), bigOK)...)
	}

	// 倒数第二轮提起中文文件名，最新轮用跨轮续接“按上一条继续”
	msgs = append(msgs, map[string]interface{}{"role": "user", "content": "请核对 核心配置说明.md 的全部字段"})
	msgs = append(msgs, map[string]interface{}{"role": "assistant", "content": "好的"})
	msgs = append(msgs, map[string]interface{}{"role": "user", "content": "按上一条继续检查"})

	// 1. 带 X-Relay-Budget-Applied: 1 必须跳过，原样返回
	reqSkipped := httptest.NewRequest("POST", "/v1/chat/completions", nil)
	reqSkipped.Header.Set("X-Relay-Budget-Applied", "1")
	outSkip, stSkip := applyNativeContextBudget(reqSkipped, msgs, nil)
	if !stSkip.Skipped || stSkip.Changed {
		t.Fatalf("expected skip when X-Relay-Budget-Applied=1, got %+v", stSkip)
	}
	if &outSkip[0] != &msgs[0] {
		t.Fatalf("expected zero-copy return when skipped")
	}

	// 2. 执行原生裁剪并校验保护集不变量 + 原始 msgs 不可变
	origFoldableContent := ""
	for _, m := range msgs {
		if getStr(m, "tool_call_id") == "c_foldable" {
			origFoldableContent = getStr(m, "content")
		}
	}

	out, stats := applyContextBudgetWithOptions(msgs, nil, BudgetOptions{
		Mode:              "apply",
		InlineTargetBytes: defaultBudgetInlineTarget,
		L1RecentUserTurns: 3,
		L1RecentGroups:    2,
	})
	if !stats.Changed || stats.SavedBytes <= 0 || stats.FoldedGroups < 1 {
		t.Fatalf("expected L1 folding to save bytes, got %+v", stats)
	}

	byID := map[string]string{}
	for _, m := range out {
		if cid := getStr(m, "tool_call_id"); cid != "" {
			byID[cid] = getStr(m, "content")
		}
	}

	// 可折叠的纯只读旧结果必须被 L1 折叠
	if !strings.Contains(byID["c_foldable"], budgetL1MarkerTag) {
		t.Fatalf("expected c_foldable to be L1 folded")
	}
	// 确认调用方原始 msgs 未被原地篡改
	for _, m := range msgs {
		if getStr(m, "tool_call_id") == "c_foldable" && getStr(m, "content") != origFoldableContent {
			t.Fatalf("caller input messages mutated in place")
		}
	}

	// 全部死保集合必须丝毫未动
	protectedIDs := []string{"c_turn0", "c_write", "c_unknown", "c_mix_r", "c_mix_w", "c_err", "c_diff", "c_cn"}
	for _, id := range protectedIDs {
		if strings.Contains(byID[id], budgetL1MarkerTag) {
			t.Fatalf("hard-protected tool result %s was erroneously folded", id)
		}
	}
}

func TestV40Budget600KBLatencyUnder5ms(t *testing.T) {
	// 构造真实 600KB+ 负载：18 轮混合只读文件、中文名、diff、报错、写入工具
	chunk32K := strings.Repeat("func processItem(idx int) string { return \"sample_payload_0123456789\" }\n", 450)
	var msgs []map[string]interface{}
	msgs = append(msgs, map[string]interface{}{"role": "system", "content": "You are a senior engineer."})
	for i := 0; i < 18; i++ {
		msgs = append(msgs, map[string]interface{}{
			"role":    "user",
			"content": fmt.Sprintf("第 %d 轮排查任务，检查模块 mod_%d.go", i, i),
		})
		tname := "read_file"
		if i%5 == 2 {
			tname = "write_file"
		}
		msgs = append(msgs, makeToolTurn(
			fmt.Sprintf("call_perf_%d", i),
			tname,
			fmt.Sprintf(`{"path":"src/mod_%d.go"}`, i),
			chunk32K,
		)...)
	}
	msgs = append(msgs, map[string]interface{}{"role": "user", "content": "请总结前面全部改动"})

	est := estimateBudgetPromptBytes(msgs, nil)
	if est < 580000 {
		t.Fatalf("test fixture too small: %d bytes", est)
	}

	// 预热一次正则缓存后测真实处理耗时（必须 < 5ms）
	_, _ = applyContextBudgetWithOptions(msgs, nil, defaultBudgetOptions())

	start := time.Now()
	out, stats := applyContextBudgetWithOptions(msgs, nil, defaultBudgetOptions())
	elapsed := time.Since(start)
	t.Logf("600KB budget latency: %v (before=%d B, after=%d B, saved=%d B, folded_groups=%d, msgs=%d)",
		elapsed, stats.BeforeBytes, stats.AfterBytes, stats.SavedBytes, stats.FoldedGroups, len(out))
	if !stats.Changed || stats.SavedBytes == 0 {
		t.Fatalf("expected 600KB workload to fold read-only groups, got %+v", stats)
	}
	if elapsed >= 5*time.Millisecond {
		t.Fatalf("600KB budget latency %v exceeded 5ms threshold", elapsed)
	}
}

func TestV40DriftSentinelAndAdminEndpoint(t *testing.T) {
	resetDriftSentinel(20)
	defer resetDriftSentinel(defaultDriftWindowSize)

	// 1. 正常响应 -> ok
	for i := 0; i < 6; i++ {
		globalDrift.RecordResponse("4 Neon", false, 0)
	}
	snap := globalDrift.Snapshot()
	if snap.Status != "ok" || snap.WindowRequests != 6 || snap.EmptyFrameRate != 0 {
		t.Fatalf("expected ok snapshot, got %+v", snap)
	}

	// 2. 注入未知模型 -> warn -> alert
	globalDrift.RecordResponse("9 Quantum Mystery", false, 0)
	if s := globalDrift.Snapshot(); s.Status != "warn" || s.UnknownModels["9 Quantum Mystery"] != 1 {
		t.Fatalf("expected warn on 1 unknown model, got %+v", s)
	}
	globalDrift.RecordResponse("9 Quantum Mystery", false, 0)
	globalDrift.RecordResponse("9 Quantum Mystery", false, 0)
	if s := globalDrift.Snapshot(); s.Status != "alert" || s.LastAlertAt == "" || s.UnknownModels["9 Quantum Mystery"] != 3 {
		t.Fatalf("expected alert on 3 unknown models, got %+v", s)
	}

	// 3. 工具解析异常与空正文帧触发 alert
	resetDriftSentinel(10)
	for i := 0; i < 6; i++ {
		globalDrift.RecordResponse("Helium", i < 3, 1) // 50% 空帧 + 6 次工具解析异常
	}
	s2 := globalDrift.Snapshot()
	if s2.Status != "alert" || s2.EmptyFrameRate < 0.49 || s2.ToolParseErrors != 6 || s2.LastAlertAt == "" {
		t.Fatalf("expected alert on empty frames & tool parse errors, got %+v", s2)
	}

	// 4. 并发安全压测
	var wg sync.WaitGroup
	for g := 0; g < 8; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for k := 0; k < 50; k++ {
				globalDrift.RecordResponse("4 Carbon", k%7 == 0, 0)
				_ = globalDrift.Snapshot()
			}
		}()
	}
	wg.Wait()

	// 5. GET /admin/api/drift 与 GET / 健康摘要校验
	savedToken := cfg.AdminToken
	savedEnabled := cfg.AdminEnabled
	cfg.AdminToken = ""
	cfg.AdminEnabled = true
	t.Cleanup(func() {
		cfg.AdminToken = savedToken
		cfg.AdminEnabled = savedEnabled
	})

	mux := buildHTTPMux()
	reqDrift := httptest.NewRequest("GET", "/admin/api/drift", nil)
	wDrift := httptest.NewRecorder()
	mux.ServeHTTP(wDrift, reqDrift)
	if wDrift.Code != 200 {
		t.Fatalf("GET /admin/api/drift got %d body=%s", wDrift.Code, wDrift.Body.String())
	}
	var driftResp DriftSnapshot
	if err := json.Unmarshal(wDrift.Body.Bytes(), &driftResp); err != nil {
		t.Fatalf("unmarshal /admin/api/drift: %v", err)
	}
	if driftResp.WindowRequests == 0 || driftResp.Status == "" {
		t.Fatalf("unexpected drift endpoint body: %+v", driftResp)
	}

	reqRoot := httptest.NewRequest("GET", "/", nil)
	wRoot := httptest.NewRecorder()
	mux.ServeHTTP(wRoot, reqRoot)
	if wRoot.Code != 200 || !strings.Contains(wRoot.Body.String(), `"drift"`) {
		t.Fatalf("GET / missing drift summary: code=%d body=%s", wRoot.Code, wRoot.Body.String())
	}
}

func TestV40AnthropicImageBase64AndSQLiteRequestIDPersistence(t *testing.T) {
	withMockAPIKey(t, "")
	withPoolCookie(t)
	origRun := runAnthropicCall
	t.Cleanup(func() { runAnthropicCall = origRun })

	var capturedImages []pendingUpload
	runAnthropicCall = func(a *anthropicCall, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
		capturedImages = a.images
		return "image analyzed", nil, &StreamResult{UpstreamModel: "3.6 Flash"}, nil
	}

	// 1x1 透明 PNG base64
	tinyPNG := "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
	payload := map[string]interface{}{
		"model":      "gemini-3.6-flash",
		"max_tokens": 128,
		"messages": []interface{}{
			map[string]interface{}{
				"role": "user",
				"content": []interface{}{
					map[string]interface{}{"type": "text", "text": "描述这张图"},
					map[string]interface{}{
						"type": "image",
						"source": map[string]interface{}{
							"type":       "base64",
							"media_type": "image/png",
							"data":       tinyPNG,
						},
					},
				},
			},
		},
	}
	raw, _ := json.Marshal(payload)
	wantRID := "db-persist-e2e-v40-001"
	req := httptest.NewRequest("POST", "/v1/messages", bytes.NewReader(raw))
	req.Header.Set("X-Request-ID", wantRID)
	w := httptest.NewRecorder()
	buildHTTPMux().ServeHTTP(w, req)

	if w.Code != 200 {
		t.Fatalf("POST /v1/messages with image got %d body=%s", w.Code, w.Body.String())
	}
	if len(capturedImages) != 1 || capturedImages[0].Mime != "image/png" || len(capturedImages[0].Data) == 0 {
		t.Fatalf("expected 1 decoded PNG image, got %+v", capturedImages)
	}

	// 核实异步 recordRequestWithID 真正把 request_id 写入 SQLite requests 表
	deadline := time.Now().Add(3 * time.Second)
	var gotEndpoint string
	var gotStatus int
	found := false
	for time.Now().Before(deadline) {
		err := getDB().QueryRow(`SELECT endpoint, status FROM requests WHERE request_id = ? LIMIT 1`, wantRID).Scan(&gotEndpoint, &gotStatus)
		if err == nil {
			found = true
			break
		}
		time.Sleep(25 * time.Millisecond)
	}
	if !found || gotEndpoint != "anthropic.messages" || gotStatus != 200 {
		t.Fatalf("expected SQLite requests row for %q (found=%v endpoint=%q status=%d)", wantRID, found, gotEndpoint, gotStatus)
	}
}
