package engine

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/url"
	"slices"
	"sort"
	"strconv"
	"strings"
)

var idField = Field{Name: "id", Type: "uuid", Required: true}

type recordView struct {
	resource Resource
	visible  map[string]Field
	order    []string
}

func viewOf(r Resource, privileged bool) recordView {
	v := recordView{resource: r, visible: map[string]Field{"id": idField}, order: []string{"id"}}
	for _, f := range r.Fields {
		if f.Private && !privileged {
			continue
		}
		v.visible[f.Name] = f
		v.order = append(v.order, f.Name)
	}
	return v
}
func unknownField(name string) error {
	return invalid(name, "This field is unavailable for this operation.")
}

// Decimal values travel as strings to retain exact financial quantities on clients.
func (v recordView) projection(q url.Values) (string, error) {
	fields := v.order
	if selection, exists := q["fields"]; exists {
		if len(selection) != 1 {
			return "", invalid("fields", "Provide a single comma-separated selection.")
		}
		fields = strings.Split(selection[0], ",")
	}
	cols := make([]string, 0, len(fields))
	used := make(map[string]bool)
	for _, name := range fields {
		f, ok := v.visible[name]
		if !ok || used[name] {
			return "", unknownField(name)
		}
		used[name] = true
		col := quoted(name)
		switch fieldTypes[f.Type].kind {
		case "decimal":
			col += "::text AS " + quoted(name)
		case "bytes":
			col = "replace(encode(" + col + ", 'base64'), chr(10), '') AS " + quoted(name)
		}
		cols = append(cols, col)
	}
	return strings.Join(cols, ", "), nil
}

var operators = map[string]string{"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "search": "@@"}

func sortedKeys[V any](input map[string]V) []string {
	keys := make([]string, 0, len(input))
	for key := range input {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	return keys
}

func intOption(q url.Values, k string, def, min, max int) (int, error) {
	vs, ok := q[k]
	if !ok {
		return def, nil
	}
	if len(vs) != 1 {
		return 0, invalid(k, "Provide one integer value.")
	}
	n, err := strconv.Atoi(vs[0])
	if err != nil || n < min || n > max {
		return 0, invalid(k, fmt.Sprintf("Use an integer from %d to %d.", min, max))
	}
	return n, nil
}

func (v recordView) listSQL(q url.Values, b *bindings) (string, error) {
	filters := make([]string, 0)
	for _, k := range sortedKeys(q) {
		if k == "fields" || k == "sort" || k == "limit" || k == "offset" {
			continue
		}
		bits := strings.Split(k, ".")
		if len(bits) < 2 || len(bits) > 3 || bits[0] != "filter" {
			return "", invalid("query", "Unknown query parameter.")
		}
		f, ok := v.visible[bits[1]]
		if !ok {
			return "", unknownField(bits[1])
		}
		op := "eq"
		if len(bits) == 3 {
			op = bits[2]
		}
		symbol, ok := operators[op]
		if !ok {
			return "", invalid(k, "Unknown filter operator.")
		}
		if op == "search" && fieldTypes[f.Type].kind != "text" {
			return "", invalid(k, "Text search requires a text field.")
		}
		if len(q[k]) == 0 {
			return "", invalid(k, "Provide a filter value.")
		}
		for _, raw := range q[k] {
			if len(filters) >= 64 {
				return "", invalid("filter", "Use up to 64 filter conditions.")
			}
			p, err := b.add(f, raw, true)
			if err != nil {
				return "", err
			}
			if op == "search" {
				filters = append(filters, "to_tsvector('simple', "+quoted(f.Name)+") @@ plainto_tsquery('simple', "+p+")")
			} else {
				filters = append(filters, quoted(f.Name)+" "+symbol+" "+p)
			}
		}
	}
	stmt := ""
	if len(filters) > 0 {
		stmt = " WHERE " + strings.Join(filters, " AND ")
	}
	terms := make([]string, 0)
	used := make(map[string]bool)
	if vs, ok := q["sort"]; ok {
		if len(vs) != 1 {
			return "", invalid("sort", "Provide one sort expression.")
		}
		for _, raw := range strings.Split(vs[0], ",") {
			name := strings.TrimPrefix(raw, "-")
			if _, ok := v.visible[name]; !ok || used[name] {
				return "", unknownField(name)
			}
			used[name] = true
			term := quoted(name)
			if strings.HasPrefix(raw, "-") {
				term += " DESC"
			}
			terms = append(terms, term)
		}
	}
	if !used["id"] {
		terms = append(terms, `"id"`)
	}
	limit, err := intOption(q, "limit", 50, 1, 200)
	if err != nil {
		return "", err
	}
	offset, err := intOption(q, "offset", 0, 0, 2147483647)
	if err != nil {
		return "", err
	}
	return stmt + " ORDER BY " + strings.Join(terms, ", ") + fmt.Sprintf(" LIMIT %d OFFSET %d", limit, offset), nil
}

func (v recordView) writeFields(method string, body map[string]any, b *bindings) (names, params []string, err error) {
	for _, k := range sortedKeys(body) {
		if _, ok := v.visible[k]; !ok || k == "id" {
			return nil, nil, unknownField(k)
		}
	}
	for _, f := range v.resource.Fields {
		if _, ok := v.visible[f.Name]; !ok {
			continue
		}
		input, present := body[f.Name]
		if !present {
			if method == "PATCH" {
				continue
			}
			if f.Required {
				return nil, nil, invalid(f.Name, "A required field is missing.")
			}
			if method == "POST" {
				continue
			}
		}
		p, err := b.add(f, input, false)
		if err != nil {
			return nil, nil, err
		}
		names = append(names, quoted(f.Name))
		params = append(params, p)
	}
	return names, params, nil
}

type scanner interface{ Scan(...any) error }

func readRecord(row scanner) (map[string]any, error) {
	var raw string
	if err := row.Scan(&raw); err != nil {
		return nil, databaseError(err)
	}
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.UseNumber()
	var out map[string]any
	if err := dec.Decode(&out); err != nil {
		return nil, databaseError(err)
	}
	return out, nil
}

func Records(ctx context.Context, tx *sql.Tx, s Spec, resource, id, method string, q url.Values, body map[string]any, privileged bool) (any, error) {
	return records(ctx, tx, s, resource, id, method, q, body, privileged, "", nil)
}

// RecordsForUser only exposes resources explicitly configured for ownership.
func RecordsForUser(ctx context.Context, tx *sql.Tx, s Spec, resource, id, method string, q url.Values, body map[string]any, user string) (any, error) {
	if !uuidPattern.MatchString(user) {
		return nil, &Error{Status: 403, Code: "forbidden", Message: "A project user session is required."}
	}
	return records(ctx, tx, s, resource, id, method, q, body, false, user, nil)
}

func records(ctx context.Context, tx *sql.Tx, s Spec, resource, id, method string, q url.Values, body map[string]any, privileged bool, user string, grant *Grant) (any, error) {
	var selected Resource
	for _, r := range s.Resources {
		if r.Name == resource {
			selected = r
			break
		}
	}
	if selected.Name == "" {
		return nil, missing()
	}
	v := viewOf(selected, privileged)
	if grant != nil {
		order := []string{"id"}
		for _, name := range v.order {
			if name == "id" {
				continue
			}
			if !slices.Contains(grant.Fields, name) {
				delete(v.visible, name)
			} else {
				order = append(order, name)
			}
		}
		v.order = order
		for k := range grant.Match {
			if _, attempt := body[k]; attempt {
				return nil, unknownField(k)
			}
		}
	}
	if user != "" && selected.OwnerField == "" {
		return nil, missing()
	}
	if user != "" {
		if _, provided := body[selected.OwnerField]; provided {
			return nil, unknownField(selected.OwnerField)
		}
	}
	projection, err := v.projection(q)
	if err != nil {
		return nil, err
	}
	var b bindings
	target := table(resource)
	ownerWhere := ""
	if user != "" && method != "POST" {
		p, _ := b.add(idField, user, false)
		ownerWhere = quoted(selected.OwnerField) + " = " + p
	}
	if grant != nil && method != "POST" {
		var conditions []string
		for _, f := range selected.Fields {
			if val, ok := grant.Match[f.Name]; ok {
				p, e := b.add(f, val, false)
				if e != nil {
					return nil, e
				}
				conditions = append(conditions, quoted(f.Name)+" = "+p)
			}
		}
		ownerWhere = strings.Join(conditions, " AND ")
	}
	if method == "GET" && id == "" {
		tail, err := v.listSQL(q, &b)
		if err != nil {
			return nil, err
		}
		if ownerWhere != "" {
			if strings.HasPrefix(tail, " WHERE ") {
				tail = " WHERE " + ownerWhere + " AND " + strings.TrimPrefix(tail, " WHERE ")
			} else {
				tail = " WHERE " + ownerWhere + tail
			}
		}
		stmt := "SELECT row_to_json(r)::text FROM (SELECT " + projection + " FROM " + target + tail + ") AS r"
		rows, err := tx.QueryContext(ctx, stmt, b.args...)
		if err != nil {
			return nil, databaseError(err)
		}
		defer rows.Close()
		out := make([]map[string]any, 0)
		for rows.Next() {
			item, err := readRecord(rows)
			if err != nil {
				return nil, err
			}
			out = append(out, item)
		}
		if err := rows.Err(); err != nil {
			return nil, databaseError(err)
		}
		return out, nil
	}
	for key := range q {
		if key != "fields" {
			return nil, invalid("query", "Only field selection is available on this operation.")
		}
	}
	if id != "" && !uuidPattern.MatchString(id) {
		return nil, invalid("id", "A UUID is required.")
	}
	stmt := ""
	ownerSuffix := ""
	if ownerWhere != "" {
		ownerSuffix = " AND " + ownerWhere
	}
	if user != "" {
		// The owner is set by this function; ordinary validation must ignore this
		// server-managed field even when a schema marks it required and public.
		delete(v.visible, selected.OwnerField)
		if method == "POST" || method == "PATCH" || method == "PUT" {
			if err := checkOwnedReferences(ctx, tx, s, v, body, user); err != nil {
				return nil, err
			}
		}
	}
	switch method {
	case "GET":
		p, _ := b.add(idField, id, true)
		stmt = "SELECT row_to_json(r)::text FROM (SELECT " + projection + " FROM " + target + " WHERE id = " + p + ownerSuffix + ") AS r"
	case "POST":
		if id != "" {
			return nil, invalid("id", "Create a record on the collection endpoint.")
		}
		if grant != nil {
			for k := range grant.Match {
				delete(v.visible, k)
			}
		}
		names, params, err := v.writeFields(method, body, &b)
		if grant != nil && err == nil {
			for _, f := range selected.Fields {
				if val, ok := grant.Match[f.Name]; ok {
					bound, e := b.add(f, val, false)
					if e != nil {
						return nil, e
					}
					names = append(names, quoted(f.Name))
					params = append(params, bound)
				}
			}
		}
		if err != nil {
			return nil, err
		}
		newUUID, err := newID()
		if err != nil {
			return nil, &Error{Status: 500, Code: "id_generation_failed", Message: "Could not create a record identifier."}
		}
		p, _ := b.add(idField, newUUID, false)
		if user != "" {
			ownerParam, _ := b.add(idField, user, false)
			names = append(names, quoted(selected.OwnerField))
			params = append(params, ownerParam)
		}
		names = append(names, "id")
		params = append(params, p)
		stmt = "WITH changed AS (INSERT INTO " + target + " (" + strings.Join(names, ", ") + ") VALUES (" + strings.Join(params, ", ") + ") RETURNING " + projection + ") SELECT row_to_json(r)::text FROM changed AS r"
	case "PUT", "PATCH":
		if id == "" {
			return nil, invalid("id", "Updating a record requires its identifier.")
		}
		names, params, err := v.writeFields(method, body, &b)
		if err != nil {
			return nil, err
		}
		if len(names) == 0 {
			return nil, invalid("record", "Supply at least one field to update.")
		}
		assignments := make([]string, len(names))
		for i := range names {
			assignments[i] = names[i] + " = " + params[i]
		}
		p, _ := b.add(idField, id, true)
		stmt = "WITH changed AS (UPDATE " + target + " SET " + strings.Join(assignments, ", ") + " WHERE id = " + p + ownerSuffix + " RETURNING " + projection + ") SELECT row_to_json(r)::text FROM changed AS r"
	case "DELETE":
		if id == "" {
			return nil, invalid("id", "Deleting a record requires its identifier.")
		}
		p, _ := b.add(idField, id, true)
		stmt = "WITH changed AS (DELETE FROM " + target + " WHERE id = " + p + ownerSuffix + " RETURNING id) SELECT row_to_json(r)::text FROM changed AS r"
	default:
		return nil, &Error{Status: 405, Code: "method_not_allowed", Message: "This record operation is unsupported."}
	}
	return readRecord(tx.QueryRowContext(ctx, stmt, b.args...))
}
