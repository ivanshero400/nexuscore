package server

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"net/http"
	"strings"

	"nexuscore/internal/release"
	"nexuscore/internal/store"
)

type writeFenceRequest struct {
	ExpectedGeneration int64  `json:"expected_generation"`
	Active             bool   `json:"active"`
	DefinitionVersion  int    `json:"definition_version"`
	DefinitionDigest   string `json:"definition_digest"`
	FenceID            string `json:"fence_id"`
}

func (p *writeFenceRequest) UnmarshalJSON(raw []byte) error {
	type fields writeFenceRequest
	if err := json.Unmarshal(raw, (*fields)(p)); err != nil {
		return invalid
	}
	keys := []string{"expected_generation", "active", "definition_version", "definition_digest"}
	if !p.Active {
		keys = append(keys, "fence_id")
		if len(p.FenceID) != 32 || strings.Trim(p.FenceID, "0123456789abcdef") != "" {
			return invalid
		}
	}
	if err := release.ValidateObjectFields(raw, keys...); err != nil {
		return invalid
	}
	if p.ExpectedGeneration < 0 || p.DefinitionVersion < 1 || len(p.DefinitionDigest) != 2*sha256.Size || strings.Trim(p.DefinitionDigest, "0123456789abcdef") != "" {
		return invalid
	}
	return nil
}

func (a *API) writeFence(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	if r.URL.RawQuery != "" || r.URL.ForceQuery {
		return nil, invalid
	}
	ctx, id := r.Context(), r.PathValue("id")
	if r.Method == http.MethodGet || r.Method == http.MethodHead {
		return a.DB.ReadWriteFence(ctx, id)
	}
	var p writeFenceRequest
	if err := strict(r, &p); err != nil {
		return nil, err
	}
	f, err := a.DB.SetWriteFence(ctx, id, p.ExpectedGeneration, p.Active, p.DefinitionVersion, p.DefinitionDigest, p.FenceID)
	switch {
	case errors.Is(err, store.ErrWriteFenceConflict):
		return nil, fail(409, "fence_conflict", "Read the current fence and definition before requesting another transition.")
	case errors.Is(err, store.ErrWriteFenceNotFrozen):
		return nil, fail(409, "project_not_frozen", "Freeze the project definition before a handoff.")
	case errors.Is(err, store.ErrWriteFenceBusy):
		return nil, fail(503, "fence_busy", "The transition exceeded its wait budget. Read the current fence before retrying.")
	default:
		return f, err
	}
}

func writeFenceContract() obj {
	flag := obj{"type": "boolean"}
	generation := obj{"type": "integer", "format": "int64", "minimum": 0}
	digest := obj{"type": "string", "pattern": "^[0-9a-f]{64}$"}
	output := obj{"type": "object", "additionalProperties": false,
		"required": []string{"active", "generation", "definition_version", "definition_digest", "fence_id"},
		"properties": obj{"active": flag, "generation": generation, "definition_version": obj{"type": "integer", "minimum": 0},
			"definition_digest": obj{"type": "string", "pattern": "^([0-9a-f]{64})?$"},
			"fence_id":          obj{"type": "string", "pattern": "^([0-9a-f]{32})?$", "description": "Fresh activation identifier. Empty while inactive."}}}
	transition := func(active bool) obj {
		mandatory := []string{"active", "expected_generation", "definition_version", "definition_digest"}
		props := obj{"active": obj{"const": active}, "expected_generation": generation,
			"definition_version": obj{"type": "integer", "minimum": 1}, "definition_digest": digest}
		if !active {
			mandatory = append(mandatory, "fence_id")
			props["fence_id"] = obj{"type": "string", "pattern": "^[0-9a-f]{32}$"}
		}
		return obj{"type": "object", "additionalProperties": false, "required": mandatory, "properties": props}
	}
	input := obj{"oneOf": []obj{transition(true), transition(false)}}
	read := contract("get_write_fence", output, nil)
	read["description"] = "Read the last committed fence transition using a project editor key. A project starts inactive at generation 0 with definition version 0 and an empty digest."
	set := contract("set_write_fence", output, input)
	set["description"] = "Change the fence on a frozen project using its editor key, current generation and installed definition. Activation drains admitted writes and pauses changes to project records and their definition. Reads and previously committed receipt replays remain available. Each transition increments the generation. Release requires the active fence_id from the intended capture. After an uncertain response, read the fence before retrying."
	responses := set["responses"].(obj)
	responses["409"] = obj{"description": "fence_conflict for a generation, definition or requested-state conflict, or project_not_frozen for a development project."}
	responses["503"] = obj{"description": "fence_busy when the transition exceeded its wait budget. Read the current state."}
	return obj{"get": read, "put": set}
}
