package server

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"io"
	"maps"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"sync"
	"time"

	"nexuscore/internal/formula"
	"nexuscore/internal/store"
	"nexuscore/internal/wasmfunc"
)

// Functions are embedded in the immutable definition snapshot, so an accepted
// release authenticates the actual module bytes as well as their digest.
type Functions map[string]Function
type Function struct {
	Module     []byte `json:"module,omitempty"`
	SHA256     string `json:"sha256,omitempty"`
	Arity      int    `json:"arity"`
	Expression string `json:"expression,omitempty"`
}

var functionName = regexp.MustCompile(`^[a-z][a-z0-9_]{0,47}$`)
var errFunctionCanceled = errors.New("request canceled during function invocation")

func validateFunctions(fns Functions) error {
	if len(fns) > 8 {
		return fail(400, "invalid_functions", "Define up to eight functions per project.")
	}
	size := 0
	for k, f := range fns {
		if !functionName.MatchString(k) || f.Arity < 0 || f.Arity > wasmfunc.MaxArgs {
			return fail(400, "invalid_function", "Invalid function name or argument count.")
		}
		if f.Expression != "" {
			if f.Module != nil || f.SHA256 != "" {
				return fail(400, "function_conflict", "Conflicting function implementations.")
			}
			if _, err := formula.Compile(f.Expression, f.Arity); err != nil {
				return fail(400, formula.Code(err), "Expression rejected by the function policy.")
			}
			continue
		}
		size += len(f.Module)
		digest := sha256.Sum256(f.Module)
		if len(f.Module) > 128<<10 || size > 256<<10 || f.SHA256 != hex.EncodeToString(digest[:]) {
			return fail(400, "invalid_function", "Invalid module size or digest.")
		}
		if err := wasmfunc.CheckSections(f.Module); err != nil {
			if errors.Is(err, wasmfunc.ErrCapabilityDenied) {
				return fail(400, "function_capability_denied", "Module rejected by the function policy.")
			}
			return fail(400, "invalid_function", "Invalid module format.")
		}
	}
	return nil
}

// Validate changed WebAssembly in an isolated process. Unrelated edits to an
// installed definition do not need a worker. On the first freeze, old is nil
// so development definitions created by earlier versions are also checked.
func preflightFunctions(r *http.Request, old, next Functions) error {
	type signature struct {
		digest string
		arity  int
	}
	var pending []Function
	seen := make(map[signature]bool)
	for _, name := range slices.Sorted(maps.Keys(next)) {
		f := next[name]
		if f.Expression != "" {
			continue
		}
		prior, exists := old[name]
		if exists && prior.Expression == "" && prior.SHA256 == f.SHA256 && prior.Arity == f.Arity {
			continue
		}
		key := signature{f.SHA256, f.Arity}
		if !seen[key] {
			seen[key] = true
			pending = append(pending, f)
		}
	}
	if len(pending) == 0 {
		return nil
	}
	exe := os.Getenv("NEXUS_WORKER_BINARY")
	if !filepath.IsAbs(exe) {
		return fail(503, "worker_disabled", "Configure the isolated worker to validate WebAssembly.")
	}
	project := r.PathValue("id")
	if !reserveWorker(project) {
		return fail(429, "worker_busy", "The function concurrency limit has been reached.")
	}
	defer releaseWorker(project)
	ctx, cancel := context.WithTimeout(r.Context(), time.Second)
	defer cancel()
	for _, f := range pending {
		err := wasmfunc.ValidateModule(ctx, exe, f.Module, f.Arity, time.Second)
		switch {
		case err == nil:
		case errors.Is(err, wasmfunc.ErrABIMismatch):
			return fail(400, "function_abi_mismatch", "Export run with the declared number of i64 arguments and one i64 result.")
		case errors.Is(err, wasmfunc.ErrInvalidModule):
			return fail(400, "function_invalid_module", "The module failed WebAssembly validation.")
		case errors.Is(err, wasmfunc.ErrCapabilityDenied):
			return fail(400, "function_capability_denied", "Module rejected by the function policy.")
		case errors.Is(err, context.DeadlineExceeded):
			return fail(503, "function_validation_timeout", "The isolated worker exceeded the validation time budget.")
		case errors.Is(err, context.Canceled):
			return err
		default:
			return fail(503, "worker_unavailable", "The isolated validation worker is unavailable.")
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
		if !ok || f.Arity != v.Arity || f.SHA256 != v.SHA256 || f.Expression != v.Expression {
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

const definitionVersionHeader = "Nexus-Definition-Version"

type functionResponse struct {
	result  wasmfunc.Result
	version int
}

func (v functionResponse) WriteHTTP(w http.ResponseWriter) {
	h := w.Header()
	h.Set(definitionVersionHeader, strconv.Itoa(v.version))
	if exposed := h.Get("Access-Control-Expose-Headers"); exposed != "" {
		h.Set("Access-Control-Expose-Headers", exposed+", "+definitionVersionHeader)
	}
	respond(w, http.StatusOK, v.result)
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
		return nil, fail(400, "invalid_arguments", "Send one JSON object with exactly one lowercase 'args' member containing up to eight signed decimal i64 strings.")
	}
	if !reserveWorker(project) {
		return nil, fail(429, "worker_busy", "The function concurrency limit has been reached.")
	}
	defer releaseWorker(project)
	var version int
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
		version = s.Version
		return fn, nil
	})
	if e != nil {
		return nil, e
	}
	fn := value.(Function)
	result, e := wasmfunc.Invoke(r.Context(), exe, wasmfunc.Job{Module: fn.Module, Expression: fn.Expression, Args: args, Timeout: time.Second})
	if errors.Is(e, context.Canceled) {
		return nil, errFunctionCanceled
	}
	if errors.Is(e, wasmfunc.ErrUnavailable) {
		return nil, fail(503, "worker_unavailable", "The isolated worker is unavailable.")
	}
	if errors.Is(e, wasmfunc.ErrPrecondition) {
		return nil, fail(422, "function_precondition", "Function input did not satisfy a declared condition.")
	}
	if errors.Is(e, wasmfunc.ErrArithmetic) {
		return nil, fail(422, "function_arithmetic", "Arithmetic outside the permitted domain.")
	}
	if errors.Is(e, context.DeadlineExceeded) {
		return nil, fail(422, "function_timeout", "The function exceeded its execution deadline.")
	}
	if e != nil {
		return nil, fail(422, "function_failed", "The isolated worker rejected this call.")
	}
	return functionResponse{result: result, version: version}, nil
}
