package server

import (
	"database/sql"
	"net/http"
	"nexuscore/internal/engine"
	"nexuscore/internal/store"
	"slices"
	"strings"
)

type obj = map[string]any

func property(f engine.Field) obj {
	t := obj{"type": "string"}
	switch f.Type {
	case "int", "integer", "bigint":
		t = obj{"type": "integer", "format": "int64"}
	case "float", "number":
		t = obj{"type": "number"}
	case "boolean", "bool":
		t = obj{"type": "boolean"}
	case "decimal", "numeric":
		t = obj{"type": "string", "description": "Exact decimal string"}
	case "timestamp", "datetime":
		t["format"] = "date-time"
	case "uuid", "date":
		t["format"] = f.Type
	case "bytes", "binary":
		t["contentEncoding"] = "base64"
	case "json", "jsonb":
		t = obj{}
	}
	return t
}
func (a *API) openapi(r *http.Request, c store.Credential) (any, error) {
	return a.transaction(r, false, func(t *sql.Tx, s state) (any, error) {
		v, e := visible(s, c.Role, "")
		if e != nil {
			return nil, e
		}
		paths, models := obj{}, obj{}
		for _, res := range v.Spec.Resources {
			props := obj{}
			required := []string{}
			for _, f := range res.Fields {
				props[f.Name] = property(f)
				if f.Required {
					required = append(required, f.Name)
				}
			}
			models[res.Name+"Input"] = obj{"type": "object", "additionalProperties": false, "properties": props, "required": required}
			output := obj{"id": obj{"type": "string", "format": "uuid"}}
			for k, v := range props {
				output[k] = v
			}
			models[res.Name] = obj{"type": "object", "properties": output}
			path := "/data/" + res.Name
			ref := obj{"$ref": "#/components/schemas/" + res.Name}
			content := func(schema any) obj { return obj{"application/json": obj{"schema": schema}} }
			operation := func(schema any) obj {
				return obj{"responses": obj{"200": obj{"description": "Success", "content": content(schema)}, "default": obj{"description": "Structured error with error.code and error.message"}}}
			}
			list := obj{"get": operation(obj{"type": "array", "items": ref})}
			item := obj{"parameters": []obj{{"name": "id", "in": "path", "required": true, "schema": obj{"type": "string", "format": "uuid"}}}, "get": operation(ref)}
			exposeWrites := c.Role == "writer" || c.Role == "editor" || c.Role == "user" || strings.HasPrefix(c.Role, "role:")
			if exposeWrites {
				post := operation(ref)
				post["requestBody"] = obj{"required": true, "content": content(obj{"$ref": "#/components/schemas/" + res.Name + "Input"})}
				list["post"] = post
				patch := operation(ref)
				patch["requestBody"] = obj{"required": true, "content": content(obj{"type": "object", "properties": props, "additionalProperties": false})}
				item["patch"] = patch
				item["delete"] = operation(obj{"type": "object"})
			}
			if alias, ok := strings.CutPrefix(c.Role, "role:"); ok {
				g := s.Spec.Policies[alias][res.Name]
				for _, m := range []string{"GET", "POST", "PATCH", "DELETE"} {
					if !slices.Contains(g.Methods, m) {
						delete(list, strings.ToLower(m))
						delete(item, strings.ToLower(m))
					}
				}
			}
			paths[path] = list
			paths[path+"/{id}"] = item
		}
		return obj{"openapi": "3.1.0", "info": obj{"title": "NexusCore project API", "version": "1"}, "servers": []obj{{"url": "/v1/projects/" + r.PathValue("id")}}, "paths": paths, "security": []obj{{"bearer": []string{}}}, "components": obj{"schemas": models, "securitySchemes": obj{"bearer": obj{"type": "http", "scheme": "bearer"}}}}, nil
	})
}
