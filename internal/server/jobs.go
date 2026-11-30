package server

import (
	"errors"
	"net/http"
	"nexuscore/internal/jobs"
	"nexuscore/internal/store"
)

func (a *API) jobsEndpoint(r *http.Request, c store.Credential) (any, error) {
	var operation string
	var input jobs.Enqueue
	var worker struct {
		Channel string `json:"channel"`
		Lease   string `json:"lease,omitempty"`
	}
	id := r.PathValue("job")
	switch {
	case r.Method == "GET" || r.Method == "HEAD":
		if c.Role != "editor" && c.Role != "reader" && c.Role != "writer" {
			return nil, forbidden
		}
		operation = "inspect"
	case r.Pattern == "POST /v1/projects/{id}/jobs":
		if c.Role != "editor" && c.Role != "writer" {
			return nil, forbidden
		}
		if e := strict(r, &input); e != nil {
			return nil, e
		}
		if input.Channel == "payment_events" || (input.Channel == "webhook" && c.Role != "editor") {
			return nil, forbidden
		}
		operation = "add"
	default:
		if e := strict(r, &worker); e != nil {
			return nil, e
		}
		if !jobs.ValidChannel(worker.Channel) {
			return nil, invalid
		}
		if c.Role != "editor" && c.Role != "queue:"+worker.Channel {
			return nil, forbidden
		}
		if id == "" {
			operation = "claim"
			if worker.Lease != "" {
				return nil, invalid
			}
		} else {
			operation = r.PathValue("action")
			if operation != "ack" && operation != "fail" {
				return nil, absent
			}
		}
	}
	ctx := r.Context()
	t, err := a.DB.BeginJobs(ctx, r.PathValue("id"))
	if err != nil {
		return nil, err
	}
	defer t.Rollback()
	var result any
	switch operation {
	case "inspect":
		result, err = jobs.Inspect(ctx, t, id)
	case "add":
		result, err = jobs.Add(ctx, t, c.ID, r.Header.Get("Idempotency-Key"), input)
	case "claim":
		var d *jobs.Delivery
		d, err = jobs.Claim(ctx, t, c.ID, worker.Channel)
		result = map[string]any{"job": d}
	case "ack", "fail":
		result, err = jobs.Finish(ctx, t, c.ID, worker.Channel, id, worker.Lease, operation == "ack")
	}
	switch {
	case errors.Is(err, jobs.ErrInput):
		return nil, invalid
	case errors.Is(err, jobs.ErrConflict):
		return nil, fail(409, "job_conflict", "Idempotency input changed or the worker lease is unavailable.")
	case errors.Is(err, jobs.ErrQuota):
		return nil, fail(409, "job_quota", "Project queue quota exhausted.")
	case err != nil:
		return nil, err
	}
	if err = t.Commit(); err != nil {
		return nil, err
	}
	return result, nil
}
