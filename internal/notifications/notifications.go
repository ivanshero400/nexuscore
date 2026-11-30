// Package notifications stores per-user project inboxes and transactionally queues delivery.
package notifications

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"regexp"
	"strings"
	"time"
	"unicode"

	"nexuscore/internal/jobs"
)

var (
	ErrInput    = errors.New("invalid notification")
	ErrConflict = errors.New("changed notification idempotency input")
	ErrQuota    = errors.New("inbox quota exceeded")
	ErrEmail    = errors.New("recipient has no delivery email")
	uuid        = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	idem        = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,128}$`)
)

type Request struct {
	User  string `json:"user_id"`
	Title string `json:"title"`
	Body  string `json:"body"`
	Email bool   `json:"email,omitempty"`
}
type Notice struct {
	ID      string     `json:"id"`
	Title   string     `json:"title"`
	Body    string     `json:"body"`
	Created time.Time  `json:"created_at"`
	Read    *time.Time `json:"read_at"`
}
type Page struct {
	Items []Notice `json:"items"`
	Next  string   `json:"next_cursor,omitempty"`
}

func ValidText(title, body string) bool {
	if strings.TrimSpace(title) == "" || len(title) > 160 || strings.TrimSpace(body) == "" || len(body) > 4096 {
		return false
	}
	for _, r := range title {
		if unicode.IsControl(r) {
			return false
		}
	}
	for _, r := range body {
		if unicode.IsControl(r) && r != '\r' && r != '\n' && r != '\t' {
			return false
		}
	}
	return true
}
func ValidID(id string) bool { return uuid.MatchString(id) }

func Send(ctx context.Context, t *sql.Tx, actor, key string, in Request) (Notice, error) {
	var n Notice
	if !uuid.MatchString(in.User) || !idem.MatchString(key) || !ValidText(in.Title, in.Body) {
		return n, ErrInput
	}
	data, _ := json.Marshal(in)
	sum := sha256.Sum256(data)
	digest := hex.EncodeToString(sum[:])
	if _, err := t.ExecContext(ctx, "SELECT pg_advisory_xact_lock(6819342212)"); err != nil {
		return n, err
	}
	if _, err := t.ExecContext(ctx, "DELETE FROM nexus.notifications WHERE created_at<now()-interval '30 days'"); err != nil {
		return n, err
	}
	var prior string
	err := t.QueryRowContext(ctx, "SELECT id,title,body,created_at,read_at,digest FROM nexus.notifications WHERE actor=$1 AND idem=$2", actor, key).Scan(&n.ID, &n.Title, &n.Body, &n.Created, &n.Read, &prior)
	if err == nil {
		if prior != digest {
			return n, ErrConflict
		}
		return n, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return n, err
	}
	var email sql.NullString
	if err = t.QueryRowContext(ctx, "SELECT email FROM nexus.auth_users WHERE id=$1", in.User).Scan(&email); err != nil {
		return n, err
	}
	if in.Email && !email.Valid {
		return n, ErrEmail
	}
	var total, personal int
	if err = t.QueryRowContext(ctx, "SELECT count(*),count(*) FILTER(WHERE recipient=$1) FROM nexus.notifications", in.User).Scan(&total, &personal); err != nil {
		return n, err
	}
	if total >= 2048 || personal >= 200 {
		return n, ErrQuota
	}
	err = t.QueryRowContext(ctx, `INSERT INTO nexus.notifications(recipient,title,body,actor,idem,digest) VALUES($1,$2,$3,$4,$5,$6)
	 RETURNING id,title,body,created_at,read_at`, in.User, in.Title, in.Body, actor, key, digest).Scan(&n.ID, &n.Title, &n.Body, &n.Created, &n.Read)
	if err != nil {
		return n, err
	}
	if in.Email {
		_, err = jobs.Add(ctx, t, "notification_email", n.ID, jobs.Enqueue{Channel: "notification_email", Payload: map[string]any{"notice_id": n.ID, "to": email.String, "title": n.Title, "body": n.Body}})
		if err != nil {
			return n, err
		}
	}
	_, err = t.ExecContext(ctx, "INSERT INTO nexus.audit(event) VALUES('notification.sent')")
	return n, err
}
func Inbox(ctx context.Context, t *sql.Tx, user, cursor string, limit int) (Page, error) {
	p := Page{Items: []Notice{}}
	if !uuid.MatchString(user) || cursor != "" && !uuid.MatchString(cursor) || limit < 1 || limit > 50 {
		return p, ErrInput
	}
	args := []any{user, limit + 1}
	query := "SELECT id,title,body,created_at,read_at FROM nexus.notifications WHERE recipient=$1 AND created_at>=now()-interval '30 days'"
	if cursor != "" {
		query += " AND (created_at,id)<(SELECT created_at,id FROM nexus.notifications WHERE recipient=$1 AND id=$3)"
		args = append(args, cursor)
	}
	rows, err := t.QueryContext(ctx, query+" ORDER BY created_at DESC,id DESC LIMIT $2", args...)
	if err != nil {
		return p, err
	}
	defer rows.Close()
	for rows.Next() {
		var n Notice
		if err = rows.Scan(&n.ID, &n.Title, &n.Body, &n.Created, &n.Read); err != nil {
			return p, err
		}
		p.Items = append(p.Items, n)
	}
	if len(p.Items) > limit {
		p.Items = p.Items[:limit]
		p.Next = p.Items[limit-1].ID
	}
	return p, rows.Err()
}
func Mark(ctx context.Context, t *sql.Tx, user, id string) (Notice, error) {
	var n Notice
	if !uuid.MatchString(id) || !uuid.MatchString(user) {
		return n, sql.ErrNoRows
	}
	err := t.QueryRowContext(ctx, `UPDATE nexus.notifications SET read_at=COALESCE(read_at,now()) WHERE recipient=$1 AND id=$2 AND created_at>=now()-interval '30 days'
		RETURNING id,title,body,created_at,read_at`, user, id).Scan(&n.ID, &n.Title, &n.Body, &n.Created, &n.Read)
	return n, err
}
