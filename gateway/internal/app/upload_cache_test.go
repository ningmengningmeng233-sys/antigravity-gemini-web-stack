package app

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

const bardError1100Raw = ")]}'\n\n120\n[[\"wrb.fr\",null,null,null,null,[3,null,[[\"type.googleapis.com/assistant.boq.bard.application.BardErrorInfo\",[1100]]]]]]\n"

func TestUploadCacheIsolationAndRotation(t *testing.T) {
	globalUploadCache.clear()
	t.Cleanup(globalUploadCache.clear)

	oldUpload := uploadBytesFn
	t.Cleanup(func() { uploadBytesFn = oldUpload })

	var uploads atomic.Int32
	uploadBytesFn = func(_ context.Context, _ string, authuser int, _ string, _ []byte, filename string, _ ...string) (string, error) {
		n := uploads.Add(1)
		return fmt.Sprintf("/contrib_service/ttl_1d/u%d_%s_%d", authuser, filename, n), nil
	}

	cookieA1 := "SAPISID=sapA; __Secure-1PSID=psidA; SIDCC=old_cc; __Secure-1PSIDTS=old_ts"
	cookieA2 := "SAPISID=sapA; __Secure-1PSID=psidA; SIDCC=new_cc; __Secure-1PSIDTS=new_ts"
	cookieB := "SAPISID=sapB; __Secure-1PSID=psidB; SIDCC=old_cc"

	img := pendingUpload{Data: makeFakePNG(6), Name: "cat.png", Mime: "image/png", Kind: 1}

	// 1. 首次上传：未命中缓存
	refs1, keys1, hits1, err := uploadPendingBatchCached(context.Background(), cookieA1, 0, "", []pendingUpload{img})
	if err != nil || len(refs1) != 1 || hits1 != 0 || len(keys1) != 0 || uploads.Load() != 1 {
		t.Fatalf("首次上传异常: refs=%+v hits=%d keys=%d uploads=%d err=%v", refs1, hits1, len(keys1), uploads.Load(), err)
	}

	// 2. 同一账号 SIDCC/1PSIDTS 轮换后 + MIME 大小写变化：命中缓存，不重新上传
	imgUpperMime := pendingUpload{Data: img.Data, Name: "cat.png", Mime: "IMAGE/PNG", Kind: 1}
	refs2, keys2, hits2, err := uploadPendingBatchCached(context.Background(), cookieA2, 0, "", []pendingUpload{imgUpperMime})
	if err != nil || hits2 != 1 || len(keys2) != 1 || uploads.Load() != 1 || refs2[0].Ref != refs1[0].Ref {
		t.Fatalf("轮换后应命中缓存: refs2=%+v hits=%d keys=%d uploads=%d err=%v", refs2, hits2, len(keys2), uploads.Load(), err)
	}

	// 3. 同一 Cookie 不同 authuser（/u/1）：严格隔离，必须重新上传
	refsU1, _, hitsU1, err := uploadPendingBatchCached(context.Background(), cookieA2, 1, "", []pendingUpload{img})
	if err != nil || hitsU1 != 0 || uploads.Load() != 2 || refsU1[0].Ref == refs1[0].Ref {
		t.Fatalf("不同 authuser 严禁共用缓存: refsU1=%+v hits=%d uploads=%d", refsU1, hitsU1, uploads.Load())
	}

	// 4. 不同账号 B：严格隔离，必须重新上传
	refsB, _, hitsB, err := uploadPendingBatchCached(context.Background(), cookieB, 0, "", []pendingUpload{img})
	if err != nil || hitsB != 0 || uploads.Load() != 3 || refsB[0].Ref == refs1[0].Ref {
		t.Fatalf("不同账号严禁共用缓存: refsB=%+v hits=%d uploads=%d", refsB, hitsB, uploads.Load())
	}

	// 5. 同次请求内两张完全相同的未缓存图片：单批内合并去重，只上传一次但按原顺序返回两项
	dupImg := pendingUpload{Data: []byte("same-bytes"), Name: "dup.png", Mime: "image/png", Kind: 1}
	refsDup, _, hitsDup, err := uploadPendingBatchCached(context.Background(), cookieA1, 0, "", []pendingUpload{dupImg, dupImg})
	if err != nil || hitsDup != 0 || uploads.Load() != 4 || len(refsDup) != 2 || refsDup[0].Ref != refsDup[1].Ref {
		t.Fatalf("同批重复附件去重异常: refs=%+v hits=%d uploads=%d err=%v", refsDup, hitsDup, uploads.Load(), err)
	}
}

func TestUploadCacheTTLAndCapacityEviction(t *testing.T) {
	globalUploadCache.clear()
	t.Cleanup(globalUploadCache.clear)

	base := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	now := base
	oldNow := uploadCacheNow
	uploadCacheNow = func() time.Time { return now }
	t.Cleanup(func() { uploadCacheNow = oldNow })

	oldUpload := uploadBytesFn
	t.Cleanup(func() { uploadBytesFn = oldUpload })
	var uploads int
	uploadBytesFn = func(_ context.Context, _ string, _ int, _ string, _ []byte, name string, _ ...string) (string, error) {
		uploads++
		return fmt.Sprintf("/contrib_service/ttl_1d/%s_%d", name, uploads), nil
	}

	const ck = "SAPISID=ttl-sap; __Secure-1PSID=ttl-psid"
	item := pendingUpload{Data: []byte("ttl-data"), Name: "ttl.png", Mime: "image/png", Kind: 1}

	_, _, hits, err := uploadPendingBatchCached(context.Background(), ck, 0, "", []pendingUpload{item})
	if err != nil || hits != 0 || uploads != 1 {
		t.Fatalf("initial upload: hits=%d uploads=%d err=%v", hits, uploads, err)
	}

	// 24m59s 仍有效
	now = base.Add(uploadCacheTTL - time.Second)
	_, _, hits, err = uploadPendingBatchCached(context.Background(), ck, 0, "", []pendingUpload{item})
	if err != nil || hits != 1 || uploads != 1 {
		t.Fatalf("before TTL expiry should hit: hits=%d uploads=%d err=%v", hits, uploads, err)
	}

	// 满 25m 过期重传
	now = base.Add(uploadCacheTTL)
	_, _, hits, err = uploadPendingBatchCached(context.Background(), ck, 0, "", []pendingUpload{item})
	if err != nil || hits != 0 || uploads != 2 {
		t.Fatalf("at TTL expiry should miss & reupload: hits=%d uploads=%d err=%v", hits, uploads, err)
	}

	// 容量上限 128 条：塞满 128 条后再塞第 129 条，淘汰最早过期的第 0 条
	globalUploadCache.clear()
	now = base
	var keys [uploadCacheCap + 1][32]byte
	for i := 0; i <= uploadCacheCap; i++ {
		now = base.Add(time.Duration(i) * time.Second)
		it := pendingUpload{Data: []byte(fmt.Sprintf("payload-%d", i)), Name: "cap.png", Mime: "image/png", Kind: 1}
		keys[i] = uploadCacheKey(ck, 0, it)
		globalUploadCache.put(keys[i], fmt.Sprintf("/contrib_service/ttl_1d/cap_%d", i), now)
	}
	if got := globalUploadCache.len(); got != uploadCacheCap {
		t.Fatalf("cache len=%d, want %d", got, uploadCacheCap)
	}
	if _, ok := globalUploadCache.get(keys[0], now); ok {
		t.Fatal("earliest-expiring entry #0 should have been evicted at capacity 128")
	}
	if _, ok := globalUploadCache.get(keys[1], now); !ok {
		t.Fatal("entry #1 should still be present")
	}
	if _, ok := globalUploadCache.get(keys[uploadCacheCap], now); !ok {
		t.Fatal("newest entry #128 should be present")
	}
}

func TestContextFileBypassesUploadCache(t *testing.T) {
	globalUploadCache.clear()
	t.Cleanup(globalUploadCache.clear)

	uploads := stubContextUpload(t)
	prompt := strings.Repeat("历史消息记录 ", 1000)
	_, files, used, err := prepareContextFile(
		context.Background(), prompt, promptCtx{Latest: "总结"}, 200,
		"SAPISID=ctx-sap; __Secure-1PSID=ctx-psid", 0, "",
	)
	if err != nil || !used || len(files) != 1 || len(*uploads) != 1 {
		t.Fatalf("prepareContextFile failed: used=%v files=%+v uploads=%v err=%v", used, files, *uploads, err)
	}
	if got := globalUploadCache.len(); got != 0 {
		t.Fatalf("context_file (message.txt) must NEVER enter globalUploadCache, len=%d", got)
	}
}

// 端到端验证：缓存命中的附件被上游回 BardErrorInfo 1100 拒绝时，必须精准驱逐该账号命中的缓存键
// （绝不影响其他账号缓存）、立刻回退重传新引用并重试成功，且不扣代理健康分。
func TestStreamGenerateOnceEvictsAndReuploadsOn1100(t *testing.T) {
	globalUploadCache.clear()
	t.Cleanup(globalUploadCache.clear)

	oldUpload := uploadBytesFn
	t.Cleanup(func() { uploadBytesFn = oldUpload })

	var uploadCount atomic.Int32
	uploadBytesFn = func(_ context.Context, _ string, _ int, _ string, _ []byte, filename string, _ ...string) (string, error) {
		n := uploadCount.Add(1)
		return fmt.Sprintf("/contrib_service/ttl_1d/%s_v%d", filename, n), nil
	}

	var seenFReqs []string
	rejectStale := false
	id, cookieA := withLimitTestAccount(t, 6, nil, func(r *http.Request) (*http.Response, error) {
		if err := r.ParseForm(); err != nil {
			return nil, err
		}
		freq := r.PostForm.Get("f.req")
		seenFReqs = append(seenFReqs, freq)
		if rejectStale && strings.Contains(freq, "photo.png_v1") {
			return generationPage(200, "", bardError1100Raw)(r)
		}
		return generationPage(200, "", okRaw)(r)
	})

	img := pendingUpload{Data: makeFakePNG(6), Name: "photo.png", Mime: "image/png", Kind: 1}

	// 同时给另一个账号 B 预埋同一张图片的缓存，验证 1100 驱逐绝不跨账号误删
	otherCookie := "SAPISID=otherAccount; __Secure-1PSID=otherPsid"
	otherKey := uploadCacheKey(otherCookie, 0, img)
	globalUploadCache.put(otherKey, "/contrib_service/ttl_1d/other_account_ref", time.Now())

	// 第 1 次请求：上传 photo.png_v1 并写入缓存
	_, err := streamGenerateOnce(context.Background(), "describe", promptCtx{Latest: "describe"},
		ModelConfig{Mode: 1, PinAccountID: id}, []pendingUpload{img}, nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("first request failed: %v", err)
	}
	if uploadCount.Load() != 1 || len(seenFReqs) != 1 || !strings.Contains(seenFReqs[0], "photo.png_v1") {
		t.Fatalf("unexpected first turn: uploads=%d freqs=%d", uploadCount.Load(), len(seenFReqs))
	}

	// 第 2 次请求：命中缓存 photo.png_v1，上游返回 1100 -> 自动驱逐并重传 photo.png_v2 后重试成功！
	seenFReqs = nil
	rejectStale = true
	res, err := streamGenerateOnce(context.Background(), "describe again", promptCtx{Latest: "describe again"},
		ModelConfig{Mode: 1, PinAccountID: id}, []pendingUpload{img}, nil, nil, nil, nil)
	if err != nil {
		t.Fatalf("second request should recover from 1100 via eviction+reupload, got err: %v", err)
	}
	if extractResponseText(res.Raw) == "" {
		t.Fatalf("expected valid response text after 1100 recovery")
	}
	if uploadCount.Load() != 2 {
		t.Fatalf("expected exactly 1 re-upload (total 2), got %d", uploadCount.Load())
	}
	if len(seenFReqs) != 2 || !strings.Contains(seenFReqs[0], "photo.png_v1") || !strings.Contains(seenFReqs[1], "photo.png_v2") {
		t.Fatalf("expected StreamGenerate attempt 1 with v1 and attempt 2 with v2, got %d attempts", len(seenFReqs))
	}

	// 验证账号 A 缓存已更新为 v2，账号 B 缓存毫发无损，代理 fail_count 为 0
	keyA := uploadCacheKey(cookieA, 0, img)
	if refA, ok := globalUploadCache.get(keyA, time.Now()); !ok || !strings.HasSuffix(refA, "photo.png_v2") {
		t.Fatalf("account A cache should hold fresh v2 ref, got ok=%v ref=%q", ok, refA)
	}
	if refB, ok := globalUploadCache.get(otherKey, time.Now()); !ok || refB != "/contrib_service/ttl_1d/other_account_ref" {
		t.Fatalf("account B cache must remain untouched, got ok=%v ref=%q", ok, refB)
	}
	if fc := proxyFailCount(99901201); fc > 0 {
		t.Fatalf("1100 attachment expiry must not penalize proxy health, fail_count=%d", fc)
	}
}
