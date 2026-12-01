package store

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"errors"
	"fmt"
	"time"

	"nexuscore/internal/identity"
)

var ErrProvisionBusy = errors.New("another project provisioning operation is active")

// Hold the allocator lock on a dedicated transaction across CREATE DATABASE
// statements, which PostgreSQL requires to run outside a transaction.
func (s *Store) allocator(ctx context.Context) (*sql.Tx, error) {
	t, e := s.Control.BeginTx(ctx, nil)
	if e != nil {
		return nil, e
	}
	var ok bool
	if e = t.QueryRowContext(ctx, "SELECT pg_try_advisory_xact_lock(6819342250)").Scan(&ok); e != nil || !ok {
		t.Rollback()
		if e == nil {
			e = ErrProvisionBusy
		}
		return nil, e
	}
	return t, nil
}
func (s *Store) maintain(ctx context.Context) error {
	rows, e := s.Control.QueryContext(ctx, "SELECT id,status FROM nexus_control.projects")
	if e != nil {
		return e
	}
	type entry struct{ id, status string }
	list := []entry{}
	for rows.Next() {
		var x entry
		if e = rows.Scan(&x.id, &x.status); e != nil {
			rows.Close()
			return e
		}
		list = append(list, x)
	}
	e = rows.Err()
	rows.Close()
	if e != nil {
		return e
	}
	for _, x := range list {
		if !validID.MatchString(x.id) {
			return errors.New("invalid project in control database")
		}
		if x.status == "provisioning" {
			lock, e := s.allocator(ctx)
			if errors.Is(e, ErrProvisionBusy) {
				continue
			}
			if e != nil {
				return e
			}
			s.cleanup(ctx, x.id)
			lock.Rollback()
			continue
		}
		if e = s.upgrade(ctx, x.id); e != nil {
			return fmt.Errorf("upgrade project %s: %w", x.id, e)
		}
	}
	return nil
}
func (s *Store) upgrade(ctx context.Context, id string) error {
	admin := s.projectAdmin(id)
	defer admin.Close()
	t, e := admin.BeginTx(ctx, nil)
	if e != nil {
		return e
	}
	defer t.Rollback()
	if _, e = t.ExecContext(ctx, "SET LOCAL lock_timeout='5s'; SELECT pg_advisory_xact_lock(6819342209); CREATE TABLE IF NOT EXISTS nexus.platform_migrations (id text PRIMARY KEY, installed_at timestamptz NOT NULL DEFAULT now())"); e != nil {
		return e
	}
	version := fmt.Sprintf("%x", sha256.Sum256([]byte("nexus-platform-v1/"+identity.MigrationSQL+identity.Grants("runtime", "migrator")+fileMigration+eventsSQL+jobMigration+paymentMigration+notificationMigration+approvalMigration+cacheMigration+writeFenceMigration)))
	var done bool
	if e = t.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM nexus.platform_migrations WHERE id=$1)", version).Scan(&done); e != nil || done {
		return e
	}
	// Project schema migrations are authority-controlled server assets and do not
	// change the frozen customer definition or the signed release sequence.
	role := "nr_" + id
	for _, q := range []string{identity.MigrationSQL, identity.Grants(role, "nm_"+id), eventsSQL, "GRANT SELECT,INSERT,UPDATE ON nexus.schedule_ticks TO " + role, "GRANT SELECT,INSERT ON nexus.events TO " + role, "GRANT USAGE ON SEQUENCE nexus.events_id_seq TO " + role} {
		if _, e = t.ExecContext(ctx, q); e != nil {
			return e
		}
	}
	if e = applyServiceMigrations(ctx, t, id); e != nil {
		return e
	}
	_, e = t.ExecContext(ctx, "INSERT INTO nexus.platform_migrations(id) VALUES($1)", version)
	if e != nil {
		return e
	}
	return t.Commit()
}
func (s *Store) PoolStats(id string) sql.DBStats {
	s.mu.Lock()
	defer s.mu.Unlock()
	if db := s.pools["nr_"+id]; db != nil {
		return db.Stats()
	}
	return sql.DBStats{}
}
func (s *Store) Ping(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	return s.Control.PingContext(ctx)
}
