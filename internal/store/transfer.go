package store

import (
	"context"
	"database/sql"
	"errors"
)

var ErrTransferOccupied = errors.New("project has existing files or identity state")

// ImportProject switches between the existing tenant roles inside one transaction
// so data, schema and files commit together. No tenant role gains new privileges.
// The caller's SQL only runs after the connection has assumed a tenant role.
func (s *Store) ImportProject(ctx context.Context, id string, appData, attachments func(*sql.Tx) error) error {
	if !validID.MatchString(id) {
		return sql.ErrNoRows
	}
	warm, err := s.BeginFiles(ctx, id)
	if err != nil {
		return err
	}
	if err := warm.Rollback(); err != nil {
		return err
	}
	db := s.projectAdmin(id)
	defer db.Close()
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, "SET LOCAL search_path=app; SET LOCAL statement_timeout='8s'; SET LOCAL lock_timeout='5s'; SET LOCAL ROLE nr_"+id); err != nil {
		return err
	}
	// Match the schema compiler's project-wide lock, then prevent file or auth
	// writes between the emptiness check and commit.
	if _, err = tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock(691142); LOCK TABLE nexus.files,nexus.auth_users,nexus.auth_challenges IN SHARE ROW EXCLUSIVE MODE"); err != nil {
		return err
	}
	var occupied bool
	if err = tx.QueryRowContext(ctx, "SELECT EXISTS (SELECT FROM nexus.files) OR EXISTS (SELECT FROM nexus.auth_users) OR EXISTS (SELECT FROM nexus.auth_challenges)").Scan(&occupied); err != nil {
		return err
	}
	if occupied {
		return ErrTransferOccupied
	}
	if _, err = tx.ExecContext(ctx, "SET LOCAL ROLE nm_"+id); err != nil {
		return err
	}
	if err = appData(tx); err != nil {
		return err
	}
	if _, err = tx.ExecContext(ctx, "SET LOCAL ROLE nr_"+id); err != nil {
		return err
	}
	if err = attachments(tx); err != nil {
		return err
	}
	return tx.Commit()
}
