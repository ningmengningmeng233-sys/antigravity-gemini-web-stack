package app

import (
	"math"
	"net/http"
	"strings"
	"sync"
	"time"
)

const (
	defaultDriftWindowSize = 200
	driftWarnEmptyMinReqs  = 3
	driftAlertEmptyMinReqs = 5
	driftWarnEmptyRate     = 0.15
	driftAlertEmptyRate    = 0.30
	driftWarnUnknownCount  = 1
	driftAlertUnknownCount = 3
	driftWarnToolErrors    = 2
	driftAlertToolErrors   = 5
)

type driftEvent struct {
	emptyFrame   bool
	unknownModel string
	toolParseErr int
	ts           time.Time
}

// DriftSnapshot 是 GET /admin/api/drift 与健康摘要输出的结构体。
type DriftSnapshot struct {
	Status          string         `json:"status"` // "ok" | "warn" | "alert"
	WindowRequests  int            `json:"window_requests"`
	EmptyFrameRate  float64        `json:"empty_frame_rate"`
	UnknownModels   map[string]int `json:"unknown_models"`
	ToolParseErrors int            `json:"tool_parse_errors"`
	LastAlertAt     string         `json:"last_alert_at"`
}

// DriftSentinel 是线程安全的环形窗口漂移哨兵，实时监测上游响应结构漂移：
//   - 空正文帧率（上游改动响应帧索引或静默拒答时陡增）
//   - 未知模型自报名（上游新增/改名模型且不在已知槽位清单中）
//   - 工具 JSON 解析异常计数（上游改动围栏或引用插入行为）
type DriftSentinel struct {
	mu          sync.Mutex
	ring        []driftEvent
	cap         int
	head        int
	count       int
	lastAlertAt time.Time
}

var globalDrift = newDriftSentinel(defaultDriftWindowSize)

func newDriftSentinel(windowSize int) *DriftSentinel {
	if windowSize <= 0 {
		windowSize = defaultDriftWindowSize
	}
	return &DriftSentinel{
		ring: make([]driftEvent, windowSize),
		cap:  windowSize,
	}
}

// resetDriftSentinel 重置全局漂移哨兵（供单元测试使用）。
func resetDriftSentinel(windowSize int) {
	if windowSize <= 0 {
		windowSize = defaultDriftWindowSize
	}
	globalDrift.mu.Lock()
	defer globalDrift.mu.Unlock()
	globalDrift.ring = make([]driftEvent, windowSize)
	globalDrift.cap = windowSize
	globalDrift.head = 0
	globalDrift.count = 0
	globalDrift.lastAlertAt = time.Time{}
}

// isKnownUpstreamModel 判断上游自报的模型显示名是否属于已知模型家族/别名清单。
// 不依赖外部网络或未导出状态，纯只读检查 Models 表。
func isKnownUpstreamModel(reported string) bool {
	trimmed := strings.TrimSpace(reported)
	if trimmed == "" {
		return true
	}
	folded := foldModelName(trimmed)
	if folded == "" {
		return false
	}
	for _, mc := range Models {
		if mc.Upstream != "" {
			if matchesFoldedModel(folded, foldModelName(mc.Upstream)) {
				return true
			}
		}
		for _, alias := range mc.UpstreamAliases {
			if alias != "" && matchesFoldedModel(folded, foldModelName(alias)) {
				return true
			}
		}
	}
	return false
}

// RecordResponse 记录一次上游响应的结构健康事件。
func (d *DriftSentinel) RecordResponse(upstreamModel string, emptyFrame bool, toolParseErrors int) {
	if d == nil {
		return
	}
	if toolParseErrors < 0 {
		toolParseErrors = 0
	}
	unknown := ""
	if trimmed := strings.TrimSpace(upstreamModel); trimmed != "" && !isKnownUpstreamModel(trimmed) {
		unknown = trimmed
	}
	now := time.Now().UTC()

	d.mu.Lock()
	defer d.mu.Unlock()
	if d.cap <= 0 {
		d.cap = defaultDriftWindowSize
		d.ring = make([]driftEvent, d.cap)
	}
	d.ring[d.head] = driftEvent{
		emptyFrame:   emptyFrame,
		unknownModel: unknown,
		toolParseErr: toolParseErrors,
		ts:           now,
	}
	d.head = (d.head + 1) % d.cap
	if d.count < d.cap {
		d.count++
	}
	snap := d.snapshotLocked()
	if snap.Status == "alert" {
		d.lastAlertAt = now
	}
}

func (d *DriftSentinel) snapshotLocked() DriftSnapshot {
	unknownModels := make(map[string]int)
	emptyCount := 0
	unknownCount := 0
	toolErrors := 0

	for i := 0; i < d.count; i++ {
		ev := d.ring[i]
		if ev.emptyFrame {
			emptyCount++
		}
		if ev.unknownModel != "" {
			unknownModels[ev.unknownModel]++
			unknownCount++
		}
		toolErrors += ev.toolParseErr
	}

	emptyRate := 0.0
	if d.count > 0 {
		emptyRate = math.Round((float64(emptyCount)/float64(d.count))*10000) / 10000
	}

	status := "ok"
	switch {
	case (d.count >= driftAlertEmptyMinReqs && emptyRate >= driftAlertEmptyRate) ||
		unknownCount >= driftAlertUnknownCount ||
		toolErrors >= driftAlertToolErrors:
		status = "alert"
	case (d.count >= driftWarnEmptyMinReqs && emptyRate >= driftWarnEmptyRate) ||
		unknownCount >= driftWarnUnknownCount ||
		toolErrors >= driftWarnToolErrors:
		status = "warn"
	}

	lastAlert := ""
	if !d.lastAlertAt.IsZero() {
		lastAlert = d.lastAlertAt.Format(time.RFC3339)
	}

	return DriftSnapshot{
		Status:          status,
		WindowRequests:  d.count,
		EmptyFrameRate:  emptyRate,
		UnknownModels:   unknownModels,
		ToolParseErrors: toolErrors,
		LastAlertAt:     lastAlert,
	}
}

// Snapshot 返回当前漂移哨兵快照（线程安全，返回副本）。
func (d *DriftSentinel) Snapshot() DriftSnapshot {
	if d == nil {
		return DriftSnapshot{Status: "ok", UnknownModels: map[string]int{}}
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.snapshotLocked()
}

// observeConvDrift 用于多轮 callGeminiConv 路径（不修改 conversation.go）记录漂移信号。
func observeConvDrift(res *StreamResult, err error) {
	upstream := ""
	if res != nil {
		upstream = res.UpstreamModel
	}
	if err != nil {
		msg := err.Error()
		if strings.Contains(msg, "no content frame") {
			globalDrift.RecordResponse(upstream, true, 0)
			return
		}
		if strings.Contains(msg, "tool_call") && (strings.Contains(msg, "parse") || strings.Contains(msg, "unparseable")) {
			globalDrift.RecordResponse(upstream, false, 1)
			return
		}
		return
	}
	if res != nil {
		globalDrift.RecordResponse(upstream, false, 0)
	}
}

// handleAdminDrift 处理 GET /admin/api/drift。
func handleAdminDrift(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case "OPTIONS":
		handleOptions(w, r)
	case "GET":
		writeJSON(w, 200, globalDrift.Snapshot())
	default:
		writeJSON(w, 405, map[string]string{"error": "method not allowed"})
	}
}
