package app

import (
	"errors"
	"sync/atomic"
	"testing"
	"time"
)

// 满 5 分钟命中缓存：立刻返回旧 token，后台只刷新一次；刷新成功后换成新 token。
// 不到 5 分钟不刷新。网络错误等非 cookie 失败留着旧 token，并允许下一次再刷新。
// 没有 SNlM0e（cookie 确已失效）才作废缓存，下一次取值同步重抓并报错。
func TestGetXSRFRefreshAhead(t *testing.T) {
	old := fetchAppTokensFn
	t.Cleanup(func() { fetchAppTokensFn = old })
	const ck = "SAPISID=refresh-test; SID=x"
	key := xsrfKey(ck, 0)
	t.Cleanup(func() { xsrfMu.Lock(); delete(xsrfCache, key); xsrfMu.Unlock() })

	var calls atomic.Int32
	release := make(chan struct{})
	// 0 成功，1 网络错误，2 cookie 已失效。
	mode := atomic.Int32{}
	fetchAppTokensFn = func(string, int, string) (xsrfEntry, error) {
		calls.Add(1)
		<-release
		switch mode.Load() {
		case 1:
			return xsrfEntry{}, errors.New("boom")
		case 2:
			return xsrfEntry{}, errMissingXSRFToken
		default:
			return xsrfEntry{token: "new", fetched: time.Now()}, nil
		}
	}
	put := func(age time.Duration) {
		xsrfMu.Lock()
		xsrfCache[key] = xsrfEntry{token: "old", fetched: time.Now().Add(-age)}
		xsrfMu.Unlock()
	}
	cached := func() xsrfEntry {
		xsrfMu.Lock()
		defer xsrfMu.Unlock()
		return xsrfCache[key]
	}
	waitFor := func(cond func() bool) {
		for i := 0; i < 200 && !cond(); i++ {
			time.Sleep(5 * time.Millisecond)
		}
	}

	put(4 * time.Minute)
	if tok, _ := getXSRF(ck, 0, ""); tok != "old" || calls.Load() != 0 {
		t.Fatalf("不到 5 分钟不该刷新: tok=%q calls=%d", tok, calls.Load())
	}

	put(6 * time.Minute)
	for i := 0; i < 5; i++ {
		if tok, _ := getXSRF(ck, 0, ""); tok != "old" {
			t.Fatalf("刷新进行中应返回旧 token，得到 %q", tok)
		}
	}
	waitFor(func() bool { return calls.Load() == 1 })
	if n := calls.Load(); n != 1 {
		t.Fatalf("并发命中只该刷新一次，刷了 %d 次", n)
	}
	close(release)
	waitFor(func() bool { return cached().token == "new" })
	if e := cached(); e.token != "new" || e.refreshing {
		t.Fatalf("刷新成功后应换成新 token: %+v", e)
	}

	// 网络错误：旧 token 留着，标记清掉，下一次命中可以再触发。
	mode.Store(1)
	put(6 * time.Minute)
	if tok, err := getXSRF(ck, 0, ""); tok != "old" || err != nil {
		t.Fatalf("失败的后台刷新进行时仍应返回旧 token: tok=%q err=%v", tok, err)
	}
	waitFor(func() bool { return calls.Load() == 2 && cached().token == "old" && !cached().refreshing })
	if e := cached(); e.token != "old" || e.refreshing || calls.Load() != 2 {
		t.Fatalf("网络错误应保留旧 token 并清标记: %+v calls=%d", e, calls.Load())
	}
	getXSRF(ck, 0, "")
	waitFor(func() bool { return calls.Load() == 3 && cached().token == "old" && !cached().refreshing })
	if calls.Load() != 3 || cached().token != "old" || cached().refreshing {
		t.Fatalf("网络错误后下一次命中应能再触发刷新: calls=%d cache=%+v", calls.Load(), cached())
	}

	// cookie 确已失效：作废缓存，下一次取值同步重抓并报错。
	mode.Store(2)
	put(6 * time.Minute)
	if tok, err := getXSRF(ck, 0, ""); tok != "old" || err != nil {
		t.Fatalf("失效刷新进行时仍应返回旧 token: tok=%q err=%v", tok, err)
	}
	waitFor(func() bool {
		xsrfMu.Lock()
		_, ok := xsrfCache[key]
		xsrfMu.Unlock()
		return calls.Load() == 4 && !ok
	})
	xsrfMu.Lock()
	_, still := xsrfCache[key]
	xsrfMu.Unlock()
	if still || calls.Load() != 4 {
		t.Fatalf("没有 SNlM0e 应作废缓存: present=%v calls=%d", still, calls.Load())
	}
	if _, err := getXSRF(ck, 0, ""); err == nil || calls.Load() != 5 {
		t.Fatalf("缓存作废后应同步重抓并报错: calls=%d", calls.Load())
	}
}

// 过了 TTL 的 token 在 /app 跳登录时仍交给对话，并且下一次请求不再同步重抓。
// token 被 400 拒绝之后再遇到同一次跳转，就不再交回，调用方可以计入停用。
func TestGetXSRFKeepsTokenAcrossLoginRedirect(t *testing.T) {
	old := fetchAppTokensFn
	t.Cleanup(func() { fetchAppTokensFn = old })
	const ck = "SAPISID=redirect-keep; __Secure-1PSID=psid; OSID=os"
	key := xsrfKey(ck, 0)
	t.Cleanup(func() { invalidateXSRF(ck) })
	redirect := appPageError(302, "https://accounts.google.com/ServiceLogin?passive=1", ck)
	var calls atomic.Int32
	fetchAppTokensFn = func(string, int, string) (xsrfEntry, error) {
		calls.Add(1)
		return xsrfEntry{}, redirect
	}
	xsrfMu.Lock()
	xsrfCache[key] = xsrfEntry{token: "aged", fetched: time.Now().Add(-xsrfTTL - time.Minute)}
	xsrfMu.Unlock()

	tok, err := getXSRF(ck, 0, "")
	if tok != "aged" || err != nil || calls.Load() != 1 {
		t.Fatalf("过期 token 遇上登录页跳转应交回旧 token: tok=%q err=%v calls=%d", tok, err, calls.Load())
	}
	tok, err = getXSRF(ck, 0, "")
	if tok != "aged" || err != nil || calls.Load() != 1 {
		t.Fatalf("交回之后不应每个请求都再抓: tok=%q err=%v calls=%d", tok, err, calls.Load())
	}

	xsrfMu.Lock()
	e := xsrfCache[key]
	e.rejected = true
	e.fetched = time.Now().Add(-time.Minute)
	xsrfCache[key] = e
	xsrfMu.Unlock()
	if _, err = getXSRF(ck, 0, ""); err == nil || !xsrfErrBlamesCookie(err) || calls.Load() != 2 {
		t.Fatalf("被拒绝的 token 再跳登录应报错并计入: err=%v calls=%d", err, calls.Load())
	}
}

// 400 之后先重抓。跳登录时这一次仍交回旧 token；硬失效才丢掉。
// 交回的 token 标成 rejected，下一次跳登录不再交回。
func TestRecoverXSRFKeepsRejectedTokenForOneTry(t *testing.T) {
	old := fetchAppTokensFn
	t.Cleanup(func() { fetchAppTokensFn = old })
	const ck = "SAPISID=recover; __Secure-1PSID=psid; OSID=os"
	key := xsrfKey(ck, 0)
	t.Cleanup(func() { invalidateXSRF(ck) })
	xsrfMu.Lock()
	xsrfCache[key] = xsrfEntry{token: "prev", fetched: time.Now()}
	xsrfMu.Unlock()

	fetchAppTokensFn = func(string, int, string) (xsrfEntry, error) {
		return xsrfEntry{}, appPageError(302, "https://accounts.google.com/ServiceLogin", ck)
	}
	tok, err := recoverXSRF(ck, 0, "")
	if tok != "prev" || err != nil {
		t.Fatalf("跳登录时应交回旧 token: tok=%q err=%v", tok, err)
	}
	xsrfMu.Lock()
	e, ok := xsrfCache[key]
	xsrfMu.Unlock()
	if !ok || !e.rejected || e.token != "prev" {
		t.Fatalf("交回应标记 rejected 并留着缓存: ok=%v %+v", ok, e)
	}
	if _, err = getXSRF(ck, 0, ""); err == nil || !loginRedirectErr(err) {
		t.Fatalf("下一次跳登录不应再交回被拒绝的 token: err=%v", err)
	}

	acceptXSRF(ck, 0)
	xsrfMu.Lock()
	e = xsrfCache[key]
	xsrfMu.Unlock()
	if e.rejected {
		t.Fatal("对话成功后应清掉 rejected")
	}

	fetchAppTokensFn = func(string, int, string) (xsrfEntry, error) {
		return xsrfEntry{}, errMissingXSRFToken
	}
	if _, err = recoverXSRF(ck, 0, ""); err == nil || !hardCookieDeath(err) {
		t.Fatalf("没有 SNlM0e 应丢掉缓存: err=%v", err)
	}
	xsrfMu.Lock()
	_, ok = xsrfCache[key]
	xsrfMu.Unlock()
	if ok {
		t.Fatal("硬失效后缓存仍在")
	}
}
