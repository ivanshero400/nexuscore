package store

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/stdlib"
)

// Use a separate control database as well as a fresh project so startup
// maintenance and upgrade checks cannot change another test's tenants.
func fenceTestProject(t *testing.T) (*Store, string) {
	t.Helper()
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("set NEXUS_TEST_DSN to disposable PostgreSQL with CREATEDB and CREATEROLE")
	}
	cfg, err := pgx.ParseConfig(dsn)
	if err != nil {
		t.Fatal("invalid test DSN")
	}
	admin := stdlib.OpenDB(*cfg)
	t.Cleanup(func() { admin.Close() })
	control := fmt.Sprintf("fence_test_%x", Random(8))
	if _, err := admin.Exec("CREATE DATABASE " + control); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if _, err := admin.Exec("DROP DATABASE " + control + " WITH (FORCE)"); err != nil {
			t.Error(err)
		}
	})
	if strings.HasPrefix(dsn, "postgres://") || strings.HasPrefix(dsn, "postgresql://") {
		addr, err := url.Parse(dsn)
		if err != nil {
			t.Fatal("invalid test DSN")
		}
		addr.Path = "/" + control
		dsn = addr.String()
	} else {
		dsn += " dbname=" + control
	}
	s, err := Open(context.Background(), dsn)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(s.Close)
	p, _, _, err := s.Create(context.Background(), "write fence fixture")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		for _, q := range []string{"DROP DATABASE nx_" + p.ID + " WITH (FORCE)", "DROP ROLE nr_" + p.ID, "DROP ROLE nm_" + p.ID} {
			if _, err := admin.Exec(q); err != nil {
				t.Error(err)
			}
		}
	})
	return s, p.ID
}

func TestDurableWriteFence(t *testing.T) {
	s, id := fenceTestProject(t)
	ctx := context.Background()
	digest := strings.Repeat("a", 64)
	requireState := func(want WriteFence) {
		t.Helper()
		got, err := s.ReadWriteFence(ctx, id)
		if err != nil || got != want {
			t.Fatalf("read fence: got %+v, %v; want %+v", got, err, want)
		}
	}
	requireBlocked := func(err error) {
		t.Helper()
		var pg *pgconn.PgError
		if !errors.As(err, &pg) || pg.Code != "NXF01" {
			t.Fatalf("expected write fence SQLSTATE, got %v", err)
		}
	}
	requireState(WriteFence{})
	if _, err := s.SetWriteFence(ctx, id, 0, true, 1, digest, ""); !errors.Is(err, ErrWriteFenceNotFrozen) {
		t.Fatalf("development project transition: %v", err)
	}
	if _, err := s.ReadWriteFence(ctx, strings.Repeat("f", 24)); !errors.Is(err, sql.ErrNoRows) {
		t.Fatalf("unknown project read: %v", err)
	}
	// Simulate the complete schema absence on a tenant just provisioned by an
	// older peer. Each public store entry point must work before any restart.
	admin := s.projectAdmin(id)
	defer admin.Close()
	oldSchema := "DROP TABLE nexus.write_fence; DROP FUNCTION nexus.reject_fenced_write(), nexus.set_write_fence_triggers(boolean)"
	if _, err := admin.Exec("DROP TABLE nexus.write_fence"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.ReadWriteFence(ctx, id); err == nil {
		t.Fatal("on-demand upgrade reset a damaged registry")
	}
	if _, err := admin.Exec("DROP FUNCTION nexus.reject_fenced_write(), nexus.set_write_fence_triggers(boolean)"); err != nil {
		t.Fatal(err)
	}
	requireState(WriteFence{})
	if _, err := admin.Exec(oldSchema + "; DELETE FROM nexus.platform_migrations"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.SetWriteFence(ctx, id, 0, true, 1, digest, ""); !errors.Is(err, ErrWriteFenceNotFrozen) {
		t.Fatalf("transition on an older project before restart: %v", err)
	}
	migrate, err := s.DB(id, true)
	if err != nil {
		t.Fatal(err)
	}
	runtime, err := s.DB(id, false)
	if err != nil {
		t.Fatal(err)
	}
	for _, db := range []*sql.DB{runtime, migrate} {
		var canUpdate, canInstall bool
		if err := db.QueryRow(`SELECT has_table_privilege('nexus.write_fence','UPDATE'),
			has_function_privilege('nexus.set_write_fence_triggers(boolean)','EXECUTE')`).Scan(&canUpdate, &canInstall); err != nil || canUpdate || canInstall {
			t.Fatalf("unexpected tenant fence privileges: update=%v install=%v err=%v", canUpdate, canInstall, err)
		}
	}
	if _, err := migrate.Exec("CREATE TABLE app.r_books (n int); CREATE TABLE app.r_sales (n int)"); err != nil {
		t.Fatal(err)
	}
	if _, err := runtime.Exec("INSERT INTO app.r_books VALUES (1)"); err != nil {
		t.Fatal(err)
	}
	if _, err := migrate.Exec("UPDATE nexus.state SET mode='production',version=1,digest=$1", digest); err != nil {
		t.Fatal(err)
	}
	if _, err := s.SetWriteFence(ctx, id, 0, true, 1, strings.Repeat("b", 64), ""); !errors.Is(err, ErrWriteFenceConflict) {
		t.Fatalf("wrong definition digest: %v", err)
	}
	holder, err := runtime.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer holder.Rollback()
	if _, err := holder.Exec("SELECT pg_advisory_xact_lock_shared(691142)"); err != nil {
		t.Fatal(err)
	}
	short, cancel := context.WithTimeout(ctx, 300*time.Millisecond)
	_, err = s.SetWriteFence(short, id, 0, true, 1, digest, "")
	cancel()
	if !errors.Is(err, ErrWriteFenceBusy) {
		t.Fatalf("transition with an outstanding writer: %v", err)
	}
	requireState(WriteFence{})
	if err := holder.Commit(); err != nil {
		t.Fatal(err)
	}
	errs := make(chan error, 2)
	for range 2 {
		go func() {
			_, err := s.SetWriteFence(ctx, id, 0, true, 1, digest, "")
			errs <- err
		}()
	}
	first, second := <-errs, <-errs
	if !((first == nil && errors.Is(second, ErrWriteFenceConflict)) || (second == nil && errors.Is(first, ErrWriteFenceConflict))) {
		t.Fatalf("expected one acquire: got %v, %v", first, second)
	}
	held, err := s.ReadWriteFence(ctx, id)
	if err != nil || !held.Active || held.Generation != 1 || len(held.FenceID) != 32 || strings.Trim(held.FenceID, "0123456789abcdef") != "" || held.DefinitionVersion != 1 || held.DefinitionDigest != digest {
		t.Fatalf("invalid acquisition: %+v, %v", held, err)
	}
	if _, err := s.SetWriteFence(ctx, id, 1, false, 1, digest, strings.Repeat("f", 32)); !errors.Is(err, ErrWriteFenceConflict) {
		t.Fatalf("release with another acquisition's id: %v", err)
	}
	requireState(held)
	for _, stmt := range []string{"INSERT INTO app.r_sales VALUES (12)", "UPDATE app.r_books SET n=2", "DELETE FROM app.r_books WHERE false"} {
		_, err := runtime.Exec(stmt)
		requireBlocked(err)
	}
	_, err = migrate.Exec("TRUNCATE app.r_sales")
	requireBlocked(err)
	// Legacy schema updates commit DDL and the state revision in the same tx.
	tx, err := migrate.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	if _, err := tx.Exec("ALTER TABLE app.r_books ADD COLUMN future int"); err != nil {
		t.Fatal(err)
	}
	_, err = tx.Exec("UPDATE nexus.state SET version=version+1")
	requireBlocked(err)
	if err := tx.Rollback(); err != nil {
		t.Fatal(err)
	}
	var leaked bool
	if err := admin.QueryRow("SELECT EXISTS (SELECT FROM information_schema.columns WHERE table_schema='app' AND table_name='r_books' AND column_name='future')").Scan(&leaked); err != nil || leaked {
		t.Fatalf("failed definition transition leaked DDL: %v, %v", leaked, err)
	}
	// Future platform migrations must not reset the fence or discard its triggers.
	if _, err := admin.Exec("DELETE FROM nexus.platform_migrations"); err != nil {
		t.Fatal(err)
	}
	if err := s.maintain(ctx); err != nil {
		t.Fatal(err)
	}
	requireState(held)
	var book int
	if err := runtime.QueryRow("SELECT n FROM app.r_books").Scan(&book); err != nil || book != 1 {
		t.Fatalf("fenced read: got %d, %v", book, err)
	}
	_, err = runtime.Exec("UPDATE app.r_books SET n=3")
	requireBlocked(err)
	if _, err := s.SetWriteFence(ctx, id, 1, true, 1, digest, ""); !errors.Is(err, ErrWriteFenceConflict) {
		t.Fatalf("repeated acquire: %v", err)
	}
	released, err := s.SetWriteFence(ctx, id, 1, false, 1, digest, held.FenceID)
	if err != nil || released != (WriteFence{Generation: 2, DefinitionVersion: 1, DefinitionDigest: digest}) {
		t.Fatalf("release: %+v, %v", released, err)
	}
	if _, err := runtime.Exec("UPDATE app.r_books SET n=3"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.SetWriteFence(ctx, id, 0, true, 1, digest, ""); !errors.Is(err, ErrWriteFenceConflict) {
		t.Fatalf("stale acquire after release: %v", err)
	}
	requireState(released)
	next, err := s.SetWriteFence(ctx, id, 2, true, 1, digest, "")
	if err != nil || next.Generation != 3 || next.FenceID == "" || next.FenceID == held.FenceID {
		t.Fatalf("new acquisition identity: %+v, %v", next, err)
	}
	if _, err := s.SetWriteFence(ctx, id, 3, false, 1, digest, held.FenceID); !errors.Is(err, ErrWriteFenceConflict) {
		t.Fatalf("release from an earlier acquisition: %v", err)
	}
	requireState(next)
}
