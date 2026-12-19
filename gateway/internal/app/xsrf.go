package app

import (
	"crypto/sha1"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	fhttp "github.com/bogdanfinn/fhttp"
)

// Gemini 在带登录 cookie 时要求 batchexecute 请求多带一个表单字段 at（XSRF token），
// 不带就直接 400，响应体形如 [["er",...,400,...,[{"48448350":["xsrf", ...]}]]]。
// 匿名请求不需要它，所以这个坑一直没暴露——一挂上有效 cookie，所有请求立刻全挂。
//
// token 来自 /app 页面 HTML 里的 "SNlM0e":"<token>:<毫秒时间戳>"，跟 cookie 会话
// 绑定，所以按 cookie 分别缓存。实测同一 token 可以复用，过期后服务端还是回 xsrf
// 错误，调用方拿到这个错要 invalidate 再取一次。
var (
	xsrfMu      sync.Mutex
	xsrfCache   = map[string]xsrfEntry{}
	xsrfFlights = map[string]*xsrfFlight{}
	xsrfGen     uint64
)

type xsrfFlight struct {
	done chan struct{}
	e    xsrfEntry
	err  error
}

var errMissingXSRFToken = errors.New("no SNlM0e in page (cookie expired or not signed in)")

type xsrfEntry struct {
	token      string
	pushID     string // 上传文件用的 Push-ID 头
	pctx       string // 上传文件用的 X-Client-Pctx 头
	fetched    time.Time
	refreshing bool // 后台刷新正在飞，避免并发请求重复抓页面
	// rejected：上游对这个 token 回过 400 xsrf，且当时重抓 /app 跳到了登录页。
	// 这一次请求还可以再用它试一次；再失败就不再把它当成还能用的 token。
	rejected bool
}

// 页面上的 token 没写明有效期，取个保守值定期重取。
const xsrfTTL = 20 * time.Minute

// xsrfRefreshAfter 之后命中缓存时照常返回，但在后台重抓一次页面。
//
// /app 页面约 770KB，抓一次 1-3 秒，不能放在请求的关键路径上；但同步重抓顺带
// 起到「cookie 还活着吗」的探测作用（失效的号抓不到 SNlM0e）。后台刷新把这个探测
// 挪出关键路径。硬失效（没有 SNlM0e、401/403、缺 OSID）才丢掉缓存，否则失效的号
// 会一直拿着旧 token 被当成已登录。网络错误，以及还没被拒绝的 token 遇上登录页
// 跳转，都留着旧 token，过了 xsrfTTL 也继续交给对话用——那种跳转时轮转和对话往往
// 还成功。没有可交回的 token 时，登录页跳转要返回给调用方计入自动停用，否则只剩
// 302 的死号会一直被挑中。请求本身在缓存还有效时仍立刻返回旧 token。
// 上游 v4.36.0 把提前刷新放在 TTL 还剩 5 分钟（满 15 分钟）时；这里仍是满 5 分钟
// 就探一次，登录页跳转才能趁 token 还没被拒交回去。
const xsrfRefreshAfter = 5 * time.Minute

// fetchAppTokensFn / fetchPageTokensFn 便于测试替换。后台刷新和缓存未命中都走前者。
var (
	fetchAppTokensFn  = fetchAppTokens
	fetchPageTokensFn = fetchPageTokens
)

var snlm0eRe = regexp.MustCompile(`"SNlM0e":"([^"]{10,200})"`)

// 上传要的两个页面参数，跟 XSRF token 同页取，省一次页面请求。
var pushIDRe = regexp.MustCompile(`"qKIAYe":"([^"]{4,400})"`)

var pctxRe = regexp.MustCompile(`"Ylro7b":"([^"]{4,400})"`)

// cookieKey 用 cookie 的短摘要当缓存键，避免把整串凭证塞进 map key。
//
// 摘要只取账号身份（SAPISID + __Secure-1PSID，见 cookieIdentity），不取整串：
// 上游几乎每个响应都刷新 *SIDCC，streamGenerate 合并 Set-Cookie 后写回账号，
// 按整串取键的话下一个请求必然 miss，每次都要多抓一次 /app 页面（实测登录态每个
// 请求多出约 0.9 秒，且不计入 ttfb_ms / total_ms）。token 跟会话绑定、不跟 SIDCC
// 绑定；真过期了上游回 xsrf 错误，调用方 invalidate 后重取。
func cookieKey(cookie string) string {
	id := cookieIdentity(cookie)
	if id == "|" { // 两项都没有：退回整串，至少不同 cookie 不会撞键
		id = cookie
	}
	sum := sha1.Sum([]byte(id))
	return hex.EncodeToString(sum[:8])
}

// xsrfKey 是缓存键：cookie 摘要 + 账号序号。同一串 cookie 里登着好几个号时，
// 每个号（/u/N）页面给的 SNlM0e 不一样，拿错号的 token 发请求直接 400。
func xsrfKey(cookie string, authuser int) string {
	return cookieKey(cookie) + "/" + strconv.Itoa(authuser)
}

// geminiBase 是某个账号序号对应的 gemini.google.com 前缀。
//
// 浏览器多号登录时 cookie 只有一份，选哪个号看请求路径：/u/N/ 落到第 N 个号，
// 裸路径落到默认号（等同 /u/0/）。实测 StreamGenerate 和 batchexecute 都认路径，
// X-Goog-AuthUser 头被忽略（裸路径 + 头写 1，会话照样落在默认号）。
func geminiBase(authuser int) string {
	if authuser > 0 {
		return "https://gemini.google.com/u/" + strconv.Itoa(authuser)
	}
	return "https://gemini.google.com"
}

// invalidateXSRF 丢掉某个 cookie 的缓存 token，下次取会重新抓页面。
// 同一串 cookie 的各个账号序号一起作废：cookie 一变（轮转）或 token 被拒，
// 哪个号的缓存都不该再信。xsrfGen 让已经在飞的抓取写不回刚作废的缓存。
func invalidateXSRF(cookie string) {
	if cookie == "" {
		return
	}
	xsrfMu.Lock()
	xsrfGen++
	for n := 0; n <= maxAuthUser; n++ {
		k := xsrfKey(cookie, n)
		delete(xsrfCache, k)
		delete(xsrfFlights, "xsrf:"+k)
		delete(xsrfFlights, "upload:"+k)
	}
	xsrfMu.Unlock()
}

// sharedXSRFError 包住「等别的请求那次 /app 抓取」拿到的错误。只有真去抓的那个请求
// 记失败（markXSRFFailure 见到它就跳过）：一次抓取只是一次观察，N 个请求一起等它，
// 失败了不能记 N 次——连续 3 次就自动停用，一次偶发失败会直接把号停掉。
type sharedXSRFError struct{ err error }

func (e *sharedXSRFError) Error() string { return e.err.Error() }
func (e *sharedXSRFError) Unwrap() error { return e.err }

// doXSRFFlight 合并同一 key 在冷缓存上的并发 /app 抓取，避免多请求或并发附件上传重复打页面。
func doXSRFFlight(flightKey string, fn func() (xsrfEntry, error)) (xsrfEntry, error) {
	xsrfMu.Lock()
	if f, ok := xsrfFlights[flightKey]; ok {
		xsrfMu.Unlock()
		<-f.done
		if f.err != nil {
			return f.e, &sharedXSRFError{err: f.err}
		}
		return f.e, nil
	}
	f := &xsrfFlight{done: make(chan struct{})}
	xsrfFlights[flightKey] = f
	xsrfMu.Unlock()

	defer func() {
		xsrfMu.Lock()
		if xsrfFlights[flightKey] == f {
			delete(xsrfFlights, flightKey)
		}
		xsrfMu.Unlock()
		close(f.done)
	}()

	// fn 中途 panic 时 defer 照样 close(done)，等待者会读到这个默认错误，
	// 不会拿到空 token 当成功。
	f.err = errXSRFFlightAborted
	f.e, f.err = fn()
	return f.e, f.err
}

var errXSRFFlightAborted = errors.New("XSRF page fetch aborted")

// getXSRF 取该 cookie（第 authuser 个号）对应的 XSRF token；命中缓存且没过期就直接返回。
// cookie 为空（匿名）时返回空串——匿名请求不需要这个字段。
func getXSRF(cookie string, authuser int, proxyURL string) (string, error) {
	if cookie == "" {
		return "", nil
	}
	key := xsrfKey(cookie, authuser)

	if e, ok := cachedAppTokens(key, cookie, authuser, proxyURL); ok {
		return e.token, nil
	}
	xsrfMu.Lock()
	gen := xsrfGen
	xsrfMu.Unlock()

	e, err := doXSRFFlight("xsrf:"+key, func() (xsrfEntry, error) {
		return fetchAppTokensFn(cookie, authuser, proxyURL)
	})
	if err != nil {
		if kept, ok := retainXSRF(key, err); ok {
			return kept.token, nil
		}
		return "", err
	}
	xsrfMu.Lock()
	if xsrfGen == gen {
		xsrfCache[key] = e
	}
	xsrfMu.Unlock()
	return e.token, nil
}

// recoverXSRF 在上游回 400 xsrf 之后重取 token。先抓页面，成功才换缓存。
// 抓失败只要不是硬失效，就把原来的 token 交回去，这次请求还能再试。
// 登录页跳转会把该条目标成 rejected：这一次仍返回它，下次再跳登录就不再交回。
// 跟 getXSRF 共用同一次在飞的抓取。作废发生在抓取期间时，不把结果写回缓存。
func recoverXSRF(cookie string, authuser int, proxyURL string) (string, error) {
	key := xsrfKey(cookie, authuser)
	xsrfMu.Lock()
	gen := xsrfGen
	xsrfMu.Unlock()
	e, err := doXSRFFlight("xsrf:"+key, func() (xsrfEntry, error) {
		return fetchAppTokensFn(cookie, authuser, proxyURL)
	})
	if err == nil && e.token != "" {
		xsrfMu.Lock()
		if xsrfGen == gen {
			xsrfCache[key] = e
		}
		xsrfMu.Unlock()
		return e.token, nil
	}
	if err == nil {
		err = errMissingXSRFToken
	}
	if hardCookieDeath(err) {
		xsrfMu.Lock()
		if xsrfGen == gen {
			delete(xsrfCache, key)
		}
		xsrfMu.Unlock()
		return "", err
	}
	xsrfMu.Lock()
	defer xsrfMu.Unlock()
	if xsrfGen != gen {
		return "", err
	}
	cur, ok := xsrfCache[key]
	if !ok || cur.token == "" {
		return "", err
	}
	if loginRedirectErr(err) {
		cur.rejected = true
	}
	cur.refreshing = false
	if time.Since(cur.fetched) >= xsrfTTL {
		cur.fetched = time.Now()
	}
	xsrfCache[key] = cur
	return cur.token, nil
}

// acceptXSRF 记下这个 token 刚刚被对话接受，清掉 rejected。
func acceptXSRF(cookie string, authuser int) {
	if cookie == "" {
		return
	}
	key := xsrfKey(cookie, authuser)
	xsrfMu.Lock()
	if cur, ok := xsrfCache[key]; ok && cur.rejected {
		cur.rejected = false
		xsrfCache[key] = cur
	}
	xsrfMu.Unlock()
}

// cachedAppTokens 返回未过期的缓存项；过了 xsrfRefreshAfter 时顺带踢一次后台刷新。
func cachedAppTokens(key, cookie string, authuser int, proxyURL string) (xsrfEntry, bool) {
	xsrfMu.Lock()
	defer xsrfMu.Unlock()
	e, ok := xsrfCache[key]
	if !ok || e.rejected || e.token == "" || time.Since(e.fetched) >= xsrfTTL {
		return xsrfEntry{}, false
	}
	if !e.refreshing && time.Since(e.fetched) >= xsrfRefreshAfter {
		e.refreshing = true
		xsrfCache[key] = e
		go refreshAppTokens(key, cookie, authuser, proxyURL)
	}
	return e, true
}

// refreshAppTokens 后台重抓页面。硬失效才丢掉缓存；其余失败留着旧 token。
func refreshAppTokens(key, cookie string, authuser int, proxyURL string) {
	if err := storeAppTokens(key, cookie, authuser, proxyURL); err != nil {
		if hardCookieDeath(err) {
			logf("[xsrf] 后台刷新失败，已作废缓存: %v", err)
			return
		}
		logf("[xsrf] 后台刷新失败，旧 token 继续用: %v", err)
	}
}

func storeAppTokens(key, cookie string, authuser int, proxyURL string) error {
	e, err := fetchAppTokensFn(cookie, authuser, proxyURL)
	if err != nil {
		retainXSRF(key, err)
		return err
	}
	xsrfMu.Lock()
	xsrfCache[key] = e
	xsrfMu.Unlock()
	return nil
}

// retainXSRF 在重抓 /app 失败时决定缓存怎么留。
//
// 硬失效删掉。网络错误，或还没被拒绝的 token 遇上登录页跳转，留着并交回；
// 已经过了 xsrfTTL 就把 fetched 拨到现在，免得之后每个请求都同步再抓一次。
// 被拒绝过的 token 再遇到登录页跳转时不交回：调用方没有可用 token，会计入停用。
func retainXSRF(key string, err error) (xsrfEntry, bool) {
	xsrfMu.Lock()
	defer xsrfMu.Unlock()
	if hardCookieDeath(err) {
		delete(xsrfCache, key)
		return xsrfEntry{}, false
	}
	cur, ok := xsrfCache[key]
	if !ok || cur.token == "" {
		return xsrfEntry{}, false
	}
	cur.refreshing = false
	if loginRedirectErr(err) && cur.rejected {
		xsrfCache[key] = cur
		return xsrfEntry{}, false
	}
	if time.Since(cur.fetched) >= xsrfTTL {
		cur.fetched = time.Now()
	}
	xsrfCache[key] = cur
	return cur, true
}

// xsrfTokenUsable 报告缓存里还有没有对话能接着用的 token。过期与否不看：
// /app 一直跳登录时，过了 TTL 的旧 token 仍然可以交回。
func xsrfTokenUsable(cookie string, authuser int) bool {
	xsrfMu.Lock()
	defer xsrfMu.Unlock()
	e, ok := xsrfCache[xsrfKey(cookie, authuser)]
	return ok && e.token != "" && !e.rejected
}

// getUploadTokens 取上传要用的 Push-ID / X-Client-Pctx，不要求页面里有 SNlM0e。
// 缓存里有完整条目（带 Push-ID）时直接用，省一次抓页面。没有 SNlM0e 的条目不进缓存，
// 否则 getXSRF 会把空 token 当成成功。同一 key 的并发抓取合并成一次。
func getUploadTokens(cookie string, authuser int, proxyURL string) (pushID, pctx string, err error) {
	key := xsrfKey(cookie, authuser)

	xsrfMu.Lock()
	if e, ok := xsrfCache[key]; ok && e.pushID != "" && time.Since(e.fetched) < xsrfTTL {
		xsrfMu.Unlock()
		return e.pushID, e.pctx, nil
	}
	gen := xsrfGen
	xsrfMu.Unlock()

	e, err := doXSRFFlight("upload:"+key, func() (xsrfEntry, error) {
		return fetchPageTokensFn(cookie, authuser, proxyURL)
	})
	if err != nil {
		if kept, ok := retainXSRF(key, err); ok && kept.pushID != "" {
			return kept.pushID, kept.pctx, nil
		}
		return "", "", err
	}
	if e.pushID == "" {
		return "", "", fmt.Errorf("no Push-ID in page (cannot upload files)")
	}
	if e.token != "" {
		xsrfMu.Lock()
		if xsrfGen == gen {
			xsrfCache[key] = e
		}
		xsrfMu.Unlock()
	}
	return e.pushID, e.pctx, nil
}

// appPageHeaders 是 GET /app 这种「打开网页」请求的 header：浏览器地址栏打开页面是
// document / navigate，不是页面里发的 XHR（empty / cors）。抓 token 和匿名拿会话都用它，
// 盖在 writeBrowserHeaders 的 XHR 默认值上面。
func appPageHeaders() map[string]string {
	return map[string]string{
		"Accept":                    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
		"Accept-Language":           "en-US,en;q=0.9",
		"Upgrade-Insecure-Requests": "1",
		"Sec-Fetch-Dest":            "document",
		"Sec-Fetch-Mode":            "navigate",
		"Sec-Fetch-Site":            "none",
	}
}

// fetchAppPage 抓 gemini.google.com/app 的 HTML。
// 走跟主请求相同的出口：配了代理走 stdlib，没配走 tls-client，
// 免得页面里取到的 token 和后续请求来自两个不同 IP。
// cookie 传空串就是匿名抓（页面照样返回，只是没有登录态字段）。
// authuser>0 抓 /u/N/app，页面里的 token 才是第 N 个号的。
func fetchAppPage(cookie string, authuser int, proxyURL string) ([]byte, error) {
	pageURL := geminiBase(authuser) + "/app"
	headers := appPageHeaders()
	if cookie != "" {
		headers["Cookie"] = cookie
	}

	var body []byte
	if proxyURL != "" {
		req, err := http.NewRequest("GET", pageURL, nil)
		if err != nil {
			return nil, err
		}
		applyChromeHeaders(req)
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		resp, err := getStdlibClient(proxyURL).Do(req)
		if err != nil {
			return nil, err
		}
		defer resp.Body.Close()
		if resp.StatusCode != 200 {
			return nil, appPageError(resp.StatusCode, resp.Header.Get("Location"), cookie)
		}
		body, err = io.ReadAll(resp.Body)
		if err != nil {
			return nil, err
		}
	} else {
		req, err := fhttp.NewRequest("GET", pageURL, nil)
		if err != nil {
			return nil, err
		}
		applyBrowserFHeaders(req)
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		resp, err := getTLSClient().Do(req)
		if err != nil {
			return nil, err
		}
		defer resp.Body.Close()
		if resp.StatusCode != 200 {
			return nil, appPageError(resp.StatusCode, resp.Header.Get("Location"), cookie)
		}
		body, err = io.ReadAll(resp.Body)
		if err != nil {
			return nil, err
		}
	}
	return body, nil
}

// fetchAppTokens 抓 /app 取三个 token；带 cookie 却没有 SNlM0e = cookie 已失效被当成匿名，报错。
func fetchAppTokens(cookie string, authuser int, proxyURL string) (xsrfEntry, error) {
	e, err := fetchPageTokens(cookie, authuser, proxyURL)
	if err != nil {
		return xsrfEntry{}, err
	}
	if e.token == "" && cookie != "" {
		return xsrfEntry{}, errMissingXSRFToken
	}
	return e, nil
}

// fetchPageTokens 抓 /app 取 token，缺 SNlM0e 不报错（只取上传参数时用）。
func fetchPageTokens(cookie string, authuser int, proxyURL string) (xsrfEntry, error) {
	body, err := fetchAppPage(cookie, authuser, proxyURL)
	if err != nil {
		return xsrfEntry{}, err
	}
	e := xsrfEntry{fetched: time.Now()}
	if m := snlm0eRe.FindSubmatch(body); m != nil {
		e.token = string(m[1])
	}
	if p := pushIDRe.FindSubmatch(body); p != nil {
		e.pushID = string(p[1])
	}
	if p := pctxRe.FindSubmatch(body); p != nil {
		e.pctx = string(p[1])
	}
	return e, nil
}

// isXSRFError 判断上游 400 是不是 XSRF token 的问题。
// 响应体形如：[["er",null,...,400,...,[{"48448350":["xsrf","<新token>",...]}]]]
func isXSRFError(raw string) bool {
	return strings.Contains(raw, `"xsrf"`)
}

// appPageStatusError 是抓 /app 拿到非 200 时的错误，带上重定向目标。
//
// 两个 client 都不跟随重定向，所以 302 本身说明不了原因：跳 accounts.google.com
// 是登录态没了，跳 www.google.com/sorry/ 是出口被 Google 拦，跟 cookie 无关。
// 只留 host+path：/sorry 的 query 里有长串 continue/q 参数，进日志和面板没用。
// 文本仍以 "fetch /app: HTTP <code>" 开头，按子串判 "HTTP 302" 的地方不受影响。
type appPageStatusError struct {
	Status   int
	Location string // host+path，没有 Location 头时为空
	// MissingOSID：跳的是登录页，且 cookie 里没有 OSID。2026-11-21 实测去掉 OSID
	// 就 302 到 ServiceLogin?osid=1，带上就 200，所以这种组合直接点名缺 OSID。
	MissingOSID bool
}

// appPageError 在 newAppPageStatusError 之上补 MissingOSID 判断（要看 cookie）。
func appPageError(status int, location, cookie string) *appPageStatusError {
	e := newAppPageStatusError(status, location)
	e.MissingOSID = cookie != "" && strings.HasPrefix(e.Location, "accounts.google.com") &&
		!hasCookieName(cookie, "OSID")
	return e
}

func newAppPageStatusError(status int, location string) *appPageStatusError {
	e := &appPageStatusError{Status: status}
	if location != "" {
		if u, err := url.Parse(location); err == nil {
			e.Location = u.Host + u.Path
		} else {
			e.Location = location
		}
	}
	return e
}

func (e *appPageStatusError) Error() string {
	if e.MissingOSID {
		return fmt.Sprintf("fetch /app: HTTP %d -> %s (cookie 缺 OSID)", e.Status, e.Location)
	}
	if e.Location != "" {
		return fmt.Sprintf("fetch /app: HTTP %d -> %s", e.Status, e.Location)
	}
	return fmt.Sprintf("fetch /app: HTTP %d", e.Status)
}
