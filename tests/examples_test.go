package tests

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"

	"nexuscore/internal/engine"
	"nexuscore/internal/workflow"
)

// Keep the distributable definitions compatible with both public compilers.
func TestExampleDefinitions(t *testing.T) {
	for _, name := range []string{"store", "social", "booking", "rides", "knowledge", "coldchain"} {
		t.Run(name, func(t *testing.T) {
			data, err := os.ReadFile(filepath.Join("..", "examples", name, "spec.json"))
			if err != nil {
				t.Fatal(err)
			}
			var definition struct {
				engine.Spec
				Workflows workflow.Spec `json:"workflows"`
			}
			if err := json.Unmarshal(data, &definition); err != nil {
				t.Fatal(err)
			}
			if err := engine.Validate(definition.Spec); err != nil {
				t.Fatal(err)
			}
			if err := workflow.Validate(definition.Workflows, definition.Spec); err != nil {
				t.Fatal(err)
			}
		})
	}
}
