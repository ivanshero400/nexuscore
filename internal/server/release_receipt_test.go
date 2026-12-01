package server

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"nexuscore/internal/release"
	"nexuscore/internal/store"
)

func TestReleaseReceiptHTTP(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL in NEXUS_TEST_DSN")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("cannot open disposable database")
	}
	defer db.Close()
	public, signer, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	handler := (&API{DB: db, Trust: public}).Handler()
	call := func(method, path, key string, input any, status int, code string) obj {
		t.Helper()
		var body bytes.Buffer
		if input != nil {
			if err := json.NewEncoder(&body).Encode(input); err != nil {
				t.Fatal(err)
			}
		}
		req := httptest.NewRequest(method, path, &body).WithContext(ctx)
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		res := httptest.NewRecorder()
		handler.ServeHTTP(res, req)
		var out obj
		if err := json.Unmarshal(res.Body.Bytes(), &out); err != nil {
			t.Fatalf("%s %s returned invalid JSON (HTTP %d)", method, path, res.Code)
		}
		detail, _ := out["error"].(obj)
		got, _ := detail["code"].(string)
		if res.Code != status || got != code {
			t.Fatalf("%s %s returned %d %q, want %d %q", method, path, res.Code, got, status, code)
		}
		return out
	}
	// The project provisioner issues real, separately scoped keys for each tenant.
	p, editor, deploy, err := db.Create(ctx, "receipt lookup")
	if err != nil {
		t.Fatal("cannot provision receipt project")
	}
	archive := func(id string) {
		if _, err := db.Control.ExecContext(ctx, "UPDATE nexus_control.projects SET status='archived' WHERE id=$1", id); err != nil {
			t.Error("cannot archive fixture project")
		}
	}
	defer archive(p.ID)
	other, otherEditor, _, err := db.Create(ctx, "receipt neighbour")
	if err != nil {
		t.Fatal("cannot provision neighbouring project")
	}
	defer archive(other.ID)
	base := "/v1/projects/" + p.ID
	collection := base + "/releases"
	empty := json.RawMessage(`{"resources":[]}`)
	active := call("POST", base+"/schema", editor, obj{"base_version": 0, "spec": empty}, 200, "")
	call("POST", base+"/freeze", editor, obj{}, 200, "")
	expires := time.Now().UTC().Add(time.Hour)
	sign := func(spec json.RawMessage, extra time.Duration) release.Envelope {
		t.Helper()
		env, e := release.Sign(release.Manifest{Project: p.ID, Environment: "production", BaseVersion: 1,
			BaseDigest: active["digest"].(string), Spec: spec, ExpiresAt: expires.Add(extra)}, signer)
		if e != nil {
			t.Fatal(e)
		}
		return env
	}
	lookup := func(env release.Envelope, key string, want int) {
		t.Helper()
		out := call("GET", collection+"/"+env.SHA256, key, nil, 200, "")
		if len(out) != 2 || out["sha256"] != env.SHA256 || out["version"] != float64(want) {
			t.Fatalf("receipt did not return exactly its manifest digest and committed version %d", want)
		}
	}
	first, second := sign(empty, 0), sign(empty, time.Minute)
	call("POST", collection, deploy, first, 200, "")
	lookup(first, editor, 1)
	call("GET", collection+"/"+second.SHA256, deploy, nil, 404, "release_receipt_not_found")
	call("POST", collection, deploy, second, 200, "")
	next := sign(json.RawMessage(`{"resources":[{"name":"notes","fields":[]}]}`), 2*time.Minute)
	t.Run("signed changes roll back during handoff", func(t *testing.T) {
		path := base + "/write-fence"
		args := obj{"expected_generation": 0, "active": true, "definition_version": 1, "definition_digest": active["digest"]}
		call("PUT", path, deploy, args, 403, "forbidden")
		acquired := call("PUT", path, editor, args, 200, "")
		call("POST", collection, deploy, next, 409, "project_write_fenced")
		call("GET", collection+"/"+next.SHA256, deploy, nil, 404, "release_receipt_not_found")
		if result := call("POST", collection, deploy, first, 200, ""); result["replayed"] != true {
			t.Error("committed release receipt missing during handoff")
		}
		tx, err := db.Begin(ctx, p.ID, false)
		if err != nil {
			t.Fatal(err)
		}
		defer tx.Rollback()
		var rolledBack bool
		if err := tx.QueryRowContext(ctx, "SELECT to_regclass('app.r_notes') IS NULL AND version=1 FROM nexus.state WHERE singleton").Scan(&rolledBack); err != nil || !rolledBack {
			t.Fatal("DDL or definition changed during handoff")
		}
		if err := tx.Commit(); err != nil {
			t.Fatal(err)
		}
		args["active"], args["expected_generation"], args["fence_id"] = false, 1, acquired["fence_id"]
		call("PUT", path, editor, args, 200, "")
	})
	call("POST", collection, deploy, next, 200, "")
	lookup(next, deploy, 2)
	lookup(first, editor, 1)
	lookup(second, deploy, 1)

	for _, key := range []string{editor, deploy} {
		paths := call("GET", base+"/openapi", key, nil, 200, "")["paths"].(obj)
		if _, visible := paths["/write-fence"]; visible != (key == editor) {
			t.Error("write fence must be advertised only to the editor")
		}
		path, _ := paths["/releases/{sha256}"].(obj)
		if _, ok := path["get"]; !ok {
			t.Error("receipt missing from management OpenAPI")
		}
	}
	for _, role := range []string{"reader", "writer", "operation:publish"} {
		key := call("POST", base+"/keys", editor, obj{"role": role}, 200, "")["key"].(string)
		call("GET", collection+"/"+first.SHA256, key, nil, 403, "forbidden")
		paths := call("GET", base+"/openapi", key, nil, 200, "")["paths"].(obj)
		if _, ok := paths["/releases/{sha256}"]; ok {
			t.Errorf("receipt advertised to %s", role)
		}
	}
	call("GET", collection+"/"+first.SHA256, otherEditor, nil, 403, "forbidden")
	call("GET", "/v1/projects/"+other.ID+"/releases/"+first.SHA256, otherEditor, nil, 404, "release_receipt_not_found")
	for _, malformed := range []string{strings.Repeat("A", 64), first.SHA256[:63]} {
		call("GET", collection+"/"+malformed, editor, nil, 400, "invalid_receipt_digest")
	}

	t.Run("a guarded signed revision and its acquisition commit together", func(t *testing.T) {
		installed := call("GET", base+"/schema", editor, nil, 200, "")
		path := base + "/write-fence"
		generation := int64(call("GET", path, editor, nil, 200, "")["generation"].(float64))
		acquired := call("PUT", path, editor, obj{"active": true, "expected_generation": generation,
			"definition_version": 2, "definition_digest": installed["digest"]}, 200, "")
		binding := release.FenceBinding{Generation: generation + 1, FenceID: acquired["fence_id"].(string)}
		manifest := release.Manifest{Project: p.ID, Environment: "production", BaseVersion: 2, BaseDigest: installed["digest"].(string),
			Spec:       json.RawMessage(`{"resources":[{"name":"notes","fields":[{"name":"memo","type":"text","private":true}]}]}`),
			WriteFence: &binding, ExpiresAt: expires}
		env, err := release.Sign(manifest, signer)
		if err != nil {
			t.Fatal(err)
		}
		call("POST", collection, editor, env, 403, "forbidden")

		// Abort after the DDL, state, history and successor fence were all written
		// but before acknowledgement. Their transaction must restore the previous
		// trigger, version, columns and acquisition as a unit.
		stop := errors.New("stop before commit")
		err = db.WithFenceRevision(ctx, p.ID, func(tx *sql.Tx) error {
			st, err := fetch(ctx, tx)
			if err != nil {
				return err
			}
			req := httptest.NewRequest("POST", collection, nil).WithContext(ctx)
			req.SetPathValue("id", p.ID)
			var desired Definition
			if err := json.Unmarshal(manifest.Spec, &desired); err != nil {
				return err
			}
			if _, err := applyManifest(req, tx, st, manifest, desired, env.SHA256); err != nil {
				return err
			}
			return stop
		})
		if !errors.Is(err, stop) {
			t.Fatal(err)
		}
		if after := call("GET", path, editor, nil, 200, ""); after["fence_id"] != acquired["fence_id"] || after["definition_version"] != float64(2) {
			t.Fatal("uncommitted acquisition was left active")
		}
		call("GET", collection+"/"+env.SHA256, editor, nil, 404, "release_receipt_not_found")
		call("POST", base+"/data/notes", editor, obj{}, 409, "project_write_fenced")
		if after := call("POST", collection, deploy, env, 200, ""); after["version"] != float64(3) {
			t.Fatal("expected the third definition version")
		}
		lookup(env, editor, 3)
		if after := call("GET", path, editor, nil, 200, ""); after["active"] != true || after["fence_id"] == acquired["fence_id"] ||
			after["generation"] != float64(generation+2) || after["definition_version"] != float64(3) {
			t.Fatal("successful guarded release did not install a distinct successor acquisition")
		}
		call("POST", base+"/data/notes", editor, obj{}, 409, "project_write_fenced")
		if replay := call("POST", collection, deploy, env, 200, ""); replay["replayed"] != true || replay["version"] != float64(3) {
			t.Fatal("guarded release did not return the original receipt")
		}
	})

	// Replace this process's static signer without modifying global trust in the
	// shared test database. Old POSTs now fail while committed receipts persist.
	newPublic, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	handler = (&API{DB: db, Trust: newPublic}).Handler()
	call("POST", collection, deploy, first, 403, "invalid_release")
	lookup(first, deploy, 1)
	unaccepted := sign(empty, 3*time.Minute)
	call("POST", collection, deploy, unaccepted, 403, "invalid_release")
	call("GET", collection+"/"+unaccepted.SHA256, editor, nil, 404, "release_receipt_not_found")
}
