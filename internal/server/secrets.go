package server

import (
	"context"
	"net/http"
	"nexuscore/internal/integrations"
	"nexuscore/internal/store"
	"nexuscore/internal/vault"
	"strings"
)

func (a *API) secretContext(ctx context.Context) context.Context {
	if a.Vault != nil {
		return integrations.WithVault(ctx, a.Vault.Lookup)
	}
	return ctx
}
func (a *API) secrets(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "deploy" {
		return nil, forbidden
	}
	if a.Vault == nil {
		return nil, fail(503, "vault_unavailable", "Configure the server vault master key.")
	}
	ctx, id, name := r.Context(), r.PathValue("id"), r.PathValue("name")
	if r.Method == "GET" {
		return a.Vault.List(ctx, id)
	}
	if !vault.AllowedPaymentCredential(name) {
		return nil, fail(400, "invalid_secret_name", "Choose a supported payment credential name.")
	}
	switch r.Method {
	case "PUT":
		var in struct {
			Value string `json:"value"`
		}
		if e := strict(r, &in); e != nil {
			return nil, e
		}
		if len(in.Value) == 0 || len(in.Value) > 16384 || strings.TrimSpace(in.Value) != in.Value || strings.ContainsAny(in.Value, "\r\n\x00") {
			return nil, invalid
		}
		return a.Vault.Put(ctx, id, name, in.Value, c.ID)
	case "DELETE":
		removed, e := a.Vault.Delete(ctx, id, name, c.ID)
		return map[string]bool{"removed": removed}, e
	}
	return nil, invalid
}
