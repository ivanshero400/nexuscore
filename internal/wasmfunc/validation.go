package wasmfunc

import (
	"context"
	"encoding/json"
	"errors"
	"os/exec"
	"path/filepath"
	"time"
)

const (
	// An older binary treats this selector as an unknown CLI flag. The
	// validation request also contains none of the executable Job wire fields.
	ValidationChild           = "--validate-module-v1"
	ValidationAcknowledgement = "nexuscore.validate-module.v1 ok\n"
	ABIMismatchExit           = 67
	InvalidModuleExit         = 68
	CapabilityDeniedExit      = 70
	ValidationTimeoutExit     = 71
)

var ErrABIMismatch = errors.New("expected an exported run(i64...) returning i64")
var ErrInvalidModule = errors.New("invalid or oversized WebAssembly module")

type ValidationRequest struct {
	Bytecode []byte        `json:"bytecode"`
	Arity    int           `json:"arity"`
	Deadline time.Duration `json:"deadline"`
}

func (v ValidationRequest) Check() error {
	if len(v.Bytecode) == 0 || len(v.Bytecode) > MaxModule {
		return ErrInvalidModule
	}
	if v.Arity < 0 || v.Arity > MaxArgs {
		return ErrABIMismatch
	}
	if v.Deadline <= 0 || v.Deadline > MaxTime {
		return ErrUnavailable
	}
	return nil
}

// ValidateModule asks a compatible isolated worker to compile bytecode and check
// the scalar ABI. It never instantiates a module, supplies guest arguments, or
// falls back to invocation when the worker is missing or incompatible.
func ValidateModule(ctx context.Context, exe string, module []byte, arity int, timeout time.Duration) error {
	if !filepath.IsAbs(exe) {
		return ErrUnavailable
	}
	req := ValidationRequest{Bytecode: module, Arity: arity, Deadline: timeout}
	if err := req.Check(); err != nil {
		return err
	}
	payload, err := json.Marshal(req)
	if err != nil {
		return err
	}
	reply, err := workerRequest(ctx, exe, ValidationChild, timeout, payload)
	if err == nil {
		if string(reply) != ValidationAcknowledgement {
			return ErrUnavailable
		}
		return nil
	}
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return err
	}
	var failure *exec.ExitError
	if errors.As(err, &failure) {
		switch failure.ExitCode() {
		case ABIMismatchExit:
			return ErrABIMismatch
		case InvalidModuleExit:
			return ErrInvalidModule
		case CapabilityDeniedExit:
			return ErrCapabilityDenied
		case ValidationTimeoutExit:
			return context.DeadlineExceeded
		}
	}
	return ErrUnavailable
}
