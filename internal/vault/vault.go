// Package vault stores authenticated, encrypted project credentials in the
// control database. Only trusted backend adapters can resolve plaintext.
package vault

import (
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/hmac"
	"crypto/sha256"
	"database/sql"
	_ "embed"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

//go:embed migration.sql
var MigrationSQL string
var ErrMasterKey = errors.New("the vault requires the original private master key")
var errKeyPath = fmt.Errorf("master key file is unreadable: %w", ErrMasterKey)
var errKeyMode = fmt.Errorf("master key file permissions are invalid: %w", ErrMasterKey)
var errKeyFormat = fmt.Errorf("master key format is invalid: %w", ErrMasterKey)

// StartupMessage returns only controlled diagnostic text, never file contents,
// filesystem paths, driver details, or connection values.
func StartupMessage(err error) string {
	switch {
	case errors.Is(err, errKeyPath):
		return "cannot read NEXUS_VAULT_KEY_FILE; check the mounted file and the core process user's read permission"
	case errors.Is(err, errKeyMode):
		return "NEXUS_VAULT_KEY_FILE must be a regular file with private permissions (0400 or 0600)"
	case errors.Is(err, errKeyFormat):
		return "NEXUS_VAULT_KEY_FILE must contain a 32-byte key encoded as 64 hexadecimal characters"
	case errors.Is(err, ErrMasterKey):
		return "the control database is pinned to a different or missing master key; restore the original NEXUS_VAULT_KEY_FILE"
	default:
		return "verify control database connectivity and permissions to install the vault schema"
	}
}

var ErrUnavailable = errors.New("vault is unavailable")
var ErrInvalid = errors.New("invalid vault entry")
var ErrIntegrity = errors.New("vault entry failed authentication")
var namePattern = regexp.MustCompile(`^[A-Z][A-Z0-9_]{0,79}$`)
var projectPattern = regexp.MustCompile(`^[0-9a-f]{24}$`)

type Vault struct {
	db   *sql.DB
	aead cipher.AEAD
}
type Metadata struct {
	Name     string    `json:"name"`
	Revision int64     `json:"revision"`
	Updated  time.Time `json:"updated_at"`
}

func loadKey(path string) ([]byte, error) {
	st, err := os.Lstat(path)
	if err != nil {
		return nil, errKeyPath
	}
	if !st.Mode().IsRegular() || st.Mode().Perm()&0077 != 0 {
		return nil, errKeyMode
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, errKeyPath
	}
	defer f.Close()
	opened, err := f.Stat()
	if err != nil || !os.SameFile(st, opened) {
		return nil, errKeyPath
	}
	if opened.Size() > 80 {
		return nil, errKeyFormat
	}
	raw, err := io.ReadAll(io.LimitReader(f, 81))
	if err != nil {
		return nil, errKeyPath
	}
	key, err := hex.DecodeString(strings.TrimSpace(string(raw)))
	if err != nil || len(key) != 32 {
		return nil, errKeyFormat
	}
	return key, nil
}
func Open(ctx context.Context, db *sql.DB, path string) (*Vault, error) {
	var key []byte
	var err error
	if path != "" {
		if key, err = loadKey(path); err != nil {
			return nil, err
		}
	}
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock(1843297812)"); err != nil {
		return nil, err
	}
	if _, err = tx.ExecContext(ctx, MigrationSQL); err != nil {
		return nil, err
	}
	if path == "" {
		var pinned bool
		if err = tx.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM nexus_control.vault_key)").Scan(&pinned); err != nil {
			return nil, err
		}
		if pinned {
			return nil, ErrMasterKey
		}
		return nil, tx.Commit()
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, ErrMasterKey
	}
	aead, err := cipher.NewGCMWithRandomNonce(block)
	if err != nil {
		return nil, ErrMasterKey
	}
	h := hmac.New(sha256.New, key)
	h.Write([]byte("NexusCore/vault/key-check/v1"))
	verifier := h.Sum(nil)
	if _, err = tx.ExecContext(ctx, "INSERT INTO nexus_control.vault_key(singleton,verifier) VALUES(true,$1) ON CONFLICT DO NOTHING", verifier); err != nil {
		return nil, err
	}
	var pinned []byte
	if err = tx.QueryRowContext(ctx, "SELECT verifier FROM nexus_control.vault_key WHERE singleton").Scan(&pinned); err != nil {
		return nil, err
	}
	if !hmac.Equal(pinned, verifier) {
		return nil, ErrMasterKey
	}
	if err = tx.Commit(); err != nil {
		return nil, err
	}
	return &Vault{db: db, aead: aead}, nil
}
func aad(project, name string, revision int64) []byte {
	return []byte("NexusCore/vault/v1\x00" + project + "\x00" + name + "\x00" + strconv.FormatInt(revision, 10))
}
func check(project, name string) bool {
	return projectPattern.MatchString(project) && namePattern.MatchString(name)
}
func (v *Vault) Lookup(ctx context.Context, project, name string) (string, bool, error) {
	if v == nil {
		return "", false, ErrUnavailable
	}
	if !check(project, name) {
		return "", false, ErrInvalid
	}
	var revision int64
	var ciphertext []byte
	err := v.db.QueryRowContext(ctx, "SELECT revision,ciphertext FROM nexus_control.project_secrets WHERE project=$1 AND name=$2", project, name).Scan(&revision, &ciphertext)
	if errors.Is(err, sql.ErrNoRows) {
		return "", false, nil
	}
	if err != nil {
		return "", false, err
	}
	if len(ciphertext) < v.aead.Overhead() {
		return "", false, ErrIntegrity
	}
	plain, err := v.aead.Open(nil, nil, ciphertext, aad(project, name, revision))
	if err != nil {
		return "", false, ErrIntegrity
	}
	return string(plain), true, nil
}
func (v *Vault) List(ctx context.Context, project string) ([]Metadata, error) {
	if v == nil {
		return nil, ErrUnavailable
	}
	if !projectPattern.MatchString(project) {
		return nil, ErrInvalid
	}
	rows, err := v.db.QueryContext(ctx, "SELECT name,revision,updated_at FROM nexus_control.project_secrets WHERE project=$1 ORDER BY name", project)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := make([]Metadata, 0)
	for rows.Next() {
		var m Metadata
		if err = rows.Scan(&m.Name, &m.Revision, &m.Updated); err != nil {
			return nil, err
		}
		out = append(out, m)
	}
	return out, rows.Err()
}
func (v *Vault) Put(ctx context.Context, project, name, value, actor string) (Metadata, error) {
	m := Metadata{Name: name}
	if v == nil {
		return m, ErrUnavailable
	}
	if !check(project, name) || len(value) < 1 || len(value) > 16384 || actor == "" {
		return m, ErrInvalid
	}
	tx, err := v.db.BeginTx(ctx, nil)
	if err != nil {
		return m, err
	}
	defer tx.Rollback()
	// Lock the logical entry even when two writers create it simultaneously.
	if _, err = tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock(hashtextextended($1, 93))", project+"/"+name); err != nil {
		return m, err
	}
	if err = tx.QueryRowContext(ctx, "SELECT COALESCE(max(revision),0)+1 FROM nexus_control.project_secrets WHERE project=$1 AND name=$2", project, name).Scan(&m.Revision); err != nil {
		return m, err
	}
	ciphertext := v.aead.Seal(nil, nil, []byte(value), aad(project, name, m.Revision))
	err = tx.QueryRowContext(ctx, `INSERT INTO nexus_control.project_secrets(project,name,revision,ciphertext) VALUES($1,$2,$3,$4)
      ON CONFLICT(project,name) DO UPDATE SET revision=EXCLUDED.revision,ciphertext=EXCLUDED.ciphertext,updated_at=now() RETURNING updated_at`, project, name, m.Revision, ciphertext).Scan(&m.Updated)
	if err != nil {
		return m, err
	}
	if _, err = tx.ExecContext(ctx, "INSERT INTO nexus_control.secret_audit(project,name,action,actor) VALUES($1,$2,'set',$3)", project, name, actor); err != nil {
		return m, err
	}
	return m, tx.Commit()
}
func (v *Vault) Delete(ctx context.Context, project, name, actor string) (bool, error) {
	if v == nil {
		return false, ErrUnavailable
	}
	if !check(project, name) || actor == "" {
		return false, ErrInvalid
	}
	tx, err := v.db.BeginTx(ctx, nil)
	if err != nil {
		return false, err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock(hashtextextended($1, 93))", project+"/"+name); err != nil {
		return false, err
	}
	res, err := tx.ExecContext(ctx, "DELETE FROM nexus_control.project_secrets WHERE project=$1 AND name=$2", project, name)
	if err != nil {
		return false, err
	}
	n, err := res.RowsAffected()
	if err != nil {
		return false, err
	}
	if n > 0 {
		if _, err = tx.ExecContext(ctx, "INSERT INTO nexus_control.secret_audit(project,name,action,actor) VALUES($1,$2,'delete',$3)", project, name, actor); err != nil {
			return false, err
		}
	}
	return n == 1, tx.Commit()
}

// AllowedPaymentCredential enumerates adapter inputs currently writable over HTTP.
func AllowedPaymentCredential(name string) bool {
	switch name {
	case "PAYPAL_CLIENT_ID", "PAYPAL_CLIENT_SECRET", "STRIPE_KEY", "PAYPAL_WEBHOOK_ID", "STRIPE_WEBHOOK_SECRET":
		return true
	}
	return false
}
