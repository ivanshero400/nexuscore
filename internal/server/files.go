package server

import (
	"errors"
	"net/http"
	"nexuscore/internal/files"
	"nexuscore/internal/store"
)

func (a *API) filesEndpoint(r *http.Request, c store.Credential) (any, error) {
	if !files.Allowed(c.Role, r.Method) {
		return nil, forbidden
	}
	object := r.PathValue("object")
	var content []byte
	q := r.URL.Query()
	name := q.Get("name")
	if r.Method == "POST" {
		if object != "" || len(q) != 1 || len(q["name"]) != 1 {
			return nil, invalid
		}
		var err error
		content, err = files.ReadUpload(name, r.Body)
		if err != nil {
			var max *http.MaxBytesError
			if errors.Is(err, files.ErrSize) || errors.As(err, &max) {
				return nil, fail(413, "file_size", "An upload must contain between one byte and one MiB.")
			}
			return nil, invalid
		}
	} else if len(q) != 0 {
		return nil, invalid
	}
	ctx := r.Context()
	t, err := a.DB.BeginFiles(ctx, r.PathValue("id"))
	if err != nil {
		return nil, err
	}
	defer t.Rollback()
	var result any
	switch r.Method {
	case "GET", "HEAD":
		if object == "" {
			result, err = files.List(ctx, t)
		} else {
			result, err = files.Get(ctx, t, object)
		}
	case "POST":
		result, err = files.Put(ctx, t, name, content)
	case "DELETE":
		err = files.Delete(ctx, t, object)
		result = map[string]bool{"deleted": true}
	default:
		return nil, invalid
	}
	if errors.Is(err, files.ErrQuota) {
		return nil, fail(409, "file_quota", "Project file count or storage quota exhausted.")
	}
	if err != nil {
		return nil, err
	}
	if err = t.Commit(); err != nil {
		return nil, err
	}
	return result, nil
}
