package server

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
	"regexp"
	"strings"

	"nexuscore/internal/store"
)

var accountUUID = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

type userRole struct {
	UserID string  `json:"user_id"`
	Role   *string `json:"role"`
}

func (a *API) accountRole(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	id := strings.ToLower(r.PathValue("user"))
	if !accountUUID.MatchString(id) {
		return nil, invalid
	}
	var input struct {
		Role string `json:"role"`
	}
	if r.Method == http.MethodPut {
		if err := strict(r, &input); err != nil || input.Role == "" {
			return nil, invalid
		}
	}
	ctx := r.Context()
	return a.transaction(r, r.Method != http.MethodGet, func(tx *sql.Tx, s state) (any, error) {
		current := userRole{UserID: id}
		err := tx.QueryRowContext(ctx, `SELECT m.role FROM nexus.auth_users u
			LEFT JOIN nexus.auth_user_roles m ON m.user_id=u.id WHERE u.id=$1`, id).Scan(&current.Role)
		if errors.Is(err, sql.ErrNoRows) {
			return nil, absent
		}
		if err != nil {
			return nil, err
		}
		switch r.Method {
		case http.MethodGet:
			return current, nil
		case http.MethodPut:
			if s.Spec.SessionAccess != assignedRoleAccess {
				return nil, fail(409, "session_role_mode_required", "Set session_access to assigned_role before assigning an account role.")
			}
			if _, ok := s.Spec.Policies[input.Role]; !ok {
				return nil, fail(400, "unknown_role", "Choose a named role from the installed project policies.")
			}
			if current.Role != nil && *current.Role == input.Role {
				return current, nil
			}
			if _, err = tx.ExecContext(ctx, `INSERT INTO nexus.auth_user_roles(user_id,role) VALUES ($1,$2)
				ON CONFLICT(user_id) DO UPDATE SET role=EXCLUDED.role`, id, input.Role); err != nil {
				return nil, err
			}
			event := "account_role.assigned " + id + " " + input.Role + " by " + c.ID
			if current.Role != nil {
				event += " replacing " + *current.Role
			}
			current.Role = &input.Role
			return current, audit(ctx, tx, event)
		case http.MethodDelete:
			if current.Role == nil {
				return current, nil
			}
			if _, err = tx.ExecContext(ctx, "DELETE FROM nexus.auth_user_roles WHERE user_id=$1", id); err != nil {
				return nil, err
			}
			event := "account_role.revoked " + id + " " + *current.Role + " by " + c.ID
			current.Role = nil
			return current, audit(ctx, tx, event)
		default:
			return nil, invalid
		}
	})
}

// Call under the project's shared definition lock in the transaction doing the work.
func effectiveSessionRole(ctx context.Context, tx *sql.Tx, s state, c store.Credential) (string, error) {
	if c.Role != "user" || s.Spec.SessionAccess != assignedRoleAccess {
		return c.Role, nil
	}
	var role string
	err := tx.QueryRowContext(ctx, "SELECT role FROM nexus.auth_user_roles WHERE user_id=$1", c.ID).Scan(&role)
	if errors.Is(err, sql.ErrNoRows) {
		return "session:", nil
	}
	if err != nil {
		return "", err
	}
	if _, ok := s.Spec.Policies[role]; !ok {
		return "session:", nil
	}
	return "session:" + role, nil
}

// Removing a role retires its assignments even if its name is used in a later version.
func pruneAccountRoles(ctx context.Context, tx *sql.Tx, old, next Definition) error {
	review := reviewSessionAccess(old, next)
	if review == nil || !review.ClearAllAssignments && len(review.RevokedRoles) == 0 {
		return nil
	}
	_, err := tx.ExecContext(ctx, `WITH retired AS (
		DELETE FROM nexus.auth_user_roles WHERE $1 OR role=ANY($2::text[]) RETURNING role
	) INSERT INTO nexus.audit(event)
		SELECT 'account_role.pruned ' || role || ' count=' || count(*)::text FROM retired GROUP BY role`, review.ClearAllAssignments, review.RevokedRoles)
	return err
}
