package app

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

// ModelDowngradedError 表示 strict_model 开着时上游把请求静默降级了。
// 它不是上游故障：同一个号重试只会再降级一次，所以重试循环见到它直接停。
type ModelDowngradedError struct {
	Requested string // 请求模型的显示名（ModelConfig.Upstream）
	Reported  string // 服务端自报实际用的
	AccountID int64  // 被降级的号，0 = 匿名
	// RetryAfter 是全池都在冷却时最早那个号解冻还要多久，0 = 不知道。
	RetryAfter time.Duration
	// ResetAt 是上游响应中直接解析出的精确配额重置时刻（零值表示未携带，需走 jSf9Qc 查询）。
	ResetAt time.Time
}

func (e *ModelDowngradedError) Error() string {
	if e.Reported == "" {
		return fmt.Sprintf("every cookie account was recently downgraded on %s "+
			"(quota exhausted; strict_model is on), retry after %s", e.Requested, e.RetryAfter.Round(time.Second))
	}
	return fmt.Sprintf("requested %s but upstream answered with %s "+
		"(account quota for this model is likely exhausted; strict_model is on)", e.Requested, e.Reported)
}

// 被降级的号按（账号, 模型）冷却：额度按档位算，Argon 用完了 Flash 照样能用，
// 所以不能把整个号停掉。只放内存——重启后每个号最多再被降级一次就重新记上。
type downgradeKey struct {
	accountID int64
	model     string // ModelConfig.Upstream
}

const kvStrictModelCooldowns = "strict_model_cooldowns"

type persistedDowngradeEntry struct {
	AccountID int64  `json:"account_id"`
	Model     string `json:"model"`
	UntilMs   int64  `json:"until_ms"`
	UntilUnix int64  `json:"until_unix,omitempty"`
}

var (
	downgradeMu    sync.Mutex
	downgradeUntil = map[downgradeKey]time.Time{}
)

// persistDowngradesLocked 将当前未过期的降级冷却表序列化写入 SQLite kv 表（调用方须持有 downgradeMu）。
func persistDowngradesLocked(now time.Time) {
	if dbw == nil {
		return
	}
	entries := make([]persistedDowngradeEntry, 0, len(downgradeUntil))
	for k, until := range downgradeUntil {
		if k.accountID <= 0 || k.model == "" || !until.After(now) {
			continue
		}
		entries = append(entries, persistedDowngradeEntry{
			AccountID: k.accountID,
			Model:     k.model,
			UntilMs:   until.UnixMilli(),
		})
	}
	if len(entries) == 0 {
		_ = kvDelete(kvStrictModelCooldowns)
		return
	}
	slices.SortFunc(entries, func(a, b persistedDowngradeEntry) int {
		if a.AccountID < b.AccountID {
			return -1
		}
		if a.AccountID > b.AccountID {
			return 1
		}
		return strings.Compare(a.Model, b.Model)
	})
	if b, err := json.Marshal(entries); err == nil {
		_ = kvSet(kvStrictModelCooldowns, string(b))
	}
}

// loadPersistedDowngrades 在进程启动（打开 SQLite）或重启恢复时加载降级冷却表，并自动清理已过期项。
func loadPersistedDowngrades() {
	raw := strings.TrimSpace(kvGet(kvStrictModelCooldowns))
	now := time.Now()

	downgradeMu.Lock()
	defer downgradeMu.Unlock()

	for k, until := range downgradeUntil {
		if !until.After(now) {
			delete(downgradeUntil, k)
		}
	}
	if raw == "" {
		return
	}
	var entries []persistedDowngradeEntry
	if err := json.Unmarshal([]byte(raw), &entries); err != nil {
		logf("[strict_model] 解析持久化冷却表失败，已清理损坏记录: %v", err)
		_ = kvDelete(kvStrictModelCooldowns)
		return
	}
	pruned := false
	for _, e := range entries {
		var until time.Time
		if e.UntilMs > 0 {
			until = time.UnixMilli(e.UntilMs)
		} else if e.UntilUnix > 0 {
			until = time.Unix(e.UntilUnix, 0)
		}
		if e.AccountID <= 0 || e.Model == "" || !until.After(now) {
			pruned = true
			continue
		}
		downgradeUntil[downgradeKey{accountID: e.AccountID, model: e.Model}] = until
	}
	if pruned {
		persistDowngradesLocked(now)
	}
}

// quotaResetFn 查账号额度用完后的重置时间，便于测试替换。
var quotaResetFn = accountQuotaReset

// 冷却到重置时间之后再多等一会，免得刚好卡在重置那一秒又被降级。
const (
	quotaResetMargin      = time.Minute
	minQuotaResetCooldown = time.Minute
	maxQuotaResetCooldown = 24 * time.Hour
)

// clampQuotaResetUntil 为真实配额重置时间加上余量与保护上下限，
// 避免时钟偏差导致 0 秒解冻死循环，或异常时间戳导致单号锁死数周。
func clampQuotaResetUntil(now, reset time.Time) time.Time {
	until := reset.Add(quotaResetMargin)
	if minUntil := now.Add(minQuotaResetCooldown); until.Before(minUntil) {
		return minUntil
	}
	if maxUntil := now.Add(maxQuotaResetCooldown); until.After(maxUntil) {
		return maxUntil
	}
	return until
}

// markDowngraded 先按 strict_model_cooldown_min 冷却，再异步查一次用量（jSf9Qc）：
// 有额度桶用完时改成冷却到它的重置时间（带保护上下限，5 小时桶可能远早于固定 2/5 小时值）；
// 没用完或查不到就维持固定值。降级时额度还有大量剩余的不放宽——号没有这个档位时（免费号
// 请求付费模型）额度一直有剩余、但每次都会降级。异步是为了不拖慢换号重试。
func markDowngraded(accountID int64, mc ModelConfig) {
	markDowngradedWithReset(accountID, mc, time.Time{})
}

func markDowngradedWithReset(accountID int64, mc ModelConfig, upstreamReset time.Time) {
	mins := rtCfg().StrictModelCooldownMin
	if accountID == 0 || mins <= 0 {
		return
	}
	now := time.Now()
	key := downgradeKey{accountID, mc.Upstream}
	if !upstreamReset.IsZero() {
		until := clampQuotaResetUntil(now, upstreamReset)
		downgradeMu.Lock()
		downgradeUntil[key] = until
		persistDowngradesLocked(now)
		downgradeMu.Unlock()
		logf("[strict_model] 账号 #%d 按上游重置时间冷却 %s 到 %s", accountID, mc.Upstream, until.Format(time.RFC3339))
		return
	}
	fixed := now.Add(time.Duration(mins) * time.Minute)
	downgradeMu.Lock()
	downgradeUntil[key] = fixed
	persistDowngradesLocked(now)
	downgradeMu.Unlock()

	go func() {
		reset, ok := quotaResetFn(accountID)
		if !ok {
			return
		}
		nowAsync := time.Now()
		until := clampQuotaResetUntil(nowAsync, reset)
		downgradeMu.Lock()
		// 查的这段时间里若又被标过一次（或被清掉）就不覆盖，以较新的标记为准。
		if cur, exists := downgradeUntil[key]; exists && cur.Equal(fixed) {
			downgradeUntil[key] = until
			persistDowngradesLocked(nowAsync)
		}
		downgradeMu.Unlock()
		logf("[strict_model] 账号 #%d 额度已用完，%s 冷却到 %s", accountID, mc.Upstream, until.Format(time.RFC3339))
	}()
}

// coolingAccounts 返回正在为 mc 冷却的号，以及其中最早那个还要多久解冻。顺手清掉过期项。
func coolingAccounts(mc ModelConfig) (map[int64]bool, time.Duration) {
	out := map[int64]bool{}
	var soonest time.Duration
	now := time.Now()
	downgradeMu.Lock()
	defer downgradeMu.Unlock()
	pruned := false
	for k, until := range downgradeUntil {
		left := until.Sub(now)
		if left <= 0 {
			delete(downgradeUntil, k)
			pruned = true
			continue
		}
		if k.model != mc.Upstream {
			continue
		}
		out[k.accountID] = true
		if soonest == 0 || left < soonest {
			soonest = left
		}
	}
	if pruned {
		persistDowngradesLocked(now)
	}
	return out, soonest
}

// pickAccountForModel 挑号，跳过 exclude（本次请求里已经被降级过的）和正在为 mc 冷却的号。
// 返回的 skip 是两者合集，换号重取时要接着用它。
//
// 池里有号但全被跳过时报 *ModelDowngradedError，而不是返回 nil 让请求退成匿名：
// 匿名对登录模型同样是降级，那正是开 strict_model 想避免的。
func pickAccountForModel(mc ModelConfig, exclude map[int64]bool) (*CookieAccount, map[int64]bool, error) {
	a, _, skip, err := selectAccountForModel(mc, exclude, false)
	return a, skip, err
}

// acquireAccountForModel 同 pickAccountForModel，但原子递增挑中账号的 inFlight 在途计数，
// 调用方必须通过 defer 调用返回的 release 函数以确保零泄漏。
func acquireAccountForModel(mc ModelConfig, exclude map[int64]bool) (*CookieAccount, func(), map[int64]bool, error) {
	return selectAccountForModel(mc, exclude, true)
}

func selectAccountForModel(mc ModelConfig, exclude map[int64]bool, acquire bool) (*CookieAccount, func(), map[int64]bool, error) {
	skip := map[int64]bool{}
	for id := range exclude {
		skip[id] = true
	}
	var soonest time.Duration
	if rtCfg().StrictModel && mc.Upstream != "" {
		var cooling map[int64]bool
		cooling, soonest = coolingAccounts(mc)
		for id := range cooling {
			skip[id] = true
		}
	}
	if a, rel, ok := pickAndAcquireCookieAccountWhere(skip, nil, acquire); ok {
		return a, rel, skip, nil
	}
	if len(skip) > 0 && hasCookie() {
		return nil, func() {}, skip, &ModelDowngradedError{Requested: mc.Upstream, RetryAfter: soonest}
	}
	return nil, func() {}, skip, nil
}

// retryOnAnotherAccount 判断一次降级要不要换号重来，要的话先把这个号记进冷却和 exclude。
// 匿名降级没号可换；已经吐过内容的不能重来（客户端会收到两遍）。
func retryOnAnotherAccount(res *StreamResult, err error, mc ModelConfig, exclude map[int64]bool) bool {
	// 免费号读不下这么长的正文（请求没发出去）：换个号，池里可能有付费号。指定了号的不换。
	var ptl *PromptTooLongError
	if errors.As(err, &ptl) && ptl.Kind == limitFreeContext && res != nil && res.AccountID > 0 && mc.PinAccountID == 0 {
		exclude[res.AccountID] = true
		logf("[context] 账号 #%d 是免费号，正文约 %d token 超过它的上限，换号", res.AccountID, ptl.Tokens)
		return true
	}
	var mde *ModelDowngradedError
	if !errors.As(err, &mde) || mde.AccountID == 0 {
		return false
	}
	markDowngradedWithReset(mde.AccountID, mc, mde.ResetAt)
	exclude[mde.AccountID] = true
	logf("[strict_model] 账号 #%d 在 %s 上被降级成 %s", mde.AccountID, mc.Upstream, mde.Reported)
	return res == nil || (res.Emitted == "" && res.EmittedReasoning == "")
}

// retryAfterSecondsForModelDowngrade 计算降级/全池冷却 429 响应的标准整数秒 Retry-After（恒 >= 1）。
func retryAfterSecondsForModelDowngrade(e *ModelDowngradedError) int {
	var wait time.Duration
	if e != nil {
		wait = e.RetryAfter
		if wait <= 0 && e.Requested != "" {
			_, wait = coolingAccounts(ModelConfig{Upstream: e.Requested})
		}
	}
	if wait <= 0 {
		return 1
	}
	sec := int(math.Ceil(wait.Seconds()))
	if sec < 1 {
		return 1
	}
	return sec
}

// writeModelDowngraded 回 429 insufficient_quota：跟 OpenAI 额度用完同一个形状，
// 统一附带标准整数秒 Retry-After 头（>= 1 秒），保留原有 JSON 错误结构。
func writeModelDowngraded(w http.ResponseWriter, e *ModelDowngradedError) {
	w.Header().Set("Retry-After", strconv.Itoa(retryAfterSecondsForModelDowngrade(e)))
	msg := "model downgraded (quota exhausted; strict_model is on)"
	if e != nil {
		msg = e.Error()
	}
	writeJSON(w, 429, map[string]interface{}{"error": map[string]string{
		"message": msg,
		"type":    "insufficient_quota",
		"code":    "model_downgraded",
	}})
}

// strictLineCheck 返回逐行检查降级的函数；开关关着或模型没登记 Upstream 时返回 nil。
// 每行先过它再转发正文：显示名跟第一段正文在同一行或更早出现（2026-10-24 实测
// 逐行看过），所以先查再发就能在第一个字出去之前掐断。
func strictLineCheck(mc ModelConfig, accountID func() int64) func(line string) error {
	if !rtCfg().StrictModel || mc.Upstream == "" {
		return nil
	}
	return func(line string) error {
		if name := extractUpstreamModel(line); name != "" && modelDowngradedForAccount(mc, name, accountID()) {
			return &ModelDowngradedError{
				Requested: mc.Upstream,
				Reported:  name,
				AccountID: accountID(),
				ResetAt:   extractUpstreamResetTime(line),
			}
		}
		return nil
	}
}

// upstreamResetEpochRe 匹配上游配额/错误帧里显式携带的重置 Unix 秒级时间戳（如有，例如 retry/reset 元数据）。
var upstreamResetEpochRe = regexp.MustCompile(`(?i)"(?:reset_at|resets_at|quota_reset_at)"\s*:\s*(\d{10})`)

func extractUpstreamResetTime(raw string) time.Time {
	m := upstreamResetEpochRe.FindStringSubmatch(raw)
	if len(m) < 2 {
		return time.Time{}
	}
	sec, err := strconv.ParseInt(m[1], 10, 64)
	if err != nil || sec <= 0 {
		return time.Time{}
	}
	return time.Unix(sec, 0)
}

// modelNameFoldRe 把字母数字和点以外的东西都折成空格：连字符、全角后缀（"扩展"）
// 一并抹掉，"3.5 Flash-Lite" 和 "3.5 flash lite" 才比得上。
var modelNameFoldRe = regexp.MustCompile(`[^a-z0-9.]+`)

// leadingGen4VerRe 匹配第 4+ 代模型的版本号前缀（如 "4 ", "4.1 ", "4.5 "），用于同元素代号小版本升级放行。
var leadingGen4VerRe = regexp.MustCompile(`^[4-9](?:\.\d+)?\s+`)

func foldModelName(s string) string {
	folded := strings.TrimSpace(modelNameFoldRe.ReplaceAllString(strings.ToLower(s), " "))
	return strings.TrimPrefix(folded, "gemini ")
}

var genericModelWords = map[string]bool{
	"flash": true, "pro": true, "lite": true, "fast": true,
	"auto": true, "ultra": true, "nano": true, "mini": true,
}

func isElementCodename(folded string) bool {
	if folded == "" || genericModelWords[folded] {
		return false
	}
	for i := 0; i < len(folded); i++ {
		if folded[i] < 'a' || folded[i] > 'z' {
			return false
		}
	}
	return true
}

func matchesFoldedModel(got, candidate string) bool {
	if candidate == "" || got == "" {
		return false
	}
	if got == candidate || strings.HasPrefix(got, candidate+" ") {
		return true
	}
	if isElementCodename(candidate) {
		if stripped := leadingGen4VerRe.ReplaceAllString(got, ""); stripped != got {
			if stripped == candidate || strings.HasPrefix(stripped, candidate+" ") {
				return true
			}
		}
	}
	return false
}

// crossFamilyBlockedForSlot 是跨族防降级硬红线：
//   - 请求 Neon/Pro (Mode 3) 绝不放行 Carbon/Argon/Helium/Hydrogen/Flash/Lite/Fast；
//   - 请求 Carbon/Argon (Mode 8) 绝不放行 Neon/Pro/Helium/Hydrogen/Flash/Lite/Fast；
//   - 请求 Helium/Hydrogen (hexHydrogen4) 绝不放行 Neon/Pro/Carbon/Argon/3.x Flash/Lite/Fast；
//   - 任何非 Flash-Lite 槽位绝不放行 Lite/Fast。
func crossFamilyBlockedForSlot(hexID, reported string) bool {
	folded := foldModelName(reported)
	if folded == "" {
		return true
	}
	tokens := strings.Fields(folded)
	hasAny := func(bad ...string) bool {
		for _, tok := range tokens {
			if slices.Contains(bad, tok) {
				return true
			}
		}
		return false
	}
	if hexID != hexFlashLite && hasAny("lite", "fast") {
		return true
	}
	switch hexID {
	case hexNeon4, hexPro31:
		return hasAny("carbon", "argon", "helium", "hydrogen", "flash", "lite", "fast")
	case hexArgon4:
		return hasAny("neon", "pro", "helium", "hydrogen", "flash", "lite", "fast")
	case hexHydrogen4:
		return hasAny("neon", "pro", "carbon", "argon", "flash", "lite", "fast", "3.5", "3.6", "3.7", "3.8")
	case hexFlash36:
		return hasAny("neon", "pro", "carbon", "argon", "lite", "fast", "3.5")
	default:
		return true
	}
}

func isKnownModelFamily(folded string) bool {
	for _, tok := range strings.Fields(folded) {
		switch tok {
		case "neon", "pro", "carbon", "argon", "helium", "hydrogen", "flash", "lite", "fast":
			return true
		}
	}
	return false
}

// ─── otAQ7b 动态同槽位模型目录缓存（防 Google 原地改代号引发全池 429） ─────────────

const (
	modelCatalogTTL      = 30 * time.Minute
	modelCatalogRetryTTL = 15 * time.Second
)

type catalogFlightCall struct {
	done chan struct{}
	ok   bool
}

var (
	modelCatalogMu      sync.RWMutex
	dynamicSlotNames    = map[string][]string{} // hexID -> otAQ7b 登记的官方显示名
	modelCatalogUntil   time.Time
	catalogInFlight     *catalogFlightCall
	fetchModelCatalogFn = fetchModelCatalog
)

func resetModelCatalogCache() {
	modelCatalogMu.Lock()
	dynamicSlotNames = map[string][]string{}
	modelCatalogUntil = time.Time{}
	catalogInFlight = nil
	modelCatalogMu.Unlock()
}

func isHex16(s string) bool {
	if len(s) != 16 {
		return false
	}
	for i := 0; i < 16; i++ {
		c := s[i]
		if !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')) {
			return false
		}
	}
	return true
}

// isPlausibleModelDisplayName 区分 otAQ7b 条目里的「模型显示名」（如 "Neon" / "4 Krypton" / "Gemini Boron"）
// 与「内部代号」（如 "Krypton4p0"）或「功能描述」（如 "Deeper analysis"、"Everyday help"）。
func isPlausibleModelDisplayName(s string) bool {
	s = strings.TrimSpace(s)
	if len(s) < 2 || len(s) > 32 || isHex16(s) {
		return false
	}
	if strings.ContainsAny(s, ",:;/\\_!?()[]{}") || strings.Contains(strings.ToLower(s), "4p0") || strings.Contains(strings.ToLower(s), "3p") {
		return false
	}
	words := strings.Fields(s)
	if len(words) == 0 || len(words) > 4 {
		return false
	}
	hasAlphaWord := false
	for _, w := range words {
		c := w[0]
		if c >= '0' && c <= '9' {
			continue
		}
		if c < 'A' || c > 'Z' {
			return false // 描述句子（如 "Deeper analysis"）次词小写，模型名各词均大写开头
		}
		hasAlphaWord = true
	}
	return hasAlphaWord
}

// parseModelCatalog 从 batchexecute?rpcids=otAQ7b 响应体提取主槽位 hexID -> 官方显示名映射。
// 仅认每个模型条目的主 hex（首位 hex 或首子数组首位 hex），忽略 compat 兼容列表里的旧 hex，
// 并强制通过跨族防降级护栏过滤。
func parseModelCatalog(body string) map[string][]string {
	out := map[string][]string{}
	var walk func(v any)
	walk = func(v any) {
		arr, ok := v.([]any)
		if !ok || len(arr) == 0 {
			return
		}
		primaryHex := ""
		if s, ok := arr[0].(string); ok && isHex16(s) {
			primaryHex = s
		} else if sub, ok := arr[0].([]any); ok && len(sub) > 0 {
			if s, ok := sub[0].(string); ok && isHex16(s) {
				primaryHex = s
			}
		}
		if primaryHex != "" {
			for _, elem := range arr[1:] {
				name, ok := elem.(string)
				if !ok || !isPlausibleModelDisplayName(name) || crossFamilyBlockedForSlot(primaryHex, name) {
					continue
				}
				if !slices.Contains(out[primaryHex], name) {
					out[primaryHex] = append(out[primaryHex], name)
				}
			}
			return
		}
		for _, child := range arr {
			walk(child)
		}
	}
	for _, p := range wrbPayloads(body) {
		walk(p)
	}
	return out
}

func fetchModelCatalog(accountID int64) (map[string][]string, bool) {
	var acct *CookieAccount
	releaseAcct := func() {}
	if accountID > 0 {
		acct = accountByID(accountID)
	}
	if acct == nil {
		if picked, rel, ok := acquireCookieAccountWhere(nil, func(a *CookieAccount) bool {
			return strings.TrimSpace(a.Cookie) != ""
		}); ok {
			acct = picked
			releaseAcct = rel
		}
	}
	defer releaseAcct()
	if acct == nil || acct.Cookie == "" {
		return nil, false
	}
	var rawBody string
	err := viaSlot(*acct, func(proxyURL string) error {
		xsrf, err := getXSRF(acct.Cookie, acct.AuthUser, proxyURL)
		if err != nil || xsrf == "" {
			if err == nil {
				err = fmt.Errorf("no XSRF token")
			}
			return err
		}
		freq, _ := json.Marshal([]any{[]any{[]any{"otAQ7b", "[]", nil, "generic"}}})
		form := url.Values{"f.req": {string(freq)}, "at": {xsrf}}
		ep := fmt.Sprintf("%s/_/BardChatUi/data/batchexecute?rpcids=otAQ7b&source-path=%%2Fapp&bl=%s&hl=en&_reqid=%d&rt=c",
			geminiBase(acct.AuthUser), currentBL(proxyURL), time.Now().UnixNano()%1000000)
		h := buildGeminiHeaders(acct.Cookie, extractSAPISID(acct.Cookie), "")
		setAuthUserHeaders(h, acct.AuthUser)
		delete(h, "x-goog-ext-525001261-jspb")
		st, _, b, err := uploadPost(ep, h, []byte(form.Encode()), proxyURL)
		if err != nil {
			return err
		}
		if st != 200 {
			return fmt.Errorf("otAQ7b HTTP %d", st)
		}
		rawBody = string(b)
		return nil
	})
	if err != nil {
		logf("[strict_model] 拉取 otAQ7b 模型目录失败: %v", err)
		return nil, false
	}
	cat := parseModelCatalog(rawBody)
	return cat, len(cat) > 0
}

func dynamicSlotMatches(hexID, reported string, accountID int64) bool {
	if hexID == "" || crossFamilyBlockedForSlot(hexID, reported) {
		return false
	}
	got := foldModelName(reported)
	if got == "" || isKnownModelFamily(got) {
		return false
	}
	checkCached := func() (matched, fresh bool) {
		modelCatalogMu.RLock()
		defer modelCatalogMu.RUnlock()
		fresh = time.Now().Before(modelCatalogUntil)
		for _, alias := range dynamicSlotNames[hexID] {
			if matchesFoldedModel(got, foldModelName(alias)) {
				return true, fresh
			}
		}
		return false, fresh
	}
	if matched, fresh := checkCached(); matched {
		return true
	} else if fresh {
		return false
	}

	// Singleflight 合并并发目录刷新：避免多路并发请求同时遇到新代号时重复打 otAQ7b。
	ok := refreshModelCatalogSingleflight(accountID)
	if !ok {
		return false
	}
	matched, _ := checkCached()
	if matched {
		logf("[strict_model] otAQ7b 动态确认槽位 %s 原地更名为 %q，放行不误判降级", hexID, reported)
	}
	return matched
}

func refreshModelCatalogSingleflight(accountID int64) bool {
	modelCatalogMu.Lock()
	if time.Now().Before(modelCatalogUntil) {
		hasEntries := len(dynamicSlotNames) > 0
		modelCatalogMu.Unlock()
		return hasEntries
	}
	if f := catalogInFlight; f != nil {
		modelCatalogMu.Unlock()
		<-f.done
		return f.ok
	}
	f := &catalogFlightCall{done: make(chan struct{})}
	catalogInFlight = f
	modelCatalogMu.Unlock()

	var cat map[string][]string
	var ok bool
	defer func() {
		modelCatalogMu.Lock()
		if ok {
			modelCatalogUntil = time.Now().Add(modelCatalogTTL)
			for k, names := range cat {
				dynamicSlotNames[k] = names
			}
		} else {
			// 拉取失败只做短暂退避（15s），防止锁死 30 分钟导致偶发抖动后无法自愈。
			modelCatalogUntil = time.Now().Add(modelCatalogRetryTTL)
		}
		f.ok = ok
		if catalogInFlight == f {
			catalogInFlight = nil
		}
		modelCatalogMu.Unlock()
		close(f.done)
	}()

	cat, ok = fetchModelCatalogFn(accountID)
	return ok
}

// modelDowngraded 判断服务端自报的显示名是不是请求的那个模型。
//
// 按「整词前缀」比：思考档会在名字后面挂后缀（"3.1 Pro High"、"3.6 Flash 扩展"），
// 后缀改过名（扩展 → High），所以只认前缀；但必须断在词边界，否则 "3.5 Flash" 会
// 把 "3.5 Flash-Lite" 当成自己。
//
// 看不见就不判：没自报（reported 为空）或模型没登记 Upstream 一律当没降级——
// 误报会让开了开关的人白白丢请求，比漏判更伤。
// 已确认的原地改名可由 UpstreamAliases 及 otAQ7b 动态同槽位目录放行（跨族防降级红线严格拦截）。
func modelDowngraded(mc ModelConfig, reported string) bool {
	return modelDowngradedForAccount(mc, reported, 0)
}

func modelDowngradedForAccount(mc ModelConfig, reported string, accountID int64) bool {
	want := foldModelName(mc.Upstream)
	got := foldModelName(reported)
	if want == "" || got == "" {
		return false
	}
	// 上游切到了生图 / 音乐后端：不是额度降级，换号只会重复生成（#105）
	if reportedMediaTool(reported) != 0 {
		return false
	}
	if matchesFoldedModel(got, want) {
		return false
	}
	for _, alias := range mc.UpstreamAliases {
		if matchesFoldedModel(got, foldModelName(alias)) {
			return false
		}
	}
	if dynamicSlotMatches(mc.HexID, reported, accountID) {
		return false
	}
	return true
}
