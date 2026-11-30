package server

import (
	"crypto/aes"
	"crypto/cipher"
	"database/sql"
	"encoding/base64"
	"encoding/binary"
	"net/http"
	"strings"
	"time"

	"nexuscore/internal/engine"
	"nexuscore/internal/release"
	"nexuscore/internal/store"
)

var badCursor = fail(400, "invalid_cursor", "Start a new query. The cursor expired or does not match this request, credential or schema.")

func cursorCipher(key []byte) (cipher.AEAD, error) {
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	return cipher.NewGCMWithRandomNonce(block)
}

func openCursor(c cipher.AEAD, raw, binding string, now time.Time) (string, error) {
	if len(raw) > 160 {
		return "", badCursor
	}
	b, err := base64.RawURLEncoding.Strict().DecodeString(raw)
	if err != nil || base64.RawURLEncoding.EncodeToString(b) != raw {
		return "", badCursor
	}
	payload, err := c.Open(nil, nil, b, []byte(binding))
	if err != nil || len(payload) != 44 || uint64(now.Unix()) >= binary.BigEndian.Uint64(payload[:8]) {
		return "", badCursor
	}
	return string(payload[8:]), nil
}

func (a *API) queryRecords(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" && c.Role != "reader" && c.Role != "writer" && c.Role != "user" && !strings.HasPrefix(c.Role, "role:") {
		return nil, forbidden
	}
	var q engine.Query
	if err := strict(r, &q); err != nil {
		return nil, err
	}
	raw := q.Cursor
	q.Cursor = ""
	if q.Limit == 0 {
		q.Limit = 25
	}
	project := r.PathValue("id")
	return a.transaction(r, false, func(tx *sql.Tx, s state) (any, error) {
		role, err := effectiveSessionRole(r.Context(), tx, s, c)
		if err != nil {
			return nil, err
		}
		if role == "session:" {
			return nil, forbidden
		}
		binding, err := release.Digest([]any{"query.v1", project, c.ID, role, s.Version, q})
		if err != nil {
			return nil, invalid
		}
		crypt, err := cursorCipher(a.DB.CursorKey(project))
		if err != nil {
			return nil, err
		}
		now := time.Now()
		var after string
		if raw != "" {
			after, err = openCursor(crypt, raw, binding, now)
			if err != nil {
				return nil, err
			}
		}
		page, anchor, err := engine.RelatedPage(r.Context(), tx, s.Spec.Spec, s.Spec.Policies, role, c.ID, q, after)
		if err != nil {
			return nil, err
		}
		if anchor != "" {
			payload := binary.BigEndian.AppendUint64(nil, uint64(now.Add(15*time.Minute).Unix()))
			payload = append(payload, anchor...)
			page.Next = base64.RawURLEncoding.EncodeToString(crypt.Seal(nil, nil, payload, []byte(binding)))
		}
		return page, nil
	})
}
