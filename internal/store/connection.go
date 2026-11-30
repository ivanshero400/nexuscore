package store

import (
	"context"
	"database/sql/driver"
	"errors"
	"io"
	"net"
	"syscall"

	"github.com/jackc/pgx/v5/pgconn"
)

var ErrDatabaseUnavailable = errors.New("database unavailable")

func lostConnection(err error) bool {
	return errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) ||
		errors.Is(err, driver.ErrBadConn) || errors.Is(err, pgconn.ErrConnClosed) ||
		errors.Is(err, net.ErrClosed) || errors.Is(err, syscall.ECONNRESET) || errors.Is(err, syscall.EPIPE)
}

func unavailable(err error) bool {
	var pg *pgconn.PgError
	if errors.As(err, &pg) {
		switch pg.Code {
		case "08001", "08003", "08006", "57P01", "57P02", "57P03":
			return true
		}
		return false
	}
	var connect *pgconn.ConnectError
	var network *net.OpError
	return lostConnection(err) || (errors.As(err, &connect) && errors.As(connect, &network))
}

// Use only for a read or transaction setup. Never replay application work or Commit.
func retryStaleConnection[T any](ctx context.Context, operation func() (T, error)) (T, error) {
	value, err := operation()
	if err == nil {
		return value, nil
	}
	var connect *pgconn.ConnectError
	if ctx.Err() == nil && !errors.As(err, &connect) && lostConnection(err) {
		value, err = operation()
	}
	if err != nil && ctx.Err() == nil && unavailable(err) {
		return value, ErrDatabaseUnavailable
	}
	return value, err
}
