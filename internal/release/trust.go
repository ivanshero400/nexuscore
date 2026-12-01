package release

import (
	"bytes"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
)

const TrustFormat = "nexuscore.release-trust.v1"
const maxTrustBundleBytes = 4096

// TrustBundle replaces the entire set. An explicitly signed empty set revokes
// every release signer. The offline root is never itself an authorized signer.
type TrustBundle struct {
	Format     string   `json:"format"`
	Generation int64    `json:"generation"`
	Keys       []string `json:"keys"`
	Signature  string   `json:"signature"`
}

func (b *TrustBundle) UnmarshalJSON(raw []byte) error {
	if len(raw) > maxTrustBundleBytes {
		return errors.New("trust bundle exceeds size limit")
	}
	if err := ValidateObjectFields(raw, "format", "generation", "keys", "signature"); err != nil {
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

// TrustCheckpoint pins the minimum signed generation independently of database
// backups. It cannot supply signer keys or install a database policy.
type TrustCheckpoint struct {
	generation int64
	digest     string
}

func LoadTrustCheckpoint(path string, root ed25519.PublicKey) (*TrustCheckpoint, error) {
	if path == "" {
		return nil, nil
	}
	if len(root) != ed25519.PublicKeySize {
		return nil, errors.New("configure NEXUS_RELEASE_ROOT_KEY_FILE")
	}
	info, err := os.Stat(path)
	if err != nil || !info.Mode().IsRegular() {
		return nil, errors.New("checkpoint must be a readable regular file")
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, errors.New("cannot read checkpoint file")
	}
	defer file.Close()
	raw, err := io.ReadAll(io.LimitReader(file, maxTrustBundleBytes+1))
	if err != nil || len(raw) > maxTrustBundleBytes {
		return nil, errors.New("cannot read checkpoint within trust bundle size limit")
	}
	var bundle TrustBundle
	if err = json.Unmarshal(raw, &bundle); err != nil {
		return nil, errors.New("invalid checkpoint trust bundle")
	}
	_, digest, err := VerifyTrust(bundle, root)
	if err != nil {
		return nil, errors.New("checkpoint is not a valid trust policy signed by the configured offline root")
	}
	return &TrustCheckpoint{generation: bundle.Generation, digest: digest}, nil
}

// Allows compares a policy that has already been authenticated against the
// configured root. A nil checkpoint opts out of the external floor.
func (c *TrustCheckpoint) Allows(generation int64, digest string) bool {
	return c == nil || generation > c.generation || (generation == c.generation && digest == c.digest)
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
