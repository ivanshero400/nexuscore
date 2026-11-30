//go:build unix

package wasmfunc

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestInvokeWorkerExitClassification(t *testing.T) {
	dir := t.TempDir()
	for _, tc := range []struct {
		name, command string
		mode          os.FileMode
		want          error
	}{
		{"nonexecutable", "exit 0", 0600, ErrUnavailable},
		{"setup failure", fmt.Sprintf("exit %d", UnavailableExit), 0700, ErrUnavailable},
		{"terminated", `kill -TERM "$$"`, 0700, ErrUnavailable},
		{"killed", `kill -KILL "$$"`, 0700, ErrUnavailable},
		{"ordinary guest failure", "exit 1", 0700, nil},
		{"guest or runtime trap", `kill -USR1 "$$"`, 0700, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(dir, tc.name)
			if err := os.WriteFile(path, []byte("#!/bin/sh\n"+tc.command+"\n"), tc.mode); err != nil {
				t.Fatal(err)
			}
			for _, job := range []Job{{Expression: "1", Timeout: time.Second}, {Module: []byte{1}, Timeout: time.Second}} {
				_, err := Invoke(context.Background(), path, job)
				if tc.want != nil {
					if !errors.Is(err, tc.want) {
						t.Fatalf("expected %v, got %v", tc.want, err)
					}
				} else if err == nil || errors.Is(err, ErrUnavailable) || errors.Is(err, context.DeadlineExceeded) {
					t.Fatalf("expected ordinary rejection, got %v", err)
				}
			}
		})
	}
	t.Run("supervisor deadline", func(t *testing.T) {
		path := filepath.Join(dir, "waiting-worker")
		if err := os.WriteFile(path, []byte("#!/bin/sh\nexec /bin/sleep 5\n"), 0700); err != nil {
			t.Fatal(err)
		}
		_, err := Invoke(context.Background(), path, Job{Expression: "1", Timeout: 50 * time.Millisecond})
		if !errors.Is(err, context.DeadlineExceeded) || errors.Is(err, ErrUnavailable) {
			t.Fatalf("deadline kill must report timeout, got %v", err)
		}
	})
}
