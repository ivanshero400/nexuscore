package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"

	"github.com/tetratelabs/wazero"
	"github.com/tetratelabs/wazero/api"

	"nexuscore/internal/wasmfunc"
)

func newRuntime(ctx context.Context) wazero.Runtime {
	cfg := wazero.NewRuntimeConfigInterpreter().WithCoreFeatures(api.CoreFeaturesV1).WithMemoryLimitPages(maxPages).WithCloseOnContextDone(true)
	return wazero.NewRuntimeWithConfig(ctx, cfg)
}

func compileScalar(ctx context.Context, r wazero.Runtime, bytecode []byte, arity int) (wazero.CompiledModule, error) {
	if err := wasmfunc.CheckSections(bytecode); err != nil {
		if errors.Is(err, wasmfunc.ErrCapabilityDenied) {
			return nil, err
		}
		return nil, wasmfunc.ErrInvalidModule
	}
	module, err := r.CompileModule(ctx, bytecode)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, wasmfunc.ErrInvalidModule
	}
	fn := module.ExportedFunctions()["run"]
	if fn == nil || len(fn.ParamTypes()) != arity || len(fn.ResultTypes()) != 1 || fn.ResultTypes()[0] != api.ValueTypeI64 {
		return nil, wasmfunc.ErrABIMismatch
	}
	for _, p := range fn.ParamTypes() {
		if p != api.ValueTypeI64 {
			return nil, wasmfunc.ErrABIMismatch
		}
	}
	return module, nil
}

func runValidation() error {
	raw, err := readIsolatedRequest()
	if err != nil {
		return err
	}
	var req wasmfunc.ValidationRequest
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err = dec.Decode(&req); err != nil || dec.Decode(new(any)) != io.EOF {
		return wasmfunc.ErrUnavailable
	}
	if err = req.Check(); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), req.Deadline)
	defer cancel()
	r := newRuntime(ctx)
	defer r.Close(ctx)
	if _, err = compileScalar(ctx, r, req.Bytecode, req.Arity); err != nil {
		return err
	}
	_, err = io.WriteString(os.Stdout, wasmfunc.ValidationAcknowledgement)
	return err
}
