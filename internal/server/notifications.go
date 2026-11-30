package server

import (
	"errors"
	"net/http"
	"nexuscore/internal/jobs"
	"nexuscore/internal/notifications"
	"nexuscore/internal/store"
	"strconv"
)

func (a *API) noticeEndpoint(r *http.Request, c store.Credential) (any, error) {
	id := r.PathValue("notice")
	sending := r.Method == "POST" && id == ""
	if sending && c.Role != "editor" || !sending && c.Role != "user" {
		return nil, forbidden
	}
	var in notifications.Request
	limit := 20
	cursor := ""
	if sending {
		if len(r.URL.Query()) != 0 {
			return nil, invalid
		}
		if err := strict(r, &in); err != nil {
			return nil, err
		}
	} else if id != "" {
		if r.ContentLength != 0 || len(r.URL.Query()) != 0 {
			return nil, invalid
		}
	} else {
		for key, v := range r.URL.Query() {
			if len(v) != 1 {
				return nil, invalid
			}
			switch key {
			case "cursor":
				cursor = v[0]
			case "limit":
				n, e := strconv.Atoi(v[0])
				if e != nil {
					return nil, invalid
				}
				limit = n
			default:
				return nil, invalid
			}
		}
	}
	ctx := r.Context()
	t, err := a.DB.BeginNotifications(ctx, r.PathValue("id"))
	if err != nil {
		return nil, err
	}
	defer t.Rollback()
	var result any
	switch {
	case sending:
		result, err = notifications.Send(ctx, t, c.ID, r.Header.Get("Idempotency-Key"), in)
	case id != "":
		result, err = notifications.Mark(ctx, t, c.ID, id)
	default:
		result, err = notifications.Inbox(ctx, t, c.ID, cursor, limit)
	}
	switch {
	case errors.Is(err, notifications.ErrInput):
		return nil, invalid
	case errors.Is(err, notifications.ErrEmail):
		return nil, fail(409, "email_unavailable", "This recipient has no verified delivery email.")
	case errors.Is(err, notifications.ErrConflict):
		return nil, fail(409, "notification_conflict", "The idempotency key was already used for different content.")
	case errors.Is(err, notifications.ErrQuota), errors.Is(err, jobs.ErrQuota):
		return nil, fail(409, "notification_quota", "Inbox or delivery-queue capacity exhausted.")
	case err != nil:
		return nil, err
	}
	if err = t.Commit(); err != nil {
		return nil, err
	}
	return result, nil
}
