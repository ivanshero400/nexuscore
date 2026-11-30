package store

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"syscall"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
)

func TestRetryStaleConnection(t *testing.T) {
	ordinary := errors.New("invalid record")
	stale := fmt.Errorf("read from pooled connection: %w", io.EOF)
	for _, tc := range []struct {
		name     string
		attempts []error
		wantErr  error
	}{
		{"healthy first read", []error{nil}, nil},
		{"retry stale read", []error{stale, nil}, nil},
		{"retry stale setup", []error{pgconn.ErrConnClosed, nil}, nil},
		{"two stale connections", []error{stale, io.ErrUnexpectedEOF}, ErrDatabaseUnavailable},
		{"ordinary error is untouched", []error{ordinary}, ordinary},
		{"ordinary error on retry is untouched", []error{stale, ordinary}, ordinary},
	} {
		t.Run(tc.name, func(t *testing.T) {
			calls := 0
			value, err := retryStaleConnection(context.Background(), func() (int, error) {
				if calls == len(tc.attempts) {
					t.Fatal("operation retried unexpectedly")
				}
				calls++
				return calls, tc.attempts[calls-1]
			})
			if calls != len(tc.attempts) || value != calls || err != tc.wantErr {
				t.Fatalf("got calls=%d result=%d error=%v; want calls/result=%d error=%v", calls, value, err, len(tc.attempts), tc.wantErr)
			}
		})
	}
}

func TestRetryStaleConnectionCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	calls := 0
	var original error
	_, err := retryStaleConnection(ctx, func() (int, error) {
		calls++
		cancel()
		// A driver may report both the cancelled read and the closed socket.
		original = errors.Join(ctx.Err(), io.EOF)
		return 0, original
	})
	if calls != 1 || err != original || !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled read: calls=%d err=%v", calls, err)
	}
}

func TestUnavailableSQLState(t *testing.T) {
	for _, tc := range []struct {
		code string
		want bool
	}{
		{"08001", true}, {"08003", true}, {"08006", true},
		{"57P01", true}, {"57P02", true}, {"57P03", true},
		{"28P01", false}, {"23505", false}, {"23503", false},
	} {
		t.Run(tc.code, func(t *testing.T) {
			source := fmt.Errorf("database operation: %w", &pgconn.PgError{Code: tc.code})
			if got := unavailable(source); got != tc.want {
				t.Fatalf("unavailable=%t; want %t", got, tc.want)
			}
			calls := 0
			_, err := retryStaleConnection(context.Background(), func() (int, error) { calls++; return 0, source })
			wantErr := error(source)
			if tc.want {
				wantErr = ErrDatabaseUnavailable
			}
			if calls != 1 || err != wantErr {
				t.Fatalf("got calls=%d err=%v; want one attempt and %v", calls, err, wantErr)
			}
		})
	}
}

func TestUnavailableFreshConnectionFailure(t *testing.T) {
	// Construct ConnectError through pgconn so its private cause chain reflects
	// the driver. No socket is opened by the injected dial function.
	cfg, err := pgconn.ParseConfig("host=127.0.0.1 dbname=test user=test sslmode=disable")
	if err != nil {
		t.Fatal(err)
	}
	cfg.DialFunc = func(context.Context, string, string) (net.Conn, error) {
		return nil, &net.OpError{Op: "dial", Net: "tcp", Err: syscall.ECONNRESET}
	}
	_, source := pgconn.ConnectConfig(context.Background(), cfg)
	var connect *pgconn.ConnectError
	if !errors.As(source, &connect) || !unavailable(source) {
		t.Fatal("fresh connection failure was not classified as unavailable")
	}
	calls := 0
	_, err = retryStaleConnection(context.Background(), func() (int, error) { calls++; return 0, source })
	if calls != 1 || err != ErrDatabaseUnavailable {
		t.Fatalf("fresh connection failure: calls=%d err=%v", calls, err)
	}
}
