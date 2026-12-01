package store

import (
	"context"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"errors"
	"math"
	"time"

	"github.com/jackc/pgx/v5/pgconn"
)

//go:embed migrations/write_fence.sql
var writeFenceMigration string

var (
	ErrWriteFenceConflict  = errors.New("write fence generation, state or definition does not match")
	ErrWriteFenceNotFrozen = errors.New("project write fence requires a frozen definition")
	ErrWriteFenceBusy      = errors.New("project write fence transition timed out")
)

type WriteFence struct {
	Active            bool   `json:"active"`
	Generation        int64  `json:"generation"`
	FenceID           string `json:"fence_id"`
	DefinitionVersion int    `json:"definition_version"`
	DefinitionDigest  string `json:"definition_digest"`
}

func (s *Store) ReadWriteFence(ctx context.Context, id string) (WriteFence, error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	if err := s.requireActiveProject(ctx, id); err != nil {
		return WriteFence{}, err
	}
	db, err := s.DB(id, false)
	if err != nil {
		return WriteFence{}, err
	}
	var f WriteFence
	err = s.withInstalledWriteFence(ctx, id, func() error {
		result, err := retryStaleConnection(ctx, func() (WriteFence, error) {
			var row WriteFence
			err := db.QueryRowContext(ctx, "SELECT active,generation,fence_id,definition_version,definition_digest FROM nexus.write_fence WHERE singleton").
				Scan(&row.Active, &row.Generation, &row.FenceID, &row.DefinitionVersion, &row.DefinitionDigest)
			return row, err
		})
		f = result
		return err
	})
	return f, err
}

// A peer running an older release can provision a new database after this
// process's startup migration pass. Only retry a definite undefined-table
// failure, after its transaction has rolled back and the upgrade has committed.
func (s *Store) withInstalledWriteFence(ctx context.Context, id string, operation func() error) error {
	err := operation()
	var pg *pgconn.PgError
	if !errors.As(err, &pg) || pg.Code != "42P01" {
		return err
	}
	if err := s.upgrade(ctx, id); err != nil {
		return err
	}
	return operation()
}

// SetWriteFence drains admitted record mutations before changing the database
// guards. A lost reply can be resolved by reading the committed generation.
func (s *Store) SetWriteFence(ctx context.Context, id string, expectedGen int64, active bool, version int, digest, expectedFenceID string) (WriteFence, error) {
	ctx, cancel := context.WithTimeout(ctx, 12*time.Second)
	defer cancel()
	var f WriteFence
	transition := func(tx *sql.Tx) error {
		var mode string
		if err := tx.QueryRowContext(ctx, `SELECT f.active,f.generation,f.fence_id,s.mode,s.version,s.digest
			FROM nexus.write_fence f CROSS JOIN nexus.state s WHERE f.singleton AND s.singleton`).
			Scan(&f.Active, &f.Generation, &f.FenceID, &mode, &f.DefinitionVersion, &f.DefinitionDigest); err != nil {
			return err
		}
		if mode != "production" {
			return ErrWriteFenceNotFrozen
		}
		if f.Generation != expectedGen || f.Generation == math.MaxInt64 || f.Active == active || f.FenceID != expectedFenceID ||
			version <= 0 || version != f.DefinitionVersion || digest != f.DefinitionDigest {
			return ErrWriteFenceConflict
		}
		if _, err := tx.ExecContext(ctx, "SELECT nexus.set_write_fence_triggers($1)", active); err != nil {
			return err
		}
		// A restored source can reach the same generation on a separate timeline.
		// Bind release and capture to this particular acquisition as well.
		f.FenceID = ""
		if active {
			f.FenceID = hex.EncodeToString(Random(16))
		}
		if err := tx.QueryRowContext(ctx, `UPDATE nexus.write_fence
			SET active=$1,generation=generation+1,definition_version=$2,definition_digest=$3,fence_id=$4
			WHERE singleton RETURNING active,generation`, active, version, digest, f.FenceID).Scan(&f.Active, &f.Generation); err != nil {
			return err
		}
		event := "write_fence.released"
		if active {
			event = "write_fence.acquired"
		}
		_, err := tx.ExecContext(ctx, "INSERT INTO nexus.audit(event) VALUES($1)", event)
		return err
	}
	err := s.withInstalledWriteFence(ctx, id, func() error {
		return s.withLockedProject(ctx, id, transition)
	})
	if err != nil {
		var pg *pgconn.PgError
		if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &pg) && (pg.Code == "55P03" || pg.Code == "57014")) {
			return WriteFence{}, ErrWriteFenceBusy
		}
		return WriteFence{}, err
	}
	return f, nil
}
