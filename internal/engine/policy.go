package engine

import (
	"context"
	"database/sql"
	"net/url"
	"slices"
)

// Policies is keyed by role alias and resource. Fields restrict projection,
// queries and writes. Match is enforced by SQL on the same statement as a write.
type Policies map[string]map[string]Grant
type Grant struct {
	Methods []string       `json:"methods"`
	Fields  []string       `json:"fields"`
	Match   map[string]any `json:"match,omitempty"`
}

func ValidatePolicies(s Spec, p Policies) error {
	if len(p) > 64 {
		return invalid("policies", "Define up to 64 roles.")
	}
	resources := resourceIndex(s)
	for name, grants := range p {
		if !identifier.MatchString(name) {
			return invalid("policies", "Invalid role name.")
		}
		for rn, g := range grants {
			res, exists := resources[rn]
			if !exists {
				return invalid("policies", "Unknown resource.")
			}
			if len(g.Methods) == 0 || len(g.Methods) > 4 || len(g.Fields) > 128 || len(g.Match) > 16 {
				return invalid("policies", "Invalid grant size.")
			}
			for _, m := range g.Methods {
				if m != "GET" && m != "POST" && m != "PATCH" && m != "DELETE" {
					return invalid("policies", "Unsupported method.")
				}
			}
			fields := map[string]Field{}
			for _, f := range res.Fields {
				fields[f.Name] = f
			}
			for _, n := range g.Fields {
				f, ok := fields[n]
				if !ok || f.Private {
					return invalid("policies.fields", "Select an existing public field.")
				}
			}
			for k, v := range g.Match {
				f, ok := fields[k]
				if !ok || v == nil {
					return invalid("policies.match", "Choose an existing field and a non-null typed value.")
				}
				if _, e := value(f, v, false); e != nil {
					return e
				}
			}
		}
	}
	return nil
}
func RecordsWithGrant(ctx context.Context, tx *sql.Tx, s Spec, grant Grant, resource, id, method string, q url.Values, body map[string]any) (any, error) {
	if !slices.Contains(grant.Methods, method) {
		return nil, &Error{Status: 403, Code: "forbidden", Message: "The project role does not grant this action."}
	}
	return records(ctx, tx, s, resource, id, method, q, body, false, "", &grant)
}
