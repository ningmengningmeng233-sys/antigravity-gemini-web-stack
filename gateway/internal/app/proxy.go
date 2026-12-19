package app

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type Proxy struct {
	ID        int64  `json:"id"`
	Name      string `json:"name"`
	URL       string `json:"url"`
	Enabled   bool   `json:"enabled"`
	Weight    int    `json:"weight"`
	FailCount int    `json:"fail_count"`
	LastUsed  int64  `json:"last_used"`
	LastError string `json:"last_error"`
	CreatedAt int64  `json:"created_at"`
}

var (
	proxyMu     sync.RWMutex
	proxyCache  []Proxy
	proxyCursor uint64
)

// loadProxies 从 DB 刷新内存里的代理列表。
//
// 读一半失败时**保留上一次的池子**，绝不用半截结果覆盖。
// 旧写法有两个静默失效点：Scan 出错 continue（悄悄漏掉一个代理）、rows.Err()
// 完全不查（遍历中断当成正常读完）。两者都会让 proxyCache 变短甚至变空，而
// acquireSlot 用 len(proxyCache)==0 判断"没配代理池"，于是**池子一空就退回直连**
// —— 部署者的真实 IP 直接暴露给上游，日志上只看到偶发的直连请求。
//
// 这条路径每个请求都会走（recordProxyResult 结束就调），而 WAL 模式下并发
// UPDATE 期间 rows.Next() 完全可能返回 SQLITE_BUSY，所以"偶发"就是这么来的。
func loadProxies() {
	rows, err := getDB().Query(`SELECT id, name, url, enabled, weight, fail_count,
        COALESCE(last_used,0), COALESCE(last_error,''), created_at FROM proxies ORDER BY id`)
	if err != nil {
		logf("[proxy] 读取失败，保留上一次的代理池: %v", err)
		return
	}
	defer rows.Close()
	var list []Proxy
	for rows.Next() {
		var p Proxy
		var enabled int
		if err := rows.Scan(&p.ID, &p.Name, &p.URL, &enabled, &p.Weight, &p.FailCount,
			&p.LastUsed, &p.LastError, &p.CreatedAt); err != nil {
			logf("[proxy] 有行读不出来，保留上一次的代理池: %v", err)
			return
		}
		p.Enabled = enabled == 1
		list = append(list, p)
	}
	if err := rows.Err(); err != nil {
		logf("[proxy] 遍历中断，保留上一次的代理池: %v", err)
		return
	}
	proxyMu.Lock()
	proxyCache = list
	proxyMu.Unlock()
}

// 连续失败到这个次数就把代理熔断，等冷却期过了再放回池子。
const proxyFailThreshold = 5

// proxyUsable 判断这条代理现在能不能用。
//
// 熔断不是永久除名：被 Google 拦掉的出口实测 106-121 分钟就自动恢复，而旧写法
// 只认 fail_count<5，一旦超了就再也选不中，也就永远等不到一次成功把 fail_count
// 清零 —— 只能去面板手动重置。冷却期从 last_used（也就是最后一次尝试）算起，
// 放回去再失败一次就重新计时。
//
// cooldownMin<=0 表示关掉冷却，退回"熔断即永久除名"的旧行为。
func proxyUsable(p Proxy, now int64, cooldownMin int) bool {
	if !p.Enabled {
		return false
	}
	if p.FailCount < proxyFailThreshold {
		return true
	}
	if cooldownMin <= 0 {
		return false
	}
	return now-p.LastUsed >= int64(cooldownMin)*60
}

// kv 里记迁移/播种状态的键。
const (
	kvLegacyProxyDone = "legacy_static_proxy_migrated"
	kvSeededProxyID   = "seeded_proxy_id"
	kvSeededProxyURL  = "seeded_proxy_url"
)

// seedProxiesFromConfig 把启动参数和历史遗留的「静态代理」并进代理池。
//
// 以前代理有两个入口：代理池，和「设置」页那个单独的静态代理文本框（池空时才用）。
// 后者不是"简单版"而是**残废版** —— 它走的是 picked.ID=0 这条路，于是跟直连共用
// 同一个限流 slot、recordProxyResult 压根不会被调用，也就没有失败计数、没有熔断、
// 没有冷却、面板上看不到任何状态。池子里放一个，处处严格更好。
//
// 现在请求路径只认池子，这个函数负责把旧入口的值搬进来。
func seedProxiesFromConfig() {
	migrateLegacyStaticProxy()
	syncSeededProxy()
}

// migrateLegacyStaticProxy 一次性把 kv 里遗留的静态代理搬进池子。
//
// 两条保命规则，都是针对"用户的库已经在跑"这个前提：
//
//  1. **入池成功才标记完成**，失败就原样留着下次再试。旧版的
//     validateRuntimeConfig 对这个字段零校验，用户完全可能存的是 `1.2.3.4:8080`
//     这种缺 scheme 的值，而 proxyCreate 会拒收它 —— 先清值再入池的话，用户升级
//     后代理凭空消失，流量全转直连然后被上游拦。
//  2. 用**独立的迁移标记**，不去改写 runtime_config 那个 JSON。少动一次已有数据
//     就少一分把别的字段写坏的风险；顺带回滚到旧版时那条静态代理还在，行为不变。
func migrateLegacyStaticProxy() {
	if kvGet(kvLegacyProxyDone) == "1" {
		return
	}
	v := strings.TrimSpace(legacyStaticProxy())
	if v == "" {
		_ = kvSet(kvLegacyProxyDone, "1") // 本来就没有，标记掉免得每次启动都解析一遍
		return
	}
	if !poolHasProxyURL(v) {
		if _, err := proxyCreate("原静态代理", v, 1); err != nil {
			logf("[proxy] 「设置」页的静态代理迁入池子失败，原值保留、下次启动重试: %v", err)
			return
		}
		logf("[proxy] 「设置」页的静态代理已迁入代理池")
	}
	_ = kvSet(kvLegacyProxyDone, "1")
}

// legacyStaticProxy 只读地取 kv 里遗留的 runtime_config.proxy。
// RuntimeConfig 已经没有这个字段了，所以只能直接看原始 JSON。
func legacyStaticProxy() string {
	raw := kvGet(runtimeConfigKey)
	if raw == "" {
		return ""
	}
	var m map[string]interface{}
	if err := json.Unmarshal([]byte(raw), &m); err != nil {
		return ""
	}
	v, _ := m["proxy"].(string)
	return v
}

// syncSeededProxy 让池子里跟着 --proxy / config.json 走一条记录。
//
// 启动参数是**声明式**的：值变了就更新同一条，而不是再加一条。按 URL 去重的写法
// 挡不住这个 —— 用户把 compose 里的代理换掉，旧那条会留在池子里继续 enabled、
// 继续接流量，成了一条谁也不知道还在用的僵尸出口。
//
// 值没变时**完全不碰池子**：用户在面板上对这条记录的增删改停用，都以面板为准。
func syncSeededProxy() {
	url := strings.TrimSpace(cfg.Proxy)
	prev := kvGet(kvSeededProxyURL)
	if url == prev {
		return
	}
	dropSeededProxy(prev)
	if url == "" {
		_ = kvSet(kvSeededProxyURL, "")
		_ = kvSet(kvSeededProxyID, "")
		logf("[proxy] --proxy 已从启动参数移除，对应的池子记录一并撤下")
		return
	}
	if poolHasProxyURL(url) {
		// 用户自己已经在面板加过同一个出口，不重复建，只记下来
		_ = kvSet(kvSeededProxyURL, url)
		_ = kvSet(kvSeededProxyID, "")
		return
	}
	id, err := proxyCreate("启动参数", url, 1)
	if err != nil {
		logf("[proxy] --proxy 入池失败: %v", err)
		return // 不记 URL，下次启动还会再试
	}
	_ = kvSet(kvSeededProxyURL, url)
	_ = kvSet(kvSeededProxyID, strconv.FormatInt(id, 10))
	logf("[proxy] --proxy / config.json 的代理已加入代理池")
}

// dropSeededProxy 撤掉上一次由启动参数建的那条。
// 只在这条记录**还是我们建时那个 URL** 时才删 —— 用户在面板上把它改成别的出口了，
// 就说明他接管了这条记录，不该被启动参数的变更连坐删掉。
func dropSeededProxy(prevURL string) {
	idStr := kvGet(kvSeededProxyID)
	if idStr == "" || prevURL == "" {
		return
	}
	id, err := strconv.ParseInt(idStr, 10, 64)
	if err != nil || id <= 0 {
		return
	}
	proxyMu.RLock()
	var found *Proxy
	for i := range proxyCache {
		if proxyCache[i].ID == id {
			p := proxyCache[i]
			found = &p
			break
		}
	}
	proxyMu.RUnlock()
	if found == nil || found.URL != prevURL {
		return
	}
	if err := proxyDelete(id); err != nil {
		logf("[proxy] 撤下旧的启动参数代理失败: %v", err)
	}
}

// poolHasProxyURL 池子里有没有这个 URL。
func poolHasProxyURL(url string) bool {
	proxyMu.RLock()
	defer proxyMu.RUnlock()
	for _, p := range proxyCache {
		if p.URL == url {
			return true
		}
	}
	return false
}

// pickProxyWithCapacity 找一个可用（enabled + 没熔断或已过冷却）且限流没满的代理。
// 返回 (proxy, ok)。所有代理都不可用或都满时返回 ok=false。
//
// 跟旧的 pickProxy 区别：会问 trySlotAcquire 看 slot 是否有容量；
// 调用方拿到的 slot 必须配套调 slotRelease(proxy.ID)。
func pickProxyWithCapacity() (Proxy, bool) {
	p, ok, _ := pickProxyPreferring(0)
	return p, ok
}

// hasConfiguredProxies 判断当前是否配置了代理池（只要池子里有代理记录，即使全部停用或冷却中，也算已配代理池，绝不允许保活悄悄直连漏本机 IP）。
func hasConfiguredProxies() bool {
	proxyMu.RLock()
	n := len(proxyCache)
	proxyMu.RUnlock()
	return n > 0 || strings.TrimSpace(cfg.Proxy) != ""
}

const maxProxyWheelWeight = 64

// buildWeightedProxyWheel 按真实权重构建交错加权轮询环（所有代理权重相等时退化为原顺序 1:1 环）。
func buildWeightedProxyWheel(pool []Proxy) []Proxy {
	if len(pool) <= 1 {
		return pool
	}
	weights := make([]int, len(pool))
	maxW := 1
	allOne := true
	for i, p := range pool {
		w := effectiveProxyWeight(p.Weight)
		if w > maxProxyWheelWeight {
			w = maxProxyWheelWeight
		}
		weights[i] = w
		if w > maxW {
			maxW = w
		}
		if w != 1 {
			allOne = false
		}
	}
	if allOne {
		return pool
	}
	wheel := make([]Proxy, 0, len(pool)*2)
	for r := 0; r < maxW; r++ {
		for i, p := range pool {
			if weights[i] > r {
				wheel = append(wheel, p)
			}
		}
	}
	return wheel
}

// pickProxyPreferring 优先挑 preferID 那个出口；
// 开启 strict_proxy_binding 且 preferID 仍是池中已启用代理时，冷却或满载绝不漂移换到其它出口；
// 未绑定（preferID<=0）或非严格模式下按 proxies.weight 加权轮询选择有容量的健康代理。
// When no route can be selected, reason is either a true slot limit
// (concurrent/rpm/rph/mixed), "cooling", or "unavailable" when all proxy circuits
// are disabled or cooling down. Do not conflate those cases.
func pickProxyPreferring(preferID int64) (Proxy, bool, string) {
	proxyMu.RLock()
	defer proxyMu.RUnlock()
	if len(proxyCache) == 0 {
		return Proxy{}, false, "unavailable"
	}
	now := time.Now().Unix()
	cooldown := rtCfg().ProxyCooldownMin

	if preferID > 0 && rtCfg().StrictProxyBinding {
		for _, p := range proxyCache {
			if p.ID == preferID {
				if p.Enabled {
					if !proxyUsable(p, now, cooldown) {
						return Proxy{}, false, "cooling"
					}
					if ok, reason := trySlotAcquire(p.ID); ok {
						return p, true, ""
					} else {
						return Proxy{}, false, reason
					}
				}
				break // 已手动停用：绑定失效，允许重新按权重分配
			}
		}
	}

	var pool []Proxy
	for _, p := range proxyCache {
		if proxyUsable(p, now, cooldown) {
			pool = append(pool, p)
		}
	}
	if len(pool) == 0 {
		return Proxy{}, false, "unavailable"
	}
	blockedReason := ""
	addReason := func(reason string) {
		if blockedReason == "" {
			blockedReason = reason
		} else if blockedReason != reason {
			blockedReason = "mixed"
		}
	}
	if preferID > 0 {
		for _, p := range pool {
			if p.ID == preferID {
				if ok, reason := trySlotAcquire(p.ID); ok {
					return p, true, ""
				} else {
					addReason(reason)
				}
				break
			}
		}
	}
	wheel := buildWeightedProxyWheel(pool)
	start := atomic.AddUint64(&proxyCursor, 1) - 1
	tried := make(map[int64]bool, len(pool))
	for i := 0; i < len(wheel); i++ {
		p := wheel[(int(start)+i)%len(wheel)]
		if tried[p.ID] {
			continue
		}
		tried[p.ID] = true
		if ok, reason := trySlotAcquire(p.ID); ok {
			return p, true, ""
		} else {
			addReason(reason)
		}
	}
	return Proxy{}, false, blockedReason
}

// pickHealthyProxyForBind 在非严格绑定模式下为未绑定/原代理已失效的账号挑选一条当前健康的代理用于绑定。
// 按「当前已绑启用账号数 / weight 最小 → weight 更高 → fail_count 更少 → ID 更小」挑选。
func pickHealthyProxyForBind() (Proxy, bool) {
	proxyMu.RLock()
	now := time.Now().Unix()
	cooldown := rtCfg().ProxyCooldownMin
	var usable []Proxy
	for _, p := range proxyCache {
		if proxyUsable(p, now, cooldown) && strings.TrimSpace(p.URL) != "" {
			usable = append(usable, p)
		}
	}
	proxyMu.RUnlock()
	if len(usable) == 0 {
		return Proxy{}, false
	}

	counts := make(map[int64]int, len(usable))
	for _, a := range accountList() {
		if a.Status == "enabled" && a.ProxyID > 0 {
			counts[a.ProxyID]++
		}
	}

	best := usable[0]
	for _, cand := range usable[1:] {
		bc, cc := counts[best.ID], counts[cand.ID]
		bw, cw := effectiveProxyWeight(best.Weight), effectiveProxyWeight(cand.Weight)
		lhs, rhs := int64(cc)*int64(bw), int64(bc)*int64(cw)
		if lhs != rhs {
			if lhs < rhs {
				best = cand
			}
			continue
		}
		if cw != bw {
			if cw > bw {
				best = cand
			}
			continue
		}
		if cand.FailCount != best.FailCount {
			if cand.FailCount < best.FailCount {
				best = cand
			}
			continue
		}
		if cand.ID < best.ID {
			best = cand
		}
	}
	return best, true
}

// recordProxyResult 回写一次请求的结果，并同步更新内存里那一条。
//
// 只改内存里的那一条，不整表重读：这个函数每个请求都会调，重读一次就是一次全表
// SELECT，而它自己刚发起过 UPDATE —— 高并发下正是这对读写在 WAL 上撞出 SQLITE_BUSY，
// 也就是代理池被读空、请求退回直连的触发条件。
//
// 代价是内存里的 FailCount++ 和 DB 的 fail_count+1 各算各的，别的进程直接改库会
// 让两边漂移。单进程持有这个库，重启也会从 DB 重新加载，可以接受。
func recordProxyResult(id int64, success bool, errStr string) {
	if id == 0 {
		return
	}
	now := time.Now().Unix()
	if success {
		_, _ = getDB().Exec(`UPDATE proxies SET fail_count=0, last_used=?, last_error='' WHERE id=?`, now, id)
	} else {
		_, _ = getDB().Exec(`UPDATE proxies SET fail_count=fail_count+1, last_used=?, last_error=? WHERE id=?`,
			now, errStr, id)
	}
	proxyMu.Lock()
	for i := range proxyCache {
		if proxyCache[i].ID != id {
			continue
		}
		proxyCache[i].LastUsed = now
		if success {
			proxyCache[i].FailCount = 0
			proxyCache[i].LastError = ""
		} else {
			proxyCache[i].FailCount++
			proxyCache[i].LastError = errStr
		}
		break
	}
	proxyMu.Unlock()
}

// CRUD ───────────────────────────────────────────────────────────────────────

func proxyCreate(name, url string, weight int) (int64, error) {
	if name == "" || url == "" {
		return 0, errors.New("name and url required")
	}
	if err := validateProxyURL(url); err != nil {
		return 0, err
	}
	if weight <= 0 {
		weight = 1
	}
	id, err := insertID(`INSERT INTO proxies(name, url, enabled, weight, created_at)
        VALUES (?,?,?,?,?)`, name, url, 1, weight, time.Now().Unix())
	if err != nil {
		return 0, err
	}
	loadProxies()
	return id, nil
}

// validateProxyURL 校验代理 URL 协议。
// 支持 http / https / socks5 / socks5h。
//
// scheme 按大小写不敏感比：URL 的 scheme 本来就不区分大小写，url.Parse 会统一转小写，
// 所以 HTTP:// 在 4.0.0 那条不做校验的静态代理路径上是能正常工作的。校验若大小写
// 敏感，升级时就会把这种值拦下来 —— 用户什么都没改，代理却不工作了。
func validateProxyURL(s string) error {
	low := strings.ToLower(s)
	for _, p := range []string{"http://", "https://", "socks5://", "socks5h://"} {
		if strings.HasPrefix(low, p) {
			return nil
		}
	}
	return errors.New("代理 URL 必须以 http:// / https:// / socks5:// / socks5h:// 开头")
}

func proxyUpdate(id int64, name, url string, enabled *bool, weight *int) error {
	q := `UPDATE proxies SET `
	args := []interface{}{}
	parts := []string{}
	if name != "" {
		parts = append(parts, "name=?")
		args = append(args, name)
	}
	if url != "" {
		parts = append(parts, "url=?")
		args = append(args, url)
	}
	if enabled != nil {
		v := 0
		if *enabled {
			v = 1
		}
		parts = append(parts, "enabled=?")
		args = append(args, v)
	}
	if weight != nil {
		parts = append(parts, "weight=?")
		args = append(args, *weight)
	}
	if len(parts) == 0 {
		return nil
	}
	q += joinComma(parts) + " WHERE id=?"
	args = append(args, id)
	_, err := getDB().Exec(q, args...)
	if err == nil {
		loadProxies()
	}
	return err
}

func proxyDelete(id int64) error {
	_, err := getDB().Exec(`DELETE FROM proxies WHERE id=?`, id)
	if err == nil {
		proxyHealthMu.Lock()
		delete(proxyHealthSnap, id)
		proxyHealthMu.Unlock()
		loadProxies()
	}
	return err
}

func proxyResetFailures(id int64) error {
	_, err := getDB().Exec(`UPDATE proxies SET fail_count=0, last_error='' WHERE id=?`, id)
	if err == nil {
		loadProxies()
	}
	return err
}

func listProxies() []Proxy {
	proxyMu.RLock()
	defer proxyMu.RUnlock()
	out := make([]Proxy, len(proxyCache))
	copy(out, proxyCache)
	return out
}

func joinComma(parts []string) string {
	out := ""
	for i, p := range parts {
		if i > 0 {
			out += ", "
		}
		out += p
	}
	return out
}

// proxyNameByID 按 id 找代理名，找不到返回空串（0 = 还没绑 / 直连）。
func proxyNameByID(id int64) string {
	if id <= 0 {
		return ""
	}
	proxyMu.RLock()
	defer proxyMu.RUnlock()
	for _, p := range proxyCache {
		if p.ID == id {
			return p.Name
		}
	}
	return ""
}

// proxyUsableByID 这个出口现在还能不能用（存在 + enabled + 没熔断或已过冷却）。
// 判断账号绑定的出口是不是还有效，无效才该重新绑。
// pickBoundProxy 只试账号绑定的那个出口（strict_proxy_binding 用）。
// bound=false 表示这个绑定已经不算数了（代理被删除或被手动禁用），调用方应照常轮询并重绑；
// bound=true 时 ok 说明拿没拿到它的 slot，reason 是没拿到的原因（熔断冷却记成 "cooling"）。
func pickBoundProxy(id int64) (p Proxy, ok bool, reason string, bound bool) {
	if id <= 0 {
		return Proxy{}, false, "", false
	}
	proxyMu.RLock()
	var found *Proxy
	for i := range proxyCache {
		if proxyCache[i].ID == id {
			c := proxyCache[i]
			found = &c
			break
		}
	}
	proxyMu.RUnlock()
	if found == nil || !found.Enabled {
		return Proxy{}, false, "", false
	}
	if !proxyUsable(*found, time.Now().Unix(), rtCfg().ProxyCooldownMin) {
		return *found, false, "cooling", true
	}
	if ok, reason := trySlotAcquire(found.ID); !ok {
		return *found, false, reason, true
	}
	return *found, true, "", true
}

func proxyExists(id int64) bool {
	proxyMu.RLock()
	defer proxyMu.RUnlock()
	for _, p := range proxyCache {
		if p.ID == id {
			return true
		}
	}
	return false
}

// strictBoundElsewhere：严格绑定开着时，这个号绑在另一个仍然有效的出口上，就不能借用当前出口。
func strictBoundElsewhere(a *CookieAccount, proxyID int64) bool {
	if a == nil || !rtCfg().StrictProxyBinding || a.ProxyID <= 0 || a.ProxyID == proxyID {
		return false
	}
	proxyMu.RLock()
	defer proxyMu.RUnlock()
	for _, p := range proxyCache {
		if p.ID == a.ProxyID {
			return p.Enabled
		}
	}
	return false
}

func proxyUsableByID(id int64) bool {
	if id <= 0 {
		return false
	}
	proxyMu.RLock()
	defer proxyMu.RUnlock()
	now := time.Now().Unix()
	cooldown := rtCfg().ProxyCooldownMin
	for _, p := range proxyCache {
		if p.ID == id {
			return proxyUsable(p, now, cooldown)
		}
	}
	return false
}

// proxyURLByID 按 id 取代理 URL，找不到返回空串（直连）。
func proxyURLByID(id int64) string {
	if id <= 0 {
		return ""
	}
	proxyMu.RLock()
	defer proxyMu.RUnlock()
	for _, p := range proxyCache {
		if p.ID == id {
			return p.URL
		}
	}
	return ""
}

// proxyByID 按 id 取代理快照。
func proxyByID(id int64) (Proxy, bool) {
	if id <= 0 {
		return Proxy{}, false
	}
	proxyMu.RLock()
	defer proxyMu.RUnlock()
	for _, p := range proxyCache {
		if p.ID == id {
			return p, true
		}
	}
	return Proxy{}, false
}

// proxySummaryByID 原子读取账号绑定代理的只读摘要字段（找不到或未绑定时返回 "", false, 0）。
func proxySummaryByID(id int64) (name string, enabled bool, failCount int) {
	p, ok := proxyByID(id)
	if !ok {
		return "", false, 0
	}
	return p.Name, p.Enabled, p.FailCount
}

// ─── 代理连通性轻量探测与一键均匀分配（v3.2.0） ─────────────────────────────────

// ProxyCheckSnapshot 记录管理端最近一次手动连通探测的内存快照（不干扰业务 fail_count 熔断语义）。
type ProxyCheckSnapshot struct {
	CheckedAt  int64  `json:"checked_at"`
	OK         bool   `json:"ok"`
	LatencyMs  int64  `json:"latency_ms"`
	StatusCode int    `json:"status_code"`
	Error      string `json:"error"`
}

// ProxyCheckResult 是 POST /admin/api/proxies/{id}/check 的响应结构。
type ProxyCheckResult struct {
	ProxyID      int64  `json:"proxy_id"`
	ProxyName    string `json:"proxy_name"`
	OK           bool   `json:"ok"`
	LatencyMs    int64  `json:"latency_ms"`
	StatusCode   int    `json:"status_code"`
	Error        string `json:"error"`
	FailCount    int    `json:"fail_count"`
	ResetApplied bool   `json:"reset_applied,omitempty"`
	Suggestion   string `json:"suggestion,omitempty"`
}

var (
	proxyHealthMu    sync.RWMutex
	proxyHealthSnap  = map[int64]ProxyCheckSnapshot{}
	proxyCheckTarget = "https://www.google.com/generate_204"
	// proxyCheckTimeout 是代理连通探测的默认超时（8 秒），测试可临时覆盖。
	proxyCheckTimeout = 8 * time.Second
	// proxyProbeFunc 发起轻量连通探测，支持单元测试注入替换。
	proxyProbeFunc = defaultProxyProbe
)

func proxyCheckSnapshotByID(id int64) (ProxyCheckSnapshot, bool) {
	proxyHealthMu.RLock()
	defer proxyHealthMu.RUnlock()
	s, ok := proxyHealthSnap[id]
	return s, ok
}

func defaultProxyProbe(ctx context.Context, proxyURL string) (int, error) {
	trimmed := strings.TrimSpace(proxyURL)
	if _, err := url.Parse(trimmed); err != nil {
		return 0, fmt.Errorf("invalid proxy url: %w", err)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, proxyCheckTarget, nil)
	if err != nil {
		return 0, err
	}
	applyChromeHeaders(req)
	resp, err := stdlibClientWithin(trimmed, int(proxyCheckTimeout.Seconds())).Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
	if resp.StatusCode >= 200 && resp.StatusCode < 300 {
		return resp.StatusCode, nil
	}
	if loc := resp.Header.Get("Location"); loc != "" {
		return resp.StatusCode, fmt.Errorf("upstream HTTP %d -> %s", resp.StatusCode, truncate(loc, 160))
	}
	return resp.StatusCode, fmt.Errorf("upstream HTTP %d", resp.StatusCode)
}

// checkProxyConnectivity 对指定代理执行轻量连通探测，返回结果与 HTTP 状态码（200 / 400 / 404）。
func checkProxyConnectivity(ctx context.Context, id int64, resetOnOK bool) (ProxyCheckResult, int) {
	if id <= 0 {
		return ProxyCheckResult{Error: "invalid proxy id"}, http.StatusBadRequest
	}
	p, exists := proxyByID(id)
	if !exists {
		return ProxyCheckResult{Error: "proxy not found"}, http.StatusNotFound
	}
	if ctx == nil {
		ctx = context.Background()
	}
	timeout := proxyCheckTimeout
	if timeout <= 0 {
		timeout = 8 * time.Second
	}
	probeCtx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()

	t0 := time.Now()
	code, err := proxyProbeFunc(probeCtx, p.URL)
	latency := time.Since(t0).Milliseconds()
	if latency < 0 {
		latency = 0
	}
	ok := err == nil && code >= 200 && code < 300
	errStr := ""
	if err != nil {
		errStr = err.Error()
	} else if !ok {
		errStr = fmt.Sprintf("unexpected HTTP status %d", code)
	}

	proxyHealthMu.Lock()
	proxyHealthSnap[id] = ProxyCheckSnapshot{
		CheckedAt:  time.Now().Unix(),
		OK:         ok,
		LatencyMs:  latency,
		StatusCode: code,
		Error:      errStr,
	}
	proxyHealthMu.Unlock()

	curFail := p.FailCount
	if cur, okNow := proxyByID(id); okNow {
		curFail = cur.FailCount
	}
	res := ProxyCheckResult{
		ProxyID:    p.ID,
		ProxyName:  p.Name,
		OK:         ok,
		LatencyMs:  latency,
		StatusCode: code,
		Error:      errStr,
		FailCount:  curFail,
	}
	if ok && curFail > 0 {
		if resetOnOK {
			if rerr := proxyResetFailures(id); rerr == nil {
				res.FailCount = 0
				res.ResetApplied = true
			}
		} else {
			res.Suggestion = "proxy is reachable; pass reset_on_ok=true or POST /admin/api/proxies/{id}/reset to clear historical fail_count"
		}
	}
	return res, http.StatusOK
}

// ProxyRebalanceItem 描述单个启用账号在 rebalance 后的出口绑定结果。
type ProxyRebalanceItem struct {
	AccountID  int64  `json:"account_id"`
	Label      string `json:"label"`
	OldProxyID int64  `json:"old_proxy_id"`
	NewProxyID int64  `json:"new_proxy_id"`
	ProxyName  string `json:"proxy_name"`
	Changed    bool   `json:"changed"`
}

// ProxyRebalanceResult 是 POST /admin/api/proxies/rebalance 的响应结构。
type ProxyRebalanceResult struct {
	OK              bool                 `json:"ok"`
	Force           bool                 `json:"force"`
	Assigned        int                  `json:"assigned"`
	Unchanged       int                  `json:"unchanged"`
	EnabledAccounts int                  `json:"enabled_accounts"`
	EnabledProxies  int                  `json:"enabled_proxies"`
	ProxyCounts     map[int64]int        `json:"proxy_counts"`
	Assignments     []ProxyRebalanceItem `json:"assignments"`
}

func effectiveProxyWeight(w int) int {
	if w <= 0 {
		return 1
	}
	return w
}

// rebalanceAccountProxies 为启用中的账号按「每个已启用代理当前绑定启用账号数最少 → 权重更高 → 失败计数更少 → ID 更小」
// 均匀分配专属 proxy_id，实现一键“一账号一独立出口”。
//   - force=false：保留已绑定有效启用代理的启用账号，仅分配未绑定（proxy_id=0）或原代理已停用/已删除的启用账号；
//   - force=true：对全部启用账号重新洗牌均匀分配；
//   - 绝不修改 disabled 停用账号的状态或绑定。
func rebalanceAccountProxies(force bool) ProxyRebalanceResult {
	allProxies := listProxies()
	enabledProxies := make([]Proxy, 0, len(allProxies))
	enabledByID := make(map[int64]Proxy, len(allProxies))
	for _, p := range allProxies {
		if p.Enabled {
			enabledProxies = append(enabledProxies, p)
			enabledByID[p.ID] = p
		}
	}

	pickMu.Lock()
	defer pickMu.Unlock()

	accts := accountList()
	var enabledAccts []CookieAccount
	for _, a := range accts {
		if a.Status == "enabled" {
			enabledAccts = append(enabledAccts, a)
		}
	}

	counts := make(map[int64]int, len(enabledProxies))
	for _, p := range enabledProxies {
		counts[p.ID] = 0
	}

	out := ProxyRebalanceResult{
		OK:              true,
		Force:           force,
		EnabledAccounts: len(enabledAccts),
		EnabledProxies:  len(enabledProxies),
		ProxyCounts:     counts,
		Assignments:     make([]ProxyRebalanceItem, 0, len(enabledAccts)),
	}
	if len(enabledProxies) == 0 || len(enabledAccts) == 0 {
		out.Unchanged = len(enabledAccts)
		return out
	}

	var targets []CookieAccount
	if force {
		targets = enabledAccts
	} else {
		for _, a := range enabledAccts {
			if p, ok := enabledByID[a.ProxyID]; ok {
				counts[p.ID]++
				out.Unchanged++
				out.Assignments = append(out.Assignments, ProxyRebalanceItem{
					AccountID:  a.ID,
					Label:      a.Label,
					OldProxyID: a.ProxyID,
					NewProxyID: a.ProxyID,
					ProxyName:  p.Name,
					Changed:    false,
				})
			} else {
				targets = append(targets, a)
			}
		}
	}

	pickBestProxy := func() Proxy {
		best := enabledProxies[0]
		for _, cand := range enabledProxies[1:] {
			bc, cc := counts[best.ID], counts[cand.ID]
			bw, cw := effectiveProxyWeight(best.Weight), effectiveProxyWeight(cand.Weight)
			// 按 boundCount / max(weight, 1) 最小优先（交叉相乘零浮点误差，count=0 的空闲出口仍天然优先 1:1 铺开）
			lhs, rhs := int64(cc)*int64(bw), int64(bc)*int64(cw)
			if lhs != rhs {
				if lhs < rhs {
					best = cand
				}
				continue
			}
			if cw != bw {
				if cw > bw {
					best = cand
				}
				continue
			}
			if cand.FailCount != best.FailCount {
				if cand.FailCount < best.FailCount {
					best = cand
				}
				continue
			}
			if cand.ID < best.ID {
				best = cand
			}
		}
		return best
	}

	for _, a := range targets {
		chosen := pickBestProxy()
		counts[chosen.ID]++
		changed := a.ProxyID != chosen.ID
		if changed {
			bindAccountProxy(a.ID, chosen.ID)
			out.Assigned++
		} else {
			out.Unchanged++
		}
		out.Assignments = append(out.Assignments, ProxyRebalanceItem{
			AccountID:  a.ID,
			Label:      a.Label,
			OldProxyID: a.ProxyID,
			NewProxyID: chosen.ID,
			ProxyName:  chosen.Name,
			Changed:    changed,
		})
	}
	sort.Slice(out.Assignments, func(i, j int) bool {
		return out.Assignments[i].AccountID < out.Assignments[j].AccountID
	})
	return out
}
