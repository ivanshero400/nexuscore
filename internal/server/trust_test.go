package server

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"

	"nexuscore/internal/release"
)

func TestTrustReconciliation(t *testing.T) {
	root, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	signer, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	policy := func(generation int64, keys []string) *installedTrust {
		t.Helper()
		bundle, e := release.SignTrust(generation, keys, private)
		if e != nil {
			t.Fatal(e)
		}
		_, digest, e := release.VerifyTrust(bundle, root)
		if e != nil {
			t.Fatal(e)
		}
		raw, e := json.Marshal(bundle)
		if e != nil {
			t.Fatal(e)
		}
		return &installedTrust{generation: generation, rootDigest: trustRootDigest(root), digest: digest, bundle: raw}
	}
	signers := []string{base64.StdEncoding.EncodeToString(signer)}
	revoked := policy(2, []string{})
	path := filepath.Join(t.TempDir(), "retained.json")
	if err := os.WriteFile(path, revoked.bundle, 0600); err != nil {
		t.Fatal(err)
	}
	checkpoint, err := release.LoadTrustCheckpoint(path, root)
	if err != nil {
		t.Fatal(err)
	}
	api := &API{TrustRoot: root, Trust: signer, TrustCheckpoint: checkpoint}
	old, alternate, newer := policy(1, signers), policy(2, signers), policy(3, signers)
	corrupt := *newer
	corrupt.digest = old.digest
	unverified := *old
	unverified.rootDigest = trustRootDigest(signer)
	for _, tt := range []struct {
		name string
		row  *installedTrust
		want int
		fail error
	}{
		{"missing", nil, 0, trustReconciliationRequired},
		{"older", old, 0, trustReconciliationRequired},
		{"same generation alternate", alternate, 0, trustReconciliationRequired},
		{"exact revocation", revoked, 0, nil},
		{"signed successor", newer, 1, nil},
		{"corrupt successor", &corrupt, 0, invalidTrust},
		{"older but untrusted", &unverified, 0, invalidTrust},
	} {
		t.Run(tt.name, func(t *testing.T) {
			keys, err := api.verifyReleaseKeys(tt.row)
			if err != tt.fail || len(keys) != tt.want {
				t.Fatalf("got %d keys and error %v", len(keys), err)
			}
		})
	}
	for _, blocked := range []*installedTrust{old, alternate} {
		req := httptest.NewRequest("POST", "/v1/release-trust", bytes.NewReader(blocked.bundle))
		if _, err := api.installTrust(nil, req); err != trustReconciliationRequired {
			t.Fatalf("install accepted policy below checkpoint: %v", err)
		}
	}
	var unsigned release.TrustBundle
	if err := json.Unmarshal(newer.bundle, &unsigned); err != nil {
		t.Fatal(err)
	}
	unsigned.Generation++
	raw, err := json.Marshal(unsigned)
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest("POST", "/v1/release-trust", bytes.NewReader(raw))
	if _, err := api.installTrust(nil, req); err != invalidTrust {
		t.Fatalf("unauthenticated successor returned %v", err)
	}
	api.TrustCheckpoint = nil
	if keys, err := api.verifyReleaseKeys(old); err != nil || len(keys) != 1 {
		t.Fatal("checkpoint opt-out changed signed policy handling")
	}
	if keys, err := api.verifyReleaseKeys(nil); err != nil || len(keys) != 0 {
		t.Fatal("configured root with missing database policy trusted legacy key")
	}
	api.TrustRoot = nil
	if keys, err := api.verifyReleaseKeys(nil); err != nil || len(keys) != 1 {
		t.Fatal("checkpoint opt-out changed legacy signer handling")
	}
}
