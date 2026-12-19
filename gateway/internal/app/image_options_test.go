package app

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
)

// 画幅字符串 → /image composer 选项 id（抓包值）。
func TestImageAspectOption(t *testing.T) {
	want := map[string]int{
		"9:16": 59,
		"3:4":  60,
		"1:1":  61,
		"4:3":  62,
		"16:9": 63,
	}
	for in, id := range want {
		got, ok := imageAspectOption(in)
		if !ok || got != id {
			t.Fatalf("%s: got (%d,%v), want (%d,true)", in, got, ok, id)
		}
	}
	if _, ok := imageAspectOption("2:1"); ok {
		t.Fatal("2:1 should not be native")
	}
	if _, ok := imageAspectOption(""); ok {
		t.Fatal("empty aspect should not be native")
	}
}

func TestShapeImageRequestWithAspect(t *testing.T) {
	inner := make([]interface{}, innerSlots)
	inner[0] = []interface{}{"draw a cat", 0, nil, nil, nil, nil, 0}

	shapeImageRequest(inner, "16:9")

	slots, ok := inner[55].([]interface{})
	if !ok || len(slots) != 1 {
		t.Fatalf("inner[55] shape = %#v", inner[55])
	}
	pair, ok := slots[0].([]interface{})
	if !ok || len(pair) != 2 || pair[0] != 63 || pair[1] != 65 {
		t.Fatalf("composer options = %#v, want [63,65]", slots[0])
	}

	msg, _ := inner[0].([]interface{})
	if len(msg) < 10 {
		t.Fatalf("message grew to %d, want >= 10", len(msg))
	}
	extras, _ := msg[9].([]interface{})
	if len(extras) < 7 {
		t.Fatalf("extras grew to %d, want >= 7", len(extras))
	}
	tuple, ok := extras[6].([]interface{})
	if !ok || len(tuple) != 2 {
		t.Fatalf("extras[6] = %#v", extras[6])
	}
	ratio, ok := tuple[1].([]interface{})
	if !ok || len(ratio) != 4 || ratio[0] != nil || ratio[1] != "16:9" || ratio[2] != 2 || ratio[3] != 1 {
		t.Fatalf("ratio tuple = %#v, want [nil,16:9,2,1]", tuple[1])
	}
}

func TestShapeImageRequestWithoutAspect(t *testing.T) {
	inner := make([]interface{}, innerSlots)
	inner[0] = []interface{}{"draw a cat", 0, nil, nil, nil, nil, 0}

	shapeImageRequest(inner, "")

	slots, _ := inner[55].([]interface{})
	pair, _ := slots[0].([]interface{})
	if len(pair) != 1 || pair[0] != 65 {
		t.Fatalf("composer options = %#v, want [65] only", pair)
	}
	msg, _ := inner[0].([]interface{})
	extras, _ := msg[9].([]interface{})
	tuple, _ := extras[6].([]interface{})
	ratio, _ := tuple[1].([]interface{})
	if ratio[1] != nil {
		t.Fatalf("native aspect = %#v, want nil", ratio[1])
	}
}

// 保留 prompt 和对已有字段的写入。
func TestShapeImageRequestKeepsPrompt(t *testing.T) {
	inner := make([]interface{}, innerSlots)
	inner[0] = []interface{}{"keep me", 0, nil, []interface{}{"ref"}, nil, nil, 0}
	shapeImageRequest(inner, "1:1")
	msg, _ := inner[0].([]interface{})
	if msg[0] != "keep me" || msg[3] == nil {
		t.Fatalf("prompt/refs lost: %#v", msg)
	}
}

func makeFakePNG(colorType byte) []byte {
	b := make([]byte, 33)
	copy(b, []byte("\x89PNG\r\n\x1a\n"))
	b[25] = colorType
	return b
}

func TestMediaHasAlpha(t *testing.T) {
	cases := []struct {
		name string
		data []byte
		want bool
	}{
		{"rgba", makeFakePNG(6), true},
		{"gray+alpha", makeFakePNG(4), true},
		{"rgb", makeFakePNG(2), false},
		{"palette", makeFakePNG(3), false},
		{"jpeg", []byte("\xff\xd8\xff\xe0not-a-png"), false},
		{"short", []byte("PNG"), false},
	}
	for _, c := range cases {
		if got := mediaHasAlpha(MediaArtifact{Data: c.data}); got != c.want {
			t.Errorf("%s: got %v, want %v", c.name, got, c.want)
		}
	}
}

func TestUseImagePageProtocolProtectsGIFAndLegacyChat(t *testing.T) {
	if useImagePageProtocol(Models["gemini-gif"]) {
		t.Fatal("gemini-gif (ToolOption=64) must not be routed to /image static shapeImageRequest")
	}
	if useImagePageProtocol(Models["gemini-image"]) {
		t.Fatal("plain gemini-image without ImageAspect must keep /app protocol")
	}
	mc := Models["gemini-image"]
	mc.ImageAspect = "9:16"
	if !useImagePageProtocol(mc) {
		t.Fatal("gemini-image with ImageAspect must enable /image 2K protocol")
	}
}

func TestGenerateImageToolSchemaAndMCPDispatch(t *testing.T) {
	def := generateImageToolDef()
	schema, _ := def["inputSchema"].(map[string]interface{})
	props, _ := schema["properties"].(map[string]interface{})
	for _, key := range []string{"prompt", "image_urls", "aspect", "count", "transparent"} {
		if _, ok := props[key]; !ok {
			t.Fatalf("generate_image schema missing %q", key)
		}
	}
	aspectProp, _ := props["aspect"].(map[string]interface{})
	enums, _ := aspectProp["enum"].([]interface{})
	if len(enums) != 5 {
		t.Fatalf("aspect enum len=%d, want 5", len(enums))
	}

	withPoolCookie(t)
	oldGen := generateWithFiles
	t.Cleanup(func() { generateWithFiles = oldGen })

	var seenConfigs []ModelConfig
	var seenPrompts []string
	callIdx := 0
	generateWithFiles = func(_ context.Context, prompt string, _ promptCtx, mc ModelConfig, _ []pendingUpload,
		_, _ func(string), _ func(string) bool) (*StreamResult, error) {
		seenConfigs = append(seenConfigs, mc)
		seenPrompts = append(seenPrompts, prompt)
		callIdx++
		ct := byte(6) // RGBA
		if callIdx == 2 {
			ct = 2 // RGB without alpha -> triggers WARN note
		}
		return &StreamResult{
			Raw:       conversationTestRaw(t, "here"),
			Artifacts: []MediaArtifact{{Mime: "image/png", Data: makeFakePNG(ct)}},
		}, nil
	}

	params, _ := json.Marshal(map[string]interface{}{
		"name": "generate_image",
		"arguments": map[string]interface{}{
			"prompt":      "cute sticker",
			"aspect":      "9:16",
			"count":       2,
			"transparent": true,
		},
	})
	resp := dispatchMCP(&rpcRequest{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: "tools/call", Params: params})
	if resp == nil || resp.Error != nil {
		t.Fatalf("dispatchMCP failed: %+v", resp)
	}
	if len(seenConfigs) != 2 {
		t.Fatalf("count=2 should run 2 generations, got %d", len(seenConfigs))
	}
	if seenConfigs[0].ImageAspect != "9:16" || !seenConfigs[0].ImageTransparent || seenConfigs[0].ImageCount != 2 {
		t.Fatalf("unexpected ModelConfig: %+v", seenConfigs[0])
	}
	if !strings.HasSuffix(seenPrompts[0], transparentPromptSuffix) {
		t.Fatalf("transparent suffix missing: %q", seenPrompts[0])
	}
	resMap, _ := resp.Result.(map[string]interface{})
	content, _ := resMap["content"].([]interface{})
	if len(content) != 3 { // 1 text note + 2 images
		t.Fatalf("content len=%d, want 3", len(content))
	}
	noteMap, _ := content[0].(map[string]interface{})
	noteText, _ := noteMap["text"].(string)
	if !strings.Contains(noteText, "Requested 2 separate generations.") || !strings.Contains(noteText, "WARN 1 image(s) have no alpha channel") {
		t.Fatalf("unexpected note: %q", noteText)
	}

	// 非法画幅直接返回工具错误，不发上游。
	badParams, _ := json.Marshal(map[string]interface{}{
		"name":      "generate_image",
		"arguments": map[string]interface{}{"prompt": "cat", "aspect": "21:9"},
	})
	badResp := dispatchMCP(&rpcRequest{JSONRPC: "2.0", ID: json.RawMessage(`2`), Method: "tools/call", Params: badParams})
	badMap, _ := badResp.Result.(map[string]interface{})
	if isErr, _ := badMap["isError"].(bool); !isErr {
		t.Fatalf("expected isError for invalid aspect, got %+v", badMap)
	}
}
