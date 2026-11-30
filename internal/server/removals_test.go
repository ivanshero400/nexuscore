package server

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"
	"time"

	"nexuscore/internal/engine"
	"nexuscore/internal/release"
	"nexuscore/internal/store"
)

func TestRemovalReviewBindsProjectAndModules(t *testing.T) {
	spec := Definition{Spec: engine.Spec{Resources: []engine.Resource{{Name: "items", Fields: []engine.Field{{Name: "value", Type: "text"}}}}}}
	dst := Definition{Spec: engine.Spec{Resources: []engine.Resource{}}}
	s := state{Version: 1, Mode: "development", Digest: "base", Spec: spec}
	one, e := reviewRemoval("one", s, 1, dst)
	if e != nil {
		t.Fatal(e)
	}
	two, e := reviewRemoval("two", s, 1, dst)
	if e != nil || one.ApprovalDigest == two.ApprovalDigest {
		t.Fatal("approval scope mismatch")
	}
	dst.Policies = engine.Policies{"guest": {}}
	if _, e = reviewRemoval("one", s, 1, dst); e == nil {
		t.Fatal("mixed module change accepted")
	}
	s.Spec.Policies = engine.Policies{"guest": {"items": {Methods: []string{"GET"}, Fields: []string{"value"}}}}
	dst.Policies = s.Spec.Policies
	if _, e = reviewRemoval("one", s, 1, dst); e == nil {
		t.Fatal("dangling policy accepted")
	}
}
func TestApprovedRemovalHTTP(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL")
	}
	ctx := context.Background()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("database unavailable", err)
	}
	defer db.Close()
	pub, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer((&API{DB: db, Root: "test-root", Trust: pub}).Handler())
	defer server.Close()
	call := func(method, path, token string, body any, status int) map[string]any {
		t.Helper()
		b, e := json.Marshal(body)
		if e != nil {
			t.Fatal(e)
		}
		req, e := http.NewRequest(method, server.URL+path, bytes.NewReader(b))
		if e != nil {
			t.Fatal(e)
		}
		req.Header.Set("Authorization", "Bearer "+token)
		response, e := server.Client().Do(req)
		if e != nil {
			t.Fatal(e)
		}
		defer response.Body.Close()
		var out map[string]any
		if e = json.NewDecoder(response.Body).Decode(&out); e != nil {
			t.Fatal(e)
		}
		if response.StatusCode != status {
			t.Fatalf("%s %s: status %d error %v", method, path, response.StatusCode, out["error"])
		}
		return out
	}
	root := "test-root"
	prj := call("POST", "/v1/projects", root, map[string]string{"name": "approval acceptance"}, 200)
	id := prj["id"].(string)
	ed := prj["key"].(string)
	deploy := prj["deploy_key"].(string)
	p := "/v1/projects/" + id
	defer call("PATCH", p, root, map[string]string{"status": "archived"}, 200)
	spec := func(fields ...string) map[string]any {
		columns := []any{}
		for _, f := range fields {
			columns = append(columns, map[string]string{"name": f, "type": "text"})
		}
		return map[string]any{"resources": []any{map[string]any{"name": "items", "fields": columns}}}
	}
	call("POST", p+"/schema", ed, map[string]any{"base_version": 0, "spec": spec("label", "first", "second")}, 200)
	record := call("POST", p+"/data/items", ed, map[string]string{"label": "survives", "first": "1", "second": "2"}, 200)["id"].(string)
	read := call("POST", p+"/keys", ed, map[string]string{"role": "reader"}, 200)["key"].(string)
	change := map[string]any{"base_version": 1, "spec": spec("label", "second")}
	call("POST", p+"/schema/removals/plan", read, change, 403)
	plan := call("POST", p+"/schema/removals/plan", ed, change, 200)
	digest := plan["approval_digest"].(string)
	change["approval_digest"] = digest
	call("POST", p+"/schema/removals/apply", ed, change, 403)
	approval := map[string]any{"base_version": 1, "spec": change["spec"], "approval_digest": digest, "backup_reference": "snapshot-acceptance", "confirm_data_loss": true}
	call("POST", p+"/approvals", ed, approval, 403)
	approval["confirm_data_loss"] = false
	call("POST", p+"/approvals", root, approval, 400)
	approval["confirm_data_loss"] = true
	approval["approval_digest"] = string(bytes.Repeat([]byte("0"), 64))
	call("POST", p+"/approvals", root, approval, 409)
	approval["approval_digest"] = digest
	call("POST", p+"/approvals", root, approval, 200)
	// Independently verify the SQL grants and the real expiry check.
	for _, migration := range []bool{false, true} {
		tx, e := db.Begin(ctx, id, migration)
		if e != nil {
			t.Fatal(e)
		}
		var mayApprove bool
		e = tx.QueryRowContext(ctx, `SELECT has_table_privilege(current_user,'nexus.removal_approvals','INSERT') OR has_column_privilege(current_user,'nexus.removal_approvals','consumed_at','UPDATE')`).Scan(&mayApprove)
		tx.Rollback()
		if e != nil || mayApprove {
			t.Fatal("application role can approve removals", e)
		}
	}
	if err = db.WithApproval(ctx, id, func(t *sql.Tx) error {
		_, e := t.ExecContext(ctx, `UPDATE nexus.removal_approvals SET expires_at=clock_timestamp()-interval '1 second' WHERE approval_digest=$1`, digest)
		return e
	}); err != nil {
		t.Fatal(err)
	}
	call("POST", p+"/schema/removals/apply", ed, change, 403)
	call("POST", p+"/approvals", root, approval, 200)
	call("POST", p+"/schema", ed, map[string]any{"base_version": 1, "spec": change["spec"]}, 409)
	call("POST", p+"/schema/removals/apply", ed, change, 200)
	call("POST", p+"/schema/removals/apply", ed, change, 409)
	out := call("GET", p+"/data/items/"+record, read, nil, 200)
	if out["label"] != "survives" || out["second"] != "2" {
		t.Fatal("other data changed")
	}
	if _, ok := out["first"]; ok {
		t.Fatal("field retained")
	}
	change = map[string]any{"base_version": 2, "spec": spec("label")}
	dev := call("POST", p+"/schema/removals/plan", ed, change, 200)["approval_digest"]
	approval = map[string]any{"base_version": 2, "spec": change["spec"], "approval_digest": dev, "backup_reference": "snapshot-production", "confirm_data_loss": true}
	call("POST", p+"/approvals", root, approval, 200)
	frozen := call("POST", p+"/freeze", ed, map[string]any{}, 200)
	prod := call("POST", p+"/schema/removals/plan", ed, change, 200)["approval_digest"]
	if prod == dev {
		t.Fatal("development approval valid in production")
	}
	change["approval_digest"] = prod
	call("POST", p+"/schema/removals/apply", ed, change, 409)
	raw, _ := json.Marshal(change["spec"])
	envelope, e := release.Sign(release.Manifest{Project: id, Environment: "production", BaseVersion: 2, BaseDigest: frozen["digest"].(string), Spec: raw, ExpiresAt: time.Now().Add(time.Hour)}, key)
	if e != nil {
		t.Fatal(e)
	}
	call("POST", p+"/releases", deploy, envelope, 403)
	approval["approval_digest"] = prod
	call("POST", p+"/approvals", root, approval, 200)
	call("POST", p+"/releases", deploy, envelope, 200)
	if replay := call("POST", p+"/releases", deploy, envelope, 200); replay["replayed"] != true {
		t.Fatal("signed retry was not idempotent")
	}
	out = call("GET", p+"/data/items/"+record, read, nil, 200)
	if _, ok := out["second"]; ok || out["label"] != "survives" {
		t.Fatal("unexpected surviving fields")
	}
	var used int
	err = db.WithApproval(ctx, id, func(t *sql.Tx) error {
		return t.QueryRowContext(ctx, "SELECT count(*) FROM nexus.removal_approvals WHERE consumed_at IS NOT NULL AND backup_reference<>''").Scan(&used)
	})
	if err != nil || used != 2 {
		t.Fatal("incorrect approval consumption", used, err)
	}
}
