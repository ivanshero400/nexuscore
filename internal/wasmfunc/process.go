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
)

const (
	MaxModule = 512 << 10
	MaxArgs   = 8
	MaxTime   = 2 * time.Second
	Child     = "__isolated_worker"
)

type Job struct {
	Module  []byte        `json:"module"`
	Args    []int64       `json:"args"`
	Timeout time.Duration `json:"timeout"`
}
type request struct {
	Args []string `json:"args"`
}

func ParseArgs(raw []byte) ([]int64, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var req request
	if err := dec.Decode(&req); err != nil || req.Args == nil || len(req.Args) > MaxArgs || dec.Decode(&struct{}{}) != io.EOF {
		return nil, errors.New("expected one JSON object with up to eight signed decimal string arguments")
	}
	result := make([]int64, len(req.Args))
	for i, s := range req.Args {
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
		default:
			return errors.New("module profile forbids this section")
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
	if !filepath.IsAbs(exe) || j.Timeout <= 0 || j.Timeout > MaxTime || len(j.Args) > MaxArgs || len(j.Module) > MaxModule {
		return result, errors.New("invalid worker configuration")
	}
	payload, err := json.Marshal(j)
	if err != nil {
		return result, err
	}
	ctx, cancel := context.WithTimeout(ctx, j.Timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, exe, Child)
	cmd.Env = []string{"GOMAXPROCS=1", "GOMEMLIMIT=64MiB"}
	cmd.Stdin = bytes.NewReader(payload)
	var out output
	cmd.Stdout = &out
	if err := cmd.Run(); err != nil {
		if ctx.Err() != nil {
			return result, ctx.Err()
		}
		return result, errors.New("worker rejected the module, arguments or resource usage")
	}
	if err := json.Unmarshal(out.buf.Bytes(), &result); err != nil {
		return result, errors.New("invalid worker response")
	}
	if _, err := strconv.ParseInt(result.Value, 10, 64); err != nil {
		return result, errors.New("invalid worker result")
	}
	return result, nil
}
