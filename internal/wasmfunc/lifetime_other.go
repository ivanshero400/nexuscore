//go:build !linux

package wasmfunc

import "os/exec"

// The worker reports unsupported isolation on other platforms.
func bindWorkerLifetime(*exec.Cmd) func() { return func() {} }
