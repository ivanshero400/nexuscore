package server

import (
	"errors"
	"net/http"
	"slices"
	"sync"
	"time"

	"nexuscore/internal/store"
)

type summary struct {
	total, errors, rateLimited uint64
	functionCancellations      uint64
	durations                  [256]int64
	slow                       string
}
type metricsTable struct {
	sync.Mutex
	projects map[string]*summary
}

// summaryLocked returns counters for an authenticated project with m locked.
func (m *metricsTable) summaryLocked(id string) *summary {
	if m.projects == nil {
		m.projects = map[string]*summary{}
	}
	s := m.projects[id]
	if s == nil {
		s = &summary{}
		m.projects[id] = s
	}
	return s
}

func (m *metricsTable) recordRateLimit(id string) {
	m.Lock()
	defer m.Unlock()
	m.summaryLocked(id).rateLimited++
}

func (a *API) observe(id, route string, t time.Time, err error) {
	d := time.Since(t)
	m := &a.metrics
	m.Lock()
	defer m.Unlock()
	s := m.summaryLocked(id)
	s.durations[s.total%uint64(len(s.durations))] = d.Microseconds()
	s.total++
	if err != nil {
		s.errors++
		if errors.Is(err, errFunctionCanceled) {
			s.functionCancellations++
		}
	}
	if d >= 250*time.Millisecond {
		s.slow = route
	}
}
func (a *API) projectMetrics(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	id := r.PathValue("id")
	m := &a.metrics
	m.Lock()
	var s summary
	if v := m.projects[id]; v != nil {
		s = *v
	}
	m.Unlock()
	n := min(s.total, uint64(len(s.durations)))
	sample := s.durations[:n]
	slices.Sort(sample)
	quant := func(p int) float64 {
		if n == 0 {
			return 0
		}
		return float64(sample[(int(n)-1)*p/100]) / 1000
	}
	st := a.DB.PoolStats(id)
	return obj{
		"requests_since_start": s.total, "errors_since_start": s.errors,
		"function_cancellations_since_start": s.functionCancellations,
		"rate_limited_since_start":           s.rateLimited, "latency_sample_size": n,
		"p50_ms": quant(50), "p95_ms": quant(95), "p99_ms": quant(99), "last_slow_route": s.slow,
		"open_db_connections": st.OpenConnections, "in_use_db_connections": st.InUse,
		"pool_wait_count": st.WaitCount, "rate_limit_per_minute": c.Budget,
	}, nil
}
