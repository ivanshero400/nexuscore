package main

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"nexuscore/internal/release"
)

func TestCompileSource(t *testing.T) {
	const yaml = "resources:\n  - name: products\n    fields:\n      - name: price\n        type: decimal\n        required: true\n"
	raw, err := source("-", strings.NewReader(yaml))
	if err != nil || !json.Valid(raw) || !bytes.Contains(raw, []byte(`"required":true`)) {
		t.Fatalf("compile failed: %s %v", raw, err)
	}
	invalid := []string{
		"resources: []\nresources: []", `{"resources":[],"resources":[]}`,
		"resources: &x []\nother: *x", "resources: !!seq []", "resources: []\n---\nresources: []",
		"resources: [{name: duplicate, fields: [{name: id, type: text}]}]",
		"resources: [{name: products, fields: [{name: sku, type: unknown}]}]",
		"resources: []\nunrecognized: []", "resources: []\n1: null",
		strings.Repeat(" ", maxSource+1), "resources: " + strings.Repeat("[", 70) + strings.Repeat("]", 70),
	}
	for i, sample := range invalid {
		if _, err := source("-", strings.NewReader(sample)); err == nil {
			t.Fatalf("accepted invalid source %d", i)
		}
	}
}

func TestSafeOriginAndFlow(t *testing.T) {
	key := "test-project-credential"
	calls := map[string]int{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls[r.Method+" "+r.URL.RequestURI()]++
		auth := r.Header.Get("Authorization")
		if strings.HasPrefix(r.URL.Path, "/v1/guides/") {
			if auth != "" {
				t.Error("public guide sent a credential")
			}
			io.WriteString(w, `{"topics":["first-run"]}`)
			return
		}
		if auth != "Bearer "+key {
			t.Error("missing project credential")
		}
		switch {
		case r.URL.Path == "/v1/projects/project/schema" && r.Method == "GET":
			io.WriteString(w, `{"mode":"production","version":3,"release_target":"staging","digest":"`+strings.Repeat("a", 64)+`","spec":{"resources":[]}}`)
		case r.URL.Path == "/v1/projects/project/schema/plan":
			var in struct {
				Base int `json:"base_version"`
			}
			if json.NewDecoder(r.Body).Decode(&in) != nil || in.Base != 3 {
				t.Error("incorrect base version")
			}
			io.WriteString(w, `{"base_version":3}`)
		default:
			w.WriteHeader(409)
			io.WriteString(w, `{"error":{"code":"production_frozen"}}`)
		}
	}))
	defer server.Close()
	env := map[string]string{"NEXUS_URL": server.URL, "NEXUS_PROJECT_ID": "project", "NEXUS_PROJECT_KEY": key}
	get := func(k string) string { return env[k] }
	path := filepath.Join(t.TempDir(), "manifest.json")
	now := time.Now().UTC()
	var output bytes.Buffer
	run := func(args ...string) error {
		return execute(args, strings.NewReader("resources: []"), &output, get, now)
	}
	if err := run("guide"); err != nil {
		t.Fatal(err)
	}
	if err := run("schema", "products"); err != nil {
		t.Fatal(err)
	}
	if err := run("plan", "-"); err != nil {
		t.Fatal(err)
	}
	if err := run("apply", "-"); err == nil {
		t.Fatal("blind apply accepted")
	}
	if err := run("apply", "-base", "3", "-"); err == nil || !strings.Contains(err.Error(), "production_frozen") {
		t.Fatalf("expected core error: %v", err)
	}
	if err := run("manifest", "-out", path, "-ttl", "1h", "-"); err != nil {
		t.Fatal(err)
	}
	if err := run("manifest", "-out", path, "-"); err == nil {
		t.Fatal("overwrote manifest")
	}
	if calls["GET /v1/projects/project/schema?resource=products"] != 1 || bytes.Contains(output.Bytes(), []byte(key)) {
		t.Fatal("unexpected projection or credential disclosure")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var m release.Manifest
	if err = json.Unmarshal(raw, &m); err != nil || m.BaseVersion != 3 || m.Environment != "staging" || m.BaseDigest != strings.Repeat("a", 64) {
		t.Fatalf("bad manifest: %v", err)
	}
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	e, err := release.Sign(m, priv)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = release.Verify(e, pub, now); err != nil {
		t.Fatal(err)
	}
	guarded := filepath.Join(t.TempDir(), "guarded.json")
	id := strings.Repeat("b", 32)
	if err := run("manifest", "-out", guarded, "-fence-id", id, "-"); err == nil {
		t.Fatal("accepted a fence without a generation")
	}
	if err := run("manifest", "-out", guarded, "-fence-generation", "7", "-fence-id", id, "-"); err != nil {
		t.Fatal(err)
	}
	raw, err = os.ReadFile(guarded)
	if err != nil || json.Unmarshal(raw, &m) != nil || m.WriteFence == nil ||
		m.WriteFence.FenceID != id || m.WriteFence.Generation != 7 {
		t.Fatal("guarded manifest does not describe the selected handoff")
	}
	for _, bad := range []string{"http://example.org", "https://secret@example.org", "https://example.org/path", "https://example.org/?key=a", "https://example.org/#token"} {
		env["NEXUS_URL"] = bad
		if _, err := connect(get, true); err == nil {
			t.Fatalf("accepted %s", bad)
		}
	}
}
