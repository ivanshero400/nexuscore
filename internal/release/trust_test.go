package release

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestTrustBundle(t *testing.T) {
	root, priv, _ := ed25519.GenerateKey(rand.Reader)
	signer, _, _ := ed25519.GenerateKey(rand.Reader)
	encoded := base64.StdEncoding.EncodeToString(signer)
	bundle, err := SignTrust(1, []string{encoded}, priv)
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(bundle)
	var restored TrustBundle
	if err = json.Unmarshal(raw, &restored); err != nil {
		t.Fatal(err)
	}
	keys, digest, err := VerifyTrust(restored, root)
	if err != nil || len(keys) != 1 || len(digest) != 64 {
		t.Fatal("invalid key set", err)
	}
	restored.Generation++
	if _, _, e := VerifyTrust(restored, root); e == nil {
		t.Fatal("accepted unsigned generation")
	}
	for _, invalid := range [][]string{nil, {encoded, encoded}, {base64.StdEncoding.EncodeToString(root)}, {"invalid"}} {
		if _, e := SignTrust(1, invalid, priv); e == nil {
			t.Fatal("accepted invalid signer set")
		}
	}
	if _, e := SignTrust(3, []string{}, priv); e != nil {
		t.Fatal(e)
	}
}

func TestLoadTrustCheckpoint(t *testing.T) {
	root, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	other, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	revoked, err := SignTrust(5, []string{}, private)
	if err != nil {
		t.Fatal(err)
	}
	_, digest, err := VerifyTrust(revoked, root)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := json.Marshal(revoked)
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	path := filepath.Join(dir, "checkpoint.json")
	if disabled, err := LoadTrustCheckpoint("", nil); err != nil || disabled != nil {
		t.Fatal("unconfigured checkpoint should be disabled")
	}
	for _, badPath := range []string{dir, path} {
		if _, err := LoadTrustCheckpoint(badPath, root); err == nil {
			t.Fatal("missing or non-regular checkpoint was accepted")
		}
	}
	if err := os.WriteFile(path, raw, 0600); err != nil {
		t.Fatal(err)
	}
	for _, wrongRoot := range []ed25519.PublicKey{nil, other} {
		if _, err := LoadTrustCheckpoint(path, wrongRoot); err == nil {
			t.Fatal("checkpoint accepted without the signing root")
		}
	}
	floor, err := LoadTrustCheckpoint(path, root)
	if err != nil {
		t.Fatal(err)
	}
	if floor.Allows(4, digest) || floor.Allows(5, "different") || !floor.Allows(5, digest) || !floor.Allows(6, "different") {
		t.Fatal("unexpected generation/digest comparison")
	}
	tampered := revoked
	tampered.Generation++
	badSignature, err := json.Marshal(tampered)
	if err != nil {
		t.Fatal(err)
	}
	for _, bad := range [][]byte{badSignature, []byte("{}"), append(raw, []byte(" {}")...), []byte(strings.Repeat(" ", maxTrustBundleBytes) + string(raw))} {
		if err := os.WriteFile(path, bad, 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := LoadTrustCheckpoint(path, root); err == nil {
			t.Fatal("accepted invalid or oversized checkpoint")
		}
	}
}
