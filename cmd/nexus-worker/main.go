// Command nexus-worker is a one-shot, offline executor for scalar functions.
package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"strconv"
	"time"

	"github.com/tetratelabs/wazero"
	"nexuscore/internal/formula"
	"nexuscore/internal/wasmfunc"
)

const maxPages = 256

type job = wasmfunc.Job

func limited(r io.Reader, n int64) ([]byte, error) {
	b, err := io.ReadAll(io.LimitReader(r, n+1))
	if err != nil || int64(len(b)) > n {
		return nil, errors.New("input exceeds limit or could not be read")
	}
	return b, nil
}
func evaluate(ctx context.Context, j job) (int64, error) {
	if err := j.CheckPayload(); err != nil {
		return 0, err
	}
	if j.Expression != "" {
		if err := ctx.Err(); err != nil {
			return 0, err
		}
		program, err := formula.Compile(j.Expression, len(j.Args))
		if err != nil {
			return 0, errors.New("invalid worker expression")
		}
		n, err := program.Eval(j.Args)
		if err != nil {
			switch formula.Code(err) {
			case "function_arithmetic":
				return 0, wasmfunc.ErrArithmetic
			case "function_precondition":
				return 0, wasmfunc.ErrPrecondition
			}
			return 0, errors.New("invalid expression arguments")
		}
		return n, nil
	}
	r := newRuntime(ctx)
	defer r.Close(ctx)
	module, err := compileScalar(ctx, r, j.Module, len(j.Args))
	if err != nil {
		return 0, err
	}
	instance, err := r.InstantiateModule(ctx, module, wazero.NewModuleConfig().WithStartFunctions())
	if err != nil {
		return 0, errors.New("module instantiation failed")
	}
	args := make([]uint64, len(j.Args))
	for i, v := range j.Args {
		args[i] = uint64(v)
	}
	result, err := instance.ExportedFunction("run").Call(ctx, args...)
	if err != nil {
		return 0, errors.New("execution trapped or exceeded deadline")
	}
	return int64(result[0]), nil
}
func readIsolatedRequest() ([]byte, error) {
	if err := childLimits(); err != nil {
		return nil, wasmfunc.ErrUnavailable
	}
	return limited(os.Stdin, 2*wasmfunc.MaxModule)
}
func runChild() error {
	raw, err := readIsolatedRequest()
	if err != nil {
		return err
	}
	var j job
	if json.Unmarshal(raw, &j) != nil || j.Timeout <= 0 || j.Timeout > wasmfunc.MaxTime {
		return errors.New("invalid worker job")
	}
	ctx, cancel := context.WithTimeout(context.Background(), j.Timeout)
	defer cancel()
	n, err := evaluate(ctx, j)
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(map[string]string{"result": strconv.FormatInt(n, 10)})
}
func supervise(path, digest string, deadline time.Duration) error {
	if deadline <= 0 || deadline > wasmfunc.MaxTime {
		return errors.New("timeout must be greater than zero and at most 2s")
	}
	trusted, err := hex.DecodeString(digest)
	if err != nil || len(trusted) != sha256.Size {
		return errors.New("provide an approved SHA-256 digest in hex")
	}
	info, err := os.Stat(path)
	if err != nil || !info.Mode().IsRegular() || info.Size() > wasmfunc.MaxModule {
		return errors.New("provide a regular wasm file up to 512 KiB")
	}
	f, err := os.Open(path)
	if err != nil {
		return errors.New("cannot open module")
	}
	defer f.Close()
	module, err := limited(f, wasmfunc.MaxModule)
	if err != nil {
		return err
	}
	sum := sha256.Sum256(module)
	if !bytes.Equal(sum[:], trusted) {
		return errors.New("module digest mismatch")
	}
	raw, err := limited(os.Stdin, 4096)
	if err != nil {
		return err
	}
	args, err := wasmfunc.ParseArgs(raw)
	if err != nil {
		return err
	}
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	result, err := wasmfunc.Invoke(context.Background(), exe, job{Module: module, Args: args, Timeout: deadline})
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(result)
}
func main() {
	var err error
	if len(os.Args) == 2 && os.Args[1] == wasmfunc.Child {
		err = runChild()
		switch {
		case errors.Is(err, wasmfunc.ErrArithmetic):
			os.Exit(wasmfunc.ArithmeticExit)
		case errors.Is(err, wasmfunc.ErrPrecondition):
			os.Exit(wasmfunc.PreconditionExit)
		case errors.Is(err, wasmfunc.ErrUnavailable):
			os.Exit(wasmfunc.UnavailableExit)
		}
	} else if len(os.Args) == 2 && os.Args[1] == wasmfunc.ValidationChild {
		err = runValidation()
		switch {
		case errors.Is(err, wasmfunc.ErrABIMismatch):
			os.Exit(wasmfunc.ABIMismatchExit)
		case errors.Is(err, wasmfunc.ErrInvalidModule):
			os.Exit(wasmfunc.InvalidModuleExit)
		case errors.Is(err, wasmfunc.ErrCapabilityDenied):
			os.Exit(wasmfunc.CapabilityDeniedExit)
		case errors.Is(err, context.DeadlineExceeded):
			os.Exit(wasmfunc.ValidationTimeoutExit)
		case err != nil:
			os.Exit(wasmfunc.UnavailableExit)
		}
	} else {
		path := flag.String("module", "", "path to approved wasm module")
		digest := flag.String("sha256", "", "approved module digest from a trusted source")
		deadline := flag.Duration("timeout", time.Second, "maximum wall time including child startup")
		flag.Parse()
		err = supervise(*path, *digest, *deadline)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
