package app

import (
	"encoding/json"
	"strconv"
	"strings"
	"testing"
)

func TestStripCiteMarkersMatchesPlugin(t *testing.T) {
	reply := "已将网页保存到本地，并在默认浏览器中打开了预览[cite: 1]：\n\n- **路径**：`/tmp/a.html` [cite: 1, 2]\n- [cite_start]按钮可随时切换[cite: 3]。"
	clean := "已将网页保存到本地，并在默认浏览器中打开了预览：\n\n- **路径**：`/tmp/a.html`\n- 按钮可随时切换。"
	if got := stripCiteMarkers(reply); got != clean {
		t.Fatalf("got %q", got)
	}
	if got := stripCiteMarkers("a[cite:12]b [cite_end]c"); got != "ab c" {
		t.Fatalf("got %q", got)
	}
	same := "see [1] and [citation] and [cite: x]"
	if got := stripCiteMarkers(same); got != same {
		t.Fatalf("non-marker changed: %q", got)
	}
	escaped := `{"command":"echo \[cite: 1]"}`
	if got := stripCiteMarkers(escaped); got != escaped {
		t.Fatalf("escaped marker changed: %q", got)
	}
	if got := stripCiteMarkers(`{"command":"echo [cite: 1]"}`); got != `{"command":"echo"}` {
		t.Fatalf("in-string marker: %q", got)
	}
	if stripCiteMarkers(stripCiteMarkers(reply)) != clean {
		t.Fatal("strip is not idempotent")
	}
}

func TestHoldTrailingCitePartial(t *testing.T) {
	cases := []struct{ in, want string }{
		{"array[ci", "array"},
		{"hello [cite", "hello"},
		{"x[0]", "x[0]"},
		{"see [city]", "see [city]"},
		{"use [", "use"},
		{"plain sentence", "plain sentence"},
		{"[cite_sta", ""},
	}
	for _, c := range cases {
		if got := holdTrailingCitePartial(c.in); got != c.want {
			t.Errorf("hold(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}

func TestParseToolCallsWithCiteMarkers(t *testing.T) {
	plain := "```tool_call\n{\"name\": \"bash\", \"arguments\": {\"command\": \"ls\"}}\n```"
	text, calls := parseToolCalls(plain)
	if text != "" || len(calls) != 1 || calls[0].Function.Name != "bash" || calls[0].Function.Arguments != `{"command":"ls"}` {
		t.Fatalf("well-formed call without cites: text=%q calls=%+v", text, calls)
	}

	cited := "[cite_start]好的 [cite: 1]\n```tool_call\n[cite_start]{\"name\": \"bash\"[cite: 2], \"arguments\": {\"command\": \"ls\"}}[cite: 1, 2]\n```[cite: 3]\n[cite_end]"
	text, calls = parseToolCalls(cited)
	if text != "好的" || len(calls) != 1 || calls[0].Function.Name != "bash" || calls[0].Function.Arguments != `{"command":"ls"}` {
		t.Fatalf("cited call: text=%q calls=%+v", text, calls)
	}

	adjacent := "```tool_call[cite_start]\n{\"name\":\"bash\",\"arguments\":{\"command\":\"pwd\"}}\n```[cite: 4]"
	text, calls = parseToolCalls(adjacent)
	if text != "" || len(calls) != 1 || calls[0].Function.Name != "bash" || calls[0].Function.Arguments != `{"command":"pwd"}` {
		t.Fatalf("adjacent cite: text=%q calls=%+v", text, calls)
	}

	fenced := "```tool_call\n[cite_start]{\"name\":\"write_file\",\"arguments\":{\"content\":\"```bash\\necho hi\\n```\"}}\n```"
	text, calls = parseToolCalls(fenced)
	if text != "" || len(calls) != 1 || calls[0].Function.Name != "write_file" {
		t.Fatalf("cite before fenced args: text=%q calls=%+v", text, calls)
	}
	var args map[string]string
	if err := json.Unmarshal([]byte(calls[0].Function.Arguments), &args); err != nil {
		t.Fatal(err)
	}
	if args["content"] != "```bash\necho hi\n```" {
		t.Fatalf("content = %q", args["content"])
	}

	done := toolCallComplete(toolsFixture("bash"))
	if done == nil || !done(cited) || !done(adjacent) || !done(plain) {
		t.Fatal("toolCallComplete rejected a cited or plain bash call")
	}
	if done("```tool_call\n[cite: 1]\n{\"name\": \"bash\", \"arguments\": {\"command\": \"ls\"}}") {
		t.Fatal("unclosed fence completed")
	}
	if done("```tool_call\n{\"name\": \"rm_rf\", \"arguments\": {}}[cite: 1]\n```") {
		t.Fatal("unknown function completed")
	}
}

func TestCitedToolCallStreamsBeforeParse(t *testing.T) {
	frames := []string{
		"[cite_start]写一下 [ci",
		"[cite_start]写一下 [cite: 1]\n```tool_call\n{\"name\":\"bash\",\"arguments\":{\"command\":\"ls\"}}[cite: 2]\n",
		"[cite_start]写一下 [cite: 1]\n```tool_call\n{\"name\":\"bash\",\"arguments\":{\"command\":\"ls\"}}[cite: 2]\n```\n好了[cite_end]",
	}
	done := toolCallComplete(toolsFixture("bash"))
	if done(frames[0]) || done(frames[1]) || !done(frames[2]) {
		t.Fatal("early completion did not follow the closed fence")
	}
	var tracker deltaTracker
	var sent strings.Builder
	gate := newToolFenceGate(func(s string) { sent.WriteString(s) })
	for _, frame := range frames {
		if delta := tracker.Push(frame); delta != "" {
			gate.Push(delta)
		}
	}
	cleaned := cleanGeminiText(frames[len(frames)-1])
	if tracker.emitted != cleaned || !done(tracker.emitted) {
		t.Fatalf("emitted text is not the cleaned complete call: %q", tracker.emitted)
	}
	final, calls := parseToolCalls(cleaned)
	if len(calls) != 1 || calls[0].Function.Name != "bash" || calls[0].Function.Arguments != `{"command":"ls"}` {
		t.Fatalf("parsed %+v text %q", calls, final)
	}
	if strings.TrimSpace(sent.String()) != final {
		t.Fatalf("sent %q final %q", sent.String(), final)
	}
	if strings.Contains(sent.String(), "cite") || strings.Contains(final, "cite") {
		t.Fatalf("cite leaked into sent %q final %q", sent.String(), final)
	}
}

func TestDeltaTrackerCitePartialStaysPrefix(t *testing.T) {
	frames := []string{"看看 [ci", "看看 [cite: 1] 文件"}
	var got string
	var tracker deltaTracker
	for _, frame := range frames {
		got += tracker.Push(frame)
	}
	final := cleanGeminiText(frames[len(frames)-1])
	if got != final || final != "看看 文件" {
		t.Fatalf("got %q final %q", got, final)
	}

	var held deltaTracker
	held.Push("array[ci")
	full := cleanGeminiText("array[ci")
	if held.emitted != "array" || full != "array[ci" {
		t.Fatalf("emitted %q full %q", held.emitted, full)
	}
	if rest := remainingOf(full, held.emitted); rest != "[ci" {
		t.Fatalf("remaining %q", rest)
	}
}

func TestUnparseableToolCallDiagnosticOmitsBody(t *testing.T) {
	secret := "SECRET_TOOL_BODY_991"
	globalLogBuffer.Clear()
	bad := "```tool_call\n{\"name\": " + secret + "}\n```"
	text, calls, diags := parseToolCallsDiag(bad)
	if text != "" || len(calls) != 0 || len(diags) != 1 {
		t.Fatalf("bad fence: text=%q calls=%d diags=%+v", text, len(calls), diags)
	}
	msg := unparseableToolCallError(235611, diags).Error()
	if strings.Contains(msg, secret) || strings.Contains(diags[0].Detail, secret) {
		t.Fatalf("diagnostic leaked the fence body: %s", msg)
	}
	if !strings.Contains(msg, "raw 235611 bytes") || !strings.HasPrefix(diags[0].Detail, "json.SyntaxError at offset ") {
		t.Fatalf("diagnostic = %s", msg)
	}
	if diags[0].BodyBytes <= 0 || diags[0].BodyBytes >= 235611 {
		t.Fatalf("body length %d should be the fence body, not the raw reply", diags[0].BodyBytes)
	}
	if !strings.Contains(msg, "body "+strconv.Itoa(diags[0].BodyBytes)+" bytes") {
		t.Fatalf("error missing fence length: %s", msg)
	}
	logs := globalLogBuffer.Query(LogFilter{Tail: 20, Source: "tool"})
	if len(logs) == 0 {
		t.Fatal("failed fence was not logged")
	}
	for _, entry := range logs {
		if strings.Contains(entry.Message, secret) || strings.Contains(entry.Raw, secret) {
			t.Fatalf("log leaked the fence body: %s", entry.Raw)
		}
	}
	if !strings.Contains(logs[len(logs)-1].Message, diags[0].Detail) {
		t.Fatalf("log missing diag: %s", logs[len(logs)-1].Message)
	}

	_, _, diags = parseToolCallsDiag("```tool_call\nnull\n```")
	if len(diags) != 1 || diags[0].Detail != "json null" || diags[0].BodyBytes != len("null") {
		t.Fatalf("null fence: %+v", diags)
	}
	_, _, diags = parseToolCallsDiag("```tool_call\n{\"arguments\":{\"command\":\"" + secret + "\"}}\n```")
	if len(diags) != 1 || diags[0].Detail != "missing tool name" || strings.Contains(formatToolFenceDiags(diags), secret) {
		t.Fatalf("missing name: %+v", diags)
	}
	_, _, diags = parseToolCallsDiag("```tool_call\n[]\n```")
	if len(diags) != 1 || !strings.HasPrefix(diags[0].Detail, "json.UnmarshalTypeError at offset ") || strings.Contains(diags[0].Detail, "[]") {
		t.Fatalf("array fence: %+v", diags)
	}
}
