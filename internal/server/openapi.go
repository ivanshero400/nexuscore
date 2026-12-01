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
func releaseReceiptContract() obj {
	digest := obj{"type": "string", "minLength": 64, "maxLength": 64, "pattern": "^[0-9a-f]{64}$",
		"description": "The signed envelope's sha256 property: the SHA-256 of the exact decoded manifest bytes."}
	output := obj{"type": "object", "required": []string{"sha256", "version"}, "additionalProperties": false,
		"properties": obj{"sha256": digest, "version": obj{"type": "integer", "minimum": 0,
			"description": "Version recorded atomically with the release, including its original version after later deployments."}}}
	read := contract("get_release_receipt", output, nil)
	read["description"] = "Read historical commit status using this project's editor or deploy credential. This operation only reads the receipt. Current signer trust and a new envelope are validated separately on deployment."
	read["parameters"] = []obj{{"name": "sha256", "in": "path", "required": true, "schema": digest}}
	responses := read["responses"].(obj)
	receiptError := func(code, description string) obj {
		detail := obj{"type": "object", "required": []string{"code", "message"},
			"properties": obj{"code": obj{"type": "string", "const": code}, "message": obj{"type": "string"}}}
		return obj{"description": description, "content": content(obj{"type": "object",
			"required": []string{"error"}, "properties": obj{"error": detail}})}
	}
	responses["400"] = receiptError("invalid_receipt_digest", "Supply exactly 64 lowercase hexadecimal characters from the envelope's sha256 field.")
	responses["404"] = receiptError("release_receipt_not_found", "No receipt for this digest was committed in this project at the instant of the read. An outstanding deployment can still commit.")
	return obj{"get": read}
}

func accountRoleContract(policies engine.Policies) obj {
	role := obj{"type": "string", "description": "Alias of a named policy in the installed definition."}
	if len(policies) > 0 {
		names := make([]string, 0, len(policies))
		for name := range policies {
			names = append(names, name)
		}
		sort.Strings(names)
		role["enum"] = names
	}
	userID := obj{"type": "string", "format": "uuid"}
	output := obj{"type": "object", "required": []string{"user_id", "role"}, "additionalProperties": false,
		"properties": obj{"user_id": userID, "role": obj{"type": []string{"string", "null"}}}}
	input := obj{"type": "object", "required": []string{"role"}, "additionalProperties": false, "properties": obj{"role": role}}
	readOutput := obj{"type": "object", "required": []string{"user_id", "role"}, "additionalProperties": false,
		"properties": obj{"user_id": userID, "role": obj{"type": []string{"string", "null"}},
			"pending_restore_role": obj{"type": "string", "description": "Historical assignment awaiting a decision by the editor. Confers no data access."}}}
	set := contract("assign_account_role", output, input)
	set["description"] = "Assign one named policy to a verified account in an assigned_role project. Requires the project editor."
	return obj{
		"parameters": []obj{{"in": "path", "name": "user", "required": true, "schema": userID}},
		"get":        contract("get_account_role", readOutput, nil), "put": set,
		"delete": contract("revoke_account_role", output, nil),
	}
}

func roleReviewsContract() obj {
	uuid := obj{"type": "string", "format": "uuid"}
	item := obj{"type": "object", "required": []string{"user_id", "role"}, "additionalProperties": false,
		"properties": obj{"user_id": uuid, "role": obj{"type": "string", "description": "Historical policy alias in the recovered snapshot."}}}
	page := obj{"type": "object", "required": []string{"items", "next_cursor"}, "additionalProperties": false,
		"properties": obj{"items": obj{"type": "array", "items": item},
			"next_cursor": obj{"type": []string{"string", "null"}, "format": "uuid"}}}
	read := contract("list_role_reviews", page, nil)
	read["description"] = "List historical assignments awaiting review by this project's editor. Compare each entry with current authority before assigning or dismissing it."
	read["parameters"] = []obj{
		{"in": "query", "name": "limit", "schema": obj{"type": "integer", "minimum": 1, "maximum": 100, "default": 25}},
		{"in": "query", "name": "after", "description": "Exclusive account UUID cursor from the previous page.", "schema": uuid},
	}
	return obj{"get": read}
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
func batchContract(role string) obj {
	methods := []string{"GET"}
	if role != "reader" {
		methods = append(methods, "POST", "PATCH", "DELETE")
	}
	item := obj{"type": "object", "additionalProperties": false,
		"required": []string{"method", "resource"}, "properties": obj{
			"method":   obj{"type": "string", "enum": methods},
			"resource": obj{"type": "string", "description": "Name from the installed project schema."},
			"id":       obj{"type": "string", "format": "uuid", "description": "Required for PATCH and DELETE. Omit on POST."},
			"query":    obj{"type": "object", "additionalProperties": obj{"type": "array", "items": obj{"type": "string"}}},
			"body":     obj{"type": "object", "description": "Fields accepted by the resource's record route."},
		}}
	input := obj{"type": "object", "additionalProperties": false, "required": []string{"operations"},
		"properties": obj{"operations": obj{"type": "array", "minItems": 1, "maxItems": 50, "items": item}}}
	entry := contract("batch_records", obj{"type": "array", "items": obj{}}, input)
	entry["description"] = "Execute ordered record operations in one PostgreSQL transaction. A failure rolls back every mutation. Result entries correspond to operations in request order."
	if role != "reader" {
		entry["parameters"] = []obj{{"name": "Idempotency-Key", "in": "header", "required": false,
			"schema":      obj{"type": "string", "pattern": "^[!-~]{1,128}$"},
			"description": "Persist the result of a batch containing a mutation. Retry the original operations with the same credential and key. Read-only batches return current data."}}
		responses := entry["responses"].(obj)
		responses["409"] = obj{"description": "A key already bound to another request or definition version returns idempotency_conflict. Database constraints and active write fences may also return conflicts. Inspect error.code."}
		responses["413"] = obj{"description": "When the keyed batch result exceeds 8 MiB, batch_receipt_too_large rolls back the batch. Reduce the returned fields or the number of operations."}
	}
	return obj{"post": entry}
}

func catalogSnapshotContract(resource string) obj {
	props := obj{
		"format":             obj{"const": "nexuscore.catalog-scope.v1"},
		"project_id":         obj{"type": "string", "pattern": "^[a-f0-9]{24}$"},
		"resource":           obj{"const": resource},
		"definition_version": obj{"type": "integer", "minimum": 1},
		"definition_digest":  obj{"type": "string", "pattern": "^[a-f0-9]{64}$"},
		"fields":             obj{"type": "array", "items": obj{"type": "string"}, "uniqueItems": true},
		"rows":               obj{"type": "array", "maxItems": 2000, "items": obj{"$ref": "#/components/schemas/" + resource}},
	}
	generation := obj{"type": "integer", "format": "int64", "minimum": 1}
	fenceID := obj{"type": "string", "pattern": "^[0-9a-f]{32}$"}
	props["write_fence"] = obj{"type": "object", "additionalProperties": false,
		"required": []string{"generation", "fence_id"}, "properties": obj{"generation": generation, "fence_id": fenceID}}
	operation := contract("snapshot_catalog_"+resource, obj{"type": "object", "additionalProperties": false,
		"properties": props, "required": []string{"format", "project_id", "resource", "definition_version", "definition_digest", "fields", "rows"}}, nil)
	operation["description"] = "Capture the authorized fields and rows of one frozen resource in a consistent read. Above 2,000 rows or 8 MiB the entire snapshot is refused."
	operation["parameters"] = []obj{
		{"name": "fence_generation", "in": "query", "schema": generation, "description": "Supply together with fence_id for a snapshot under an active write fence."},
		{"name": "fence_id", "in": "query", "schema": fenceID, "description": "Capture only if this activation matches inside the scoped read transaction."},
	}
	return obj{"get": operation}
}

func addRecordContracts(paths, models obj, s state, role, user string) error {
	v, err := visible(s, role, "", user)
	if err != nil {
		return err
	}
	owners := make(map[string]string, len(s.Spec.Resources))
	for _, source := range s.Spec.Resources {
		owners[source.Name] = source.OwnerField
	}
	kind, alias, _ := strings.Cut(role, ":")
	for _, res := range v.Spec.Resources {
		methods := []string{"GET", "POST", "PATCH", "DELETE"}
		managed := map[string]bool{}
		if (role == "user" || kind == "session") && owners[res.Name] != "" {
			managed[owners[res.Name]] = true
		}
		switch kind {
		case "deploy":
			continue
		case "reader":
			methods = []string{"GET"}
		case "role", "session":
			g := s.Spec.Policies[alias][res.Name]
			methods = g.Methods
			for k := range g.Match {
				managed[k] = true
			}
		}
		recordPaths(paths, models, res, methods, managed)
		if s.Mode == "production" && (kind == "role" || kind == "session") && slices.Contains(methods, "GET") {
			paths["/catalog/"+res.Name+"/snapshot"] = catalogSnapshotContract(res.Name)
		}
	}
	return nil
}

func (a *API) openapi(r *http.Request, c store.Credential) (any, error) {
	return a.transaction(r, false, func(tx *sql.Tx, s state) (any, error) {
		role, err := effectiveSessionRole(r.Context(), tx, s, c)
		if err != nil {
			return nil, err
		}
		paths, models := obj{}, obj{}
		if role == "reader" || role == "writer" || role == "editor" {
			paths["/batch"] = batchContract(role)
		}
		if role == "editor" || role == "deploy" {
			paths["/releases/{sha256}"] = releaseReceiptContract()
		}
		if role == "editor" {
			paths["/users/{user}/role"] = accountRoleContract(s.Spec.Policies)
			paths["/role-reviews"] = roleReviewsContract()
			paths["/write-fence"] = writeFenceContract()
			paths["/write-fence/continuity"] = fenceContinuityContract()
		}
		if !strings.HasPrefix(role, "function:") && !strings.HasPrefix(role, "operation:") {
			if err := addRecordContracts(paths, models, s, role, c.ID); err != nil {
				return nil, err
			}
		}
		for name, w := range s.Spec.Workflows {
			if role != "editor" && role != "operation:"+name {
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
			if role != "editor" && role != "function:"+name {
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
