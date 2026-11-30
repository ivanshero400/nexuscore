package server

import (
	"encoding/json"
	"net/http/httptest"
	"testing"
)

func TestGuideCatalog(t *testing.T) {
	api := &API{}
	topics := []string{"index", "first-run", "auth", "schemas", "permissions", "releases", "functions", "metrics"}
	for _, topic := range topics {
		req := httptest.NewRequest("GET", "/v1/guides/"+topic, nil)
		req.SetPathValue("topic", topic)
		if _, err := api.guides(nil, req); err != nil {
			t.Errorf("topic %s: %v", topic, err)
		}
	}
	for key, g := range guidesByTopic {
		var requests []struct {
			Method     string `json:"method"`
			Path       string `json:"path"`
			Credential string `json:"credential"`
		}
		if g.Title == "" || len(g.Security) == 0 || json.Unmarshal(g.Requests, &requests) != nil || len(requests) == 0 {
			t.Fatalf("incomplete guide %s", key)
		}
		for _, req := range requests {
			if req.Method == "" || req.Path == "" || req.Path[0] != '/' || req.Credential == "" {
				t.Fatalf("incomplete request in guide %s", key)
			}
		}
		for _, next := range g.Related {
			if _, ok := guidesByTopic[next]; !ok {
				t.Fatalf("%s links to unknown topic %s", key, next)
			}
		}
	}
}
