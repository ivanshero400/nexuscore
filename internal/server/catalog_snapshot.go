package server

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/url"
	"strconv"
	"strings"

	"nexuscore/internal/engine"
	"nexuscore/internal/store"
)

var unsupportedCatalogPolicy = fail(409, "catalog_unsupported_policy", "This definition requires catalog authorization rules or features unsupported by this build.")

// Older untagged definitions allow additional members for compatibility. An
// independently deployed materialized grant cannot acquire newer rules later,
// so its source must understand the full definition at the time of export.
func catalogDefinition(raw []byte) (Definition, error) {
	spec, err := decodeStoredDefinition(raw)
	if err != nil {
		return Definition{}, unsupportedCatalogPolicy
	}
	if raw = bytes.TrimSpace(raw); raw[0] == '{' {
		var strict Definition
		d := json.NewDecoder(bytes.NewReader(raw))
		d.DisallowUnknownFields()
		d.UseNumber()
		if d.Decode(&strict) != nil {
			return Definition{}, unsupportedCatalogPolicy
		}
	}
	return spec, nil
}

type catalogDownload []byte

func (c catalogDownload) WriteHTTP(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(c)
}

type catalogFence struct {
	Generation int64  `json:"generation"`
	ID         string `json:"fence_id"`
}

func snapshotFence(u *url.URL) (*catalogFence, error) {
	if u.RawQuery == "" && !u.ForceQuery {
		return nil, nil
	}
	q, err := url.ParseQuery(u.RawQuery)
	if err != nil || len(q) != 2 || len(q["fence_generation"]) != 1 || len(q["fence_id"]) != 1 {
		return nil, invalid
	}
	raw, id := q.Get("fence_generation"), q.Get("fence_id")
	generation, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || generation <= 0 || strconv.FormatInt(generation, 10) != raw ||
		len(id) != 32 || strings.Trim(id, "0123456789abcdef") != "" {
		return nil, invalid
	}
	return &catalogFence{generation, id}, nil
}

type catalogMetadata struct {
	Format   string        `json:"format"`
	Project  string        `json:"project_id"`
	Resource string        `json:"resource"`
	Version  int           `json:"definition_version"`
	Digest   string        `json:"definition_digest"`
	Fields   []string      `json:"fields"`
	Fence    *catalogFence `json:"write_fence,omitempty"`
}

func encodeCatalog(meta catalogMetadata, rows json.RawMessage) (catalogDownload, error) {
	header, err := json.Marshal(meta)
	if err != nil {
		return nil, err
	}
	// PostgreSQL already encoded the row array. Preserve its numeric literals
	// and measure exactly the bytes sent, including the metadata and brackets.
	const rowKey = `,"rows":`
	size := len(header) + len(rowKey) + len(rows)
	if size > engine.MaxCatalogBytes {
		return nil, engine.ErrCatalogSnapshotLimit
	}
	out := make(catalogDownload, 0, size)
	out = append(out, header[:len(header)-1]...)
	out = append(out, rowKey...)
	out = append(out, rows...)
	return append(out, '}'), nil
}

func (a *API) catalogSnapshot(r *http.Request, c store.Credential) (any, error) {
	if !strings.HasPrefix(c.Role, "role:") && c.Role != "user" {
		return nil, forbidden
	}
	fence, err := snapshotFence(r.URL)
	if err != nil {
		return nil, err
	}
	release, err := acquireTransfer()
	if err != nil {
		return nil, err
	}
	defer release()
	project, resource := r.PathValue("id"), r.PathValue("resource")
	ctx := r.Context()
	tx, err := a.DB.Begin(ctx, project, false)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	if _, err := tx.ExecContext(ctx, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"); err != nil {
		return nil, err
	}
	if _, err := tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock_shared(691142)"); err != nil {
		return nil, err
	}
	var s state
	var rawSpec []byte
	if err := tx.QueryRowContext(ctx, "SELECT mode, version, digest, spec FROM nexus.state WHERE singleton").
		Scan(&s.Mode, &s.Version, &s.Digest, &rawSpec); err != nil {
		return nil, err
	}
	s.Spec, err = catalogDefinition(rawSpec)
	if err != nil {
		return nil, err
	}
	role, err := effectiveSessionRole(ctx, tx, s, c)
	if err != nil {
		return nil, err
	}
	if role == "user" || role == "session:" {
		return nil, forbidden
	}
	if s.Mode != "production" {
		return nil, fail(409, "catalog_not_frozen", "Freeze the source project before exporting a scoped catalog.")
	}
	fields, rows, err := engine.ReadCatalog(ctx, tx, s.Spec.Spec, s.Spec.Policies, role, c.ID, resource)
	if err != nil {
		return nil, err
	}
	if fence != nil {
		// Read from the same MVCC snapshot as the scoped rows. A proxy may route
		// this request to a different database than the editor preflight request.
		var matched bool
		if err := tx.QueryRowContext(ctx, `SELECT EXISTS (
            SELECT FROM nexus.write_fence WHERE singleton AND active AND generation=$1 AND fence_id=$2
              AND definition_version=$3 AND definition_digest=$4)`, fence.Generation, fence.ID, s.Version, s.Digest).Scan(&matched); err != nil {
			return nil, err
		}
		if !matched {
			return nil, fail(409, "fence_conflict", "The scoped snapshot does not match the selected write fence.")
		}
	}
	meta := catalogMetadata{Format: "nexuscore.catalog-scope.v1", Project: project, Resource: resource,
		Version: s.Version, Digest: s.Digest, Fields: fields, Fence: fence}
	out, err := encodeCatalog(meta, rows)
	if err != nil {
		return nil, err
	}
	if err := tx.Commit(); err != nil {
		return nil, err
	}
	return out, nil
}
