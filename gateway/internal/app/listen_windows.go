//go:build windows

package app

import (
	"context"
	"net"
	"syscall"

	"golang.org/x/sys/windows"
)

// soExclusiveAddrUse matches WinSock2 SO_EXCLUSIVEADDRUSE = (~SO_REUSEADDR) = -5.
const soExclusiveAddrUse = ^windows.SO_REUSEADDR

// listenTCPExclusive binds a TCP listener with SO_EXCLUSIVEADDRUSE on Windows
// so another same-host process cannot hijack the port via SO_REUSEADDR.
func listenTCPExclusive(addr string) (net.Listener, error) {
	lc := net.ListenConfig{
		Control: func(network, address string, c syscall.RawConn) error {
			var sockErr error
			if err := c.Control(func(fd uintptr) {
				sockErr = windows.SetsockoptInt(
					windows.Handle(fd),
					windows.SOL_SOCKET,
					soExclusiveAddrUse,
					1,
				)
			}); err != nil {
				return err
			}
			return sockErr
		},
	}
	return lc.Listen(context.Background(), "tcp", addr)
}
