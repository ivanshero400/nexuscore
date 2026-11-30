package engine

import (
	"encoding/hex"
	"strings"
)

// TransferProjection serializes exact decimals and 64-bit integers as strings
// so a portable archive survives common client JSON implementations.
func TransferProjection(r Resource) string {
	cols := []string{"id"}
	for _, f := range r.Fields {
		col := quoted(f.Name)
		switch fieldTypes[f.Type].kind {
		case "decimal", "integer":
			col += "::text AS " + quoted(f.Name)
		}
		cols = append(cols, col)
	}
	return strings.Join(cols, ",")
}

// ValidateNativeRecord validates the PostgreSQL JSON row representation used in
// portable archives. The regular CRUD wire format uses Base64 for byte columns.
func ValidateNativeRecord(r Resource, row map[string]any) error {
	if _, err := value(idField, row["id"], false); err != nil {
		return err
	}
	count := 1
	for _, f := range r.Fields {
		input, present := row[f.Name]
		if present {
			count++
		}
		if fieldTypes[f.Type].kind == "bytes" && input != nil {
			raw, ok := input.(string)
			if !ok || !strings.HasPrefix(raw, "\\x") {
				return invalid(f.Name, "Expected a hexadecimal byte string.")
			}
			if _, err := hex.DecodeString(raw[2:]); err != nil {
				return invalid(f.Name, "Expected a hexadecimal byte string.")
			}
			continue
		}
		if _, err := value(f, input, fieldTypes[f.Type].kind == "integer"); err != nil {
			return err
		}
	}
	if len(row) != count {
		return invalid("records", "Record contains undeclared fields.")
	}
	return nil
}
