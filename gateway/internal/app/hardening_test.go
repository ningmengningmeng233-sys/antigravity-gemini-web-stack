package app

import (
	"net"
	"net/http"
	"runtime"
	"testing"
	"time"
)

func TestListenTCPExclusiveBindsLoopback(t *testing.T) {
	ln, err := listenTCPExclusive("127.0.0.1:0")
	if err != nil {
		t.Fatalf("listenTCPExclusive failed: %v", err)
	}
	defer ln.Close()

	addr := ln.Addr().(*net.TCPAddr)
	if addr.Port <= 0 {
		t.Fatalf("expected ephemeral port > 0, got %d", addr.Port)
	}
}

func TestGracefulExitNamedEventShutsDownServer(t *testing.T) {
	if runtime.GOOS != "windows" {
		if signalGatewayExitEvent("Local\\NonExistentTestEvent") {
			t.Fatalf("expected false on non-windows")
		}
		return
	}

	ln, err := listenTCPExclusive("127.0.0.1:0")
	if err != nil {
		t.Fatalf("listenTCPExclusive failed: %v", err)
	}
	port := ln.Addr().(*net.TCPAddr).Port

	srv := &http.Server{Handler: http.NewServeMux()}
	exited := make(chan struct{}, 1)
	done := startGracefulShutdownListener(srv, port, func() {
		exited <- struct{}{}
	})

	serveDone := make(chan error, 1)
	go func() {
		serveDone <- srv.Serve(ln)
	}()

	eventName := gatewayExitEventName(port)
	signaled := false
	for i := 0; i < 40; i++ {
		if signalGatewayExitEvent(eventName) {
			signaled = true
			break
		}
		time.Sleep(15 * time.Millisecond)
	}
	if !signaled {
		_ = srv.Close()
		t.Fatalf("failed to signal named exit event %s", eventName)
	}

	select {
	case err := <-serveDone:
		if err != nil && err != http.ErrServerClosed {
			t.Fatalf("unexpected serve error: %v", err)
		}
	case <-time.After(3 * time.Second):
		_ = srv.Close()
		t.Fatalf("server did not shut down after named event signal")
	}

	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatalf("shutdown listener did not complete")
	}

	select {
	case <-exited:
	default:
		t.Fatalf("expected onExit callback to run")
	}
}
