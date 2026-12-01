package server

import (
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"slices"
	"strconv"

	"nexuscore/internal/engine"
	"nexuscore/internal/store"
)

type batchItem struct {
	Method   string         `json:"method"`
	Resource string         `json:"resource"`
	ID       string         `json:"id,omitempty"`
	Query    url.Values     `json:"query,omitempty"`
	Body     map[string]any `json:"body,omitempty"`
}

const maxBatchReceiptBytes = 8 << 20

var errBatchReceiptTooLarge = fail(413, "batch_receipt_too_large", "Select fewer fields or use a smaller batch.")

// Retain only the bounded JSON response for a keyed batch. Encode GET lists
// row by row so a wide list does not require a second complete encoded copy.
type batchReceiptBuffer []byte

func (dst *batchReceiptBuffer) appendValue(value any) error {
	if rows, ok := value.([]map[string]any); ok {
		*dst = append(*dst, '[')
		for i, row := range rows {
			if i != 0 {
				*dst = append(*dst, ',')
			}
			if err := dst.appendValue(row); err != nil {
				return err
			}
		}
		*dst = append(*dst, ']')
		if len(*dst) >= maxBatchReceiptBytes {
			return errBatchReceiptTooLarge
		}
		return nil
	}
	data, err := json.Marshal(value)
	if err != nil {
		return err
	}
	// One byte remains reserved for the closing bracket of the outer array.
	if len(data) > maxBatchReceiptBytes-1-len(*dst) {
		return errBatchReceiptTooLarge
	}
	*dst = append(*dst, data...)
	return nil
}

func (a *API) priorBatch(r *http.Request, tx *sql.Tx, c store.Credential, version int, key string, ops []batchItem) (string, json.RawMessage, error) {
	project := r.PathValue("id")
	// JSON map keys sort deterministically. Preserve number tokens because
	// record validation distinguishes integer syntax from decimal syntax.
	body, err := json.Marshal([]any{"nexuscore.batch.v1", project, c.Role, version, ops})
	if err != nil {
		return "", nil, err
	}
	digest := sha256.Sum256(body)
	signature := hex.EncodeToString(digest[:])
	ctx := r.Context()
	if err := lockMutationKey(ctx, tx, c.ID, key); err != nil {
		return "", nil, err
	}
	// The request may have waited behind another writer or a schema change.
	current, err := a.DB.Auth(ctx, project, bearer(r))
	if errors.Is(err, sql.ErrNoRows) || (err == nil && (current.ID != c.ID || current.Role != c.Role)) {
		return "", nil, forbidden
	}
	if err != nil {
		return "", nil, err
	}
	raw, err := mutationReceipt(ctx, tx, c.ID, key, signature)
	if err != nil || raw == nil {
		return signature, nil, err
	}
	var compact string
	if err := json.Unmarshal(raw, &compact); err != nil {
		return "", nil, err
	}
	return signature, json.RawMessage(compact), nil
}

func (a *API) batch(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "writer" && c.Role != "editor" && c.Role != "reader" {
		return nil, forbidden
	}
	var b struct {
		Ops []batchItem `json:"operations"`
	}
	if e := strict(r, &b); e != nil || len(b.Ops) < 1 || len(b.Ops) > 50 {
		return nil, invalid
	}
	key, err := optionalIdempotencyKey(r.Header)
	if err != nil {
		return nil, err
	}
	keyed := key != "" && slices.ContainsFunc(b.Ops, func(op batchItem) bool {
		return op.Method == "POST" || op.Method == "PATCH" || op.Method == "DELETE"
	})
	if keyed && c.Role == "reader" {
		return nil, forbidden
	}
	return a.transaction(r, false, func(t *sql.Tx, s state) (any, error) {
		var signature string
		var result batchReceiptBuffer
		if keyed {
			var prior json.RawMessage
			signature, prior, err = a.priorBatch(r, t, c, s.Version, key, b.Ops)
			if err != nil || prior != nil {
				return prior, err
			}
			result = append(result, '[')
		}
		out := make([]any, 0, len(b.Ops))
		write := false
		touched := map[string]bool{}
		for _, op := range b.Ops {
			switch op.Method {
			case "GET":
			case "POST", "DELETE", "PATCH":
				if c.Role == "reader" {
					return nil, forbidden
				}
				write = true
				touched[op.Resource] = true
			default:
				return nil, invalid
			}
			if op.Method == "POST" && op.ID != "" || (op.Method == "PATCH" || op.Method == "DELETE") && op.ID == "" {
				return nil, invalid
			}
			v, e := engine.Records(r.Context(), t, s.Spec.Spec, op.Resource, op.ID, op.Method, op.Query, op.Body, c.Role == "editor")
			if e != nil {
				return nil, e
			}
			if keyed {
				if len(result) > 1 {
					result = append(result, ',')
				}
				if err := result.appendValue(v); err != nil {
					return nil, err
				}
			} else {
				out = append(out, v)
			}
		}
		if write {
			if e := publish(r, t, s, touched); e != nil {
				return nil, e
			}
			if e := audit(r.Context(), t, "data.batch"); e != nil {
				return nil, e
			}
		}
		if keyed {
			result = append(result, ']')
			// PostgreSQL jsonb normalizes numeric spellings in arrays. Store
			// the compact response as text so retries return the original bytes.
			archived, err := json.Marshal(string(result))
			if err != nil {
				return nil, err
			}
			if err := storeMutationReceipt(r.Context(), t, c.ID, key, signature, archived); err != nil {
				return nil, err
			}
			return json.RawMessage(result), nil
		}
		return out, nil
	})
}
func (a *API) version(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" && c.Role != "deploy" {
		return nil, forbidden
	}
	v, e := strconv.Atoi(r.PathValue("version"))
	if e != nil || v < 1 {
		return nil, invalid
	}
	return a.transaction(r, false, func(t *sql.Tx, _ state) (any, error) {
		var spec json.RawMessage
		var hash string
		e := t.QueryRowContext(r.Context(), "SELECT spec,digest FROM nexus.versions WHERE version=$1", v).Scan(&spec, &hash)
		return obj{"version": v, "spec": spec, "digest": hash}, e
	})
}
func (a *API) rotateDeploy(_ http.ResponseWriter, r *http.Request) (any, error) {
	ctx := r.Context()
	tx, e := a.DB.Control.BeginTx(ctx, nil)
	if e != nil {
		return nil, e
	}
	defer tx.Rollback()
	id := r.PathValue("id")
	var exists bool
	if e = tx.QueryRowContext(ctx, "SELECT true FROM nexus_control.projects WHERE id=$1 AND status='active' FOR UPDATE", id).Scan(&exists); e != nil {
		return nil, e
	}
	if _, e = tx.ExecContext(ctx, "DELETE FROM nexus_control.keys WHERE role='deploy' AND project=$1", id); e != nil {
		return nil, e
	}
	key, kid, e := store.Issue(ctx, tx, id, "deploy")
	if e != nil {
		return nil, e
	}
	return obj{"id": kid, "deploy_key": key}, tx.Commit()
}
