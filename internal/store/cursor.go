package store

import (
	"crypto/hmac"
	"crypto/sha256"
)

// CursorKey derives a dedicated AES key for opaque query cursors in a project.
func (s *Store) CursorKey(id string) []byte {
	mac := hmac.New(sha256.New, s.seed)
	mac.Write([]byte("nexus-query-cursor.v1/" + id))
	return mac.Sum(nil)
}
