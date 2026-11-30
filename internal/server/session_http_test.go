package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"net/http/httptest"
	"os"
	"strconv"
	"testing"
	"time"

	"nexuscore/internal/store"
)

func TestSessionHTTPBudgetDispatch(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("could not open disposable database")
	}
	defer db.Close()
	a := &API{DB: db}
	handler := a.Handler()
	const authIP, lookupIP, freshIP = "192.0.2.11", "192.0.2.12", "192.0.2.13"

	call := func(ip, method, id, action, token string, body obj, want int, code string) obj {
		t.Helper()
		payload, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		req := httptest.NewRequest(method, "/v1/projects/"+id+"/auth/"+action, bytes.NewReader(payload)).WithContext(ctx)
		req.RemoteAddr = ip + ":12345"
		req.Header.Set("Content-Type", "application/json")
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		if rec.Code != want {
			t.Fatalf("%s /auth/%s returned HTTP %d, expected %d", method, action, rec.Code, want)
		}
		if want == 429 {
			seconds, err := strconv.Atoi(rec.Header().Get("Retry-After"))
			if err != nil || seconds <= 0 || seconds > 60 {
				t.Fatalf("%s /auth/%s omitted its valid retry delay", method, action)
			}
		}
		var result obj
		if err := json.Unmarshal(rec.Body.Bytes(), &result); err != nil {
			t.Fatalf("%s /auth/%s returned invalid JSON", method, action)
		}
		if code != "" {
			failure, _ := result["error"].(obj)
			if failure["code"] != code {
				t.Fatalf("%s /auth/%s did not return %s", method, action, code)
			}
		}
		return result
	}
	own, editor, _, err := db.Create(ctx, "session HTTP source budgets")
	if err != nil {
		t.Fatal("could not create source project")
	}
	other, _, _, err := db.Create(ctx, "session HTTP isolation")
	if err != nil {
		t.Fatal("could not create second project")
	}
	defer func() {
		if _, err := db.Control.ExecContext(ctx, "UPDATE nexus_control.projects SET status='archived' WHERE id IN ($1,$2)", own.ID, other.ID); err != nil {
			t.Error("could not archive session fixtures")
		}
	}()

	token := func(prefix string) string { return prefix + base64.RawURLEncoding.EncodeToString(store.Random(32)) }
	const email = "session@example.invalid"
	// Seed the delivered challenge locally. Verification still issues a real session via the public HTTP route.
	session := func() string {
		t.Helper()
		key := token("nc_")
		digest := sha256.Sum256([]byte(key))
		projectDB, err := db.DB(own.ID, false)
		if err != nil {
			t.Fatal("could not open fixture project")
		}
		_, err = projectDB.ExecContext(ctx, `INSERT INTO nexus.auth_challenges(digest,email,purpose,expires_at)
			VALUES ($1,$2,'magic',now()+interval '5 minutes')`, digest[:], email)
		if err != nil {
			t.Fatal("could not seed fixture challenge")
		}
		res := call(freshIP, "POST", own.ID, "verify", "", obj{"token": key}, 200, "")
		issued, ok := res["access_token"].(string)
		if !ok || issued == "" {
			t.Fatal("verification did not issue a session")
		}
		return issued
	}
	live, revoked, unknown := session(), session(), token("nu_")
	projectUse := func(id string) int {
		a.mu.Lock()
		defer a.mu.Unlock()
		return a.bucketLocked("project:" + id).count
	}
	for i := 0; i < 60; i++ {
		if !a.allowed("auth:"+authIP, 60) {
			t.Fatal("could not preload public auth window")
		}
	}
	call(authIP, "GET", own.ID, "providers", "", nil, 429, "auth_rate_limited")
	call(authIP, "POST", own.ID, "me", live, nil, 429, "auth_rate_limited")
	call(freshIP, "POST", own.ID, "me", live, nil, 400, "invalid_input")
	call(freshIP, "GET", own.ID, "logout", live, nil, 400, "invalid_input")
	call(freshIP, "POST", own.ID, "logout", editor, nil, 401, "invalid_credentials")
	call(freshIP, "GET", own.ID, "me", "", nil, 401, "invalid_credentials")
	call(authIP, "GET", own.ID, "me", editor, nil, 401, "invalid_credentials")
	call(authIP, "GET", own.ID, "me", unknown, nil, 401, "invalid_credentials")
	call(freshIP, "GET", other.ID, "me", live, nil, 401, "invalid_credentials")
	if projectUse(own.ID) != 0 || projectUse(other.ID) != 0 {
		t.Fatal("an unsuccessful profile lookup charged a project")
	}
	profile := call(authIP, "GET", own.ID, "me", live, nil, 200, "")
	if id, ok := profile["id"].(string); !ok || id == "" || profile["email"] != email {
		t.Fatal("profile lookup did not return the session owner")
	}

	logout := func(ip, key string) {
		t.Helper()
		res := call(ip, "POST", own.ID, "logout", key, nil, 200, "")
		if len(res) != 1 || res["revoked"] != true {
			t.Fatal("logout returned a distinguishable response")
		}
	}
	logout(authIP, revoked)
	logout(authIP, revoked)
	logout(authIP, unknown)
	call(authIP, "GET", own.ID, "me", revoked, nil, 401, "invalid_credentials")
	if projectUse(own.ID) != 1 || projectUse(other.ID) != 0 {
		t.Fatal("only the successful session profile should have charged its project")
	}

	for i := 0; i < 59; i++ {
		if a.reserveSessionLookup(lookupIP) == nil {
			t.Fatal("could not reserve 59 profile lookups on a separate source")
		}
	}
	call(lookupIP, "GET", own.ID, "me", live, nil, 200, "") // successful lookup returns the final slot
	call(lookupIP, "GET", own.ID, "me", revoked, nil, 401, "invalid_credentials")
	call(lookupIP, "GET", own.ID, "me", "", nil, 429, "auth_rate_limited")
	call(lookupIP, "GET", own.ID, "me", live, nil, 429, "auth_rate_limited")
	call(lookupIP, "GET", own.ID, "providers", "", nil, 200, "")
	logout(lookupIP, unknown)
	if projectUse(own.ID) != 2 || projectUse(other.ID) != 0 {
		t.Fatal("profile source exhaustion charged a project")
	}

	if _, err := db.Control.ExecContext(ctx, "UPDATE nexus_control.projects SET status='archived' WHERE id=$1", own.ID); err != nil {
		t.Fatal("could not archive source project")
	}
	call(freshIP, "GET", own.ID, "me", live, nil, 404, "not_found")
	call(freshIP, "POST", own.ID, "logout", live, nil, 404, "not_found")
	if projectUse(own.ID) != 2 {
		t.Fatal("an archived project's profile lookup consumed its budget")
	}
}
