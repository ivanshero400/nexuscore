package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"slices"
	"strings"
	"time"

	"nexuscore/internal/engine"
	"nexuscore/internal/integrations"
	"nexuscore/internal/release"
	"nexuscore/internal/store"
	"nexuscore/internal/workflow"
)

type Definition struct {
	SessionAccess sessionAccessMode   `json:"session_access,omitempty"`
	Triggers      map[string]Trigger  `json:"triggers,omitempty"`
	Schedules     map[string]Schedule `json:"schedules,omitempty"`
	engine.Spec
	Policies  engine.Policies `json:"policies,omitempty"`
	Functions Functions       `json:"functions,omitempty"`
	Workflows workflow.Spec   `json:"workflows,omitempty"`
}
type state struct {
	Target  string     `json:"release_target"`
	Version int        `json:"version"`
	Mode    string     `json:"mode"`
	Spec    Definition `json:"spec"`
	Digest  string     `json:"digest,omitempty"`
}

func fetch(ctx context.Context, t *sql.Tx) (state, error) {
	var s state
	var b []byte
	e := t.QueryRowContext(ctx, "SELECT version,mode,spec,digest,release_target FROM nexus.state WHERE singleton").Scan(&s.Version, &s.Mode, &b, &s.Digest, &s.Target)
	if e == nil {
		s.Spec, e = decodeStoredDefinition(b)
	}
	return s, e
}
func (a *API) transaction(r *http.Request, migration bool, f func(*sql.Tx, state) (any, error)) (any, error) {
	ctx := r.Context()
	t, e := a.DB.Begin(ctx, r.PathValue("id"), migration)
	if e != nil {
		return nil, e
	}
	defer t.Rollback()
	lock := "SELECT pg_advisory_xact_lock_shared(691142)"
	if migration {
		lock = "SELECT pg_advisory_xact_lock(691142)"
	}
	if _, e = t.ExecContext(ctx, lock); e != nil {
		return nil, e
	}
	s, e := fetch(ctx, t)
	if e != nil {
		return nil, e
	}
	result, e := f(t, s)
	if e != nil {
		return nil, e
	}
	if e = t.Commit(); e != nil {
		return nil, e
	}
	return result, nil
}
func visible(s state, role, resource, actor string) (state, error) {
	alias, custom := strings.CutPrefix(role, "role:")
	sessionAlias, session := strings.CutPrefix(role, "session:")
	visibleToSession := map[string]bool{}
	if session {
		alias, custom = sessionAlias, true
		for _, res := range s.Spec.Resources {
			grant, granted := s.Spec.Policies[alias][res.Name]
			visibleToSession[res.Name] = granted && grant.AllowsOwner(res, actor)
		}
	}
	if !custom && role != "user" && role != "editor" && role != "deploy" && role != "reader" && role != "writer" {
		return s, forbidden
	}
	out := []engine.Resource{}
	for _, res := range s.Spec.Resources {
		if resource != "" && res.Name != resource {
			continue
		}
		grant, allowed := s.Spec.Policies[alias][res.Name]
		if custom && !allowed || session && !visibleToSession[res.Name] || role == "user" && res.OwnerField == "" {
			continue
		}
		fields := []engine.Field{}
		for _, f := range res.Fields {
			if custom && !slices.Contains(grant.Fields, f.Name) {
				continue
			}
			if session && f.References != "" && !visibleToSession[f.References] {
				f.References = ""
			}
			if !f.Private || role == "editor" || role == "deploy" {
				fields = append(fields, f)
			}
		}
		if role != "editor" && role != "deploy" {
			res.OwnerField = ""
			res.Indexes = nil
		}
		res.Fields = fields
		out = append(out, res)
	}
	if len(out) == 0 && resource != "" {
		return s, absent
	}
	s.Spec.Resources = out
	if resource != "" || role != "editor" && role != "deploy" {
		s.Spec.Triggers = nil
		s.Spec.Schedules = nil
		s.Spec.Policies = nil
		s.Spec.Workflows = nil
		s.Spec.Functions = nil
	}
	return s, nil
}
func (a *API) schema(r *http.Request, c store.Credential) (any, error) {
	q := r.URL.Query()
	resource := q.Get("resource")
	selection := q.Get("fields")
	if selection != "" && resource == "" {
		return nil, invalid
	}
	return a.transaction(r, false, func(t *sql.Tx, s state) (any, error) {
		role, e := effectiveSessionRole(r.Context(), t, s, c)
		if e != nil {
			return nil, e
		}
		v, e := visible(s, role, resource, c.ID)
		if e != nil || selection == "" {
			return v, e
		}
		requested := map[string]bool{}
		for _, name := range strings.Split(selection, ",") {
			requested[name] = true
		}
		fields := []engine.Field{}
		for _, f := range v.Spec.Resources[0].Fields {
			if requested[f.Name] {
				fields = append(fields, f)
				delete(requested, f.Name)
			}
		}
		if len(requested) > 0 {
			return nil, invalid
		}
		v.Spec.Resources[0].Fields = fields
		v.Spec.Resources[0].Indexes = nil
		return v, nil
	})
}

type proposal struct {
	BaseVersion *int        `json:"base_version"`
	Spec        *Definition `json:"spec"`
}

func validateDefinitionModules(spec Definition) error {
	if err := spec.SessionAccess.validate(); err != nil {
		return err
	}
	if e := workflow.Validate(spec.Workflows, spec.Spec); e != nil {
		return e
	}
	if e := engine.ValidatePolicies(spec.Spec, spec.Policies); e != nil {
		return e
	}
	if e := validateAutomation(spec); e != nil {
		return e
	}
	return validateFunctions(spec.Functions)
}
func check(r *http.Request, s state, base int, newSpec Definition) ([]string, string, error) {
	if base != s.Version {
		return nil, "", fail(409, "version_conflict", "Fetch the current version and plan the change again.")
	}
	if newSpec.Resources == nil {
		return nil, "", fail(400, "missing_resources", "Provide a resources array.")
	}
	changes, e := engine.Changes(s.Spec.Spec, newSpec.Spec)
	if e != nil {
		return nil, "", e
	}
	if e = validateDefinitionModules(newSpec); e != nil {
		return nil, "", e
	}
	if e = preflightFunctions(r, s.Spec.Functions, newSpec.Functions); e != nil {
		return nil, "", e
	}
	oldAuto, _ := release.Digest([]any{s.Spec.Triggers, s.Spec.Schedules})
	newAuto, _ := release.Digest([]any{newSpec.Triggers, newSpec.Schedules})
	if oldAuto != newAuto {
		changes = append(changes, "update triggers and schedules")
	}
	oldPol, _ := release.Digest(s.Spec.Policies)
	newPol, _ := release.Digest(newSpec.Policies)
	if oldPol != newPol {
		changes = append(changes, "update access policies")
	}
	if newSpec.SessionAccess != s.Spec.SessionAccess {
		if newSpec.SessionAccess == assignedRoleAccess {
			changes = append(changes, "require a named role for session data access")
		} else {
			changes = append(changes, "restore owner-based session data access and clear account roles")
		}
	}
	if functionChanges(s.Spec.Functions, newSpec.Functions) {
		changes = append(changes, "update function definitions")
	}
	old, _ := release.Digest(s.Spec.Workflows)
	newW, e := release.Digest(newSpec.Workflows)
	if e != nil {
		return nil, "", e
	}
	if old != newW {
		changes = append(changes, "update workflow definitions")
	}
	hash, e := release.Digest(newSpec)
	return changes, hash, e
}
func audit(ctx context.Context, t *sql.Tx, action string) error {
	_, e := t.ExecContext(ctx, "INSERT INTO nexus.audit(event) VALUES($1)", action)
	return e
}
func apply(ctx context.Context, t *sql.Tx, s state, spec Definition, digest string) (state, error) {
	if digest == s.Digest {
		return s, nil
	}
	if e := engine.Apply(ctx, t, s.Spec.Spec, spec.Spec); e != nil {
		return s, e
	}
	return saveDefinition(ctx, t, s, spec, digest)
}
func saveDefinition(ctx context.Context, t *sql.Tx, s state, spec Definition, digest string) (state, error) {
	if err := pruneAccountRoles(ctx, t, s.Spec, spec); err != nil {
		return s, err
	}
	version, active, e := encodeStoredDefinition(spec)
	if e != nil {
		return s, e
	}
	s.Spec = spec
	s.Version++
	s.Digest = digest
	if _, e = t.ExecContext(ctx, "UPDATE nexus.state SET spec=$1,version=$2,digest=$3 WHERE singleton", active, s.Version, digest); e != nil {
		return s, e
	}
	if _, e = t.ExecContext(ctx, "INSERT INTO nexus.versions(version,spec,digest) VALUES($1,$2,$3)", s.Version, version, digest); e != nil {
		return s, e
	}
	return s, audit(ctx, t, "schema.applied")
}
func (a *API) change(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	var p proposal
	if e := strict(r, &p); e != nil || p.Spec == nil || p.BaseVersion == nil {
		return nil, invalid
	}
	dry := strings.HasSuffix(r.URL.Path, "/plan")
	return a.transaction(r, true, func(t *sql.Tx, s state) (any, error) {
		if s.Mode != "development" && !dry {
			return nil, fail(409, "production_frozen", "Submit a signed release through the deployment endpoint.")
		}
		diff, digest, e := check(r, s, *p.BaseVersion, *p.Spec)
		if e != nil {
			return nil, e
		}
		if dry {
			simulated := false
			if s.Mode == "development" {
				if _, e = t.ExecContext(r.Context(), "SAVEPOINT simulation"); e != nil {
					return nil, e
				}
				if e = engine.Apply(r.Context(), t, s.Spec.Spec, p.Spec.Spec); e != nil {
					return nil, e
				}
				if e = pruneAccountRoles(r.Context(), t, s.Spec, *p.Spec); e != nil {
					return nil, e
				}
				if _, e = t.ExecContext(r.Context(), "ROLLBACK TO SAVEPOINT simulation"); e != nil {
					return nil, e
				}
				simulated = true
			}
			plan := map[string]any{"simulated": simulated, "base_version": s.Version, "changes": diff, "digest": digest, "requires_signed_release": s.Mode != "development"}
			if review := reviewSessionAccess(s.Spec, *p.Spec); review != nil {
				plan["session_access_review"] = review
			}
			return plan, nil
		}
		return apply(r.Context(), t, s, *p.Spec, digest)
	})
}
func (a *API) freeze(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	keys, e := a.releaseKeys(r.Context(), a.DB.Control)
	if e != nil {
		return nil, e
	}
	if len(keys) == 0 {
		return nil, fail(409, "release_trust_required", "Configure a release verification key before freezing.")
	}
	return a.transaction(r, true, func(t *sql.Tx, s state) (any, error) {
		if s.Mode == "production" {
			return s, nil
		}
		if e := s.Spec.SessionAccess.validate(); e != nil {
			return nil, e
		}
		if e := validateFunctions(s.Spec.Functions); e != nil {
			return nil, e
		}
		if e := preflightFunctions(r, nil, s.Spec.Functions); e != nil {
			return nil, e
		}
		s.Mode = "production"
		if _, e := t.ExecContext(r.Context(), "UPDATE nexus.state SET mode='production' WHERE singleton"); e != nil {
			return nil, e
		}
		return s, audit(r.Context(), t, "project.frozen")
	})
}
func (a *API) release(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "deploy" {
		return nil, forbidden
	}
	var env release.Envelope
	if e := strict(r, &env); e != nil {
		return nil, e
	}
	// Hold a shared policy lock until the project transaction commits. A key
	// revocation returns only after releases admitted by its previous set finish.
	guard, e := a.DB.Control.BeginTx(r.Context(), nil)
	if e != nil {
		return nil, e
	}
	defer guard.Rollback()
	if _, e = guard.ExecContext(r.Context(), "SET LOCAL lock_timeout='5s'; SELECT pg_advisory_xact_lock_shared(6819342270)"); e != nil {
		return nil, e
	}
	keys, e := a.releaseKeys(r.Context(), guard)
	if e != nil {
		return nil, e
	}
	m, e := release.VerifyAuthorized(env, keys, time.Now())
	if e != nil || m.Project != r.PathValue("id") {
		return nil, fail(403, "invalid_release", "Release verification or target validation failed.")
	}
	var spec Definition
	d := json.NewDecoder(bytes.NewReader(m.Spec))
	d.DisallowUnknownFields()
	d.UseNumber()
	if e = d.Decode(&spec); e != nil {
		return nil, invalid
	}
	return a.transaction(r, true, func(t *sql.Tx, s state) (any, error) {
		if s.Target != m.Environment {
			return nil, fail(403, "invalid_release", "The signed release targets a different environment.")
		}
		if s.Mode != "production" {
			return nil, fail(409, "not_frozen", "Freeze the project before deploying a release.")
		}
		var n int
		e := t.QueryRowContext(r.Context(), "SELECT version FROM nexus.receipts WHERE digest=$1", env.SHA256).Scan(&n)
		if e == nil {
			return map[string]any{"version": n, "replayed": true}, nil
		}
		if !errors.Is(e, sql.ErrNoRows) {
			return nil, e
		}
		if m.BaseDigest != s.Digest {
			return nil, fail(409, "version_conflict", "The signed base digest does not match the installed definition.")
		}
		next, e := applySignedDefinition(r, t, s, m.BaseVersion, spec)
		if e != nil {
			return nil, e
		}
		if _, e = t.ExecContext(r.Context(), "INSERT INTO nexus.receipts(digest,version) VALUES($1,$2)", env.SHA256, next.Version); e != nil {
			return nil, e
		}
		return next, audit(r.Context(), t, "release.applied")
	})
}

func (a *API) releaseReceipt(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" && c.Role != "deploy" {
		return nil, forbidden
	}
	digest := r.PathValue("sha256")
	if len(digest) != 2*sha256.Size || strings.Trim(digest, "0123456789abcdef") != "" {
		return nil, fail(400, "invalid_receipt_digest", "Supply the signed manifest's lowercase SHA-256 digest.")
	}
	ctx := r.Context()
	// Existing projects grant receipt access to the migrator. Restrict its
	// transaction before reading, without taking the project's schema lock.
	tx, err := a.DB.Begin(ctx, r.PathValue("id"), true)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, "SET TRANSACTION READ ONLY"); err != nil {
		return nil, err
	}
	var version int
	err = tx.QueryRowContext(ctx, "SELECT version FROM nexus.receipts WHERE digest=$1", digest).Scan(&version)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, fail(404, "release_receipt_not_found", "No committed receipt was found for this manifest in this project.")
	}
	if err != nil {
		return nil, err
	}
	return obj{"sha256": digest, "version": version}, tx.Commit()
}

func (a *API) history(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" && c.Role != "deploy" {
		return nil, forbidden
	}
	return a.transaction(r, false, func(t *sql.Tx, _ state) (any, error) {
		versions := strings.HasSuffix(r.URL.Path, "/versions")
		q := "SELECT event,at FROM nexus.audit ORDER BY id DESC LIMIT 100"
		if versions {
			q = "SELECT version,digest,applied_at FROM nexus.versions ORDER BY version DESC LIMIT 100"
		}
		rows, e := t.QueryContext(r.Context(), q)
		if e != nil {
			return nil, e
		}
		defer rows.Close()
		out := []any{}
		for rows.Next() {
			var ts time.Time
			var label string
			var v int
			if versions {
				e = rows.Scan(&v, &label, &ts)
				out = append(out, map[string]any{"version": v, "digest": label, "at": ts})
			} else {
				e = rows.Scan(&label, &ts)
				out = append(out, map[string]any{"event": label, "at": ts})
			}
			if e != nil {
				return nil, e
			}
		}
		return out, rows.Err()
	})
}
func (a *API) data(r *http.Request, c store.Credential) (any, error) {
	op := r.PathValue("op")
	if op != "" {
		if c.Role != "editor" && c.Role != "operation:"+op {
			return nil, forbidden
		}
	} else if !strings.HasPrefix(c.Role, "role:") && c.Role != "user" && c.Role != "editor" && c.Role != "writer" && !(c.Role == "reader" && r.Method == "GET") {
		return nil, forbidden
	}
	var body map[string]any
	var e error
	if r.Method == "POST" || r.Method == "PATCH" {
		body, e = readObject(r)
		if e != nil {
			return nil, e
		}
	}
	idem := r.Header.Get("Idempotency-Key")
	if len(idem) > 128 {
		return nil, invalid
	}
	return a.transaction(r, false, func(t *sql.Tx, s state) (any, error) {
		ctx := r.Context()
		role, err := effectiveSessionRole(ctx, t, s, c)
		if err != nil {
			return nil, err
		}
		sessionAlias, assigned := strings.CutPrefix(role, "session:")
		resource := r.PathValue("resource")
		if assigned {
			grant, ok := s.Spec.Policies[sessionAlias][resource]
			if !ok || !slices.Contains(grant.Methods, r.Method) {
				return nil, forbidden
			}
		}
		cache := idem != "" && r.Method != "GET"
		guardReceipt := assigned && cache && (r.Method == http.MethodPost || r.Method == http.MethodPatch)
		query := r.URL.Query()
		var sig string
		if cache {
			input := []any{s.Version, r.Method, r.URL.RequestURI(), body}
			if assigned {
				input = append(input, role)
			}
			sig, e = release.Digest(input)
			if e != nil {
				return nil, e
			}
			if _, e = t.ExecContext(ctx, "SELECT pg_advisory_xact_lock(hashtextextended($1,0))", c.ID+"/"+idem); e != nil {
				return nil, e
			}
			var existing string
			var raw json.RawMessage
			e = t.QueryRowContext(ctx, "SELECT signature,result FROM nexus.idempotency WHERE actor=$1 AND key=$2", c.ID, idem).Scan(&existing, &raw)
			if e == nil {
				if existing != sig {
					return nil, fail(409, "idempotency_conflict", "The key is bound to another request or schema version.")
				}
				if guardReceipt {
					return replaySessionReceipt(ctx, t, s.Spec.Spec, s.Spec.Policies[sessionAlias][resource], c.ID, resource, r.Method, raw)
				}
				return raw, nil
			}
			if !errors.Is(e, sql.ErrNoRows) {
				return nil, e
			}
		}
		hideReceiptID := false
		if guardReceipt {
			hideReceiptID = addSessionReceiptID(query)
		}
		var result any
		if op != "" {
			result, e = workflow.Run(ctx, t, s.Spec.Workflows, s.Spec.Spec, op, body)
		} else if assigned {
			result, e = engine.SessionPolicyRecords(ctx, t, s.Spec.Spec, s.Spec.Policies, sessionAlias, c.ID, resource, r.PathValue("record"), r.Method, query, body)
		} else if role, ok := strings.CutPrefix(c.Role, "role:"); ok {
			g, ok := s.Spec.Policies[role][r.PathValue("resource")]
			if !ok {
				return nil, forbidden
			}
			result, e = engine.RecordsWithGrant(ctx, t, s.Spec.Spec, g, r.PathValue("resource"), r.PathValue("record"), r.Method, query, body)
		} else if c.Role == "user" {
			result, e = engine.RecordsForUser(ctx, t, s.Spec.Spec, r.PathValue("resource"), r.PathValue("record"), r.Method, query, body, c.ID)
		} else {
			result, e = engine.Records(ctx, t, s.Spec.Spec, r.PathValue("resource"), r.PathValue("record"), r.Method, query, body, c.Role == "editor")
		}
		if e != nil {
			return nil, e
		}
		if r.Method != "GET" {
			touched := map[string]bool{r.PathValue("resource"): true}
			if op != "" {
				for _, step := range s.Spec.Workflows[op].Steps {
					touched[step.Resource] = true
				}
			}
			if e = publish(r, t, s, touched); e != nil {
				return nil, e
			}
			if e = audit(ctx, t, "data."+r.Method+" "+r.PathValue("resource")+op); e != nil {
				return nil, e
			}
		}
		if cache {
			var raw []byte
			if guardReceipt {
				raw, e = encodeSessionReceipt(result, hideReceiptID)
			} else {
				raw, e = json.Marshal(result)
			}
			if e != nil {
				return nil, e
			}
			_, e = t.ExecContext(ctx, "INSERT INTO nexus.idempotency(actor,key,signature,result) VALUES($1,$2,$3,$4)", c.ID, idem, sig, raw)
			if e != nil {
				return nil, e
			}
		}
		return result, nil
	})
}
func (a *API) integration(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	in, e := readObject(r)
	if e != nil {
		return nil, e
	}
	result, e := integrations.Execute(integrations.WithProject(a.secretContext(r.Context()), r.PathValue("id")), r.PathValue("provider"), r.PathValue("op"), in, r.Header.Get("Idempotency-Key"))
	switch {
	case e == nil:
		return result, nil
	case errors.Is(e, integrations.ErrConfig):
		return nil, fail(503, "provider_unconfigured", "Configure the project provider credentials.")
	case errors.Is(e, integrations.ErrInvalid):
		return nil, invalid
	case errors.Is(e, integrations.ErrOwnership):
		return nil, absent
	case errors.Is(e, integrations.ErrPaymentMismatch):
		return nil, fail(409, "payment_mismatch", "The provider order amount or currency differs from the request. Reconcile the original order before proceeding.")
	case errors.Is(e, integrations.ErrUnknownOutcome):
		return nil, fail(502, "outcome_unknown", "Reconcile or retry using the original idempotency key.")
	default:
		return nil, fail(502, "provider_error", "The provider could not complete the operation.")
	}
}
