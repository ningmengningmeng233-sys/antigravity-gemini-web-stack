package app

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"strconv"
	"strings"
	"sync"
	"time"
)

// 已上传附件引用的内存缓存（融合自 Mag1cFall/Gemini-Web2API upload_cache.go，MIT 协议）。
//
// 单轮多图对话中，历史消息里的图片/文件每轮都会原样重发；push.clients6.google.com 返回的
// /contrib_service/ttl_1d/... 引用在同一 Google 账号（cookieIdentity + authuser）下有效期内
// 可跨轮直接复用。
//
// 边界与隔离约束：
//   - 缓存键严格按 SHA-256(cookieIdentity + authuser + normalizedMIME + filename + bytes) 构造，
//     不同账号或同一 Cookie 下不同 /u/N 子号绝不共用上传引用；SIDCC / 1PSIDTS 轮换不破坏命中。
//   - 仅缓存普通图片/视频/音频/文件附件（pendingUpload）；超长对话转成的 message.txt（context_file）
//     走 prepareContextFile -> uploadBytesFn，绝不进此缓存。
//   - 若上游对缓存引用返回 BardErrorInfo 1100（附件已失效或不可访问），调用方立即按本次命中的键
//     精准驱逐并回退重传一次。

const (
	uploadCacheTTL = 25 * time.Minute
	uploadCacheCap = 128
)

type cachedUpload struct {
	ref     string
	expires time.Time
}

type uploadCache struct {
	mu      sync.Mutex
	entries map[[32]byte]cachedUpload
}

var (
	globalUploadCache uploadCache
	uploadCacheNow    = time.Now
)

func uploadAccountIdentity(cookie string) string {
	id := cookieIdentity(cookie)
	if id == "|" {
		return cookie
	}
	return id
}

func uploadNormalizedMIME(item pendingUpload) string {
	if mt, err := resolveFileMIME(item.Name, item.Mime, item.Data); err == nil && mt != "" {
		return mt
	}
	if mt, err := normalizeFileMIME(item.Mime); err == nil && mt != "" {
		return mt
	}
	return strings.ToLower(strings.TrimSpace(item.Mime))
}

// uploadCacheKey 计算单个附件在指定账号名下的唯一缓存键。
// 采用 8 字节长度前缀帧封装各字段，彻底避免任意字段含分隔字节时的碰撞。
func uploadCacheKey(cookie string, authuser int, item pendingUpload) [32]byte {
	h := sha256.New()
	writeField := func(b []byte) {
		var lenBuf [8]byte
		binary.LittleEndian.PutUint64(lenBuf[:], uint64(len(b)))
		_, _ = h.Write(lenBuf[:])
		_, _ = h.Write(b)
	}
	writeField([]byte(uploadAccountIdentity(cookie)))
	writeField([]byte(strconv.Itoa(authuser)))
	writeField([]byte(uploadNormalizedMIME(item)))
	writeField([]byte(item.Name))
	writeField(item.Data)

	var sum [32]byte
	copy(sum[:], h.Sum(nil))
	return sum
}

func (c *uploadCache) get(key [32]byte, now time.Time) (string, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	e, ok := c.entries[key]
	if !ok {
		return "", false
	}
	if !now.Before(e.expires) {
		delete(c.entries, key)
		return "", false
	}
	return e.ref, true
}

func (c *uploadCache) put(key [32]byte, ref string, now time.Time) {
	if ref == "" {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.entries == nil {
		c.entries = make(map[[32]byte]cachedUpload)
	}
	for k, e := range c.entries {
		if !now.Before(e.expires) {
			delete(c.entries, k)
		}
	}
	if _, exists := c.entries[key]; !exists && len(c.entries) >= uploadCacheCap {
		var oldestKey [32]byte
		var oldestExp time.Time
		first := true
		for k, e := range c.entries {
			if first || e.expires.Before(oldestExp) {
				oldestKey, oldestExp, first = k, e.expires, false
			}
		}
		if !first {
			delete(c.entries, oldestKey)
		}
	}
	c.entries[key] = cachedUpload{
		ref:     ref,
		expires: now.Add(uploadCacheTTL),
	}
}

func (c *uploadCache) delete(keys [][32]byte) {
	if len(keys) == 0 {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, k := range keys {
		delete(c.entries, k)
	}
}

func (c *uploadCache) clear() {
	c.mu.Lock()
	defer c.mu.Unlock()
	clear(c.entries)
}

func (c *uploadCache) len() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return len(c.entries)
}

// uploadPendingBatchCached 带账号隔离缓存地上传普通附件列表，返回按原顺序排列的 fileRef、
// 本次从缓存命中的键列表（供上游返回 1100 时精准驱逐重传）及缓存命中数。
func uploadPendingBatchCached(ctx context.Context, cookie string, authuser int, proxyURL string, items []pendingUpload) ([]fileRef, [][32]byte, int, error) {
	if err := ctx.Err(); err != nil {
		return nil, nil, 0, err
	}
	if len(items) == 0 {
		return nil, nil, 0, nil
	}
	if cookie == "" {
		refs, err := uploadPendingBatch(ctx, cookie, authuser, proxyURL, items)
		return refs, nil, 0, err
	}

	now := uploadCacheNow()
	refs := make([]fileRef, len(items))
	var cachedKeys [][32]byte
	seenCached := make(map[[32]byte]bool)
	hits := 0

	missIdxByKey := make(map[[32]byte][]int)
	var missOrder [][32]byte
	var missItems []pendingUpload

	for i, item := range items {
		k := uploadCacheKey(cookie, authuser, item)
		if cachedRef, ok := globalUploadCache.get(k, now); ok {
			refs[i] = fileRef{Ref: cachedRef, Name: item.Name, Kind: item.Kind, Mime: item.Mime}
			hits++
			if !seenCached[k] {
				seenCached[k] = true
				cachedKeys = append(cachedKeys, k)
			}
			continue
		}
		if _, dup := missIdxByKey[k]; !dup {
			missOrder = append(missOrder, k)
			missItems = append(missItems, item)
		}
		missIdxByKey[k] = append(missIdxByKey[k], i)
	}

	if len(missItems) > 0 {
		uploaded, err := uploadPendingBatch(ctx, cookie, authuser, proxyURL, missItems)
		if err != nil {
			return nil, nil, 0, err
		}
		putNow := uploadCacheNow()
		for m, k := range missOrder {
			uRef := uploaded[m].Ref
			globalUploadCache.put(k, uRef, putNow)
			for _, idx := range missIdxByKey[k] {
				it := items[idx]
				refs[idx] = fileRef{Ref: uRef, Name: it.Name, Kind: it.Kind, Mime: it.Mime}
			}
		}
	}

	return refs, cachedKeys, hits, nil
}
