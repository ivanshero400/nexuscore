package server

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	"nexuscore/internal/release"
	"nexuscore/internal/store"
)

func TestFunctionConcurrency(t *testing.T) {
	if !reserveWorker("test-a") {
		t.Fatal("first reserve failed")
	}
	defer releaseWorker("test-a")
	if reserveWorker("test-a") {
		t.Fatal("per-project cap bypassed")
	}
	if !reserveWorker("test-b") {
		t.Fatal("independent project could not run")
	}
	defer releaseWorker("test-b")
	if reserveWorker("test-c") {
		t.Fatal("global cap bypassed")
	}
}
func TestFunctionHTTP(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" || runtime.GOOS != "linux" {
		t.Skip("requires a disposable PostgreSQL instance and Linux")
	}
	worker := filepath.Join(t.TempDir(), "nexus-worker")
	if out, err := exec.Command(filepath.Join(runtime.GOROOT(), "bin", "go"), "build", "-o", worker, "../../cmd/nexus-worker").CombinedOutput(); err != nil {
		t.Fatalf("worker build: %s", out)
	}
	db, err := store.Open(context.Background(), dsn)
	if err != nil {
		t.Fatal("database unavailable")
	}
	defer db.Close()
	pub, signer, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	const dashboardOrigin = "https://dashboard.example.test"
	t.Setenv("NEXUS_CORS_ORIGINS", dashboardOrigin)
	s := httptest.NewServer((&API{DB: db, Root: "test-only-root", Trust: pub}).Handler())
	defer s.Close()
	request := func(method, path, token, origin string, body any, status int) (obj, http.Header) {
		t.Helper()
		payload, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		req, err := http.NewRequest(method, s.URL+path, bytes.NewReader(payload))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Authorization", "Bearer "+token)
		if origin != "" {
			req.Header.Set("Origin", origin)
		}
		res, err := s.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		var out map[string]any
		if err = json.NewDecoder(res.Body).Decode(&out); err != nil {
			t.Fatal(err)
		}
		if status != res.StatusCode {
			t.Fatalf("%s %s: status %d; error %v", method, path, res.StatusCode, out["error"])
		}
		if status != 200 || !strings.Contains(path, "/functions/") {
			if res.Header.Get("Nexus-Definition-Version") != "" || strings.Contains(res.Header.Get("Access-Control-Expose-Headers"), "Nexus-Definition-Version") {
				t.Fatalf("%s %s returned invocation metadata on status %d", method, path, status)
			}
		}
		return out, res.Header
	}
	call := func(method, path, token string, body any, status int) obj {
		t.Helper()
		out, _ := request(method, path, token, dashboardOrigin, body, status)
		return out
	}
	project := call("POST", "/v1/projects", "test-only-root", map[string]string{"name": "wasm acceptance"}, 200)
	key := project["key"].(string)
	base := "/v1/projects/" + project["id"].(string)
	defer call("PATCH", base, "test-only-root", map[string]string{"status": "archived"}, 200)
	f := map[string]any{"arity": 1, "module": "AGFzbQEAAAABBgFgAX4BfgMCAQAHBwEDcnVuAAAKCQEHACAAQgJ+Cw==", "sha256": "78f8927fa9b304bc2c57e8d6eb10d5a6e310dc69e7953d0013ea5fbf90a87bb0"}
	spec := map[string]any{"resources": []any{}, "functions": map[string]any{"double": f}}
	t.Setenv("NEXUS_WORKER_BINARY", "")
	proposal := obj{"base_version": 0, "spec": spec}
	if got := call("POST", base+"/schema", key, proposal, 503)["error"].(map[string]any)["code"]; got != "worker_disabled" {
		t.Fatalf("install without validator: %v", got)
	}
	t.Setenv("NEXUS_WORKER_BINARY", filepath.Join(t.TempDir(), "absent-worker"))
	if got := call("POST", base+"/schema/plan", key, proposal, 503)["error"].(map[string]any)["code"]; got != "worker_unavailable" {
		t.Fatalf("plan with unavailable validator: %v", got)
	}
	t.Setenv("NEXUS_WORKER_BINARY", worker)
	call("POST", base+"/schema", key, proposal, 200)
	scoped := call("POST", base+"/keys", key, map[string]string{"role": "function:double"}, 200)["key"].(string)
	reader := call("POST", base+"/keys", key, map[string]string{"role": "reader"}, 200)["key"].(string)
	args := map[string]any{"args": []string{"21"}}
	checkResult := func(expected, version, origin string) {
		t.Helper()
		out, h := request("POST", base+"/functions/double", scoped, origin, args, 200)
		if len(out) != 1 || out["result"] != expected || h.Get("Nexus-Definition-Version") != version {
			t.Fatalf("expected result %s from project definition %s", expected, version)
		}
		if origin == dashboardOrigin {
			exposed := strings.Split(h.Get("Access-Control-Expose-Headers"), ", ")
			if h.Get("Access-Control-Allow-Origin") != origin || !slices.Contains(exposed, "Nexus-Definition-Version") || !slices.Contains(exposed, "Retry-After") {
				t.Fatal("allowlisted dashboard cannot read invocation metadata")
			}
		} else if h.Get("Access-Control-Allow-Origin") != "" || h.Get("Access-Control-Expose-Headers") != "" {
			t.Fatal("unexpected cross-origin access to invocation metadata")
		}
	}
	doc := call("GET", base+"/openapi", scoped, nil, 200)
	for _, part := range []string{"paths", "/functions/double", "post", "responses", "200", "headers", "Nexus-Definition-Version"} {
		doc, _ = doc[part].(obj)
		if doc == nil {
			t.Fatalf("function response contract missing %s", part)
		}
	}
	headerSchema, _ := doc["schema"].(obj)
	if doc["required"] != true || headerSchema["type"] != "integer" {
		t.Fatal("function response contract must require an integer definition version")
	}
	t.Setenv("NEXUS_WORKER_BINARY", "")
	call("POST", base+"/functions/double", scoped, args, 503)
	call("POST", base+"/schema/plan", key, obj{"base_version": 1, "spec": spec}, 200)
	if v := call("POST", base+"/schema", key, obj{"base_version": 1, "spec": spec}, 200)["version"]; v != float64(1) {
		t.Fatalf("unchanged definition advanced to %v", v)
	}
	if got := call("POST", base+"/freeze", key, obj{}, 503)["error"].(map[string]any)["code"]; got != "worker_disabled" {
		t.Fatalf("first freeze without validator: %v", got)
	}
	if mode := call("GET", base+"/schema", key, nil, 200)["mode"]; mode != "development" {
		t.Fatalf("mode after failed freeze: %v", mode)
	}
	t.Setenv("NEXUS_WORKER_BINARY", worker)
	checkResult("42", "1", dashboardOrigin)
	call("POST", base+"/functions/double", reader, args, 403)
	call("POST", base+"/functions/other", scoped, args, 403)
	call("POST", base+"/functions/double", scoped, map[string]any{"args": []string{}}, 400)
	opts := call("GET", base+"/schema", reader, nil, 200)["spec"].(map[string]any)
	if _, seen := opts["functions"]; seen {
		t.Fatal("reader received private module")
	}
	f["sha256"] = "invalid"
	call("POST", base+"/schema/plan", key, map[string]any{"base_version": 1, "spec": spec}, 400)
	f["sha256"] = "78f8927fa9b304bc2c57e8d6eb10d5a6e310dc69e7953d0013ea5fbf90a87bb0"
	frozen := call("POST", base+"/freeze", key, map[string]any{}, 200)
	t.Setenv("NEXUS_WORKER_BINARY", "")
	call("POST", base+"/freeze", key, obj{}, 200)
	t.Setenv("NEXUS_WORKER_BINARY", worker)
	call("POST", base+"/schema", key, map[string]any{"base_version": 1, "spec": spec}, 409)
	checkResult("42", "1", "https://unlisted.example.test")

	// Replace multiplier 2 with 3 in a signed release, keeping the calling key
	// and logical function name stable across the update.
	module, err := base64.StdEncoding.DecodeString(f["module"].(string))
	if err != nil {
		t.Fatal(err)
	}
	module[len(module)-3] = 3
	digest := sha256.Sum256(module)
	f["module"] = base64.StdEncoding.EncodeToString(module)
	f["sha256"] = hex.EncodeToString(digest[:])
	raw, err := json.Marshal(spec)
	if err != nil {
		t.Fatal(err)
	}
	envelope, err := release.Sign(release.Manifest{Project: project["id"].(string), Environment: "production", BaseVersion: 1, BaseDigest: frozen["digest"].(string), Spec: raw, ExpiresAt: time.Now().UTC().Add(time.Hour)}, signer)
	if err != nil {
		t.Fatal(err)
	}
	deploy := project["deploy_key"].(string)
	call("POST", base+"/releases", deploy, envelope, 200)
	checkResult("63", "2", dashboardOrigin)

	// Replace a legacy module with a guarded expression under the existing key.
	spec["functions"] = obj{"double": obj{"arity": 1, "expression": "require(arg0 > 0, arg0 * 4)"}}
	current := call("GET", base+"/schema", key, nil, 200)
	raw, err = json.Marshal(spec)
	if err != nil {
		t.Fatal(err)
	}
	envelope, err = release.Sign(release.Manifest{Project: project["id"].(string), Environment: "production", BaseVersion: 2, BaseDigest: current["digest"].(string), Spec: raw, ExpiresAt: time.Now().Add(time.Hour)}, signer)
	if err != nil {
		t.Fatal(err)
	}
	call("POST", base+"/releases", deploy, envelope, 200)
	checkResult("84", "3", "")
	call("POST", base+"/functions/double", scoped, obj{"args": []string{"0"}}, 422)
}
