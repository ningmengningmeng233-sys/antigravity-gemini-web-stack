package app

import (
	"context"
	"errors"
	"sync"
	"testing"
	"time"
)

func TestStallWatchFirstByteFiresAndSwitchesToStallAfterFirstByte(t *testing.T) {
	// 1) Zero bytes before firstByteLimit -> FirstByteTimeoutError
	w1 := newStallWatchWithFirstByte(context.Background(), 2*time.Second, 60*time.Millisecond)
	defer w1.done()
	<-w1.ctx.Done()
	err := w1.explain(w1.ctx.Err())
	var fbte *FirstByteTimeoutError
	if !errors.As(err, &fbte) {
		t.Fatalf("expected FirstByteTimeoutError, got %T: %v", err, err)
	}

	// 2) First byte arrives before firstByteLimit -> disarms FB timer and switches to stallLimit
	w2 := newStallWatchWithFirstByte(context.Background(), 140*time.Millisecond, 70*time.Millisecond)
	defer w2.done()
	time.Sleep(25 * time.Millisecond)
	w2.heard()
	// Still alive past firstByteLimit (70ms)
	time.Sleep(75 * time.Millisecond)
	if w2.ctx.Err() != nil {
		t.Fatalf("expected context alive after first byte past firstByteLimit, got %v", w2.explain(w2.ctx.Err()))
	}
	// Eventually hits normal StallError (140ms)
	<-w2.ctx.Done()
	err2 := w2.explain(w2.ctx.Err())
	var stall *StallError
	if !errors.As(err2, &stall) {
		t.Fatalf("expected StallError after first byte, got %T: %v", err2, err2)
	}
}

func TestStaggerProxyLaunchSpacesBurstAndHonorsCancel(t *testing.T) {
	old := proxyLaunchStagger
	proxyLaunchStagger = 80 * time.Millisecond
	t.Cleanup(func() {
		proxyLaunchStagger = old
		proxyStaggerMu.Lock()
		delete(proxyNextLaunch, 99999)
		proxyStaggerMu.Unlock()
	})

	var wg sync.WaitGroup
	times := make([]time.Time, 2)
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			if err := staggerProxyLaunch(context.Background(), 99999); err != nil {
				t.Errorf("stagger %d failed: %v", idx, err)
			}
			times[idx] = time.Now()
		}(i)
	}
	wg.Wait()
	gap := times[1].Sub(times[0])
	if gap < 0 {
		gap = -gap
	}
	if gap < 60*time.Millisecond {
		t.Fatalf("expected >=60ms stagger gap between simultaneous proxy launches, got %v", gap)
	}

	// Cancelled context aborts stagger wait immediately
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := staggerProxyLaunch(ctx, 99999); !errors.Is(err, context.Canceled) {
		// Reserve a future slot first if elapsed
		_ = staggerProxyLaunch(context.Background(), 99999)
		if err2 := staggerProxyLaunch(ctx, 99999); !errors.Is(err2, context.Canceled) {
			t.Fatalf("expected context.Canceled on cancelled stagger wait, got %v", err2)
		}
	}
}
