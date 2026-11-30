package server

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"

	"nexuscore/internal/store"
)

var accountUUID = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

type userRole struct {
	UserID             string  `json:"user_id"`
	Role               *string `json:"role"`
	PendingRestoreRole *string `json:"pending_restore_role,omitempty"`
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
		err := tx.QueryRowContext(ctx, `SELECT m.role, p.role FROM nexus.auth_users u
			LEFT JOIN nexus.auth_user_roles m ON m.user_id=u.id
			LEFT JOIN nexus.auth_role_reviews p ON p.user_id=u.id WHERE u.id=$1`, id).Scan(&current.Role, &current.PendingRestoreRole)
		if errors.Is(err, sql.ErrNoRows) {
			return nil, absent
		}
		if err != nil {
			return nil, err
		}
		var event string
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
			if current.PendingRestoreRole == nil && current.Role != nil && *current.Role == input.Role {
				return current, nil
			}
			if _, err = tx.ExecContext(ctx, `INSERT INTO nexus.auth_user_roles(user_id,role) VALUES ($1,$2)
				ON CONFLICT(user_id) DO UPDATE SET role=EXCLUDED.role`, id, input.Role); err != nil {
				return nil, err
			}
			event = "account_role.assigned " + id + " " + input.Role + " by " + c.ID
			if current.Role != nil {
				event += " replacing " + *current.Role
			}
			current.Role = &input.Role
		case http.MethodDelete:
			if current.Role == nil && current.PendingRestoreRole == nil {
				return current, nil
			}
			event = "account_role.restore_dismissed " + id + " by " + c.ID
			if current.Role != nil {
				if _, err = tx.ExecContext(ctx, "DELETE FROM nexus.auth_user_roles WHERE user_id=$1", id); err != nil {
					return nil, err
				}
				event = "account_role.revoked " + id + " " + *current.Role + " by " + c.ID
				current.Role = nil
			}
		default:
			return nil, invalid
		}
		if current.PendingRestoreRole != nil {
			if _, err = tx.ExecContext(ctx, "DELETE FROM nexus.auth_role_reviews WHERE user_id=$1", id); err != nil {
				return nil, err
			}
			event += " reviewed_restore " + *current.PendingRestoreRole
			current.PendingRestoreRole = nil
		}
		return current, audit(ctx, tx, event)
	})
}

type pendingReview struct {
	UserID string `json:"user_id"`
	Role   string `json:"role"`
}

type pendingReviewPage struct {
	Items      []pendingReview `json:"items"`
	NextCursor *string         `json:"next_cursor"`
}

func reviewPageParams(raw string) (after *string, limit int, err error) {
	query, err := url.ParseQuery(raw)
	if err != nil {
		return nil, 0, invalid
	}
	limit = 25
	for key, values := range query {
		if len(values) != 1 {
			return nil, 0, invalid
		}
		switch key {
		case "after":
			id := strings.ToLower(values[0])
			if !accountUUID.MatchString(id) {
				return nil, 0, invalid
			}
			after = &id
		case "limit":
			n, err := strconv.ParseUint(values[0], 10, 8)
			if err != nil || n == 0 || n > 100 {
				return nil, 0, invalid
			}
			limit = int(n)
		default:
			return nil, 0, invalid
		}
	}
	return after, limit, nil
}

func (a *API) pendingRoleReviews(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	after, limit, err := reviewPageParams(r.URL.RawQuery)
	if r.Method != http.MethodGet || err != nil {
		return nil, invalid
	}
	return a.transaction(r, false, func(tx *sql.Tx, _ state) (any, error) {
		query := "SELECT user_id, role FROM nexus.auth_role_reviews"
		args := []any{limit + 1}
		if after != nil {
			query += " WHERE user_id > $2::uuid"
			args = append(args, *after)
		}
		rows, err := tx.QueryContext(r.Context(), query+" ORDER BY user_id LIMIT $1", args...)
		if err != nil {
			return nil, err
		}
		defer rows.Close()
		page := pendingReviewPage{Items: []pendingReview{}}
		for rows.Next() {
			var item pendingReview
			if err := rows.Scan(&item.UserID, &item.Role); err != nil {
				return nil, err
			}
			page.Items = append(page.Items, item)
		}
		if len(page.Items) > limit {
			page.Items = page.Items[:limit]
			page.NextCursor = &page.Items[limit-1].UserID
		}
		return page, rows.Err()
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
	), reviews AS (
		DELETE FROM nexus.auth_role_reviews WHERE $1 OR role=ANY($2::text[]) RETURNING role
	) INSERT INTO nexus.audit(event)
		SELECT 'account_role.pruned ' || role || ' count=' || count(*)::text FROM retired GROUP BY role
		UNION ALL
		SELECT 'account_role.restore_pruned ' || role || ' count=' || count(*)::text FROM reviews GROUP BY role`, review.ClearAllAssignments, review.RevokedRoles)
	return err
}
