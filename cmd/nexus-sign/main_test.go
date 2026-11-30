package main

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"nexuscore/internal/release"
)

func TestGenerateSignVerify(t *testing.T) {
	dir := t.TempDir()
	priv, pub := filepath.Join(dir, "private"), filepath.Join(dir, "public")
	in, out := filepath.Join(dir, "manifest"), filepath.Join(dir, "bundle")
	args := []string{"keygen", "-private", priv, "-public", pub}
	if err := run(args); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(priv)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm()&0077 != 0 {
		t.Fatal("key permissions too broad")
	}
	if err := run(args); err == nil {
		t.Fatal("overwrote keys")
	}
	data, _ := json.Marshal(release.Manifest{
		Project: "test", Environment: "production",
		Spec: json.RawMessage("{}"), ExpiresAt: time.Now().Add(time.Hour).UTC(),
	})
	if err := os.WriteFile(in, data, 0600); err != nil {
		t.Fatal(err)
	}
	signArgs := []string{"sign", "-private", priv, "-manifest", in, "-out", out}
	if err := run(signArgs); err != nil {
		t.Fatal(err)
	}
	if err := run(signArgs); err == nil {
		t.Fatal("overwrote signed file")
	}
	bundle, err := os.ReadFile(out)
	if err != nil {
		t.Fatal(err)
	}
	keyFile, err := os.ReadFile(pub)
	if err != nil {
		t.Fatal(err)
	}
	key, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(keyFile)))
	if err != nil {
		t.Fatal(err)
	}
	var envelope release.Envelope
	if err := json.Unmarshal(bundle, &envelope); err != nil {
		t.Fatal(err)
	}
	if _, err := release.Verify(envelope, ed25519.PublicKey(key), time.Now()); err != nil {
		t.Fatal(err)
	}
}
