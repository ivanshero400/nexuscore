package server

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/http/httptest"
	"os"
	"testing"
	"time"

	"nexuscore/internal/store"
)

func TestProjectKeyWithSessionPrefix(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("could not open disposable control database")
	}
	defer db.Close()
	project := func(name string) string {
		t.Helper()
		p, _, _, err := db.Create(ctx, name)
		if err != nil {
			t.Fatal("could not provision fixture project")
		}
		return p.ID
	}
	own := project("session-prefix-key-owner")
	other := project("session-prefix-key-neighbour")
	defer func() {
		if _, err := db.Control.ExecContext(ctx, "UPDATE nexus_control.projects SET status='archived' WHERE id IN ($1,$2)", own, other); err != nil {
			t.Error("could not archive fixture projects")
		}
	}()

	register := func(role string) string {
		t.Helper()
		// Keep the canonical encoding of 32 bytes, including its final padding bits.
		body := base64.RawURLEncoding.EncodeToString(store.Random(32))
		key := "nu_" + body[3:]
		digest := sha256.Sum256([]byte(key))
		_, err := db.Control.ExecContext(ctx, "INSERT INTO nexus_control.keys(id,project,digest,role) VALUES($1,$2,$3,$4)",
			hex.EncodeToString(store.Random(12)), own, digest[:], role)
		if err != nil {
			t.Fatal("could not register scoped fixture key")
		}
		return key
	}
	editor, reader := register("editor"), register("reader")
	handler := (&API{DB: db}).Handler()
	check := func(label, id, route, key string, want int) {
		t.Helper()
		r := httptest.NewRequest("GET", "/v1/projects/"+id+route, nil).WithContext(ctx)
		r.Header.Set("Authorization", "Bearer "+key)
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, r)
		var failure struct {
			Error struct{ Code string } `json:"error"`
		}
		code := ""
		if response.Code != 200 {
			_ = json.Unmarshal(response.Body.Bytes(), &failure)
			switch failure.Error.Code {
			case "forbidden", "invalid_credentials", "not_found", "database_unavailable", "rate_limited", "internal_error":
				code = failure.Error.Code
			default:
				code = "other"
			}
		}
		if response.Code != want || want == 403 && code != "forbidden" {
			t.Errorf("%s returned HTTP %d (%s), expected HTTP %d", label, response.Code, code, want)
		}
	}
	check("editor lists own keys", own, "/keys", editor, 200)
	check("reader sees own schema", own, "/schema", reader, 200)
	check("reader cannot list own keys", own, "/keys", reader, 403)
	check("editor cannot list neighbour keys", other, "/keys", editor, 403)
	check("reader cannot read neighbour schema", other, "/schema", reader, 403)
}
