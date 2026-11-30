package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"nexuscore/internal/files"
	"nexuscore/internal/store"
)

func TestAttachmentMirrorRoutes(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("requires disposable NEXUS_TEST_DATABASE_URL")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	p, key, _, err := db.Create(ctx, "mirror-route-contract")
	if err != nil {
		t.Fatal(err)
	}
	var name string
	var saved []byte
	s3 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.Contains(r.URL.Path, "/nexuscore/"+p.ID+"/files/") || !strings.HasPrefix(r.Header.Get("Authorization"), "AWS4-HMAC-SHA256 ") {
			w.WriteHeader(403)
			return
		}
		if r.Method == "PUT" {
			saved, _ = io.ReadAll(r.Body)
			name = r.Header.Get("X-Amz-Meta-Nexus-Name")
			return
		}
		w.Header().Set("X-Amz-Meta-Nexus-Name", name)
		w.Write(saved)
	}))
	defer s3.Close()
	for k, v := range map[string]string{"NEXUS_S3_ENDPOINT": s3.URL, "NEXUS_S3_LOCAL_TEST": "true", "NEXUS_S3_BUCKET": "example-bucket", "NEXUS_S3_REGION": "us-east-1", "NEXUS_S3_ACCESS_KEY_ID": "test", "NEXUS_S3_SECRET_ACCESS_KEY": "test"} {
		t.Setenv(k, v)
	}
	api := (&API{DB: db}).Handler()
	call := func(method, path, key string, payload []byte) *httptest.ResponseRecorder {
		r := httptest.NewRequest(method, "/v1/projects/"+p.ID+path, bytes.NewReader(payload))
		r.Header.Set("Authorization", "Bearer "+key)
		w := httptest.NewRecorder()
		api.ServeHTTP(w, r)
		return w
	}
	data := []byte("attachment bytes")
	upload := call("POST", "/files?name=paper.bin", key, data)
	var m files.Metadata
	if upload.Code != 200 || json.Unmarshal(upload.Body.Bytes(), &m) != nil || m.ID == "" {
		t.Fatalf("upload %d", upload.Code)
	}
	base := "/files/" + m.ID
	reader, _, err := store.Issue(ctx, db.Control, p.ID, "reader")
	if err != nil {
		t.Fatal(err)
	}
	if call("POST", base+"/s3/mirror", reader, nil).Code != 403 {
		t.Fatal("reader allowed to incur mirror write")
	}
	for _, action := range []struct{ method, path string }{{"POST", base + "/s3/mirror"}, {"DELETE", base}, {"POST", base + "/s3/restore"}} {
		w := call(action.method, action.path, key, nil)
		if w.Code != 200 {
			t.Fatalf("%s %s: %d %s", action.method, action.path, w.Code, w.Body.String())
		}
	}
	restored := call("GET", base, reader, nil)
	if restored.Code != 200 || !bytes.Equal(restored.Body.Bytes(), data) {
		t.Fatal("restored bytes differ")
	}
}
