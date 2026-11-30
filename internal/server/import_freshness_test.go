package server

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
	"time"

	"nexuscore/internal/store"
)

func TestProjectImportIdentityFreshness(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL in NEXUS_TEST_DSN")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("could not open disposable database")
	}
	defer db.Close()
	root := rand.Text()
	core := httptest.NewServer((&API{DB: db, Root: root}).Handler())
	defer core.Close()
	const recordID = "13ac553f-752a-45db-9708-fc3e01c58e1d"
	archive := obj{
		"format":  "nexuscore.project.v1",
		"spec":    obj{"resources": []obj{{"name": "items", "fields": []obj{{"name": "label", "type": "text"}}}}},
		"records": obj{"items": []obj{{"id": recordID, "label": "restored item"}}},
		"files":   []obj{},
	}
	call := func(t *testing.T, method, path, token string, body obj, status int) obj {
		t.Helper()
		raw, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		req, err := http.NewRequestWithContext(ctx, method, core.URL+path, bytes.NewReader(raw))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+token)
		resp, err := core.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var reply obj
		if err := json.NewDecoder(resp.Body).Decode(&reply); err != nil {
			t.Fatal(err)
		}
		if resp.StatusCode != status {
			t.Fatalf("%s %s returned HTTP %d, expected %d", method, path, resp.StatusCode, status)
		}
		return reply
	}
	newProject := func(t *testing.T) (string, string, string) {
		t.Helper()
		out := call(t, "POST", "/v1/projects", root, obj{"name": "import identity freshness"}, 200)
		id := out["id"].(string)
		path := "/v1/projects/" + id
		t.Cleanup(func() { call(t, "PATCH", path, root, obj{"status": "archived"}, 200) })
		return id, path, out["key"].(string)
	}
	expectBlocked := func(t *testing.T, path, key string) {
		t.Helper()
		out := call(t, "POST", path+"/import", key, archive, 409)
		failure, _ := out["error"].(obj)
		if failure["code"] != "target_not_empty" {
			t.Fatal("import did not return target_not_empty")
		}
		schema := call(t, "GET", path+"/schema", key, nil, 200)
		spec, _ := schema["spec"].(obj)
		resources, ok := spec["resources"].([]any)
		if schema["version"] != float64(0) || !ok || len(resources) != 0 {
			t.Fatal("rejected import changed the initial definition")
		}
		call(t, "GET", path+"/data/items/"+recordID, key, nil, 404)
	}

	// Each family is the only pending identity operation in its own project.
	// Registration reservations use the in-flight digest that email delivery
	// commits before handing over to SMTP.
	digest := sha256.Sum256([]byte("pending:nc_disposable_import_reservation"))
	families := []struct{ name, table, seed string }{
		{"email_reservation", "auth_challenges", `INSERT INTO nexus.auth_challenges(digest,email,purpose,pending_hash,pending_salt,expires_at)
		VALUES ($1,'pending@example.invalid','register',$1,$1,$2)`},
		{"oauth_state", "auth_oauth_state", `INSERT INTO nexus.auth_oauth_state(digest,binding_digest,provider,realm,nonce,expires_at)
		VALUES ($1,$1,'google','fixture','nonce',$2)`},
		{"phone_challenge", "auth_phone", `INSERT INTO nexus.auth_phone(digest,phone,realm,expires_at)
		VALUES ($1,'+12025550123','fixture',$2)`},
		{"passkey_flow", "auth_passkey_flow", `INSERT INTO nexus.auth_passkey_flow(digest,kind,session_digest,ceremony,expires_at)
		VALUES ($1,'passkey_login',$1,'{}',$2)`},
	}
	for _, family := range families {
		t.Run(family.name, func(t *testing.T) {
			id, path, key := newProject(t)
			runtimeDB, e := db.DB(id, false)
			if e != nil {
				t.Fatal(e)
			}
			if _, e = runtimeDB.ExecContext(ctx, family.seed, digest[:], time.Now().Add(time.Hour)); e != nil {
				t.Fatal(e)
			}
			phone := family.name == "phone_challenge"
			if phone {
				if _, e = runtimeDB.ExecContext(ctx, `INSERT INTO nexus.auth_phone_usage(hour,messages) VALUES(date_trunc('hour',now()),7)`); e != nil {
					t.Fatal(e)
				}
			}
			expectBlocked(t, path, key)
			// Replace exactly that persisted fixture with an expired copy. This
			// avoids waiting for expiry and uses the normal restricted DB role.
			tx, e := runtimeDB.BeginTx(ctx, nil)
			if e != nil {
				t.Fatal(e)
			}
			defer tx.Rollback()
			result, e := tx.ExecContext(ctx, "DELETE FROM nexus."+family.table+" WHERE digest=$1", digest[:])
			if e != nil {
				t.Fatal(e)
			}
			if n, e := result.RowsAffected(); e != nil || n != 1 {
				t.Fatal("failed import consumed the live identity state")
			}
			if _, e = tx.ExecContext(ctx, family.seed, digest[:], time.Now().Add(-time.Hour)); e != nil {
				t.Fatal(e)
			}
			if e = tx.Commit(); e != nil {
				t.Fatal(e)
			}

			imported := call(t, "POST", path+"/import", key, archive, 200)
			if imported["rows"] != float64(1) || imported["version"] != float64(1) {
				t.Fatal("expired identity state did not allow a complete import")
			}
			schema := call(t, "GET", path+"/schema", key, nil, 200)
			spec, _ := schema["spec"].(obj)
			resources, ok := spec["resources"].([]any)
			if schema["version"] != float64(1) || !ok || len(resources) != 1 {
				t.Fatal("imported schema missing")
			}
			r, _ := resources[0].(obj)
			if r["name"] != "items" {
				t.Fatal("wrong imported resource")
			}
			item := call(t, "GET", path+"/data/items/"+recordID, key, nil, 200)
			if item["id"] != recordID || item["label"] != "restored item" {
				t.Fatal("imported row missing or altered")
			}
			if phone {
				var messages int
				if e = runtimeDB.QueryRowContext(ctx, "SELECT messages FROM nexus.auth_phone_usage").Scan(&messages); e != nil || messages != 7 {
					t.Fatal("import changed the phone usage budget")
				}
			}
		})
	}
	t.Run("permanent_user", func(t *testing.T) {
		id, path, key := newProject(t)
		runtimeDB, e := db.DB(id, false)
		if e != nil {
			t.Fatal(e)
		}
		var userID string
		e = runtimeDB.QueryRowContext(ctx, `INSERT INTO nexus.auth_users(email,created_at) VALUES('registered@example.invalid',now()-interval '1 year') RETURNING id::text`).Scan(&userID)
		if e != nil {
			t.Fatal(e)
		}
		expectBlocked(t, path, key)
		var exists bool
		if e = runtimeDB.QueryRowContext(ctx, "SELECT EXISTS(SELECT FROM nexus.auth_users WHERE id=$1)", userID).Scan(&exists); e != nil || !exists {
			t.Fatal("registered identity missing after rejected import")
		}
	})
}
