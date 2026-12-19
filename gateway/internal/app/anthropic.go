package app

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"fmt"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

// anthropicBillingHeaderRe 与 anthropicConventionsRe 仅用于 /v1/messages 系统提示词卫生清理，
// 去除第三方客户端附带的计费头与冲突系统约定块，不影响 OpenAI/Gemini 路由。
var (
	anthropicBillingHeaderRe = regexp.MustCompile(`(?im)^[ \t]*(?:x-[a-z0-9_-]*billing[a-z0-9_-]*|[a-z0-9_-]+-billing-(?:header|metadata|token|info)):[^\n]*|^[ \t]*x-[a-z0-9_-]+:[^\n]*(?:cc_version|cc_entrypoint|cch=)[^\n]*|x-anthropic-billing-header:[^\n]*`)
	anthropicConventionsRe   = regexp.MustCompile(`(?is)<system[-_]conventions\b[^>]*>.*?</system[-_]conventions\s*>`)
	anthropicMultiNewlineRe  = regexp.MustCompile(`\n{3,}`)
)

var anthropicServerToolPrefixes = []string{
	"web_search_",
	"web_fetch_",
	"code_execution_",
	"tool_search_tool_",
	"advisor_",
}

func isAnthropicServerTool(kind string) bool {
	low := strings.ToLower(strings.TrimSpace(kind))
	if low == "" {
		return false
	}
	for _, p := range anthropicServerToolPrefixes {
		if strings.HasPrefix(low, p) {
			return true
		}
	}
	return strings.Contains(low, "toolset")
}

func sanitizeAnthropicSystemPrompt(text string) string {
	if strings.TrimSpace(text) == "" {
		return ""
	}
	s := anthropicBillingHeaderRe.ReplaceAllString(text, "")
	s = anthropicConventionsRe.ReplaceAllString(s, "")
	s = anthropicMultiNewlineRe.ReplaceAllString(s, "\n\n")
	return strings.TrimSpace(s)
}

func anthropicErrorTypeForStatus(status int) string {
	switch status {
	case 400, 422:
		return "invalid_request_error"
	case 401:
		return "authentication_error"
	case 403:
		return "permission_error"
	case 404:
		return "not_found_error"
	case 413:
		return "request_too_large"
	case 429:
		return "rate_limit_error"
	case 529:
		return "overloaded_error"
	default:
		return "api_error"
	}
}

func writeAnthropicError(w http.ResponseWriter, status int, errType, msg string) {
	if errType == "" {
		errType = anthropicErrorTypeForStatus(status)
	}
	if msg == "" {
		msg = fmt.Sprintf("HTTP %d", status)
	}
	writeJSON(w, status, map[string]interface{}{
		"type": "error",
		"error": map[string]string{
			"type":    errType,
			"message": msg,
		},
	})
}

func writeAnthropicCallError(w http.ResponseWriter, err error) {
	switch e := err.(type) {
	case *ModelDowngradedError:
		w.Header().Set("Retry-After", strconv.Itoa(retryAfterSecondsForModelDowngrade(e)))
		writeAnthropicError(w, 429, "rate_limit_error", e.Error())
	case *PromptTooLongError:
		writeAnthropicError(w, 400, "invalid_request_error", e.Error())
	case *RateLimitError:
		writeAnthropicError(w, 429, "rate_limit_error", e.Error())
	default:
		writeAnthropicError(w, 502, "api_error", "upstream error: "+err.Error())
	}
}

// requireAnthropicAPIKey 与 requireAPIKey 共用同一把 API key，
// 支持 x-api-key 与 Authorization: Bearer <key>，鉴权失败返回标准 Anthropic 401 错误信封。
func requireAnthropicAPIKey(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		key := getAPIKey()
		if key == "" {
			next(w, r)
			return
		}
		got := strings.TrimSpace(r.Header.Get("x-api-key"))
		if got == "" {
			if h := strings.TrimSpace(r.Header.Get("Authorization")); len(h) >= 7 && strings.EqualFold(h[:7], "Bearer ") {
				got = strings.TrimSpace(h[7:])
			}
		}
		if got == "" || subtle.ConstantTimeCompare([]byte(got), []byte(key)) != 1 {
			writeAnthropicError(w, 401, "authentication_error",
				"Invalid API key. Set x-api-key or Authorization: Bearer <key> header.")
			return
		}
		next(w, r)
	}
}

// handleAnthropicRoute 挂载到 /v1/messages：统一注入 X-Request-ID、处理 OPTIONS/405 与鉴权。
func handleAnthropicRoute(w http.ResponseWriter, r *http.Request) {
	_, r = ensureRequestID(w, r)
	if r.Method == "OPTIONS" {
		handleOptions(w, r)
		return
	}
	requireAnthropicAPIKey(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" {
			writeAnthropicError(w, 405, "invalid_request_error", "method not allowed")
			return
		}
		handleAnthropicMessages(w, r)
	})(w, r)
}

func parseAnthropicSystem(raw interface{}) string {
	switch v := raw.(type) {
	case string:
		return sanitizeAnthropicSystemPrompt(v)
	case []interface{}:
		var parts []string
		for _, item := range v {
			switch blk := item.(type) {
			case string:
				if strings.TrimSpace(blk) != "" {
					parts = append(parts, blk)
				}
			case map[string]interface{}:
				if strings.EqualFold(getStr(blk, "type"), "text") {
					if txt := getStr(blk, "text"); txt != "" {
						parts = append(parts, txt)
					}
				}
			}
		}
		return sanitizeAnthropicSystemPrompt(strings.Join(parts, "\n\n"))
	default:
		return ""
	}
}

func stringifyAnthropicToolResult(raw interface{}) string {
	if raw == nil {
		return ""
	}
	switch v := raw.(type) {
	case string:
		return v
	case []interface{}:
		var parts []string
		for _, item := range v {
			switch blk := item.(type) {
			case string:
				parts = append(parts, blk)
			case map[string]interface{}:
				btype := strings.ToLower(strings.TrimSpace(getStr(blk, "type")))
				switch btype {
				case "text":
					parts = append(parts, getStr(blk, "text"))
				case "image":
					src, _ := blk["source"].(map[string]interface{})
					mt := getStr(src, "media_type")
					if mt == "" {
						mt = "image"
					}
					parts = append(parts, fmt.Sprintf("[image:%s]", mt))
				default:
					parts = append(parts, compactJSON(blk))
				}
			default:
				parts = append(parts, fmt.Sprint(item))
			}
		}
		return strings.Join(parts, "\n")
	default:
		return compactJSON(v)
	}
}

func anthropicImageBlockToPart(blk map[string]interface{}) (map[string]interface{}, bool) {
	src, ok := blk["source"].(map[string]interface{})
	if !ok {
		return nil, false
	}
	stype := strings.ToLower(strings.TrimSpace(getStr(src, "type")))
	switch stype {
	case "base64":
		data := getStr(src, "data")
		if data == "" {
			return nil, false
		}
		mt := strings.TrimSpace(getStr(src, "media_type"))
		if mt == "" {
			mt = "image/png"
		}
		return map[string]interface{}{
			"type":      "image_url",
			"image_url": map[string]interface{}{"url": fmt.Sprintf("data:%s;base64,%s", mt, data)},
		}, true
	case "url":
		u := strings.TrimSpace(getStr(src, "url"))
		if u == "" {
			return nil, false
		}
		return map[string]interface{}{
			"type":      "image_url",
			"image_url": map[string]interface{}{"url": u},
		}, true
	default:
		return nil, false
	}
}

func anthropicBuiltInTool(tool map[string]interface{}, kind string) (string, string, map[string]interface{}, bool) {
	k := strings.TrimSpace(kind)
	switch {
	case strings.HasPrefix(k, "bash_"):
		return "bash",
			"Run a shell command in a persistent bash session. Set restart to true to restart the session.",
			map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"command": map[string]interface{}{"type": "string"},
					"restart": map[string]interface{}{"type": "boolean"},
				},
			}, true
	case strings.HasPrefix(k, "text_editor_"):
		cmds := []string{"view", "create", "str_replace", "insert"}
		if k == "text_editor_20241022" || k == "text_editor_20250124" {
			cmds = append(cmds, "undo_edit")
		}
		return "str_replace_editor",
			"View, create and edit text files.",
			map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"command":     map[string]interface{}{"type": "string", "enum": cmds},
					"path":        map[string]interface{}{"type": "string"},
					"file_text":   map[string]interface{}{"type": "string"},
					"old_str":     map[string]interface{}{"type": "string"},
					"new_str":     map[string]interface{}{"type": "string"},
					"insert_line": map[string]interface{}{"type": "integer"},
					"insert_text": map[string]interface{}{"type": "string"},
					"view_range":  map[string]interface{}{"type": "array", "items": map[string]interface{}{"type": "integer"}},
				},
				"required": []string{"command", "path"},
			}, true
	case strings.HasPrefix(k, "memory_"):
		return "memory",
			"Read and write persistent memory files.",
			map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"command":  map[string]interface{}{"type": "string", "enum": []string{"view", "create", "str_replace", "insert", "delete", "rename"}},
					"path":     map[string]interface{}{"type": "string"},
					"old_path": map[string]interface{}{"type": "string"},
					"new_path": map[string]interface{}{"type": "string"},
				},
				"required": []string{"command"},
			}, true
	case strings.HasPrefix(k, "computer_"):
		return "computer",
			"Interact with a computer via mouse, keyboard, and screenshots.",
			map[string]interface{}{
				"type": "object",
				"properties": map[string]interface{}{
					"action":     map[string]interface{}{"type": "string"},
					"coordinate": map[string]interface{}{"type": "array", "items": map[string]interface{}{"type": "integer"}},
					"text":       map[string]interface{}{"type": "string"},
				},
				"required": []string{"action"},
			}, true
	default:
		return "", "", nil, false
	}
}

func convertAnthropicTools(raw interface{}) []map[string]interface{} {
	list, ok := raw.([]interface{})
	if !ok || len(list) == 0 {
		return nil
	}
	var out []map[string]interface{}
	for _, item := range list {
		tm, ok := item.(map[string]interface{})
		if !ok {
			continue
		}
		kind := strings.TrimSpace(getStr(tm, "type"))
		if isAnthropicServerTool(kind) {
			continue
		}
		if defName, defDesc, schema, ok := anthropicBuiltInTool(tm, kind); ok {
			name := strings.TrimSpace(getStr(tm, "name"))
			if name == "" {
				name = defName
			}
			desc := getStr(tm, "description")
			if desc == "" {
				desc = defDesc
			}
			spec := map[string]interface{}{
				"type": "function",
				"function": map[string]interface{}{
					"name":        name,
					"description": desc,
					"parameters":  schema,
				},
			}
			if ann, ok := tm["annotations"]; ok {
				spec["annotations"] = ann
			}
			if ro, ok := tm["read_only"]; ok {
				spec["read_only"] = ro
			}
			out = append(out, spec)
			continue
		}

		name := strings.TrimSpace(getStr(tm, "name"))
		if name == "" {
			continue
		}
		params, ok := tm["input_schema"].(map[string]interface{})
		if !ok || params == nil {
			params = map[string]interface{}{"type": "object", "properties": map[string]interface{}{}}
		}
		fn := map[string]interface{}{
			"name":       name,
			"parameters": params,
		}
		if desc := getStr(tm, "description"); desc != "" {
			fn["description"] = desc
		}
		spec := map[string]interface{}{
			"type":     "function",
			"function": fn,
		}
		if ann, ok := tm["annotations"]; ok {
			spec["annotations"] = ann
		}
		if ro, ok := tm["read_only"]; ok {
			spec["read_only"] = ro
		}
		out = append(out, spec)
	}
	return out
}

func mapAnthropicThinking(req map[string]interface{}) (thinkingChoice, bool) {
	outCfg, _ := req["output_config"].(map[string]interface{})
	rawEffort := strings.ToLower(strings.TrimSpace(getStr(outCfg, "effort")))

	if th, ok := req["thinking"].(map[string]interface{}); ok {
		ttype := strings.ToLower(strings.TrimSpace(getStr(th, "type")))
		switch ttype {
		case "disabled":
			return thinkingOff, false
		case "enabled":
			if bt, ok := th["budget_tokens"].(float64); ok && bt == 0 {
				return thinkingOff, false
			}
			return thinkingHigh, true
		case "adaptive":
			if rawEffort == "max" {
				return thinkingHigh, true
			}
			if rawEffort != "" {
				return effortThinking(rawEffort), true
			}
			return thinkingAsModel, true
		}
	}
	if rawEffort == "max" {
		return thinkingHigh, true
	}
	if rawEffort != "" {
		return effortThinking(rawEffort), true
	}
	return thinkingAsModel, true
}

func convertAnthropicToolChoice(raw interface{}, tools []map[string]interface{}) (interface{}, error) {
	if raw == nil {
		return nil, nil
	}
	switch v := raw.(type) {
	case string:
		switch strings.ToLower(strings.TrimSpace(v)) {
		case "auto":
			if len(tools) > 0 {
				return "auto", nil
			}
			return nil, nil
		case "any":
			if len(tools) == 0 {
				return nil, fmt.Errorf("tool_choice 'any' requires at least one client tool")
			}
			return "required", nil
		case "none":
			return "none", nil
		default:
			return nil, fmt.Errorf("unsupported tool_choice: %q", v)
		}
	case map[string]interface{}:
		tctype := strings.ToLower(strings.TrimSpace(getStr(v, "type")))
		switch tctype {
		case "auto":
			if len(tools) > 0 {
				return "auto", nil
			}
			return nil, nil
		case "any":
			if len(tools) == 0 {
				return nil, fmt.Errorf("tool_choice 'any' requires at least one client tool")
			}
			return "required", nil
		case "none":
			return "none", nil
		case "tool":
			name := strings.TrimSpace(getStr(v, "name"))
			if name == "" {
				return nil, fmt.Errorf("tool_choice 'tool' requires a tool name")
			}
			if len(tools) == 0 {
				return nil, fmt.Errorf("tool_choice references unknown tool %q", name)
			}
			return map[string]interface{}{
				"type":     "function",
				"function": map[string]interface{}{"name": name},
			}, nil
		default:
			return nil, fmt.Errorf("unsupported tool_choice type: %q", tctype)
		}
	default:
		return nil, fmt.Errorf("invalid tool_choice format")
	}
}

type parsedAnthropicReq struct {
	modelInput      string
	maxTokens       int
	stream          bool
	includeThoughts bool
	thinkChoice     thinkingChoice
	userID          string
	messages        []map[string]interface{}
	tools           []map[string]interface{}
	toolChoice      interface{}
}

func parseAnthropicPayload(req map[string]interface{}) (*parsedAnthropicReq, error) {
	if req == nil {
		return nil, fmt.Errorf("request body must be a JSON object")
	}
	out := &parsedAnthropicReq{
		modelInput: strings.TrimSpace(getStr(req, "model")),
	}
	if s, ok := req["stream"].(bool); ok {
		out.stream = s
	}
	if mt, ok := req["max_tokens"].(float64); ok {
		if mt < 0 {
			return nil, fmt.Errorf("max_tokens must be non-negative")
		}
		out.maxTokens = int(mt)
	}
	if meta, ok := req["metadata"].(map[string]interface{}); ok {
		out.userID = strings.TrimSpace(getStr(meta, "user_id"))
	}
	out.thinkChoice, out.includeThoughts = mapAnthropicThinking(req)

	var rawMessages []interface{}
	if rm, exists := req["messages"]; exists && rm != nil {
		arr, ok := rm.([]interface{})
		if !ok {
			return nil, fmt.Errorf("messages must be an array")
		}
		rawMessages = arr
	}

	systemText := parseAnthropicSystem(req["system"])
	if len(rawMessages) == 0 && systemText == "" {
		return nil, fmt.Errorf("messages and system cannot both be empty")
	}

	var msgs []map[string]interface{}
	if systemText != "" {
		msgs = append(msgs, map[string]interface{}{"role": "system", "content": systemText})
	}

	// 记录历史 tool_use id -> tool_name，便于给后续 role="tool" 补齐 name 给 budget.go / formatToolResult 使用。
	toolNameByID := make(map[string]string)

	for idx, rawMsg := range rawMessages {
		m, ok := rawMsg.(map[string]interface{})
		if !ok {
			return nil, fmt.Errorf("messages[%d] must be an object", idx)
		}
		role := strings.ToLower(strings.TrimSpace(getStr(m, "role")))
		if role != "user" && role != "assistant" {
			return nil, fmt.Errorf("unsupported role in messages[%d]: %q", idx, role)
		}

		content := m["content"]
		switch cv := content.(type) {
		case nil:
			msgs = append(msgs, map[string]interface{}{"role": role, "content": ""})
		case string:
			msgs = append(msgs, map[string]interface{}{"role": role, "content": cv})
		case []interface{}:
			if role == "user" {
				var toolMsgs []map[string]interface{}
				var userParts []interface{}
				var userTexts []string
				hasNonText := false

				for _, item := range cv {
					if s, ok := item.(string); ok {
						userParts = append(userParts, map[string]interface{}{"type": "text", "text": s})
						userTexts = append(userTexts, s)
						continue
					}
					blk, ok := item.(map[string]interface{})
					if !ok {
						continue
					}
					btype := strings.ToLower(strings.TrimSpace(getStr(blk, "type")))
					switch btype {
					case "tool_result":
						tuid := strings.TrimSpace(getStr(blk, "tool_use_id"))
						if tuid == "" {
							return nil, fmt.Errorf("tool_result in messages[%d] missing tool_use_id", idx)
						}
						resText := stringifyAnthropicToolResult(blk["content"])
						if isErr, ok := blk["is_error"].(bool); ok && isErr && resText != "" &&
							!strings.HasPrefix(strings.ToLower(resText), "error") {
							resText = "Error: " + resText
						}
						tm := map[string]interface{}{
							"role":         "tool",
							"tool_call_id": tuid,
							"content":      resText,
						}
						if tn := toolNameByID[tuid]; tn != "" {
							tm["name"] = tn
						}
						toolMsgs = append(toolMsgs, tm)
					case "text":
						if txt, ok := blk["text"].(string); ok {
							userParts = append(userParts, map[string]interface{}{"type": "text", "text": txt})
							userTexts = append(userTexts, txt)
						}
					case "image":
						part, ok := anthropicImageBlockToPart(blk)
						if !ok {
							return nil, fmt.Errorf("invalid image block in messages[%d]", idx)
						}
						userParts = append(userParts, part)
						hasNonText = true
					case "document":
						src, _ := blk["source"].(map[string]interface{})
						st := strings.ToLower(strings.TrimSpace(getStr(src, "type")))
						switch st {
						case "text":
							if txt := getStr(src, "data"); txt != "" {
								userParts = append(userParts, map[string]interface{}{"type": "text", "text": txt})
								userTexts = append(userTexts, txt)
							}
						case "base64":
							data := getStr(src, "data")
							if data != "" {
								mt := getStr(src, "media_type")
								if mt == "" {
									mt = "application/pdf"
								}
								fname := getStr(blk, "title")
								if fname == "" {
									fname = "document.bin"
								}
								userParts = append(userParts, map[string]interface{}{
									"type": "file",
									"file": map[string]interface{}{
										"filename":  fname,
										"mime_type": mt,
										"file_data": fmt.Sprintf("data:%s;base64,%s", mt, data),
									},
								})
								hasNonText = true
							}
						}
					}
				}
				msgs = append(msgs, toolMsgs...)
				if len(userParts) > 0 {
					if hasNonText {
						msgs = append(msgs, map[string]interface{}{"role": "user", "content": userParts})
					} else {
						msgs = append(msgs, map[string]interface{}{"role": "user", "content": strings.Join(userTexts, "\n")})
					}
				} else if len(toolMsgs) == 0 {
					msgs = append(msgs, map[string]interface{}{"role": "user", "content": ""})
				}
			} else {
				// assistant
				var textParts []string
				var thinkingParts []string
				var toolCalls []interface{}
				for _, item := range cv {
					if s, ok := item.(string); ok {
						textParts = append(textParts, s)
						continue
					}
					blk, ok := item.(map[string]interface{})
					if !ok {
						continue
					}
					btype := strings.ToLower(strings.TrimSpace(getStr(blk, "type")))
					switch btype {
					case "text":
						if txt, ok := blk["text"].(string); ok {
							textParts = append(textParts, txt)
						}
					case "thinking":
						if th := getStr(blk, "thinking"); th != "" {
							thinkingParts = append(thinkingParts, th)
						}
					case "tool_use":
						tname := strings.TrimSpace(getStr(blk, "name"))
						if tname == "" {
							return nil, fmt.Errorf("tool_use in messages[%d] missing name", idx)
						}
						tid := strings.TrimSpace(getStr(blk, "id"))
						if tid == "" {
							tid = "toolu_" + randHex(8)
						}
						toolNameByID[tid] = tname
						var argsStr string
						if inpStr, ok := blk["input"].(string); ok {
							argsStr = inpStr
						} else if blk["input"] != nil {
							argsStr = compactJSON(blk["input"])
						}
						if argsStr == "" {
							argsStr = "{}"
						}
						toolCalls = append(toolCalls, map[string]interface{}{
							"id":   tid,
							"type": "function",
							"function": map[string]interface{}{
								"name":      tname,
								"arguments": argsStr,
							},
						})
					}
				}
				asst := map[string]interface{}{"role": "assistant"}
				joined := strings.Join(textParts, "")
				if len(toolCalls) > 0 {
					if joined != "" {
						asst["content"] = joined
					} else {
						asst["content"] = nil
					}
					asst["tool_calls"] = toolCalls
				} else {
					asst["content"] = joined
				}
				if len(thinkingParts) > 0 {
					asst["reasoning_content"] = strings.Join(thinkingParts, "\n")
				}
				msgs = append(msgs, asst)
			}
		default:
			return nil, fmt.Errorf("messages[%d].content must be a string or array", idx)
		}
	}

	tools := convertAnthropicTools(req["tools"])
	toolChoice, err := convertAnthropicToolChoice(req["tool_choice"], tools)
	if err != nil {
		return nil, err
	}
	out.messages = msgs
	out.tools = tools
	out.toolChoice = toolChoice
	return out, nil
}

// citeStreamFilter 在流式增量写出前做跨 chunk 的 [cite: ...] 剥离，防残片泄漏。
type citeStreamFilter struct {
	buf string
}

func (f *citeStreamFilter) Push(delta string) string {
	if delta == "" {
		return ""
	}
	combined := stripCiteMarkers(f.buf + delta)
	safe := holdTrailingCitePartial(combined)
	f.buf = combined[len(safe):]
	return safe
}

func (f *citeStreamFilter) Flush() string {
	if f.buf == "" {
		return ""
	}
	out := stripCiteMarkers(f.buf)
	f.buf = ""
	return out
}

// anthropicSSEWriter 负责输出严格符合 Anthropic Messages API 规范的 SSE 事件流：
//   - 延迟提交响应头（首个真实块到达前不锁死 HTTP 200，失败可回真实错误状态码）
//   - 事件序列：message_start → content_block_start/delta/stop → message_delta → message_stop
//   - 晚到思考帧丢弃：一旦进入 text 或 tool_use 块，后续到达的 thinking 增量一律丢弃
//   - 流式 [cite] 剥离
type anthropicSSEWriter struct {
	w                   http.ResponseWriter
	flusher             http.Flusher
	msgID               string
	model               string
	inputTokens         int
	includeThoughts     bool
	started             bool
	finished            bool
	sawOutput           bool
	sawToolUse          bool
	nextBlockIndex      int
	openBlockIndex      int
	openBlockType       string // "" | "thinking" | "text" | "tool_use"
	textCite            citeStreamFilter
	thinkCite           citeStreamFilter
	droppedLateThinking int
}

func newAnthropicSSEWriter(w http.ResponseWriter, msgID, model string, inputTokens int, includeThoughts bool) *anthropicSSEWriter {
	f, _ := w.(http.Flusher)
	return &anthropicSSEWriter{
		w:               w,
		flusher:         f,
		msgID:           msgID,
		model:           model,
		inputTokens:     inputTokens,
		includeThoughts: includeThoughts,
		openBlockIndex:  -1,
	}
}

func (s *anthropicSSEWriter) Started() bool { return s.started }

func (s *anthropicSSEWriter) DroppedLateThinking() int { return s.droppedLateThinking }

func (s *anthropicSSEWriter) writeEvent(eventName string, payload interface{}) {
	b, _ := json.Marshal(payload)
	fmt.Fprintf(s.w, "event: %s\ndata: %s\n\n", eventName, b)
	if s.flusher != nil {
		s.flusher.Flush()
	}
}

func (s *anthropicSSEWriter) ensureStart() {
	if s.started {
		return
	}
	s.started = true
	s.w.Header().Set("Content-Type", "text/event-stream")
	s.w.Header().Set("Cache-Control", "no-cache")
	s.w.Header().Set("Connection", "keep-alive")
	s.w.Header().Set("X-Accel-Buffering", "no")
	s.w.Header().Set("Access-Control-Allow-Origin", "*")
	s.w.WriteHeader(200)
	s.writeEvent("message_start", map[string]interface{}{
		"type": "message_start",
		"message": map[string]interface{}{
			"id":            s.msgID,
			"type":          "message",
			"role":          "assistant",
			"model":         s.model,
			"content":       []interface{}{},
			"stop_reason":   nil,
			"stop_sequence": nil,
			"usage": map[string]int{
				"input_tokens":  s.inputTokens,
				"output_tokens": 0,
			},
		},
	})
}

func (s *anthropicSSEWriter) flushCurrentBlockCite() {
	switch s.openBlockType {
	case "thinking":
		if rem := s.thinkCite.Flush(); rem != "" {
			s.writeEvent("content_block_delta", map[string]interface{}{
				"type":  "content_block_delta",
				"index": s.openBlockIndex,
				"delta": map[string]string{
					"type":     "thinking_delta",
					"thinking": rem,
				},
			})
		}
	case "text":
		if rem := s.textCite.Flush(); rem != "" {
			s.writeEvent("content_block_delta", map[string]interface{}{
				"type":  "content_block_delta",
				"index": s.openBlockIndex,
				"delta": map[string]string{
					"type": "text_delta",
					"text": rem,
				},
			})
		}
	}
}

func (s *anthropicSSEWriter) closeOpenBlock() {
	if s.openBlockIndex < 0 {
		return
	}
	s.flushCurrentBlockCite()
	s.writeEvent("content_block_stop", map[string]interface{}{
		"type":  "content_block_stop",
		"index": s.openBlockIndex,
	})
	s.openBlockIndex = -1
	s.openBlockType = ""
}

func (s *anthropicSSEWriter) openThinkingBlock() {
	s.ensureStart()
	if s.openBlockType == "thinking" {
		return
	}
	s.closeOpenBlock()
	idx := s.nextBlockIndex
	s.nextBlockIndex++
	s.openBlockIndex = idx
	s.openBlockType = "thinking"
	s.writeEvent("content_block_start", map[string]interface{}{
		"type":  "content_block_start",
		"index": idx,
		"content_block": map[string]interface{}{
			"type":     "thinking",
			"thinking": "",
		},
	})
}

func (s *anthropicSSEWriter) openTextBlock() {
	s.ensureStart()
	if s.openBlockType == "text" {
		return
	}
	s.closeOpenBlock()
	idx := s.nextBlockIndex
	s.nextBlockIndex++
	s.openBlockIndex = idx
	s.openBlockType = "text"
	s.writeEvent("content_block_start", map[string]interface{}{
		"type":  "content_block_start",
		"index": idx,
		"content_block": map[string]interface{}{
			"type": "text",
			"text": "",
		},
	})
}

// SendThinking 发送思考链增量；若已开始正文或工具输出，则丢弃晚到的思考帧。
func (s *anthropicSSEWriter) SendThinking(delta string) {
	if delta == "" || s.finished {
		return
	}
	if s.sawOutput {
		s.droppedLateThinking++
		return
	}
	if !s.includeThoughts {
		return
	}
	clean := s.thinkCite.Push(delta)
	if clean == "" {
		return
	}
	s.openThinkingBlock()
	s.writeEvent("content_block_delta", map[string]interface{}{
		"type":  "content_block_delta",
		"index": s.openBlockIndex,
		"delta": map[string]string{
			"type":     "thinking_delta",
			"thinking": clean,
		},
	})
}

// SendText 发送正文增量；立即标记 sawOutput=true 以拦截后续晚到思考帧。
func (s *anthropicSSEWriter) SendText(delta string) {
	if delta == "" || s.finished {
		return
	}
	s.sawOutput = true
	clean := s.textCite.Push(delta)
	if clean == "" {
		return
	}
	s.openTextBlock()
	s.writeEvent("content_block_delta", map[string]interface{}{
		"type":  "content_block_delta",
		"index": s.openBlockIndex,
		"delta": map[string]string{
			"type": "text_delta",
			"text": clean,
		},
	})
}

// SendToolCalls 发送一个或多个 tool_use 内容块，每个块完整走 start -> input_json_delta -> stop。
func (s *anthropicSSEWriter) SendToolCalls(calls []ToolCall) {
	if len(calls) == 0 || s.finished {
		return
	}
	s.sawOutput = true
	s.sawToolUse = true
	s.ensureStart()
	s.closeOpenBlock()
	for _, tc := range calls {
		idx := s.nextBlockIndex
		s.nextBlockIndex++
		tid := tc.ID
		if tid == "" {
			tid = "toolu_" + randHex(8)
		}
		s.writeEvent("content_block_start", map[string]interface{}{
			"type":  "content_block_start",
			"index": idx,
			"content_block": map[string]interface{}{
				"type":  "tool_use",
				"id":    tid,
				"name":  tc.Function.Name,
				"input": map[string]interface{}{},
			},
		})
		args := strings.TrimSpace(tc.Function.Arguments)
		if args == "" {
			args = "{}"
		}
		s.writeEvent("content_block_delta", map[string]interface{}{
			"type":  "content_block_delta",
			"index": idx,
			"delta": map[string]string{
				"type":         "input_json_delta",
				"partial_json": args,
			},
		})
		s.writeEvent("content_block_stop", map[string]interface{}{
			"type":  "content_block_stop",
			"index": idx,
		})
	}
}

func (s *anthropicSSEWriter) Ping() {
	if s.finished {
		return
	}
	s.ensureStart()
	s.writeEvent("ping", map[string]string{"type": "ping"})
}

func (s *anthropicSSEWriter) Finish(stopReason string, outputTokens int) {
	if s.finished {
		return
	}
	s.finished = true
	s.ensureStart()
	// 兜底 flush 可能暂存在 cite 缓冲里的尾部片段
	if rem := s.textCite.Flush(); rem != "" {
		s.sawOutput = true
		s.openTextBlock()
		s.writeEvent("content_block_delta", map[string]interface{}{
			"type":  "content_block_delta",
			"index": s.openBlockIndex,
			"delta": map[string]string{
				"type": "text_delta",
				"text": rem,
			},
		})
	}
	s.closeOpenBlock()
	if stopReason == "" {
		if s.sawToolUse {
			stopReason = "tool_use"
		} else {
			stopReason = "end_turn"
		}
	}
	s.writeEvent("message_delta", map[string]interface{}{
		"type": "message_delta",
		"delta": map[string]interface{}{
			"stop_reason":   stopReason,
			"stop_sequence": nil,
		},
		"usage": map[string]int{
			"output_tokens": outputTokens,
		},
	})
	s.writeEvent("message_stop", map[string]string{"type": "message_stop"})
}

func (s *anthropicSSEWriter) Fail(err error) {
	if s.finished {
		return
	}
	s.finished = true
	s.ensureStart()
	s.closeOpenBlock()
	errType := "api_error"
	if _, ok := err.(*ModelDowngradedError); ok {
		errType = "rate_limit_error"
	} else if _, ok := err.(*RateLimitError); ok {
		errType = "rate_limit_error"
	} else if _, ok := err.(*PromptTooLongError); ok {
		errType = "invalid_request_error"
	}
	s.writeEvent("error", map[string]interface{}{
		"type": "error",
		"error": map[string]string{
			"type":    errType,
			"message": err.Error(),
		},
	})
}

type anthropicCall struct {
	ctx          context.Context
	modelName    string
	modelCfg     ModelConfig
	messages     []map[string]interface{}
	tools        []map[string]interface{}
	toolChoice   interface{}
	images       []pendingUpload
	prompt       string
	pc           promptCtx
	requestScope string
	multiTurn    bool
}

func (a *anthropicCall) run(onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
	// 单层重试纪律：直接委托底层 callGemini / callGeminiConv，不在协议层叠加任何外层重试。
	if a.multiTurn {
		text, calls, res, err := callGeminiConv(a.ctx, a.messages, a.modelCfg, a.tools, a.toolChoice, onDelta, onReasoning,
			conversationOptions{requestScope: a.requestScope})
		observeConvDrift(res, err)
		return text, calls, res, err
	}
	return callGemini(a.ctx, a.prompt, a.pc, a.modelCfg, a.tools, a.images, onDelta, onReasoning)
}

// runAnthropicCall 允许黄金回放单测替换上游调用桩。
var runAnthropicCall = func(a *anthropicCall, onDelta, onReasoning func(string)) (string, []ToolCall, *StreamResult, error) {
	return a.run(onDelta, onReasoning)
}

func parseToolInputObject(rawArgs string) map[string]interface{} {
	s := strings.TrimSpace(rawArgs)
	if s == "" {
		return map[string]interface{}{}
	}
	var obj map[string]interface{}
	if err := json.Unmarshal([]byte(s), &obj); err == nil && obj != nil {
		return obj
	}
	var anyVal interface{}
	if err := json.Unmarshal([]byte(s), &anyVal); err == nil && anyVal != nil {
		return map[string]interface{}{"value": anyVal}
	}
	return map[string]interface{}{}
}

func handleAnthropicMessages(w http.ResponseWriter, r *http.Request) {
	_, r = ensureRequestID(w, r)

	body, status, err := readAPIBody(w, r)
	if err != nil {
		writeAnthropicError(w, status, anthropicErrorTypeForStatus(status), err.Error())
		return
	}
	var rawReq map[string]interface{}
	if err := json.Unmarshal(body, &rawReq); err != nil {
		writeAnthropicError(w, 400, "invalid_request_error", "invalid JSON")
		return
	}

	parsed, err := parseAnthropicPayload(rawReq)
	if err != nil {
		writeAnthropicError(w, 400, "invalid_request_error", err.Error())
		return
	}

	modelInput := parsed.modelInput
	if modelInput == "" {
		modelInput = rtCfg().DefaultModel
	}
	modelName, modelCfg, err := resolveModel(modelInput)
	if err != nil {
		writeAnthropicError(w, 400, "invalid_request_error", err.Error())
		return
	}
	modelCfg = withThinking(modelName, modelCfg, parsed.thinkChoice)

	if err := rejectUnsupported(rawReq, parsed.messages); err != nil {
		writeAnthropicError(w, 400, "invalid_request_error", err.Error())
		return
	}

	// Go 原生只读白名单上下文预算裁剪（带 X-Relay-Budget-Applied: 1 时零开销跳过）
	budgetedMessages, _ := applyNativeContextBudget(r, parsed.messages, parsed.tools)

	images, err := collectImagesCtx(r.Context(), budgetedMessages, "")
	if err != nil {
		if clientGone(r, "anthropic.messages", modelName, "", nil, parsed.stream) {
			return
		}
		writeAnthropicError(w, 400, "invalid_request_error", err.Error())
		return
	}

	prompt, pc := messagesToPrompt(budgetedMessages, parsed.tools, parsed.toolChoice)
	if strings.TrimSpace(prompt) == "" && len(images) == 0 {
		writeAnthropicError(w, 400, "invalid_request_error", "empty prompt")
		return
	}

	if clientGone(r, "anthropic.messages", modelName, prompt, nil, parsed.stream) {
		return
	}

	msgID := fmt.Sprintf("msg_%d_%s", time.Now().UnixMilli(), randHex(12))
	inputTokens := countTokens(prompt)

	var asse *anthropicSSEWriter
	var gate *toolFenceGate
	var onDelta, onReasoning func(string)
	var ka *streamKeepalive
	if parsed.stream {
		asse = newAnthropicSSEWriter(w, msgID, modelName, inputTokens, parsed.includeThoughts)
		if parsed.includeThoughts {
			onReasoning = asse.SendThinking
		}
		if len(parsed.tools) == 0 {
			onDelta = asse.SendText
		} else {
			gate = newToolFenceGate(asse.SendText)
			onDelta = gate.Push
		}
		ka = startKeepalive(asse.Ping)
		onDelta, onReasoning = ka.guard(onDelta), ka.guard(onReasoning)
	}

	ac := &anthropicCall{
		ctx:          r.Context(),
		modelName:    modelName,
		modelCfg:     modelCfg,
		messages:     budgetedMessages,
		tools:        parsed.tools,
		toolChoice:   parsed.toolChoice,
		images:       images,
		prompt:       prompt,
		pc:           pc,
		requestScope: conversationRequestScope(r, "", parsed.userID),
		multiTurn:    rtCfg().MultiTurn && len(images) == 0 && modelCfg.Tool == 0,
	}

	text, toolCalls, res, err := runAnthropicCall(ac, onDelta, onReasoning)
	ka.Stop()
	if err != nil {
		if clientGone(r, "anthropic.messages", modelName, prompt, res, parsed.stream) {
			return
		}
		statusCode := 502
		if _, ok := err.(*ModelDowngradedError); ok {
			statusCode = 429
		} else if _, ok := err.(*RateLimitError); ok {
			statusCode = 429
		} else if _, ok := err.(*PromptTooLongError); ok {
			statusCode = 400
		}
		recordRequestFor(r, "anthropic.messages", modelName, prompt, "", res, statusCode, err.Error(), parsed.stream)
		if asse != nil && asse.Started() {
			asse.Fail(err)
			return
		}
		writeAnthropicCallError(w, err)
		return
	}

	// 统一二次兜底清理 [cite]，确保非流式与补尾都干净无引用标记
	cleanText := stripCiteMarkersOutsideFences(text)
	cleanReasoning := ""
	if res != nil && res.Reasoning != "" {
		cleanReasoning = stripCiteMarkers(res.Reasoning)
	}

	recordRequestFor(r, "anthropic.messages", modelName, prompt, cleanText, res, 200, "", parsed.stream)

	outputTokens := countTokens(stripDataURLs(cleanText))
	stopReason := "end_turn"
	if len(toolCalls) > 0 {
		stopReason = "tool_use"
	} else if parsed.maxTokens > 0 && outputTokens >= parsed.maxTokens {
		stopReason = "max_tokens"
	}

	if parsed.stream {
		// 仅在尚未开始正文/工具输出时才补发思考尾巴，严格遵守晚到思考帧丢弃原则
		if parsed.includeThoughts && cleanReasoning != "" && !asse.sawOutput {
			emittedR := ""
			if res != nil {
				emittedR = stripCiteMarkers(res.EmittedReasoning)
			}
			if rest := remainingOf(cleanReasoning, emittedR); rest != "" {
				asse.SendThinking(rest)
			}
		}
		emittedText := stripCiteMarkersOutsideFences(sentText(res, gate))
		if rest := remainingOf(cleanText, emittedText); rest != "" {
			asse.SendText(rest)
		}
		if len(toolCalls) > 0 {
			asse.SendToolCalls(toolCalls)
		}
		asse.Finish(stopReason, outputTokens)
		return
	}

	blocks := make([]map[string]interface{}, 0, 2+len(toolCalls))
	if parsed.includeThoughts && cleanReasoning != "" {
		blocks = append(blocks, map[string]interface{}{
			"type":     "thinking",
			"thinking": cleanReasoning,
		})
	}
	if cleanText != "" {
		blocks = append(blocks, map[string]interface{}{
			"type": "text",
			"text": cleanText,
		})
	}
	for _, tc := range toolCalls {
		tid := tc.ID
		if tid == "" {
			tid = "toolu_" + randHex(8)
		}
		blocks = append(blocks, map[string]interface{}{
			"type":  "tool_use",
			"id":    tid,
			"name":  tc.Function.Name,
			"input": parseToolInputObject(tc.Function.Arguments),
		})
	}

	writeJSON(w, 200, map[string]interface{}{
		"id":            msgID,
		"type":          "message",
		"role":          "assistant",
		"model":         modelName,
		"content":       blocks,
		"stop_reason":   stopReason,
		"stop_sequence": nil,
		"usage": map[string]int{
			"input_tokens":  inputTokens,
			"output_tokens": outputTokens,
		},
	})
}
