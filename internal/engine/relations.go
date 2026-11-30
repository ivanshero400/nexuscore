package engine

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/url"
	"slices"
	"strings"
)

type QueryFilter struct {
	Field string          `json:"field"`
	Op    string          `json:"op"`
	Value json.RawMessage `json:"value"`
}
type QueryRelation struct {
	Via    string        `json:"via"`
	Fields []string      `json:"fields"`
	Where  []QueryFilter `json:"where,omitempty"`
}
type Query struct {
	Resource string          `json:"resource"`
	Fields   []string        `json:"fields"`
	Where    []QueryFilter   `json:"where,omitempty"`
	Include  []QueryRelation `json:"include,omitempty"`
	Limit    int             `json:"limit,omitempty"`
	Cursor   string          `json:"cursor,omitempty"`
}
type QueryItem struct {
	Data    json.RawMessage            `json:"data"`
	Related map[string]json.RawMessage `json:"related,omitempty"`
}
type QueryPage struct {
	Items []QueryItem `json:"items"`
	Next  string      `json:"next_cursor,omitempty"`
}

func queryAccess(r Resource, policies Policies, role, user string, b *bindings) (recordView, []string, error) {
	v := viewOf(r, role == "editor")
	var predicates []string
	switch {
	case role == "editor" || role == "reader" || role == "writer":
	case role == "user":
		if r.OwnerField == "" || !uuidPattern.MatchString(user) {
			return v, nil, queryDenied()
		}
		p, err := b.add(idField, user, false)
		if err != nil {
			return v, nil, err
		}
		predicates = append(predicates, quoted(r.OwnerField)+" = "+p)
	case strings.HasPrefix(role, "role:"):
		grant, ok := policies[strings.TrimPrefix(role, "role:")][r.Name]
		if !ok || !slices.Contains(grant.Methods, "GET") {
			return v, nil, queryDenied()
		}
		for name := range v.visible {
			if name != "id" && !slices.Contains(grant.Fields, name) {
				delete(v.visible, name)
			}
		}
		for _, field := range r.Fields {
			if val, ok := grant.Match[field.Name]; ok {
				p, err := b.add(field, val, false)
				if err != nil {
					return v, nil, err
				}
				predicates = append(predicates, quoted(field.Name)+" = "+p)
			}
		}
	default:
		return v, nil, queryDenied()
	}
	return v, predicates, nil
}
func queryDenied() *Error {
	return &Error{Status: 403, Code: "forbidden", Message: "This credential cannot read the requested resource or relationship."}
}

func queryProjection(v recordView, fields []string) (string, error) {
	if len(fields) == 0 || len(fields) > 32 {
		return "", invalid("fields", "Select between one and 32 readable fields.")
	}
	for _, name := range fields {
		if _, ok := v.visible[name]; !ok {
			return "", unknownField(name)
		}
	}
	return v.projection(url.Values{"fields": {strings.Join(fields, ",")}})
}

func queryPredicates(v recordView, filters []QueryFilter, b *bindings) ([]string, error) {
	if len(filters) > 16 {
		return nil, invalid("where", "Supply up to 16 filters per resource.")
	}
	var conditions []string
	for _, f := range filters {
		field, ok := v.visible[f.Field]
		if !ok {
			return nil, unknownField(f.Field)
		}
		op := f.Op
		if op == "" {
			op = "eq"
		}
		symbol, ok := operators[op]
		if !ok || len(f.Value) == 0 || len(f.Value) > 8192 {
			return nil, invalid("where", "Check the filter operator and typed value.")
		}
		d := json.NewDecoder(strings.NewReader(string(f.Value)))
		d.UseNumber()
		var val any
		if err := d.Decode(&val); err != nil {
			return nil, invalid("where", "Invalid filter value.")
		}
		name := quoted(f.Field)
		if val == nil {
			switch op {
			case "eq":
				conditions = append(conditions, name+" IS NULL")
			case "ne":
				conditions = append(conditions, name+" IS NOT NULL")
			default:
				return nil, invalid("where", "Null accepts eq or ne.")
			}
			continue
		}
		p, err := b.add(field, val, false)
		if err != nil {
			return nil, err
		}
		if op == "search" {
			if fieldTypes[field.Type].kind != "text" {
				return nil, invalid("where", "Search requires a text field.")
			}
			conditions = append(conditions, "to_tsvector('simple',"+name+") @@ plainto_tsquery('simple',"+p+")")
		} else {
			conditions = append(conditions, name+" "+symbol+" "+p)
		}
	}
	return conditions, nil
}

// RelatedPage projects base rows and their declared outgoing references in one
// SQL statement. Predicates and field grants are applied independently at each
// resource. Internal cursor anchors are returned separately to the server.
func RelatedPage(ctx context.Context, tx *sql.Tx, spec Spec, policies Policies, role, user string, q Query, after string) (QueryPage, string, error) {
	page := QueryPage{Items: []QueryItem{}}
	if q.Limit < 1 || q.Limit > 100 || len(q.Include) > 3 {
		return page, "", invalid("query", "Use a limit of 1–100 and up to three references.")
	}
	resources := resourceIndex(spec)
	base, ok := resources[q.Resource]
	if !ok {
		return page, "", missing()
	}
	var b bindings
	v, predicates, err := queryAccess(base, policies, role, user, &b)
	if err != nil {
		return page, "", err
	}
	fields, err := queryProjection(v, q.Fields)
	if err != nil {
		return page, "", err
	}
	filters, err := queryPredicates(v, q.Where, &b)
	if err != nil {
		return page, "", err
	}
	predicates = append(predicates, filters...)
	if after != "" {
		p, err := b.add(idField, after, false)
		if err != nil {
			return page, "", err
		}
		predicates = append(predicates, "base.id > "+p)
	}
	selects := []string{"base.id::text", "(SELECT row_to_json(p.*) FROM (SELECT " + fields + ") p)"}
	seen := map[string]bool{}
	for _, rel := range q.Include {
		ref, ok := v.visible[rel.Via]
		if !ok || ref.References == "" || seen[rel.Via] {
			return page, "", invalid("include", "Choose distinct readable foreign-key fields.")
		}
		seen[rel.Via] = true
		child, ok := resources[ref.References]
		if !ok {
			return page, "", invalid("include", "Relationship unavailable.")
		}
		cv, conditions, err := queryAccess(child, policies, role, user, &b)
		if err != nil {
			return page, "", err
		}
		cols, err := queryProjection(cv, rel.Fields)
		if err != nil {
			return page, "", err
		}
		cf, err := queryPredicates(cv, rel.Where, &b)
		if err != nil {
			return page, "", err
		}
		conditions = append(conditions, cf...)
		conditions = append(conditions, "child.id = base."+quoted(ref.Name))
		selects = append(selects, "(SELECT row_to_json(c.*) FROM (SELECT "+cols+" FROM "+table(child.Name)+" AS child WHERE "+strings.Join(conditions, " AND ")+") c)")
	}
	stmt := "SELECT " + strings.Join(selects, ",") + " FROM " + table(base.Name) + " AS base"
	if len(predicates) > 0 {
		stmt += " WHERE " + strings.Join(predicates, " AND ")
	}
	stmt += fmt.Sprintf(" ORDER BY base.id LIMIT %d", q.Limit+1)
	rows, err := tx.QueryContext(ctx, stmt, b.args...)
	if err != nil {
		return page, "", databaseError(err)
	}
	defer rows.Close()
	var last string
	size := 0
	for rows.Next() {
		if len(page.Items) == q.Limit {
			return page, last, nil
		}
		var item QueryItem
		var raw []byte
		childData := make([][]byte, len(q.Include))
		dest := []any{&last, &raw}
		for i := range childData {
			dest = append(dest, &childData[i])
		}
		if err = rows.Scan(dest...); err != nil {
			return page, "", databaseError(err)
		}
		item.Data = raw
		size += len(raw)
		if len(q.Include) > 0 {
			item.Related = make(map[string]json.RawMessage, len(q.Include))
		}
		for i, rel := range q.Include {
			item.Related[rel.Via] = childData[i]
			size += len(childData[i])
		}
		if size > 8<<20 {
			return page, "", &Error{Status: 413, Code: "query_page_too_large", Message: "Select fewer fields or reduce the page limit."}
		}
		page.Items = append(page.Items, item)
	}
	if err = rows.Err(); err != nil {
		return page, "", databaseError(err)
	}
	return page, "", nil
}
