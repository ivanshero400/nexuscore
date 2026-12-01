package release

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func sample() Manifest {
	return Manifest{
		Project: "store", Environment: "production", BaseVersion: 3, BaseDigest: strings.Repeat("b", 64),
		Spec:      json.RawMessage("{\"stock\":9007199254740993,\"tables\":[]}"),
		ExpiresAt: time.Date(2035, 4, 2, 0, 0, 0, 0, time.UTC),
	}
}

func TestSignedManifest(t *testing.T) {
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	m := sample()
	e, err := Sign(m, priv)
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(e)
	if err != nil {
		t.Fatal(err)
	}
	var decoded Envelope
	if err := json.Unmarshal(data, &decoded); err != nil {
		t.Fatal(err)
	}
	now := m.ExpiresAt.Add(-time.Minute)
	got, err := Verify(decoded, pub, now)
	if err != nil || got.Project != m.Project || !bytes.Equal(got.Spec, m.Spec) {
		t.Fatalf("valid release failed: %v", err)
	}
	if _, err := Verify(e, pub, m.ExpiresAt); err == nil {
		t.Fatal("accepted release at expiry")
	}
	other, _, _ := ed25519.GenerateKey(rand.Reader)
	if _, err := Verify(e, other, now); err == nil {
		t.Fatal("accepted another signer")
	}
	for _, change := range []func(*Envelope){
		func(e *Envelope) { e.Format += ".other" },
		func(e *Envelope) { e.SHA256 = strings.Repeat("0", 64) },
		func(e *Envelope) { e.Signature = base64.StdEncoding.EncodeToString(make([]byte, 64)) },
		func(e *Envelope) { e.Payload = base64.StdEncoding.EncodeToString([]byte("{}")) },
		func(e *Envelope) { e.Payload += "\n" },
	} {
		changed := e
		change(&changed)
		if _, err := Verify(changed, pub, now); err == nil {
			t.Fatal("accepted invalid envelope")
		}
	}
}

func TestStrictDecoding(t *testing.T) {
	valid, err := json.Marshal(sample())
	if err != nil {
		t.Fatal(err)
	}
	for _, s := range []string{
		strings.Replace(string(valid), "\"project\":", "\"project\":\"other\",\"project\":", 1),
		strings.Replace(string(valid), "\"project\":", "\"Project\":", 1),
		strings.Replace(string(valid), "\"project\":", "\"unexpected\":1,\"project\":", 1),
		strings.Replace(string(valid), "\"tables\":[]", "\"tables\":[],\"tables\":[]", 1),
		strings.Replace(string(valid), "\"base_version\":3", "\"base_version\":null", 1),
		strings.Replace(string(valid), "\"store\"", "\"\\udc57\"", 1),
		string(valid) + " {}",
	} {
		var m Manifest
		if err := json.Unmarshal([]byte(s), &m); err == nil {
			t.Fatalf("accepted invalid manifest: %s", s)
		}
	}
	var e Envelope
	if err := json.Unmarshal([]byte("{\"format\":\"x\",\"payload\":\"x\",\"Payload\":\"x\",\"sha256\":\"x\",\"signature\":\"x\"}"), &e); err == nil {
		t.Fatal("accepted ambiguous envelope")
	}
}

func TestCanonicalDigest(t *testing.T) {
	a, err := Digest(json.RawMessage("{\"b\":[2,1],\"a\":\"\\u0061\"}"))
	if err != nil {
		t.Fatal(err)
	}
	b, _ := Digest(map[string]any{"a": "a", "b": []int{2, 1}})
	if a != b {
		t.Fatal("equivalent JSON differs")
	}
	if _, err := Digest(json.RawMessage("{\"a\":1,\"\\u0061\":2}")); err == nil {
		t.Fatal("accepted duplicate escaped property")
	}
	if _, err := Digest(json.RawMessage("{\"a\":\"\\ud83d\\ude00\"}")); err != nil {
		t.Fatal(err)
	}
}

func TestBaseDigestBinding(t *testing.T) {
	m := sample()
	for _, digest := range []string{"", strings.Repeat("A", 64), strings.Repeat("0", 63), "wrong"} {
		m.BaseDigest = digest
		if err := m.validate(); err == nil {
			t.Fatal("accepted invalid digest")
		}
	}
	m.BaseVersion = 0
	m.BaseDigest = ""
	if err := m.validate(); err != nil {
		t.Fatal(err)
	}
}
func TestDigestExactAfterJSONBRoundTrip(t *testing.T) {
	for _, pair := range [][2]string{
		{"-0.000", "0"},
		{"901234567890123456789e-14", "9012345.67890123456789"},
		{"-123.456000e6", "-123456000"},
		{"1.25e-50", "0." + strings.Repeat("0", 49) + "125"},
	} {
		a, err := Digest(json.Number(pair[0]))
		if err != nil {
			t.Fatal(err)
		}
		b, err := Digest(json.Number(pair[1]))
		if err != nil {
			t.Fatal(err)
		}
		if a != b {
			t.Errorf("decimal digest differs: %v", pair)
		}
	}
	a, _ := Digest(json.Number("9007199254740993"))
	b, _ := Digest(json.Number("9007199254740992"))
	if a == b {
		t.Fatal("lost precision")
	}
}

func TestSignedFenceBinding(t *testing.T) {
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	m := sample()
	m.WriteFence = &FenceBinding{Generation: 7, FenceID: strings.Repeat("a", 32)}
	env, err := Sign(m, priv)
	if err != nil {
		t.Fatal(err)
	}
	got, err := Verify(env, pub, m.ExpiresAt.Add(-time.Minute))
	if err != nil || got.WriteFence == nil || *got.WriteFence != *m.WriteFence {
		t.Fatalf("signed fence changed on round trip: %v", err)
	}
	raw, err := json.Marshal(m)
	if err != nil {
		t.Fatal(err)
	}
	binding, _ := json.Marshal(m.WriteFence)
	for _, bad := range []string{"null", "{}", `{"generation":7}`,
		`{"generation":7,"generation":8,"fence_id":"` + m.WriteFence.FenceID + `"}`,
		`{"generation":0,"fence_id":"` + m.WriteFence.FenceID + `"}`,
		`{"generation":7,"fence_id":"bad"}`} {
		if err := json.Unmarshal(bytes.Replace(raw, binding, []byte(bad), 1), &Manifest{}); err == nil {
			t.Errorf("accepted invalid fence %s", bad)
		}
	}
}
