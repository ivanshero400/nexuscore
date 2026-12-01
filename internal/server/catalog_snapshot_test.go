package server

import (
	"bytes"
	"encoding/json"
	"errors"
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
	meta := catalogMetadata{"nexuscore.catalog-scope.v1", "project", "books", 1, "digest", []string{"id", "title"}}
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
