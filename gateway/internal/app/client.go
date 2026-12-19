package app

import (
	"bufio"
	"context"
	"crypto/sha1"
	"crypto/tls"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	fhttp "github.com/bogdanfinn/fhttp"
	tls_client "github.com/bogdanfinn/tls-client"
	"github.com/bogdanfinn/tls-client/profiles"
	"golang.org/x/net/proxy"
)

var (
	clientCache         = map[string]tls_client.HttpClient{}
	proxyTLSClientCache = map[string]tls_client.HttpClient{}
	clientCacheMu       sync.RWMutex

	// tlsClientExtraOpts 仅供单测注入（如对本机 httptest.NewTLSServer 自签证书传 WithInsecureSkipVerify），
	// 生产环境恒为空，严格校验服务端 X.509 证书。
	tlsClientExtraOpts []tls_client.HttpClientOption
)

// resolveProfile maps a config string to a tls-client ClientProfile.
// Defaults to Chrome_146 (matches Python v2's curl_cffi chrome146).
func resolveProfile(name string) profiles.ClientProfile {
	switch strings.ToLower(name) {
	case "chrome_120":
		return profiles.Chrome_120
	case "chrome_124":
		return profiles.Chrome_124
	case "chrome_131":
		return profiles.Chrome_131
	case "chrome_133":
		return profiles.Chrome_133
	case "chrome_144":
		return profiles.Chrome_144
	case "chrome_146", "chrome146":
		return profiles.Chrome_146
	case "firefox_120":
		return profiles.Firefox_120
	case "firefox_123":
		return profiles.Firefox_123
	case "firefox", "firefox_147", "firefox147", "firefox_157", "zen":
		return profiles.Firefox_147
	case "safari_16_0":
		return profiles.Safari_16_0
	case "safari_ios_17_0":
		return profiles.Safari_IOS_17_0
	default:
		return profiles.Chrome_146
	}
}

func proxyClientCacheKey(imp, proxyURL string, timeout int) string {
	return fmt.Sprintf("%s|%s|%d", imp, strings.TrimSpace(proxyURL), timeout)
}

// getTLSClient returns a tls-client for direct connections; its fingerprint follows
// effectiveImpersonate() (default Chrome 146, Firefox_147 when the firefox toggle is on).
func getTLSClient() tls_client.HttpClient {
	return tlsClientWithin(rtCfg().RequestTimeout)
}

// getTLSStreamClient 同 getTLSClient，但不限整次请求的时长，给 StreamGenerate 用：
// 还在出字的回复可以比 request_timeout_sec 长，上游沉默太久由 stallWatch 掐掉。
func getTLSStreamClient() tls_client.HttpClient {
	return tlsClientWithin(0)
}

// tlsClientWithin 是整次请求限时 timeout 秒（0 = 不限）的直连 tls-client。
func tlsClientWithin(timeout int) tls_client.HttpClient {
	imp := effectiveImpersonate()
	key := fmt.Sprintf("%s|%d", imp, timeout)
	clientCacheMu.RLock()
	if c, ok := clientCache[key]; ok {
		clientCacheMu.RUnlock()
		return c
	}
	extra := append([]tls_client.HttpClientOption(nil), tlsClientExtraOpts...)
	clientCacheMu.RUnlock()

	clientCacheMu.Lock()
	defer clientCacheMu.Unlock()
	if c, ok := clientCache[key]; ok {
		return c
	}
	client, err := newTLSClient(imp, timeout, extra...)
	if err != nil {
		fmt.Fprintf(os.Stderr, "[client] tls-client init failed: %v\n", err)
		os.Exit(1)
	}
	clientCache[key] = client
	return client
}

// newTLSClient 新建一个指纹 imp、整次请求限时 timeout 秒（0 = 不限）的直连 tls-client。
func newTLSClient(imp string, timeout int, extra ...tls_client.HttpClientOption) (tls_client.HttpClient, error) {
	idleTimeout := 20 * time.Second
	opts := append([]tls_client.HttpClientOption{
		tls_client.WithTimeoutSeconds(timeout),
		tls_client.WithClientProfile(resolveProfile(imp)),
		tls_client.WithNotFollowRedirects(),
		tls_client.WithTransportOptions(&tls_client.TransportOptions{
			IdleConnTimeout:     &idleTimeout,
			MaxIdleConns:        100,
			MaxIdleConnsPerHost: 20,
		}),
		tls_client.WithProxyDialerFactory(newTLSDialer),
	}, extra...)
	return tls_client.NewHttpClient(tls_client.NewNoopLogger(), opts...)
}

// proxiedTLSClientWithin 按 (impersonate, proxyURL, timeout) 缓存并返回走代理隧道的 tls-client，
// 使代理链路与直连一样具备完整浏览器 uTLS ClientHello + ALPN HTTP/2 帧指纹。
func proxiedTLSClientWithin(imp, proxyURL string, timeout int) (tls_client.HttpClient, error) {
	key := proxyClientCacheKey(imp, proxyURL, timeout)
	clientCacheMu.RLock()
	if c, ok := proxyTLSClientCache[key]; ok {
		clientCacheMu.RUnlock()
		return c, nil
	}
	extra := append([]tls_client.HttpClientOption(nil), tlsClientExtraOpts...)
	clientCacheMu.RUnlock()

	clientCacheMu.Lock()
	defer clientCacheMu.Unlock()
	if c, ok := proxyTLSClientCache[key]; ok {
		return c, nil
	}
	c, err := newProxiedTLSClient(imp, proxyURL, timeout, extra...)
	if err != nil {
		return nil, err
	}
	proxyTLSClientCache[key] = c
	return c, nil
}

// newProxiedTLSClient 创建经由 HTTP/HTTPS/SOCKS5 代理隧道的 tls-client。
//
// 说明：tls-client v1.14.0 内置的 WithProxyUrl -> newConnectDialer 在 timeout=0（流式请求）时
// 会执行 rawConn.SetDeadline(time.Now().Add(0)) 导致 CONNECT 立即超时，且内置 SOCKS5 拨号忽略 ctx、
// 无 TLS 握手首字节超时。因此这里通过 WithProxyDialerFactory 注入带 dialTimeout + handshakeTimeout +
// Context 取消支持的 proxyTunnelDialer 建立代理隧道，再由 tls-client roundTripper 在隧道之上完成原生的
// uTLS ClientHello（如 Chrome_146 / Firefox_147）+ ALPN h2 协商 + fhttp/http2 浏览器帧指纹。
func newProxiedTLSClient(imp, proxyURL string, timeout int, extra ...tls_client.HttpClientOption) (tls_client.HttpClient, error) {
	idleTimeout := 20 * time.Second
	opts := append([]tls_client.HttpClientOption{
		tls_client.WithTimeoutSeconds(timeout),
		tls_client.WithClientProfile(resolveProfile(imp)),
		tls_client.WithNotFollowRedirects(),
		tls_client.WithDisableHttp3(),
		tls_client.WithTransportOptions(&tls_client.TransportOptions{
			IdleConnTimeout:     &idleTimeout,
			MaxIdleConns:        100,
			MaxIdleConnsPerHost: 20,
		}),
		tls_client.WithProxyDialerFactory(newProxyTLSDialerFactory(proxyURL)),
	}, extra...)
	return tls_client.NewHttpClient(tls_client.NewNoopLogger(), opts...)
}

// ─── tls-client 拨号（直连 & HTTP/HTTPS/SOCKS5 代理隧道） ────────────────────────

var (
	dialTimeout      = 30 * time.Second
	handshakeTimeout = 10 * time.Second
)

func newTLSDialer(string, time.Duration, *net.TCPAddr, fhttp.Header, tls_client.Logger) (proxy.ContextDialer, error) {
	return tlsDialer{}, nil
}

type tlsDialer struct{}

func (tlsDialer) DialContext(ctx context.Context, network, addr string) (net.Conn, error) {
	d := net.Dialer{Timeout: dialTimeout}
	conn, err := d.DialContext(ctx, network, addr)
	if err != nil {
		return nil, err
	}
	_ = conn.SetReadDeadline(time.Now().Add(handshakeTimeout))
	return &answeredConn{Conn: conn}, nil
}

func newProxyTLSDialerFactory(proxyURL string) tls_client.ProxyDialerFactory {
	trimmed := strings.TrimSpace(proxyURL)
	return func(_ string, _ time.Duration, _ *net.TCPAddr, connectHeaders fhttp.Header, _ tls_client.Logger) (proxy.ContextDialer, error) {
		u, err := url.Parse(trimmed)
		if err != nil || u.Host == "" {
			return nil, fmt.Errorf("invalid proxy url %q", trimmed)
		}
		return &proxyTunnelDialer{
			proxyURL:       u,
			connectHeaders: connectHeaders.Clone(),
		}, nil
	}
}

type proxyTunnelDialer struct {
	proxyURL       *url.URL
	connectHeaders fhttp.Header
}

func (d *proxyTunnelDialer) Dial(network, addr string) (net.Conn, error) {
	return d.DialContext(context.Background(), network, addr)
}

func (d *proxyTunnelDialer) DialContext(ctx context.Context, network, addr string) (net.Conn, error) {
	if ctx == nil {
		ctx = context.Background()
	}
	dialCtx := ctx
	var cancel context.CancelFunc
	if dialTimeout > 0 {
		dialCtx, cancel = context.WithTimeout(ctx, dialTimeout)
		defer cancel()
	}

	scheme := strings.ToLower(d.proxyURL.Scheme)
	switch scheme {
	case "socks5", "socks5h":
		return d.dialSOCKS5(dialCtx, network, addr)
	case "http", "https":
		return d.dialHTTPConnect(dialCtx, addr, scheme == "https")
	default:
		return nil, fmt.Errorf("unsupported proxy scheme %q", d.proxyURL.Scheme)
	}
}

func (d *proxyTunnelDialer) dialSOCKS5(ctx context.Context, network, addr string) (net.Conn, error) {
	host := d.proxyURL.Host
	if d.proxyURL.Port() == "" {
		host = net.JoinHostPort(d.proxyURL.Hostname(), "1080")
	}
	var auth *proxy.Auth
	if d.proxyURL.User != nil && d.proxyURL.User.Username() != "" {
		pw, _ := d.proxyURL.User.Password()
		auth = &proxy.Auth{
			User:     d.proxyURL.User.Username(),
			Password: pw,
		}
	}
	base := &net.Dialer{Timeout: dialTimeout}
	sd, err := proxy.SOCKS5("tcp", host, auth, base)
	if err != nil {
		return nil, fmt.Errorf("socks5 dialer init failed: %w", err)
	}
	var conn net.Conn
	if cd, ok := sd.(proxy.ContextDialer); ok {
		conn, err = cd.DialContext(ctx, network, addr)
	} else {
		conn, err = sd.Dial(network, addr)
	}
	if err != nil {
		return nil, err
	}
	_ = conn.SetReadDeadline(time.Now().Add(handshakeTimeout))
	return &answeredConn{Conn: conn}, nil
}

func (d *proxyTunnelDialer) dialHTTPConnect(ctx context.Context, addr string, tlsProxy bool) (net.Conn, error) {
	host := d.proxyURL.Host
	if d.proxyURL.Port() == "" {
		defPort := "80"
		if tlsProxy {
			defPort = "443"
		}
		host = net.JoinHostPort(d.proxyURL.Hostname(), defPort)
	}
	nd := net.Dialer{Timeout: dialTimeout}
	rawConn, err := nd.DialContext(ctx, "tcp", host)
	if err != nil {
		return nil, err
	}
	if tlsProxy {
		tlsConn := tls.Client(rawConn, &tls.Config{
			ServerName: d.proxyURL.Hostname(),
			NextProtos: []string{"http/1.1"},
		})
		if err := tlsConn.HandshakeContext(ctx); err != nil {
			_ = rawConn.Close()
			return nil, err
		}
		rawConn = tlsConn
	}

	if dialTimeout > 0 {
		_ = rawConn.SetDeadline(time.Now().Add(dialTimeout))
	}
	req := &http.Request{
		Method: http.MethodConnect,
		URL:    &url.URL{Opaque: addr},
		Host:   addr,
		Header: make(http.Header),
	}
	for k, vv := range d.connectHeaders {
		for _, v := range vv {
			req.Header.Add(k, v)
		}
	}
	if req.Header.Get("User-Agent") == "" {
		req.Header.Set("User-Agent", currentBrowserUA())
	}
	if d.proxyURL.User != nil && d.proxyURL.User.Username() != "" {
		pw, _ := d.proxyURL.User.Password()
		basic := base64.StdEncoding.EncodeToString([]byte(d.proxyURL.User.Username() + ":" + pw))
		req.Header.Set("Proxy-Authorization", "Basic "+basic)
	}

	if err := req.Write(rawConn); err != nil {
		_ = rawConn.Close()
		return nil, err
	}
	br := bufio.NewReader(rawConn)
	resp, err := http.ReadResponse(br, req)
	if err != nil {
		_ = rawConn.Close()
		return nil, err
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		_ = rawConn.Close()
		return nil, fmt.Errorf("proxy CONNECT %s returned HTTP %d (%s)", addr, resp.StatusCode, resp.Status)
	}

	_ = rawConn.SetDeadline(time.Time{})
	_ = rawConn.SetReadDeadline(time.Now().Add(handshakeTimeout))
	var tunnel net.Conn = rawConn
	if br.Buffered() > 0 {
		tunnel = &bufferedConn{Conn: rawConn, r: br}
	}
	return &answeredConn{Conn: tunnel}, nil
}

type bufferedConn struct {
	net.Conn
	r *bufio.Reader
}

func (c *bufferedConn) Read(p []byte) (int, error) {
	return c.r.Read(p)
}

// answeredConn 在对方头一回回话时撤掉拨号时设的读超时，之后这条连接怎么用都不再限时。
type answeredConn struct {
	net.Conn
	once sync.Once
}

func (c *answeredConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	if n > 0 {
		c.once.Do(func() { _ = c.Conn.SetReadDeadline(time.Time{}) })
	}
	return n, err
}

// ─── Proxied HTTP client bridged onto tls-client (uTLS + HTTP/2) ─────────────

var (
	// stdlibClientCache 按 (impersonate, proxyURL, timeout) 缓存 *http.Client；
	// 同时兼容老单测按 "proxyURL|timeout" 预置自定义 mock *http.Client 的路径。
	stdlibClientCache sync.Map
)

type proxiedTLSRoundTripper struct {
	imp      string
	proxyURL string
	timeout  int

	plainOnce sync.Once
	plainTr   *http.Transport
}

func (rt *proxiedTLSRoundTripper) plainHTTPTransport() *http.Transport {
	rt.plainOnce.Do(func() {
		tr := &http.Transport{
			TLSHandshakeTimeout:   handshakeTimeout,
			MaxIdleConns:          32,
			MaxIdleConnsPerHost:   8,
			IdleConnTimeout:       20 * time.Second,
			ExpectContinueTimeout: 1 * time.Second,
			ForceAttemptHTTP2:     false,
		}
		if u, err := url.Parse(rt.proxyURL); err == nil {
			tr.Proxy = http.ProxyURL(u)
		}
		rt.plainTr = tr
	})
	return rt.plainTr
}

func (rt *proxiedTLSRoundTripper) CloseIdleConnections() {
	key := proxyClientCacheKey(rt.imp, rt.proxyURL, rt.timeout)
	clientCacheMu.RLock()
	tc, ok := proxyTLSClientCache[key]
	clientCacheMu.RUnlock()
	if ok && tc != nil {
		tc.CloseIdleConnections()
	}
	if rt.plainTr != nil {
		rt.plainTr.CloseIdleConnections()
	}
}

func (rt *proxiedTLSRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	if req == nil || req.URL == nil {
		return nil, errors.New("nil request or URL")
	}
	if err := req.Context().Err(); err != nil {
		if req.Body != nil {
			_ = req.Body.Close()
		}
		return nil, err
	}

	// 本地单测里发往明文 http:// 目标（无 TLS 握手场景，如 mock HTTP 正向代理）走明文代理传输层；
	// 所有真实 https:// 上游流量（Google / Gemini / Accounts / Upload）一律走 tls-client uTLS + ALPN H2。
	if strings.EqualFold(req.URL.Scheme, "http") {
		return rt.plainHTTPTransport().RoundTrip(req)
	}

	tc, err := proxiedTLSClientWithin(rt.imp, rt.proxyURL, rt.timeout)
	if err != nil {
		if req.Body != nil {
			_ = req.Body.Close()
		}
		return nil, err
	}

	var body io.Reader
	if req.Body != nil && req.Body != http.NoBody {
		body = req.Body
	}
	freq, err := fhttp.NewRequestWithContext(req.Context(), req.Method, req.URL.String(), body)
	if err != nil {
		if req.Body != nil {
			_ = req.Body.Close()
		}
		return nil, err
	}
	for k, vv := range req.Header {
		cp := make([]string, len(vv))
		copy(cp, vv)
		freq.Header[k] = cp
	}
	freq.ContentLength = req.ContentLength
	if req.Host != "" {
		freq.Host = req.Host
	}

	fresp, err := tc.Do(freq)
	if req.Body != nil {
		_ = req.Body.Close()
	}
	if err != nil {
		if ctxErr := req.Context().Err(); ctxErr != nil {
			return nil, ctxErr
		}
		// tc.Do 已由 fhttp.Client 包过一层 *url.Error；RoundTrip 必须解包返回底层错误，
		// 由外层 stdlib http.Client.Do 统一包装单层 *url.Error，防止双层嵌套导致 URL query 脱敏遗漏。
		var ue *url.Error
		if errors.As(err, &ue) && ue.Err != nil {
			return nil, ue.Err
		}
		return nil, err
	}

	hdr := make(http.Header, len(fresp.Header))
	for k, vv := range fresp.Header {
		if strings.HasPrefix(k, ":") {
			continue
		}
		cp := make([]string, len(vv))
		copy(cp, vv)
		hdr[k] = cp
	}

	proto := fresp.Proto
	major, minor := fresp.ProtoMajor, fresp.ProtoMinor
	if proto == "" {
		proto, major, minor = "HTTP/2.0", 2, 0
	}

	return &http.Response{
		Status:           fresp.Status,
		StatusCode:       fresp.StatusCode,
		Proto:            proto,
		ProtoMajor:       major,
		ProtoMinor:       minor,
		Header:           hdr,
		Body:             newContextBoundBody(req.Context(), fresp.Body),
		ContentLength:    fresp.ContentLength,
		TransferEncoding: fresp.TransferEncoding,
		Uncompressed:     fresp.Uncompressed,
		Request:          req,
	}, nil
}

// contextBoundBody 将流式响应体与请求 Context 绑定：
// 一旦客户端断开或超时触发 ctx.Done()，立即通过 context.AfterFunc 关闭底层 H2/TCP 流唤醒阻塞的 Read；
// 正常读完 Close() 时注销回调，确保零 goroutine 与零闭包泄漏。
type contextBoundBody struct {
	ctx       context.Context
	body      io.ReadCloser
	stopAfter func() bool
	closeOnce sync.Once
	closeErr  error
}

func newContextBoundBody(ctx context.Context, body io.ReadCloser) io.ReadCloser {
	if body == nil {
		return http.NoBody
	}
	if ctx == nil || ctx.Done() == nil {
		return body
	}
	cb := &contextBoundBody{
		ctx:  ctx,
		body: body,
	}
	cb.stopAfter = context.AfterFunc(ctx, func() {
		_ = cb.closeBody()
	})
	return cb
}

func (b *contextBoundBody) Read(p []byte) (int, error) {
	n, err := b.body.Read(p)
	if err != nil && b.ctx != nil {
		if ctxErr := b.ctx.Err(); ctxErr != nil {
			return n, ctxErr
		}
	}
	return n, err
}

func (b *contextBoundBody) closeBody() error {
	b.closeOnce.Do(func() {
		b.closeErr = b.body.Close()
	})
	return b.closeErr
}

func (b *contextBoundBody) Close() error {
	if b.stopAfter != nil {
		b.stopAfter()
	}
	return b.closeBody()
}

// getStdlibClient returns an *http.Client routed through proxyURL (backed by tls-client uTLS + H2 for HTTPS).
// proxyURL must not be empty (caller checks).
func getStdlibClient(proxyURL string) *http.Client {
	return stdlibClientWithin(proxyURL, rtCfg().RequestTimeout)
}

// getStdlibStreamClient 同 getStdlibClient，但不限整次请求的时长（见 getTLSStreamClient）。
func getStdlibStreamClient(proxyURL string) *http.Client {
	return stdlibClientWithin(proxyURL, 0)
}

// stdlibClientWithin 是走 proxyURL、整次请求限时 timeout 秒（0 = 不限）的 *http.Client。
// 缓存键按 (impersonate, proxyURL, timeout) 复用，防止指纹切换错位与连接泄漏。
func stdlibClientWithin(proxyURL string, timeout int) *http.Client {
	legacyKey := fmt.Sprintf("%s|%d", proxyURL, timeout)
	if injected, ok := stdlibClientCache.Load(legacyKey); ok {
		if hc, ok := injected.(*http.Client); ok {
			if _, isManaged := hc.Transport.(*proxiedTLSRoundTripper); !isManaged {
				return hc
			}
		}
	}

	imp := effectiveImpersonate()
	key := proxyClientCacheKey(imp, proxyURL, timeout)
	if cached, ok := stdlibClientCache.Load(key); ok {
		return cached.(*http.Client)
	}
	c := &http.Client{
		Timeout: time.Duration(timeout) * time.Second,
		Transport: &proxiedTLSRoundTripper{
			imp:      imp,
			proxyURL: strings.TrimSpace(proxyURL),
			timeout:  timeout,
		},
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	actual, _ := stdlibClientCache.LoadOrStore(key, c)
	return actual.(*http.Client)
}

// loadCookie 返回 (cookie 串, SAPISID)。只有旁路探测在用 —— 正式请求那条路
// 在 streamGenerate 里自己挑号，因为它还要挨个换号和绑定出口。
func loadCookie() (cookie, sapisid string) {
	if a, ok := pickCookieAccount(); ok {
		return a.Cookie, extractSAPISID(a.Cookie)
	}
	return "", ""
}

// acquireCookie 按 least-in-flight 原子挑号并持有该账号的 inFlight 租约，调用方必须 defer 调用 release。
func acquireCookie() (cookie, sapisid string, release func()) {
	if a, rel, ok := acquireCookieAccountExcept(nil); ok {
		return a.Cookie, extractSAPISID(a.Cookie), rel
	}
	return "", "", func() {}
}

func makeSAPISIDHash(sapisid string) string {
	ts := time.Now().Unix()
	h := sha1.Sum([]byte(fmt.Sprintf("%d %s https://gemini.google.com", ts, sapisid)))
	return fmt.Sprintf("SAPISIDHASH %d_%s", ts, hex.EncodeToString(h[:]))
}

// ChromeUA 是 Chrome 146 的真实 UA，也是模板：currentBrowserUA 把 146 换成 chromeMajor()。
const ChromeUA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"

// FirefoxUA 是走 Firefox/Zen 指纹时的 UA 模板。版本号对齐底层 TLS profile（tls-client 的 Firefox_147）。
const FirefoxUA = "Mozilla/5.0 (X11; Linux x86_64; rv:147.0) Gecko/20100101 Firefox/147.0"

func isFirefoxProfile() bool {
	if rtCfg().FirefoxFingerprint {
		return true
	}
	p := strings.ToLower(rtCfg().Impersonate)
	return strings.HasPrefix(p, "firefox") || p == "zen"
}

func effectiveImpersonate() string {
	if rtCfg().FirefoxFingerprint {
		return "firefox_147"
	}
	return rtCfg().Impersonate
}

func chromeMajor() string {
	s := resolveProfile(effectiveImpersonate()).GetClientHelloStr()
	if v, ok := strings.CutPrefix(s, "Chrome-"); ok && v != "" {
		return v
	}
	return "146"
}

func currentBrowserUA() string {
	if isFirefoxProfile() {
		return FirefoxUA
	}
	return strings.Replace(ChromeUA, "Chrome/146.", "Chrome/"+chromeMajor()+".", 1)
}

func applyChromeHeaders(req *http.Request) {
	applyBrowserHeaders(req)
}

func chromeClientHints() map[string]string {
	v := chromeMajor()
	return map[string]string{
		"Sec-CH-UA":          `"Chromium";v="` + v + `", "Google Chrome";v="` + v + `", "Not?A_Brand";v="24"`,
		"Sec-CH-UA-Mobile":   "?0",
		"Sec-CH-UA-Platform": `"Windows"`,
	}
}

func fetchSite(host string) string {
	host = strings.ToLower(host)
	switch {
	case host == "gemini.google.com":
		return "same-origin"
	case host == "google.com" || strings.HasSuffix(host, ".google.com"):
		return "same-site"
	default:
		return "cross-site"
	}
}

func writeBrowserHeaders(host string, set func(k, v string), del func(k string)) {
	set("User-Agent", currentBrowserUA())
	if isFirefoxProfile() {
		for k := range chromeClientHints() {
			del(k)
		}
	} else {
		for k, v := range chromeClientHints() {
			set(k, v)
		}
	}
	set("Sec-Fetch-Dest", "empty")
	set("Sec-Fetch-Mode", "cors")
	set("Sec-Fetch-Site", fetchSite(host))
}

func applyBrowserHeaders(req *http.Request) {
	writeBrowserHeaders(req.URL.Hostname(), req.Header.Set, req.Header.Del)
}

func applyBrowserFHeaders(req *fhttp.Request) {
	writeBrowserHeaders(req.URL.Hostname(), req.Header.Set, req.Header.Del)
}
