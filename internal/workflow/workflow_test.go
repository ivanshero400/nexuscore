package workflow

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	_ "github.com/jackc/pgx/v5/stdlib"
	"nexuscore/internal/engine"
)

func inventory() (engine.Spec, Spec) {
	schema := engine.Spec{Resources: []engine.Resource{
		{Name: "products", Fields: []engine.Field{{Name: "stock", Type: "integer", Required: true}}},
		{Name: "orders", Fields: []engine.Field{{Name: "code", Type: "text", Required: true, Unique: true}, {Name: "product", Type: "uuid", References: "products", Required: true}}},
	}}
	spec := Spec{"buy": {Inputs: map[string]string{"product": "uuid", "qty": "positive_integer", "code": "text"}, Steps: []Step{
		{Name: "reserve", Op: "update", Resource: "products", ID: "$in.product", Take: map[string]any{"stock": "$in.qty"}},
		{Name: "order", Op: "insert", Resource: "orders", Set: map[string]any{"product": "$step.reserve", "code": "$in.code"}},
	}}}
	return schema, spec
}
func TestValidationAndParameters(t *testing.T) {
	schema, spec := inventory()
	if err := Validate(spec, schema); err != nil {
		t.Fatal(err)
	}
	s := spec["buy"].Steps[0]
	s.When = map[string]any{"stock": json.Number("42")}
	q, args := updateQuery(s, index(schema)["products"], map[string]any{"qty": int64(3), "product": "3e96e2fb-a2df-44e7-b90f-b27bbc21b10e"}, nil)
	if !strings.Contains(q, `"stock" >= $2 AND "stock" = $3`) || strings.Contains(q, "42") || !reflect.DeepEqual(args, []any{"3e96e2fb-a2df-44e7-b90f-b27bbc21b10e", int64(3), int64(42)}) {
		t.Fatal(q, args)
	}
	for _, change := range []func(*Operation){
		func(o *Operation) { o.Steps[0].Take["stock"] = -1 },
		func(o *Operation) { o.Steps[0].Take["stock"] = "$in.code" },
		func(o *Operation) { o.Steps[0].ID = "$step.order" },
		func(o *Operation) { o.Steps[0].If = map[string]any{"qty": 1} }, // missing conditional result used by insert
		func(o *Operation) { o.Steps[0].When = map[string]any{"unknown": true} },
		func(o *Operation) { o.Steps[0].Set = map[string]any{"stock": 0} },
		func(o *Operation) { o.Steps[1].Name = "reserve" },
		func(o *Operation) { delete(o.Steps[1].Set, "code") },
	} {
		_, broken := inventory()
		op := broken["buy"]
		change(&op)
		broken["buy"] = op
		if Validate(broken, schema) == nil {
			t.Fatal("invalid definition accepted", op)
		}
	}
}
func TestConditionAndInputTypes(t *testing.T) {
	s := Step{If: map[string]any{"enabled": true, "qty": json.Number("4")}}
	types := map[string]string{"enabled": "boolean", "qty": "positive_integer"}
	if !selected(s, types, map[string]any{"enabled": true, "qty": int64(4)}, nil) {
		t.Fatal("branch skipped")
	}
	if selected(s, types, map[string]any{"enabled": false, "qty": int64(4)}, nil) {
		t.Fatal("branch taken")
	}
	for _, v := range []any{"1", json.Number("0"), json.Number("-1"), 0.5, 1e20, nil} {
		if _, ok := normalize("positive_integer", v); ok {
			t.Fatalf("accepted %v", v)
		}
	}
}
func TestPostgresAtomicReservation(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("set NEXUS_TEST_DSN to a disposable PostgreSQL database")
	}
	db, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	schema, spec := inventory()
	ns := fmt.Sprintf("wf_test_%d", time.Now().UnixNano())
	if _, err = db.ExecContext(ctx, "CREATE SCHEMA "+ns); err != nil {
		t.Fatal(err)
	}
	defer db.ExecContext(context.Background(), "DROP SCHEMA "+ns+" CASCADE")
	begin := func() (*sql.Tx, error) {
		tx, err := db.BeginTx(ctx, nil)
		if err != nil {
			return nil, err
		}
		_, err = tx.ExecContext(ctx, "SET LOCAL search_path TO "+ns)
		if err != nil {
			tx.Rollback()
			return nil, err
		}
		return tx, nil
	}
	tx, err := begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	if err = engine.Apply(ctx, tx, engine.Spec{}, schema); err != nil {
		t.Fatal(err)
	}
	item, err := engine.Records(ctx, tx, schema, "products", "", "POST", url.Values{}, map[string]any{"stock": json.Number("2")}, true)
	if err != nil {
		t.Fatal(err)
	}
	id := item.(map[string]any)["id"]
	if err = tx.Commit(); err != nil {
		t.Fatal(err)
	}
	buy := func(code string) error {
		tx, err := begin()
		if err != nil {
			return err
		}
		defer tx.Rollback()
		_, err = Run(ctx, tx, spec, schema, "buy", map[string]any{"qty": json.Number("1"), "product": id, "code": code})
		if err != nil {
			return err
		}
		return tx.Commit()
	}
	if err = buy("first"); err != nil {
		t.Fatal(err)
	}
	if err = buy("first"); err == nil {
		t.Fatal("duplicate order should roll back reserve")
	}
	var wg sync.WaitGroup
	results := make(chan error, 2)
	for _, code := range []string{"last-a", "last-b"} {
		wg.Add(1)
		go func(code string) { defer wg.Done(); results <- buy(code) }(code)
	}
	wg.Wait()
	close(results)
	ok, conflicts := 0, 0
	for err := range results {
		var w *Error
		switch {
		case err == nil:
			ok++
		case errors.As(err, &w) && w.Code == "condition_failed":
			conflicts++
		default:
			t.Fatal(err)
		}
	}
	if ok != 1 || conflicts != 1 {
		t.Fatal(ok, conflicts)
	}
	var stock, count int
	if err = db.QueryRowContext(ctx, "SELECT stock FROM "+ns+".r_products").Scan(&stock); err != nil {
		t.Fatal(err)
	}
	if err = db.QueryRowContext(ctx, "SELECT count(*) FROM "+ns+".r_orders").Scan(&count); err != nil {
		t.Fatal(err)
	}
	if stock != 0 || count != 2 {
		t.Fatalf("stock=%d orders=%d", stock, count)
	}
}
