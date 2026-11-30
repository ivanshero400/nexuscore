//go:build linux

package main

import (
	"errors"
	"golang.org/x/sys/unix"
	"os"
	"os/exec"
	"testing"
)

func TestWorkerSyscalls(t *testing.T) {
	if os.Getenv("NEXUS_TEST_FILTER_CHILD") == "1" {
		if err := restrictSyscalls(); err != nil {
			os.Exit(2)
		}
		if _, err := unix.Socket(unix.AF_INET, unix.SOCK_STREAM, 0); !errors.Is(err, unix.EPERM) {
			os.Exit(3)
		}
		if _, err := os.Open("/etc/passwd"); !errors.Is(err, unix.EPERM) {
			os.Exit(4)
		}
		os.Exit(0)
	}
	binary, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(binary, "-test.run=^TestWorkerSyscalls$")
	cmd.Env = []string{"NEXUS_TEST_FILTER_CHILD=1", "GOMAXPROCS=1"}
	if err = cmd.Run(); err != nil {
		t.Fatal("worker syscall boundary:", err)
	}
}
