package engine

import (
	"context"
	"database/sql"
	"errors"
)

// A native foreign key verifies existence. For end-user writes the referenced
// row must also belong to that user whenever its resource declares ownership.
func checkOwnedReferences(ctx context.Context, tx *sql.Tx, s Spec, v recordView, body, defaults map[string]any, owner string) error {
	resources := resourceIndex(s)
	for _, field := range v.resource.Fields {
		val, set := body[field.Name]
		if field.References == "" {
			continue
		}
		if _, ok := v.visible[field.Name]; set && !ok {
			return unknownField(field.Name)
		}
		if !set {
			val = defaults[field.Name]
		}
		if val == nil {
			continue
		}
		target := resources[field.References]
		if target.OwnerField == "" {
			continue
		}
		id, err := value(field, val, false)
		if err != nil {
			return err
		}
		var one int
		err = tx.QueryRowContext(ctx, "SELECT 1 FROM "+table(target.Name)+" WHERE id=$1::text::uuid AND "+quoted(target.OwnerField)+"=$2::text::uuid FOR SHARE", id, owner).Scan(&one)
		if errors.Is(err, sql.ErrNoRows) {
			return invalid(field.Name, "This related record is unavailable.")
		}
		if err != nil {
			return databaseError(err)
		}
	}
	return nil
}
