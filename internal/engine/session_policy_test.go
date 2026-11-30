package engine

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"
	"time"
)

func TestPostgresSessionGrantReferencesAndOwnership(t *testing.T) {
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
	ns := fmt.Sprintf("session_policy_test_%d", time.Now().UnixNano())
	for _, sql := range []string{"CREATE SCHEMA " + ns, "SET LOCAL search_path TO " + ns} {
		if _, err = tx.ExecContext(ctx, sql); err != nil {
			t.Fatal(err)
		}
	}

	spec := Spec{Resources: []Resource{
		{Name: "books", OwnerField: "seller", Fields: []Field{
			{Name: "seller", Type: "uuid", Required: true, Private: true},
			{Name: "title", Type: "text", Required: true}, {Name: "listed", Type: "boolean", Required: true},
		}},
		{Name: "catalog", Fields: []Field{{Name: "book", Type: "uuid", References: "books", Required: true}}},
	}}
	role := map[string]Grant{
		"books":   {Methods: []string{"GET", "POST", "PATCH", "DELETE"}, Fields: []string{"title"}, Match: map[string]any{"listed": true}},
		"catalog": {Methods: []string{"GET", "POST"}, Fields: []string{"book"}},
	}
	policies := Policies{"seller": role}
	if err := Apply(ctx, tx, Spec{}, spec); err != nil {
		t.Fatal(err)
	}
	const alice = "ebb1401b-7b2b-435b-b7be-cac374798882"
	const bob = "fbf70f06-43eb-4a6e-8678-9ebe17f7840b"
	post := func(user, resource string, body map[string]any) (any, error) {
		return SessionPolicyRecords(ctx, tx, spec, policies, "seller", user, resource, "", "POST", nil, body)
	}
	create := func(user, resource string, body map[string]any) map[string]any {
		t.Helper()
		result, err := post(user, resource, body)
		if err != nil {
			t.Fatal(err)
		}
		return result.(map[string]any)
	}
	requireStatus := func(err error, status int) {
		t.Helper()
		var e *Error
		if !errors.As(err, &e) || e.Status != status {
			t.Fatalf("expected %d; got %v", status, err)
		}
	}

	book := create(alice, "books", map[string]any{"title": "A"})
	if len(book) != 2 || book["title"] != "A" {
		t.Fatal("unexpected fields", book)
	}
	otherBook := create(bob, "books", map[string]any{"title": "B"})
	unlisted, err := Records(ctx, tx, spec, "books", "", "POST", nil, map[string]any{
		"title": "withdrawn", "seller": alice, "listed": false,
	}, true)
	if err != nil {
		t.Fatal(err)
	}
	for _, inaccessible := range []any{otherBook["id"], unlisted.(map[string]any)["id"]} {
		for _, method := range []string{"GET", "PATCH", "DELETE"} {
			_, err := SessionPolicyRecords(ctx, tx, spec, policies, "seller", alice, "books", inaccessible.(string), method, nil, map[string]any{"title": "edit"})
			requireStatus(err, 404)
		}
	}

	// Policy values may include a fixed owner in addition to the verified actor.
	role["books"].Match["seller"] = strings.ToUpper(alice)
	create(alice, "books", map[string]any{"title": "A2"})
	_, err = post(bob, "books", map[string]any{"title": "unavailable"})
	requireStatus(err, 403)
	delete(role["books"].Match, "seller")
	_, err = post(alice, "books", map[string]any{"title": "A", "seller": bob})
	requireStatus(err, 400)

	create(alice, "catalog", map[string]any{"book": book["id"]})
	create(bob, "catalog", map[string]any{"book": otherBook["id"]})
	_, err = post(alice, "catalog", map[string]any{"book": otherBook["id"]})
	requireStatus(err, 400)
	// A project-managed foreign key supplied by a static policy is also an end-user write.
	role["catalog"] = Grant{Methods: []string{"POST"}, Match: map[string]any{"book": otherBook["id"]}}
	_, err = post(alice, "catalog", map[string]any{})
	requireStatus(err, 400)
	role["catalog"] = Grant{Methods: []string{"GET"}, Fields: []string{"book"}}

	page, _, err := RelatedPage(ctx, tx, spec, policies, "session:seller", alice, Query{
		Resource: "catalog", Fields: []string{"book"}, Limit: 10,
		Include: []QueryRelation{{Via: "book", Fields: []string{"title"}}},
	}, "")
	if err != nil || len(page.Items) != 2 {
		t.Fatal(page, err)
	}
	var visible, hidden int
	for _, item := range page.Items {
		related := string(item.Related["book"])
		switch related {
		case "":
			hidden++
		case `{"title":"A"}`:
			visible++
		default:
			t.Fatal("unexpected related projection", related)
		}
	}
	if visible != 1 || hidden != 1 {
		t.Fatal("child ownership filter", page)
	}
}

func TestSessionAndServiceQueryScopes(t *testing.T) {
	const owner = "82d98108-304a-4d89-a015-6eeceb0d6e5a"
	r := Resource{Name: "titles", OwnerField: "owner", Fields: []Field{
		{Name: "owner", Type: "uuid", Private: true}, {Name: "name", Type: "text"}, {Name: "listed", Type: "boolean"},
	}}
	policies := Policies{"seller": {"titles": {Methods: []string{"GET"}, Fields: []string{"name"}, Match: map[string]any{"listed": true}}}}
	for _, tc := range []struct {
		role       string
		predicates string
	}{
		{"session:seller", `"owner" = $1::text::uuid AND "listed" = $2::text::boolean`},
		{"role:seller", `"listed" = $1::text::boolean`},
		{"user", `"owner" = $1::text::uuid`},
	} {
		view, clauses, err := queryAccess(r, policies, tc.role, owner, &bindings{})
		if err != nil || strings.Join(clauses, " AND ") != tc.predicates {
			t.Errorf("%s: %v %v", tc.role, clauses, err)
		}
		if _, exposed := view.visible["owner"]; exposed {
			t.Errorf("%s exposed private owner", tc.role)
		}
	}
	_, _, err := queryAccess(r, policies, "session:seller", "", &bindings{})
	if err == nil {
		t.Fatal("session role accepted without an authenticated user")
	}
}
