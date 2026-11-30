package files

import (
	"bytes"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestUntrustedAttachmentNamesAndSizes(t *testing.T) {
	for _, name := range []string{"../data", ".hidden", "other/dir", "a\\b", "a\r\nheader", "bad..name", "a:b", strings.Repeat("a", 97)} {
		if _, err := ReadUpload(name, strings.NewReader("data")); err != ErrName {
			t.Errorf("accepted name %q", name)
		}
	}
	for _, n := range []int{0, MaxFileBytes + 1} {
		if _, err := ReadUpload("blob.bin", bytes.NewReader(make([]byte, n))); err != ErrSize {
			t.Errorf("accepted length %d", n)
		}
	}
	if b, err := ReadUpload("v1-report_2.txt", bytes.NewReader(make([]byte, MaxFileBytes))); err != nil || len(b) != MaxFileBytes {
		t.Errorf("boundary failed: %v", err)
	}
}
func TestDownloadAndRoles(t *testing.T) {
	r := httptest.NewRecorder()
	d := Download{"avatar.html", []byte("<p>example</p>")}
	d.WriteHTTP(r)
	if r.Header().Get("Content-Type") != "application/octet-stream" || r.Header().Get("Content-Disposition") != "attachment; filename=avatar.html" || r.Header().Get("X-Content-Type-Options") != "nosniff" || r.Body.String() != "<p>example</p>" {
		t.Errorf("incorrect download headers/body")
	}
	if !Allowed("reader", "GET") || Allowed("reader", "POST") || Allowed("deploy", "GET") || Allowed("operation:check", "GET") || !Allowed("writer", "DELETE") {
		t.Error("unexpected attachment access")
	}
	if fileID("x", d.Content) != fileID("x", d.Content) || fileID("x", d.Content) == fileID("y", d.Content) {
		t.Error("upload retry identity")
	}
}
