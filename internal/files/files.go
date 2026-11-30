// Package files manages immutable attachments inside an isolated project database.
package files

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"errors"
	"io"
	"mime"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const (
	MaxFileBytes    = 1 << 20
	MaxProjectBytes = 16 << 20
	MaxProjectFiles = 128
)

var (
	ErrName  = errors.New("invalid attachment name")
	ErrSize  = errors.New("attachment must contain between one byte and one MiB")
	ErrQuota = errors.New("project file quota exhausted")
	nameRE   = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$`)
	idRE     = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

type Metadata struct {
	ID      string    `json:"id"`
	Name    string    `json:"name"`
	Size    int       `json:"size"`
	Created time.Time `json:"created_at"`
}

type Download struct {
	Name    string
	Content []byte
}

func (d Download) WriteHTTP(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Disposition", mime.FormatMediaType("attachment", map[string]string{"filename": d.Name}))
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Content-Security-Policy", "sandbox; default-src 'none'")
	w.Header().Set("Cache-Control", "private, no-store")
	w.Header().Set("Content-Length", strconv.Itoa(len(d.Content)))
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(d.Content)
}

func Allowed(role, method string) bool {
	switch role {
	case "reader":
		return method == "GET" || method == "HEAD"
	case "writer", "editor":
		return method == "GET" || method == "HEAD" || method == "POST" || method == "DELETE"
	default:
		return false
	}
}

func ReadUpload(name string, r io.Reader) ([]byte, error) {
	if !nameRE.MatchString(name) || strings.Contains(name, "..") {
		return nil, ErrName
	}
	b, err := io.ReadAll(io.LimitReader(r, MaxFileBytes+1))
	if err != nil {
		return nil, err
	}
	if len(b) == 0 || len(b) > MaxFileBytes {
		return nil, ErrSize
	}
	return b, nil
}

func fileID(name string, content []byte) string {
	h := sha256.New()
	h.Write([]byte(name))
	h.Write([]byte{0})
	h.Write(content)
	return hex.EncodeToString(h.Sum(nil))
}

// LockCapacity serializes transactions that reserve attachment space in a project.
// Acquire it before taking a table lock on nexus.files.
func LockCapacity(ctx context.Context, t *sql.Tx) error {
	_, err := t.ExecContext(ctx, "SELECT pg_advisory_xact_lock(6819342210)")
	return err
}

func Put(ctx context.Context, t *sql.Tx, name string, b []byte) (Metadata, error) {
	var m Metadata
	if !nameRE.MatchString(name) || strings.Contains(name, "..") {
		return m, ErrName
	}
	if len(b) == 0 || len(b) > MaxFileBytes {
		return m, ErrSize
	}
	if err := LockCapacity(ctx, t); err != nil {
		return m, err
	}
	id := fileID(name, b)
	err := t.QueryRowContext(ctx, "SELECT id,name,size,created_at FROM nexus.files WHERE id=$1", id).Scan(&m.ID, &m.Name, &m.Size, &m.Created)
	if err == nil {
		return m, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return m, err
	}
	var count, used int64
	if err = t.QueryRowContext(ctx, "SELECT count(*),coalesce(sum(size),0) FROM nexus.files").Scan(&count, &used); err != nil {
		return m, err
	}
	if count >= MaxProjectFiles || used+int64(len(b)) > MaxProjectBytes {
		return m, ErrQuota
	}
	err = t.QueryRowContext(ctx, "INSERT INTO nexus.files(id,name,content) VALUES ($1,$2,$3) RETURNING id,name,size,created_at", id, name, b).Scan(&m.ID, &m.Name, &m.Size, &m.Created)
	if err == nil {
		_, err = t.ExecContext(ctx, "INSERT INTO nexus.audit(event) VALUES ('file.upload')")
	}
	return m, err
}

func List(ctx context.Context, t *sql.Tx) ([]Metadata, error) {
	rows, err := t.QueryContext(ctx, "SELECT id,name,size,created_at FROM nexus.files ORDER BY created_at DESC,id LIMIT 128")
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := []Metadata{}
	for rows.Next() {
		var m Metadata
		if err = rows.Scan(&m.ID, &m.Name, &m.Size, &m.Created); err != nil {
			return nil, err
		}
		out = append(out, m)
	}
	return out, rows.Err()
}

func Get(ctx context.Context, t *sql.Tx, id string) (Download, error) {
	var d Download
	if !idRE.MatchString(id) {
		return d, sql.ErrNoRows
	}
	err := t.QueryRowContext(ctx, "SELECT name,content FROM nexus.files WHERE id=$1", id).Scan(&d.Name, &d.Content)
	return d, err
}

func Delete(ctx context.Context, t *sql.Tx, id string) error {
	if !idRE.MatchString(id) {
		return sql.ErrNoRows
	}
	res, err := t.ExecContext(ctx, "DELETE FROM nexus.files WHERE id=$1", id)
	if err != nil {
		return err
	}
	n, err := res.RowsAffected()
	if err != nil {
		return err
	}
	if n == 0 {
		return sql.ErrNoRows
	}
	_, err = t.ExecContext(ctx, "INSERT INTO nexus.audit(event) VALUES ('file.delete')")
	return err
}
