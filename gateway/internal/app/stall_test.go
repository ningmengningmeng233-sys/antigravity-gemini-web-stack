package app

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func withStallLimit(t *testing.T, d time.Duration) {
	t.Helper()
	prev := stallLimit
	stallLimit = func() time.Duration { return d }
	t.Cleanup(func() { stallLimit = prev })
}

var upstreamPaths = []struct {
	name  string
	start func(t *testing.T, h http.Handler) (endpoint, proxyURL string)
}{
	{"proxy", func(t *testing.T, h http.Handler) (string, string) {
		srv := httptest.NewServer(h)
		t.Cleanup(srv.Close)
		return "http://upstream.invalid/StreamGenerate", srv.URL
	}},
	{"direct", func(t *testing.T, h http.Handler) (string, string) {
		useInsecureTLSClients(t)
		srv := httptest.NewUnstartedServer(h)
		srv.EnableHTTP2 = true
		srv.StartTLS()
		t.Cleanup(srv.Close)
		return srv.URL + "/StreamGenerate", ""
	}},
}

func TestStallWatchKeepsAReplyThatKeepsComing(t *testing.T) {
	withRequestTimeout(t, 1)
	withStallLimit(t, 150*time.Millisecond)
	for _, p := range upstreamPaths {
		t.Run(p.name, func(t *testing.T) {
			endpoint, proxyURL := p.start(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(200)
				for i := 0; i < 20; i++ {
					fmt.Fprintf(w, "frame %d\n", i)
					w.(http.Flusher).Flush()
					time.Sleep(60 * time.Millisecond)
				}
			}))

			lines := 0
			start := time.Now()
			status, _, _, _, err := doGeminiRequestStop(context.Background(), endpoint, "f.req=x",
				map[string]string{}, proxyURL, func(line string) error {
					lines++
					return nil
				}, nil)
			if err != nil || status != 200 {
				t.Fatalf("持续出字的回复被掐了：status=%d err=%v", status, err)
			}
			if lines != 20 {
				t.Fatalf("只读到 %d 行", lines)
			}
			if took := time.Since(start); took < time.Second {
				t.Fatalf("测试前提不成立：回复只用了 %v，没比整次限时长", took)
			}
		})
	}
}

func TestStallWatchWaitsThroughHeartbeats(t *testing.T) {
	withStallLimit(t, 150*time.Millisecond)
	for _, p := range upstreamPaths {
		t.Run(p.name, func(t *testing.T) {
			endpoint, proxyURL := p.start(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(200)
				w.Write([]byte(")]}'\nfirst frame\n"))
				w.(http.Flusher).Flush()
				for i := 0; i < 6; i++ {
					time.Sleep(100 * time.Millisecond)
					w.Write([]byte("heartbeat\n"))
					w.(http.Flusher).Flush()
				}
				w.Write([]byte("answer\n"))
			}))

			var got []string
			start := time.Now()
			_, _, _, _, err := doGeminiRequestStop(context.Background(), endpoint, "f.req=x",
				map[string]string{}, proxyURL, func(line string) error {
					got = append(got, line)
					return nil
				}, nil)
			if err != nil {
				t.Fatalf("还在发心跳的上游被当成卡住了：%v", err)
			}
			if len(got) == 0 || got[len(got)-1] != "answer" {
				t.Fatalf("没等到排队之后的回复：%q", got)
			}
			if took := time.Since(start); took < 4*150*time.Millisecond {
				t.Fatalf("测试前提不成立：排队只用了 %v，没比沉默上限长", took)
			}
		})
	}
}

func TestStallWatchEndsAQuietUpstream(t *testing.T) {
	withStallLimit(t, 150*time.Millisecond)
	for _, p := range upstreamPaths {
		t.Run(p.name, func(t *testing.T) {
			upstreamGone := make(chan struct{})
			endpoint, proxyURL := p.start(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(200)
				w.Write([]byte(")]}'\nfirst frame\n"))
				w.(http.Flusher).Flush()
				select {
				case <-r.Context().Done():
					close(upstreamGone)
				case <-time.After(10 * time.Second):
				}
			}))

			start := time.Now()
			_, _, _, _, err := doGeminiRequestStop(context.Background(), endpoint, "f.req=x",
				map[string]string{}, proxyURL, func(string) error { return nil }, nil)
			var stall *StallError
			if !errors.As(err, &stall) {
				t.Fatalf("沉默的上游应报 StallError，实际 %v", err)
			}
			if took := time.Since(start); took > 3*time.Second {
				t.Fatalf("沉默 150ms 就该放弃，实际等了 %v", took)
			}
			select {
			case <-upstreamGone:
			case <-time.After(3 * time.Second):
				t.Fatal("上游连接没有被关闭")
			}
		})
	}
}

func TestStallWatchEndsAnUpstreamThatNeverAnswers(t *testing.T) {
	withStallLimit(t, 150*time.Millisecond)
	for _, p := range upstreamPaths {
		t.Run(p.name, func(t *testing.T) {
			endpoint, proxyURL := p.start(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				io.Copy(io.Discard, r.Body)
				select {
				case <-r.Context().Done():
				case <-time.After(10 * time.Second):
				}
			}))

			_, _, _, _, err := doGeminiRequestStop(context.Background(), endpoint, "f.req=x",
				map[string]string{}, proxyURL, nil, nil)
			var stall *StallError
			if !errors.As(err, &stall) {
				t.Fatalf("不回响应头的上游应报 StallError，实际 %v", err)
			}
		})
	}
}

func TestStallWatchLeavesClientCancelAlone(t *testing.T) {
	withStallLimit(t, 10*time.Second)
	for _, p := range upstreamPaths {
		t.Run(p.name, func(t *testing.T) {
			endpoint, proxyURL := p.start(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				io.Copy(io.Discard, r.Body)
				select {
				case <-r.Context().Done():
				case <-time.After(10 * time.Second):
				}
			}))

			ctx, cancel := context.WithCancel(context.Background())
			time.AfterFunc(50*time.Millisecond, cancel)
			_, _, _, _, err := doGeminiRequestStop(ctx, endpoint, "f.req=x",
				map[string]string{}, proxyURL, nil, nil)
			var stall *StallError
			if errors.As(err, &stall) || !errors.Is(err, context.Canceled) {
				t.Fatalf("客户端断开应报 context.Canceled，实际 %v", err)
			}
		})
	}
}
