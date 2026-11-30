package engine

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"slices"
	"testing"
	"time"

	_ "github.com/jackc/pgx/v5/stdlib"
)

const legacyCatalog = `{"resources":[
  {"name":"products","owner_field":"owner","fields":[
    {"name":"owner","type":"uuid","required":true},
    {"name":"sku","type":"text","required":true,"unique":true},
    {"name":"label","type":"text","indexed":true}]},
  {"name":"orders","fields":[{"name":"product","type":"uuid","required":true,"references":"products"}]}
]}`

func copySpec(t *testing.T, s Spec) Spec {
	t.Helper()
	b, e := json.Marshal(s)
	if e != nil {
		t.Fatal(e)
	}
	var c Spec
	if e = json.Unmarshal(b, &c); e != nil {
		t.Fatal(e)
	}
	return c
}
func renameVersions(t *testing.T) (Spec, Spec, Spec) {
	t.Helper()
	var old Spec
	if e := json.Unmarshal([]byte(legacyCatalog), &old); e != nil {
		t.Fatal(e)
	}
	identified := copySpec(t, old)
	identified.Resources[0].ID = "catalog-1"
	identified.Resources[1].ID = "orders-1"
	for i := range identified.Resources {
		for j := range identified.Resources[i].Fields {
			identified.Resources[i].Fields[j].ID = fmt.Sprintf("column-%d", j)
		}
	}
	identified.Resources[0].Indexes = []Index{{Name: "owner_sku", Fields: []string{"owner", "sku"}, Unique: true}, {Name: "browse", Fields: []string{"label", "id"}}}
	next := copySpec(t, identified)
	next.Resources[0].Indexes[0].Fields = []string{"customer", "code"}
	next.Resources[0].Indexes[1].Fields = []string{"title", "id"}
	next.Resources[0].Name = "inventory"
	next.Resources[0].OwnerField = "customer"
	next.Resources[0].Fields[0].Name = "customer"
	next.Resources[0].Fields[1].Name = "code"
	next.Resources[0].Fields[2].Name = "title"
	next.Resources[1].Fields[0].Name = "item"
	next.Resources[1].Fields[0].References = "inventory"
	return old, identified, next
}
func TestLogicalIDs(t *testing.T) {
	old, ids, renamed := renameVersions(t)
	if _, e := Changes(old, ids); e != nil {
		t.Fatal(e)
	}
	diff, e := Changes(ids, renamed)
	if e != nil || !slices.Contains(diff, "rename resource products to inventory") || !slices.Contains(diff, "rename field inventory.sku to code") {
		t.Fatal(diff, e)
	}
	if _, e = Changes(old, renamed); e == nil {
		t.Fatal("inferred a rename for a legacy resource")
	}
	if _, e = Changes(ids, old); e == nil {
		t.Fatal("silently removed persisted IDs")
	}
	for _, change := range []func(*Spec){
		func(s *Spec) { s.Resources[1].ID = s.Resources[0].ID },
		func(s *Spec) { s.Resources[0].Fields[0].ID = s.Resources[0].Fields[1].ID },
		func(s *Spec) { s.Resources[0].ID = "invalid ID" },
		func(s *Spec) { s.Resources[0].Fields[0].ID = "bad/id" },
		func(s *Spec) { s.Resources[0].Fields[1].ID = "replacement" },
		func(s *Spec) { s.Resources[1].Fields[0].References = "orders" },
		func(s *Spec) { s.Resources[0].Fields[1].Type = "integer" },
		func(s *Spec) { s.Resources[0].Fields = s.Resources[0].Fields[:2] },
		func(s *Spec) { s.Resources = append(s.Resources, Resource{Name: "products"}) },
		func(s *Spec) { s.Resources[0].Fields = append(s.Resources[0].Fields, Field{Name: "sku", Type: "text"}) },
	} {
		bad := copySpec(t, renamed)
		change(&bad)
		if _, err := Changes(ids, bad); err == nil {
			t.Fatal("accepted changed identity, collision or unsafe mutation")
		}
	}
}
func TestPostgresPopulatedRename(t *testing.T) {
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
	ns := fmt.Sprintf("rename_test_%d", time.Now().UnixNano())
	for _, statement := range []string{"CREATE SCHEMA " + ns, "SET LOCAL search_path TO " + ns} {
		if _, err = tx.ExecContext(ctx, statement); err != nil {
			t.Fatal(err)
		}
	}
	old, ids, renamed := renameVersions(t)
	if err = Apply(ctx, tx, Spec{}, old); err != nil {
		t.Fatal(err)
	}
	const owner = "f1284fcf-7750-4dad-9ca7-2e3b20396c9b"
	result, err := Records(ctx, tx, old, "products", "", "POST", nil, map[string]any{"sku": "SKU1", "label": "Coffee", "owner": owner}, true)
	if err != nil {
		t.Fatal(err)
	}
	id := result.(map[string]any)["id"].(string)
	if _, err = Records(ctx, tx, old, "orders", "", "POST", nil, map[string]any{"product": id}, true); err != nil {
		t.Fatal(err)
	}
	objectIdentity := func(tableName, column string) (int64, int) {
		t.Helper()
		var oid int64
		var att int
		e := tx.QueryRowContext(ctx, "SELECT attrelid::bigint,attnum FROM pg_attribute WHERE attrelid=to_regclass($1) AND attname=$2", tableName, column).Scan(&oid, &att)
		if e != nil {
			t.Fatal(e)
		}
		return oid, att
	}
	oid, att := objectIdentity("r_products", "sku")
	if err = Apply(ctx, tx, old, ids); err != nil {
		t.Fatal(err)
	}
	indexOID := func(name string) int64 {
		t.Helper()
		var n int64
		if e := tx.QueryRowContext(ctx, "SELECT to_regclass($1)::oid::bigint", databaseName("cx", "products", name)).Scan(&n); e != nil {
			t.Fatal(e)
		}
		return n
	}
	uniqueOID, lookupOID := indexOID("owner_sku"), indexOID("browse")
	if err = Apply(ctx, tx, ids, renamed); err != nil {
		t.Fatal(err)
	}
	if uniqueOID != indexOID("owner_sku") || lookupOID != indexOID("browse") {
		t.Fatal("compound indexes recreated on rename")
	}
	oid2, att2 := objectIdentity("r_inventory", "code")
	if oid != oid2 || att != att2 {
		t.Fatal("physical table or column was replaced")
	}
	var good bool
	if err = tx.QueryRowContext(ctx, `SELECT EXISTS(SELECT 1 FROM r_inventory p JOIN r_orders o ON o.item=p.id WHERE p.code='SKU1' AND p.title='Coffee' AND p.customer=$1)`, owner).Scan(&good); err != nil || !good {
		t.Fatal("join or row lost", err)
	}
	if _, err = Records(ctx, tx, renamed, "inventory", id, "GET", url.Values{"fields": {"id,code"}}, nil, true); err != nil {
		t.Fatal(err)
	}
	expectConflict := func(resource string, body map[string]any) {
		t.Helper()
		if _, err := tx.ExecContext(ctx, "SAVEPOINT constraint_check"); err != nil {
			t.Fatal(err)
		}
		_, e := Records(ctx, tx, renamed, resource, "", "POST", nil, body, true)
		var failure *Error
		if !errors.As(e, &failure) || failure.Code != "constraint_conflict" {
			t.Fatal("constraint not enforced", e)
		}
		if _, err := tx.ExecContext(ctx, "ROLLBACK TO SAVEPOINT constraint_check"); err != nil {
			t.Fatal(err)
		}
	}
	expectConflict("inventory", map[string]any{"code": "SKU1", "customer": owner})
	expectConflict("orders", map[string]any{"item": "b68eb7f9-e641-4b99-b6d2-59d29a974f8e"})
	// Original index/constraint names still exist in PostgreSQL. Reuse the old
	// public names in a later version and check they do not collide.
	reused := copySpec(t, renamed)
	reused.Resources = append(reused.Resources, Resource{Name: "products", Fields: []Field{{Name: "sku", Type: "text", Unique: true}, {Name: "label", Type: "text", Indexed: true}}})
	if err = Apply(ctx, tx, renamed, reused); err != nil {
		t.Fatal(err)
	}
	if _, err = Records(ctx, tx, reused, "products", "", "POST", nil, map[string]any{"sku": "SKU1"}, true); err != nil {
		t.Fatal(err)
	}
}
