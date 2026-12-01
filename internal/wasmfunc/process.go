// Package wasmfunc defines the scalar ABI shared by the API and its isolated worker.
// It contains no Wasm runtime. Guest execution belongs to cmd/nexus-worker.
package wasmfunc

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"os/exec"
	"path/filepath"
	"strconv"
	"time"

	"nexuscore/internal/formula"
)

const (
	MaxModule = 512 << 10
	MaxArgs   = 8
	MaxTime   = 2 * time.Second
	Child     = "__isolated_worker"
	// ArithmeticExit is reserved for a checked arithmetic fault in an expression job.
	ArithmeticExit = 65
	// PreconditionExit represents a failed require guard in an expression job.
	PreconditionExit = 66
	// UnavailableExit means the worker could not establish its required isolation.
	UnavailableExit = 69
)

var ErrArithmetic = errors.New("function arithmetic failed")
var ErrPrecondition = errors.New("function precondition failed")
var ErrUnavailable = errors.New("isolated worker unavailable")
var ErrCapabilityDenied = errors.New("module profile forbids this section")

type Job struct {
	Module     []byte        `json:"module,omitempty"`
	Expression string        `json:"expression,omitempty"`
	Args       []int64       `json:"args"`
	Timeout    time.Duration `json:"timeout"`
}

// CheckPayload bounds both ends of the subprocess protocol before execution.
func (j Job) CheckPayload() error {
	if len(j.Args) > MaxArgs {
		return errors.New("too many worker arguments")
	}
	if j.Expression != "" {
		if j.Module != nil || len(j.Expression) > formula.MaxSourceBytes {
			return errors.New("expected a single bounded expression")
		}
	} else if len(j.Module) == 0 || len(j.Module) > MaxModule {
		return errors.New("expected a bounded wasm module")
	}
	return nil
}

func ParseArgs(raw []byte) ([]int64, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	// A struct decoder folds field names and silently replaces duplicate values.
	expect := func(want json.Token) bool {
		token, err := dec.Token()
		return err == nil && token == want
	}
	var args []string
	if !expect(json.Delim('{')) || !expect("args") ||
		dec.Decode(&args) != nil || args == nil || len(args) > MaxArgs ||
		!expect(json.Delim('}')) || dec.Decode(&struct{}{}) != io.EOF {
		return nil, errors.New("expected one JSON object with up to eight signed decimal string arguments")
	}
	result := make([]int64, len(args))
	for i, s := range args {
		n, err := strconv.ParseInt(s, 10, 64)
		if err != nil {
			return nil, errors.New("arguments must be 64-bit signed integer strings")
		}
		result[i] = n
	}
	return result, nil
}

// CheckSections narrows the accepted module profile before wazero validates the
// complete module. Tables and start sections are unnecessary for the scalar ABI.
func CheckSections(module []byte) error {
	if len(module) < 8 || len(module) > MaxModule || !bytes.Equal(module[:8], []byte{'\x00', 'a', 's', 'm', 1, 0, 0, 0}) {
		return errors.New("invalid wasm header or size")
	}
	for rest := module[8:]; len(rest) > 0; {
		id := rest[0]
		n, used := binary.Uvarint(rest[1:])
		if used <= 0 || used > 5 || n > uint64(len(rest)-1-used) {
			return errors.New("invalid section length")
		}
		switch id {
		case 0, 1, 3, 5, 6, 7, 10, 11:
		case 2, 4, 8, 9:
			// Imports, tables, start functions and element segments are outside the scalar ABI.
			return ErrCapabilityDenied
		default:
			return errors.New("unsupported wasm section")
		}
		rest = rest[1+used+int(n):]
	}
	return nil
}

type Result struct {
	Value string `json:"result"`
}
type output struct{ buf bytes.Buffer }

func (b *output) Write(p []byte) (int, error) {
	if b.buf.Len()+len(p) > 256 {
		return 0, errors.New("worker output exceeds limit")
	}
	return b.buf.Write(p)
}
func Invoke(ctx context.Context, exe string, j Job) (Result, error) {
	var result Result
	if !filepath.IsAbs(exe) || j.Timeout <= 0 || j.Timeout > MaxTime {
		return result, errors.New("invalid worker configuration")
	}
	if err := j.CheckPayload(); err != nil {
		return result, err
	}
	payload, err := json.Marshal(j)
	if err != nil {
		return result, err
	}
	raw, err := workerRequest(ctx, exe, Child, j.Timeout, payload)
	if err != nil {
		if errors.Is(err, ErrUnavailable) || errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
			return result, err
		}
		var failure *exec.ExitError
		if j.Expression != "" && errors.As(err, &failure) {
			switch failure.ExitCode() {
			case ArithmeticExit:
				return result, ErrArithmetic
			case PreconditionExit:
				return result, ErrPrecondition
			}
		}
		return result, errors.New("worker rejected the module, arguments or resource usage")
	}
	if err := json.Unmarshal(raw, &result); err != nil {
		return result, errors.New("invalid worker response")
	}
	if _, err := strconv.ParseInt(result.Value, 10, 64); err != nil {
		return result, errors.New("invalid worker result")
	}
	return result, nil
}

// workerRequest runs a single bounded child protocol. Only its caller maps
// protocol-specific exit codes or interprets stdout.
func workerRequest(ctx context.Context, exe, selector string, timeout time.Duration, payload []byte) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, exe, selector)
	cmd.Env = []string{"GOMAXPROCS=1", "GOMEMLIMIT=64MiB"}
	cmd.Stdin = bytes.NewReader(payload)
	var out output
	cmd.Stdout = &out
	releaseThread := bindWorkerLifetime(cmd)
	defer releaseThread()
	if err := cmd.Start(); err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, ErrUnavailable
	}
	if err := cmd.Wait(); err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		var failure *exec.ExitError
		if errors.As(err, &failure) && (failure.ExitCode() == UnavailableExit || workerInterrupted(failure.ProcessState)) {
			return nil, ErrUnavailable
		}
		return nil, err
	}
	return out.buf.Bytes(), nil
}
