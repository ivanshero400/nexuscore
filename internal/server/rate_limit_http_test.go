package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"testing"

	"nexuscore/internal/store"
)

func TestProjectRateLimitHTTPContract(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL")
	}
	const origin = "https://dashboard.example"
	const root = "fixture-operator"
	t.Setenv("NEXUS_CORS_ORIGINS", origin)
	db, err := store.Open(context.Background(), dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	handler := (&API{DB: db, Root: root}).Handler()
	call := func(method, path, credential, browserOrigin string, input obj, status int) (obj, http.Header) {
		t.Helper()
		payload, err := json.Marshal(input)
		if err != nil {
			t.Fatal(err)
		}
		req := httptest.NewRequest(method, path, bytes.NewReader(payload))
		req.Header.Set("Authorization", "Bearer "+credential)
		req.Header.Set("Origin", browserOrigin)
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		if rec.Code != status {
			t.Fatalf("%s %s returned %d, expected %d", method, path, rec.Code, status)
		}
		var value obj
		if err = json.Unmarshal(rec.Body.Bytes(), &value); err != nil {
			t.Fatal(err)
		}
		return value, rec.Header()
	}
	project, _ := call("POST", "/v1/projects", root, "", obj{"name": "browser quota contract"}, 200)
	projectPath := "/v1/projects/" + project["id"].(string)
	defer call("PATCH", projectPath, root, "", obj{"status": "archived"}, 200)
	editor := project["key"].(string)
	schema, _ := call("GET", projectPath+"/schema", editor, "", nil, 200)
	resources := []obj{{"name": "items", "fields": []obj{{"name": "label", "type": "text"}}}}
	call("POST", projectPath+"/schema", editor, "", obj{"base_version": schema["version"], "spec": obj{"resources": resources}}, 200)
	doc, _ := call("GET", projectPath+"/openapi", editor, "", nil, 200)
	objectAt := func(document obj, path ...string) obj {
		t.Helper()
		for _, name := range path {
			next, ok := document[name].(obj)
			if !ok {
				t.Fatalf("missing object at %v", path)
			}
			document = next
		}
		return document
	}
	ref := objectAt(doc, "paths", "/data/items", "get", "responses", "429")
	if ref["$ref"] != "#/components/responses/TooManyRequests" {
		t.Fatal("generated read operation lacks its rate limit contract")
	}
	response := objectAt(doc, "components", "responses", "TooManyRequests")
	delay := objectAt(response, "headers", "Retry-After", "schema")
	if delay["type"] != "integer" || delay["minimum"] != float64(1) {
		t.Fatal("generated Retry-After must specify positive seconds")
	}
	detail := objectAt(response, "content", "application/json", "schema", "properties", "error", "properties")
	if objectAt(detail, "code")["type"] != "string" || objectAt(detail, "message")["type"] != "string" {
		t.Fatal("generated 429 lacks structured error details")
	}
	before, _ := call("GET", projectPath+"/metrics", editor, "", nil, 200)
	call("PATCH", projectPath, root, "", obj{"rate_limit_per_minute": 1}, 200)
	origins := []string{origin, "https://unlisted.example", ""}
	for _, requestOrigin := range origins {
		body, header := call("GET", projectPath+"/data/items", editor, requestOrigin, nil, 429)
		seconds, err := strconv.Atoi(header.Get("Retry-After"))
		if err != nil || seconds < 1 || seconds > 60 || objectAt(body, "error")["code"] != "rate_limited" {
			t.Fatal("invalid project budget response")
		}
		if requestOrigin == origin {
			if header.Get("Access-Control-Allow-Origin") != origin || header.Get("Access-Control-Expose-Headers") != "Retry-After" {
				t.Fatal("allowlisted dashboard cannot read Retry-After")
			}
		} else if header.Get("Access-Control-Allow-Origin") != "" || header.Get("Access-Control-Expose-Headers") != "" {
			t.Fatal("unlisted origin received CORS response headers")
		}
	}
	call("PATCH", projectPath, root, "", obj{"rate_limit_per_minute": 1000}, 200)
	after, _ := call("GET", projectPath+"/metrics", editor, "", nil, 200)
	if after["rate_limited_since_start"].(float64)-before["rate_limited_since_start"].(float64) != float64(len(origins)) {
		t.Fatal("project metrics omitted or double-counted quota rejections")
	}
}
