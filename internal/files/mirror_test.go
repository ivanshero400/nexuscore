package files

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func signedWith(r *http.Request, body []byte, secret string) bool {
	// Independently recompute the SigV4 canonical request for the literal safe
	// ASCII paths used by the adapter. This exercises the on-wire signed headers.
	auth := r.Header.Get("Authorization")
	parts := strings.Split(strings.TrimPrefix(auth, "AWS4-HMAC-SHA256 "), ", ")
	if len(parts) != 3 {
		return false
	}
	c := strings.Split(strings.TrimPrefix(parts[0], "Credential="), "/")
	names := strings.TrimPrefix(parts[1], "SignedHeaders=")
	if len(c) != 5 || c[0] != "local-access" || c[2] != "us-east-1" || c[3] != "s3" || c[4] != "aws4_request" {
		return false
	}
	var headers strings.Builder
	for _, name := range strings.Split(names, ";") {
		val := r.Header.Get(name)
		switch name {
		case "host":
			val = r.Host
		case "content-length":
			if val == "" {
				return false
			}
		}
		headers.WriteString(name + ":" + strings.TrimSpace(val) + "\n")
	}
	hash := func(b []byte) string { x := sha256.Sum256(b); return hex.EncodeToString(x[:]) }
	bodyHash := hash(body)
	if bodyHash != r.Header.Get("X-Amz-Content-Sha256") {
		return false
	}
	canonical := strings.Join([]string{r.Method, r.URL.EscapedPath(), "", headers.String(), names, bodyHash}, "\n")
	sign := func(key []byte, data string) []byte {
		h := hmac.New(sha256.New, key)
		h.Write([]byte(data))
		return h.Sum(nil)
	}
	key := []byte("AWS4" + secret)
	for _, v := range c[1:] {
		key = sign(key, v)
	}
	message := "AWS4-HMAC-SHA256\n" + r.Header.Get("X-Amz-Date") + "\n" + strings.Join(c[1:], "/") + "\n" + hash([]byte(canonical))
	expected := "Signature=" + hex.EncodeToString(sign(key, message))
	return hmac.Equal([]byte(expected), []byte(parts[2]))
}

func TestSignedMirrorAndIntegrity(t *testing.T) {
	project := "1234567890abcdef12345678"
	d := Download{"receipt.pdf", []byte("private contents")}
	id := fileID(d.Name, d.Content)
	var stored []byte
	var name string
	bucket := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		b, _ := io.ReadAll(r.Body)
		if !signedWith(r, b, "local-secret") {
			t.Errorf("invalid %s AWS signature", r.Method)
			w.WriteHeader(403)
			return
		}
		if r.URL.Path != "/private-bucket/nexuscore/"+project+"/files/"+id {
			w.WriteHeader(404)
			return
		}
		switch r.Method {
		case "PUT":
			if r.Header.Get("If-None-Match") != "*" || r.Header.Get("X-Amz-Acl") != "" {
				t.Error("incorrect mirror preconditions")
			}
			if stored != nil {
				w.WriteHeader(412)
				return
			}
			stored = b
			name = r.Header.Get("X-Amz-Meta-Nexus-Name")
		case "GET":
			w.Header().Set("X-Amz-Meta-Nexus-Name", name)
			w.Write(stored)
		default:
			w.WriteHeader(405)
		}
	}))
	defer bucket.Close()
	t.Setenv("NEXUS_S3_ENDPOINT", bucket.URL)
	t.Setenv("NEXUS_S3_LOCAL_TEST", "true")
	t.Setenv("NEXUS_S3_BUCKET", "private-bucket")
	t.Setenv("NEXUS_S3_REGION", "us-east-1")
	t.Setenv("NEXUS_S3_ACCESS_KEY_ID", "local-access")
	t.Setenv("NEXUS_S3_SECRET_ACCESS_KEY", "local-secret")
	m, err := ConfiguredMirror()
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	for i := 0; i < 2; i++ {
		if err = m.Store(ctx, project, id, d); err != nil {
			t.Fatalf("mirror write: %v", err)
		}
	}
	got, err := m.Restore(ctx, project, id)
	if err != nil || got.Name != d.Name || !bytes.Equal(got.Content, d.Content) {
		t.Fatal("object restore failed")
	}
	if _, err = m.Restore(ctx, "aaaaaaaaaaaaaaaaaaaaaaaa", id); err != ErrMirrorMissing {
		t.Fatalf("cross-project lookup: %v", err)
	}
	stored = []byte("changed")
	if _, err = m.Restore(ctx, project, id); err != ErrMirrorIntegrity {
		t.Fatalf("changed object accepted: %v", err)
	}
	t.Setenv("NEXUS_S3_LOCAL_TEST", "")
	if _, err = ConfiguredMirror(); err != ErrMirrorConfig {
		t.Fatal("cleartext mirror accepted without loopback opt-in")
	}
}
