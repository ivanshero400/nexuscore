package engine

import (
	"encoding/json"
	"errors"
	"net/url"
	"reflect"
	"strings"
	"testing"
)

func resourceWith(fields ...Field) Spec {
	return Spec{Resources: []Resource{{Name: "products", Fields: fields}}}
}

func TestChangesValidateAndPreserveDefinitions(t *testing.T) {
	base := resourceWith(Field{Name: "price", Type: "decimal", Required: true})
	ref := Field{Name: "related", Type: "uuid", References: "products"}
	extended := resourceWith(base.Resources[0].Fields[0], ref)
	changes, err := Changes(base, extended)
	if err != nil || !reflect.DeepEqual(changes, []string{"add field products.related"}) {
		t.Fatalf("diff %v err %v", changes, err)
	}
	for _, next := range []Spec{Spec{}, resourceWith(ref), resourceWith(Field{Name: "price", Type: "integer", Required: true}), resourceWith(base.Resources[0].Fields[0], Field{Name: "label", Type: "text", Required: true})} {
		var e *Error
		_, err := Changes(base, next)
		if !errors.As(err, &e) || e.Code != "unsafe_migration" {
			t.Errorf("expected unsafe change, got %v", err)
		}
	}
	for _, s := range []Spec{resourceWith(Field{Name: "id", Type: "uuid"}), resourceWith(Field{Name: "xmin", Type: "integer"}), resourceWith(Field{Name: "parent", Type: "int", References: "products"}), resourceWith(Field{Name: "parent", Type: "uuid", References: "absent"}), resourceWith(Field{Name: "price", Type: "unsupported"})} {
		if err := Validate(s); err == nil {
			t.Errorf("accepted invalid spec %#v", s)
		}
	}
}

func TestQueryVisibilityAndBinding(t *testing.T) {
	r := Resource{Name: "products", Fields: []Field{{Name: "title", Type: "text"}, {Name: "cost", Type: "decimal", Private: true}}}
	public := viewOf(r, false)
	proj, err := public.projection(nil)
	if err != nil || strings.Contains(proj, "cost") {
		t.Fatalf("projection %q, err %v", proj, err)
	}
	if _, err := public.projection(url.Values{"fields": {"id,cost"}}); err == nil {
		t.Fatal("private field selection accepted")
	}
	for _, k := range []string{"filter.cost", "sort"} {
		if _, err := public.listSQL(url.Values{k: {"cost"}}, &bindings{}); err == nil {
			t.Fatalf("private %s accepted", k)
		}
	}
	if _, _, err := public.writeFields("POST", map[string]any{"cost": "2.10"}, &bindings{}); err == nil {
		t.Fatal("private write accepted")
	}
	var b bindings
	literal := "O'Brien"
	tail, err := public.listSQL(url.Values{"filter.title": {literal}, "sort": {"-title"}, "limit": {"20"}}, &b)
	if err != nil || strings.Contains(tail, literal) || !reflect.DeepEqual(b.args, []any{literal}) || !strings.Contains(tail, `ORDER BY "title" DESC, "id" LIMIT 20`) {
		t.Fatalf("tail %q, args %v err %v", tail, b.args, err)
	}
	if _, err := public.listSQL(url.Values{"limit": {"201"}}, &b); err == nil {
		t.Fatal("over-limit page accepted")
	}
	if _, err := viewOf(r, true).projection(url.Values{"fields": {"cost"}}); err != nil {
		t.Fatal(err)
	}
}

func TestValueAndRequiredFields(t *testing.T) {
	tests := []struct {
		kind  string
		input any
		want  any
		valid bool
	}{
		{"decimal", "9876543210123456789.0120", "9876543210123456789.0120", true},
		{"integer", json.Number("9223372036854775807"), "9223372036854775807", true},
		{"integer", float64(9007199254740992), nil, false},
		{"integer", json.Number("1.5"), nil, false},
		{"boolean", "false", nil, false},
		{"date", "2025-02-29", nil, false},
		{"uuid", "00000000-0000-0000-0000-000000000000", "00000000-0000-0000-0000-000000000000", true},
		{"text", "embedded\x00nul", nil, false},
		{"json", map[string]any{"a": true}, `{"a":true}`, true},
		{"bytes", "AQI=", []byte{1, 2}, true},
	}
	for _, tt := range tests {
		got, err := value(Field{Name: "v", Type: tt.kind}, tt.input, false)
		if (err == nil) != tt.valid || !reflect.DeepEqual(got, tt.want) {
			t.Fatalf("%s %#v: got %#v err %v", tt.kind, tt.input, got, err)
		}
	}
	v := viewOf(Resource{Fields: []Field{{Name: "title", Type: "text", Required: true}, {Name: "note", Type: "text"}}}, false)
	if _, _, err := v.writeFields("POST", map[string]any{}, &bindings{}); err == nil {
		t.Fatal("missing required accepted")
	}
	if _, _, err := v.writeFields("PATCH", map[string]any{"note": nil}, &bindings{}); err != nil {
		t.Fatal(err)
	}
}

func TestIdentifiersAndPrivacyChanges(t *testing.T) {
	public := resourceWith(Field{Name: "notes", Type: "text"})
	private := resourceWith(Field{Name: "notes", Type: "text", Private: true})
	if _, err := Changes(public, private); err != nil {
		t.Fatal(err)
	}
	if _, err := Changes(private, public); err == nil {
		t.Fatal("private field exposed without permission migration")
	}
	id, err := newID()
	if err != nil || !uuidPattern.MatchString(id) || id[14] != '4' {
		t.Fatalf("invalid generated UUID %s", id)
	}
}
