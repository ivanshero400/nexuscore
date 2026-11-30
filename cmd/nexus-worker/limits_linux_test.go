//go:build linux

package main

import (
	"errors"
	"golang.org/x/sys/unix"
	"os"
	"os/exec"
	"testing"

	"nexuscore/internal/wasmfunc"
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

func TestChildRefusesFailedIsolationSetup(t *testing.T) {
	if os.Getenv("NEXUS_TEST_LIMIT_SETUP") == "1" {
		// A stricter enclosing process policy can deny the worker's required
		// setup syscalls. The worker must refuse the job before reading it.
		if err := restrictSyscalls(); err != nil {
			os.Exit(2)
		}
		if !errors.Is(runChild(), wasmfunc.ErrUnavailable) {
			os.Exit(3)
		}
		os.Exit(0)
	}
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(exe, "-test.run=^TestChildRefusesFailedIsolationSetup$")
	cmd.Env = []string{"NEXUS_TEST_LIMIT_SETUP=1", "GOMAXPROCS=1"}
	if err := cmd.Run(); err != nil {
		t.Fatal("worker did not fail closed when isolation setup was denied:", err)
	}
}
