package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"nexuscore/internal/wasmfunc"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

// These single-function fixtures are WebAssembly v1 binaries. They are small
// enough to audit and do not require a Wasm compiler to run the test suite.
const double = "0061736d0100000001060160017e017e030201000707010372756e00000a09010700200042027e0b"
const infinite = "0061736d010000000105016000017e030201000707010372756e00000a0b01090003400c000b42000b"

func wasm(t *testing.T, h string) []byte {
	t.Helper()
	b, err := hex.DecodeString(h)
	if err != nil {
		t.Fatal(err)
	}
	return b
}
func TestScalarABI(t *testing.T) {
	m := wasm(t, double)
	v, err := evaluate(context.Background(), job{Module: m, Args: []int64{-21}})
	if err != nil || v != -42 {
		t.Fatal(v, err)
	}
	if _, err = evaluate(context.Background(), job{Module: m}); err == nil {
		t.Fatal("accepted incorrect arity")
	}
	for _, raw := range []string{`{"args":[1]}`, `{"args":[],"extra":0}`, `{"args":["9223372036854775808"]}`, `{"args":[]}{}`} {
		if _, err := wasmfunc.ParseArgs([]byte(raw)); err == nil {
			t.Fatal("accepted invalid arguments")
		}
	}
}
func TestWorkerBoundaries(t *testing.T) {
	// Insert a valid import section (empty imports still exceed policy) or a
	// memory declaration with initial 257 pages between functions and exports.
	m := wasm(t, double)
	for _, section := range []string{"020100", "050401008102"} {
		modified := append(append(append([]byte(nil), m[:20]...), wasm(t, section)...), m[20:]...)
		if _, err := evaluate(context.Background(), job{Module: modified, Args: []int64{1}}); err == nil {
			t.Fatal("disallowed module accepted")
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Millisecond)
	defer cancel()
	if _, err := evaluate(ctx, job{Module: wasm(t, infinite)}); err == nil || ctx.Err() == nil {
		t.Fatalf("module must time out, got %v", err)
	}
}
func TestSupervisor(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("Linux worker target")
	}
	dir := t.TempDir()
	exe := filepath.Join(dir, "worker")
	// Test the installed supervisor path, including the OS limits and fresh
	// child process. Reuse the build cache when running other suites.
	goBin := filepath.Join(runtime.GOROOT(), "bin", "go")
	if out, err := exec.Command(goBin, "build", "-o", exe, ".").CombinedOutput(); err != nil {
		t.Fatalf("build: %s", out)
	}
	module := filepath.Join(dir, "test.wasm")
	invoke := func(h, timeout, arg string, goodHash bool) ([]byte, error) {
		data := wasm(t, h)
		if err := os.WriteFile(module, data, 0600); err != nil {
			t.Fatal(err)
		}
		sum := sha256.Sum256(data)
		digest := hex.EncodeToString(sum[:])
		if !goodHash {
			digest = strings.Repeat("0", 64)
		}
		cmd := exec.Command(exe, "-module", module, "-sha256", digest, "-timeout", timeout)
		cmd.Stdin = strings.NewReader(arg)
		return cmd.CombinedOutput()
	}
	out, err := invoke(double, "1s", `{"args":["21"]}`, true)
	if err != nil || !bytes.Equal(out, []byte("{\"result\":\"42\"}\n")) {
		t.Fatalf("result %s, error %v", out, err)
	}
	if _, err = invoke(double, "1s", `{"args":["21"]}`, false); err == nil {
		t.Fatal("accepted wrong digest")
	}
	start := time.Now()
	if _, err = invoke(infinite, "100ms", `{"args":[]}`, true); err == nil || time.Since(start) > 2*time.Second {
		t.Fatal("deadline not enforced", err)
	}
}
