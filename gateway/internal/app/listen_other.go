//go:build !windows

package app

import "net"

// listenTCPExclusive binds a standard TCP listener on non-Windows platforms.
func listenTCPExclusive(addr string) (net.Listener, error) {
	return net.Listen("tcp", addr)
}
