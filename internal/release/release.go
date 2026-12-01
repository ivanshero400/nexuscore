// Package release signs and verifies immutable project release manifests.
package release

import (
	"bytes"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strings"
	"time"
)

const Format = "nexuscore.release.v1"
const MaxManifestBytes = 4 << 20
const MaxEnvelopeBytes = 6 << 20

type Manifest struct {
	Project     string          `json:"project"`
	Environment string          `json:"environment"`
	BaseVersion int             `json:"base_version"`
	BaseDigest  string          `json:"base_digest"`
	Spec        json.RawMessage `json:"spec"`
	ExpiresAt   time.Time       `json:"expires_at"`
	WriteFence  *FenceBinding   `json:"write_fence,omitempty"`
}

// FenceBinding authorizes one advance from a particular active native handoff.
type FenceBinding struct {
	Generation int64  `json:"generation"`
	FenceID    string `json:"fence_id"`
}

func (b *FenceBinding) UnmarshalJSON(raw []byte) error {
	if err := ValidateObjectFields(raw, "generation", "fence_id"); err != nil {
		return err
	}
	type wire FenceBinding
	return json.Unmarshal(raw, (*wire)(b))
}

type Envelope struct {
	Format    string `json:"format"`
	Payload   string `json:"payload"`
	SHA256    string `json:"sha256"`
	Signature string `json:"signature"`
}

func (m *Manifest) UnmarshalJSON(data []byte) error {
	if len(data) > MaxManifestBytes {
		return errors.New("release manifest exceeds size limit")
	}
	if err := validateObjectFields(data, "write_fence", "project", "environment", "base_version", "base_digest", "spec", "expires_at"); err != nil {
		return err
	}
	type wire Manifest
	var parsed wire
	if err := json.Unmarshal(data, &parsed); err != nil {
		return err
	}
	candidate := Manifest(parsed)
	if err := candidate.validate(); err != nil {
		return err
	}
	*m = candidate
	return nil
}

func (e *Envelope) UnmarshalJSON(data []byte) error {
	if len(data) > MaxEnvelopeBytes {
		return errors.New("release envelope exceeds size limit")
	}
	if err := ValidateObjectFields(data, "format", "payload", "sha256", "signature"); err != nil {
		return err
	}
	type wire Envelope
	var parsed wire
	if err := json.Unmarshal(data, &parsed); err != nil {
		return err
	}
	*e = Envelope(parsed)
	return nil
}

func (m Manifest) validate() error {
	if strings.TrimSpace(m.Project) == "" || strings.TrimSpace(m.Environment) == "" ||
		m.BaseVersion < 0 || m.ExpiresAt.IsZero() {
		return errors.New("release requires project, environment, nonnegative base_version and expires_at")
	}
	if m.BaseDigest == "" {
		if m.BaseVersion != 0 {
			return errors.New("base_digest required for nonzero version")
		}
	} else if m.BaseVersion == 0 || len(m.BaseDigest) != 2*sha256.Size || strings.Trim(m.BaseDigest, "0123456789abcdef") != "" {
		return errors.New("invalid base_digest for version")
	}
	if b := m.WriteFence; b != nil {
		if m.BaseVersion == 0 || b.Generation <= 0 || b.Generation == math.MaxInt64 ||
			len(b.FenceID) != 32 || strings.Trim(b.FenceID, "0123456789abcdef") != "" {
			return errors.New("write_fence requires a frozen base, an advanceable generation and a lowercase acquisition ID")
		}
	}
	spec := bytes.TrimSpace(m.Spec)
	if len(spec) == 0 || spec[0] != '{' {
		return errors.New("spec must be a JSON object")
	}
	return nil
}

// Digest returns the lowercase SHA-256 of deterministic compact JSON.
// JSON object keys are sorted. Decimal numbers are normalized without rounding.
func Digest(value any) (string, error) {
	payload, err := canonical(value, true)
	if err != nil {
		return "", err
	}
	sum := sha256.Sum256(payload)
	return hex.EncodeToString(sum[:]), nil
}

func Sign(m Manifest, private ed25519.PrivateKey) (Envelope, error) {
	if len(private) != ed25519.PrivateKeySize || !bytes.Equal(private, ed25519.NewKeyFromSeed(private[:ed25519.SeedSize])) {
		return Envelope{}, errors.New("invalid Ed25519 private key")
	}
	if err := m.validate(); err != nil {
		return Envelope{}, err
	}
	payload, err := canonical(m, false)
	if err != nil {
		return Envelope{}, err
	}
	if len(payload) > MaxManifestBytes {
		return Envelope{}, errors.New("release manifest exceeds size limit")
	}
	sum := sha256.Sum256(payload)
	signature := ed25519.Sign(private, signingMessage(sum))
	return Envelope{
		Format: Format, Payload: base64.StdEncoding.EncodeToString(payload),
		SHA256: hex.EncodeToString(sum[:]), Signature: base64.StdEncoding.EncodeToString(signature),
	}, nil
}

// Verify authenticates exact payload bytes. The caller must authorize the
// signer and atomically bind project, environment and base version to its target.
func Verify(e Envelope, public ed25519.PublicKey, now time.Time) (Manifest, error) {
	return VerifyAuthorized(e, []ed25519.PublicKey{public}, now)
}

// VerifyAuthorized hashes the payload once and accepts an authorized signer.
func VerifyAuthorized(e Envelope, keys []ed25519.PublicKey, now time.Time) (Manifest, error) {
	var m Manifest
	if len(keys) == 0 || e.Format != Format {
		return m, errors.New("invalid release key or format")
	}
	if len(e.Payload) > base64.StdEncoding.EncodedLen(MaxManifestBytes) || len(e.Signature) != base64.StdEncoding.EncodedLen(ed25519.SignatureSize) {
		return m, errors.New("invalid release encoding length")
	}
	payload, err := decodeBase64(e.Payload)
	if err != nil || len(payload) > MaxManifestBytes {
		return m, errors.New("invalid release payload")
	}
	sum := sha256.Sum256(payload)
	if e.SHA256 != hex.EncodeToString(sum[:]) {
		return m, errors.New("release digest mismatch")
	}
	signature, err := decodeBase64(e.Signature)
	authorized := false
	if err == nil {
		message := signingMessage(sum)
		for _, key := range keys {
			if len(key) == ed25519.PublicKeySize && ed25519.Verify(key, message, signature) {
				authorized = true
				break
			}
		}
	}
	if !authorized {
		return m, errors.New("invalid release signature")
	}
	if err := json.Unmarshal(payload, &m); err != nil {
		return Manifest{}, fmt.Errorf("invalid release manifest: %w", err)
	}
	if !now.Before(m.ExpiresAt) {
		return Manifest{}, errors.New("release has expired")
	}
	return m, nil
}

func signingMessage(sum [sha256.Size]byte) []byte {
	return append([]byte(Format+"\x00"), sum[:]...)
}

func decodeBase64(s string) ([]byte, error) {
	b, err := base64.StdEncoding.Strict().DecodeString(s)
	if err != nil || base64.StdEncoding.EncodeToString(b) != s {
		return nil, errors.New("invalid standard base64")
	}
	return b, nil
}
