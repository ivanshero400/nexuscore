package server

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"nexuscore/internal/engine"
	"nexuscore/internal/identity"
	"nexuscore/internal/integrations"
	"nexuscore/internal/release"
	"nexuscore/internal/store"
	"nexuscore/internal/vault"
	"nexuscore/internal/workflow"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"
)

type API struct {
	Vault           *vault.Vault
	metrics         metricsTable
	DB              *store.Store
	Root            string
	Trust           ed25519.PublicKey
	TrustRoot       ed25519.PublicKey
	TrustCheckpoint *release.TrustCheckpoint
	mu              sync.Mutex
	limits          map[string]*bucket
	sweep           time.Time
}
type bucket struct {
	count int
	start time.Time
}
type fault struct {
	status        int
	code, message string
}

func (f *fault) Error() string                { return f.message }
func fail(status int, code, msg string) error { return &fault{status, code, msg} }

var forbidden = fail(403, "forbidden", "This credential does not grant the requested operation.")
var invalid = fail(400, "invalid_request", "Check the request body and parameters.")
var absent = fail(404, "not_found", "The requested resource is unavailable.")
var roleName = regexp.MustCompile(`^(operation|function|queue|role|cache):[a-z][a-z0-9_]{0,47}$`)

func strict(r *http.Request, out any) error {
	if r.Body == nil {
		return invalid
	}
	d := json.NewDecoder(r.Body)
	d.DisallowUnknownFields()
	d.UseNumber()
	if e := d.Decode(out); e != nil {
		return invalid
	}
	if d.Decode(new(any)) != io.EOF {
		return invalid
	}
	return nil
}
func readObject(r *http.Request) (map[string]any, error) {
	var out map[string]any
	if e := strict(r, &out); e != nil || out == nil {
		return nil, invalid
	}
	return out, nil
}
func bearer(r *http.Request) string {
	h := r.Header.Get("Authorization")
	if len(h) > 256 {
		return ""
	}
	k, ok := strings.CutPrefix(h, "Bearer ")
	if !ok {
		return ""
	}
	return k
}
func same(a, b string) bool {
	x, y := sha256.Sum256([]byte(a)), sha256.Sum256([]byte(b))
	return subtle.ConstantTimeCompare(x[:], y[:]) == 1
}

// The caller holds a.mu while accessing the current fixed window.
func (a *API) bucketLocked(key string) *bucket {
	now := time.Now()
	if a.limits == nil {
		a.limits = map[string]*bucket{}
	}
	if now.Sub(a.sweep) > time.Minute {
		for k, v := range a.limits {
			if now.Sub(v.start) >= time.Minute {
				delete(a.limits, k)
			}
		}
		a.sweep = now
	}
	v := a.limits[key]
	if v == nil || now.Sub(v.start) >= time.Minute {
		v = &bucket{start: now}
		a.limits[key] = v
	}
	return v
}

func (a *API) allowed(key string, max int) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	window := a.bucketLocked(key)
	window.count++
	return window.count <= max
}

func (a *API) reserveSessionLookup(ip string) *bucket {
	a.mu.Lock()
	defer a.mu.Unlock()
	window := a.bucketLocked("session-lookup:" + ip)
	if window.count >= 60 {
		return nil
	}
	window.count++
	return window
}

func (a *API) releaseSessionLookup(window *bucket) {
	a.mu.Lock()
	defer a.mu.Unlock()
	// A slow verification can finish after a new window has started.
	window.count--
}

func (a *API) activeProjectBudget(ctx context.Context, id string) (int, error) {
	var budget int
	err := a.DB.Control.QueryRowContext(ctx, "SELECT rate_limit FROM nexus_control.projects WHERE id=$1 AND status='active'", id).Scan(&budget)
	if errors.Is(err, sql.ErrNoRows) {
		return 0, absent
	}
	return budget, err
}

func (a *API) chargeProject(w http.ResponseWriter, id string, budget int) error {
	if a.allowed("project:"+id, budget) {
		return nil
	}
	a.metrics.recordRateLimit(id)
	w.Header().Set("Retry-After", "60")
	return fail(429, "rate_limited", "Project request budget exhausted.")
}

func authSourceLimit(w http.ResponseWriter) error {
	w.Header().Set("Retry-After", "60")
	return fail(429, "auth_rate_limited", "Try again later.")
}

func (a *API) sessionProfile(w http.ResponseWriter, r *http.Request, users *identity.Service, ip string) (any, error) {
	window := a.reserveSessionLookup(ip)
	if window == nil {
		return nil, authSourceLimit(w)
	}
	start := time.Now()
	id := r.PathValue("id")
	budget, err := a.activeProjectBudget(r.Context(), id)
	if err != nil {
		return nil, err
	}
	user, err := users.Handle(w, r)
	if err != nil {
		return nil, err
	}
	// Only a session verified against this project's database frees its slot.
	a.releaseSessionLookup(window)
	if err = a.chargeProject(w, id, budget); err != nil {
		return nil, err
	}
	a.observe(id, "GET /v1/projects/{id}/auth/me", start, nil)
	return user, nil
}
func respond(w http.ResponseWriter, status int, data any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(data)
}
func errResponse(w http.ResponseWriter, e error) {
	var f *fault
	var v *engine.Error
	var op *workflow.Error
	var sqlState interface{ SQLState() string }
	switch {
	case errors.As(e, &f):
		respond(w, f.status, map[string]any{"error": map[string]any{"code": f.code, "message": f.message}})
	case errors.As(e, &v):
		respond(w, v.Status, map[string]any{"error": map[string]any{"code": v.Code, "message": v.Message, "field": v.Field}})
	case errors.As(e, &op):
		respond(w, op.Status, map[string]any{"error": map[string]any{"code": op.Code, "message": op.Message}})
	case errors.As(e, &sqlState) && sqlState.SQLState() == engine.ProjectWriteFenceSQLState:
		errResponse(w, engine.ErrProjectWriteFenced)
	case errors.Is(e, store.ErrDatabaseUnavailable):
		errResponse(w, fail(503, "database_unavailable", "Database is unavailable."))
	case errors.Is(e, store.ErrProvisionBusy):
		errResponse(w, fail(409, "provision_busy", "Retry project provisioning shortly."))
	case errors.Is(e, sql.ErrNoRows):
		errResponse(w, absent)
	case errors.Is(e, context.DeadlineExceeded):
		errResponse(w, fail(503, "timeout", "The request exceeded its time budget."))
	default:
		log.Printf("request failed (%T)", e)
		errResponse(w, fail(500, "internal_error", "The server could not complete this request."))
	}
}

type endpoint func(http.ResponseWriter, *http.Request) (any, error)

func (a *API) Handler() http.Handler {
	mux := http.NewServeMux()
	users := identity.New(func(ctx context.Context, id string) (*sql.Tx, error) { return a.DB.Begin(ctx, id, false) })
	add := func(pattern string, fn endpoint) {
		mux.HandleFunc(pattern, func(w http.ResponseWriter, r *http.Request) {
			result, e := fn(w, r)
			if e != nil {
				if !errors.Is(e, errFunctionCanceled) {
					errResponse(w, e)
				}
				return
			}
			if stream, ok := result.(interface{ WriteHTTP(http.ResponseWriter) }); ok {
				stream.WriteHTTP(w)
				return
			}
			respond(w, 200, result)
		})
	}
	add("GET /v1/guides/{topic}", a.guides)
	add("GET /healthz", func(w http.ResponseWriter, r *http.Request) (any, error) {
		if e := a.DB.Ping(r.Context()); e != nil {
			return nil, store.ErrDatabaseUnavailable
		}
		return map[string]string{"status": "ok"}, nil
	})
	add("GET /v1/capabilities", func(w http.ResponseWriter, r *http.Request) (any, error) {
		return map[string]any{"name": "NexusCore", "api_version": "v1", "schema": "/v1/projects/{id}/schema", "instructions": "/v1/integrations/{provider}/instructions", "guides": "/v1/guides/index", "project_features": []string{"plan", "approved_removals", "ttl_cache", "triggers", "schedules", "apply", "freeze", "project_write_fence", "signed_release", "project_transfer", "relationship_query", "records", "policies", "metrics", "events", "functions", "integer_expressions", "operations", "audit", "keys", "versions", "openapi", "batch", "files", "s3_attachment_mirror", "task_queue", "scheduled_jobs", "personal_notifications", "smtp_notifications", "signed_outgoing_webhooks", "payment_event_reconciliation", "owner_scoped_sessions", "account_roles", "restored_account_role_reviews", "text_search"}, "integrations": integrations.List()}, nil
	})
	add("GET /v1/integrations/{provider}/instructions", func(_ http.ResponseWriter, r *http.Request) (any, error) {
		v, ok := integrations.Describe(r.PathValue("provider"))
		if !ok {
			return nil, absent
		}
		return v, nil
	})
	root := func(fn endpoint) endpoint {
		return func(w http.ResponseWriter, r *http.Request) (any, error) {
			if !same(bearer(r), a.Root) || a.Root == "" {
				return nil, forbidden
			}
			return fn(w, r)
		}
	}
	add("POST /v1/projects", root(a.create))
	add("GET /v1/projects", root(a.list))
	add("GET /v1/projects/{id}/environments", root(a.environments))
	add("POST /v1/projects/{id}/environments", root(a.environments))
	add("PATCH /v1/projects/{id}", root(a.patch))
	add("POST /v1/projects/{id}/approvals", root(a.approveRemoval))
	add("POST /v1/projects/{id}/deployment-key", root(a.rotateDeploy))
	add("POST /v1/release-trust", root(a.installTrust))
	authHandler := func(w http.ResponseWriter, r *http.Request) (any, error) {
		ip, _, _ := net.SplitHostPort(r.RemoteAddr)
		action := r.PathValue("action")
		if r.Method == http.MethodGet && action == "me" {
			return a.sessionProfile(w, r, users, ip)
		}
		source := "auth:"
		if r.Method == http.MethodPost && action == "logout" {
			source = "logout:"
		}
		if !a.allowed(source+ip, 60) {
			return nil, authSourceLimit(w)
		}
		if _, e := a.activeProjectBudget(r.Context(), r.PathValue("id")); e != nil {
			return nil, e
		}
		return users.Handle(w, r)
	}
	add("POST /v1/projects/{id}/payment-webhooks/{provider}", func(w http.ResponseWriter, r *http.Request) (any, error) {
		ip, _, _ := net.SplitHostPort(r.RemoteAddr)
		if !a.allowed("payment-hook:"+ip, 120) {
			return nil, fail(429, "rate_limited", "Provider callback rate limit exceeded.")
		}
		if _, e := a.activeProjectBudget(r.Context(), r.PathValue("id")); e != nil {
			return nil, e
		}
		return a.paymentWebhook(r)
	})
	add("GET /v1/projects/{id}/auth/{action}", authHandler)
	add("POST /v1/projects/{id}/auth/{action}", authHandler)
	secure := func(fn projectEndpoint) endpoint {
		return func(w http.ResponseWriter, r *http.Request) (any, error) {
			var c store.Credential
			var e error
			token := bearer(r)
			id := r.PathValue("id")
			if identity.IsSessionToken(token) {
				if r.PathValue("resource") == "" && r.Pattern != "GET /v1/projects/{id}/schema" && r.Pattern != "GET /v1/projects/{id}/openapi" && r.Pattern != "POST /v1/projects/{id}/query" && r.Pattern != "GET /v1/projects/{id}/notifications" && r.Pattern != "POST /v1/projects/{id}/notifications/{notice}/read" {
					return nil, forbidden
				}
				if c.Budget, e = a.activeProjectBudget(r.Context(), id); e != nil {
					return nil, e
				}
				c.ID, e = users.Authenticate(r.Context(), id, token)
				c.Role = "user"
			} else {
				c, e = a.DB.Auth(r.Context(), id, token)
			}
			if errors.Is(e, sql.ErrNoRows) {
				return nil, forbidden
			}
			if e != nil {
				return nil, e
			}
			if e = a.chargeProject(w, id, c.Budget); e != nil {
				return nil, e
			}
			start := time.Now()
			v, err := fn(r, c)
			a.observe(id, r.Pattern, start, err)
			return v, err
		}
	}
	for _, r := range []struct {
		p string
		h projectEndpoint
	}{
		{"GET /secrets", a.secrets}, {"PUT /secrets/{name}", a.secrets}, {"DELETE /secrets/{name}", a.secrets}, {"GET /cache/{namespace}/{key}", a.cacheEndpoint}, {"PUT /cache/{namespace}/{key}", a.cacheEndpoint}, {"DELETE /cache/{namespace}/{key}", a.cacheEndpoint},
		{"POST /schema/removals/plan", a.removalEndpoint}, {"POST /schema/removals/apply", a.removalEndpoint},
		{"GET /catalog/{resource}/snapshot", a.catalogSnapshot},
		{"GET /write-fence", a.writeFence}, {"PUT /write-fence", a.writeFence}, {"GET /write-fence/continuity", a.fenceContinuity},
		{"GET /role-reviews", a.pendingRoleReviews},
		{"GET /users/{user}/role", a.accountRole}, {"PUT /users/{user}/role", a.accountRole}, {"DELETE /users/{user}/role", a.accountRole},
		{"POST /notifications", a.noticeEndpoint}, {"GET /notifications", a.noticeEndpoint}, {"POST /notifications/{notice}/read", a.noticeEndpoint},
		{"POST /jobs", a.jobsEndpoint}, {"GET /jobs/{job}", a.jobsEndpoint}, {"POST /jobs/claim", a.jobsEndpoint}, {"POST /jobs/{job}/{action}", a.jobsEndpoint},
		{"GET /releases/{sha256}", a.releaseReceipt},
		{"POST /schedules/tick", a.tick}, {"GET /metrics", a.projectMetrics}, {"GET /events", a.events}, {"POST /query", a.queryRecords}, {"GET /export", a.exportProject}, {"POST /import", a.importProject}, {"POST /functions/{name}", a.functionEndpoint}, {"POST /files/{object}/s3/{action}", a.mirrorEndpoint}, {"POST /files", a.filesEndpoint}, {"GET /files", a.filesEndpoint}, {"GET /files/{object}", a.filesEndpoint}, {"DELETE /files/{object}", a.filesEndpoint}, {"POST /batch", a.batch}, {"GET /versions/{version}", a.version}, {"GET /schema", a.schema}, {"POST /schema", a.change}, {"POST /schema/plan", a.change}, {"POST /freeze", a.freeze}, {"POST /releases", a.release}, {"GET /versions", a.history}, {"GET /audit", a.history}, {"GET /openapi", a.openapi}, {"POST /keys", a.keys}, {"GET /keys", a.keys}, {"DELETE /keys/{key}", a.keys},
		{"POST /operations/{op}", a.data}, {"POST /integrations/{provider}/{op}", a.integration},
		{"GET /data/{resource}", a.data}, {"POST /data/{resource}", a.data}, {"GET /data/{resource}/{record}", a.data}, {"PATCH /data/{resource}/{record}", a.data}, {"DELETE /data/{resource}/{record}", a.data},
	} {
		m, path, _ := strings.Cut(r.p, " ")
		add(m+" /v1/projects/{id}"+path, secure(r.h))
	}
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) { errResponse(w, absent) })
	origins := map[string]bool{}
	for _, o := range strings.Split(os.Getenv("NEXUS_CORS_ORIGINS"), ",") {
		if o = strings.TrimSpace(o); o != "" && o != "*" && o != "null" {
			origins[o] = true
		}
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if o := r.Header.Get("Origin"); o != "" && origins[o] {
			w.Header().Add("Vary", "Origin")
			w.Header().Set("Access-Control-Allow-Origin", o)
			w.Header().Set("Access-Control-Allow-Headers", "Authorization, Content-Type, Idempotency-Key")
			w.Header().Set("Access-Control-Expose-Headers", "Retry-After")
			w.Header().Set("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
			if r.Method == "OPTIONS" {
				w.WriteHeader(http.StatusNoContent)
				return
			}
		}
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Referrer-Policy", "no-referrer")
		ip, _, _ := net.SplitHostPort(r.RemoteAddr)
		if !a.allowed("ip:"+ip, 240000) {
			w.Header().Set("Retry-After", "60")
			errResponse(w, fail(429, "rate_limited", "Request budget exhausted."))
			return
		}
		limit := int64(1 << 20)
		if strings.HasSuffix(r.URL.Path, "/releases") {
			limit = 6 << 20
		}
		if strings.HasSuffix(r.URL.Path, "/import") {
			limit = maxTransferBytes
		}
		r.Body = http.MaxBytesReader(w, r.Body, limit)
		mux.ServeHTTP(w, r)
	})
}

type projectEndpoint func(*http.Request, store.Credential) (any, error)

func (a *API) create(_ http.ResponseWriter, r *http.Request) (any, error) {
	var b struct {
		Name string `json:"name"`
	}
	if e := strict(r, &b); e != nil {
		return nil, e
	}
	b.Name = strings.TrimSpace(b.Name)
	if b.Name == "" || len(b.Name) > 120 {
		return nil, invalid
	}
	var idem string
	if values := r.Header.Values("Idempotency-Key"); len(values) > 0 {
		if len(values) != 1 || len(values[0]) == 0 || len(values[0]) > 128 {
			return nil, invalid
		}
		for _, c := range values[0] {
			if c < '!' || c > '~' {
				return nil, invalid
			}
		}
		idem = values[0]
	}
	p, k, d, e := a.DB.CreateWithKey(r.Context(), b.Name, idem, a.Root)
	if errors.Is(e, store.ErrCreationConflict) {
		return nil, fail(409, "idempotency_conflict", "This key was used to create a project with another name.")
	}
	if e != nil {
		return nil, e
	}
	if k == "" || d == "" {
		return map[string]any{"id": p.ID, "name": p.Name, "credentials_available": false}, nil
	}
	return map[string]any{"id": p.ID, "name": p.Name, "key": k, "deploy_key": d}, nil
}
func (a *API) list(_ http.ResponseWriter, r *http.Request) (any, error) {
	rows, e := a.DB.Control.QueryContext(r.Context(), "SELECT id,name,status FROM nexus_control.projects ORDER BY created_at DESC LIMIT 500")
	if e != nil {
		return nil, e
	}
	defer rows.Close()
	out := []store.Project{}
	for rows.Next() {
		var p store.Project
		if e = rows.Scan(&p.ID, &p.Name, &p.Status); e != nil {
			return nil, e
		}
		out = append(out, p)
	}
	return out, rows.Err()
}
func (a *API) patch(_ http.ResponseWriter, r *http.Request) (any, error) {
	var b struct {
		Name   *string `json:"name"`
		Status *string `json:"status"`
		Budget *int    `json:"rate_limit_per_minute"`
	}
	if e := strict(r, &b); e != nil {
		return nil, e
	}
	if b.Name == nil && b.Status == nil && b.Budget == nil || b.Budget != nil && (*b.Budget < 1 || *b.Budget > 1000000) || b.Name != nil && (strings.TrimSpace(*b.Name) == "" || len(*b.Name) > 120) || b.Status != nil && *b.Status != "active" && *b.Status != "archived" {
		return nil, invalid
	}
	res, e := a.DB.Control.ExecContext(r.Context(), "UPDATE nexus_control.projects SET name=COALESCE($1,name),status=COALESCE($2,status),rate_limit=COALESCE($4,rate_limit) WHERE id=$3 AND status IN ('active','archived')", b.Name, b.Status, r.PathValue("id"), b.Budget)
	if e != nil {
		return nil, e
	}
	n, _ := res.RowsAffected()
	if n == 0 {
		return nil, absent
	}
	return map[string]bool{"updated": true}, nil
}
func (a *API) keys(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	id := r.PathValue("id")
	ctx := r.Context()
	switch r.Method {
	case "GET":
		rows, e := a.DB.Control.QueryContext(ctx, "SELECT id,role,created_at FROM nexus_control.keys WHERE project=$1 ORDER BY created_at", id)
		if e != nil {
			return nil, e
		}
		defer rows.Close()
		out := []store.Credential{}
		for rows.Next() {
			var k store.Credential
			if e = rows.Scan(&k.ID, &k.Role, &k.Created); e != nil {
				return nil, e
			}
			out = append(out, k)
		}
		return out, rows.Err()
	case "DELETE":
		res, e := a.DB.Control.ExecContext(ctx, "DELETE FROM nexus_control.keys WHERE project=$1 AND id=$2 AND role<>'deploy' AND id<>$3", id, r.PathValue("key"), c.ID)
		if e != nil {
			return nil, e
		}
		n, _ := res.RowsAffected()
		if n == 0 {
			return nil, absent
		}
		return map[string]bool{"revoked": true}, nil
	default:
		var b struct {
			Role string `json:"role"`
		}
		if e := strict(r, &b); e != nil {
			return nil, e
		}
		if b.Role != "scheduler" && b.Role != "reader" && b.Role != "writer" && b.Role != "editor" && !roleName.MatchString(b.Role) {
			return nil, invalid
		}
		key, kid, e := store.Issue(ctx, a.DB.Control, id, b.Role)
		return map[string]string{"key": key, "id": kid, "role": b.Role}, e
	}
}
