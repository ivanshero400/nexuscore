package engine

import (
	"context"
	"database/sql"
	"fmt"
	"slices"
	"strings"
)

// Index names identify declarations within a resource. Fields are ordered in
// PostgreSQL's B-tree key order, including for a compound unique constraint.
type Index struct {
	Name   string   `json:"name"`
	Fields []string `json:"fields"`
	Unique bool     `json:"unique,omitempty"`
}

func validateIndexes(r Resource, path string) error {
	if len(r.Indexes) > 16 {
		return invalid(path+".indexes", "Declare up to 16 compound indexes per resource.")
	}
	names, sequences := map[string]bool{}, map[string]bool{}
	fields := fieldIndex(r)
	for n, i := range r.Indexes {
		p := fmt.Sprintf("%s.indexes[%d]", path, n)
		if !identifier.MatchString(i.Name) || names[i.Name] {
			return invalid(p+".name", "Use a unique lowercase index name.")
		}
		names[i.Name] = true
		sequence := strings.Join(i.Fields, "/")
		if len(i.Fields) < 2 || len(i.Fields) > 8 || sequences[sequence] {
			return invalid(p+".fields", "Use a unique sequence of two to eight fields.")
		}
		sequences[sequence] = true
		used := map[string]bool{}
		for _, f := range i.Fields {
			_, exists := fields[f]
			if (!exists && f != "id") || used[f] {
				return invalid(p+".fields", "Fields must exist and occur once in the index.")
			}
			used[f] = true
		}
	}
	return nil
}
func indexByName(xs []Index) map[string]Index {
	m := make(map[string]Index, len(xs))
	for _, x := range xs {
		m[x.Name] = x
	}
	return m
}
func alignIndexes(xs []Index, names map[string]string) []Index {
	if len(xs) == 0 {
		return nil
	}
	aligned := make([]Index, 0, len(xs))
	for _, x := range xs {
		fields := make([]string, len(x.Fields))
		for i, f := range x.Fields {
			if f == "id" {
				fields[i] = "id"
			} else {
				fields[i] = names[f]
			}
		}
		x.Fields = fields
		aligned = append(aligned, x)
	}
	return aligned
}
func compoundChanges(old, next Resource) ([]string, error) {
	before, after := indexByName(old.Indexes), indexByName(next.Indexes)
	for _, a := range old.Indexes {
		b, ok := after[a.Name]
		if !ok || a.Unique != b.Unique || !slices.Equal(a.Fields, b.Fields) {
			return nil, unsafe(next.Name + ".indexes." + a.Name)
		}
	}
	var changes []string
	for _, b := range next.Indexes {
		if _, exists := before[b.Name]; !exists {
			kind := "index"
			if b.Unique {
				kind = "unique constraint"
			}
			changes = append(changes, "create "+kind+" "+next.Name+"."+b.Name)
		}
	}
	return changes, nil
}
func createCompoundIndexes(ctx context.Context, tx *sql.Tx, old, next Resource) error {
	before := indexByName(old.Indexes)
	for _, x := range next.Indexes {
		if _, ok := before[x.Name]; ok {
			continue
		}
		name, e := availableDatabaseName(ctx, tx, "cx", next.Name, x.Name)
		if e != nil {
			return e
		}
		cols := make([]string, len(x.Fields))
		for j, f := range x.Fields {
			cols[j] = quoted(f)
		}
		fields := " (" + strings.Join(cols, ",") + ")"
		query := "CREATE INDEX " + name + " ON " + table(next.Name) + fields
		if x.Unique {
			query = "ALTER TABLE " + table(next.Name) + " ADD CONSTRAINT " + name + " UNIQUE" + fields
		}
		if _, err := tx.ExecContext(ctx, query); err != nil {
			return databaseError(err)
		}
	}
	return nil
}
