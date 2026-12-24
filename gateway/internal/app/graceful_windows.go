//go:build windows

package app

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"golang.org/x/sys/windows"
)

func gatewayExitEventName(port int) string {
	return fmt.Sprintf("Local\\AgyGeminiGatewayExit_%d", port)
}

// signalGatewayExitEvent signals a running gateway instance listening on eventName
// to drain requests, flush SQLite, and exit cleanly without TerminateProcess.
func signalGatewayExitEvent(eventName string) bool {
	if eventName == "" {
		return false
	}
	namePtr, err := windows.UTF16PtrFromString(eventName)
	if err != nil {
		return false
	}
	handle, err := windows.OpenEvent(windows.EVENT_MODIFY_STATE, false, namePtr)
	if err != nil {
		return false
	}
	defer windows.CloseHandle(handle)
	return windows.SetEvent(handle) == nil
}

// startGracefulShutdownListener watches both OS interrupt/SIGTERM signals and the
// port-scoped Windows named kernel event, draining HTTP traffic and running onExit.
func startGracefulShutdownListener(server *http.Server, port int, onExit func()) <-chan struct{} {
	done := make(chan struct{})
	trigger := make(chan string, 2)

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)
	go func() {
		select {
		case sig := <-sigCh:
			select {
			case trigger <- fmt.Sprintf("signal:%v", sig):
			default:
			}
		case <-done:
		}
	}()

	eventName := gatewayExitEventName(port)
	var eventHandle windows.Handle
	if namePtr, err := windows.UTF16PtrFromString(eventName); err == nil {
		if h, err := windows.CreateEvent(nil, 1, 0, namePtr); err == nil {
			_ = windows.ResetEvent(h)
			eventHandle = h
			go func() {
				defer windows.CloseHandle(h)
				rc, _ := windows.WaitForSingleObject(h, windows.INFINITE)
				if rc == windows.WAIT_OBJECT_0 {
					select {
					case trigger <- "event:" + eventName:
					default:
					}
				}
			}()
		}
	}

	var once sync.Once
	go func() {
		reason := <-trigger
		once.Do(func() {
			signal.Stop(sigCh)
			logf("[lifecycle] graceful shutdown triggered (%s)", reason)
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			_ = server.Shutdown(ctx)
			if onExit != nil {
				onExit()
			}
			// Wake waiter goroutine if shutdown came from OS signal instead of named event.
			if eventHandle != 0 && reason != "event:"+eventName {
				_ = windows.SetEvent(eventHandle)
			}
			close(done)
		})
	}()

	return done
}
