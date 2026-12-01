// Package engine compiles project definitions into native PostgreSQL tables.
package engine

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"errors"
	"fmt"
	"regexp"
	"sort"
	"strings"
)

type Spec struct {
	Resources []Resource `json:"resources"`
}

type Resource struct {
	Indexes    []Index `json:"indexes,omitempty"`
	ID         string  `json:"id,omitempty"`
	Realtime   bool    `json:"realtime,omitempty"`
	OwnerField string  `json:"owner_field,omitempty"`
	Name       string  `json:"name"`
	Fields     []Field `json:"fields"`
}

type Field struct {
	ID         string `json:"id,omitempty"`
	Name       string `json:"name"`
	Type       string `json:"type"`
	Required   bool   `json:"required,omitempty"`
	Private    bool   `json:"private,omitempty"`
	Unique     bool   `json:"unique,omitempty"`
	Indexed    bool   `json:"indexed,omitempty"`
	References string `json:"references,omitempty"`
}

type Error struct {
	Status  int    `json:"-"`
	Code    string `json:"code"`
	Field   string `json:"field,omitempty"`
	Message string `json:"message"`
}

func (e *Error) Error() string { return e.Message }

func invalid(field, message string) *Error {
	return &Error{Status: 400, Code: "invalid_input", Field: field, Message: message}
}

func missing() *Error {
	return &Error{Status: 404, Code: "not_found", Message: "The requested resource or record was not found."}
}

func unsafe(field string) *Error {
	return &Error{Status: 409, Code: "unsafe_migration", Field: field, Message: "This change requires an explicit data or permission migration."}
}

// ProjectWriteFenceSQLState is raised by the native record and definition guards.
const ProjectWriteFenceSQLState = "NXF01"

var ErrProjectWriteFenced = &Error{Status: 409, Code: "project_write_fenced", Message: "Project record and definition writes are paused for handoff."}

// Only return public error data. PostgreSQL details may contain stored records.
func databaseError(err error) error {
	if errors.Is(err, sql.ErrNoRows) {
		return missing()
	}
	var state interface{ SQLState() string }
	if errors.As(err, &state) {
		switch state.SQLState() {
		case ProjectWriteFenceSQLState:
			return ErrProjectWriteFenced
		case "23505", "23503", "23P01":
			return &Error{Status: 409, Code: "constraint_conflict", Message: "The operation conflicts with a uniqueness or relationship constraint."}
		case "23502", "23514":
			return invalid("record", "The record does not satisfy its schema.")
		case "40001", "40P01", "55P03":
			return &Error{Status: 409, Code: "retry_transaction", Message: "Retry the operation in a new transaction."}
		case "57014":
			return &Error{Status: 503, Code: "query_cancelled", Message: "The database operation was interrupted."}
		}
		if strings.HasPrefix(state.SQLState(), "22") {
			return invalid("record", "A value is outside the allowed database range or format.")
		}
	}
	return &Error{Status: 500, Code: "database_error", Message: "The database operation could not be completed."}
}

var logicalID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`)

var identifier = regexp.MustCompile(`^[a-z][a-z0-9_]{0,47}$`)

type fieldType struct{ kind, sql string }

var fieldTypes = map[string]fieldType{
	"string": {"text", "text"}, "text": {"text", "text"},
	"integer": {"integer", "bigint"}, "int": {"integer", "bigint"}, "bigint": {"integer", "bigint"},
	"number": {"number", "double precision"}, "float": {"number", "double precision"},
	"decimal": {"decimal", "numeric"}, "numeric": {"decimal", "numeric"},
	"boolean": {"boolean", "boolean"}, "bool": {"boolean", "boolean"},
	"uuid": {"uuid", "uuid"}, "date": {"date", "date"},
	"timestamp": {"timestamp", "timestamptz"}, "datetime": {"timestamp", "timestamptz"},
	"json": {"json", "jsonb"}, "jsonb": {"json", "jsonb"},
	"bytes": {"bytes", "bytea"}, "binary": {"bytes", "bytea"},
}

func Validate(s Spec) error {
	if len(s.Resources) > 128 {
		return invalid("resources", "A definition may contain up to 128 resources.")
	}
	names := make(map[string]bool, len(s.Resources))
	resourceIDs := map[string]bool{}
	for i, r := range s.Resources {
		path := fmt.Sprintf("resources[%d]", i)
		if !identifier.MatchString(r.Name) || names[r.Name] {
			return invalid(path+".name", "Use a unique lowercase identifier of up to 48 characters.")
		}
		names[r.Name] = true
		if r.ID != "" {
			if !logicalID.MatchString(r.ID) || resourceIDs[r.ID] {
				return invalid(path+".id", "Use a unique stable resource ID of up to 64 letters, digits, hyphens or underscores.")
			}
			resourceIDs[r.ID] = true
		}
		if len(r.Fields) > 128 {
			return invalid(path+".fields", "A resource may contain up to 128 fields.")
		}
		used := map[string]bool{"id": true, "tableoid": true, "xmin": true, "xmax": true, "cmin": true, "cmax": true, "ctid": true}
		fieldIDs := map[string]bool{}
		ownerValid := r.OwnerField == ""
		for j, f := range r.Fields {
			if r.OwnerField == f.Name && fieldTypes[f.Type].kind == "uuid" && f.Required && f.References == "" {
				ownerValid = true
			}
			fp := fmt.Sprintf("%s.fields[%d]", path, j)
			if !identifier.MatchString(f.Name) || used[f.Name] {
				return invalid(fp+".name", "Use a unique lowercase field name. The id and system columns are reserved.")
			}
			used[f.Name] = true
			if f.ID != "" {
				if !logicalID.MatchString(f.ID) || fieldIDs[f.ID] {
					return invalid(fp+".id", "Use a unique stable field ID within the resource.")
				}
				fieldIDs[f.ID] = true
			}
			typ, ok := fieldTypes[f.Type]
			if !ok {
				return invalid(fp+".type", "The field type is unsupported.")
			}
			if f.References != "" && typ.kind != "uuid" {
				return invalid(fp+".references", "A reference must have UUID type.")
			}
		}
		if err := validateIndexes(r, path); err != nil {
			return err
		}
		if !ownerValid {
			return invalid(path+".owner_field", "The owner field must be a required UUID without a resource reference.")
		}
	}
	for i, r := range s.Resources {
		for j, f := range r.Fields {
			if f.References != "" && !names[f.References] {
				return invalid(fmt.Sprintf("resources[%d].fields[%d].references", i, j), "The referenced resource is missing.")
			}
		}
	}
	return nil
}

func quoted(name string) string { return `"` + strings.ReplaceAll(name, `"`, `""`) + `"` }
func table(name string) string  { return quoted("r_" + name) }

func resourceIndex(s Spec) map[string]Resource {
	out := make(map[string]Resource, len(s.Resources))
	for _, r := range s.Resources {
		out[r.Name] = r
	}
	return out
}
func fieldIndex(r Resource) map[string]Field {
	out := make(map[string]Field, len(r.Fields))
	for _, f := range r.Fields {
		out[f.Name] = f
	}
	return out
}

// Changes validates the whole migration, including explicit identity-preserving renames.
func Changes(old, next Spec) ([]string, error) {
	a, err := align(old, next)
	if err != nil {
		return nil, err
	}
	return compareAligned(a, next)
}
func compareAligned(a alignment, next Spec) ([]string, error) {
	old := a.previous
	before, after := resourceIndex(old), resourceIndex(next)
	changes := append([]string{}, a.changes...)
	for _, r := range old.Resources {
		n, ok := after[r.Name]
		if !ok {
			return nil, unsafe(r.Name)
		}
		if r.OwnerField != n.OwnerField {
			return nil, unsafe(r.Name + ".owner_field")
		}
		fields := fieldIndex(n)
		for _, f := range r.Fields {
			nf, ok := fields[f.Name]
			if !ok || fieldTypes[nf.Type].kind != fieldTypes[f.Type].kind || nf.Required != f.Required || nf.Unique != f.Unique || f.Indexed && !nf.Indexed || nf.References != f.References || f.Private && !nf.Private {
				return nil, unsafe(r.Name + "." + f.Name)
			}
			if !f.Indexed && nf.Indexed {
				changes = append(changes, "index field "+r.Name+"."+f.Name)
			}
			if !f.Private && nf.Private {
				changes = append(changes, "restrict field "+r.Name+"."+f.Name)
			}
		}
	}
	for _, r := range next.Resources {
		o, existed := before[r.Name]
		more, err := compoundChanges(o, r)
		if err != nil {
			return nil, err
		}
		changes = append(changes, more...)
		if !existed {
			changes = append(changes, "create resource "+r.Name)
		}
		fields := fieldIndex(o)
		for _, f := range r.Fields {
			if _, ok := fields[f.Name]; ok {
				continue
			}
			if existed && f.Required {
				return nil, unsafe(r.Name + "." + f.Name)
			}
			changes = append(changes, "add field "+r.Name+"."+f.Name)
		}
	}
	sort.Strings(changes)
	return changes, nil
}

func databaseName(prefix, resource, field string) string {
	sum := sha256.Sum256([]byte(resource + "/" + field))
	return quoted(fmt.Sprintf("%s_%x", prefix, sum[:12]))
}

// Apply runs inside the caller's tenant transaction. Tables are created before
// new references so self-references and cycles resolve in one migration.
func Apply(ctx context.Context, tx *sql.Tx, old, next Spec) error {
	a, err := align(old, next)
	if err != nil {
		return err
	}
	if _, err := compareAligned(a, next); err != nil {
		return err
	}
	before := resourceIndex(a.previous)
	run := func(stmt string) error {
		if _, err := tx.ExecContext(ctx, stmt); err != nil {
			return databaseError(err)
		}
		return nil
	}
	for _, stmt := range a.statements {
		if err := run(stmt); err != nil {
			return err
		}
	}
	for _, r := range next.Resources {
		if _, ok := before[r.Name]; ok {
			continue
		}
		pk, err := availableDatabaseName(ctx, tx, "pk", r.Name, "id")
		if err != nil {
			return err
		}
		if err := run("CREATE TABLE " + table(r.Name) + " (id uuid CONSTRAINT " + pk + " PRIMARY KEY)"); err != nil {
			return err
		}
	}
	for _, r := range next.Resources {
		prev := fieldIndex(before[r.Name])
		for _, f := range r.Fields {
			oldField, existing := prev[f.Name]
			if !existing {
				ddl := "ALTER TABLE " + table(r.Name) + " ADD COLUMN " + quoted(f.Name) + " " + fieldTypes[f.Type].sql
				if f.Required {
					ddl += " NOT NULL"
				}
				if f.Unique {
					unique, err := availableDatabaseName(ctx, tx, "uq", r.Name, f.Name)
					if err != nil {
						return err
					}
					ddl += " CONSTRAINT " + unique + " UNIQUE"
				}
				if f.References != "" {
					ddl += " REFERENCES " + table(f.References) + " (id)"
				}
				if err := run(ddl); err != nil {
					return err
				}
			}
			needsIndex := !f.Unique && (f.References != "" || f.Indexed || f.Name == r.OwnerField)
			alreadyIndexed := existing && (oldField.Indexed || oldField.References != "" || oldField.Unique || f.Name == r.OwnerField)
			if needsIndex && !alreadyIndexed {
				index, err := availableDatabaseName(ctx, tx, "ri", r.Name, f.Name)
				if err != nil {
					return err
				}
				if err := run("CREATE INDEX " + index + " ON " + table(r.Name) + " (" + quoted(f.Name) + ")"); err != nil {
					return err
				}
			}
		}
		if err := createCompoundIndexes(ctx, tx, before[r.Name], r); err != nil {
			return err
		}
	}
	return nil
}
