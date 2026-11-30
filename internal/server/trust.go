package server

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"

	"nexuscore/internal/release"
)

func trustRootDigest(key ed25519.PublicKey) string {
	hash := sha256.Sum256(key)
	return hex.EncodeToString(hash[:])
}

var invalidTrust = fail(403, "invalid_trust_bundle", "Check the configured offline root and the signed key set.")
var trustConflict = fail(409, "trust_generation_conflict", "Use a new generation greater than the installed generation.")
var trustReconciliationRequired = fail(409, "trust_reconciliation_required", "Reconcile the installed trust policy with the operator-held checkpoint. A different policy at the same generation requires a newer offline-root-signed policy.")

// Re-read and authenticate the installed set on each release. Replicas cannot
// fall back to a retired single-key configuration after managed trust is active.
type trustReader interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

type installedTrust struct {
	generation int64
	rootDigest string
	digest     string
	bundle     []byte
}

func (a *API) releaseKeys(ctx context.Context, reader trustReader) ([]ed25519.PublicKey, error) {
	var policy installedTrust
	e := reader.QueryRowContext(ctx, "SELECT generation,root_digest,digest,bundle FROM nexus_control.release_trust WHERE singleton").Scan(&policy.generation, &policy.rootDigest, &policy.digest, &policy.bundle)
	if errors.Is(e, sql.ErrNoRows) {
		return a.verifyReleaseKeys(nil)
	}
	if e != nil {
		return nil, e
	}
	return a.verifyReleaseKeys(&policy)
}

func (a *API) verifyReleaseKeys(policy *installedTrust) ([]ed25519.PublicKey, error) {
	if policy == nil {
		if a.TrustCheckpoint != nil {
			return nil, trustReconciliationRequired
		}
		if len(a.TrustRoot) == 0 && len(a.Trust) == ed25519.PublicKeySize {
			return []ed25519.PublicKey{a.Trust}, nil
		}
		return nil, nil
	}
	if len(a.TrustRoot) != ed25519.PublicKeySize || policy.rootDigest != trustRootDigest(a.TrustRoot) {
		return nil, invalidTrust
	}
	var bundle release.TrustBundle
	if e := json.Unmarshal(policy.bundle, &bundle); e != nil {
		return nil, invalidTrust
	}
	keys, actual, e := release.VerifyTrust(bundle, a.TrustRoot)
	if e != nil || actual != policy.digest || bundle.Generation != policy.generation {
		return nil, invalidTrust
	}
	if !a.TrustCheckpoint.Allows(policy.generation, actual) {
		return nil, trustReconciliationRequired
	}
	return keys, nil
}

func (a *API) installTrust(_ http.ResponseWriter, r *http.Request) (any, error) {
	if len(a.TrustRoot) != ed25519.PublicKeySize {
		return nil, fail(409, "trust_root_required", "Configure an offline root public key on the core before installing a trust policy.")
	}
	var bundle release.TrustBundle
	if e := strict(r, &bundle); e != nil {
		return nil, e
	}
	keys, digest, e := release.VerifyTrust(bundle, a.TrustRoot)
	if e != nil {
		return nil, invalidTrust
	}
	if !a.TrustCheckpoint.Allows(bundle.Generation, digest) {
		return nil, trustReconciliationRequired
	}
	raw, e := json.Marshal(bundle)
	if e != nil {
		return nil, e
	}
	root := trustRootDigest(a.TrustRoot)
	// One conditional upsert serializes competing installations. Idempotent
	// reinstallation is allowed only for exactly the same signed policy.
	tx, e := a.DB.Control.BeginTx(r.Context(), nil)
	if e != nil {
		return nil, e
	}
	defer tx.Rollback()
	if _, e = tx.ExecContext(r.Context(), "SELECT pg_advisory_xact_lock(6819342270)"); e != nil {
		return nil, e
	}
	result, e := tx.ExecContext(r.Context(), `INSERT INTO nexus_control.release_trust(singleton,generation,root_digest,digest,bundle)
VALUES(true,$1,$2,$3,$4)
ON CONFLICT(singleton) DO UPDATE SET generation=EXCLUDED.generation,digest=EXCLUDED.digest,bundle=EXCLUDED.bundle
WHERE release_trust.root_digest=EXCLUDED.root_digest AND (release_trust.generation < EXCLUDED.generation
OR (release_trust.generation=EXCLUDED.generation AND release_trust.digest=EXCLUDED.digest))`, bundle.Generation, root, digest, raw)
	if e != nil {
		return nil, e
	}
	n, e := result.RowsAffected()
	if e != nil {
		return nil, e
	}
	if n != 1 {
		return nil, trustConflict
	}
	if e = tx.Commit(); e != nil {
		return nil, e
	}
	return map[string]any{"generation": bundle.Generation, "digest": digest, "active_signers": len(keys)}, nil
}
