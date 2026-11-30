package server

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sync"
	"time"

	"nexuscore/internal/store"
	"nexuscore/internal/wasmfunc"
)

// Functions are embedded in the immutable definition snapshot, so an accepted
// release authenticates the actual module bytes as well as their digest.
type Functions map[string]Function
type Function struct {
	Module []byte `json:"module"`
	SHA256 string `json:"sha256"`
	Arity  int    `json:"arity"`
}

var functionName = regexp.MustCompile(`^[a-z][a-z0-9_]{0,47}$`)

func validateFunctions(fns Functions) error {
	if len(fns) > 8 {
		return fail(400, "invalid_functions", "Define up to eight functions per project.")
	}
	size := 0
	for k, f := range fns {
		size += len(f.Module)
		digest := sha256.Sum256(f.Module)
		if !functionName.MatchString(k) || f.Arity < 0 || f.Arity > wasmfunc.MaxArgs || len(f.Module) > 128<<10 || size > 256<<10 || f.SHA256 != hex.EncodeToString(digest[:]) || wasmfunc.CheckSections(f.Module) != nil {
			return fail(400, "invalid_function", "Check the function name, ABI, module size, section profile and SHA-256.")
		}
	}
	return nil
}
func functionChanges(old, next Functions) bool {
	if len(old) != len(next) {
		return true
	}
	for k, f := range old {
		v, ok := next[k]
		if !ok || f.Arity != v.Arity || f.SHA256 != v.SHA256 {
			return true
		}
	}
	return false
}

var runningFunctions = struct {
	sync.Mutex
	projects map[string]bool
}{projects: map[string]bool{}}

func reserveWorker(project string) bool {
	runningFunctions.Lock()
	defer runningFunctions.Unlock()
	if runningFunctions.projects[project] || len(runningFunctions.projects) >= 2 {
		return false
	}
	runningFunctions.projects[project] = true
	return true
}
func releaseWorker(project string) {
	runningFunctions.Lock()
	defer runningFunctions.Unlock()
	delete(runningFunctions.projects, project)
}
func (a *API) functionEndpoint(r *http.Request, c store.Credential) (any, error) {
	name := r.PathValue("name")
	project := r.PathValue("id")
	if !functionName.MatchString(name) {
		return nil, absent
	}
	if c.Role != "editor" && c.Role != "function:"+name {
		return nil, forbidden
	}
	exe := os.Getenv("NEXUS_WORKER_BINARY")
	if !filepath.IsAbs(exe) {
		return nil, fail(503, "worker_disabled", "Configure the isolated worker binary to enable functions.")
	}
	raw, e := io.ReadAll(io.LimitReader(r.Body, 4097))
	if e != nil || len(raw) > 4096 {
		return nil, invalid
	}
	args, e := wasmfunc.ParseArgs(raw)
	if e != nil {
		return nil, fail(400, "invalid_arguments", "Supply up to eight i64 arguments as decimal strings.")
	}
	if !reserveWorker(project) {
		return nil, fail(429, "worker_busy", "The function concurrency limit has been reached.")
	}
	defer releaseWorker(project)
	value, e := a.transaction(r, false, func(t *sql.Tx, s state) (any, error) {
		fn, ok := s.Spec.Functions[name]
		if !ok {
			return nil, absent
		}
		if len(args) != fn.Arity {
			return nil, fail(400, "invalid_arguments", "Argument count does not match the function definition.")
		}
		if e := audit(r.Context(), t, "function.requested "+name); e != nil {
			return nil, e
		}
		return fn, nil
	})
	if e != nil {
		return nil, e
	}
	fn := value.(Function)
	result, e := wasmfunc.Invoke(r.Context(), exe, wasmfunc.Job{Module: fn.Module, Args: args, Timeout: time.Second})
	if errors.Is(e, context.DeadlineExceeded) {
		return nil, fail(422, "function_timeout", "The function exceeded its execution deadline.")
	}
	if e != nil {
		return nil, fail(422, "function_failed", "The isolated worker rejected this call.")
	}
	return result, nil
}
