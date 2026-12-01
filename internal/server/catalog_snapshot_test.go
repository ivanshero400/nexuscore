package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"net/url"
	"strings"
	"testing"

	"nexuscore/internal/engine"
)

func TestCatalogDefinitionUsesKnownSemantics(t *testing.T) {
	const src = `{"resources":[{"name":"books","fields":[{"name":"title","type":"text"}]}],"policies":{"seller":{"books":{"methods":["GET","PATCH"],"fields":["title"]}}}}`
	_, err := catalogDefinition([]byte(src))
	if err != nil {
		t.Fatal(err)
	}
	raw := []byte(strings.Replace(src, `"fields":["title"]`, `"fields":["title"],"additional_condition":true`, 1))
	if _, err := catalogDefinition(raw); !errors.Is(err, unsupportedCatalogPolicy) {
		t.Fatal("a grant with an unknown rule must refuse export")
	}
}

func TestEncodeCatalogCountsWireBytes(t *testing.T) {
	meta := catalogMetadata{Format: "nexuscore.catalog-scope.v1", Project: "project", Resource: "books", Version: 1, Digest: "digest", Fields: []string{"id", "title"}}
	stub := []byte(`[{"id":"id","title":""}]`)
	base, err := encodeCatalog(meta, stub)
	if err != nil || !json.Valid(base) {
		t.Fatalf("invalid sample response: %v", err)
	}
	var sample struct {
		Rows []struct{ Title string }
	}
	if err := json.Unmarshal(base, &sample); err != nil || len(sample.Rows) != 1 {
		t.Fatal("rows missing from payload")
	}
	pad := bytes.Repeat([]byte{'<'}, engine.MaxCatalogBytes-len(base))
	data := bytes.Replace(stub, []byte(`""`), append(append([]byte{'"'}, pad...), '"'), 1)
	boundary, err := encodeCatalog(meta, data)
	if err != nil || len(boundary) != engine.MaxCatalogBytes || !json.Valid(boundary) {
		t.Fatalf("exact byte limit rejected: %v", err)
	}
	if result, err := encodeCatalog(meta, append(data, ' ')); !errors.Is(err, engine.ErrCatalogSnapshotLimit) || result != nil {
		t.Fatal("oversized wire response must not return a partial catalog")
	}
}

func TestSnapshotFenceSelector(t *testing.T) {
	const id = "0123456789abcdef0123456789abcdef"
	fence, err := snapshotFence(&url.URL{})
	if err != nil || fence != nil {
		t.Fatal("unguarded snapshot must stay compatible")
	}
	query := "fence_generation=7&fence_id=" + id
	fence, err = snapshotFence(&url.URL{RawQuery: query})
	if err != nil || fence == nil || fence.Generation != 7 || fence.ID != id {
		t.Fatal("valid fence selection failed")
	}
	for _, raw := range []string{"", "fence_generation=7", "fence_id=" + id, query + "&extra=1",
		query + "&fence_id=" + id, "fence_generation=07&fence_id=" + id, "fence_generation=0&fence_id=" + id,
		"fence_generation=9223372036854775808&fence_id=" + id, query + "z"} {
		if _, err := snapshotFence(&url.URL{RawQuery: raw, ForceQuery: true}); err == nil {
			t.Fatal("accepted invalid query", raw)
		}
	}
}
