package engine

import (
	"errors"
	"slices"
	"testing"
)

func TestCompoundIndexChanges(t *testing.T) {
	base := resourceWith(Field{Name: "first", Type: "text"}, Field{Name: "last", Type: "text"})
	s := copySpec(t, base)
	s.Resources[0].Indexes = []Index{{Name: "pair", Fields: []string{"first", "last"}, Unique: true}}
	changes, e := Changes(base, s)
	if e != nil || !slices.Contains(changes, "create unique constraint products.pair") {
		t.Fatal(changes, e)
	}
	for _, mutate := range []func(*Resource){
		func(r *Resource) { r.Indexes = nil },
		func(r *Resource) { r.Indexes[0].Fields = []string{"last", "first"} },
		func(r *Resource) { r.Indexes[0].Unique = false },
		func(r *Resource) { r.Indexes[0].Name = "other" },
	} {
		bad := copySpec(t, s)
		mutate(&bad.Resources[0])
		var failure *Error
		if _, e = Changes(s, bad); !errors.As(e, &failure) || failure.Code != "unsafe_migration" {
			t.Fatal("index changed without explicit migration", e)
		}
	}
	for _, cols := range [][]string{{"first", "unknown"}, {"first", "first"}, {"first"}} {
		bad := copySpec(t, s)
		bad.Resources[0].Indexes[0].Fields = cols
		if Validate(bad) == nil {
			t.Fatal(cols)
		}
	}
	remove := resourceWith(base.Resources[0].Fields[0])
	p, e := RemovalPlan(s, remove)
	if e != nil || len(p.Removals) != 1 || !slices.Equal(p.Removals[0].DependentIndexes, []string{"pair"}) {
		t.Fatal(p, e)
	}
}
