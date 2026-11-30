package server

import (
	"context"
	"database/sql"
	"encoding/json"
	"maps"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
	"nexuscore/internal/store"
)

func TestRoleReviewPageParams(t *testing.T) {
	const cursor = "aaaaaaaa-ffff-4fff-8fff-000000000000"
	after, limit, err := reviewPageParams("")
	if err != nil || after != nil || limit != 25 {
		t.Fatal("incorrect first page defaults")
	}
	for _, size := range []int{1, 100} {
		after, limit, err = reviewPageParams("after=" + strings.ToUpper(cursor) + "&limit=" + strconv.Itoa(size))
		if err != nil || after == nil || *after != cursor || limit != size {
			t.Fatalf("incorrect cursor or limit for page size %d", size)
		}
	}
	for _, raw := range []string{
		"limit=", "limit=0", "limit=101", "limit=-1", "limit=1.5", "limit=1&limit=2",
		"after=", "after=wrong", "after=" + cursor + "&after=" + cursor,
		"unknown=1", "limit=2%ZZ", "offset=42;limit=1",
	} {
		if _, _, err := reviewPageParams(raw); err != invalid {
			t.Errorf("accepted invalid page query %q", raw)
		}
	}
}

func TestRoleReviewsRequireEditor(t *testing.T) {
	api := &API{}
	for _, role := range []string{"", "user", "deploy", "writer", "reader", "role:seller"} {
		req := httptest.NewRequest("GET", "/?limit=0", nil)
		if _, err := api.pendingRoleReviews(req, store.Credential{Role: role}); err != forbidden {
			t.Errorf("role %q could inspect or validate the review queue", role)
		}
	}
}

type roleReviewFixture struct {
	ctx    context.Context
	admin  *sql.DB
	editor store.Credential
	call   func(method, path, body string) *httptest.ResponseRecorder
}

func newRoleReviewFixture(t *testing.T) roleReviewFixture {
	t.Helper()
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires a disposable PostgreSQL instance")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	t.Cleanup(cancel)
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("could not open disposable database")
	}
	t.Cleanup(db.Close)
	project, key, _, err := db.Create(ctx, "restore review fixture")
	if err != nil {
		t.Fatal(err)
	}
	editor, err := db.Auth(ctx, project.ID, key)
	if err != nil {
		t.Fatal(err)
	}
	handler := (&API{DB: db}).Handler()
	call := func(method, path, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, "/v1/projects/"+project.ID+path, strings.NewReader(body)).WithContext(ctx)
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		return rec
	}
	cfg, err := pgx.ParseConfig(dsn)
	if err != nil {
		t.Fatal("could not parse disposable database configuration")
	}
	cfg.Database = "nx_" + project.ID
	admin := stdlib.OpenDB(*cfg)
	t.Cleanup(func() { admin.Close() })
	return roleReviewFixture{ctx, admin, editor, call}
}

// Seed the state committed by the offline restore operator.
func (f roleReviewFixture) seedPending(t *testing.T, role string) string {
	t.Helper()
	var user string
	err := f.admin.QueryRowContext(f.ctx, `WITH u AS (INSERT INTO nexus.auth_users DEFAULT VALUES RETURNING id)
		INSERT INTO nexus.auth_role_reviews(user_id,role) SELECT id,$1 FROM u RETURNING user_id`, role).Scan(&user)
	if err != nil {
		t.Fatal(err)
	}
	return user
}

func TestRoleReviewDecisionTransaction(t *testing.T) {
	f := newRoleReviewFixture(t)
	call := f.call
	spec := `{"base_version":0,"spec":{"session_access":"assigned_role","resources":[],"policies":{"buyer":{},"seller":{}}}}`
	if rec := call("POST", "/schema", spec); rec.Code != 200 {
		t.Fatalf("install role definition returned %d", rec.Code)
	}
	user := f.seedPending(t, "seller")
	access := "/users/" + user + "/role"
	exec := func(query string) {
		t.Helper()
		if _, err := f.admin.ExecContext(f.ctx, query); err != nil {
			t.Fatal(err)
		}
	}
	// Make the last step of this transaction fail after the chosen assignment
	// and the review deletion. Both must roll back with the failed audit.
	exec(`ALTER TABLE nexus.audit ADD CONSTRAINT stop_review_audit CHECK (event NOT LIKE '% reviewed_restore %')`)
	if rec := call("PUT", access, `{"role":"buyer"}`); rec.Code != 500 {
		t.Fatalf("expected failed audit to abort the assignment, got %d", rec.Code)
	}
	rec := call("GET", access, "")
	var current userRole
	if rec.Code != 200 || json.Unmarshal(rec.Body.Bytes(), &current) != nil || current.Role != nil ||
		current.PendingRestoreRole == nil || *current.PendingRestoreRole != "seller" {
		t.Fatal("failed decision did not preserve the pending claim and inactive membership")
	}
	exec("ALTER TABLE nexus.audit DROP CONSTRAINT stop_review_audit")
	const clients = 5
	results := make(chan int, clients)
	for i := 0; i < clients; i++ {
		go func() { results <- call("PUT", access, `{"role":"buyer"}`).Code }()
	}
	for i := 0; i < clients; i++ {
		if code := <-results; code != 200 {
			t.Errorf("concurrent decision returned %d", code)
		}
	}
	rec = call("GET", access, "")
	var final map[string]any
	if rec.Code != 200 || json.Unmarshal(rec.Body.Bytes(), &final) != nil || len(final) != 2 || final["role"] != "buyer" || final["user_id"] != user {
		t.Fatal("did not return the expected effective role after concurrent confirmation")
	}
	var events, attributed int
	err := f.admin.QueryRowContext(f.ctx, `SELECT count(*),count(*) FILTER (WHERE event=$1)
		FROM nexus.audit WHERE event LIKE 'account_role.%'`,
		"account_role.assigned "+user+" buyer by "+f.editor.ID+" reviewed_restore seller").Scan(&events, &attributed)
	if err != nil || events != 1 || attributed != 1 {
		t.Fatalf("concurrent decisions wrote %d events with %d correctly attributed entries; error %v", events, attributed, err)
	}
}

func TestRoleReviewDefinitionRetirement(t *testing.T) {
	f := newRoleReviewFixture(t)
	call := func(method, path, body string, out any) {
		t.Helper()
		rec := f.call(method, path, body)
		if rec.Code != 200 {
			t.Fatalf("%s %s returned %d", method, path, rec.Code)
		}
		if out != nil {
			if err := json.Unmarshal(rec.Body.Bytes(), out); err != nil {
				t.Fatalf("%s %s returned invalid JSON: %v", method, path, err)
			}
		}
	}
	change := func(path, spec string) {
		t.Helper()
		var installed struct{ Version int }
		call("GET", "/schema", "", &installed)
		input := `{"base_version":` + strconv.Itoa(installed.Version) + `,"spec":` + spec + `}`
		call("POST", path, input, nil)
	}
	const all = `{"session_access":"assigned_role","resources":[],"policies":{"buyer":{},"seller":{}}}`
	const withoutSeller = `{"session_access":"assigned_role","resources":[],"policies":{"buyer":{}}}`
	const legacy = `{"resources":[],"policies":{"buyer":{},"seller":{}}}`
	change("/schema", all)
	seller := f.seedPending(t, "seller")
	buyer := f.seedPending(t, "buyer")
	var activeSeller string
	if err := f.admin.QueryRowContext(f.ctx, "INSERT INTO nexus.auth_users DEFAULT VALUES RETURNING id").Scan(&activeSeller); err != nil {
		t.Fatal(err)
	}
	call("PUT", "/users/"+activeSeller+"/role", `{"role":"seller"}`, nil)

	check := func(pending map[string]string, sellerAssigned bool) {
		t.Helper()
		var page pendingReviewPage
		call("GET", "/role-reviews", "", &page)
		got := map[string]string{}
		for _, item := range page.Items {
			got[item.UserID] = item.Role
		}
		if page.NextCursor != nil || len(page.Items) != len(pending) || !maps.Equal(got, pending) {
			t.Fatalf("queue contains %v, expected %v", got, pending)
		}
		for _, id := range []string{seller, buyer, activeSeller} {
			var result map[string]any
			call("GET", "/users/"+id+"/role", "", &result)
			role, present := result["role"]
			var expected any
			if id == activeSeller && sellerAssigned {
				expected = "seller"
			}
			historical, hasReview := result["pending_restore_role"]
			claim, wantReview := pending[id]
			if result["user_id"] != id || !present || role != expected ||
				hasReview != wantReview || wantReview && historical != claim {
				t.Fatalf("unexpected effective role or pending claim for %s: %v", id, result)
			}
		}
	}
	original := map[string]string{seller: "seller", buyer: "buyer"}
	remaining := map[string]string{buyer: "buyer"}
	change("/schema/plan", withoutSeller)
	check(original, true)
	change("/schema", withoutSeller)
	check(remaining, false)
	change("/schema", all)
	check(remaining, false)
	change("/schema/plan", legacy)
	check(remaining, false)
	change("/schema", legacy)
	check(nil, false)
	change("/schema", all)
	check(nil, false)

	var active, historicalSeller, historicalBuyer, total int
	err := f.admin.QueryRowContext(f.ctx, `SELECT
		count(*) FILTER (WHERE event='account_role.pruned seller count=1'),
		count(*) FILTER (WHERE event='account_role.restore_pruned seller count=1'),
		count(*) FILTER (WHERE event='account_role.restore_pruned buyer count=1'), count(*)
		FROM nexus.audit WHERE event LIKE 'account_role.%pruned %'`).Scan(&active, &historicalSeller, &historicalBuyer, &total)
	if err != nil || active != 1 || historicalSeller != 1 || historicalBuyer != 1 || total != 3 {
		t.Fatalf("wrong retirement audit totals: active seller=%d, historical seller=%d, historical buyer=%d, total=%d, err=%v",
			active, historicalSeller, historicalBuyer, total, err)
	}
}
