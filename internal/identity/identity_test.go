package identity

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
	"nexuscore/internal/engine"
)

func identityDB(t *testing.T) (*sql.DB, Begin) {
	t.Helper()
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("set NEXUS_TEST_DSN to a disposable PostgreSQL instance with CREATEDB")
	}
	cfg, err := pgx.ParseConfig(dsn)
	if err != nil {
		t.Fatal("invalid test DSN")
	}
	ctl := stdlib.OpenDB(*cfg)
	dbname := fmt.Sprintf("identity_test_%d", time.Now().UnixNano())
	if _, err = ctl.Exec("CREATE DATABASE " + dbname); err != nil {
		t.Fatal(err)
	}
	cfg.Database = dbname
	db := stdlib.OpenDB(*cfg)
	t.Cleanup(func() {
		db.Close()
		if _, err := ctl.Exec("DROP DATABASE " + dbname + " WITH (FORCE)"); err != nil {
			t.Error(err)
		}
		ctl.Close()
	})
	if _, err = db.Exec("CREATE SCHEMA nexus;" + MigrationSQL); err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec("ALTER TABLE nexus.auth_users ALTER COLUMN email SET NOT NULL;" + MigrationSQL); err != nil {
		t.Fatal("identity upgrade", err)
	}
	return db, func(ctx context.Context, project string) (*sql.Tx, error) {
		if project != "test" {
			return nil, denied
		}
		return db.BeginTx(ctx, nil)
	}
}

func request(t *testing.T, s *Service, action, body, token string) (any, error) {
	t.Helper()
	method := "POST"
	if action == "me" {
		method = "GET"
	}
	r := httptest.NewRequest(method, "/v1/projects/test/auth/"+action, strings.NewReader(body))
	r.SetPathValue("id", "test")
	r.SetPathValue("action", action)
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	return s.Handle(httptest.NewRecorder(), r)
}

func fromMailbox(t *testing.T, dir, purpose string) string {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(dir, "identity-*"))
	if err != nil {
		t.Fatal(err)
	}
	for _, f := range files {
		body, err := os.ReadFile(f)
		if err != nil {
			t.Fatal(err)
		}
		var m map[string]string
		if err = json.Unmarshal(body, &m); err != nil {
			t.Fatal(err)
		}
		if m["purpose"] == purpose {
			if perm, err := os.Stat(f); err != nil || perm.Mode().Perm() != 0600 {
				t.Fatal("insecure mailbox permissions")
			}
			if err = os.Remove(f); err != nil {
				t.Fatal(err)
			}
			return m["token"]
		}
	}
	t.Fatal("mail missing")
	return ""
}

func TestIdentityPostgresLifecycle(t *testing.T) {
	db, begin := identityDB(t)
	s := New(begin)
	dir := filepath.Join(t.TempDir(), "mail")
	t.Setenv("NEXUS_AUTH_DEV_MAILBOX", dir)
	t.Setenv("NEXUS_AUTH_LINK_URL", "")
	signup := `{"email":"PERSON@example.com","password":"first-secret-passphrase"}`
	if _, err := request(t, s, "register", signup, ""); err != nil {
		t.Fatal(err)
	}
	if _, err := request(t, s, "login", signup, ""); !errors.Is(err, denied) {
		t.Fatal("unverified registration allowed")
	}
	code := fromMailbox(t, dir, "register")
	verify := func(code string) (Session, error) {
		raw, e := request(t, s, "verify", fmt.Sprintf(`{"token":%q}`, code), "")
		if e != nil {
			return Session{}, e
		}
		return raw.(Session), nil
	}
	if _, err := verify(code); err == nil {
		t.Fatal("mail link activated a password without password confirmation")
	}
	registered, err := request(t, s, "verify", fmt.Sprintf(`{"token":%q,"password":"first-secret-passphrase"}`, code), "")
	if err != nil {
		t.Fatal(err)
	}
	first := registered.(Session)
	if err != nil {
		t.Fatal(err)
	}
	if first.User.Email != "person@example.com" || first.User.ID == "" {
		t.Fatal("identity mismatch")
	}
	if _, err = verify(code); !errors.Is(err, denied) {
		t.Fatal("challenge replay accepted")
	}
	if _, err = s.Authenticate(context.Background(), "elsewhere", first.Token); !errors.Is(err, denied) {
		t.Fatal("cross-project session accepted")
	}
	login, err := request(t, s, "login", signup, "")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = request(t, s, "me", "", login.(Session).Token); err != nil {
		t.Fatal(err)
	}
	const email = `{"email":"person@example.com"}`
	if _, err = request(t, s, "magic", email, ""); err != nil {
		t.Fatal(err)
	}
	magic := fromMailbox(t, dir, "magic")
	m, err := verify(magic)
	if err != nil || m.User.ID != first.User.ID {
		t.Fatalf("magic login failed: %v", err)
	}
	if _, err = request(t, s, "recover", email, ""); err != nil {
		t.Fatal(err)
	}
	reset := fromMailbox(t, dir, "recover")
	after, err := request(t, s, "verify", fmt.Sprintf(`{"token":%q,"password":"changed-secret-passphrase"}`, reset), "")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = request(t, s, "login", signup, ""); !errors.Is(err, denied) {
		t.Fatal("old password accepted")
	}
	if _, err = request(t, s, "me", "", first.Token); !errors.Is(err, denied) {
		t.Fatal("old session active")
	}
	if _, err = request(t, s, "logout", "", after.(Session).Token); err != nil {
		t.Fatal(err)
	}
	if _, err = request(t, s, "me", "", after.(Session).Token); !errors.Is(err, denied) {
		t.Fatal("revoked session active")
	}
	if _, err = request(t, s, "magic", email, ""); err != nil {
		t.Fatal(err)
	}
	late := fromMailbox(t, dir, "magic")
	if _, err = db.Exec("UPDATE nexus.auth_challenges SET expires_at=now()-interval '1 day'"); err != nil {
		t.Fatal(err)
	}
	if _, err = verify(late); !errors.Is(err, denied) {
		t.Fatal("expired link accepted")
	}
}

func TestPostgresOwnedRecords(t *testing.T) {
	db, _ := identityDB(t)
	ctx := context.Background()
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	s := engine.Spec{Resources: []engine.Resource{
		{Name: "notes", OwnerField: "owner", Fields: []engine.Field{{Name: "owner", Type: "uuid", Required: true, Private: true}, {Name: "label", Type: "text", Indexed: true}, {Name: "amount", Type: "decimal"}, {Name: "parent", Type: "uuid", References: "notes"}}},
		{Name: "admin", Fields: []engine.Field{}},
	}}
	if err = engine.Apply(ctx, tx, engine.Spec{}, s); err != nil {
		t.Fatal(err)
	}
	const alice = "00000000-0000-4000-8000-000000000001"
	const bob = "00000000-0000-4000-8000-000000000002"
	records := func(user, method, resource, id string, q url.Values, body map[string]any) (any, error) {
		return engine.RecordsForUser(ctx, tx, s, resource, id, method, q, body, user)
	}
	row, err := records(alice, "POST", "notes", "", nil, map[string]any{"label": "Only for Alice", "amount": "1234567890123456789.0120"})
	if err != nil {
		t.Fatal(err)
	}
	item := row.(map[string]any)
	id := item["id"].(string)
	if _, visible := item["owner"]; visible || item["amount"] != "1234567890123456789.0120" {
		t.Fatal("private projection or numeric fidelity failed")
	}
	if _, err = records(bob, "POST", "notes", "", nil, map[string]any{"parent": id}); err == nil {
		t.Fatal("cross-owner reference accepted")
	}
	ownChild, err := records(alice, "POST", "notes", "", nil, map[string]any{"parent": id})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = records(alice, "DELETE", "notes", ownChild.(map[string]any)["id"].(string), nil, nil); err != nil {
		t.Fatal(err)
	}
	for _, method := range []string{"GET", "PATCH", "DELETE"} {
		if _, err = records(bob, method, "notes", id, nil, map[string]any{"label": "unrelated"}); err == nil {
			t.Fatalf("%s crossed ownership", method)
		}
	}
	if _, err = records(alice, "PATCH", "notes", id, nil, map[string]any{"owner": bob}); err == nil {
		t.Fatal("owner changed by application user")
	}
	if _, err = records(alice, "GET", "admin", "", nil, nil); err == nil {
		t.Fatal("unconfigured resource exposed")
	}
	q := url.Values{"filter.label.search": {"Alice"}, "fields": {"id,label"}, "sort": {"-label"}}
	for _, tt := range []struct {
		user string
		want int
	}{{alice, 1}, {bob, 0}} {
		list, err := records(tt.user, "GET", "notes", "", q, nil)
		if err != nil {
			t.Fatal(err)
		}
		if n := len(list.([]map[string]any)); n != tt.want {
			t.Fatalf("owner got %d results, want %d", n, tt.want)
		}
	}
	if _, err = records(alice, "PATCH", "notes", id, nil, map[string]any{"label": "Updated"}); err != nil {
		t.Fatal(err)
	}
	if _, err = records(alice, "DELETE", "notes", id, nil, nil); err != nil {
		t.Fatal(err)
	}
}

func TestEmailAndTokens(t *testing.T) {
	for _, v := range []string{"person@example.org\r\nBcc: something", "Name <person@example.org>", "bad"} {
		if _, ok := canonicalEmail(v); ok {
			t.Fatal("unsafe email accepted")
		}
	}
	x, err := token("nu_")
	if err != nil || !isToken(x, "nu_") || isToken(x, "nc_") {
		t.Fatal("invalid token encoding")
	}
}

func TestPostgresMailDeliveryCancellation(t *testing.T) {
	_, begin := identityDB(t)
	s := New(begin)
	in := input{Email: "cancel@example.test"}
	for i := 0; i < 5; i++ {
		ctx, cancel := context.WithCancel(context.Background())
		s.deliver = func(context.Context, string, string, string, string) error {
			cancel()
			return context.Canceled
		}
		_, err := s.request(ctx, "test", "magic", in)
		cancel()
		if !errors.Is(err, mailUnavailable) {
			t.Fatalf("delivery %d: expected temporary mail failure, got %v", i+1, err)
		}
	}
	s.deliver = func(context.Context, string, string, string, string) error { return nil }
	if _, err := s.request(context.Background(), "test", "magic", in); err != nil {
		t.Fatalf("failed deliveries exhausted the mailbox quota: %v", err)
	}
}

func TestPostgresResetRevokesPendingMail(t *testing.T) {
	db, begin := identityDB(t)
	s := New(begin)
	ctx := context.Background()
	in := input{Email: "reset@example.test"}
	// A link issued before upgrading retains the original active digest format.
	legacy, err := token("nc_")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Exec(`INSERT INTO nexus.auth_challenges(digest,email,purpose,expires_at)
		VALUES($1,$2,'magic',now()+interval '10 minutes')`, hashToken(legacy), in.Email); err != nil {
		t.Fatal(err)
	}
	first, err := s.verify(ctx, "test", input{Token: legacy})
	if err != nil {
		t.Fatal("unexpired pre-upgrade link rejected", err)
	}
	var recovery, pending string
	s.deliver = func(_ context.Context, _, _, _, value string) error { recovery = value; return nil }
	if _, err = s.request(ctx, "test", "recover", in); err != nil {
		t.Fatal(err)
	}
	s.deliver = func(_ context.Context, _, _, _, value string) error {
		pending = value
		_, err := s.verify(ctx, "test", input{Token: recovery, Password: "a-new-test-passphrase"})
		if err != nil {
			t.Fatal("password reset during delivery", err)
		}
		return nil
	}
	if _, err = s.request(ctx, "test", "magic", in); !errors.Is(err, unavailable) {
		t.Fatalf("issuance with a revoked reservation returned %v", err)
	}
	if _, err = s.verify(ctx, "test", input{Token: pending}); !errors.Is(err, denied) {
		t.Fatal("link invalidated by password reset remained usable")
	}
	if _, err = s.Authenticate(ctx, "test", first.(Session).Token); !errors.Is(err, denied) {
		t.Fatal("previous session remained usable after password reset")
	}
}
