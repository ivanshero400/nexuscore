package store

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"database/sql"
	"encoding/base64"
	"errors"
	"time"
)

var ErrCreationConflict = errors.New("the project creation key belongs to another request")

type creationRequest struct{ digest, secret []byte }

func (s *Store) creationRequest(key, authority string) *creationRequest {
	// Control DB rows alone cannot reproduce bootstrap credentials. Replaying
	// the authorized request supplies both the original header and root secret.
	digest := sha256.Sum256([]byte(key))
	h := hmac.New(sha256.New, []byte(authority))
	h.Write([]byte("NexusCore/project-create/v1\x00"))
	h.Write(s.seed)
	h.Write([]byte(key))
	return &creationRequest{digest: digest[:], secret: h.Sum(nil)}
}
func (r *creationRequest) keys(id string) (string, string) {
	derive := func(role string) string {
		h := hmac.New(sha256.New, r.secret)
		h.Write([]byte(id + "/" + role))
		return base64.RawURLEncoding.EncodeToString(h.Sum(nil))
	}
	return derive("editor"), derive("deploy")
}

// CreateWithKey replays the original allocation, including the same bootstrap
// credentials while they remain valid under the current root authority.
func (s *Store) CreateWithKey(ctx context.Context, name, key, authority string) (Project, string, string, error) {
	if key == "" {
		return s.Create(ctx, name)
	}
	req := s.creationRequest(key, authority)
	// Competing retry requests must never pin pool connections while waiting
	// for the allocator. Re-check a completed receipt before taking its lock.
	waitUntil := time.Now().Add(5 * time.Second)
	for {
		p, ed, dep, found, e := s.creationReceipt(ctx, name, req)
		if e != nil || found {
			return p, ed, dep, e
		}
		// Once allocated, finish provisioning even if its requester disconnects.
		// The global lock and the non-transactional DDL share that lifetime.
		op, stop := context.WithTimeout(context.WithoutCancel(ctx), 45*time.Second)
		lock, e := s.allocator(op)
		if e == nil {
			defer stop()
			defer lock.Rollback()
			p, ed, dep, found, e = s.creationReceipt(op, name, req)
			if e != nil || found {
				return p, ed, dep, e
			}
			if p.Status == "provisioning" {
				// Its allocator no longer exists. Reclaim only this unfinished
				// allocation through the same status-gated startup repair.
				s.cleanup(op, p.ID)
				var remains bool
				if e = s.Control.QueryRowContext(op, "SELECT EXISTS(SELECT 1 FROM nexus_control.projects WHERE creation_key_digest=$1)", req.digest).Scan(&remains); e != nil {
					return Project{}, "", "", e
				}
				if remains {
					return Project{}, "", "", ErrProvisionBusy
				}
			}
			return s.createAllocated(op, name, "", "primary", req)
		}
		stop()
		if !errors.Is(e, ErrProvisionBusy) || time.Now().After(waitUntil) {
			return Project{}, "", "", e
		}
		select {
		case <-ctx.Done():
			return Project{}, "", "", ctx.Err()
		case <-time.After(75 * time.Millisecond):
		}
	}
}

func (s *Store) creationReceipt(ctx context.Context, name string, r *creationRequest) (Project, string, string, bool, error) {
	var p Project
	e := s.Control.QueryRowContext(ctx, "SELECT id,creation_name,status FROM nexus_control.projects WHERE creation_key_digest=$1", r.digest).Scan(&p.ID, &p.Name, &p.Status)
	if errors.Is(e, sql.ErrNoRows) {
		return p, "", "", false, nil
	}
	if e != nil {
		return p, "", "", false, e
	}
	if p.Name != name {
		return p, "", "", false, ErrCreationConflict
	}
	if p.Status == "provisioning" {
		return p, "", "", false, nil
	}
	if p.Status != "active" {
		return p, "", "", true, nil
	}
	editor, deploy := r.keys(p.ID)
	ed, dep := sha256.Sum256([]byte(editor)), sha256.Sum256([]byte(deploy))
	var count int
	e = s.Control.QueryRowContext(ctx, `SELECT count(*) FROM nexus_control.keys WHERE project=$1 AND ((role='editor' AND digest=$2) OR (role='deploy' AND digest=$3))`, p.ID, ed[:], dep[:]).Scan(&count)
	if e != nil || count != 2 {
		return p, "", "", true, e
	}
	return p, editor, deploy, true, nil
}
