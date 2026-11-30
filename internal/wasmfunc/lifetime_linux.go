package wasmfunc

import (
	"os/exec"
	"runtime"
	"syscall"
)

func bindWorkerLifetime(cmd *exec.Cmd) func() {
	// Linux associates the death signal with the thread that creates the
	// child. Keep that thread alive until the supervisor has reaped it.
	runtime.LockOSThread()
	cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGKILL}
	return runtime.UnlockOSThread
}
