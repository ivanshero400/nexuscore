package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"errors"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"nexuscore/internal/wasmfunc"
)

// These single-function fixtures are WebAssembly v1 binaries. They are small
// enough to audit and do not require a Wasm compiler to run the test suite.

//go:embed testdata/double.hex
var double string

//go:embed testdata/infinite.hex
var infinite string

func wasm(t *testing.T, h string) []byte {
	t.Helper()
	b, err := hex.DecodeString(strings.TrimSpace(h))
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
	t.Run("compile-only protocol", func(t *testing.T) {
		module := wasm(t, double)
		infiniteLoop := wasm(t, infinite)
		// The data segment is structurally valid and addresses byte zero of a
		// memory with zero pages. Instantiation would fail; compilation succeeds.
		noInstance := append([]byte{}, module[:20]...)
		noInstance = append(noInstance, wasm(t, "0503010000")...)
		noInstance = append(noInstance, module[20:]...)
		noInstance = append(noInstance, wasm(t, "0b07010041000b0141")...)
		for _, tc := range []struct {
			name   string
			module []byte
			arity  int
			want   error
		}{
			{"scalar", module, 1, nil},
			{"inert infinite loop", infiniteLoop, 0, nil},
			{"no instantiation", noInstance, 1, nil},
			{"wrong arity", module, 0, wasmfunc.ErrABIMismatch},
			{"missing run", module[:8], 0, wasmfunc.ErrABIMismatch},
			{"i32 result", wasm(t, "0061736d010000000105016000017f030201000707010372756e00000a0601040041000b"), 0, wasmfunc.ErrABIMismatch},
			{"forbidden imports", append(append([]byte{}, module[:8]...), 2, 1, 0), 0, wasmfunc.ErrCapabilityDenied},
			{"malformed type section", append(append([]byte{}, module[:8]...), 1, 1, 255), 0, wasmfunc.ErrInvalidModule},
		} {
			t.Run(tc.name, func(t *testing.T) {
				err := wasmfunc.ValidateModule(context.Background(), exe, tc.module, tc.arity, time.Second)
				if !errors.Is(err, tc.want) {
					t.Fatalf("wanted %v, got %v", tc.want, err)
				}
			})
		}
		if _, err := wasmfunc.Invoke(context.Background(), exe, job{Module: noInstance, Args: []int64{5}, Timeout: time.Second}); err == nil {
			t.Fatal("fixture expected to fail instantiation")
		}
	})
	t.Run("expression subprocess", func(t *testing.T) {
		eval := func(source string, args ...int64) (wasmfunc.Result, error) {
			return wasmfunc.Invoke(context.Background(), exe, job{Expression: source, Args: args, Timeout: time.Second})
		}
		value, err := eval("choose(arg1 == 0, arg0, arg0 / arg1)", math.MinInt64, 0)
		if err != nil || value.Value != "-9223372036854775808" {
			t.Fatalf("unexpected checked expression result: %v, %v", value, err)
		}
		for _, source := range []string{"arg0 + 1", "1 / arg1"} {
			if _, err := eval(source, math.MaxInt64, 0); !errors.Is(err, wasmfunc.ErrArithmetic) {
				t.Fatalf("expected isolated arithmetic error, got %v", err)
			}
		}
		const guarded = "require(arg0, 12 / arg1)"
		if _, err := eval(guarded, 0, 0); !errors.Is(err, wasmfunc.ErrPrecondition) {
			t.Fatalf("expected isolated precondition failure before division, got %v", err)
		}
		if _, err := eval(guarded, 1, 0); !errors.Is(err, wasmfunc.ErrArithmetic) {
			t.Fatalf("expected isolated arithmetic failure after guard, got %v", err)
		}
		if got, err := eval(guarded, 1, 3); err != nil || got.Value != "4" {
			t.Fatalf("unexpected result after successful guard: %v, %v", got, err)
		}
		if _, err := eval("private_test_token()"); err == nil || errors.Is(err, wasmfunc.ErrArithmetic) ||
			strings.Contains(err.Error(), "private_test_token") {
			t.Fatal("invalid source must give an opaque non-arithmetic error")
		}
		cmd := exec.Command(exe, wasmfunc.Child)
		cmd.Stdin = strings.NewReader(`{"module":"AGFzbQEAAAA=","expression":"1","args":[],"timeout":1000000000}`)
		if _, err := cmd.Output(); err == nil {
			t.Fatal("child accepted a job containing both executable representations")
		}
	})
}
