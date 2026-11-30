package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"

	"nexuscore/internal/engine"
)

// ValidateDefinition performs the offline checks for a complete description.
// The online schema compiler also verifies changed WebAssembly in a worker.
func ValidateDefinition(source []byte) error {
	d := json.NewDecoder(bytes.NewReader(source))
	d.UseNumber()
	d.DisallowUnknownFields()
	var spec Definition
	if err := d.Decode(&spec); err != nil {
		return err
	}
	if d.Decode(new(any)) != io.EOF || spec.Resources == nil {
		return errors.New("provide one definition object with a resources array")
	}
	if err := engine.Validate(spec.Spec); err != nil {
		return err
	}
	return validateDefinitionModules(spec)
}
