package store

import (
	"context"
	"database/sql"
	_ "embed"
)

//go:embed migrations/files.sql
var fileMigration string

//go:embed migrations/jobs.sql
var jobMigration string

//go:embed migrations/payments.sql
var paymentMigration string

//go:embed migrations/notifications.sql
var notificationMigration string

// The administrative project connection installs bounded file and queue stores.
func applyServiceMigrations(ctx context.Context, tx *sql.Tx, id string) error {
	if !validID.MatchString(id) {
		return sql.ErrNoRows
	}
	if _, err := tx.ExecContext(ctx, writeFenceMigration); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "GRANT SELECT ON nexus.write_fence TO nr_"+id); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "GRANT SELECT ON nexus.write_fence,nexus.write_fence_revisions TO nm_"+id); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, approvalMigration); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "REVOKE SELECT,UPDATE(consumed_at) ON nexus.removal_approvals FROM nm_"+id+"; GRANT EXECUTE ON FUNCTION nexus.consume_removal_approval(text,text,text,integer,text,text,text) TO nm_"+id); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, cacheMigration); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "GRANT SELECT,INSERT,UPDATE,DELETE ON nexus.cache_entries TO nr_"+id); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, notificationMigration); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "GRANT SELECT,INSERT,UPDATE(read_at),DELETE ON nexus.notifications TO nr_"+id); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, fileMigration); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, paymentMigration); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "GRANT SELECT,INSERT ON nexus.payment_receipts TO nr_"+id); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, jobMigration); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "GRANT SELECT,INSERT,DELETE ON nexus.files TO nr_"+id); err != nil {
		return err
	}
	_, err := tx.ExecContext(ctx, "GRANT SELECT,INSERT,UPDATE,DELETE ON nexus.jobs TO nr_"+id)
	return err
}

// BeginFiles also upgrades older projects on first use. The transaction lock
// serializes upgrades across processes; DDL and the runtime grant commit together.
func (s *Store) BeginFiles(ctx context.Context, id string) (*sql.Tx, error) {
	return s.beginModule(ctx, id, "nexus.files")
}

func (s *Store) BeginNotifications(ctx context.Context, id string) (*sql.Tx, error) {
	return s.beginModule(ctx, id, "nexus.notifications")
}
func (s *Store) BeginPayments(ctx context.Context, id string) (*sql.Tx, error) {
	return s.beginModule(ctx, id, "nexus.payment_receipts")
}

func (s *Store) BeginJobs(ctx context.Context, id string) (*sql.Tx, error) {
	return s.beginModule(ctx, id, "nexus.jobs")
}

func (s *Store) beginModule(ctx context.Context, id, relation string) (*sql.Tx, error) {
	t, err := s.Begin(ctx, id, false)
	if err != nil {
		return nil, err
	}
	var available bool
	if err = t.QueryRowContext(ctx, "SELECT to_regclass($1) IS NOT NULL", relation).Scan(&available); err != nil {
		t.Rollback()
		return nil, err
	}
	if available {
		return t, nil
	}
	if err = t.Rollback(); err != nil {
		return nil, err
	}
	admin := s.projectAdmin(id)
	defer admin.Close()
	tx, err := admin.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, "SET LOCAL lock_timeout='5s'; SET LOCAL statement_timeout='8s'; SELECT pg_advisory_xact_lock(6819342209)"); err != nil {
		return nil, err
	}
	if err = applyServiceMigrations(ctx, tx, id); err != nil {
		return nil, err
	}
	if err = tx.Commit(); err != nil {
		return nil, err
	}
	return s.Begin(ctx, id, false)
}
