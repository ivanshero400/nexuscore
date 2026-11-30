package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"slices"

	"nexuscore/internal/engine"
)

type sessionAccessMode string

const assignedRoleAccess = "assigned_role"
const sessionRoleStateFormat = "nexus.session_roles.v1"

func (m sessionAccessMode) validate() error {
	if m != "" && m != assignedRoleAccess {
		return fail(400, "invalid_session_access", "Omit session_access for owner access or set it to assigned_role.")
	}
	return nil
}

func (m *sessionAccessMode) UnmarshalJSON(raw []byte) error {
	// encoding/json normally treats null as the zero value of a string. A
	// malformed mode must not silently restore legacy owner access.
	var value *string
	if err := json.Unmarshal(raw, &value); err != nil {
		return err
	}
	if value == nil || *value == "" {
		return errors.New("session_access must be omitted or contain a supported mode")
	}
	*m = sessionAccessMode(*value)
	return nil
}

type sessionAccessReview struct {
	ModeChange          string   `json:"mode_change,omitempty"`
	ClearAllAssignments bool     `json:"clear_all_assignments,omitempty"`
	RevokedRoles        []string `json:"revoked_roles,omitempty"`
}

func reviewSessionAccess(old, next Definition) *sessionAccessReview {
	if old.SessionAccess != next.SessionAccess {
		if next.SessionAccess == assignedRoleAccess {
			return &sessionAccessReview{ModeChange: "require_assignment"}
		}
		return &sessionAccessReview{ModeChange: "restore_owner_access", ClearAllAssignments: true}
	}
	if next.SessionAccess == assignedRoleAccess {
		var removed []string
		for alias := range old.Policies {
			if _, ok := next.Policies[alias]; !ok {
				removed = append(removed, alias)
			}
		}
		if len(removed) > 0 {
			slices.Sort(removed)
			return &sessionAccessReview{RevokedRoles: removed}
		}
	}
	return nil
}

// History, signed manifests and exports always use the public definition.
// Only the active row uses a tagged array when session roles are enforced:
// an older API must fail to load it before it can apply legacy owner access.
func encodeStoredDefinition(spec Definition) (version, active []byte, err error) {
	if err := spec.SessionAccess.validate(); err != nil {
		return nil, nil, err
	}
	version, err = json.Marshal(spec)
	if err != nil || spec.SessionAccess == "" {
		return version, version, err
	}
	active, err = json.Marshal([2]any{sessionRoleStateFormat, json.RawMessage(version)})
	return version, active, err
}

func decodeStoredDefinition(raw []byte) (Definition, error) {
	raw = bytes.TrimSpace(raw)
	malformed := errors.New("invalid stored definition format")
	if len(raw) == 0 || raw[0] != '{' && raw[0] != '[' {
		return Definition{}, malformed
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	tagged := raw[0] == '['
	if tagged {
		d.DisallowUnknownFields()
		if _, err := d.Token(); err != nil {
			return Definition{}, malformed
		}
		var format string
		if err := d.Decode(&format); err != nil || format != sessionRoleStateFormat {
			return Definition{}, malformed
		}
	}
	var spec Definition
	if err := d.Decode(&spec); err != nil || spec.Resources == nil {
		return Definition{}, malformed
	}
	if spec.SessionAccess.validate() != nil || (spec.SessionAccess == assignedRoleAccess) != tagged {
		return Definition{}, malformed
	}
	if tagged {
		if end, err := d.Token(); err != nil || end != json.Delim(']') {
			return Definition{}, malformed
		}
	}
	if _, err := d.Token(); err != io.EOF {
		return Definition{}, malformed
	}
	return spec, nil
}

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
