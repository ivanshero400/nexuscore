package server

import (
	"database/sql"
	"encoding/json"
	"net/http"
	"net/url"
	"strconv"

	"nexuscore/internal/engine"
	"nexuscore/internal/store"
)

type batchItem struct {
	Method   string         `json:"method"`
	Resource string         `json:"resource"`
	ID       string         `json:"id,omitempty"`
	Query    url.Values     `json:"query,omitempty"`
	Body     map[string]any `json:"body,omitempty"`
}

func (a *API) batch(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "writer" && c.Role != "editor" && c.Role != "reader" {
		return nil, forbidden
	}
	var b struct {
		Ops []batchItem `json:"operations"`
	}
	if e := strict(r, &b); e != nil || len(b.Ops) < 1 || len(b.Ops) > 50 {
		return nil, invalid
	}
	return a.transaction(r, false, func(t *sql.Tx, s state) (any, error) {
		out := make([]any, 0, len(b.Ops))
		write := false
		touched := map[string]bool{}
		for _, op := range b.Ops {
			switch op.Method {
			case "GET":
			case "POST", "DELETE", "PATCH":
				if c.Role == "reader" {
					return nil, forbidden
				}
				write = true
				touched[op.Resource] = true
			default:
				return nil, invalid
			}
			if op.Method == "POST" && op.ID != "" || (op.Method == "PATCH" || op.Method == "DELETE") && op.ID == "" {
				return nil, invalid
			}
			v, e := engine.Records(r.Context(), t, s.Spec.Spec, op.Resource, op.ID, op.Method, op.Query, op.Body, c.Role == "editor")
			if e != nil {
				return nil, e
			}
			out = append(out, v)
		}
		if write {
			if e := publish(r, t, s, touched); e != nil {
				return nil, e
			}
			if e := audit(r.Context(), t, "data.batch"); e != nil {
				return nil, e
			}
		}
		return out, nil
	})
}
func (a *API) version(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" && c.Role != "deploy" {
		return nil, forbidden
	}
	v, e := strconv.Atoi(r.PathValue("version"))
	if e != nil || v < 1 {
		return nil, invalid
	}
	return a.transaction(r, false, func(t *sql.Tx, _ state) (any, error) {
		var spec json.RawMessage
		var hash string
		e := t.QueryRowContext(r.Context(), "SELECT spec,digest FROM nexus.versions WHERE version=$1", v).Scan(&spec, &hash)
		return obj{"version": v, "spec": spec, "digest": hash}, e
	})
}
func (a *API) rotateDeploy(_ http.ResponseWriter, r *http.Request) (any, error) {
	ctx := r.Context()
	tx, e := a.DB.Control.BeginTx(ctx, nil)
	if e != nil {
		return nil, e
	}
	defer tx.Rollback()
	id := r.PathValue("id")
	var exists bool
	if e = tx.QueryRowContext(ctx, "SELECT true FROM nexus_control.projects WHERE id=$1 AND status='active' FOR UPDATE", id).Scan(&exists); e != nil {
		return nil, e
	}
	if _, e = tx.ExecContext(ctx, "DELETE FROM nexus_control.keys WHERE role='deploy' AND project=$1", id); e != nil {
		return nil, e
	}
	key, kid, e := store.Issue(ctx, tx, id, "deploy")
	if e != nil {
		return nil, e
	}
	return obj{"id": kid, "deploy_key": key}, tx.Commit()
}
