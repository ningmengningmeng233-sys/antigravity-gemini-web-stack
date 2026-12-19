package app

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"time"
)

const Version = "4.37.0"

const headerRequestID = "X-Request-ID"

type requestIDCtxKey struct{}

// isValidRequestID 仅接受安全字符 ^[A-Za-z0-9._-]{1,64}$，防日志/响应头注入。
func isValidRequestID(s string) bool {
	if len(s) == 0 || len(s) > 64 {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		ok := (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '.' || c == '_' || c == '-'
		if !ok {
			return false
		}
	}
	return true
}

// sanitizeRequestID 校验入站 X-Request-ID；合法原样复用，否则生成 16 字节随机 hex（32 字符）。
func sanitizeRequestID(raw string) string {
	s := strings.TrimSpace(raw)
	if isValidRequestID(s) {
		return s
	}
	return randHex(32)
}

func requestIDFromContext(ctx context.Context) string {
	if ctx == nil {
		return ""
	}
	if v, ok := ctx.Value(requestIDCtxKey{}).(string); ok {
		return v
	}
	return ""
}

// ensureRequestID 幂等地解析或生成 X-Request-ID，写入响应头并挂入 r.Context()。
func ensureRequestID(w http.ResponseWriter, r *http.Request) (string, *http.Request) {
	if r == nil {
		rid := randHex(32)
		if w != nil {
			w.Header().Set(headerRequestID, rid)
		}
		return rid, nil
	}
	rid := requestIDFromContext(r.Context())
	if rid == "" {
		rid = sanitizeRequestID(r.Header.Get(headerRequestID))
		r = r.WithContext(context.WithValue(r.Context(), requestIDCtxKey{}, rid))
	}
	if w != nil {
		w.Header().Set(headerRequestID, rid)
	}
	return rid, r
}

func withRequestID(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		_, r = ensureRequestID(w, r)
		next(w, r)
	}
}

func writeJSON(w http.ResponseWriter, status int, data interface{}) {
	body, _ := json.Marshal(data)
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Access-Control-Allow-Origin", "*")
	w.WriteHeader(status)
	w.Write(body)
}

func handleModels(w http.ResponseWriter, r *http.Request) {
	var data []map[string]interface{}
	for name, c := range availableModels() {
		data = append(data, map[string]interface{}{
			"id":          name,
			"object":      "model",
			"created":     1700000000,
			"owned_by":    "google",
			"description": c.Desc,
		})
	}
	writeJSON(w, 200, map[string]interface{}{"object": "list", "data": data})
}

func handleRoot(w http.ResponseWriter, r *http.Request) {
	var modelNames []string
	for n := range availableModels() {
		modelNames = append(modelNames, n)
	}
	writeJSON(w, 200, map[string]interface{}{
		"status":       "ok",
		"version":      Version,
		"models":       modelNames,
		"capabilities": map[string]bool{"account_proxy_binding": true, "anthropic_messages": true},
		"drift":        globalDrift.Snapshot(),
	})
}

func handleOptions(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Access-Control-Allow-Origin", "*")
	w.Header().Set("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
	w.Header().Set("Access-Control-Allow-Headers", "*")
	w.WriteHeader(204)
}

// buildUsage 用 tiktoken 算 token 数，跟 requests 表里记的口径保持一致。
// responsesAPI=true 时用 /v1/responses 的字段名（input_tokens/output_tokens）。
func buildUsage(prompt, text string, responsesAPI bool) map[string]int {
	return buildUsageWithReasoning(prompt, text, "", responsesAPI)
}

// buildUsageWithReasoning 在 usage 里单列思考链的 token 数。
//
// 思考链**不计入** completion_tokens：它是模型自己的推理过程，客户端默认不展示，
// 算进去等于让用户为看不见的输出买单（下游 newapi 是按 completion_tokens 计费的）。
// 单列在 completion_tokens_details.reasoning_tokens 里，跟 OpenAI 的做法一致，
// 想计费的人自己加。
func buildUsageWithReasoning(prompt, text, reasoning string, responsesAPI bool) map[string]int {
	// 媒体产物是 base64 data URL，上百万字符。不计进 output token：那是二进制内容，
	// 按 token 计费等于让用户为看不见的字节买单，下游 newapi 按 output token 收钱。
	in, out := countTokens(prompt), countTokens(stripDataURLs(text))
	if responsesAPI {
		return map[string]int{
			"input_tokens":  in,
			"output_tokens": out,
			"total_tokens":  in + out,
		}
	}
	u := map[string]int{
		"prompt_tokens":     in,
		"completion_tokens": out,
		"total_tokens":      in + out,
	}
	if reasoning != "" {
		u["reasoning_tokens"] = countTokens(reasoning)
	}
	return u
}

// rejectUnsupported 检查客户端传了但我们兑现不了的字段。
//
// 只拦"静默忽略会让客户端拿到错误结果"的：n>1 少给候选、图片输入被丢掉会
// 让模型答非所问。采样类参数（temperature/top_p/max_tokens/...）上游根本
// 没有对应旋钮，收下忽略即可，报错反而会挡住正常客户端。
func rejectUnsupported(req map[string]interface{}, messages []map[string]interface{}) error {
	if n, ok := req["n"].(float64); ok && n > 1 {
		return fmt.Errorf("n=%d not supported: upstream returns a single candidate", int(n))
	}
	for _, m := range messages {
		parts, ok := m["content"].([]interface{})
		if !ok {
			continue
		}
		for _, c := range parts {
			cm, ok := c.(map[string]interface{})
			if !ok {
				continue
			}
			switch getStr(cm, "type") {
			case "image_url", "input_image":
				// 有 cookie 就能收：图会被上传成附件再引用。匿名不行 —— 传得上去，
				// 但一引用就被服务端拒，收下只会让客户端拿到一个看不懂的失败。
				if !hasCookie() {
					return fmt.Errorf("image input needs a Google account cookie: anonymous " +
						"uploads succeed but referencing them in a conversation is rejected " +
						"upstream. Add a cookie in the admin panel (Cookie pool)")
				}
			case "video_url", "input_video":
				// 视频跟图片同理：登录态才能引用，匿名一引用就 1100。
				if !hasCookie() {
					return fmt.Errorf("video input needs a Google account cookie: anonymous " +
						"uploads succeed but referencing them in a conversation is rejected " +
						"upstream. Add a cookie in the admin panel (Cookie pool)")
				}
			case "input_audio", "file", "input_file":
				if !hasCookie() {
					return fmt.Errorf("file/audio input needs a Google account cookie. Add a cookie in the admin panel (Cookie pool)")
				}
			}
		}
	}
	return nil
}

func callGemini(ctx context.Context, prompt string, pc promptCtx, mc ModelConfig, tools []map[string]interface{},
	images []pendingUpload, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
	var emitted atomic.Bool
	if imageFallbackEligible(mc) {
		onDelta, onReasoning = noteEmitted(onDelta, &emitted), noteEmitted(onReasoning, &emitted)
	}
	res, err := generateWithFiles(ctx, prompt, pc, mc, images, onDelta, onReasoning, toolCallComplete(tools))
	if err != nil {
		if shouldImageFallback(mc, err, emitted.Load()) {
			text, fres, ferr := imageFallback(ctx, prompt, pc, images, res, err)
			return text, nil, fres, ferr
		}
		// res 非 nil：失败时它只带归属（哪个号 / 哪个出口），给 recordRequest 用
		return "", nil, res, err
	}
	text := extractResponseText(res.Raw)
	// 画布：HTML 文档内联在响应里（不像图/乐要下载），从 immersive 结构里抠出来。
	// 标准文本提取只拿到 preamble（"I will generate…"），文档在 inner[4][0][30]…，
	// 用 extractCanvasDoc 单独取。
	if mc.Tool == toolCanvas {
		doc := extractCanvasDoc(res.Raw)
		if doc == "" {
			globalDrift.RecordResponse(res.UpstreamModel, true, 0)
			return "", nil, res, fmt.Errorf("canvas generation failed: no HTML document in response (raw %d bytes)", len(res.Raw))
		}
		globalDrift.RecordResponse(res.UpstreamModel, false, 0)
		if text != "" && !strings.Contains(doc, text) {
			return text + "\n\n" + doc, nil, res, nil // preamble + 文档
		}
		return doc, nil, res, nil
	}
	if mc.Tool == toolImage || mc.Tool == toolMusic || mc.Tool == toolVideo {
		text, err := mediaReply(mc, text, res)
		if err != nil {
			return "", nil, res, err
		}
		globalDrift.RecordResponse(res.UpstreamModel, false, 0)
		return text, nil, res, nil
	}
	// 文本模型被上游切去生图 / 音乐（#105）：产物照样附在正文后面。
	if len(res.Artifacts) > 0 {
		var toolCalls []ToolCall
		var fenceDiags []toolFenceDiag
		if len(tools) > 0 {
			text, toolCalls, fenceDiags = parseToolCallsDiag(text)
		}
		globalDrift.RecordResponse(res.UpstreamModel, false, len(fenceDiags))
		return appendArtifactMarkdown(text, res.Artifacts), toolCalls, res, nil
	}
	if text == "" {
		// 上游拒绝时只回一个结束帧、没有内容帧（实测被拒时 raw 仅 216
		// 字节）。这种情况必须报错：以前会当成空回复返回 200 + content:null，
		// 客户端看不出请求其实失败了。
		// 注意不能用 BardErrorInfo 判错 —— 正常响应的结束帧里也带这个码。
		globalDrift.RecordResponse(res.UpstreamModel, true, 0)
		return "", nil, res, fmt.Errorf("upstream returned no content frame (raw %d bytes)", len(res.Raw))
	}
	var toolCalls []ToolCall
	var fenceDiags []toolFenceDiag
	if len(tools) > 0 {
		text, toolCalls, fenceDiags = parseToolCallsDiag(text)
	}
	globalDrift.RecordResponse(res.UpstreamModel, false, len(fenceDiags))
	// 回复只有一个解析不了的 ```tool_call``` 围栏（JSON 写坏 / 没有工具名）时，
	// parseToolCalls 剥掉围栏后正文为空、也没有调用。跟 callGeminiConv 一样报错，
	// 不能回 200 + content:null 且不带 tool_calls —— 客户端看不出请求其实失败了。
	// 诊断只带围栏体长度和 json 错误类型/偏移，不带正文。
	if text == "" && len(toolCalls) == 0 {
		return "", nil, res, unparseableToolCallError(len(res.Raw), fenceDiags)
	}
	return text, toolCalls, res, nil
}

// mediaReply 组装媒体模型（生图/音乐/视频）的回复。
// 媒体模型（生图/音乐）：生成 200 了但产物字节没取回来，直接报错而不是返回一个
// 只有文字没有图的半成品 —— 客户端要的就是那张图/那段乐。
//
// 生图请求上游没开始出图（拒绝、反问）时，回的就是一段文字：原样返回，不当成取回失败（#107）。
func mediaReply(mc ModelConfig, text string, res *StreamResult) (string, error) {
	if len(res.Artifacts) == 0 {
		if mc.Tool == toolImage && text != "" && !imageGenStarted(res.Raw) {
			return text, nil
		}
		cause := res.MediaErr
		if cause == nil {
			cause = errors.New("媒体产物取回失败")
		}
		return "", fmt.Errorf("media generation succeeded but artifact retrieval failed: %w", cause)
	}
	// 产物以 base64 data URL 追加到正文（可能没正文，只有图/乐/视频）。
	text = appendArtifactMarkdown(text, res.Artifacts)
	return text, nil
}

// recordRequest writes one row of metadata to the requests table.
// Privacy: the prompt/response strings themselves are never persisted —
// only their length, model name, latency, status, and proxy info.
func recordRequest(endpoint, model, prompt, response string, res *StreamResult, status int, errStr string, stream bool) {
	recordRequestWithReqID("", endpoint, model, prompt, response, res, status, errStr, stream)
}

// recordRequestFor 从 HTTP 请求上下文提取 X-Request-ID 并写入 requests 表。
func recordRequestFor(r *http.Request, endpoint, model, prompt, response string, res *StreamResult, status int, errStr string, stream bool) {
	reqID := ""
	if r != nil {
		reqID = requestIDFromContext(r.Context())
	}
	recordRequestWithReqID(reqID, endpoint, model, prompt, response, res, status, errStr, stream)
}

// persistRequestRow 是实际写库的挂钩（默认直接委托 WO-01 db.go 的 recordRequestWithID）。
var persistRequestRow = func(rec RequestRecord, reqID string) {
	recordRequestWithID(rec, reqID)
}

func recordRequestWithReqID(reqID, endpoint, model, prompt, response string, res *StreamResult, status int, errStr string, stream bool) {
	persistRequestRow(RequestRecord{
		Endpoint: endpoint,
		Model:    model,
		Prompt:   prompt,
		Response: response,
		Result:   res,
		Status:   status,
		Error:    errStr,
		Stream:   stream,
	}, reqID)
}

// runChatCall 与 runResponsesCall 便于黄金回放测试注入上游响应，生产直接调用 callGemini/callGeminiConv。
var runChatCall = func(ctx context.Context, multiTurn bool, messages []map[string]interface{}, prompt string, pc promptCtx,
	mc ModelConfig, tools []map[string]interface{}, toolChoice interface{}, images []pendingUpload,
	onDelta, onReasoning func(string), scope string) (string, []ToolCall, *StreamResult, error) {
	if multiTurn {
		text, tcs, res, err := callGeminiConv(ctx, messages, mc, tools, toolChoice, onDelta, onReasoning, conversationOptions{requestScope: scope})
		observeConvDrift(res, err)
		return text, tcs, res, err
	}
	return callGemini(ctx, prompt, pc, mc, tools, images, onDelta, onReasoning)
}

var runResponsesCall = func(ctx context.Context, multiTurn bool, messages []map[string]interface{}, prompt string, pc promptCtx,
	mc ModelConfig, tools []map[string]interface{}, toolChoice interface{}, images []pendingUpload,
	onDelta func(string), scope string) (string, []ToolCall, *StreamResult, error) {
	if multiTurn {
		text, tcs, res, err := callGeminiConv(ctx, messages, mc, tools, toolChoice, onDelta, nil, conversationOptions{requestScope: scope})
		observeConvDrift(res, err)
		return text, tcs, res, err
	}
	return callGemini(ctx, prompt, pc, mc, tools, images, onDelta, nil)
}

func handleChatCompletions(w http.ResponseWriter, r *http.Request) {
	_, r = ensureRequestID(w, r)
	body, status, err := readAPIBody(w, r)
	if err != nil {
		writeJSON(w, status, map[string]interface{}{"error": map[string]string{"message": err.Error()}})
		return
	}
	var req map[string]interface{}
	if err := json.Unmarshal(body, &req); err != nil {
		writeJSON(w, 400, map[string]interface{}{"error": map[string]string{"message": "invalid JSON"}})
		return
	}

	modelInput := getStr(req, "model")
	if modelInput == "" {
		modelInput = rtCfg().DefaultModel
	}
	modelName, modelCfg, err := resolveModel(modelInput)
	if err != nil {
		writeJSON(w, 400, map[string]interface{}{"error": map[string]string{"message": err.Error()}})
		return
	}
	modelCfg = withThinking(modelName, modelCfg, effortThinking(getStr(req, "reasoning_effort")))

	messagesRaw, _ := req["messages"].([]interface{})
	var messages []map[string]interface{}
	for _, m := range messagesRaw {
		if mm, ok := m.(map[string]interface{}); ok {
			messages = append(messages, mm)
		}
	}

	toolsRaw, _ := req["tools"].([]interface{})
	var tools []map[string]interface{}
	for _, t := range toolsRaw {
		if tm, ok := t.(map[string]interface{}); ok {
			tools = append(tools, tm)
		}
	}

	if err := rejectUnsupported(req, messages); err != nil {
		writeJSON(w, 400, map[string]interface{}{"error": map[string]string{
			"message": err.Error(), "type": "invalid_request_error"}})
		return
	}

	// Go 原生只读白名单上下文预算裁剪（带 X-Relay-Budget-Applied: 1 时自动跳过）
	messages, _ = applyNativeContextBudget(r, messages, tools)

	// 图片先解出来带着，真正上传要等挑完账号和出口（见 streamGenerate）。
	images, err := collectImagesCtx(r.Context(), messages, "")
	if err != nil {
		if clientGone(r, "chat.completions", modelName, "", nil, false) {
			return
		}
		writeJSON(w, 400, map[string]interface{}{"error": map[string]string{
			"message": err.Error(), "type": "invalid_request_error"}})
		return
	}

	prompt, pc := messagesToPrompt(messages, tools, req["tool_choice"])
	if strings.TrimSpace(prompt) == "" && len(images) == 0 {
		writeJSON(w, 400, map[string]interface{}{"error": map[string]string{"message": "empty prompt"}})
		return
	}

	stream, _ := req["stream"].(bool)
	includeUsage := false
	if so, ok := req["stream_options"].(map[string]interface{}); ok {
		includeUsage, _ = so["include_usage"].(bool)
	}

	cid := "chatcmpl-" + randHex(12)
	created := time.Now().Unix()

	// 带 tools 时正文过一道围栏闸门：```tool_call``` 块要完整文本才能解析，
	// 直接转发会把围栏原文推给客户端，所以只放行确定不在围栏里的部分。
	// 思考链跟围栏无关，两种情况都直接流。
	var sse *sseWriter
	var gate *toolFenceGate
	var onDelta, onReasoning func(string)
	var ka *streamKeepalive
	if stream {
		sse = newSSEWriter(w, cid, created, modelName)
		onReasoning = sse.SendReasoning
		if len(tools) == 0 {
			onDelta = sse.SendContent
		} else {
			gate = newToolFenceGate(sse.SendContent)
			onDelta = gate.Push
		}
		ka = startKeepalive(sse.Ping)
		onDelta, onReasoning = ka.guard(onDelta), ka.guard(onReasoning)
	}

	var text string
	var toolCalls []ToolCall
	var res *StreamResult
	multiTurn := rtCfg().MultiTurn && len(images) == 0 && modelCfg.Tool == 0
	scope := conversationRequestScope(r, getStr(req, "prompt_cache_key"), getStr(req, "user"))
	text, toolCalls, res, err = runChatCall(r.Context(), multiTurn, messages, prompt, pc, modelCfg, tools, req["tool_choice"], images, onDelta, onReasoning, scope)
	ka.Stop() // 之后的收尾回到单 goroutine 写；Started() 也要在保活停下后再看
	if err != nil {
		if clientGone(r, "chat.completions", modelName, prompt, res, stream) {
			return
		}
		mde, downgraded := err.(*ModelDowngradedError)
		status := 502
		if downgraded {
			status = 429
		}
		recordRequestFor(r, "chat.completions", modelName, prompt, "", res, status, err.Error(), stream)
		if sse != nil && sse.Started() {
			sse.Fail(err) // 已经开流，HTTP 状态码改不了了
			return
		}
		if downgraded {
			writeModelDowngraded(w, mde)
			return
		}
		if ptl, ok := err.(*PromptTooLongError); ok {
			// 明确报 400 而不是发出去让上游把用户的问题截掉 —— 那样客户端拿到的是
			// 一个答非所问的 200，根本看不出请求其实没送到。
			writeJSON(w, 400, map[string]interface{}{"error": map[string]string{
				"message": ptl.Error(), "type": "invalid_request_error",
				"code": "context_length_exceeded"}})
			return
		}
		if rle, ok := err.(*RateLimitError); ok {
			writeJSON(w, 429, map[string]interface{}{"error": map[string]string{
				"message": rle.Error(),
				"type":    "rate_limit_exceeded",
				"code":    "ip_slot_full",
			}})
			return
		}
		writeJSON(w, 502, map[string]interface{}{"error": map[string]string{"message": "upstream error: " + err.Error()}})
		return
	}

	msg := map[string]interface{}{"role": "assistant"}
	if text != "" {
		msg["content"] = text
	} else {
		msg["content"] = nil
	}
	// 思考链走 reasoning_content —— DeepSeek-R1 带起来的事实标准，newapi 和
	// 主流客户端都认，会渲染成可折叠的「思考过程」。只有 3.1 Pro 有，其余为空。
	if res != nil && res.Reasoning != "" {
		msg["reasoning_content"] = res.Reasoning
	}
	finish := "stop"
	if len(toolCalls) > 0 {
		msg["tool_calls"] = toolCalls
		finish = "tool_calls"
	}

	recordRequestFor(r, "chat.completions", modelName, prompt, text, res, 200, "", stream)
	if stream {
		var usage map[string]int
		if includeUsage {
			usage = usageOf(prompt, text, res)
		}
		// 真流式已发出的不重发，只补尾巴；有 tools 时没走真流式，这里发全量。
		// 思考链同理，且要在正文之前补——保持「先思考后回答」的顺序。
		if res != nil && res.Reasoning != "" {
			if rest := remainingOf(res.Reasoning, res.EmittedReasoning); rest != "" {
				sse.SendReasoning(rest)
			}
		}
		// 补尾巴要跟**实际发给客户端的内容**比。走了闸门时 res.Emitted 含围栏
		// 原文，拿它比前缀会对不上，尾巴会整段丢掉。
		if rest := remainingOf(text, sentText(res, gate)); rest != "" {
			sse.SendContent(rest)
		}
		if len(toolCalls) > 0 {
			sse.SendToolCalls(toolCalls)
		}
		sse.Finish(finish, usage)
		return
	}

	writeJSON(w, 200, map[string]interface{}{
		"id":      cid,
		"object":  "chat.completion",
		"created": created,
		"model":   modelName,
		"choices": []map[string]interface{}{{
			"index":         0,
			"message":       msg,
			"finish_reason": finish,
		}},
		"usage": usageOf(prompt, text, res),
	})
}

// statusClientClosed 是客户端先断开时记进 requests 表的状态码（沿用 nginx 的 499）。
const statusClientClosed = 499

// clientGone 判断失败是不是因为客户端已经断开；是的话记一条 499 并返回 true。
//
// 这时连接已经没了，再写 502 / 流错误没人收。记成 502 会让「用户自己取消」看起来
// 像上游故障；499 + "client disconnected" 在面板的失败列表里一眼能分清。
func clientGone(r *http.Request, endpoint, model, prompt string, res *StreamResult, stream bool) bool {
	if r.Context().Err() == nil {
		return false
	}
	recordRequestFor(r, endpoint, model, prompt, "", res, statusClientClosed, "client disconnected", stream)
	return true
}

// usageOf 是 buildUsageWithReasoning 的便捷包装，res 可能为 nil。
func usageOf(prompt, text string, res *StreamResult) map[string]int {
	r := ""
	if res != nil {
		r = res.Reasoning
	}
	return buildUsageWithReasoning(prompt, text, r, false)
}

// remainingText 返回最终文本里还没通过 onDelta 发出去的部分。
// 真流式下通常只剩末尾一点或为空；没走真流式时 Emitted 为空，返回全文。
func remainingText(text string, res *StreamResult) string {
	if res == nil {
		return text
	}
	return remainingOf(text, res.Emitted)
}

// sentText 返回本次实际发给客户端的正文。
// 没走围栏闸门时就是 deltaTracker 发出的那些；走了闸门时以闸门为准 ——
// 闸门扣掉了围栏，跟 res.Emitted 不是同一份文本。
func sentText(res *StreamResult, gate *toolFenceGate) string {
	if gate != nil {
		return gate.Sent()
	}
	if res == nil {
		return ""
	}
	return res.Emitted
}

// remainingOf 返回 full 里还没发出去的尾巴。emitted 为空时返回全文。
func remainingOf(full, emitted string) string {
	if emitted == "" {
		return full
	}
	if strings.HasPrefix(full, emitted) {
		return full[len(emitted):]
	}
	// 前缀对不上（上游中途改写过）：已发的收不回，从对齐点接着补发，只差改写那几个字，
	// 不整段丢（#135）。
	resume, cp, cost := resyncOffset(emitted, full)
	logf("[stream] 收尾：已发内容不是最终正文的前缀，从对齐点续发（已发 %d 字节，最终 %d 字节，公共前缀 %d 字节，续发点 %d，对齐代价 %d）",
		len(emitted), len(full), cp, resume, cost)
	return full[resume:]
}

// handleResponses implements OpenAI's /v1/responses (Codex CLI format).
func handleResponses(w http.ResponseWriter, r *http.Request) {
	_, r = ensureRequestID(w, r)
	body, status, err := readAPIBody(w, r)
	if err != nil {
		writeJSON(w, status, map[string]interface{}{"error": map[string]string{"message": err.Error()}})
		return
	}
	var req map[string]interface{}
	if err := json.Unmarshal(body, &req); err != nil {
		writeJSON(w, 400, map[string]interface{}{"error": map[string]string{"message": "invalid JSON"}})
		return
	}

	modelInput := getStr(req, "model")
	if modelInput == "" {
		modelInput = rtCfg().DefaultModel
	}
	modelName, modelCfg, err := resolveModel(modelInput)
	if err != nil {
		writeJSON(w, 400, map[string]interface{}{"error": map[string]string{"message": err.Error()}})
		return
	}
	if rp, ok := req["reasoning"].(map[string]interface{}); ok {
		modelCfg = withThinking(modelName, modelCfg, effortThinking(getStr(rp, "effort")))
	}

	messages := responsesToMessages(req)

	toolsRaw, _ := req["tools"].([]interface{})
	var tools []map[string]interface{}
	for _, t := range toolsRaw {
		tm, ok := t.(map[string]interface{})
		if !ok {
			continue
		}
		// Normalize Responses API tool shape to Chat Completions shape.
		if getStr(tm, "type") == "function" && tm["function"] == nil {
			tools = append(tools, map[string]interface{}{
				"type": "function",
				"function": map[string]interface{}{
					"name":        getStr(tm, "name"),
					"description": getStr(tm, "description"),
					"parameters":  tm["parameters"],
				},
			})
		} else {
			tools = append(tools, tm)
		}
	}

	if err := rejectUnsupported(req, messages); err != nil {
		writeJSON(w, 400, map[string]interface{}{"error": map[string]string{
			"message": err.Error(), "type": "invalid_request_error"}})
		return
	}

	// Go 原生只读白名单上下文预算裁剪（带 X-Relay-Budget-Applied: 1 时自动跳过）
	messages, _ = applyNativeContextBudget(r, messages, tools)

	images, err := collectImagesCtx(r.Context(), messages, "")
	if err != nil {
		if clientGone(r, "responses", modelName, "", nil, false) {
			return
		}
		writeJSON(w, 400, map[string]interface{}{"error": map[string]string{
			"message": err.Error(), "type": "invalid_request_error"}})
		return
	}

	prompt, pc := messagesToPrompt(messages, tools, req["tool_choice"])
	if strings.TrimSpace(prompt) == "" && len(images) == 0 {
		writeJSON(w, 400, map[string]interface{}{"error": map[string]string{"message": "empty input"}})
		return
	}

	stream, _ := req["stream"].(bool)
	if clientGone(r, "responses", modelName, prompt, nil, stream) {
		return
	}
	rid := "resp_" + randHex(16)
	mid := "msg_" + randHex(12)

	// Responses 流式协议要求先 response.output_item.added 声明 item，才能对它发
	// output_text.delta；漏了 Codex 这类严格客户端会报 "OutputTextDelta without active
	// item"。msgIndex/nextIdx 给每个 output item 分配序号，ensureMsg 惰性声明 message
	// item（首个 delta 时才发，纯工具调用轮不发空 message）。
	msgIndex := -1
	nextIdx := 0
	var ensureMsg func()

	// 流式要先把头和 response.created 发出去，才能边收边推 delta。
	// 代价是一旦开了流 HTTP 状态码就改不了了，上游失败只能用 response.failed
	// 事件告知 —— 跟 /v1/chat/completions 那条路的取舍一致。
	var writeEvent func(string, interface{})
	var emitDelta func(string)
	var gate *toolFenceGate
	var onDelta func(string)
	var ka *streamKeepalive
	if stream {
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-cache")
		w.Header().Set("X-Accel-Buffering", "no") // 关掉反代对 SSE 的缓冲，见 sse.go
		w.Header().Set("Access-Control-Allow-Origin", "*")
		w.WriteHeader(200)
		flusher, _ := w.(http.Flusher)
		writeEvent = func(eventType string, payload interface{}) {
			pj, _ := json.Marshal(payload)
			fmt.Fprintf(w, "event: %s\ndata: %s\n\n", eventType, pj)
			if flusher != nil {
				flusher.Flush()
			}
		}
		writeEvent("response.created", map[string]interface{}{
			"type": "response.created",
			"response": map[string]interface{}{
				"id":     rid,
				"object": "response",
				"status": "in_progress",
				"model":  modelName,
				"output": []interface{}{},
			},
		})
		ensureMsg = func() {
			if msgIndex >= 0 {
				return
			}
			msgIndex = nextIdx
			nextIdx++
			writeEvent("response.output_item.added", map[string]interface{}{
				"type":         "response.output_item.added",
				"output_index": msgIndex,
				"item": map[string]interface{}{
					"id": mid, "type": "message", "role": "assistant",
					"status": "in_progress", "content": []interface{}{},
				},
			})
			writeEvent("response.content_part.added", map[string]interface{}{
				"type": "response.content_part.added", "item_id": mid,
				"output_index": msgIndex, "content_index": 0,
				"part": map[string]interface{}{"type": "output_text", "text": "", "annotations": []interface{}{}},
			})
		}
		emitDelta = func(d string) {
			ensureMsg()
			writeEvent("response.output_text.delta", map[string]interface{}{
				"type":          "response.output_text.delta",
				"item_id":       mid,
				"output_index":  msgIndex,
				"content_index": 0,
				"delta":         d,
			})
		}
		// 跟 chat 那条路同一套围栏闸门：带 tools 时只放行确定不在围栏里的部分。
		if len(tools) == 0 {
			onDelta = emitDelta
		} else {
			gate = newToolFenceGate(emitDelta)
			onDelta = gate.Push
		}
		// 这条路响应头一开始就发了，保活没有锁状态码的代价。
		ka = startKeepalive(func() {
			fmt.Fprint(w, ": ping\n\n")
			if flusher != nil {
				flusher.Flush()
			}
		})
		onDelta = ka.guard(onDelta)
	}

	// onReasoning 传 nil：Responses API 有自己的 reasoning 事件形状，跟 chat 的
	// reasoning_content 不通用，这条路目前不暴露思考链。
	var text string
	var toolCalls []ToolCall
	var res *StreamResult
	multiTurn := rtCfg().MultiTurn && len(images) == 0 && modelCfg.Tool == 0
	scope := conversationRequestScope(r, getStr(req, "prompt_cache_key"), getStr(req, "user"))
	text, toolCalls, res, err = runResponsesCall(r.Context(), multiTurn, messages, prompt, pc, modelCfg, tools, req["tool_choice"], images, onDelta, scope)
	ka.Stop()
	if err != nil {
		if clientGone(r, "responses", modelName, prompt, res, stream) {
			return
		}
		mde, downgraded := err.(*ModelDowngradedError)
		status := 502
		if downgraded {
			status = 429
		}
		recordRequestFor(r, "responses", modelName, prompt, "", res, status, err.Error(), stream)
		if stream {
			errObj := map[string]string{"message": err.Error()}
			if downgraded {
				errObj["code"] = "model_downgraded"
			}
			writeEvent("response.failed", map[string]interface{}{
				"type": "response.failed",
				"response": map[string]interface{}{
					"id":     rid,
					"object": "response",
					"status": "failed",
					"model":  modelName,
					"error":  errObj,
				},
			})
			return
		}
		if downgraded {
			writeModelDowngraded(w, mde)
			return
		}
		if ptl, ok := err.(*PromptTooLongError); ok {
			// 明确报 400 而不是发出去让上游把用户的问题截掉 —— 那样客户端拿到的是
			// 一个答非所问的 200，根本看不出请求其实没送到。
			writeJSON(w, 400, map[string]interface{}{"error": map[string]string{
				"message": ptl.Error(), "type": "invalid_request_error",
				"code": "context_length_exceeded"}})
			return
		}
		if rle, ok := err.(*RateLimitError); ok {
			writeJSON(w, 429, map[string]interface{}{"error": map[string]string{
				"message": rle.Error(),
				"type":    "rate_limit_exceeded",
				"code":    "ip_slot_full",
			}})
			return
		}
		writeJSON(w, 502, map[string]interface{}{"error": map[string]string{"message": "upstream error: " + err.Error()}})
		return
	}

	var output []map[string]interface{}
	for _, tc := range toolCalls {
		output = append(output, map[string]interface{}{
			"type":      "function_call",
			"id":        tc.ID,
			"call_id":   tc.ID,
			"name":      tc.Function.Name,
			"arguments": tc.Function.Arguments,
			"status":    "completed",
		})
	}
	if text != "" || len(toolCalls) == 0 {
		output = append(output, map[string]interface{}{
			"type":   "message",
			"id":     mid,
			"role":   "assistant",
			"status": "completed",
			"content": []map[string]interface{}{{
				"type":        "output_text",
				"text":        text,
				"annotations": []interface{}{},
			}},
		})
	}

	recordRequestFor(r, "responses", modelName, prompt, text, res, 200, "", stream)
	if stream {
		// 补上闸门扣住、或前缀 diff 跳过的尾巴，再发终态事件。
		if rest := remainingOf(text, sentText(res, gate)); rest != "" {
			emitDelta(rest)
		}
		for _, item := range output {
			switch item["type"] {
			case "function_call":
				// 工具调用 item 也要 added → done 包起来，Codex 才认。
				idx := nextIdx
				nextIdx++
				writeEvent("response.output_item.added", map[string]interface{}{
					"type": "response.output_item.added", "output_index": idx, "item": item,
				})
				writeEvent("response.function_call_arguments.done", map[string]interface{}{
					"type":      "response.function_call_arguments.done",
					"item_id":   item["id"],
					"call_id":   item["call_id"],
					"name":      item["name"],
					"arguments": item["arguments"],
				})
				writeEvent("response.output_item.done", map[string]interface{}{
					"type": "response.output_item.done", "output_index": idx, "item": item,
				})
			case "message":
				ensureMsg() // 没有 delta 但有正文时，这里补声明 message item
				if cps, ok := item["content"].([]map[string]interface{}); ok {
					for ci, cp := range cps {
						writeEvent("response.output_text.done", map[string]interface{}{
							"type":          "response.output_text.done",
							"item_id":       item["id"],
							"output_index":  msgIndex,
							"content_index": ci,
							"text":          cp["text"],
						})
						writeEvent("response.content_part.done", map[string]interface{}{
							"type": "response.content_part.done", "item_id": item["id"],
							"output_index": msgIndex, "content_index": ci,
							"part": map[string]interface{}{"type": "output_text", "text": cp["text"], "annotations": []interface{}{}},
						})
					}
				}
				writeEvent("response.output_item.done", map[string]interface{}{
					"type": "response.output_item.done", "output_index": msgIndex, "item": item,
				})
			}
		}
		respObj := map[string]interface{}{
			"id":     rid,
			"object": "response",
			"status": "completed",
			"model":  modelName,
			"output": output,
			"usage":  buildUsage(prompt, text, true),
		}
		writeEvent("response.completed", map[string]interface{}{
			"type":     "response.completed",
			"response": respObj,
		})
		return
	}

	writeJSON(w, 200, map[string]interface{}{
		"id":         rid,
		"object":     "response",
		"created_at": time.Now().Unix(),
		"status":     "completed",
		"model":      modelName,
		"output":     output,
		"usage":      buildUsage(prompt, text, true),
	})
}
