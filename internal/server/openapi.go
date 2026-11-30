package server

import (
	"database/sql"
	"net/http"
	"slices"
	"sort"
	"strconv"
	"strings"

	"nexuscore/internal/engine"
	"nexuscore/internal/store"
)

type obj = map[string]any

func property(f engine.Field) obj {
	model := obj{"type": "string"}
	switch f.Type {
	case "int", "integer", "bigint":
		model = obj{"type": "integer", "format": "int64"}
	case "number", "float":
		model = obj{"type": "number"}
	case "boolean", "bool":
		model = obj{"type": "boolean"}
	case "decimal", "numeric":
		model["description"] = "Exact decimal string"
	case "uuid", "date":
		model["format"] = f.Type
	case "timestamp", "datetime":
		model["format"] = "date-time"
	case "bytes", "binary":
		model["contentEncoding"] = "base64"
	case "json", "jsonb":
		return obj{}
	}
	return model
}
func content(schema any) obj { return obj{"application/json": obj{"schema": schema}} }

func rateLimitResponse() obj {
	detail := obj{"type": "object", "required": []string{"code", "message"}, "properties": obj{
		"code":    obj{"type": "string", "examples": []string{"rate_limited"}},
		"message": obj{"type": "string"},
	}}
	return obj{
		"description": "Request limit reached. A project or client IP request budget returns error.code rate_limited and a Retry-After delay. Operations may also enforce their own limits.",
		"headers": obj{"Retry-After": obj{
			"description": "Seconds to wait before retrying a request rejected by a request budget.",
			"schema":      obj{"type": "integer", "minimum": 1},
		}},
		"content": content(obj{"type": "object", "required": []string{"error"}, "properties": obj{"error": detail}}),
	}
}

func contract(action string, output any, input any) obj {
	entry := obj{"operationId": action, "responses": obj{
		"200":     obj{"description": "Success", "content": content(output)},
		"429":     obj{"$ref": "#/components/responses/TooManyRequests"},
		"default": obj{"description": "Structured error with error.code and error.message"},
	}}
	if input != nil {
		entry["requestBody"] = obj{"required": true, "content": content(input)}
	}
	return entry
}
func recordPaths(paths, models obj, res engine.Resource, methods []string, managed map[string]bool) {
	props, writeProps := obj{}, obj{}
	required := []string{}
	for _, f := range res.Fields {
		p := property(f)
		if f.Required {
			props[f.Name] = p
		} else {
			props[f.Name] = obj{"anyOf": []obj{p, {"type": "null"}}}
		}
		if !managed[f.Name] {
			writeProps[f.Name] = props[f.Name]
			if f.Required {
				required = append(required, f.Name)
			}
		}
	}
	models[res.Name+"Input"] = obj{"type": "object", "properties": writeProps, "additionalProperties": false, "required": required}
	props["id"] = obj{"type": "string", "format": "uuid"}
	models[res.Name] = obj{"type": "object", "properties": props}
	ref := obj{"$ref": "#/components/schemas/" + res.Name}
	collection, item := obj{}, obj{}
	if slices.Contains(methods, "GET") {
		get := contract("list_"+res.Name, obj{"type": "array", "items": ref}, nil)
		get["parameters"] = []obj{
			{"name": "fields", "in": "query", "schema": obj{"type": "string"}}, {"name": "limit", "in": "query", "schema": obj{"type": "integer", "minimum": 1, "maximum": 200}},
			{"name": "offset", "in": "query", "schema": obj{"type": "integer", "minimum": 0}}, {"name": "sort", "in": "query", "schema": obj{"type": "string"}}}
		collection["get"] = get
		item["get"] = contract("get_"+res.Name, ref, nil)
	}
	if slices.Contains(methods, "POST") {
		collection["post"] = contract("create_"+res.Name, ref, obj{"$ref": "#/components/schemas/" + res.Name + "Input"})
	}
	if slices.Contains(methods, "PATCH") {
		item["patch"] = contract("update_"+res.Name, ref, obj{"type": "object", "properties": writeProps, "additionalProperties": false})
	}
	if slices.Contains(methods, "DELETE") {
		item["delete"] = contract("delete_"+res.Name, obj{"type": "object"}, nil)
	}
	path := "/data/" + res.Name
	if len(collection) > 0 {
		paths[path] = collection
	}
	if len(item) > 0 {
		item["parameters"] = []obj{{"name": "id", "in": "path", "required": true, "schema": obj{"type": "string", "format": "uuid"}}}
		paths[path+"/{id}"] = item
	}
}
func (a *API) openapi(r *http.Request, c store.Credential) (any, error) {
	return a.transaction(r, false, func(_ *sql.Tx, s state) (any, error) {
		paths, models := obj{}, obj{}
		if !strings.HasPrefix(c.Role, "function:") && !strings.HasPrefix(c.Role, "operation:") {
			v, e := visible(s, c.Role, "")
			if e != nil {
				return nil, e
			}
			for _, res := range v.Spec.Resources {
				methods := []string{"GET", "POST", "PATCH", "DELETE"}
				managed := map[string]bool{}
				switch {
				case c.Role == "deploy":
					continue
				case c.Role == "reader":
					methods = []string{"GET"}
				case c.Role == "user":
					for _, source := range s.Spec.Resources {
						if source.Name == res.Name {
							managed[source.OwnerField] = true
							break
						}
					}
				case strings.HasPrefix(c.Role, "role:"):
					g := s.Spec.Policies[strings.TrimPrefix(c.Role, "role:")][res.Name]
					methods = g.Methods
					for k := range g.Match {
						managed[k] = true
					}
				}
				recordPaths(paths, models, res, methods, managed)
			}
		}
		for name, w := range s.Spec.Workflows {
			if c.Role != "editor" && c.Role != "operation:"+name {
				continue
			}
			props := obj{}
			required := []string{}
			for k, t := range w.Inputs {
				props[k] = property(engine.Field{Type: t})
				required = append(required, k)
			}
			sort.Strings(required)
			paths["/operations/"+name] = obj{"post": contract("run_operation_"+name, obj{"type": "object"}, obj{"type": "object", "properties": props, "required": required, "additionalProperties": false})}
		}
		for name, fn := range s.Spec.Functions {
			if c.Role != "editor" && c.Role != "function:"+name {
				continue
			}
			integerString := obj{"type": "string", "pattern": "^[+-]?[0-9]+$", "description": "Signed 64-bit decimal integer"}
			input := obj{"type": "object", "additionalProperties": false, "required": []string{"args"}, "properties": obj{"args": obj{"type": "array", "minItems": fn.Arity, "maxItems": fn.Arity, "items": integerString}}}
			output := obj{"type": "object", "required": []string{"result"}, "properties": obj{"result": integerString}}
			operation := contract("run_function_"+name, output, input)
			success := operation["responses"].(obj)["200"].(obj)
			success["headers"] = obj{definitionVersionHeader: obj{
				"description": "Project definition version selected for this invocation.",
				"required":    true,
				"schema":      obj{"type": "integer", "minimum": 0},
			}}
			paths["/functions/"+name] = obj{"post": operation}
		}
		return obj{"openapi": "3.1.0", "info": obj{"title": "NexusCore project API", "version": strconv.Itoa(s.Version)}, "servers": []obj{{"url": "/v1/projects/" + r.PathValue("id")}}, "paths": paths, "security": []obj{{"bearer": []string{}}}, "components": obj{"schemas": models, "responses": obj{"TooManyRequests": rateLimitResponse()}, "securitySchemes": obj{"bearer": obj{"type": "http", "scheme": "bearer"}}}}, nil
	})
}
