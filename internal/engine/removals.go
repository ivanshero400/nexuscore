package engine

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"reflect"
	"slices"
	"sort"
	"strings"
)

// Removal describes the schema object and data an approved revision will delete.
type Removal struct {
	DependentIndexes []string `json:"dependent_indexes,omitempty"`
	Kind             string   `json:"kind"`
	Resource         string   `json:"resource"`
	Field            string   `json:"field,omitempty"`
	ResourceID       string   `json:"resource_id,omitempty"`
	FieldID          string   `json:"field_id,omitempty"`
}

type RemovalPreview struct {
	Removals []Removal `json:"removals"`
	Digest   string    `json:"digest"`
}

// RemovalPlan accepts removal-only revisions. Renames, additions and changes
// to retained objects each require a separate revision, even if normally safe.
func RemovalPlan(old, next Spec) (RemovalPreview, error) {
	var preview RemovalPreview
	if next.Resources == nil {
		return preview, invalid("resources", "Explicitly list the resources to retain, using [] to remove them all.")
	}
	if err := Validate(old); err != nil {
		return preview, err
	}
	if err := Validate(next); err != nil {
		return preview, err
	}

	before, after := resourceIndex(old), resourceIndex(next)
	for _, r := range next.Resources {
		prior, found := before[r.Name]
		if !found {
			return preview, unsafe(r.Name)
		}
		if len(prior.Fields) > 0 && r.Fields == nil {
			return preview, invalid(r.Name+".fields", "Explicitly list retained fields, using [] to remove them all.")
		}
		// Dropping a column also drops its native dependent indexes. All
		// indexes on surviving columns must remain byte-for-byte equivalent.
		remainingFields := fieldIndex(r)
		var retainedIndexes []Index
		for _, ix := range prior.Indexes {
			keep := true
			for _, f := range ix.Fields {
				if _, ok := remainingFields[f]; !ok && f != "id" {
					keep = false
					break
				}
			}
			if keep {
				retainedIndexes = append(retainedIndexes, ix)
			}
		}
		prior.Indexes = retainedIndexes
		previousFields := fieldIndex(prior)
		prior.Fields = nil
		metadata := r
		metadata.Fields = nil
		if len(metadata.Indexes) == 0 {
			metadata.Indexes = nil
		}
		if !reflect.DeepEqual(prior, metadata) {
			return preview, unsafe(r.Name)
		}
		for _, f := range r.Fields {
			from, found := previousFields[f.Name]
			if !found || from != f {
				return preview, unsafe(r.Name + "." + f.Name)
			}
		}
	}
	var removals []Removal
	for _, r := range old.Resources {
		retained, keep := after[r.Name]
		if !keep {
			removals = append(removals, Removal{Kind: "resource", Resource: r.Name, ResourceID: r.ID})
			continue
		}
		fields := fieldIndex(retained)
		for _, f := range r.Fields {
			if _, keep := fields[f.Name]; !keep {
				var indexes []string
				for _, ix := range r.Indexes {
					if slices.Contains(ix.Fields, f.Name) {
						indexes = append(indexes, ix.Name)
					}
				}
				sort.Strings(indexes)
				removals = append(removals, Removal{Kind: "field", Resource: r.Name, Field: f.Name, ResourceID: r.ID, FieldID: f.ID, DependentIndexes: indexes})
			}
		}
	}
	if len(removals) == 0 {
		return preview, &Error{Status: 400, Code: "removal_required", Message: "The revision must remove at least one resource or field."}
	}
	sort.Slice(removals, func(i, j int) bool {
		a, b := removals[i], removals[j]
		if a.Resource != b.Resource {
			return a.Resource < b.Resource
		}
		return a.Field < b.Field
	})
	// The digest commits to both complete engine definitions. Human authorization
	// also binds project, full project version, target digest and actor at the API.
	raw, err := json.Marshal(struct {
		Format   string    `json:"format"`
		Before   Spec      `json:"before"`
		After    Spec      `json:"after"`
		Removals []Removal `json:"removals"`
	}{"nexuscore.removals.v1", old, next, removals})
	if err != nil {
		return preview, err
	}
	sum := sha256.Sum256(raw)
	return RemovalPreview{Removals: removals, Digest: hex.EncodeToString(sum[:])}, nil
}

// ApplyWithRemovals is intentionally separate from Apply. The caller owns the
// transaction and verifies an independently authorized approval before passing
// its stored digest. A client-supplied digest alone is never an authorization.
func ApplyWithRemovals(ctx context.Context, tx *sql.Tx, old, next Spec, approvedDigest string) error {
	plan, err := RemovalPlan(old, next)
	if err != nil {
		return err
	}
	if subtle.ConstantTimeCompare([]byte(plan.Digest), []byte(approvedDigest)) != 1 {
		return &Error{Status: 403, Code: "removal_approval_required", Message: "An authorized approval for this exact removal plan is required."}
	}
	run := func(stmt string) error {
		_, err := tx.ExecContext(ctx, stmt)
		if err == nil {
			return nil
		}
		var state interface{ SQLState() string }
		if errors.As(err, &state) && state.SQLState() == "2BP01" {
			return &Error{Status: 409, Code: "dependent_object", Message: "An existing database object depends on the removal target."}
		}
		return databaseError(err)
	}
	var tables []string
	for _, r := range plan.Removals {
		if r.Kind == "resource" {
			tables = append(tables, table(r.Resource))
			continue
		}
		if err := run("ALTER TABLE " + table(r.Resource) + " DROP COLUMN " + quoted(r.Field) + " RESTRICT"); err != nil {
			return err
		}
	}
	// One DROP command supports cycles entirely within the removal set.
	// Dependencies from surviving relations abort the transaction.
	if len(tables) > 0 {
		return run("DROP TABLE " + strings.Join(tables, ", ") + " RESTRICT")
	}
	return nil
}
