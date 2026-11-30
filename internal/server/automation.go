package server

import (
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"slices"
	"sort"
	"strconv"
	"strings"

	"nexuscore/internal/jobs"
	"nexuscore/internal/store"
)

type Trigger struct {
	Resource string   `json:"resource"`
	On       []string `json:"on"`
	Channel  string   `json:"channel"`
}
type Schedule struct {
	Every   int            `json:"every_seconds"`
	Channel string         `json:"channel"`
	Payload map[string]any `json:"payload"`
}

func validateAutomation(s Definition) error {
	resources := map[string]bool{}
	for _, r := range s.Resources {
		resources[r.Name] = true
	}
	if len(s.Triggers) > 32 || len(s.Schedules) > 32 {
		return fail(400, "invalid_automation", "A project can define 32 triggers and 32 schedules.")
	}
	valid := func(n, ch string) bool {
		return jobs.ValidChannel(n) && jobs.ValidChannel(ch) && !jobs.SystemChannel(ch)
	}
	for n, t := range s.Triggers {
		if !valid(n, t.Channel) || !resources[t.Resource] || len(t.On) < 1 || len(t.On) > 5 {
			return invalid
		}
		for _, m := range t.On {
			if !slices.Contains([]string{"create", "update", "delete", "batch", "workflow"}, m) {
				return invalid
			}
		}
	}
	for n, t := range s.Schedules {
		raw, e := json.Marshal(t.Payload)
		if !valid(n, t.Channel) || t.Every < 60 || t.Every > 7*86400 || t.Payload == nil || e != nil || len(raw) > 4096 {
			return invalid
		}
	}
	return nil
}
func jobErr(e error) error {
	switch {
	case errors.Is(e, jobs.ErrQuota):
		return fail(409, "job_quota", "The queue is full. The originating transaction was rolled back.")
	case errors.Is(e, jobs.ErrInput):
		return invalid
	default:
		return e
	}
}
func fireTriggers(r *http.Request, t *sql.Tx, s state, resources map[string]bool) error {
	action := ""
	switch {
	case strings.HasSuffix(r.Pattern, "/batch"):
		action = "batch"
	case r.PathValue("op") != "":
		action = "workflow"
	case r.Method == "POST":
		action = "create"
	case r.Method == "PATCH":
		action = "update"
	case r.Method == "DELETE":
		action = "delete"
	}
	for name, trigger := range s.Spec.Triggers {
		if !resources[trigger.Resource] || !slices.Contains(trigger.On, action) {
			continue
		}
		var id [16]byte
		if _, e := rand.Read(id[:]); e != nil {
			return e
		}
		payload := map[string]any{"trigger": name, "resource": trigger.Resource, "action": action, "schema_version": s.Version}
		if id := r.PathValue("record"); id != "" {
			payload["record_id"] = id
		}
		_, e := jobs.Add(r.Context(), t, "trigger:"+name, hex.EncodeToString(id[:]), jobs.Enqueue{Channel: trigger.Channel, Payload: payload})
		if e != nil {
			return jobErr(e)
		}
	}
	return nil
}
func (a *API) tick(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "scheduler" && c.Role != "editor" {
		return nil, forbidden
	}
	return a.transaction(r, false, func(t *sql.Tx, s state) (any, error) {
		ctx := r.Context()
		var now int64
		if e := t.QueryRowContext(ctx, "SELECT floor(extract(epoch from now()))::bigint").Scan(&now); e != nil {
			return nil, e
		}
		names := make([]string, 0, len(s.Spec.Schedules))
		for k := range s.Spec.Schedules {
			names = append(names, k)
		}
		sort.Strings(names)
		queued := []string{}
		for _, name := range names {
			def := s.Spec.Schedules[name]
			slot := now / int64(def.Every) * int64(def.Every)
			updated, e := t.ExecContext(ctx, `INSERT INTO nexus.schedule_ticks(name,last_slot) VALUES($1,$2)
 ON CONFLICT(name) DO UPDATE SET last_slot=EXCLUDED.last_slot WHERE nexus.schedule_ticks.last_slot<EXCLUDED.last_slot`, name, slot)
			if e != nil {
				return nil, e
			}
			n, _ := updated.RowsAffected()
			if n == 0 {
				continue
			}
			_, e = jobs.Add(ctx, t, "schedule:"+name, strconv.FormatInt(slot, 10), jobs.Enqueue{Channel: def.Channel, Payload: def.Payload})
			if e != nil {
				return nil, jobErr(e)
			}
			queued = append(queued, name)
		}
		return obj{"queued": queued}, nil
	})
}
