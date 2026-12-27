//go:build !linux

package netlog

import "errors"

func openCapture() (capture, error) { return nil, errors.New("only Linux is supported") }

func cgroupID(string) (uint64, bool) { return 0, false }
