package server

import (
	"database/sql"
	"fmt"
	"net/http"
	"strconv"
	"sync"
	"time"

	"nexuscore/internal/store"
)

// Subscriptions carry only resource-level cache invalidations. Clients re-read
// the scoped API for data and can reconnect with Last-Event-ID.
type eventStream struct {
	a        *API
	r        *http.Request
	resource string
	cursor   int64
}

var streams = struct {
	sync.Mutex
	total int
	per   map[string]int
}{per: map[string]int{}}

func (a *API) events(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "reader" && c.Role != "writer" && c.Role != "editor" {
		return nil, forbidden
	}
	resource := r.URL.Query().Get("resource")
	value := r.Header.Get("Last-Event-ID")
	if value == "" {
		value = r.URL.Query().Get("after")
	}
	var cursor int64
	var e error
	if value != "" {
		cursor, e = strconv.ParseInt(value, 10, 64)
		if e != nil || cursor < 0 {
			return nil, invalid
		}
	}
	result, e := a.transaction(r, false, func(t *sql.Tx, s state) (any, error) {
		for _, res := range s.Spec.Resources {
			if res.Name == resource && res.Realtime {
				if value == "" {
					e := t.QueryRowContext(r.Context(), "SELECT COALESCE(max(id),0) FROM nexus.events WHERE resource=$1", resource).Scan(&cursor)
					if e != nil {
						return nil, e
					}
				}
				return &eventStream{a, r, resource, cursor}, nil
			}
		}
		return nil, absent
	})
	if e != nil {
		return nil, e
	}
	id := r.PathValue("id")
	streams.Lock()
	defer streams.Unlock()
	if streams.per[id] >= 8 || streams.total >= 64 {
		return nil, fail(429, "stream_limit", "Retry after another subscription closes.")
	}
	streams.per[id]++
	streams.total++
	return result, nil
}
func (s *eventStream) WriteHTTP(w http.ResponseWriter) {
	id := s.r.PathValue("id")
	defer func() {
		streams.Lock()
		defer streams.Unlock()
		streams.total--
		streams.per[id]--
		if streams.per[id] == 0 {
			delete(streams.per, id)
		}
	}()
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("X-Accel-Buffering", "no")
	flush := http.NewResponseController(w).Flush
	fmt.Fprintf(w, "retry: 1000\nevent: ready\ndata: {}\n\n")
	if flush() != nil {
		return
	}
	ctx := s.r.Context()
	end := time.NewTimer(15 * time.Second)
	defer end.Stop()
	tick := time.NewTicker(300 * time.Millisecond)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-end.C:
			return
		case <-tick.C:
			if _, e := s.a.DB.Auth(ctx, id, bearer(s.r)); e != nil {
				return
			}
			db, e := s.a.DB.DB(id, false)
			if e != nil {
				return
			}
			var last int64
			if e = db.QueryRowContext(ctx, "SELECT COALESCE(max(id),0) FROM nexus.events WHERE resource=$1 AND id>$2", s.resource, s.cursor).Scan(&last); e != nil {
				return
			}
			if last > s.cursor {
				s.cursor = last
				fmt.Fprintf(w, "id: %d\nevent: changed\ndata: {}\n\n", last)
				if flush() != nil {
					return
				}
			}
		}
	}
}
func publish(r *http.Request, t *sql.Tx, s state, resources map[string]bool) error {
	if len(s.Spec.Triggers) > 0 {
		if e := fireTriggers(r, t, s, resources); e != nil {
			return e
		}
	}
	for _, resource := range s.Spec.Resources {
		if resource.Realtime && resources[resource.Name] {
			// The transaction lock orders ID assignment with commit for resumable streams.
			if _, e := t.ExecContext(r.Context(), "SELECT pg_advisory_xact_lock(691143)"); e != nil {
				return e
			}
			if _, e := t.ExecContext(r.Context(), "INSERT INTO nexus.events(resource) VALUES($1)", resource.Name); e != nil {
				return e
			}
		}
	}
	return nil
}
