package server

import (
	"database/sql"
	"errors"
	"net/http"

	"nexuscore/internal/store"
)

func (a *API) fenceContinuity(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	if r.URL.RawQuery != "" || r.URL.ForceQuery {
		return nil, invalid
	}
	edge, err := a.DB.ReadFenceContinuity(r.Context(), r.PathValue("id"))
	if errors.Is(err, sql.ErrNoRows) {
		return nil, fail(404, "fence_continuity_not_found", "No committed signed transition identifies the current active fence.")
	}
	return edge, err
}

func fenceContinuityContract() obj {
	generation := obj{"type": "integer", "minimum": 1, "format": "int64"}
	version := obj{"type": "integer", "minimum": 1}
	digest := obj{"type": "string", "pattern": "^[0-9a-f]{64}$"}
	fenceID := obj{"type": "string", "pattern": "^[0-9a-f]{32}$"}
	fields := obj{"project_id": obj{"type": "string", "pattern": "^[0-9a-f]{24}$"},
		"generation": generation, "fence_id": fenceID, "definition_version": version, "definition_digest": digest,
		"previous_generation": generation, "previous_fence_id": fenceID, "previous_definition_version": version,
		"previous_definition_digest": digest, "release_sha256": digest}
	response := obj{"type": "object", "additionalProperties": false, "properties": fields,
		"required": []string{"project_id", "generation", "fence_id", "definition_version", "definition_digest", "previous_generation", "previous_fence_id", "previous_definition_version", "previous_definition_digest", "release_sha256"}}
	read := contract("get_write_fence_continuity", response, nil)
	read["description"] = "Read the committed signed transition from the immediately preceding held acquisition to the current active project acquisition. Requires a project editor key."
	read["responses"].(obj)["404"] = obj{"description": "fence_continuity_not_found when the active acquisition has no committed signed transition."}
	return obj{"get": read}
}
