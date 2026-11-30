package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"nexuscore/internal/store"
)

func TestCacheLiveHTTP(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires a disposable PostgreSQL instance")
	}
	ctx := context.Background()
	db, e := store.Open(ctx, dsn)
	if e != nil {
		t.Fatal("database unavailable", e)
	}
	defer db.Close()
	s := httptest.NewServer((&API{DB: db, Root: "test-cache-root"}).Handler())
	defer s.Close()
	type answer struct {
		status int
		body   map[string]any
		err    error
	}
	request := func(method, path, token string, payload any) answer {
		raw, e := json.Marshal(payload)
		if e != nil {
			return answer{err: e}
		}
		req, e := http.NewRequest(method, s.URL+path, bytes.NewReader(raw))
		if e != nil {
			return answer{err: e}
		}
		req.Header.Set("Authorization", "Bearer "+token)
		resp, e := s.Client().Do(req)
		if e != nil {
			return answer{err: e}
		}
		defer resp.Body.Close()
		var result map[string]any
		e = json.NewDecoder(resp.Body).Decode(&result)
		return answer{resp.StatusCode, result, e}
	}
	call := func(method, path, token string, payload any, status int) map[string]any {
		t.Helper()
		a := request(method, path, token, payload)
		if a.status != status || a.err != nil {
			t.Fatalf("%s %s: got %d (%v) error %v", method, path, a.status, a.err, a.body["error"])
		}
		return a.body
	}
	newProject := func() (string, string) {
		t.Helper()
		v := call("POST", "/v1/projects", "test-cache-root", map[string]string{"name": "cache acceptance"}, 200)
		return v["id"].(string), v["key"].(string)
	}
	id, editor := newProject()
	id2, editor2 := newProject()
	base := "/v1/projects/" + id
	two := "/v1/projects/" + id2
	defer call("PATCH", base, "test-cache-root", map[string]string{"status": "archived"}, 200)
	defer call("PATCH", two, "test-cache-root", map[string]string{"status": "archived"}, 200)
	key := call("POST", base+"/keys", editor, map[string]string{"role": "cache:profile"}, 200)["key"].(string)
	otherKey := call("POST", base+"/keys", editor, map[string]string{"role": "cache:other"}, 200)["key"].(string)
	reader := call("POST", base+"/keys", editor, map[string]string{"role": "reader"}, 200)["key"].(string)
	p := base + "/cache/profile/user_1"
	value := map[string]any{"value": map[string]any{"name": "sample"}, "ttl_seconds": 60, "if_version": "absent"}
	first := call("PUT", p, key, value, 200)["version"].(string)
	call("PUT", p, key, value, 409)
	call("GET", p, reader, nil, 403)
	call("GET", p, otherKey, nil, 403)
	call("GET", two+"/cache/profile/user_1", key, nil, 403)
	call("GET", two+"/cache/profile/user_1", editor2, nil, 404)
	seen := call("GET", p, key, nil, 200)
	if seen["version"] != first || seen["value"].(map[string]any)["name"] != "sample" {
		t.Fatal("cache round trip")
	}
	call("PUT", p, key, map[string]any{"value": 1, "ttl_seconds": 10, "if_version": nil}, 400)
	call("PUT", p, key, map[string]any{"value": strings.Repeat("x", maxCacheValue), "ttl_seconds": 10}, 400)
	value["if_version"] = first
	ch := make(chan answer, 2)
	for i := 0; i < 2; i++ {
		go func() { ch <- request("PUT", p, key, value) }()
	}
	wins, conflicts := 0, 0
	for i := 0; i < 2; i++ {
		a := <-ch
		switch a.status {
		case 200:
			wins++
		case 409:
			conflicts++
		default:
			t.Fatal(a.status, a.err)
		}
	}
	if wins != 1 || conflicts != 1 {
		t.Fatal("CAS race", wins, conflicts)
	}
	call("DELETE", p+"?if_version="+first, key, nil, 409)
	call("DELETE", p+"?if_version=%zz", key, nil, 400)
	second := call("PUT", p, key, map[string]any{"value": nil, "ttl_seconds": 1}, 200)["version"].(string)
	time.Sleep(1100 * time.Millisecond)
	call("GET", p, key, nil, 404)
	v := call("PUT", p, key, map[string]any{"value": "new", "ttl_seconds": 30, "if_version": "absent"}, 200)
	if v["version"] == second {
		t.Fatal("version reused after expiry")
	}
	call("PUT", p, key, map[string]any{"value": 1, "ttl_seconds": 1, "if_version": second}, 409)
	call("DELETE", p+"?if_version="+v["version"].(string), key, nil, 200)
	// Seed only this disposable project's ephemeral store to place it one
	// HTTP operation away from each quota; the races below use separate keys.
	fixture := func(sql string) {
		t.Helper()
		tx, e := db.BeginCache(ctx, id)
		if e != nil {
			t.Fatal(e)
		}
		defer tx.Rollback()
		if _, e = tx.ExecContext(ctx, sql); e != nil {
			t.Fatal(e)
		}
		if e = tx.Commit(); e != nil {
			t.Fatal(e)
		}
	}
	fixture(fmt.Sprintf(`INSERT INTO nexus.cache_entries(namespace,key,value,version,expires_at) SELECT 'fixture',i::text,convert_to('null','UTF8'),md5(i::text),now()+interval '5 minutes' FROM generate_series(1,%d) i`, maxCacheEntries-1))
	value = map[string]any{"value": "a", "ttl_seconds": 30}
	go func() { ch <- request("PUT", base+"/cache/profile/last", key, value) }()
	go func() { ch <- request("PUT", base+"/cache/other/last", otherKey, value) }()
	wins, full := 0, 0
	for i := 0; i < 2; i++ {
		a := <-ch
		switch a.status {
		case 200:
			wins++
		case 429:
			full++
		default:
			t.Fatal(a.status, a.err)
		}
	}
	if wins != 1 || full != 1 {
		t.Fatal("quota race", wins, full)
	}
	fixture(`DELETE FROM nexus.cache_entries; INSERT INTO nexus.cache_entries(namespace,key,value,version,expires_at) SELECT 'fixture',i::text,convert_to('"'||repeat('a',16382)||'"','UTF8'),md5(i::text),now()+interval '5 minutes' FROM generate_series(1,512) i`)
	call("PUT", p, key, value, 429)
}
