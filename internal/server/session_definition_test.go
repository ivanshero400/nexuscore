package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http/httptest"
	"os"
	"slices"
	"testing"

	"nexuscore/internal/engine"
	"nexuscore/internal/release"
	"nexuscore/internal/store"
)

func TestSessionAccessCompiler(t *testing.T) {
	for _, value := range []string{`"owner"`, `"editor"`, `""`, "null", "false", "{}"} {
		if err := ValidateDefinition([]byte(`{"resources":[],"session_access":` + value + `}`)); err == nil {
			t.Errorf("accepted unsupported session_access %s", value)
		}
	}
	legacy := Definition{Spec: engine.Spec{Resources: []engine.Resource{}}}
	assigned := legacy
	assigned.SessionAccess = assignedRoleAccess
	req := httptest.NewRequest("POST", "/", nil)
	changes, digest, err := check(req, state{Spec: legacy}, 0, assigned)
	if err != nil || !slices.Contains(changes, "require a named role for session data access") {
		t.Fatalf("enabling assignments produced changes %q, error %v", changes, err)
	}
	oldDigest, err := release.Digest(legacy)
	if err != nil || oldDigest != "8503f26a4b4fdccf191f0fa6909cc47c2ec137fd81d6821af47bd0e122992b12" || digest == oldDigest {
		t.Fatalf("incompatible legacy digest %q or identical assigned-role digest %q", oldDigest, digest)
	}
	enabling := reviewSessionAccess(legacy, assigned)
	disabling := reviewSessionAccess(assigned, legacy)
	if enabling == nil || enabling.ModeChange != "require_assignment" || enabling.ClearAllAssignments ||
		disabling == nil || disabling.ModeChange != "restore_owner_access" || !disabling.ClearAllAssignments {
		t.Fatalf("incorrect assignment review: enabling %+v, disabling %+v", enabling, disabling)
	}
	assigned.Policies = engine.Policies{"seller": {}, "customer": {}, "reviewer": {}}
	remaining := assigned
	remaining.Policies = engine.Policies{"customer": {}}
	review := reviewSessionAccess(assigned, remaining)
	if review == nil || !slices.Equal(review.RevokedRoles, []string{"reviewer", "seller"}) || review.ClearAllAssignments {
		t.Fatalf("unexpected review of removed roles: %+v", review)
	}
	if reviewSessionAccess(remaining, remaining) != nil {
		t.Error("unchanged access settings triggered an assignment review")
	}
}

func TestActiveSessionDefinitionFormat(t *testing.T) {
	legacy := Definition{Spec: engine.Spec{Resources: []engine.Resource{}}}
	version, active, err := encodeStoredDefinition(legacy)
	if err != nil || !bytes.Equal(version, active) || string(active) != `{"resources":[]}` {
		t.Fatalf("unexpected legacy state %s, error %v", active, err)
	}
	if _, err := decodeStoredDefinition(active); err != nil {
		t.Fatalf("existing untagged state unreadable: %v", err)
	}

	optedIn := legacy
	optedIn.SessionAccess = assignedRoleAccess
	optedIn.Policies = engine.Policies{"seller": {"books": {Match: map[string]any{"price": json.Number("9007199254740993")}}}}
	version, active, err = encodeStoredDefinition(optedIn)
	if err != nil {
		t.Fatal(err)
	}
	// The previous API loaded nexus.state.spec into an object and could not
	// enforce the membership policy. Its decoder must refuse this active row.
	var obsolete struct{ engine.Spec }
	if err := json.Unmarshal(active, &obsolete); err == nil {
		t.Fatal("previous API accepted the opted-in active row as a legacy policy")
	}
	var exported Definition
	if err := json.Unmarshal(version, &exported); err != nil || exported.SessionAccess != assignedRoleAccess {
		t.Fatalf("public history format changed: %s", version)
	}
	reloaded, err := decodeStoredDefinition(active)
	if err != nil || reloaded.SessionAccess != assignedRoleAccess || reloaded.Policies["seller"]["books"].Match["price"] != json.Number("9007199254740993") {
		t.Fatalf("assigned definition changed on reload: %+v, %v", reloaded, err)
	}
	for _, invalidState := range []string{
		string(version), `null`, `{}`, `[]`, `["future",{"resources":[]}]`,
		`["nexus.session_roles.v1"]`, `["nexus.session_roles.v1",{"resources":[]}]`,
		`["nexus.session_roles.v1",{"resources":[],"session_access":"assigned_role"},{}]`,
		`["nexus.session_roles.v1",{"resources":[],"session_access":"assigned_role","future_rule":true}]`,
	} {
		if _, err := decodeStoredDefinition([]byte(invalidState)); err == nil {
			t.Errorf("accepted an invalid stored session policy %s", invalidState)
		}
	}
}

func TestSessionAccessDevelopmentPlanPreservesAssignments(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires a disposable PostgreSQL instance")
	}
	ctx := context.Background()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("cannot open the disposable database")
	}
	defer db.Close()
	project, editor, _, err := db.Create(ctx, "role plan rollback")
	if err != nil {
		t.Fatal(err)
	}
	handler := (&API{DB: db}).Handler()
	call := func(method, suffix string, body any) map[string]any {
		t.Helper()
		raw, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		req := httptest.NewRequest(method, "/v1/projects/"+project.ID+suffix, bytes.NewReader(raw))
		req.Header.Set("Authorization", "Bearer "+editor)
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		var response map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &response); err != nil || rec.Code != 200 {
			t.Fatalf("%s %s returned %d", method, suffix, rec.Code)
		}
		return response
	}
	current := Definition{Spec: engine.Spec{Resources: []engine.Resource{}}, SessionAccess: assignedRoleAccess, Policies: engine.Policies{"seller": {}}}
	call("POST", "/schema", map[string]any{"base_version": 0, "spec": current})
	tenant, err := db.DB(project.ID, false)
	if err != nil {
		t.Fatal(err)
	}
	var user string
	if err = tenant.QueryRowContext(ctx, "INSERT INTO nexus.auth_users DEFAULT VALUES RETURNING id").Scan(&user); err != nil {
		t.Fatal(err)
	}
	access := "/users/" + user + "/role"
	call("PUT", access, map[string]string{"role": "seller"})
	withoutSeller := current
	withoutSeller.Policies = nil
	legacy := current
	legacy.SessionAccess = ""
	for _, next := range []Definition{withoutSeller, legacy} {
		plan := call("POST", "/schema/plan", map[string]any{"base_version": 1, "spec": next})
		if plan["simulated"] != true || plan["session_access_review"] == nil {
			t.Fatal("plan did not simulate and describe its effects")
		}
		if role := call("GET", access, nil)["role"]; role != "seller" {
			t.Fatalf("development plan changed the assignment to %v", role)
		}
	}
	var prunes int
	if err := tenant.QueryRowContext(ctx, "SELECT count(*) FROM nexus.audit WHERE event LIKE 'account_role.pruned %'").Scan(&prunes); err != nil || prunes != 0 {
		t.Fatalf("development plan left audit events: count=%d, err=%v", prunes, err)
	}
}
