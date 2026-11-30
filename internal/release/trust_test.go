package release

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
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
