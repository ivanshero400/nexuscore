// Package workflow executes typed project operations in a caller-owned transaction.
package workflow

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"

	"nexuscore/internal/engine"
)

type Spec map[string]Operation

type Operation struct {
	Inputs map[string]string `json:"inputs"`
	Steps  []Step            `json:"steps"`
}

// A step can insert a row or update a single row under database predicates.
// When compares current database fields. If selects a branch using workflow input.
type Step struct {
	Name     string         `json:"name"`
	Op       string         `json:"op"`
	Resource string         `json:"resource"`
	ID       any            `json:"id,omitempty"`
	Set      map[string]any `json:"set,omitempty"`
	Take     map[string]any `json:"take,omitempty"`
	When     map[string]any `json:"when,omitempty"`
	If       map[string]any `json:"if,omitempty"`
}

type Error struct {
	Code    string
	Status  int
	Message string
}

func (e *Error) Error() string     { return e.Message }
func invalid(message string) error { return &Error{"invalid_workflow", 400, message} }
func badInput() error {
	return &Error{"invalid_input", 400, "inputs must match the operation definition"}
}

var identifier = regexp.MustCompile(`^[a-z][a-z0-9_]{0,47}$`)
var uuid = regexp.MustCompile(`(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
var decimal = regexp.MustCompile(`^-?(0|[1-9][0-9]*)(\.[0-9]+)?$`)

func fieldType(s string) string {
	switch s {
	case "string":
		return "text"
	case "int", "bigint", "int64":
		return "integer"
	case "bool":
		return "boolean"
	case "datetime", "timestamptz":
		return "timestamp"
	case "numeric":
		return "decimal"
	default:
		return s
	}
}
func supported(t string) bool {
	switch t {
	case "text", "integer", "positive_integer", "boolean", "uuid", "decimal", "date", "timestamp":
		return true
	default:
		return false
	}
}
func parseInt(v any) (int64, bool) {
	switch n := v.(type) {
	case int:
		return int64(n), true
	case int64:
		return n, true
	case json.Number:
		i, err := n.Int64()
		return i, err == nil
	case float64:
		// Reject imprecise integers from clients that decoded JSON into floats.
		if math.Trunc(n) == n && math.Abs(n) <= 9007199254740991 {
			return int64(n), true
		}
	}
	return 0, false
}

// normalize produces scalars understood by both database/sql and engine.Records.
func normalize(t string, v any) (any, bool) {
	s, isString := v.(string)
	switch t {
	case "text":
		return s, isString && len(s) <= 65536 && !strings.ContainsRune(s, 0)
	case "uuid":
		return strings.ToLower(s), isString && uuid.MatchString(s)
	case "date":
		_, err := time.Parse("2006-01-02", s)
		return s, isString && err == nil
	case "timestamp":
		_, err := time.Parse(time.RFC3339Nano, s)
		return s, isString && err == nil
	case "integer", "positive_integer":
		n, ok := parseInt(v)
		return n, ok && (t != "positive_integer" || n > 0)
	case "boolean":
		b, ok := v.(bool)
		return b, ok
	case "decimal":
		return s, isString && len(s) <= 128 && decimal.MatchString(s)
	default:
		return nil, false
	}
}
func keys[V any](m map[string]V) []string {
	list := make([]string, 0, len(m))
	for k := range m {
		list = append(list, k)
	}
	sort.Strings(list)
	return list
}

type resources map[string]map[string]engine.Field

func index(schema engine.Spec) resources {
	rs := resources{}
	for _, r := range schema.Resources {
		fields := map[string]engine.Field{}
		for _, f := range r.Fields {
			fields[f.Name] = f
		}
		rs[r.Name] = fields
	}
	return rs
}

func operandType(v any, want string, inputs map[string]string, prior map[string]bool) bool {
	if s, ok := v.(string); ok && strings.HasPrefix(s, "$") {
		switch {
		case strings.HasPrefix(s, "$in."):
			got := inputs[strings.TrimPrefix(s, "$in.")]
			return got == want || (got == "positive_integer" && want == "integer")
		case strings.HasPrefix(s, "$step."):
			return want == "uuid" && prior[strings.TrimPrefix(s, "$step.")]
		default:
			return false
		}
	}
	_, ok := normalize(want, v)
	return ok
}

func Validate(spec Spec, schema engine.Spec) error {
	if len(spec) > 128 {
		return invalid("a project may define up to 128 workflows")
	}
	rs := index(schema)
	for _, name := range keys(spec) {
		op := spec[name]
		if err := validateOperation(name, op, rs); err != nil {
			return err
		}
		for i := 1; i < len(op.Steps); i++ {
			if conflicts(op.Steps[i-1], op.Steps[i], rs) {
				return &Error{"workflow_conflict", 400, "An update contradicts the preceding update on the same row."}
			}
		}
	}
	return nil
}

// Only adjacent steps with statically identical targets prove a conflict.
// This is a compiler diagnostic; Run still executes previously stored definitions.
func conflicts(first, next Step, rs resources) bool {
	if first.Op != "update" || next.Op != "update" || first.Resource != next.Resource || len(first.If) != 0 || len(next.If) != 0 {
		return false
	}
	a, _ := first.ID.(string)
	b, _ := next.ID.(string)
	sameInput := strings.HasPrefix(a, "$in.") && a == b
	sameLiteral := uuid.MatchString(a) && strings.EqualFold(a, b)
	if !sameInput && !sameLiteral {
		return false
	}
	for name, required := range next.When {
		assigned, ok := first.Set[name]
		if !ok {
			continue
		}
		kind := fieldType(rs[first.Resource][name].Type)
		switch kind {
		case "boolean", "integer", "positive_integer", "text":
		default:
			continue
		}
		left, leftLiteral := comparableLiteral(kind, assigned)
		right, rightLiteral := comparableLiteral(kind, required)
		if leftLiteral && rightLiteral && left != right {
			return true
		}
	}
	return false
}

func comparableLiteral(kind string, value any) (any, bool) {
	if text, ok := value.(string); ok && strings.HasPrefix(text, "$") {
		return nil, false
	}
	return normalize(kind, value)
}

func validateOperation(name string, op Operation, rs resources) error {
	if !identifier.MatchString(name) || len(op.Inputs) > 32 || len(op.Steps) == 0 || len(op.Steps) > 32 {
		return invalid("invalid workflow name, input count, or step count")
	}
	for name, t := range op.Inputs {
		if !identifier.MatchString(name) || !supported(t) {
			return invalid("invalid input name or type")
		}
	}
	prior := map[string]bool{}
	for _, s := range op.Steps {
		fields, exists := rs[s.Resource]
		if _, dup := prior[s.Name]; dup || !identifier.MatchString(s.Name) || !exists || !identifier.MatchString(s.Resource) {
			return invalid("invalid step name or resource")
		}
		switch s.Op {
		case "insert":
			if s.ID != nil || len(s.Take)+len(s.When) > 0 {
				return invalid("insert accepts set and if")
			}
			for _, f := range fields {
				if _, given := s.Set[f.Name]; f.Required && !given {
					return invalid("missing required insert field " + f.Name)
				}
			}
		case "update":
			if !operandType(s.ID, "uuid", op.Inputs, prior) || len(s.Set)+len(s.Take) == 0 {
				return invalid("update requires a UUID id and a mutation")
			}
		default:
			return invalid("unknown step operation")
		}
		for k, v := range s.If {
			t, ok := op.Inputs[k]
			if !ok || !operandType(v, t, op.Inputs, prior) {
				return invalid("invalid if comparison")
			}
		}
		for _, operands := range []map[string]any{s.Set, s.When} {
			for k, v := range operands {
				f, ok := fields[k]
				if !ok || !identifier.MatchString(k) || !operandType(v, fieldType(f.Type), op.Inputs, prior) {
					return invalid("invalid field or expression in step " + s.Name)
				}
			}
		}
		for k, v := range s.Take {
			f, ok := fields[k]
			_, overlap := s.Set[k]
			if !ok || !identifier.MatchString(k) || overlap || fieldType(f.Type) != "integer" || !operandType(v, "positive_integer", op.Inputs, prior) {
				return invalid("take requires an integer field and a positive integer amount")
			}
		}
		prior[s.Name] = len(s.If) == 0 // Conditional steps may have no result.
	}
	return nil
}

func resolve(v any, in map[string]any, ids map[string]string) any {
	s, ok := v.(string)
	if !ok {
		return v
	}
	if key, ref := strings.CutPrefix(s, "$in."); ref {
		return in[key]
	}
	if key, ref := strings.CutPrefix(s, "$step."); ref {
		return ids[key]
	}
	return v
}

func selected(s Step, types map[string]string, in map[string]any, ids map[string]string) bool {
	for k, v := range s.If {
		b, _ := normalize(types[k], resolve(v, in, ids))
		if in[k] != b {
			return false
		}
	}
	return true
}

// Run returns identifiers of executed steps. The caller authorizes this operation
// and rolls back the entire transaction on error, including any earlier steps.
func Run(ctx context.Context, tx *sql.Tx, spec Spec, schema engine.Spec, name string, input map[string]any) (any, error) {
	op, ok := spec[name]
	if !ok {
		return nil, &Error{"unknown_workflow", 404, "unknown workflow"}
	}
	rs := index(schema)
	if err := validateOperation(name, op, rs); err != nil {
		return nil, err
	}
	if len(input) != len(op.Inputs) {
		return nil, badInput()
	}
	in := map[string]any{}
	for k, t := range op.Inputs {
		value, valid := normalize(t, input[k])
		if !valid {
			return nil, badInput()
		}
		in[k] = value
	}
	ids := map[string]string{}
	for _, s := range op.Steps {
		if !selected(s, op.Inputs, in, ids) {
			continue
		}
		if s.Op == "insert" {
			row := map[string]any{}
			for k, v := range s.Set {
				row[k], _ = normalize(fieldType(rs[s.Resource][k].Type), resolve(v, in, ids))
			}
			result, err := engine.Records(ctx, tx, schema, s.Resource, "", "POST", url.Values{"fields": {"id"}}, row, true)
			if err != nil {
				return nil, err
			}
			record, ok := result.(map[string]any)
			id, valid := record["id"].(string)
			if !ok || !valid || !uuid.MatchString(id) {
				return nil, &Error{"workflow_failed", 500, "unexpected insert result"}
			}
			ids[s.Name] = id
		} else {
			query, args := updateQuery(s, rs[s.Resource], in, ids)
			var id string
			err := tx.QueryRowContext(ctx, query, args...).Scan(&id)
			if errors.Is(err, sql.ErrNoRows) {
				return nil, &Error{"condition_failed", 409, "resource condition was not satisfied"}
			}
			if err != nil {
				var state interface{ SQLState() string }
				if errors.As(err, &state) {
					switch state.SQLState() {
					case engine.ProjectWriteFenceSQLState:
						return nil, engine.ErrProjectWriteFenced
					case "23505", "23503", "23514", "23502":
						return nil, &Error{"constraint_conflict", 409, "the update conflicts with a data constraint"}
					case "40001", "40P01":
						return nil, &Error{"retry_transaction", 409, "retry the operation in a new transaction"}
					}
				}
				return nil, &Error{"workflow_failed", 500, "the update could not be completed"}
			}
			ids[s.Name] = id
		}
	}
	return map[string]any{"steps": ids}, nil
}

// Names come only from validateOperation. Every value is bound as a parameter.
func updateQuery(s Step, fields map[string]engine.Field, in map[string]any, ids map[string]string) (string, []any) {
	args := []any{resolve(s.ID, in, ids)}
	set := []string{}
	where := []string{`"id" = $1`}
	bind := func(v any) string { args = append(args, v); return "$" + strconv.Itoa(len(args)) }
	col := func(name string) string { return `"` + name + `"` }
	for _, k := range keys(s.Set) {
		v, _ := normalize(fieldType(fields[k].Type), resolve(s.Set[k], in, ids))
		set = append(set, col(k)+" = "+bind(v))
	}
	for _, k := range keys(s.Take) {
		v, _ := normalize("positive_integer", resolve(s.Take[k], in, ids))
		n := bind(v)
		set = append(set, col(k)+" = "+col(k)+" - "+n)
		where = append(where, col(k)+" >= "+n)
	}
	for _, k := range keys(s.When) {
		v, _ := normalize(fieldType(fields[k].Type), resolve(s.When[k], in, ids))
		where = append(where, col(k)+" = "+bind(v))
	}
	return fmt.Sprintf(`UPDATE "r_%s" SET %s WHERE %s RETURNING "id"::text`, s.Resource, strings.Join(set, ", "), strings.Join(where, " AND ")), args
}
