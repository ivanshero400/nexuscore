package tests

import (
	"context"
	"net"
	"net/url"
	"os"
	"testing"
	"time"

	"nexuscore/internal/engine"
	"nexuscore/internal/store"
)

// This test provisions two disposable project databases and reads privileges
// through their real runtime and migration logins.
func TestLocalProjectDatabaseGrants(t *testing.T) {
	address := os.Getenv("NEXUS_TEST_DATABASE_URL")
	if address == "" {
		t.Skip("set NEXUS_TEST_DATABASE_URL to a disposable local PostgreSQL control database")
	}
	u, err := url.Parse(address)
	if err != nil || (u.Hostname() != "localhost" && !net.ParseIP(u.Hostname()).IsLoopback()) {
		t.Fatal("use a loopback PostgreSQL URL")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	s, err := store.Open(ctx, address)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	a, _, _, err := s.Create(ctx, "grants-primary")
	if err != nil {
		t.Fatal(err)
	}
	b, _, _, err := s.Create(ctx, "grants-neighbor")
	if err != nil {
		t.Fatal(err)
	}
	m, err := s.Begin(ctx, a.ID, true)
	if err != nil {
		t.Fatal(err)
	}
	defer m.Rollback()
	spec := engine.Spec{Resources: []engine.Resource{{Name: "example", Fields: []engine.Field{{Name: "label", Type: "text"}}}}}
	if err := engine.Apply(ctx, m, engine.Spec{}, spec); err != nil {
		t.Fatal(err)
	}
	if err := m.Commit(); err != nil {
		t.Fatal(err)
	}
	for _, migrate := range []bool{false, true} {
		pool, err := s.DB(a.ID, migrate)
		if err != nil {
			t.Fatal(err)
		}
		var login string
		var createTables, readApp, writeState, crossConnect, super, createDB, createRole, createInsideDB bool
		err = pool.QueryRowContext(ctx, `
			SELECT current_user, has_schema_privilege('app','CREATE'),
			       has_table_privilege('app.r_example','SELECT'),
			       has_table_privilege('nexus.state','UPDATE'),
			       has_database_privilege($1,'CONNECT'), rolsuper, rolcreatedb, rolcreaterole,
			       has_database_privilege(current_database(),'CREATE')
			FROM pg_roles WHERE rolname=current_user`, "nx_"+b.ID).
			Scan(&login, &createTables, &readApp, &writeState, &crossConnect, &super, &createDB, &createRole, &createInsideDB)
		if err != nil {
			t.Fatal(err)
		}
		wantLogin := "nr_" + a.ID
		if migrate {
			wantLogin = "nm_" + a.ID
		}
		if login != wantLogin || createTables != migrate || writeState != migrate || !readApp || crossConnect || super || createDB || createRole || createInsideDB {
			t.Fatalf("project role privileges differ from the %q contract", wantLogin)
		}
	}
}
