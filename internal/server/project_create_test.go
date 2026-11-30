package server

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
	"nexuscore/internal/store"
)

func TestPostgresProjectCreationReplay(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("set NEXUS_TEST_DSN to a disposable PostgreSQL instance with CREATEDB and CREATEROLE")
	}
	cfg, e := pgx.ParseConfig(dsn)
	if e != nil {
		t.Fatal("invalid test DSN")
	}
	admin := stdlib.OpenDB(*cfg)
	defer admin.Close()
	control := fmt.Sprintf("create_test_%d", time.Now().UnixNano())
	if _, e = admin.Exec("CREATE DATABASE " + control); e != nil {
		t.Fatal(e)
	}
	defer func() {
		if _, err := admin.Exec("DROP DATABASE " + control + " WITH (FORCE)"); err != nil {
			t.Error(err)
		}
	}()
	cfg.Database = control
	controlDB := stdlib.OpenDB(*cfg)
	defer controlDB.Close()
	storeDSN := dsn + " dbname=" + control
	if strings.HasPrefix(dsn, "postgres://") || strings.HasPrefix(dsn, "postgresql://") {
		address, e := url.Parse(dsn)
		if e != nil {
			t.Fatal("invalid test database URL")
		}
		address.Path = "/" + control
		storeDSN = address.String()
	}
	ctx := context.Background()
	db, e := store.Open(ctx, storeDSN)
	if e != nil {
		t.Fatal(e)
	}
	defer db.Close()
	randText := func() string {
		var b [32]byte
		if _, err := rand.Read(b[:]); err != nil {
			t.Fatal(err)
		}
		return hex.EncodeToString(b[:])
	}
	authority, key := randText(), randText()
	api := &API{DB: db, Root: authority}
	httpServer := httptest.NewServer(api.Handler())
	defer httpServer.Close()
	defer func() {
		rows, err := db.Control.Query("SELECT id FROM nexus_control.projects")
		if err != nil {
			t.Error(err)
			return
		}
		var ids []string
		for rows.Next() {
			var id string
			if err = rows.Scan(&id); err != nil {
				t.Error(err)
				break
			}
			ids = append(ids, id)
		}
		rows.Close()
		for _, id := range ids {
			if !regexp.MustCompile("^[0-9a-f]{24}$").MatchString(id) {
				t.Error("invalid generated namespace")
				continue
			}
			for _, stmt := range []string{"DROP DATABASE IF EXISTS nx_" + id + " WITH (FORCE)", "DROP ROLE IF EXISTS nr_" + id, "DROP ROLE IF EXISTS nm_" + id} {
				if _, err = admin.Exec(stmt); err != nil {
					t.Error(err)
				}
			}
		}
	}()
	type response struct {
		Status int
		Value  map[string]any
		Err    error
	}
	post := func(base, authority, name, key string, discard bool) response {
		b, _ := json.Marshal(map[string]string{"name": name})
		req, _ := http.NewRequest("POST", base+"/v1/projects", bytes.NewReader(b))
		req.Header.Set("Authorization", "Bearer "+authority)
		req.Header.Set("Content-Type", "application/json")
		if key != "" {
			req.Header.Set("Idempotency-Key", key)
		}
		res, err := http.DefaultClient.Do(req)
		if err != nil {
			return response{Err: err}
		}
		defer res.Body.Close()
		var val map[string]any
		if discard {
			_, err = io.Copy(io.Discard, res.Body)
		} else {
			err = json.NewDecoder(res.Body).Decode(&val)
		}
		return response{Status: res.StatusCode, Value: val, Err: err}
	}
	const clients = 6
	gate := make(chan struct{})
	out := make(chan response, clients)
	for i := 0; i < clients; i++ {
		go func(discard bool) { <-gate; out <- post(httpServer.URL, authority, "same project", key, discard) }(i == 0)
	}
	close(gate)
	var first map[string]any
	for i := 0; i < clients; i++ {
		r := <-out
		if r.Err != nil || r.Status != 200 {
			t.Fatalf("concurrent request failed (HTTP %d)", r.Status)
		}
		if r.Value == nil {
			continue
		}
		if first == nil {
			first = r.Value
		}
		if r.Value["id"] != first["id"] || r.Value["key"] != first["key"] || r.Value["deploy_key"] != first["deploy_key"] {
			t.Fatal("retry produced different bootstrap credentials")
		}
	}
	if r := post(httpServer.URL, authority, "different project", key, false); r.Status != 409 {
		t.Fatalf("changed request returned HTTP %d", r.Status)
	}
	id, ok := first["id"].(string)
	if !ok {
		t.Fatal("no project")
	}
	for key, role := range map[string]string{"key": "editor", "deploy_key": "deploy"} {
		k, ok := first[key].(string)
		if !ok {
			t.Fatal("missing credential")
		}
		c, e := db.Auth(ctx, id, k)
		if e != nil || c.Role != role {
			t.Fatal("invalid recovered credential")
		}
	}
	var projects, keys int
	var family, env string
	var digest []byte
	if e = controlDB.QueryRow("SELECT (SELECT count(*) FROM nexus_control.projects),(SELECT count(*) FROM nexus_control.keys),family,environment,creation_key_digest FROM nexus_control.projects WHERE id=$1", id).Scan(&projects, &keys, &family, &env, &digest); e != nil {
		t.Fatal(e)
	}
	sum := sha256.Sum256([]byte(key))
	if projects != 1 || keys != 2 || family != id || env != "primary" || !bytes.Equal(digest, sum[:]) {
		t.Fatal("invalid receipt, credential count or primary family")
	}
	// Renames retain the original request identity. A new server instance can
	// replay it. A rotated operator secret does not mint replacement credentials.
	if _, e = db.Control.Exec("UPDATE nexus_control.projects SET name='renamed' WHERE id=$1", id); e != nil {
		t.Fatal(e)
	}
	db2, e := store.Open(ctx, storeDSN)
	if e != nil {
		t.Fatal(e)
	}
	defer db2.Close()
	server2 := httptest.NewServer((&API{DB: db2, Root: authority}).Handler())
	defer server2.Close()
	if r := post(server2.URL, authority, "same project", key, false); r.Status != 200 || r.Value["key"] != first["key"] || r.Value["name"] != "same project" {
		t.Fatal("post-restart replay failed")
	}
	rotated := randText()
	server3 := httptest.NewServer((&API{DB: db2, Root: rotated}).Handler())
	defer server3.Close()
	if r := post(server3.URL, rotated, "same project", key, false); r.Status != 200 || r.Value["credentials_available"] != false || r.Value["id"] != id || r.Value["key"] != nil {
		t.Fatal("rotation produced new credentials")
	}
	if e = db.Control.QueryRow("SELECT count(*) FROM nexus_control.keys").Scan(&keys); e != nil || keys != 2 {
		t.Fatal("replay issued credentials")
	}
	if r := post(server2.URL, authority, "same project", "", false); r.Status != 200 || r.Value["id"] == id {
		t.Fatal("unkeyed creation was incorrectly coalesced")
	}
}
