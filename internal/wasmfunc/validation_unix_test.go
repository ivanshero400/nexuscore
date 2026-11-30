//go:build unix

package wasmfunc

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestValidationNeverSendsExecutableJob(t *testing.T) {
	old := filepath.Join(t.TempDir(), "old-worker")
	// An invocation-only worker treats an unknown command line as a usage
	// error. Capture the input as well in case a launcher ever strips flags.
	const script = `#!/bin/sh
if [ "$1" = "__isolated_worker" ]; then
    touch "$0.invoked"
fi
/bin/cat > "$0.request"
exit 2
`
	if err := os.WriteFile(old, []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	module := []byte{0, 'a', 's', 'm', 1, 0, 0, 0}
	err := ValidateModule(context.Background(), old, module, 0, time.Second)
	if !errors.Is(err, ErrUnavailable) {
		t.Fatalf("legacy worker refusal: %v", err)
	}
	if _, err := os.Stat(old + ".invoked"); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("validation used invocation selector")
	}
	input, err := os.ReadFile(old + ".request")
	if err != nil {
		t.Fatal(err)
	}
	var legacy Job
	if err = json.Unmarshal(input, &legacy); err != nil {
		t.Fatal(err)
	}
	if legacy.Module != nil || legacy.Expression != "" || legacy.Timeout != 0 || legacy.CheckPayload() == nil {
		t.Fatal("legacy invocation decoder accepted preflight input")
	}
}

func TestValidationSupervisorFailures(t *testing.T) {
	module := []byte{0, 'a', 's', 'm', 1, 0, 0, 0}
	for _, tc := range []struct {
		name, command string
		budget        time.Duration
		want          error
	}{
		{"invocation reply", `printf '{"result":"0"}\n'`, time.Second, ErrUnavailable},
		{"oversize reply", `printf '%0300d' 0`, time.Second, ErrUnavailable},
		{"terminated", `kill -TERM "$$"`, time.Second, ErrUnavailable},
		{"deadline", `exec /bin/sleep 3`, 50 * time.Millisecond, context.DeadlineExceeded},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "worker")
			if err := os.WriteFile(path, []byte("#!/bin/sh\n"+tc.command+"\n"), 0700); err != nil {
				t.Fatal(err)
			}
			if err := ValidateModule(context.Background(), path, module, 0, tc.budget); !errors.Is(err, tc.want) {
				t.Fatalf("wanted %v; got %v", tc.want, err)
			}
		})
	}
	missing := filepath.Join(t.TempDir(), "missing")
	if err := ValidateModule(context.Background(), missing, module, 0, time.Second); !errors.Is(err, ErrUnavailable) {
		t.Fatal(err)
	}
	if err := ValidateModule(context.Background(), missing, make([]byte, MaxModule+1), 0, time.Second); !errors.Is(err, ErrInvalidModule) {
		t.Fatal(err)
	}
	if err := ValidateModule(context.Background(), missing, module, MaxArgs+1, time.Second); !errors.Is(err, ErrABIMismatch) {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := ValidateModule(ctx, missing, module, 0, time.Second); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}
