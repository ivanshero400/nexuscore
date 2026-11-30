// Package jobs implements a bounded, at-least-once task queue inside each project.
package jobs

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"regexp"
	"time"
)

const (
	MaxPayloadBytes = 32 << 10
	MaxJobs         = 1024
)

var (
	channelName = regexp.MustCompile(`^[a-z][a-z0-9_]{0,47}$`)
	idemKey     = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,128}$`)
	jobID       = regexp.MustCompile(`^[0-9a-f]{32}$`)
	leaseToken  = regexp.MustCompile(`^[0-9a-f]{64}$`)
	ErrInput    = errors.New("invalid job input")
	ErrQuota    = errors.New("project queue quota exhausted")
	ErrConflict = errors.New("job idempotency payload or lease conflict")
)

type Enqueue struct {
	Channel string         `json:"channel"`
	Payload map[string]any `json:"payload"`
	Delay   int            `json:"delay_seconds,omitempty"`
}
type Status struct {
	ID        string    `json:"id"`
	Channel   string    `json:"channel"`
	State     string    `json:"status"`
	Attempts  int       `json:"attempts"`
	Available time.Time `json:"available_at"`
}

type Delivery struct {
	Status
	Payload json.RawMessage `json:"payload"`
	Lease   string          `json:"lease"`
	Until   time.Time       `json:"lease_until"`
}

func SystemChannel(name string) bool { return name == "notification_email" || name == "payment_events" }
func ValidChannel(name string) bool  { return channelName.MatchString(name) }
func randomHex(n int) (string, error) {
	b := make([]byte, n)
	_, err := rand.Read(b)
	return hex.EncodeToString(b), err
}
func checksum(b []byte) string { x := sha256.Sum256(b); return hex.EncodeToString(x[:]) }

func Add(ctx context.Context, tx *sql.Tx, actor, key string, job Enqueue) (Status, error) {
	var out Status
	if job.Channel == "notification_email" && actor != "notification_email" || job.Channel == "payment_events" && actor != "provider:paypal" && actor != "provider:stripe" {
		return out, ErrInput
	}
	if !ValidChannel(job.Channel) || !idemKey.MatchString(key) || job.Payload == nil || job.Delay < 0 || job.Delay > 7*24*3600 {
		return out, ErrInput
	}
	payload, err := json.Marshal(job.Payload)
	if err != nil || len(payload) > MaxPayloadBytes {
		return out, ErrInput
	}
	spec, err := json.Marshal(job)
	if err != nil {
		return out, err
	}
	digest := checksum(spec)
	if _, err = tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock(6819342211)"); err != nil {
		return out, err
	}
	// Terminal receipts take only bounded space and cover retries for at least one day.
	if _, err = tx.ExecContext(ctx, "DELETE FROM nexus.jobs WHERE finished_at < now()-interval '1 day' AND status IN ('done','failed')"); err != nil {
		return out, err
	}
	var oldDigest string
	err = tx.QueryRowContext(ctx, "SELECT id,channel,status,attempts,available_at,digest FROM nexus.jobs WHERE actor=$1 AND idem=$2", actor, key).Scan(&out.ID, &out.Channel, &out.State, &out.Attempts, &out.Available, &oldDigest)
	if err == nil {
		if digest != oldDigest {
			return out, ErrConflict
		}
		return out, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return out, err
	}
	var count int
	if err = tx.QueryRowContext(ctx, "SELECT count(*) FROM nexus.jobs").Scan(&count); err != nil {
		return out, err
	}
	if count >= MaxJobs {
		return out, ErrQuota
	}
	id, err := randomHex(16)
	if err != nil {
		return out, err
	}
	err = tx.QueryRowContext(ctx, `INSERT INTO nexus.jobs(id,channel,actor,idem,digest,payload,status,available_at)
		VALUES($1,$2,$3,$4,$5,$6,'queued',now()+make_interval(secs=>$7))
		RETURNING id,channel,status,attempts,available_at`, id, job.Channel, actor, key, digest, string(payload), job.Delay).Scan(&out.ID, &out.Channel, &out.State, &out.Attempts, &out.Available)
	return out, err
}

func Inspect(ctx context.Context, tx *sql.Tx, id string) (Status, error) {
	var out Status
	if !jobID.MatchString(id) {
		return out, sql.ErrNoRows
	}
	err := tx.QueryRowContext(ctx, "SELECT id,channel,status,attempts,available_at FROM nexus.jobs WHERE id=$1", id).Scan(&out.ID, &out.Channel, &out.State, &out.Attempts, &out.Available)
	return out, err
}

func Claim(ctx context.Context, tx *sql.Tx, actor, channel string) (*Delivery, error) {
	if !ValidChannel(channel) {
		return nil, ErrInput
	}
	if _, err := tx.ExecContext(ctx, `UPDATE nexus.jobs SET status='failed',finished_at=now(),lease_until=NULL,lease_digest=NULL
		WHERE channel=$1 AND status='running' AND lease_until<=now() AND attempts=5`, channel); err != nil {
		return nil, err
	}
	lease, err := randomHex(32)
	if err != nil {
		return nil, err
	}
	out := Delivery{Lease: lease}
	err = tx.QueryRowContext(ctx, `WITH picked AS (
		SELECT id FROM nexus.jobs WHERE channel=$1 AND attempts<5 AND
		((status='queued' AND available_at<=now()) OR (status='running' AND lease_until<=now()))
		ORDER BY available_at,created_at,id FOR UPDATE SKIP LOCKED LIMIT 1)
		UPDATE nexus.jobs j SET status='running',attempts=attempts+1,lease_owner=$2,lease_digest=$3,lease_until=now()+interval '60 seconds'
		FROM picked WHERE j.id=picked.id RETURNING j.id,j.channel,j.status,j.attempts,j.available_at,j.payload,j.lease_until`, channel, actor, checksum([]byte(lease))).Scan(&out.ID, &out.Channel, &out.State, &out.Attempts, &out.Available, &out.Payload, &out.Until)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &out, nil
}

// Finish binds acknowledgments to the project, channel, worker key and active lease.
// A repeated ack of a committed delivery is safe after a transport timeout.
func Finish(ctx context.Context, tx *sql.Tx, actor, channel, id, lease string, success bool) (Status, error) {
	var out Status
	if !jobID.MatchString(id) || !leaseToken.MatchString(lease) || !ValidChannel(channel) {
		return out, ErrInput
	}
	digest := checksum([]byte(lease))
	state := "CASE WHEN attempts=5 THEN 'failed' ELSE 'queued' END"
	if success {
		state = "'done'"
	}
	stmt := `UPDATE nexus.jobs SET status=` + state + `, lease_until=NULL,
		finished_at=CASE WHEN $5 OR attempts=5 THEN now() ELSE NULL END,
		available_at=CASE WHEN $5 OR attempts=5 THEN available_at ELSE now()+(power(2,attempts-1)*interval '2 seconds') END
		WHERE id=$1 AND channel=$2 AND lease_owner=$3 AND lease_digest=$4 AND status='running' AND lease_until>now()
		RETURNING id,channel,status,attempts,available_at`
	err := tx.QueryRowContext(ctx, stmt, id, channel, actor, digest, success).Scan(&out.ID, &out.Channel, &out.State, &out.Attempts, &out.Available)
	if errors.Is(err, sql.ErrNoRows) && success {
		err = tx.QueryRowContext(ctx, `SELECT id,channel,status,attempts,available_at FROM nexus.jobs WHERE id=$1 AND channel=$2 AND lease_owner=$3 AND lease_digest=$4 AND status='done'`, id, channel, actor, digest).Scan(&out.ID, &out.Channel, &out.State, &out.Attempts, &out.Available)
	}
	if errors.Is(err, sql.ErrNoRows) {
		return out, ErrConflict
	}
	return out, err
}
