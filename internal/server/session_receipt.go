package server

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/url"
	"slices"
	"strings"

	"nexuscore/internal/engine"
)

type sessionReceipt struct {
	ID     string          `json:"id"`
	Result json.RawMessage `json:"result"`
}

// addSessionReceiptID amends the internal query when the caller omits the row
// identifier. Existing invalid or duplicate selections still fail validation.
func addSessionReceiptID(q url.Values) bool {
	fields := q["fields"]
	if len(fields) != 1 || slices.Contains(strings.Split(fields[0], ","), "id") {
		return false
	}
	q.Set("fields", fields[0]+",id")
	return true
}

func encodeSessionReceipt(result any, hiddenID bool) ([]byte, error) {
	row, ok := result.(map[string]any)
	if !ok {
		return nil, errors.New("record result required for session receipt")
	}
	id, ok := row["id"].(string)
	if !ok || id == "" {
		return nil, errors.New("missing record identifier for session receipt")
	}
	if hiddenID {
		delete(row, "id")
	}
	projection, err := json.Marshal(row)
	if err != nil {
		return nil, err
	}
	return json.Marshal(sessionReceipt{ID: id, Result: projection})
}

func replaySessionReceipt(ctx context.Context, tx *sql.Tx, spec engine.Spec, grant engine.Grant, user, resource, method string, raw json.RawMessage) (any, error) {
	var receipt sessionReceipt
	if err := json.Unmarshal(raw, &receipt); err != nil {
		return nil, err
	}
	if receipt.ID == "" || len(receipt.Result) == 0 {
		return nil, errors.New("incomplete session receipt")
	}
	if err := engine.CheckSessionReceipt(ctx, tx, spec, grant, user, resource, receipt.ID, method); err != nil {
		return nil, err
	}
	return receipt.Result, nil
}
