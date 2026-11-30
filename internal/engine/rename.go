package engine

import (
	"context"
	"database/sql"
	"fmt"
	"strings"
)

// The old definition is projected into the new names solely for comparison.
// Native renames are performed first; all later DDL addresses final names.
type alignment struct {
	previous   Spec
	changes    []string
	statements []string
}
type namedObject struct{ name, id string }

func resourceNames(rs []Resource) []namedObject {
	out := make([]namedObject, len(rs))
	for i, r := range rs {
		out[i] = namedObject{r.Name, r.ID}
	}
	return out
}
func fieldNames(fs []Field) []namedObject {
	out := make([]namedObject, len(fs))
	for i, f := range fs {
		out[i] = namedObject{f.Name, f.ID}
	}
	return out
}

// An existing ID always wins. Legacy objects acquire an ID under their current
// name. Reject name reuse and swaps in one revision to keep the plan unambiguous.
func matchObjects(old, next []namedObject, scope string) (map[string]string, error) {
	before := map[string]bool{}
	after := map[string]namedObject{}
	ids := map[string]namedObject{}
	for _, o := range old {
		before[o.name] = true
	}
	for _, n := range next {
		after[n.name] = n
		if n.id != "" {
			ids[n.id] = n
		}
	}
	matched := map[string]string{}
	for _, o := range old {
		n, ok := after[o.name]
		if o.id != "" {
			n, ok = ids[o.id]
		}
		if !ok {
			return nil, unsafe(scope + o.name)
		}
		if n.name != o.name {
			_, reused := after[o.name]
			if reused || before[n.name] {
				return nil, unsafe(scope + n.name)
			}
		}
		matched[o.name] = n.name
	}
	return matched, nil
}

func align(old, next Spec) (alignment, error) {
	var a alignment
	if err := Validate(old); err != nil {
		return a, err
	}
	if err := Validate(next); err != nil {
		return a, err
	}
	tables, err := matchObjects(resourceNames(old.Resources), resourceNames(next.Resources), "")
	if err != nil {
		return a, err
	}
	after := resourceIndex(next)
	for _, r := range old.Resources {
		n := after[tables[r.Name]]
		if r.Name != n.Name {
			a.changes = append(a.changes, "rename resource "+r.Name+" to "+n.Name)
			a.statements = append(a.statements, "ALTER TABLE "+table(r.Name)+" RENAME TO "+table(n.Name))
		} else if r.ID == "" && n.ID != "" {
			a.changes = append(a.changes, "assign resource id "+n.Name)
		}
		names, err := matchObjects(fieldNames(r.Fields), fieldNames(n.Fields), r.Name+".")
		if err != nil {
			return a, err
		}
		nf := fieldIndex(n)
		mapped := r
		mapped.Indexes = alignIndexes(r.Indexes, names)
		mapped.Name = n.Name
		mapped.ID = n.ID
		mapped.OwnerField = names[r.OwnerField]
		mapped.Fields = make([]Field, 0, len(r.Fields))
		for _, f := range r.Fields {
			to := nf[names[f.Name]]
			if f.Name != to.Name {
				a.changes = append(a.changes, fmt.Sprintf("rename field %s.%s to %s", n.Name, f.Name, to.Name))
				a.statements = append(a.statements, "ALTER TABLE "+table(n.Name)+" RENAME COLUMN "+quoted(f.Name)+" TO "+quoted(to.Name))
			} else if f.ID == "" && to.ID != "" {
				a.changes = append(a.changes, "assign field id "+n.Name+"."+to.Name)
			}
			f.Name = to.Name
			f.ID = to.ID
			f.References = tables[f.References]
			mapped.Fields = append(mapped.Fields, f)
		}
		a.previous.Resources = append(a.previous.Resources, mapped)
	}
	return a, nil
}

// PostgreSQL retains index names through a table/column rename. A later
// resource can reuse the previous public name while the old index still exists.
func availableDatabaseName(ctx context.Context, tx *sql.Tx, prefix, resource, field string) (string, error) {
	name := databaseName(prefix, resource, field)
	var free bool
	if err := tx.QueryRowContext(ctx, "SELECT to_regclass($1) IS NULL", name).Scan(&free); err != nil {
		return "", databaseError(err)
	}
	if free {
		return name, nil
	}
	id, err := newID()
	if err != nil {
		return "", err
	}
	return quoted(prefix + "_" + strings.ReplaceAll(id, "-", "")), nil
}
