package app

import (
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

const (
	defaultBudgetInlineTarget = 124000
	budgetL1TriggerBytes      = 4096
	budgetL1HeadBytes         = 1024
	budgetL1TailBytes         = 768
	budgetMarkerMaxBytes      = 256
	budgetL1RecentUserTurns   = 3
	budgetL1RecentToolGroups  = 6
	budgetL1MarkerTag         = "[上下文预算L1折叠:"
	budgetL3MarkerTag         = "[上下文预算L3已折叠:"
	headerRelayBudgetApplied  = "X-Relay-Budget-Applied"
)

// readOnlyToolWhitelist 与 Python relay_budget.py READ_ONLY_TOOL_WHITELIST 严格对齐。
// 只有明确只读、可重读、无副作用的查询类工具允许进入 L1 温和折叠候选集；
// 未知工具与任何写/执行类工具一律硬保护。
var readOnlyToolWhitelist = map[string]bool{
	"read_file":         true,
	"view_file":         true,
	"view_file_outline": true,
	"view_code_item":    true,
	"list_dir":          true,
	"list_directory":    true,
	"find_by_name":      true,
	"grep_search":       true,
	"ripgrep":           true,
	"glob":              true,
	"glob_search":       true,
	"read_slices":       true,
	"batch_search":      true,
	"read_fixture":      true,
	"get_file":          true,
	"cat_file":          true,
	"head_file":         true,
	"tail_file":         true,
	"stat_file":         true,
	"tree_dir":          true,
	"inspect_file":      true,
	"verify_workspace":  true,
	"search_files":      true,
	"search_code":       true,
	"file_search":       true,
	"read_resource":     true,
	"list_resources":    true,
}

// riskyToolTokens 与 Python relay_budget.py _RISKY_TOOL_NAME_TOKENS 严格对齐。
// 命中任意写/执行/变更词根的工具永远硬保护，即使被误标为只读也不折叠。
var riskyToolTokens = map[string]bool{
	"write": true, "edit": true, "patch": true, "replace": true,
	"delete": true, "remove": true, "unlink": true, "rmdir": true,
	"rm": true, "mv": true, "move": true, "rename": true,
	"copy": true, "cp": true, "create": true, "mkdir": true,
	"touch": true, "append": true, "save": true, "run": true,
	"exec": true, "shell": true, "bash": true, "cmd": true,
	"powershell": true, "terminal": true, "command": true, "spawn": true,
	"kill": true, "stop": true, "restart": true, "start": true,
	"send": true, "post": true, "put": true, "submit": true,
	"approve": true, "deploy": true, "commit": true, "push": true,
	"merge": true, "checkout": true, "install": true, "uninstall": true,
	"apply": true, "update": true, "set": true, "modify": true,
	"mutate": true, "upload": true, "sync": true, "reset": true,
	"clear": true, "drop": true,
}

var budgetAttachmentTypes = map[string]bool{
	"image_url":   true,
	"input_image": true,
	"file":        true,
	"input_file":  true,
	"input_audio": true,
	"audio_url":   true,
}

var budgetArgPathKeys = map[string]bool{
	"path": true, "file": true, "file_path": true, "filepath": true,
	"filename": true, "file_name": true, "target_file": true, "target_path": true,
	"absolute_path": true, "absolutepath": true, "directory_path": true,
	"directorypath": true, "search_path": true, "uri": true,
}

var (
	reErrTraceback = regexp.MustCompile(`(?i)traceback\s*\(most recent call last\)`)
	reErrException = regexp.MustCompile(`(?i)\b(?:assertionerror|syntaxerror|typeerror|valueerror|keyerror|attributeerror|runtimeerror|importerror|oserror|filenotfounderror|permissionerror|timeout(?:error)?|exception)\b`)
	reErrExitCode  = regexp.MustCompile(`(?i)\b(?:exit(?:ed)?\s+(?:with\s+)?code|returncode|exit_code|exit\s+status)\s*[:=]?\s*([1-9][0-9]*)\b`)
	reDiffGit      = regexp.MustCompile(`(?i)^diff\s+--git\s+`)
	reDiffHunk     = regexp.MustCompile(`^@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@`)
	reErrPhrase    = regexp.MustCompile(`(?i)\b(?:permission denied|access is denied|conflict detected|failed tests?|\d+\s+failed)\b`)
	reErrJSONFalse = regexp.MustCompile(`(?i)"(?:ok|success)"\s*:\s*false\b`)

	reUnicodeFilename = regexp.MustCompile(`[\p{L}\p{N}_.-]+\.[A-Za-z0-9]{1,10}`)
	reContRef         = regexp.MustCompile(`(?i)(按上一条|按上一步|按上一轮|照上一条|照上一步|继续上一|上一条继续|上一步继续|上一轮继续|同上|如上|上面那个|上面那份|刚才那个|刚才那份|刚才的|接着上|继续核对|继续处理|继续检查|\bcontinue\b|\bas\s+above\b|\bsame\s+as\s+(?:previous|above|last)\b|\bfrom\s+the\s+(?:previous|last)\b|\bkeep\s+going\b|\bfollow\s+up\b|\bproceed\b)`)
	reShortCont       = regexp.MustCompile(`(?i)(继续|接着|确认|核对|ok|yes|go\s+on|same)`)
	reStrongRetention = regexp.MustCompile(`(?i)(逐字|全文|原文|核对|完整内容|对照|不要遗漏|\bfull\s+text\b|\bverbatim\b|\bexact\s+content\b)`)
)

// BudgetOptions 控制 Go 原生上下文预算引擎的开关和阈值。
type BudgetOptions struct {
	Mode              string // "apply" (默认) | "shadow" | "off"
	InlineTargetBytes int    // 默认 124000
	L1RecentUserTurns int    // 默认 3
	L1RecentGroups    int    // 默认 6
}

// BudgetStats 记录一次预算评估/折叠的结果摘要。
type BudgetStats struct {
	Skipped      bool
	Changed      bool
	BeforeBytes  int
	AfterBytes   int
	SavedBytes   int
	FoldedGroups int
}

func defaultBudgetOptions() BudgetOptions {
	mode := strings.ToLower(strings.TrimSpace(os.Getenv("GATEWAY_CONTEXT_BUDGET")))
	switch mode {
	case "", "1", "true", "on", "apply":
		mode = "apply"
	case "0", "false", "off":
		mode = "off"
	case "shadow":
		mode = "shadow"
	default:
		mode = "apply"
	}
	target := defaultBudgetInlineTarget
	if raw := strings.TrimSpace(os.Getenv("GATEWAY_CONTEXT_BUDGET_INLINE_TARGET")); raw != "" {
		if v, err := strconv.Atoi(raw); err == nil && v >= 4096 && v <= 512000 {
			target = v
		}
	}
	return BudgetOptions{
		Mode:              mode,
		InlineTargetBytes: target,
		L1RecentUserTurns: budgetL1RecentUserTurns,
		L1RecentGroups:    budgetL1RecentToolGroups,
	}
}

func (o BudgetOptions) normalized() BudgetOptions {
	out := o
	switch strings.ToLower(strings.TrimSpace(out.Mode)) {
	case "off", "0", "false":
		out.Mode = "off"
	case "shadow":
		out.Mode = "shadow"
	default:
		out.Mode = "apply"
	}
	if out.InlineTargetBytes <= 0 {
		out.InlineTargetBytes = defaultBudgetInlineTarget
	}
	if out.L1RecentUserTurns < 0 {
		out.L1RecentUserTurns = 0
	}
	if out.L1RecentGroups < 0 {
		out.L1RecentGroups = 0
	}
	return out
}

// shouldSkipNativeBudget 当 8084 中转已执行预算预处理时带 X-Relay-Budget-Applied: 1，8083 直接跳过防重。
func shouldSkipNativeBudget(r *http.Request) bool {
	if r == nil {
		return false
	}
	v := strings.TrimSpace(r.Header.Get(headerRelayBudgetApplied))
	return v == "1" || strings.EqualFold(v, "true")
}

// applyNativeContextBudget 是各协议入口调用的统一入口：检查防重头与开关后执行安全 L1 预算裁剪。
func applyNativeContextBudget(r *http.Request, messages []map[string]interface{}, tools []map[string]interface{}) ([]map[string]interface{}, BudgetStats) {
	if shouldSkipNativeBudget(r) {
		return messages, BudgetStats{Skipped: true}
	}
	return applyContextBudgetWithOptions(messages, tools, defaultBudgetOptions())
}

// normalizeToolName 将 camelCase / PascalCase / kebab-case / dot-case 规范化为 snake_case。
// 采用零正则单遍扫描，兼顾 600KB 下的极低延迟。
func normalizeToolName(name string) string {
	s := strings.TrimSpace(name)
	if s == "" {
		return ""
	}
	var b strings.Builder
	b.Grow(len(s) + 4)
	prevLowerOrDigit := false
	prevUpper := false
	prevSep := true

	runes := []rune(s)
	for i, r := range runes {
		isAlphaNum := (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9')
		if !isAlphaNum {
			if !prevSep && b.Len() > 0 {
				b.WriteByte('_')
				prevSep = true
			}
			prevLowerOrDigit = false
			prevUpper = false
			continue
		}
		isUpper := r >= 'A' && r <= 'Z'
		nextIsLower := i+1 < len(runes) && runes[i+1] >= 'a' && runes[i+1] <= 'z'
		if isUpper && !prevSep && (prevLowerOrDigit || (prevUpper && nextIsLower)) {
			b.WriteByte('_')
		}
		if isUpper {
			b.WriteRune(r + ('a' - 'A'))
		} else {
			b.WriteRune(r)
		}
		prevSep = false
		prevUpper = isUpper
		prevLowerOrDigit = !isUpper
	}
	return strings.Trim(b.String(), "_")
}

func isRiskyToolName(name string) bool {
	norm := normalizeToolName(name)
	if norm == "" {
		return true
	}
	parts := strings.Split(norm, "_")
	hasToken := false
	for _, tok := range parts {
		if tok == "" {
			continue
		}
		hasToken = true
		if riskyToolTokens[tok] {
			return true
		}
	}
	return !hasToken
}

func indexToolSpecs(tools []map[string]interface{}) map[string]map[string]interface{} {
	if len(tools) == 0 {
		return nil
	}
	out := make(map[string]map[string]interface{}, len(tools)*2)
	for _, spec := range tools {
		if spec == nil {
			continue
		}
		fn := spec
		if inner, ok := spec["function"].(map[string]interface{}); ok {
			fn = inner
		}
		name := strings.TrimSpace(getStr(fn, "name"))
		if name != "" {
			out[name] = spec
			out[normalizeToolName(name)] = spec
		}
	}
	return out
}

// isWhitelistedReadOnlyTool 判定工具是否具备明确、可验证的只读契约。
func isWhitelistedReadOnlyTool(name string, specs map[string]map[string]interface{}) bool {
	norm := normalizeToolName(name)
	if norm == "" || isRiskyToolName(name) {
		return false
	}
	if specs != nil {
		spec := specs[strings.TrimSpace(name)]
		if spec == nil {
			spec = specs[norm]
		}
		if spec != nil {
			if ann, ok := spec["annotations"].(map[string]interface{}); ok {
				if v, ok := ann["destructiveHint"].(bool); ok && v {
					return false
				}
				if v, ok := ann["readOnlyHint"].(bool); ok {
					return v
				}
			}
			if v, ok := spec["read_only"].(bool); ok {
				return v
			}
		}
	}
	return readOnlyToolWhitelist[norm]
}

func hasPrefixFoldASCII(s, prefix string) bool {
	if len(s) < len(prefix) {
		return false
	}
	for i := 0; i < len(prefix); i++ {
		b := s[i]
		if b >= 'A' && b <= 'Z' {
			b += 32
		}
		if b != prefix[i] {
			return false
		}
	}
	return true
}

func matchWindow(text string, pos, before, after int, re *regexp.Regexp) bool {
	start := pos - before
	if start < 0 {
		start = 0
	}
	end := pos + after
	if end > len(text) {
		end = len(text)
	}
	return re.MatchString(text[start:end])
}

// hasErrorOrDiff 单遍零堆分配字节扫描 + 命中点极小窗口正则校验，600KB 仅遍历 1 遍（< 1ms）。
func hasErrorOrDiff(text string) bool {
	n := len(text)
	if n == 0 {
		return false
	}

	atLineStart := true
	afterIndent := true
	for i := 0; i < n; i++ {
		b := text[i]
		if b == '\n' {
			atLineStart = true
			afterIndent = true
			continue
		}
		if b == '\r' {
			continue
		}

		// 紧贴行首检测 +++ / --- / @@ -
		if atLineStart {
			atLineStart = false
			if b == '+' && i+6 <= n && (text[i:i+6] == "+++ a/" || text[i:i+6] == "+++ b/") {
				return true
			}
			if b == '-' && i+6 <= n && (text[i:i+6] == "--- a/" || text[i:i+6] == "--- b/") {
				return true
			}
			if b == '@' && i+4 <= n && text[i:i+4] == "@@ -" {
				end := i + 64
				if end > n {
					end = n
				}
				if nl := strings.IndexByte(text[i:end], '\n'); nl >= 0 {
					end = i + nl
				}
				if reDiffHunk.MatchString(text[i:end]) {
					return true
				}
			}
		}

		if afterIndent {
			if b == ' ' || b == '\t' {
				continue
			}
			afterIndent = false
			low := b
			if low >= 'A' && low <= 'Z' {
				low += 32
			}
			switch low {
			case 'd':
				if hasPrefixFoldASCII(text[i:], "diff ") && matchWindow(text, i, 0, 32, reDiffGit) {
					return true
				}
			case 'e', 'f', 'p':
				var kwLen int
				switch {
				case hasPrefixFoldASCII(text[i:], "error"):
					kwLen = 5
				case hasPrefixFoldASCII(text[i:], "fatal"):
					kwLen = 5
				case hasPrefixFoldASCII(text[i:], "panic"):
					kwLen = 5
				case hasPrefixFoldASCII(text[i:], "failed"):
					kwLen = 6
				case hasPrefixFoldASCII(text[i:], "fail"):
					kwLen = 4
				}
				if kwLen > 0 {
					k := i + kwLen
					for k < n && (text[k] == ' ' || text[k] == '\t') {
						k++
					}
					if k < n && text[k] == ':' {
						return true
					}
				}
			}
		}

		// 单遍关键字双字节内联快排（砍掉 >95% 无效比较，600KB 稳在 <1.5ms）
		low := b | 0x20
		if i+4 >= n {
			continue
		}
		b1 := text[i+1] | 0x20
		switch low {
		case 't':
			if b1 == 'r' && i+9 <= n && hasPrefixFoldASCII(text[i:], "traceback") && matchWindow(text, i, 0, 48, reErrTraceback) {
				return true
			}
			if b1 == 'i' && i+7 <= n && hasPrefixFoldASCII(text[i:], "timeout") && matchWindow(text, i, 4, 16, reErrException) {
				return true
			}
		case 'e':
			if b1 == 'r' && i+5 <= n && hasPrefixFoldASCII(text[i:], "error") && matchWindow(text, i, 24, 12, reErrException) {
				return true
			}
			if b1 == 'x' {
				if i+9 <= n && hasPrefixFoldASCII(text[i:], "exception") && matchWindow(text, i, 4, 16, reErrException) {
					return true
				}
				if i+4 <= n && hasPrefixFoldASCII(text[i:], "exit") && matchWindow(text, i, 2, 48, reErrExitCode) {
					return true
				}
			}
		case 'r':
			if b1 == 'e' && i+10 <= n && (text[i+2]|0x20) == 't' && (text[i+6]|0x20) == 'c' &&
				hasPrefixFoldASCII(text[i:], "returncode") && matchWindow(text, i, 2, 32, reErrExitCode) {
				return true
			}
		case 'd':
			if b1 == 'e' && i+6 <= n && (text[i+2]|0x20) == 'n' && hasPrefixFoldASCII(text[i:], "denied") && matchWindow(text, i, 16, 12, reErrPhrase) {
				return true
			}
		case 'c':
			if b1 == 'o' && i+8 <= n && (text[i+2]|0x20) == 'n' && hasPrefixFoldASCII(text[i:], "conflict") && matchWindow(text, i, 2, 24, reErrPhrase) {
				return true
			}
		case 'f':
			if b1 == 'a' {
				if i+6 <= n && (text[i+2]|0x20) == 'i' && hasPrefixFoldASCII(text[i:], "failed") && matchWindow(text, i, 16, 16, reErrPhrase) {
					return true
				}
				if i+5 <= n && (text[i+2]|0x20) == 'l' && hasPrefixFoldASCII(text[i:], "false") && matchWindow(text, i, 20, 8, reErrJSONFalse) {
					return true
				}
			}
		}
	}
	return false
}

func budgetMessageHasAttachment(msg map[string]interface{}) bool {
	parts, ok := msg["content"].([]interface{})
	if !ok {
		return false
	}
	for _, p := range parts {
		if pm, ok := p.(map[string]interface{}); ok {
			if budgetAttachmentTypes[getStr(pm, "type")] {
				return true
			}
		}
	}
	return false
}

func budgetMessageTextForScan(msg map[string]interface{}) string {
	var b strings.Builder
	appendPart := func(s string) {
		if s == "" {
			return
		}
		if b.Len() > 0 {
			b.WriteByte('\n')
		}
		b.WriteString(s)
	}
	switch c := msg["content"].(type) {
	case string:
		appendPart(c)
	case []interface{}:
		for _, p := range c {
			switch pm := p.(type) {
			case string:
				appendPart(pm)
			case map[string]interface{}:
				if txt, ok := pm["text"].(string); ok {
					appendPart(txt)
				}
			}
		}
	}
	if tcs, ok := msg["tool_calls"].([]interface{}); ok {
		for _, tc := range tcs {
			tcm, ok := tc.(map[string]interface{})
			if !ok {
				continue
			}
			appendPart(getStr(tcm, "id"))
			if fn, ok := tcm["function"].(map[string]interface{}); ok {
				appendPart(getStr(fn, "arguments"))
			}
		}
	}
	return b.String()
}

func estimateBudgetMessageBytes(msg map[string]interface{}) int {
	total := 32
	switch c := msg["content"].(type) {
	case string:
		total += len(c)
	case []interface{}:
		for _, p := range c {
			switch pm := p.(type) {
			case string:
				total += len(pm)
			case map[string]interface{}:
				pt := getStr(pm, "type")
				if pt == "text" || pt == "input_text" {
					total += len(getStr(pm, "text"))
				} else if budgetAttachmentTypes[pt] {
					total += 64
				}
			}
		}
	}
	if tcs, ok := msg["tool_calls"].([]interface{}); ok && len(tcs) > 0 {
		total += len(compactJSON(tcs))
	}
	return total
}

func estimateBudgetPromptBytes(messages []map[string]interface{}, tools []map[string]interface{}) int {
	total := 0
	for _, m := range messages {
		if m != nil {
			total += estimateBudgetMessageBytes(m)
		}
	}
	if len(tools) > 0 {
		total += len(compactJSON(tools))
	}
	return total
}

func utf8SliceHead(text string, maxBytes int) string {
	if maxBytes <= 0 || text == "" {
		return ""
	}
	if len(text) <= maxBytes {
		return text
	}
	end := maxBytes
	for end > 0 && !utf8.RuneStart(text[end]) {
		end--
	}
	cut := text[:end]
	if nl := strings.LastIndexByte(cut, '\n'); nl >= int(float64(len(cut))*0.7) {
		cut = cut[:nl]
	}
	return cut
}

func utf8SliceTail(text string, maxBytes int) string {
	if maxBytes <= 0 || text == "" {
		return ""
	}
	if len(text) <= maxBytes {
		return text
	}
	start := len(text) - maxBytes
	for start < len(text) && !utf8.RuneStart(text[start]) {
		start++
	}
	cut := text[start:]
	if nl := strings.IndexByte(cut, '\n'); nl != -1 && nl <= int(float64(len(cut))*0.3) {
		cut = cut[nl+1:]
	}
	return cut
}

func sanitizeToolTag(name string) string {
	if name == "" {
		return "readonly"
	}
	var b strings.Builder
	for i := 0; i < len(name) && b.Len() < 32; i++ {
		c := name[i]
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' || c == '.' || c == '-' {
			b.WriteByte(c)
		}
	}
	if b.Len() == 0 {
		return "readonly"
	}
	return b.String()
}

func capBudgetMarker(marker string) string {
	if len(marker) <= budgetMarkerMaxBytes {
		return marker
	}
	limit := budgetMarkerMaxBytes - 4
	if limit < 16 {
		limit = 16
	}
	return strings.TrimRightFunc(utf8SliceHead(marker, limit), unicode.IsSpace) + "...]"
}

func buildL1FoldedContent(text, toolName string) string {
	if strings.Contains(text, budgetL1MarkerTag) || strings.Contains(text, budgetL3MarkerTag) {
		return text
	}
	origB := len(text)
	if origB <= budgetL1TriggerBytes {
		return text
	}
	head := utf8SliceHead(text, budgetL1HeadBytes)
	tail := utf8SliceTail(text, budgetL1TailBytes)
	omitted := origB - len(head) - len(tail)
	if omitted < 0 {
		omitted = 0
	}
	marker := capBudgetMarker(fmt.Sprintf("%s 原 %d B, 已略中段 %d B, 工具=%s; 如需中段请重读]",
		budgetL1MarkerTag, origB, omitted, sanitizeToolTag(toolName)))
	return head + "\n" + marker + "\n" + tail
}

func addPathRefVariants(val string, refs map[string]struct{}) {
	cleaned := strings.Trim(strings.TrimSpace(val), "\"'`")
	if cleaned == "" {
		return
	}
	if utf8.RuneCountInString(cleaned) >= 3 {
		refs[strings.ToLower(cleaned)] = struct{}{}
	}
	normSlash := strings.TrimRight(strings.ReplaceAll(cleaned, "\\", "/"), "/")
	if idx := strings.LastIndexByte(normSlash, '/'); idx >= 0 {
		base := normSlash[idx+1:]
		if utf8.RuneCountInString(base) >= 3 {
			refs[strings.ToLower(base)] = struct{}{}
		}
	}
}

func extractBudgetArgRefs(arguments interface{}) map[string]struct{} {
	refs := make(map[string]struct{})
	var parsed map[string]interface{}
	var raw string

	switch v := arguments.(type) {
	case map[string]interface{}:
		parsed = v
		raw = compactJSON(v)
	case string:
		raw = v
		if strings.HasPrefix(strings.TrimSpace(v), "{") {
			var cand map[string]interface{}
			if err := json.Unmarshal([]byte(v), &cand); err == nil {
				parsed = cand
			}
		}
	default:
		raw = compactJSON(v)
	}

	for k, v := range parsed {
		if !budgetArgPathKeys[strings.ToLower(strings.TrimSpace(k))] {
			continue
		}
		switch tv := v.(type) {
		case string:
			addPathRefVariants(tv, refs)
		case []interface{}:
			for _, item := range tv {
				if s, ok := item.(string); ok {
					addPathRefVariants(s, refs)
				}
			}
		}
	}

	for _, match := range reUnicodeFilename.FindAllString(raw, -1) {
		if utf8.RuneCountInString(match) >= 3 {
			refs[strings.ToLower(match)] = struct{}{}
		}
	}
	return refs
}

func collectActiveReferenceText(messages []map[string]interface{}, userIndices []int) string {
	if len(userIndices) == 0 {
		return ""
	}
	lastU := userIndices[len(userIndices)-1]
	var parts []string
	for _, m := range messages[lastU:] {
		if m != nil {
			parts = append(parts, budgetMessageTextForScan(m))
		}
	}
	curUserText := strings.TrimSpace(budgetMessageTextForScan(messages[lastU]))

	pos := len(userIndices) - 1
	stepsBack := 0
	for pos > 0 && stepsBack < 3 {
		prevU := userIndices[pos-1]
		prevText := strings.TrimSpace(budgetMessageTextForScan(messages[prevU]))
		isCont := reContRef.MatchString(curUserText) ||
			(utf8.RuneCountInString(curUserText) <= 24 && reShortCont.MatchString(curUserText))
		isPrevStrong := stepsBack == 0 && reStrongRetention.MatchString(prevText)
		if isCont || isPrevStrong {
			parts = append(parts, prevText)
			curUserText = prevText
			pos--
			stepsBack++
			if !isCont {
				break
			}
		} else {
			break
		}
	}
	return strings.ToLower(strings.Join(parts, "\n"))
}

type budgetToolGroup struct {
	groupIdx        int
	assistantMsgIdx int
	userTurnIdx     int
	callIDs         []string
	toolNames       []string
	toolMsgIndices  []int
	hardProtected   bool
}

func analyzeBudgetToolGroups(messages []map[string]interface{}, specs map[string]map[string]interface{}) ([]budgetToolGroup, []int) {
	var userIndices []int
	toolMsgsByID := make(map[string][]int)

	for i, msg := range messages {
		if msg == nil {
			continue
		}
		switch getStr(msg, "role") {
		case "user":
			userIndices = append(userIndices, i)
		case "tool":
			if cid := getStr(msg, "tool_call_id"); cid != "" {
				toolMsgsByID[cid] = append(toolMsgsByID[cid], i)
			}
		}
	}

	firstUserIdx, lastUserIdx := -1, -1
	if len(userIndices) > 0 {
		firstUserIdx = userIndices[0]
		lastUserIdx = userIndices[len(userIndices)-1]
	}
	activeRefText := collectActiveReferenceText(messages, userIndices)

	userTurnOf := func(msgIdx int) int {
		return sort.Search(len(userIndices), func(i int) bool { return userIndices[i] > msgIdx }) - 1
	}

	var groups []budgetToolGroup
	for idx, msg := range messages {
		if msg == nil || getStr(msg, "role") != "assistant" {
			continue
		}
		tcs, ok := msg["tool_calls"].([]interface{})
		if !ok || len(tcs) == 0 {
			continue
		}

		var callIDs []string
		var toolNames []string
		argRefs := make(map[string]struct{})
		for _, rawTC := range tcs {
			tc, ok := rawTC.(map[string]interface{})
			if !ok {
				continue
			}
			cid := getStr(tc, "id")
			fn, _ := tc["function"].(map[string]interface{})
			fname := getStr(fn, "name")
			callIDs = append(callIDs, cid)
			toolNames = append(toolNames, fname)
			for ref := range extractBudgetArgRefs(fn["arguments"]) {
				argRefs[ref] = struct{}{}
			}
		}

		matchedSet := make(map[int]struct{})
		var matchedIndices []int
		missingResult := false
		for _, cid := range callIDs {
			list := toolMsgsByID[cid]
			if cid == "" || len(list) == 0 {
				missingResult = true
				continue
			}
			for _, ti := range list {
				if _, seen := matchedSet[ti]; !seen {
					matchedSet[ti] = struct{}{}
					matchedIndices = append(matchedIndices, ti)
				}
			}
		}
		sort.Ints(matchedIndices)

		turnIdx := userTurnOf(idx)
		hardProtected := false
		if missingResult {
			hardProtected = true
		}
		if !hardProtected && lastUserIdx >= 0 {
			if idx >= lastUserIdx {
				hardProtected = true
			} else {
				for _, ti := range matchedIndices {
					if ti >= lastUserIdx {
						hardProtected = true
						break
					}
				}
			}
		}
		if !hardProtected && firstUserIdx >= 0 && turnIdx == 0 {
			hardProtected = true
		}
		if !hardProtected {
			for _, name := range toolNames {
				if !isWhitelistedReadOnlyTool(name, specs) {
					hardProtected = true
					break
				}
			}
		}
		if !hardProtected {
			if budgetMessageHasAttachment(msg) {
				hardProtected = true
			} else {
				for _, ti := range matchedIndices {
					if budgetMessageHasAttachment(messages[ti]) {
						hardProtected = true
						break
					}
				}
			}
		}
		if !hardProtected {
			for _, ti := range matchedIndices {
				if content, ok := messages[ti]["content"].(string); ok && hasErrorOrDiff(content) {
					hardProtected = true
					break
				}
			}
		}
		if !hardProtected && activeRefText != "" {
			for _, cid := range callIDs {
				if cid != "" && strings.Contains(activeRefText, strings.ToLower(cid)) {
					hardProtected = true
					break
				}
			}
		}
		if !hardProtected && activeRefText != "" {
			for ref := range argRefs {
				if strings.Contains(activeRefText, ref) {
					hardProtected = true
					break
				}
			}
		}

		groups = append(groups, budgetToolGroup{
			groupIdx:        len(groups),
			assistantMsgIdx: idx,
			userTurnIdx:     turnIdx,
			callIDs:         callIDs,
			toolNames:       toolNames,
			toolMsgIndices:  matchedIndices,
			hardProtected:   hardProtected,
		})
	}
	return groups, userIndices
}

func cloneShallowMap(m map[string]interface{}) map[string]interface{} {
	cp := make(map[string]interface{}, len(m))
	for k, v := range m {
		cp[k] = v
	}
	return cp
}

// applyContextBudgetWithOptions 对 messages 执行安全 L1 只读白名单上下文预算折叠。
// 永不原地修改调用方传入的 messages slice 或 map。
func applyContextBudgetWithOptions(messages []map[string]interface{}, tools []map[string]interface{}, opts BudgetOptions) ([]map[string]interface{}, BudgetStats) {
	opts = opts.normalized()
	if opts.Mode == "off" || len(messages) == 0 {
		return messages, BudgetStats{Skipped: opts.Mode == "off"}
	}

	beforeB := estimateBudgetPromptBytes(messages, tools)
	stats := BudgetStats{
		BeforeBytes: beforeB,
		AfterBytes:  beforeB,
	}
	if beforeB <= opts.InlineTargetBytes {
		return messages, stats
	}

	specs := indexToolSpecs(tools)
	groups, userIndices := analyzeBudgetToolGroups(messages, specs)
	totalTurns := len(userIndices)
	l1TurnCut := totalTurns - opts.L1RecentUserTurns
	if l1TurnCut < 0 {
		l1TurnCut = 0
	}
	l1GroupCut := len(groups) - opts.L1RecentGroups
	if l1GroupCut < 0 {
		l1GroupCut = 0
	}

	curB := beforeB
	var working []map[string]interface{}
	applyMutation := opts.Mode == "apply"

	for _, grp := range groups {
		if curB <= opts.InlineTargetBytes {
			break
		}
		if grp.hardProtected {
			continue
		}
		if grp.userTurnIdx >= l1TurnCut || grp.groupIdx >= l1GroupCut {
			continue
		}
		groupFolded := false
		for _, ti := range grp.toolMsgIndices {
			msg := messages[ti]
			if working != nil {
				msg = working[ti]
			}
			content, ok := msg["content"].(string)
			if !ok || len(content) <= budgetL1TriggerBytes {
				continue
			}
			tname := getStr(msg, "name")
			if tname == "" && len(grp.toolNames) > 0 {
				tname = grp.toolNames[0]
			}
			folded := buildL1FoldedContent(content, tname)
			if folded == content {
				continue
			}
			delta := len(folded) - len(content)
			if applyMutation {
				if working == nil {
					working = make([]map[string]interface{}, len(messages))
					copy(working, messages)
				}
				cloned := cloneShallowMap(msg)
				cloned["content"] = folded
				working[ti] = cloned
			}
			curB += delta
			groupFolded = true
		}
		if groupFolded {
			stats.FoldedGroups++
		}
	}

	stats.AfterBytes = curB
	if beforeB > curB {
		stats.SavedBytes = beforeB - curB
	}
	if applyMutation && working != nil {
		stats.Changed = true
		return working, stats
	}
	return messages, stats
}
