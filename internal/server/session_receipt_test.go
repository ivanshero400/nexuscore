package server

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"testing"
	"time"

	"nexuscore/internal/engine"
)

func TestSessionReceiptProjection(t *testing.T) {
	for _, tc := range []struct {
		fields string
		added  bool
	}{
		{"", false}, {"id", false}, {"title,id", false}, {"title", true},
	} {
		q := url.Values{}
		if tc.fields != "" {
			q.Set("fields", tc.fields)
		}
		added := addSessionReceiptID(q)
		if added != tc.added {
			t.Fatalf("fields %q added=%v", tc.fields, added)
		}
		row := map[string]any{"id": "123", "title": "Book"}
		raw, err := encodeSessionReceipt(row, added)
		if err != nil {
			t.Fatal(err)
		}
		var stored sessionReceipt
		if err = json.Unmarshal(raw, &stored); err != nil {
			t.Fatal(err)
		}
		var projection map[string]any
		if err = json.Unmarshal(stored.Result, &projection); err != nil {
			t.Fatal(err)
		}
		_, storedID := projection["id"]
		_, responseID := row["id"]
		if stored.ID != "123" || added == storedID || storedID != responseID {
			t.Fatal("wrong record projection", stored, row)
		}
	}
}

func TestPostgresSessionReceiptCurrentRow(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL")
	}
	db, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	ns := fmt.Sprintf("receipt_scope_%d", time.Now().UnixNano())
	for _, stmt := range []string{"CREATE SCHEMA " + ns, "SET LOCAL search_path TO " + ns} {
		if _, err = tx.ExecContext(ctx, stmt); err != nil {
			t.Fatal(err)
		}
	}
	spec := engine.Spec{Resources: []engine.Resource{{Name: "books", OwnerField: "owner", Fields: []engine.Field{
		{Name: "owner", Type: "uuid", Required: true, Private: true}, {Name: "title", Type: "text", Required: true}, {Name: "listed", Type: "boolean", Required: true},
	}}}}
	if err := engine.Apply(ctx, tx, engine.Spec{}, spec); err != nil {
		t.Fatal(err)
	}
	const alice = "5a5dfed1-91b2-4442-a9f4-f9cecf3f839a"
	const bob = "77b389b0-9dff-4365-8aa6-33be2d52eba9"
	grant := engine.Grant{Methods: []string{"POST"}, Fields: []string{"title"}, Match: map[string]any{"listed": true}}
	reply, err := engine.SessionPolicyRecords(ctx, tx, spec, engine.Policies{"seller": {"books": grant}}, "seller", alice, "books", "", "POST", nil, map[string]any{"title": "Book"})
	if err != nil {
		t.Fatal(err)
	}
	id := reply.(map[string]any)["id"].(string)
	raw, err := encodeSessionReceipt(reply, true)
	if err != nil {
		t.Fatal(err)
	}
	check := func(status int) {
		t.Helper()
		result, err := replaySessionReceipt(ctx, tx, spec, grant, alice, "books", "POST", raw)
		if status == 200 {
			if err != nil || string(result.(json.RawMessage)) != `{"title":"Book"}` {
				t.Fatal(result, err)
			}
		} else {
			var problem *engine.Error
			if !errors.As(err, &problem) || problem.Status != status || result != nil {
				t.Fatal(result, err)
			}
		}
	}
	check(200)
	for _, step := range []struct {
		change map[string]any
		status int
	}{
		{map[string]any{"owner": bob}, 404},
		{map[string]any{"owner": alice, "listed": false}, 404},
		{map[string]any{"listed": true, "title": "Revised"}, 200},
	} {
		if _, err := engine.Records(ctx, tx, spec, "books", id, "PATCH", nil, step.change, true); err != nil {
			t.Fatal(err)
		}
		check(step.status)
	}
	if _, err := engine.Records(ctx, tx, spec, "books", id, "DELETE", nil, nil, true); err != nil {
		t.Fatal(err)
	}
	check(404)
}
