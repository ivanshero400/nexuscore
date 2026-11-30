package server

import (
	_ "embed"
	"encoding/json"
	"net/http"
	"sort"
)

//go:embed guides.json
var guideJSON []byte

type guide struct {
	Title    string          `json:"title"`
	Setup    []string        `json:"setup,omitempty"`
	Security []string        `json:"security"`
	Requests json.RawMessage `json:"requests"`
	Related  []string        `json:"related"`
}

var guidesByTopic = func() map[string]guide {
	var guides map[string]guide
	if err := json.Unmarshal(guideJSON, &guides); err != nil {
		panic("invalid embedded guide catalog")
	}
	return guides
}()

func (a *API) guides(_ http.ResponseWriter, r *http.Request) (any, error) {
	topic := r.PathValue("topic")
	if topic == "index" {
		names := make([]string, 0, len(guidesByTopic))
		for name := range guidesByTopic {
			names = append(names, name)
		}
		sort.Strings(names)
		return obj{"format": "nexuscore.guide.v1", "topics": names, "template": "/v1/guides/{topic}"}, nil
	}
	v, ok := guidesByTopic[topic]
	if !ok {
		return nil, absent
	}
	return v, nil
}
