package server

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"nexuscore/internal/store"
)

type smsRecoveryReply struct {
	status int
	body   obj
}

func (r smsRecoveryReply) require(t *testing.T, phase string, status int, code string) smsRecoveryReply {
	t.Helper()
	got := ""
	if detail, ok := r.body["error"].(obj); ok {
		got, _ = detail["code"].(string)
		switch got {
		case "identity_unavailable", "invalid_credentials", "auth_rate_limited", "provider_unavailable", "forbidden", "invalid_trust_bundle":
		default:
			got = "other"
		}
	}
	if r.status != status || got != code {
		t.Fatalf("%s: HTTP %d %s, expected HTTP %d %s", phase, r.status, got, status, code)
	}
	if status != 200 && (r.body["challenge"] != nil || r.body["access_token"] != nil) {
		t.Fatalf("%s: error included a credential", phase)
	}
	return r
}

func TestSMSProviderRecovery(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL in NEXUS_TEST_DSN")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	t.Cleanup(cancel)
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("could not open the disposable database")
	}
	t.Cleanup(db.Close)
	pub, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal("could not generate local release trust")
	}
	root := rand.Text()
	core := httptest.NewServer((&API{DB: db, Root: root, Trust: pub}).Handler())
	t.Cleanup(core.Close)
	provider := newSMSRecoveryFixture(t)
	// Route the core client directly to our listener. The separate provider
	// client uses the fixture's verified TLS transport and fixed Twilio hostname.
	transport := &http.Transport{Proxy: nil}
	t.Cleanup(transport.CloseIdleConnections)
	client := &http.Client{Transport: transport, Timeout: 8 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}}
	call := func(method, path, bearer string, input obj) smsRecoveryReply {
		t.Helper()
		var body io.Reader
		if input != nil {
			raw, err := json.Marshal(input)
			if err != nil {
				t.Fatal("could not encode fixture HTTP request")
			}
			body = bytes.NewReader(raw)
		}
		req, err := http.NewRequestWithContext(ctx, method, core.URL+path, body)
		if err != nil {
			t.Fatal("could not construct local HTTP request")
		}
		if input != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		if bearer != "" {
			req.Header.Set("Authorization", "Bearer "+bearer)
		}
		res, err := client.Do(req)
		if err != nil {
			t.Fatal("local core HTTP request failed")
		}
		defer res.Body.Close()
		var out obj
		if json.NewDecoder(io.LimitReader(res.Body, 1<<20)).Decode(&out) != nil {
			t.Fatalf("invalid core JSON: HTTP %d", res.StatusCode)
		}
		return smsRecoveryReply{res.StatusCode, out}
	}
	type tenant struct{ id, auth string }
	const hourlyCap = 7
	provision := func(label string) tenant {
		t.Helper()
		p := call("POST", "/v1/projects", root, obj{"name": label}).require(t, "create project", 200, "").body
		id, _ := p["id"].(string)
		ed, _ := p["key"].(string)
		if id == "" || ed == "" {
			t.Fatal("project provisioning omitted its identity or credential")
		}
		prefix := "/v1/projects/" + id
		t.Cleanup(func() { call("PATCH", prefix, root, obj{"status": "archived"}).require(t, "archive project", 200, "") })
		provider.configureProject(t, id)
		t.Setenv("NEXUS_AUTH_"+strings.ToUpper(id)+"_TWILIO_MAX_PER_HOUR", strconv.Itoa(hourlyCap))
		call("POST", prefix+"/freeze", ed, obj{}).require(t, "freeze project", 200, "")
		if call("GET", prefix+"/schema", ed, nil).require(t, "read project", 200, "").body["mode"] != "production" ||
			call("GET", prefix+"/auth/providers", "", nil).require(t, "discover SMS", 200, "").body["phone"] != true {
			t.Fatal("expected a frozen project with configured phone sign-in")
		}
		return tenant{id, prefix + "/auth/"}
	}
	a, b := provision("sms-recovery-a"), provision("sms-recovery-b")
	const phone = "+12025550101"
	start := func(p tenant) smsRecoveryReply {
		return call("POST", p.auth+"phone_start", "", obj{"phone": phone})
	}
	challenge := func(p tenant, phase string) string {
		t.Helper()
		out := start(p).require(t, phase, 200, "").body
		ch, _ := out["challenge"].(string)
		if ch == "" || len(out) != 1 || provider.code(p.id, phone) == "" {
			t.Fatal("expected one opaque challenge and a separate provider-side SMS code")
		}
		return ch
	}
	finish := func(p tenant, ch, code string) smsRecoveryReply {
		return call("POST", p.auth+"phone_finish", "", obj{"challenge": ch, "code": code})
	}
	type session struct{ bearer, user string }
	signIn := func(p tenant, ch string) session {
		t.Helper()
		out := finish(p, ch, provider.code(p.id, phone)).require(t, "verify SMS code", 200, "").body
		bearer, _ := out["access_token"].(string)
		user, _ := out["user"].(obj)
		uid, _ := user["id"].(string)
		if uid == "" || bearer == "" {
			t.Fatal("approved verification did not issue a user session")
		}
		return session{bearer, uid}
	}
	checkSession := func(p tenant, s session) {
		t.Helper()
		if call("GET", p.auth+"me", s.bearer, nil).require(t, "established session", 200, "").body["id"] != s.user {
			t.Fatal("established session changed users")
		}
	}
	// The hourly cap uses PostgreSQL's clock. Avoid starting the bounded HTTP
	// scenario on the edge of a quota window even if host and DB clocks differ.
	var secondsLeft float64
	if err := db.Control.QueryRowContext(ctx, "SELECT EXTRACT(EPOCH FROM date_trunc('hour', now()) + interval '1 hour' - now())").Scan(&secondsLeft); err != nil {
		t.Fatal("could not determine the disposable database's quota window")
	}
	if secondsLeft <= 20 {
		time.Sleep(time.Duration(secondsLeft*float64(time.Second)) + 100*time.Millisecond)
	}

	chA, chB := challenge(a, "seed A"), challenge(b, "seed B")
	if chA == chB || provider.code(a.id, phone) == provider.code(b.id, phone) {
		t.Fatal("same number must receive distinct project challenges and provider codes")
	}
	finish(b, chA, provider.code(a.id, phone)).require(t, "foreign challenge", 401, "invalid_credentials")
	oldA, oldB := signIn(a, chA), signIn(b, chB)
	if oldA.user == oldB.user || oldA.bearer == oldB.bearer {
		t.Fatal("same phone must map to independent project accounts")
	}
	call("GET", b.auth+"me", oldA.bearer, nil).require(t, "A session in B", 401, "invalid_credentials")
	call("GET", a.auth+"me", oldB.bearer, nil).require(t, "B session in A", 401, "invalid_credentials")

	const unavailable, denied, limited = "identity_unavailable", "invalid_credentials", "auth_rate_limited"
	var outages []int
	for i := 0; i < 3; i++ {
		provider.failNext(a.id, "start", 503)
		checkSession(a, oldA)
		checkSession(b, oldB)
		outages = append(outages, start(a).require(t, "upstream 503 on SMS start", 503, unavailable).status)
		if i == 0 {
			before := provider.stats(a.id)
			other := signIn(b, challenge(b, "neighbour during A outage"))
			if other.user != oldB.user || other.bearer == oldB.bearer || provider.stats(a.id) != before {
				t.Fatal("neighbour recovery used A's provider or changed its own account")
			}
		}
	}
	beforeRecovery := provider.stats(a.id)
	if beforeRecovery.StartAttempts != 4 || beforeRecovery.Unavailable != 3 || beforeRecovery.Pending != 1 {
		t.Fatal("three provider failures must follow one successful initial delivery")
	}
	recoveredChallenge := challenge(a, "fresh start for same phone after three upstream 503s")
	code := provider.code(a.id, phone)
	provider.failNext(a.id, "check", 401)
	configCheck := finish(a, recoveredChallenge, code).require(t, "upstream service check rejected credentials", 503, unavailable)
	provider.failNext(a.id, "check", 429)
	throttledCheck := finish(a, recoveredChallenge, code).require(t, "upstream check throttled", 429, limited)
	wrong := finish(a, recoveredChallenge, "000000").require(t, "incorrect user OTP", 401, denied)
	recovered := signIn(a, recoveredChallenge)
	if recovered.user != oldA.user || recovered.bearer == oldA.bearer {
		t.Fatal("recovery failed to issue a fresh session for the same user")
	}
	beforeReplay := provider.stats(a.id)
	replay := finish(a, recoveredChallenge, code).require(t, "approved challenge replay", 401, denied)
	if provider.stats(a.id) != beforeReplay {
		t.Fatal("locally consumed challenge replay reached the provider")
	}
	provider.failNext(a.id, "start", 401)
	configStart := start(a).require(t, "upstream service start rejected credentials", 503, unavailable)
	provider.failNext(a.id, "start", 429)
	throttledStart := start(a).require(t, "upstream start throttled", 429, limited)
	beforeQuota := provider.stats(a.id)
	quota := start(a).require(t, "local hourly limit after all seven outbound attempts", 429, limited)
	if provider.stats(a.id) != beforeQuota || beforeQuota.StartAttempts != hourlyCap {
		t.Fatal("local hourly budget did not count all outbound starts or made another provider call")
	}
	afterQuotaB := signIn(b, challenge(b, "neighbour after A exhausted its budget"))
	if afterQuotaB.user != oldB.user {
		t.Fatal("neighbour account changed after A exhausted its budget")
	}
	checkSession(a, oldA)
	checkSession(b, oldB)
	checkSession(a, recovered)
	call("GET", "/healthz", "", nil).require(t, "final core health", 200, "")
	fa, fb := provider.stats(a.id), provider.stats(b.id)
	if fa != (smsRecoveryStats{StartAttempts: 7, CheckAttempts: 5, Pending: 2, Approved: 2, WrongCode: 1, Unavailable: 3, Unauthorized: 2, RateLimited: 2}) ||
		fb != (smsRecoveryStats{StartAttempts: 3, CheckAttempts: 3, Pending: 3, Approved: 3}) {
		t.Fatal("provider counters disagree with observed deliveries and verifications")
	}
	metrics := obj{
		"frozen_tenants": 2, "project_hourly_cap": hourlyCap, "a_provider_counts": fa, "b_provider_counts": fb,
		"upstream_503_start_http": outages, "healthy_start_after_outage_http": 200,
		"upstream_401_start_http": configStart.status, "upstream_401_check_http": configCheck.status,
		"upstream_429_start_http": throttledStart.status, "upstream_429_check_http": throttledCheck.status,
		"local_hourly_cap_http": quota.status, "provider_starts_after_cap": fa.StartAttempts - beforeQuota.StartAttempts,
		"wrong_otp_http": wrong.status, "approved_challenge_replay_http": replay.status,
		"recovered_same_project_account": recovered.user == oldA.user, "same_phone_distinct_project_accounts": oldA.user != oldB.user,
		"existing_sessions_verified_during_outage": 2, "neighbour_signins_during_and_after_outage": fb.Approved - 1,
	}
	encoded, err := json.Marshal(metrics)
	if err != nil {
		t.Fatal("could not encode provider counters")
	}
	t.Logf("sms_recovery %s", encoded)
}
