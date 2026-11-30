package server

import (
	"errors"
	"net/http"
	"nexuscore/internal/files"
	"nexuscore/internal/store"
)

func (a *API) mirrorEndpoint(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	if r.ContentLength != 0 || len(r.URL.Query()) != 0 {
		return nil, invalid
	}
	action, project, id := r.PathValue("action"), r.PathValue("id"), r.PathValue("object")
	ctx := r.Context()
	mirror, err := files.ConfiguredMirror()
	if err != nil {
		return nil, fail(503, "mirror_unconfigured", "Configure the operator's private object mirror.")
	}
	var out any
	switch action {
	case "mirror":
		t, e := a.DB.BeginFiles(ctx, project)
		if e != nil {
			return nil, e
		}
		d, e := files.Get(ctx, t, id)
		t.Rollback()
		if e != nil {
			return nil, e
		}
		err = mirror.Store(ctx, project, id, d)
		out = map[string]any{"id": id, "mirrored": true}
	case "restore":
		var d files.Download
		d, err = mirror.Restore(ctx, project, id)
		if err == nil {
			t, e := a.DB.BeginFiles(ctx, project)
			if e != nil {
				return nil, e
			}
			defer t.Rollback()
			out, err = files.Put(ctx, t, d.Name, d.Content)
			if err == nil {
				err = t.Commit()
			}
		}
	default:
		return nil, absent
	}
	switch {
	case errors.Is(err, files.ErrMirrorMissing):
		return nil, absent
	case errors.Is(err, files.ErrMirrorIntegrity):
		return nil, fail(409, "mirror_integrity", "The private object differs from this attachment.")
	case errors.Is(err, files.ErrMirrorIO):
		return nil, fail(502, "mirror_unavailable", "The private object service could not complete the operation.")
	case errors.Is(err, files.ErrQuota):
		return nil, fail(409, "file_quota", "Project file count or storage quota exhausted.")
	default:
		return out, err
	}
}
