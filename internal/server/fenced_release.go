package server

import (
	"database/sql"
	"errors"
	"net/http"
	"slices"

	"nexuscore/internal/engine"
	"nexuscore/internal/release"
	"nexuscore/internal/store"
)

// Only a verified manifest that names an acquisition may enter the transaction
// which can change a definition while its application records remain sealed.
func (a *API) signedReleaseTransaction(r *http.Request, fence *release.FenceBinding, apply func(*sql.Tx, state) (any, error)) (any, error) {
	if fence == nil {
		return a.transaction(r, true, apply)
	}
	var result any
	err := a.DB.WithFenceRevision(r.Context(), r.PathValue("id"), func(tx *sql.Tx) error {
		current, err := fetch(r.Context(), tx)
		if err != nil {
			return err
		}
		result, err = apply(tx, current)
		return err
	})
	if errors.Is(err, store.ErrWriteFenceConflict) {
		return nil, fail(409, "fence_conflict", "The signed handoff does not match the active acquisition and frozen revision.")
	}
	return result, err
}

func applyManifest(r *http.Request, tx *sql.Tx, current state, manifest release.Manifest, spec Definition, signedDigest string) (state, error) {
	binding := manifest.WriteFence
	if binding == nil {
		if manifest.BaseDigest != current.Digest {
			return current, fail(409, "version_conflict", "The signed base digest does not match the installed definition.")
		}
		return applySignedDefinition(r, tx, current, manifest.BaseVersion, spec)
	}
	ctx := r.Context()
	if err := store.BeginFenceRevision(ctx, tx, binding.Generation, binding.FenceID, manifest.BaseVersion, manifest.BaseDigest); err != nil {
		return current, err
	}
	if err := verifyFencedAdditions(current, spec); err != nil {
		return current, err
	}
	next, err := applySignedDefinition(r, tx, current, manifest.BaseVersion, spec)
	if err != nil {
		return current, err
	}
	err = store.FinishFenceRevision(ctx, tx, binding.Generation, binding.FenceID, current.Version, current.Digest, next.Version, next.Digest, signedDigest)
	return next, err
}

// Remove only permitted additions from a copy. Its canonical digest must be
// the installed definition's digest, covering policies, workflows and every
// other module, including definition elements added in future versions.
func verifyFencedAdditions(current state, target Definition) error {
	incompatible := fail(409, "fenced_release_incompatible", "A guarded release can only add private, optional scalar fields to existing resources.")
	if len(target.Resources) != len(current.Spec.Resources) {
		return incompatible
	}
	projected := target
	projected.Resources = slices.Clone(target.Resources)
	added := false
	for i, res := range target.Resources {
		previous := current.Spec.Resources[i]
		if res.Name != previous.Name {
			return incompatible
		}
		retained := 0
		for _, field := range res.Fields {
			if retained < len(previous.Fields) && field == previous.Fields[retained] {
				retained++
				continue
			}
			if !fencedScalar(field) {
				return incompatible
			}
			added = true
		}
		if retained != len(previous.Fields) {
			return incompatible
		}
		projected.Resources[i].Fields = previous.Fields
	}
	digest, err := release.Digest(projected)
	if err != nil {
		return err
	}
	if !added || digest != current.Digest {
		return incompatible
	}
	return nil
}

func fencedScalar(field engine.Field) bool {
	if !field.Private || field.Required || field.Unique || field.Indexed || field.References != "" {
		return false
	}
	switch field.Type {
	case "string", "text", "integer", "int", "bigint", "number", "float", "decimal", "numeric",
		"boolean", "bool", "uuid", "date", "timestamp", "datetime":
		return true
	default:
		return false
	}
}
