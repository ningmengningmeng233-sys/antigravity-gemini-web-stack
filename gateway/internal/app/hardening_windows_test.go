//go:build windows

package app

import (
	"fmt"
	"net"
	"syscall"
	"testing"

	"golang.org/x/sys/windows"
)

func TestListenTCPExclusiveBlocksDuplicateReuseBindWindows(t *testing.T) {
	ln, err := listenTCPExclusive("127.0.0.1:0")
	if err != nil {
		t.Fatalf("listenTCPExclusive failed: %v", err)
	}
	defer ln.Close()

	addr := ln.Addr().(*net.TCPAddr)
	lc := net.ListenConfig{
		Control: func(network, address string, c syscall.RawConn) error {
			var sockErr error
			if err := c.Control(func(fd uintptr) {
				sockErr = windows.SetsockoptInt(
					windows.Handle(fd),
					windows.SOL_SOCKET,
					windows.SO_REUSEADDR,
					1,
				)
			}); err != nil {
				return err
			}
			return sockErr
		},
	}
	dup, dupErr := lc.Listen(t.Context(), "tcp", fmt.Sprintf("127.0.0.1:%d", addr.Port))
	if dupErr == nil {
		_ = dup.Close()
		t.Fatalf("expected duplicate SO_REUSEADDR bind on %s to fail under SO_EXCLUSIVEADDRUSE", addr.String())
	}
}
