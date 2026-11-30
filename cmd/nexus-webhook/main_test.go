package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"testing"
)

func TestSendSignedEvent(t *testing.T) {
	secret := bytes.Repeat([]byte("s"), 32)
	job := delivery{ID: "one", Payload: []byte(`{"amount":2}`)}
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		h := hmac.New(sha256.New, secret)
		h.Write([]byte(r.Header.Get("Nexus-Timestamp") + ".one."))
		h.Write(body)
		if r.Header.Get("Authorization") != "" || r.Header.Get("Nexus-Delivery-ID") != "one" || r.Header.Get("Nexus-Signature") != "v1="+hex.EncodeToString(h.Sum(nil)) || !bytes.Equal(body, job.Payload) {
			t.Error("signature, body or headers incorrect")
		}
		w.WriteHeader(204)
	}))
	defer s.Close()
	target, _ := endpoint(s.URL, true)
	worker := worker{key: secret, webhook: s.URL, destination: deliveryClient(target, true)}
	if !worker.deliver(context.Background(), job) {
		t.Fatal("local signed delivery")
	}
	worker.destination = deliveryClient(target, false)
	if worker.deliver(context.Background(), job) {
		t.Fatal("private endpoint accepted without local opt-in")
	}
}

func TestEndpointBoundaries(t *testing.T) {
	for _, addr := range []string{"127.0.0.1", "169.254.169.254", "::1", "fe80::1", "fc00::1", "10.0.0.1", "100.64.0.1", "::ffff:127.0.0.1", "2001:db8::1"} {
		if public(netip.MustParseAddr(addr)) {
			t.Errorf("accepted nonpublic address: %s", addr)
		}
	}
	if !public(netip.MustParseAddr("93.184.216.34")) {
		t.Error("public address rejected")
	}
	for _, raw := range []string{"http://127.0.0.1", "ftp://example.org", "https://user@remote.example"} {
		if _, err := endpoint(raw, false); err == nil {
			t.Errorf("accepted %s", raw)
		}
	}
}
