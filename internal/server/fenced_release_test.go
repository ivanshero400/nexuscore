package server

import (
	"encoding/json"
	"errors"
	"testing"

	"nexuscore/internal/engine"
	"nexuscore/internal/release"
)

func TestFencedDefinitionAdditions(t *testing.T) {
	raw := []byte(`{"resources":[{"name":"books","fields":[{"name":"shop","type":"string"},{"name":"units","type":"integer","private":true}]},{"name":"orders","fields":[] }],"policies":{"seller":{"books":{"fields":["shop"],"methods":["GET"]}}}}`)
	var current state
	if err := json.Unmarshal(raw, &current.Spec); err != nil {
		t.Fatal(err)
	}
	var err error
	current.Digest, err = release.Digest(current.Spec)
	if err != nil {
		t.Fatal(err)
	}
	private := engine.Field{Name: "note", Private: true, Type: "text"}
	// Preserve the installed definition while independently mutating each proposal.
	for _, tc := range []struct {
		name string
		edit func(*Definition)
		ok   bool
	}{
		{"two private additions", func(d *Definition) {
			f := d.Resources[0].Fields
			d.Resources[0].Fields = []engine.Field{f[0], private, f[1]}
			d.Resources[1].Fields = []engine.Field{{Name: "reviewed", Type: "bool", Private: true}}
		}, true},
		{"identical definition", func(d *Definition) { d.Resources[0].Fields = d.Resources[0].Fields[:2] }, false},
		{"widen read projection", func(d *Definition) { d.Resources[0].Fields[2].Private = false }, false},
		{"new index", func(d *Definition) { d.Resources[0].Fields[2].Indexed = true }, false},
		{"new unique constraint", func(d *Definition) { d.Resources[0].Fields[2].Unique = true }, false},
		{"new required column", func(d *Definition) { d.Resources[0].Fields[2].Required = true }, false},
		{"new relation", func(d *Definition) { d.Resources[0].Fields[2].References = "orders" }, false},
		{"document column", func(d *Definition) { d.Resources[0].Fields[2].Type = "json" }, false},
		{"binary column", func(d *Definition) { d.Resources[0].Fields[2].Type = "bytes" }, false},
		{"changed private column", func(d *Definition) { d.Resources[0].Fields[1].Type = "string" }, false},
		{"new resource", func(d *Definition) { d.Resources = append(d.Resources, engine.Resource{Name: "extra"}) }, false},
		{"changed resource owner", func(d *Definition) { d.Resources[0].OwnerField = "shop" }, false},
		{"changed grant", func(d *Definition) { delete(d.Policies, "seller") }, false},
		{"changed session access", func(d *Definition) { d.SessionAccess = assignedRoleAccess }, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var draft Definition
			if err := json.Unmarshal(raw, &draft); err != nil {
				t.Fatal(err)
			}
			draft.Resources[0].Fields = append(draft.Resources[0].Fields, private)
			tc.edit(&draft)
			if err := verifyFencedAdditions(current, draft); tc.ok {
				if err != nil {
					t.Fatal(err)
				}
			} else {
				var refused *fault
				if !errors.As(err, &refused) || refused.status != 409 || refused.code != "fenced_release_incompatible" {
					t.Fatalf("expected a guarded release incompatibility, got %v", err)
				}
			}
		})
	}
}
