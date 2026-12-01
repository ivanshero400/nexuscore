package store

import (
	"context"
	"database/sql"
	"errors"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
)

func TestGuardedRevisionTransaction(t *testing.T) {
	s, id := fenceTestProject(t)
	ctx := context.Background()
	admin := s.projectAdmin(id)
	defer admin.Close()
	migrator, err := s.DB(id, true)
	if err != nil {
		t.Fatal(err)
	}
	base, next, manifest := strings.Repeat("a", 64), strings.Repeat("b", 64), strings.Repeat("d", 64)
	if _, err = migrator.Exec("CREATE TABLE app.r_books (units int)"); err != nil {
		t.Fatal(err)
	}
	if _, err = migrator.Exec("UPDATE nexus.state SET version=1,mode='production',digest=$1 WHERE singleton", base); err != nil {
		t.Fatal(err)
	}
	if _, err = migrator.Exec("INSERT INTO nexus.versions(version,spec,digest) SELECT version,spec,digest FROM nexus.state"); err != nil {
		t.Fatal(err)
	}
	held, err := s.SetWriteFence(ctx, id, 0, true, 1, base, "")
	if err != nil {
		t.Fatal(err)
	}
	noLink := func() {
		t.Helper()
		if _, err := s.ReadFenceContinuity(ctx, id); !errors.Is(err, sql.ErrNoRows) {
			t.Fatalf("unexpected continuity result: %v", err)
		}
	}
	// A database provisioned by the preceding core has the old fence and
	// triggers but no revisions table. Upgrade it on the first continuity read.
	if _, err = admin.Exec("DROP TABLE nexus.write_fence_revisions"); err != nil {
		t.Fatal(err)
	}
	noLink()
	runtime, err := s.DB(id, false)
	if err != nil {
		t.Fatal(err)
	}
	for _, db := range []*sql.DB{runtime, migrator} {
		var edit bool
		if err := db.QueryRow("SELECT has_table_privilege('nexus.write_fence_revisions','INSERT,UPDATE,DELETE') OR has_table_privilege('nexus.write_fence','UPDATE')").Scan(&edit); err != nil || edit {
			t.Fatalf("unexpected continuity editing privilege: %v %v", edit, err)
		}
	}
	testBlocked := func(err error) {
		t.Helper()
		var pg *pgconn.PgError
		if !errors.As(err, &pg) || pg.Code != "NXF01" {
			t.Fatalf("expected active fence: %v", err)
		}
	}
	revision := func(receipt bool) error {
		return s.WithFenceRevision(ctx, id, func(tx *sql.Tx) error {
			if err := BeginFenceRevision(ctx, tx, held.Generation, held.FenceID, 1, base); err != nil {
				return err
			}
			var role string
			if err := tx.QueryRow("SELECT current_user").Scan(&role); err != nil || role != "nm_"+id {
				t.Fatalf("schema role is %q: %v", role, err)
			}
			if _, err := tx.Exec("SAVEPOINT test_guard"); err != nil {
				return err
			}
			_, err := tx.Exec("UPDATE app.r_books SET units=0")
			testBlocked(err)
			if _, err = tx.Exec("ROLLBACK TO SAVEPOINT test_guard; ALTER TABLE app.r_books ADD COLUMN note text"); err != nil {
				return err
			}
			if _, err = tx.Exec("UPDATE nexus.state SET version=2,digest=$1 WHERE singleton", next); err != nil {
				return err
			}
			if _, err = tx.Exec("INSERT INTO nexus.versions(version,spec,digest) SELECT version,spec,digest FROM nexus.state"); err != nil {
				return err
			}
			if err = FinishFenceRevision(ctx, tx, held.Generation, held.FenceID, 1, base, 2, next, manifest); err != nil {
				return err
			}
			if receipt {
				_, err = tx.Exec("INSERT INTO nexus.receipts(digest,version) VALUES($1,2)", manifest)
			}
			return err
		})
	}
	err = revision(false)
	var pg *pgconn.PgError
	if !errors.As(err, &pg) || pg.Code != "23503" {
		t.Fatalf("missing receipt must roll back: %v", err)
	}
	noLink()
	still, err := s.ReadWriteFence(ctx, id)
	if err != nil || still != held {
		t.Fatalf("rollback changed acquisition: %v %v", still, err)
	}
	_, err = migrator.Exec("UPDATE nexus.state SET version=1 WHERE false")
	testBlocked(err)
	err = s.WithFenceRevision(ctx, id, func(tx *sql.Tx) error {
		if _, err := tx.Exec("ALTER TABLE app.r_books DISABLE TRIGGER nexus_write_fence"); err != nil {
			return err
		}
		return BeginFenceRevision(ctx, tx, held.Generation, held.FenceID, 1, base)
	})
	if err == nil || err.Error() != "active project write fence is incomplete" {
		t.Fatalf("expected the damaged data guard to be detected: %v", err)
	}
	if err = revision(true); err != nil {
		t.Fatal(err)
	}
	c, err := s.ReadFenceContinuity(ctx, id)
	if err != nil {
		t.Fatal(err)
	}
	current, err := s.ReadWriteFence(ctx, id)
	if err != nil || !current.Active || current.FenceID == held.FenceID || current.DefinitionVersion != 2 || current.DefinitionDigest != next ||
		current.Generation != held.Generation+1 || c != (FenceContinuity{id, current.Generation, current.FenceID, 2, next, held.Generation, held.FenceID, 1, base, manifest}) {
		t.Fatalf("incorrect committed proof: %+v, %+v, %v", current, c, err)
	}
	_, err = runtime.Exec("UPDATE app.r_books SET units=1")
	testBlocked(err)
	_, err = migrator.Exec("UPDATE nexus.state SET version=2 WHERE false")
	testBlocked(err)
	if _, err = s.SetWriteFence(ctx, id, current.Generation, false, 2, next, current.FenceID); err != nil {
		t.Fatal(err)
	}
	noLink()
	if _, err = s.SetWriteFence(ctx, id, current.Generation+1, true, 2, next, ""); err != nil {
		t.Fatal(err)
	}
	noLink()
}
