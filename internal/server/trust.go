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

// Re-read and authenticate the installed set on each release. Replicas cannot
// fall back to a retired single-key configuration after managed trust is active.
type trustReader interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func (a *API) releaseKeys(ctx context.Context, reader trustReader) ([]ed25519.PublicKey, error) {
	var raw []byte
	var generation int64
	var digest, root string
	e := reader.QueryRowContext(ctx, "SELECT generation,root_digest,digest,bundle FROM nexus_control.release_trust WHERE singleton").Scan(&generation, &root, &digest, &raw)
	if errors.Is(e, sql.ErrNoRows) {
		if len(a.TrustRoot) == 0 && len(a.Trust) == ed25519.PublicKeySize {
			return []ed25519.PublicKey{a.Trust}, nil
		}
		return nil, nil
	}
	if e != nil {
		return nil, e
	}
	if len(a.TrustRoot) != ed25519.PublicKeySize || root != trustRootDigest(a.TrustRoot) {
		return nil, invalidTrust
	}
	var bundle release.TrustBundle
	if e = json.Unmarshal(raw, &bundle); e != nil {
		return nil, invalidTrust
	}
	keys, actual, e := release.VerifyTrust(bundle, a.TrustRoot)
	if e != nil || actual != digest || bundle.Generation != generation {
		return nil, invalidTrust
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
