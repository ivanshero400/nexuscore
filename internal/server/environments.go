package server

import (
	"errors"
	"net/http"
)

func (a *API) environments(_ http.ResponseWriter, r *http.Request) (any, error) {
	ctx := r.Context()
	var family, projectName string
	e := a.DB.Control.QueryRowContext(ctx, "SELECT family,name FROM nexus_control.projects WHERE id=$1 AND status='active'", r.PathValue("id")).Scan(&family, &projectName)
	if e != nil {
		return nil, e
	}
	if r.Method == "GET" {
		rows, e := a.DB.Control.QueryContext(ctx, "SELECT id,name,environment,status FROM nexus_control.projects WHERE family=$1 ORDER BY environment", family)
		if e != nil {
			return nil, e
		}
		defer rows.Close()
		out := []obj{}
		for rows.Next() {
			var id, name, env, status string
			if e = rows.Scan(&id, &name, &env, &status); e != nil {
				return nil, e
			}
			out = append(out, obj{"id": id, "name": name, "environment": env, "status": status})
		}
		return out, rows.Err()
	}
	var b struct {
		Environment string `json:"environment"`
	}
	if e = strict(r, &b); e != nil || b.Environment != "production" && b.Environment != "staging" {
		return nil, invalid
	}
	p, key, deploy, e := a.DB.CreateEnvironment(ctx, projectName+" / "+b.Environment, family, b.Environment)
	if e != nil {
		var pg interface{ SQLState() string }
		if errors.As(e, &pg) && pg.SQLState() == "23505" {
			return nil, fail(409, "environment_exists", "The project family already has that environment.")
		}
		return nil, e
	}
	return obj{"id": p.ID, "family": family, "environment": b.Environment, "mode": "development", "key": key, "deploy_key": deploy}, nil
}
