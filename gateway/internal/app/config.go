package app

import (
	"encoding/json"
	"fmt"
	"os"
	"strconv"
	"strings"
	"sync"
)

type Config struct {
	Port           int    `json:"port"`
	Host           string `json:"host"`
	RetryAttempts  int    `json:"retry_attempts"`
	RetryDelaySec  int    `json:"retry_delay_sec"`
	RequestTimeout int    `json:"request_timeout_sec"`
	RetryOnTimeout bool   `json:"retry_on_timeout"`
	GeminiBL       string `json:"gemini_bl"`
	DefaultModel   string `json:"default_model"`
	LogRequests    bool   `json:"log_requests"`
	CookieFile     string `json:"cookie_file"`
	Proxy          string `json:"proxy"` // 只用于启动时播种代理池，见 seedProxiesFromConfig
	Impersonate    string `json:"impersonate"`
	DBPath         string `json:"db_path"`
	AdminToken     string `json:"admin_token"`
	AdminEnabled   bool   `json:"admin_enabled"`
	RetentionDays  int    `json:"retention_days"`

	// Per-IP rate limit (一个 slot = 直连/或一个代理),0 表示不限。
	// 默认值取实测区间 80-180 的下沿，详见 ratelimit.go 的说明。
	PerIPConcurrent int `json:"per_ip_concurrent"` // 瞬时并发上限
	PerIPRPM        int `json:"per_ip_rpm"`        // 每分钟请求上限
	PerIPRPH        int `json:"per_ip_rph"`        // 每小时请求上限

	// 代理连续失败熔断后隔多久放回池子（分钟），0 = 不恢复。
	ProxyCooldownMin int `json:"proxy_cooldown_min"`
	// 代理池无可用出口时是否退回直连。默认 false。
	FallbackDirect bool `json:"fallback_direct"`
	// 账号绑定的代理不可用时是否只换号、不换出口。多代理池默认 true 防漂移连坐，单代理自然兼容。
	StrictProxyBinding bool `json:"strict_proxy_binding"`
	// 浏览器扩展同步后的单主控保活租约时长（分钟，允许范围 0~180，默认 25；0 = 关闭租约豁免）。
	ExtSyncLeaseMin int `json:"ext_sync_lease_min"`
	// cookie 失效时是否降级成匿名继续跑。默认 false。
	FallbackAnon bool `json:"fallback_anon"`
	// 是否自动从 /app 页面抓最新 bl 版本号。默认 true。
	GeminiBLAuto bool `json:"gemini_bl_auto"`
	// 单次请求 prompt 的 UTF-8 字节上限，0 或超过 70 万都按 70 万算（promptInlineMaxBytes）。
	MaxPromptBytes int `json:"max_prompt_bytes"`
	// 是否走 Gemini 原生 conversation_id 服务端多轮。默认 false，见 conversation.go。
	MultiTurn bool `json:"multi_turn"`
	// 出完结果是否自动删掉 gemini.google.com 上留下的这条会话（#19，rpc GzXR5e）。
	AutoDeleteConversation bool `json:"auto_delete_conversation"`
	// 匿名优先（#20）。默认 false。
	AnonFirst bool `json:"anon_first"`
	// 临时对话（#34）。默认 false。
	TemporaryChat bool `json:"temporary_chat"`
	// 生成图放大（#62）。默认 false。
	ImageUpscale bool `json:"image_upscale"`
	// 新协议（#43）：对话改走 processSession（WebChannel）而不是老的 StreamGenerate。默认 false。
	WebChannel bool `json:"web_channel"`
	// FirefoxFingerprint 是「浏览器指纹」实验开关。默认 false。
	FirefoxFingerprint bool `json:"firefox_fingerprint"`
	// 严格模型校验（#41）：服务端自报的模型跟请求的不一致时换号重试，全池降级回 429。默认 false。
	StrictModel bool `json:"strict_model"`
	// 被降级的号在该模型上冷却多久（分钟），0 = 不记。默认 300。
	StrictModelCooldownMin int `json:"strict_model_cooldown_min"`
	// 流式保活间隔（秒），0 = 关（默认）。见 keepalive.go。
	StreamKeepaliveSec int `json:"stream_keepalive_sec"`
	// 空闲超时（秒，#81）。0 = 关（默认）。
	StreamIdleTimeoutSec int `json:"stream_idle_timeout_sec"`
	// gemini-image 上游出错时按顺序改用的文本模型，逗号分隔（#134）。空 = 不换（默认）。
	ImageFallbackModels string `json:"image_fallback_models"`
}

const (
	defaultExtSyncLeaseMin = 25
	minExtSyncLeaseMin     = 0
	maxExtSyncLeaseMin     = 180
	kvExtSyncLeaseMinKey   = "ext_sync_lease_min"
)

var (
	cfg     Config
	cfgOnce sync.Once

	extLeaseMu       sync.RWMutex
	extLeaseVal      = defaultExtSyncLeaseMin
	extLeaseLoadedKV bool
)

func validateExtSyncLeaseMin(v int) error {
	if v < minExtSyncLeaseMin || v > maxExtSyncLeaseMin {
		return fmt.Errorf("ext_sync_lease_min=%d 超出允许范围 [%d, %d]", v, minExtSyncLeaseMin, maxExtSyncLeaseMin)
	}
	return nil
}

// extSyncLeaseMin 返回当前生效的浏览器扩展单主控保活租约分钟数（0~180，默认 25）。
// 优先级与 RuntimeConfig 一致：kv 持久化 > config.json / 运行时设置 > 默认值 25。
func extSyncLeaseMin() int {
	extLeaseMu.RLock()
	loaded := extLeaseLoadedKV
	val := extLeaseVal
	extLeaseMu.RUnlock()
	if loaded || dbw == nil {
		return val
	}

	raw := strings.TrimSpace(kvGet(kvExtSyncLeaseMinKey))
	extLeaseMu.Lock()
	defer extLeaseMu.Unlock()
	if !extLeaseLoadedKV {
		if raw != "" {
			if n, err := strconv.Atoi(raw); err == nil && validateExtSyncLeaseMin(n) == nil {
				extLeaseVal = n
			}
		}
		extLeaseLoadedKV = true
	}
	return extLeaseVal
}

func setExtSyncLeaseMin(v int, persist bool) error {
	if err := validateExtSyncLeaseMin(v); err != nil {
		return err
	}
	if persist {
		if err := kvSet(kvExtSyncLeaseMinKey, strconv.Itoa(v)); err != nil {
			return err
		}
	}
	extLeaseMu.Lock()
	extLeaseVal = v
	extLeaseLoadedKV = true
	extLeaseMu.Unlock()
	return nil
}

func defaultConfig() Config {
	return Config{
		Port:                   8083,
		Host:                   "0.0.0.0",
		RetryAttempts:          3,
		RetryDelaySec:          2,
		RequestTimeout:         180,
		RetryOnTimeout:         true,
		GeminiBL:               "boq_gemini-web-uiserver_20261007.01_p0",
		DefaultModel:           "gemini-3.6-flash",
		LogRequests:            true,
		CookieFile:             "",
		Proxy:                  "",
		Impersonate:            "chrome_146",
		DBPath:                 "./data/gemini.db",
		AdminToken:             "",
		AdminEnabled:           true,
		RetentionDays:          30,
		PerIPConcurrent:        5,
		PerIPRPM:               30,
		PerIPRPH:               80,
		ProxyCooldownMin:       120,
		FallbackDirect:         false,
		StrictProxyBinding:     true,
		ExtSyncLeaseMin:        defaultExtSyncLeaseMin,
		FallbackAnon:           false,
		GeminiBLAuto:           true,
		MaxPromptBytes:         128000,
		MultiTurn:              false,
		AutoDeleteConversation: false,
		AnonFirst:              false,
		TemporaryChat:          false,
		ImageUpscale:           false,
		WebChannel:             false,
		FirefoxFingerprint:     false,
		StrictModel:            false,
		StrictModelCooldownMin: 300,
	}
}

func loadConfig(path string) error {
	cfg = defaultConfig()
	if path == "" {
		for _, p := range []string{"./config.json", os.ExpandEnv("$HOME/.config/gemini-web2api/config.json")} {
			if _, err := os.Stat(p); err == nil {
				path = p
				break
			}
		}
	}
	if path != "" {
		data, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		if err := json.Unmarshal(data, &cfg); err != nil {
			return err
		}
	}
	if err := validateExtSyncLeaseMin(cfg.ExtSyncLeaseMin); err != nil {
		return err
	}
	extLeaseMu.Lock()
	extLeaseVal = cfg.ExtSyncLeaseMin
	extLeaseLoadedKV = false
	extLeaseMu.Unlock()
	return nil
}
