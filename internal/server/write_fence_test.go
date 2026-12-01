package server

import (
	"net/http/httptest"
	"strings"
	"testing"
)

func TestWriteFenceRequest(t *testing.T) {
	const template = `{"active":true,"expected_generation":0,"definition_version":1,"definition_digest":"%digest%"}`
	base := strings.ReplaceAll(template, "%digest%", strings.Repeat("a", 64))
	decode := func(body string) error {
		return strict(httptest.NewRequest("PUT", "/write-fence", strings.NewReader(body)), &writeFenceRequest{})
	}
	if err := decode(base); err != nil {
		t.Fatal("acquisition at generation zero must decode")
	}
	release := strings.Replace(base, `"active":true`, `"active":false,"fence_id":"`+strings.Repeat("a", 32)+`"`, 1)
	if err := decode(release); err != nil {
		t.Fatal("release with a valid activation ID must decode")
	}
	for _, test := range []struct{ name, old, replacement string }{
		{"missing flag", `"active":true,`, ""},
		{"missing generation", `"expected_generation":0,`, ""},
		{"null flag", "true", "null"},
		{"duplicate flag", `"active":true`, `"active":false,"active":true`},
		{"release without ID", `"active":true`, `"active":false`},
		{"release with invalid ID", `"active":true`, `"active":false,"fence_id":"invalid"`},
		{"acquire with ID", `"active":true`, `"active":true,"fence_id":"` + strings.Repeat("a", 32) + `"`},
		{"unknown key", "}", `,"role":"editor"}`},
		{"ambiguous key", `"active"`, `"Active"`},
		{"negative generation", `"expected_generation":0`, `"expected_generation":-1`},
		{"fractional generation", `"expected_generation":0`, `"expected_generation":0.5`},
		{"out of range generation", `"expected_generation":0`, `"expected_generation":9223372036854775808`},
		{"invalid version", `"definition_version":1`, `"definition_version":0`},
		{"uppercase digest", strings.Repeat("a", 64), strings.Repeat("A", 64)},
		{"short digest", strings.Repeat("a", 64), strings.Repeat("a", 63)},
		{"trailing JSON", "}", "}{\"active\":true}"},
	} {
		t.Run(test.name, func(t *testing.T) {
			if err := decode(strings.Replace(base, test.old, test.replacement, 1)); err == nil {
				t.Error("ambiguous or malformed transition accepted")
			}
		})
	}
}
