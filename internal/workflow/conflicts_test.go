package workflow

import (
	"context"
	"encoding/json"
	"errors"
	"testing"

	"nexuscore/internal/engine"
)

func TestWorkflowConflicts(t *testing.T) {
	const id = "a0000000-0000-0000-0000-000000000001"
	const sameID = "A0000000-0000-0000-0000-000000000001"
	const other = "a0000000-0000-0000-0000-000000000002"
	for _, test := range []struct {
		name, kind         string
		assigned, required any
		target1, target2   string
		change             string
		conflict           bool
	}{
		{"integer same input", "integer", json.Number("12"), int64(13), "$in.row", "$in.row", "", true},
		{"boolean identical uuid", "boolean", true, false, id, sameID, "", true},
		{"exact text", "text", "ready", "paid", id, id, "", true},
		{"equal integer representations", "integer", json.Number("12"), float64(12), id, id, "", false},
		{"equal text", "text", "ready", "ready", id, id, "", false},
		{"two row ids", "text", "ready", "paid", id, other, "", false},
		{"different inputs", "boolean", true, false, "$in.row", "$in.another", "", false},
		{"literal and input", "boolean", true, false, id, "$in.row", "", false},
		{"different resources", "text", "ready", "paid", id, id, "other_resource", false},
		{"conditional assignment", "text", "ready", "paid", id, id, "first_if", false},
		{"conditional predicate", "text", "ready", "paid", id, id, "next_if", false},
		{"dynamic assignment", "text", "$in.status", "paid", id, id, "", false},
		{"dynamic predicate", "text", "ready", "$in.status", id, id, "", false},
		{"decimal representations", "decimal", "1.00", "2.00", id, id, "", false},
		{"nonadjacent", "text", "ready", "paid", id, id, "between", false},
		{"step references", "text", "ready", "paid", "$step.seed", "$step.seed", "seed", false},
		{"different fields", "text", "ready", "paid", id, id, "other_field", false},
	} {
		t.Run(test.name, func(t *testing.T) {
			fields := []engine.Field{{Name: "value", Type: test.kind}, {Name: "alternate", Type: test.kind}}
			schema := engine.Spec{Resources: []engine.Resource{{Name: "rows", Fields: fields}, {Name: "others", Fields: fields}}}
			first := Step{Name: "first", Op: "update", Resource: "rows", ID: test.target1, Set: map[string]any{"value": test.assigned}}
			second := Step{Name: "second", Op: "update", Resource: "rows", ID: test.target2, When: map[string]any{"value": test.required}, Set: map[string]any{"value": test.assigned}}
			steps := []Step{}
			switch test.change {
			case "other_resource":
				second.Resource = "others"
			case "first_if":
				first.If = map[string]any{"gate": true}
			case "next_if":
				second.If = map[string]any{"gate": true}
			case "other_field":
				second.When = map[string]any{"alternate": test.required}
			case "seed":
				steps = append(steps, Step{Name: "seed", Op: "insert", Resource: "rows", Set: map[string]any{"value": test.assigned}})
			}
			steps = append(steps, first)
			if test.change == "between" {
				steps = append(steps, Step{Name: "neutral", Op: "update", Resource: "others", ID: id, Set: map[string]any{"value": test.assigned}})
			}
			steps = append(steps, second)
			op := Operation{Inputs: map[string]string{"row": "uuid", "another": "uuid", "status": "text", "gate": "boolean"}, Steps: steps}
			spec := Spec{"change": op}
			err := Validate(spec, schema)
			if !test.conflict {
				if err != nil {
					t.Fatalf("unexpected diagnostic: %v", err)
				}
				return
			}
			var diagnostic *Error
			if !errors.As(err, &diagnostic) || diagnostic.Status != 400 || diagnostic.Code != "workflow_conflict" || diagnostic.Message != "An update contradicts the preceding update on the same row." {
				t.Fatalf("unexpected diagnostic: %v", err)
			}
			// A stored definition still reaches Run's normal input checks.
			_, err = Run(context.Background(), nil, spec, schema, "change", nil)
			if !errors.As(err, &diagnostic) || diagnostic.Code != "invalid_input" {
				t.Fatalf("changed old definition execution: %v", err)
			}
		})
	}
}
