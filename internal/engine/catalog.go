package engine

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"strings"
)

const MaxCatalogRows = 2000
const MaxCatalogBytes = 8 << 20

var ErrCatalogSnapshotLimit = &Error{Status: 413, Code: "catalog_snapshot_limit", Message: "A scoped catalog supports up to 2,000 records and 8 MiB of JSON."}

// ReadCatalog takes the same field projection and row predicates as a normal
// named-role or assigned-session read. Keep the row JSON intact, including
// arbitrary-precision numeric values nested in user JSON fields.
func ReadCatalog(ctx context.Context, tx *sql.Tx, spec Spec, policies Policies, role, actor, resource string) ([]string, json.RawMessage, error) {
	alias, named := strings.CutPrefix(role, "role:")
	if !named {
		alias, named = strings.CutPrefix(role, "session:")
	}
	if !named || alias == "" {
		return nil, nil, queryDenied()
	}
	if _, ok := policies[alias][resource]; !ok {
		return nil, nil, queryDenied()
	}
	res, ok := resourceIndex(spec)[resource]
	if !ok {
		return nil, nil, missing()
	}
	var b bindings
	view, predicates, err := queryAccess(res, policies, role, actor, &b)
	if err != nil {
		return nil, nil, err
	}
	fields, err := view.projection(nil)
	if err != nil {
		return nil, nil, err
	}
	stmt := "SELECT " + fields + " FROM " + table(resource)
	if len(predicates) > 0 {
		stmt += " WHERE " + strings.Join(predicates, " AND ")
	}
	stmt += fmt.Sprintf(" ORDER BY id LIMIT %d", MaxCatalogRows+1)
	// Bound bytes crossing the database connection even if the driver drains
	// pending rows on Close. The ordered window counts lengths without building
	// a JSON aggregate. OFFSET 0 keeps JSON conversion in the subquery.
	stmt = fmt.Sprintf("SELECT CASE WHEN sum(octet_length(item)) OVER "+
		"(ORDER BY id ROWS UNBOUNDED PRECEDING) <= %d THEN item END FROM "+
		"(SELECT v.id, row_to_json(v)::text AS item FROM (%s) AS v OFFSET 0) AS encoded ORDER BY id", MaxCatalogBytes, stmt)
	rows, err := tx.QueryContext(ctx, stmt, b.args...)
	if err != nil {
		return nil, nil, databaseError(err)
	}
	defer rows.Close()
	var data bytes.Buffer
	data.WriteByte('[')
	for count := 0; rows.Next(); count++ {
		if count >= MaxCatalogRows {
			return nil, nil, ErrCatalogSnapshotLimit
		}
		var raw []byte
		if err := rows.Scan(&raw); err != nil {
			return nil, nil, databaseError(err)
		}
		if raw == nil || data.Len()+len(raw)+1 > MaxCatalogBytes {
			return nil, nil, ErrCatalogSnapshotLimit
		}
		if count > 0 {
			data.WriteByte(',')
		}
		data.Write(raw)
	}
	if err := rows.Err(); err != nil {
		return nil, nil, databaseError(err)
	}
	data.WriteByte(']')
	return view.order, data.Bytes(), nil
}
