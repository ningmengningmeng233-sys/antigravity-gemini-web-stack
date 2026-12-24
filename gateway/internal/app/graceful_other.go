//go:build !windows

package app

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

func gatewayExitEventName(port int) string {
	return fmt.Sprintf("Local\\AgyGeminiGatewayExit_%d", port)
}

func signalGatewayExitEvent(_ string) bool {
	return false
}

// startGracefulShutdownListener watches SIGINT/SIGTERM, drains HTTP traffic, and runs onExit.
func startGracefulShutdownListener(server *http.Server, _ int, onExit func()) <-chan struct{} {
	done := make(chan struct{})
	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)
	go func() {
		sig := <-sigCh
		signal.Stop(sigCh)
		logf("[lifecycle] graceful shutdown triggered (signal:%v)", sig)
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = server.Shutdown(ctx)
		if onExit != nil {
			onExit()
		}
		close(done)
	}()
	return done
}
