package release

import (
	"bytes"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
)

const TrustFormat = "nexuscore.release-trust.v1"

// TrustBundle replaces the entire set. An explicitly signed empty set revokes
// every release signer. The offline root is never itself an authorized signer.
type TrustBundle struct {
	Format     string   `json:"format"`
	Generation int64    `json:"generation"`
	Keys       []string `json:"keys"`
	Signature  string   `json:"signature"`
}

func (b *TrustBundle) UnmarshalJSON(raw []byte) error {
	if len(raw) > 4096 {
		return errors.New("trust bundle exceeds size limit")
	}
	if err := exactObject(raw, "format", "generation", "keys", "signature"); err != nil {
		return err
	}
	type wire TrustBundle
	var parsed wire
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return err
	}
	*b = TrustBundle(parsed)
	return nil
}

func PublicKey(encoded string) (ed25519.PublicKey, error) {
	b, err := decodeBase64(encoded)
	if err != nil || len(b) != ed25519.PublicKeySize {
		return nil, errors.New("invalid Ed25519 public key")
	}
	return ed25519.PublicKey(b), nil
}

func (b TrustBundle) signingData(root ed25519.PublicKey) ([]byte, []ed25519.PublicKey, error) {
	if len(root) != ed25519.PublicKeySize || b.Format != TrustFormat || b.Generation < 1 || b.Keys == nil || len(b.Keys) > 8 {
		return nil, nil, errors.New("invalid trust bundle metadata")
	}
	seen := make(map[string]bool)
	keys := make([]ed25519.PublicKey, 0, len(b.Keys))
	for _, encoded := range b.Keys {
		key, err := PublicKey(encoded)
		if err != nil || seen[encoded] || bytes.Equal(root, key) {
			return nil, nil, errors.New("release keys must be unique and separate from the offline root")
		}
		seen[encoded] = true
		keys = append(keys, key)
	}
	data, err := json.Marshal(struct {
		Generation int64    `json:"generation"`
		Keys       []string `json:"keys"`
	}{b.Generation, b.Keys})
	if err != nil {
		return nil, nil, err
	}
	return append([]byte(TrustFormat+"\x00"), data...), keys, nil
}

func SignTrust(generation int64, keys []string, private ed25519.PrivateKey) (TrustBundle, error) {
	if len(private) != ed25519.PrivateKeySize || !bytes.Equal(private, ed25519.NewKeyFromSeed(private[:ed25519.SeedSize])) {
		return TrustBundle{}, errors.New("invalid offline root key")
	}
	b := TrustBundle{Format: TrustFormat, Generation: generation, Keys: keys}
	msg, _, err := b.signingData(private.Public().(ed25519.PublicKey))
	if err != nil {
		return TrustBundle{}, err
	}
	b.Signature = base64.StdEncoding.EncodeToString(ed25519.Sign(private, msg))
	return b, nil
}

func VerifyTrust(b TrustBundle, root ed25519.PublicKey) ([]ed25519.PublicKey, string, error) {
	msg, keys, err := b.signingData(root)
	if err != nil {
		return nil, "", err
	}
	sig, err := decodeBase64(b.Signature)
	if err != nil || !ed25519.Verify(root, msg, sig) {
		return nil, "", errors.New("invalid trust root signature")
	}
	sum := sha256.Sum256(msg)
	return keys, hex.EncodeToString(sum[:]), nil
}
