package vault

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
)

func testKey(t *testing.T) string {
	t.Helper()
	var b [32]byte
	if _, err := rand.Read(b[:]); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(path, []byte(hex.EncodeToString(b[:])+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}
func TestKeyPermissionsAndCredentialAllowlist(t *testing.T) {
	p := testKey(t)
	if _, err := loadKey(p); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(p, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := loadKey(p); !errors.Is(err, ErrMasterKey) {
		t.Fatal("readable key file accepted")
	}
	if AllowedPaymentCredential("LIVE") || AllowedPaymentCredential("RETURN_URL") || !AllowedPaymentCredential("STRIPE_KEY") {
		t.Fatal("credential allowlist incorrect")
	}
}

func TestPostgresVault(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("set NEXUS_TEST_DSN to a disposable PostgreSQL instance with CREATEDB")
	}
	cfg, err := pgx.ParseConfig(dsn)
	if err != nil {
		t.Fatal("invalid test DSN")
	}
	ctl := stdlib.OpenDB(*cfg)
	defer ctl.Close()
	name := fmt.Sprintf("vault_test_%d", time.Now().UnixNano())
	if _, err = ctl.Exec("CREATE DATABASE " + name); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if _, e := ctl.Exec("DROP DATABASE " + name + " WITH (FORCE)"); e != nil {
			t.Error(e)
		}
	}()
	cfg.Database = name
	db := stdlib.OpenDB(*cfg)
	defer db.Close()
	ctx := context.Background()
	const a = "000000000000000000000001"
	const b = "000000000000000000000002"
	if _, err = db.Exec("CREATE SCHEMA nexus_control;CREATE TABLE nexus_control.projects(id text PRIMARY KEY)"); err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec("INSERT INTO nexus_control.projects VALUES($1),($2)", a, b); err != nil {
		t.Fatal(err)
	}
	path := testKey(t)
	if v, e := Open(ctx, db, ""); e != nil || v != nil {
		t.Fatal("fresh disabled vault")
	}
	v, err := Open(ctx, db, path)
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range []string{"", testKey(t)} {
		if _, e := Open(ctx, db, p); !errors.Is(e, ErrMasterKey) {
			t.Fatal("wrong or missing master key accepted")
		}
	}
	// Generated fixture values never leave this database test.
	raw := make([]byte, 32)
	if _, err = rand.Read(raw); err != nil {
		t.Fatal(err)
	}
	value := hex.EncodeToString(raw)
	m, err := v.Put(ctx, a, "STRIPE_KEY", value, "operator-a")
	if err != nil || m.Revision != 1 {
		t.Fatal("initial set", err)
	}
	var cipher1 []byte
	if err = db.QueryRow("SELECT ciphertext FROM nexus_control.project_secrets WHERE project=$1", a).Scan(&cipher1); err != nil {
		t.Fatal(err)
	}
	if bytes.Contains(cipher1, []byte(value)) {
		t.Fatal("stored plaintext")
	}
	if _, err = v.Put(ctx, b, "STRIPE_KEY", value, "operator-b"); err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec("UPDATE nexus_control.project_secrets SET ciphertext=$1 WHERE project=$2", cipher1, b); err != nil {
		t.Fatal(err)
	}
	if _, _, err = v.Lookup(ctx, b, "STRIPE_KEY"); !errors.Is(err, ErrIntegrity) {
		t.Fatal("cross-project ciphertext accepted")
	}
	if got, ok, e := v.Lookup(ctx, a, "STRIPE_KEY"); e != nil || !ok || got != value {
		t.Fatal("valid key did not decrypt")
	}
	const writers = 6
	var wg sync.WaitGroup
	for i := 0; i < writers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, e := v.Put(ctx, a, "STRIPE_KEY", value, "operator-a"); e != nil {
				t.Error("set failed", e)
			}
		}()
	}
	wg.Wait()
	all, err := v.List(ctx, a)
	if err != nil || len(all) != 1 || all[0].Revision != 1+writers {
		t.Fatal("concurrent rotation lost a revision")
	}
	if _, err = db.Exec("UPDATE nexus_control.project_secrets SET revision=revision+1 WHERE project=$1", a); err != nil {
		t.Fatal(err)
	}
	if _, _, err = v.Lookup(ctx, a, "STRIPE_KEY"); !errors.Is(err, ErrIntegrity) {
		t.Fatal("modified revision accepted")
	}
	if ok, e := v.Delete(ctx, a, "STRIPE_KEY", "operator-a"); e != nil || !ok {
		t.Fatal("delete failed", e)
	}
	if _, ok, e := v.Lookup(ctx, a, "STRIPE_KEY"); e != nil || ok {
		t.Fatal("deleted credential active")
	}
}

func TestStartupDiagnosticsAreActionableAndRedacted(t *testing.T) {
	path := filepath.Join(t.TempDir(), "private-file-name")
	_, e := loadKey(path)
	if !errors.Is(e, ErrMasterKey) || StartupMessage(e) != StartupMessage(errKeyPath) {
		t.Fatal("unreadable file diagnostic missing")
	}
	if e = os.WriteFile(path, []byte("sensitive-test-marker"), 0600); e != nil {
		t.Fatal(e)
	}
	_, e = loadKey(path)
	if !errors.Is(e, errKeyFormat) {
		t.Fatal("invalid encoding diagnostic missing")
	}
	if msg := StartupMessage(e); strings.Contains(msg, "sensitive-test-marker") || strings.Contains(msg, path) || !strings.Contains(msg, "hexadecimal") {
		t.Fatal("unsafe or ambiguous format error")
	}
	if msg := StartupMessage(errors.New("sensitive-test-marker")); strings.Contains(msg, "sensitive-test-marker") || !strings.Contains(msg, "database") {
		t.Fatal("unsafe database error")
	}
}
