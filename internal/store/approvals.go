package store

import (
	"context"
	"database/sql"
	_ "embed"
)

//go:embed migrations/removals.sql
var approvalMigration string

// WithApproval opens a short operator-owned transaction. The application
// and schema-migration roles cannot insert or extend a removal authorization.
func (s *Store) WithApproval(ctx context.Context, id string, fn func(*sql.Tx) error) error {
	return s.withLockedProject(ctx, id, fn)
}

func (s *Store) requireActiveProject(ctx context.Context, id string) error {
	if !validID.MatchString(id) {
		return sql.ErrNoRows
	}
	var active bool
	if err := s.Control.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM nexus_control.projects WHERE id=$1 AND status='active')", id).Scan(&active); err != nil {
		return err
	}
	if !active {
		return sql.ErrNoRows
	}
	return nil
}

func (s *Store) withLockedProject(ctx context.Context, id string, fn func(*sql.Tx) error) error {
	if err := s.requireActiveProject(ctx, id); err != nil {
		return err
	}
	db := s.projectAdmin(id)
	defer db.Close()
	t, err := db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer t.Rollback()
	if _, err = t.ExecContext(ctx, "SET LOCAL lock_timeout='5s'; SET LOCAL statement_timeout='8s'; SELECT pg_advisory_xact_lock(691142)"); err != nil {
		return err
	}
	if err = fn(t); err != nil {
		return err
	}
	return t.Commit()
}
