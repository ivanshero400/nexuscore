package server

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
	"strings"
	"time"
	"unicode"

	"nexuscore/internal/engine"
	"nexuscore/internal/release"
	"nexuscore/internal/store"
)

type removalRequest struct {
	proposal
	ApprovalDigest string `json:"approval_digest,omitempty"`
}
type approvalRequest struct {
	removalRequest
	Confirm bool   `json:"confirm_data_loss"`
	Backup  string `json:"backup_reference"`
}
type removalBinding struct {
	Project      string `json:"project"`
	Mode         string `json:"mode"`
	BaseVersion  int    `json:"base_version"`
	BaseDigest   string `json:"base_digest"`
	TargetDigest string `json:"target_digest"`
	EngineDigest string `json:"engine_digest"`
}
type removalReview struct {
	removalBinding
	ApprovalDigest string           `json:"approval_digest"`
	Removals       []engine.Removal `json:"removals"`
}

func reviewRemoval(id string, s state, base int, target Definition) (removalReview, error) {
	var review removalReview
	if base != s.Version {
		return review, fail(409, "version_conflict", "Fetch the current project version before planning a removal.")
	}
	plan, err := engine.RemovalPlan(s.Spec.Spec, target.Spec)
	if err != nil {
		return review, err
	}
	if err = validateDefinitionModules(target); err != nil {
		return review, err
	}
	oldModules, newModules := s.Spec, target
	oldModules.Spec = engine.Spec{}
	newModules.Spec = engine.Spec{}
	before, err := release.Digest(oldModules)
	if err != nil {
		return review, err
	}
	after, err := release.Digest(newModules)
	if err != nil {
		return review, err
	}
	if before != after {
		return review, fail(409, "mixed_removal", "Publish changes to other project definitions in a separate revision.")
	}
	targetDigest, err := release.Digest(target)
	if err != nil {
		return review, err
	}
	review.removalBinding = removalBinding{id, s.Mode, s.Version, s.Digest, targetDigest, plan.Digest}
	review.ApprovalDigest, err = release.Digest([]any{"nexuscore.approval.v1", review.removalBinding})
	review.Removals = plan.Removals
	return review, err
}
func (a *API) approveRemoval(_ http.ResponseWriter, r *http.Request) (any, error) {
	var p approvalRequest
	if e := strict(r, &p); e != nil || p.BaseVersion == nil || p.Spec == nil || !p.Confirm || len(p.ApprovalDigest) != 64 {
		return nil, invalid
	}
	p.Backup = strings.TrimSpace(p.Backup)
	if p.Backup == "" || len(p.Backup) > 256 || strings.IndexFunc(p.Backup, unicode.IsControl) >= 0 {
		return nil, invalid
	}
	ctx := r.Context()
	id := r.PathValue("id")
	var expires time.Time
	err := a.DB.WithApproval(ctx, id, func(t *sql.Tx) error {
		s, e := fetch(ctx, t)
		if e != nil {
			return e
		}
		v, e := reviewRemoval(id, s, *p.BaseVersion, *p.Spec)
		if e != nil {
			return e
		}
		if !same(v.ApprovalDigest, p.ApprovalDigest) {
			return fail(409, "approval_mismatch", "The digest does not match this project's current removal plan.")
		}
		e = t.QueryRowContext(ctx, `INSERT INTO nexus.removal_approvals(approval_digest,project,mode,base_version,base_digest,target_digest,engine_digest,backup_reference,expires_at)
		VALUES($1,$2,$3,$4,$5,$6,$7,$8,clock_timestamp()+interval '30 minutes')
		ON CONFLICT(approval_digest) DO UPDATE SET approved_at=clock_timestamp(),expires_at=excluded.expires_at,backup_reference=excluded.backup_reference
		WHERE nexus.removal_approvals.consumed_at IS NULL RETURNING expires_at`, v.ApprovalDigest, id, v.Mode, v.BaseVersion, v.BaseDigest, v.TargetDigest, v.EngineDigest, p.Backup).Scan(&expires)
		if errors.Is(e, sql.ErrNoRows) {
			return fail(409, "approval_consumed", "The removal approval was already used.")
		}
		if e != nil {
			return e
		}
		return audit(ctx, t, "removal.approved "+v.ApprovalDigest)
	})
	if err != nil {
		return nil, err
	}
	return map[string]any{"approval_digest": p.ApprovalDigest, "expires_at": expires}, nil
}
func (a *API) removalEndpoint(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	var p removalRequest
	if e := strict(r, &p); e != nil || p.BaseVersion == nil || p.Spec == nil {
		return nil, invalid
	}
	dry := strings.HasSuffix(r.URL.Path, "/plan")
	return a.transaction(r, !dry, func(t *sql.Tx, s state) (any, error) {
		if !dry && s.Mode != "development" {
			return nil, fail(409, "production_frozen", "Submit a signed release for this approved production plan.")
		}
		v, e := reviewRemoval(r.PathValue("id"), s, *p.BaseVersion, *p.Spec)
		if e != nil {
			return nil, e
		}
		if dry {
			return v, nil
		}
		if !same(p.ApprovalDigest, v.ApprovalDigest) {
			return nil, fail(403, "removal_approval_required", "Provide the approved digest for this exact removal plan.")
		}
		return applyRemoval(r.Context(), t, s, *p.Spec, v)
	})
}
func applyRemoval(ctx context.Context, t *sql.Tx, s state, spec Definition, v removalReview) (state, error) {
	var engineDigest string
	err := t.QueryRowContext(ctx, `SELECT * FROM nexus.consume_removal_approval($1,$2,$3,$4,$5,$6,$7)`,
		v.ApprovalDigest, v.Project, v.Mode, v.BaseVersion, v.BaseDigest, v.TargetDigest, v.EngineDigest).Scan(&engineDigest)
	if errors.Is(err, sql.ErrNoRows) {
		return s, fail(403, "removal_approval_required", "A current operator approval for this exact plan is required.")
	}
	if err != nil {
		return s, err
	}
	if err = engine.ApplyWithRemovals(ctx, t, s.Spec.Spec, spec.Spec, engineDigest); err != nil {
		return s, err
	}
	next, err := saveDefinition(ctx, t, s, spec, v.TargetDigest)
	if err != nil {
		return s, err
	}
	return next, audit(ctx, t, "removal.applied "+v.ApprovalDigest)
}

func applySignedDefinition(r *http.Request, t *sql.Tx, s state, base int, target Definition) (state, error) {
	_, digest, err := check(r, s, base, target)
	if err == nil {
		return apply(r.Context(), t, s, target, digest)
	}
	var rejected *engine.Error
	if !errors.As(err, &rejected) || rejected.Code != "unsafe_migration" {
		return s, err
	}
	v, reviewErr := reviewRemoval(r.PathValue("id"), s, base, target)
	if reviewErr != nil {
		return s, reviewErr
	}
	return applyRemoval(r.Context(), t, s, target, v)
}
