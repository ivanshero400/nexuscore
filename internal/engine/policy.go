package engine

import (
	"context"
	"database/sql"
	"net/url"
	"slices"
	"strings"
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

// restrictFields keeps projection, input and query validation on the same field set.
func (v *recordView) restrictFields(fields []string) {
	order := []string{"id"}
	for _, name := range v.order[1:] {
		if slices.Contains(fields, name) {
			order = append(order, name)
		} else {
			delete(v.visible, name)
		}
	}
	v.order = order
}

func roleDenied() *Error {
	return &Error{Status: 403, Code: "forbidden", Message: "The project role does not grant this action."}
}

// AllowsOwner reports whether a fixed policy owner agrees with the verified session owner.
func (g Grant) AllowsOwner(r Resource, user string) bool {
	fixed, ok := g.Match[r.OwnerField]
	if !ok || user == "" || r.OwnerField == "" {
		return true
	}
	owner, ok := fixed.(string)
	return ok && strings.EqualFold(owner, user)
}

// rowPredicates is shared by CRUD and every resource in a relationship query.
func rowPredicates(r Resource, grant *Grant, user string, b *bindings) ([]string, error) {
	var conditions []string
	if user != "" && r.OwnerField != "" {
		p, err := b.add(idField, user, false)
		if err != nil {
			return nil, err
		}
		conditions = append(conditions, quoted(r.OwnerField)+" = "+p)
	}
	if grant != nil {
		for _, field := range r.Fields {
			if val, ok := grant.Match[field.Name]; ok {
				p, err := b.add(field, val, false)
				if err != nil {
					return nil, err
				}
				conditions = append(conditions, quoted(field.Name)+" = "+p)
			}
		}
	}
	return conditions, nil
}

func RecordsWithGrant(ctx context.Context, tx *sql.Tx, s Spec, grant Grant, resource, id, method string, q url.Values, body map[string]any) (any, error) {
	if !slices.Contains(grant.Methods, method) {
		return nil, roleDenied()
	}
	return records(ctx, tx, s, resource, id, method, q, body, false, "", &grant)
}

// SessionPolicyRecords applies the named role and binds declared ownership to the authenticated user.
func SessionPolicyRecords(ctx context.Context, tx *sql.Tx, s Spec, policies Policies, role, user, resource, id, method string, q url.Values, body map[string]any) (any, error) {
	grant := policies[role][resource]
	if !uuidPattern.MatchString(user) || !slices.Contains(grant.Methods, method) {
		return nil, roleDenied()
	}
	return records(ctx, tx, s, resource, id, method, q, body, false, user, &grant)
}

// CheckSessionReceipt verifies the affected row is still available under the
// original write permission. A write-only role can replay its own valid receipt.
func CheckSessionReceipt(ctx context.Context, tx *sql.Tx, s Spec, grant Grant, user, resource, id, method string) error {
	if !uuidPattern.MatchString(user) || !uuidPattern.MatchString(id) ||
		(method != "POST" && method != "PATCH") || !slices.Contains(grant.Methods, method) {
		return roleDenied()
	}
	_, err := records(ctx, tx, s, resource, id, "GET", url.Values{"fields": {"id"}}, nil, false, user, &grant)
	return err
}
