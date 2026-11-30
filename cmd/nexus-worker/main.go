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
	"github.com/tetratelabs/wazero/api"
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
	if err := wasmfunc.CheckSections(j.Module); err != nil {
		return 0, err
	}
	config := wazero.NewRuntimeConfigInterpreter().WithCoreFeatures(api.CoreFeaturesV1).WithMemoryLimitPages(maxPages).WithCloseOnContextDone(true)
	r := wazero.NewRuntimeWithConfig(ctx, config)
	defer r.Close(ctx)
	module, err := r.CompileModule(ctx, j.Module)
	if err != nil {
		return 0, errors.New("invalid or oversized module")
	}
	fn := module.ExportedFunctions()["run"]
	if fn == nil || len(fn.ParamTypes()) != len(j.Args) || len(fn.ResultTypes()) != 1 || fn.ResultTypes()[0] != api.ValueTypeI64 {
		return 0, errors.New("expected run(i64...) returning i64")
	}
	for _, p := range fn.ParamTypes() {
		if p != api.ValueTypeI64 {
			return 0, errors.New("run parameters must be i64")
		}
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
func runChild() error {
	if err := childLimits(); err != nil {
		return wasmfunc.ErrUnavailable
	}
	raw, err := limited(os.Stdin, 2*wasmfunc.MaxModule)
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
