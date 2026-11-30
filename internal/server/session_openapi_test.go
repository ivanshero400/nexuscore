package server

import (
	"slices"
	"testing"

	"nexuscore/internal/engine"
)

func TestSessionOpenAPIContracts(t *testing.T) {
	const actor = "605ada1b-d939-4d37-a35a-da52f765e8be"
	listings := engine.Resource{Name: "listings", OwnerField: "seller", Fields: []engine.Field{
		{Name: "title", Type: "text", Required: true}, {Name: "seller", Type: "uuid", Required: true},
		{Name: "state", Type: "text", Required: true}, {Name: "margin", Type: "int", Private: true},
		{Name: "unlisted", Type: "text"},
	}}
	s := state{Spec: Definition{
		Spec: engine.Spec{Resources: []engine.Resource{listings, {Name: "payments"}}},
		Policies: engine.Policies{"seller": {"listings": {
			Methods: []string{"GET", "POST"}, Fields: []string{"title", "seller", "state"},
			Match: map[string]any{"state": "published"},
		}}},
	}}
	for _, tt := range []struct {
		role          string
		ownerWritable bool
	}{
		{"session:seller", false},
		{"role:seller", true},
	} {
		t.Run(tt.role, func(t *testing.T) {
			paths, models := obj{}, obj{}
			if err := addRecordContracts(paths, models, s, tt.role, actor); err != nil {
				t.Fatal(err)
			}
			collection := paths["/data/listings"].(obj)
			item := paths["/data/listings/{id}"].(obj)
			if len(paths) != 2 || len(models) != 2 || len(collection) != 2 || collection["get"] == nil ||
				collection["post"] == nil || len(item) != 2 || item["get"] == nil || item["parameters"] == nil {
				t.Fatal("generated contracts diverge from the granted resources and methods")
			}
			fields := models["listings"].(obj)["properties"].(obj)
			if len(fields) != 4 || fields["id"] == nil || fields["seller"] == nil || fields["state"] == nil || fields["title"] == nil {
				t.Fatal("output includes fields outside the named grant or omits a granted field")
			}
			input := models["listingsInput"].(obj)
			writable := input["properties"].(obj)
			if (writable["seller"] != nil) != tt.ownerWritable || writable["state"] != nil || writable["title"] == nil ||
				slices.Contains(input["required"].([]string), "seller") != tt.ownerWritable {
				t.Fatal("input properties or requirements allow setting a server-managed field")
			}
		})
	}
	t.Run("fixed owner differs", func(t *testing.T) {
		s.Spec.Policies["other_only"] = map[string]engine.Grant{"listings": {
			Methods: []string{"GET"}, Fields: []string{"title"},
			Match: map[string]any{"seller": "06ca7069-1a1d-443b-8cad-f6cbdf76acfa"},
		}}
		paths, models := obj{}, obj{}
		if err := addRecordContracts(paths, models, s, "session:other_only", actor); err != nil {
			t.Fatal(err)
		}
		if len(paths) != 0 || len(models) != 0 {
			t.Fatal("a different account's fixed-owner grant exposed paths or fields")
		}
	})
	t.Run("unassigned", func(t *testing.T) {
		paths, models := obj{}, obj{}
		if err := addRecordContracts(paths, models, s, "session:", actor); err != nil {
			t.Fatal(err)
		}
		if len(paths) != 0 || len(models) != 0 {
			t.Fatal("unassigned session received data paths or resource schemas")
		}
	})
}

func TestAccountRoleOpenAPIContract(t *testing.T) {
	path := accountRoleContract(engine.Policies{"seller": {}, "reviewer": {}})
	if len(path) != 4 || path["get"] == nil || path["put"] == nil || path["delete"] == nil {
		t.Fatal("account role contract missing a management method")
	}
	parameter := path["parameters"].([]obj)[0]
	if parameter["name"] != "user" || parameter["required"] != true || parameter["schema"].(obj)["format"] != "uuid" {
		t.Fatal("contract did not require the account UUID")
	}
	put := path["put"].(obj)
	input := put["requestBody"].(obj)["content"].(obj)["application/json"].(obj)["schema"].(obj)
	role := input["properties"].(obj)["role"].(obj)
	if input["additionalProperties"] != false || !slices.Equal(role["enum"].([]string), []string{"reviewer", "seller"}) {
		t.Fatal("contract did not expose the installed policy choices")
	}
	result := put["responses"].(obj)["200"].(obj)["content"].(obj)["application/json"].(obj)["schema"].(obj)
	if !slices.Equal(result["properties"].(obj)["role"].(obj)["type"].([]string), []string{"string", "null"}) {
		t.Fatal("unassigned account response must support a null role")
	}
}

func TestRecoveryRoleContract(t *testing.T) {
	get := accountRoleContract(nil)["get"].(obj)
	output := get["responses"].(obj)["200"].(obj)["content"].(obj)["application/json"].(obj)["schema"].(obj)
	if output["properties"].(obj)["pending_restore_role"] == nil || slices.Contains(output["required"].([]string), "pending_restore_role") {
		t.Fatal("historical role must be advertised as optional")
	}
	list := roleReviewsContract()["get"].(obj)
	parameters := list["parameters"].([]obj)
	limit := parameters[0]["schema"].(obj)
	if parameters[0]["name"] != "limit" || limit["minimum"] != 1 || limit["maximum"] != 100 || limit["default"] != 25 ||
		parameters[1]["name"] != "after" || parameters[1]["schema"].(obj)["format"] != "uuid" {
		t.Fatal("review page contract differs from the bounded cursor API")
	}
}
