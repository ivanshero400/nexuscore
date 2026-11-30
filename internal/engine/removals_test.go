package engine

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"reflect"
	"testing"
	"time"
)

func removalDefinitions() (Spec, Spec) {
	old := Spec{Resources: []Resource{
		{ID: "order", Name: "orders", Fields: []Field{{Name: "product", Type: "uuid", References: "products"}}},
		{ID: "product", Name: "products", Fields: []Field{{Name: "order", Type: "uuid", References: "orders"}}},
		{ID: "setting", Name: "settings", Fields: []Field{{Name: "label", Type: "text"}, {ID: "note", Name: "secret_note", Type: "text", Private: true}}},
	}}
	next := Spec{Resources: []Resource{{ID: "setting", Name: "settings", Fields: []Field{{Name: "label", Type: "text"}}}}}
	return old, next
}

func TestRemovalApproval(t *testing.T) {
	old, next := removalDefinitions()
	p, err := RemovalPlan(old, next)
	if err != nil {
		t.Fatal(err)
	}
	want := []Removal{{Kind: "resource", Resource: "orders", ResourceID: "order"}, {Kind: "resource", Resource: "products", ResourceID: "product"}, {Kind: "field", Resource: "settings", ResourceID: "setting", Field: "secret_note", FieldID: "note"}}
	if !reflect.DeepEqual(p.Removals, want) || len(p.Digest) != 64 {
		t.Fatal(p)
	}
	again, err := RemovalPlan(old, next)
	if err != nil || again.Digest != p.Digest {
		t.Fatal("unstable digest")
	}
	var failure *Error
	if err := ApplyWithRemovals(context.Background(), nil, old, next, ""); !errors.As(err, &failure) || failure.Code != "removal_approval_required" {
		t.Fatal("accepted missing approval", err)
	}
	differentBase := copySpec(t, old)
	differentBase.Resources[0].Fields = append(differentBase.Resources[0].Fields, Field{Name: "shipping", Type: "text"})
	if err := ApplyWithRemovals(context.Background(), nil, differentBase, next, p.Digest); !errors.As(err, &failure) || failure.Code != "removal_approval_required" {
		t.Fatal("accepted stale base", err)
	}
	differentTarget := copySpec(t, next)
	differentTarget.Resources[0].Fields = []Field{}
	if err := ApplyWithRemovals(context.Background(), nil, old, differentTarget, p.Digest); !errors.As(err, &failure) || failure.Code != "removal_approval_required" {
		t.Fatal("accepted different target", err)
	}
	for _, change := range []func(*Spec){
		func(s *Spec) { s.Resources[0].Fields[0].Type = "integer" },
		func(s *Spec) { s.Resources[0].Fields[0].ID = "assigned" },
		func(s *Spec) { s.Resources[0].Name = "renamed" },
		func(s *Spec) { s.Resources[0].Realtime = true },
		func(s *Spec) {
			s.Resources[0].Fields = append(s.Resources[0].Fields, Field{Name: "extra", Type: "text"})
		},
		func(s *Spec) { s.Resources = append(s.Resources, old.Resources[0]) }, // dangling FK to removed target
	} {
		bad := copySpec(t, next)
		change(&bad)
		if _, err := RemovalPlan(old, bad); err == nil {
			t.Fatal("mixed or dangling revision accepted")
		}
	}
	if _, err := RemovalPlan(old, Spec{}); err == nil {
		t.Fatal("omitted resources allowed deleting the whole project")
	}
	if _, err := RemovalPlan(old, Spec{Resources: []Resource{{Name: "settings", ID: "setting"}}}); err == nil {
		t.Fatal("omitted fields allowed deleting all columns")
	}
	if _, err := RemovalPlan(old, old); err == nil {
		t.Fatal("empty removal accepted")
	}
	if _, err := Changes(old, next); err == nil {
		t.Fatal("ordinary schema accepts a removal")
	}
}
func TestPostgresApprovedRemoval(t *testing.T) {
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
	ns := fmt.Sprintf("removal_test_%d", time.Now().UnixNano())
	if _, err = db.ExecContext(ctx, "CREATE SCHEMA "+ns); err != nil {
		t.Fatal(err)
	}
	defer db.ExecContext(context.Background(), "DROP SCHEMA "+ns+" CASCADE")
	begin := func() *sql.Tx {
		t.Helper()
		tx, e := db.BeginTx(ctx, nil)
		if e != nil {
			t.Fatal(e)
		}
		if _, e = tx.ExecContext(ctx, "SET LOCAL search_path TO "+ns); e != nil {
			tx.Rollback()
			t.Fatal(e)
		}
		return tx
	}
	old, next := removalDefinitions()
	p, err := RemovalPlan(old, next)
	if err != nil {
		t.Fatal(err)
	}
	tx := begin()
	defer tx.Rollback()
	if err = Apply(ctx, tx, Spec{}, old); err != nil {
		t.Fatal(err)
	}
	if _, err = Records(ctx, tx, old, "settings", "", "POST", nil, map[string]any{"label": "visible", "secret_note": "pending removal"}, true); err != nil {
		t.Fatal(err)
	}
	if _, err = tx.ExecContext(ctx, "CREATE VIEW retained_view AS SELECT id FROM r_products"); err != nil {
		t.Fatal(err)
	}
	if err = tx.Commit(); err != nil {
		t.Fatal(err)
	}
	tx = begin()
	defer tx.Rollback()
	var failure *Error
	if err = ApplyWithRemovals(ctx, tx, old, next, p.Digest); !errors.As(err, &failure) || failure.Code != "dependent_object" {
		t.Fatal("retained dependency was not protected", err)
	}
	if err = tx.Commit(); err == nil {
		t.Fatal("partial removal committed")
	}
	tx = begin()
	defer tx.Rollback()
	var note string
	if err = tx.QueryRowContext(ctx, "SELECT secret_note FROM r_settings").Scan(&note); err != nil || note != "pending removal" {
		t.Fatal("earlier mutation was not rolled back", err)
	}
	if _, err = tx.ExecContext(ctx, "DROP VIEW retained_view"); err != nil {
		t.Fatal(err)
	}
	if err = ApplyWithRemovals(ctx, tx, old, next, p.Digest); err != nil {
		t.Fatal(err)
	}
	if err = tx.Commit(); err != nil {
		t.Fatal(err)
	}
	tx = begin()
	defer tx.Rollback()
	var gone bool
	var label string
	if err = tx.QueryRowContext(ctx, `SELECT to_regclass('r_products') IS NULL AND to_regclass('r_orders') IS NULL AND NOT EXISTS(SELECT FROM pg_attribute WHERE attrelid='r_settings'::regclass AND attname='secret_note' AND NOT attisdropped)`).Scan(&gone); err != nil || !gone {
		t.Fatal("removal incomplete", err)
	}
	if err = tx.QueryRowContext(ctx, "SELECT label FROM r_settings").Scan(&label); err != nil || label != "visible" {
		t.Fatal("surviving record lost", err)
	}
}
