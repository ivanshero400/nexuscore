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
	"testing"
	"time"

	"nexuscore/internal/store"
)

// TestPayPalOrderRecovery drives the editor's HTTP routes against PostgreSQL and
// a local TLS merchant. Both tenants use the same merchant and caller-supplied key.
func TestPayPalOrderRecovery(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL in NEXUS_TEST_DSN")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("could not open the disposable database")
	}
	t.Cleanup(db.Close)
	publicKey, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal("could not initialize release trust")
	}
	root := rand.Text()
	core := httptest.NewServer((&API{DB: db, Root: root, Trust: publicKey}).Handler())
	t.Cleanup(core.Close)
	transport := &http.Transport{Proxy: nil}
	t.Cleanup(transport.CloseIdleConnections)
	client := &http.Client{
		Transport: transport, Timeout: 10 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	merchant := newPayPalRecoveryFixture(t)
	type reply struct {
		status int
		data   obj
		code   string
	}
	call := func(method, path, credential, key string, input obj) reply {
		t.Helper()
		var body io.Reader
		if input != nil {
			raw, err := json.Marshal(input)
			if err != nil {
				t.Fatal("could not encode test request")
			}
			body = bytes.NewReader(raw)
		}
		r, err := http.NewRequest(method, core.URL+path, body)
		if err != nil {
			t.Fatal("could not build local core request")
		}
		r.Header.Set("Authorization", "Bearer "+credential)
		if key != "" {
			r.Header.Set("Idempotency-Key", key)
		}
		if input != nil {
			r.Header.Set("Content-Type", "application/json")
		}
		response, err := client.Do(r)
		if err != nil {
			t.Fatal("local core request failed")
		}
		defer response.Body.Close()
		var data obj
		if err := json.NewDecoder(io.LimitReader(response.Body, 1<<20)).Decode(&data); err != nil {
			t.Fatalf("local core returned invalid JSON (HTTP %d)", response.StatusCode)
		}
		code := ""
		if detail, ok := data["error"].(obj); ok {
			code, _ = detail["code"].(string)
			switch code {
			case "outcome_unknown", "provider_error", "provider_unconfigured", "payment_mismatch", "forbidden", "not_found":
			default:
				code = "other"
			}
		}
		return reply{response.StatusCode, data, code}
	}
	expect := func(phase string, r reply, status int, code string) reply {
		t.Helper()
		if r.status != status || r.code != code {
			t.Fatalf("%s: core returned HTTP %d %s; expected HTTP %d %s", phase, r.status, r.code, status, code)
		}
		return r
	}
	type tenant struct{ path, editor string }
	provision := func(name string) tenant {
		t.Helper()
		p := expect("create tenant", call("POST", "/v1/projects", root, "", obj{"name": name}), 200, "").data
		id, _ := p["id"].(string)
		key, _ := p["key"].(string)
		if id == "" || key == "" {
			t.Fatal("missing newly issued project credentials")
		}
		path := "/v1/projects/" + id
		t.Cleanup(func() {
			expect("archive fixture tenant", call("PATCH", path, root, "", obj{"status": "archived"}), 200, "")
		})
		merchant.configureProject(t, id)
		expect("freeze tenant", call("POST", path+"/freeze", key, "", obj{}), 200, "")
		schema := expect("read frozen tenant", call("GET", path+"/schema", key, "", nil), 200, "").data
		if schema["mode"] != "production" {
			t.Fatal("payment fixture must exercise a frozen project")
		}
		return tenant{path, key}
	}
	a := provision("payment-recovery-a")
	b := provision("payment-recovery-b")
	operation := func(project tenant, name, key string, payload obj) reply {
		t.Helper()
		return call("POST", project.path+"/integrations/paypal/"+name, project.editor, key, payload)
	}
	const createKey = "caller-checkout-1"
	const captureKey = "caller-capture-1"
	createBody := obj{"currency": "USD", "amount_minor": 2405}
	order := func(phase string, result reply, status, id string) string {
		t.Helper()
		row := expect(phase, result, 200, "").data
		orderID, _ := row["id"].(string)
		if orderID == "" || (id != "" && id != orderID) || row["status"] != status ||
			row["currency"] != "USD" || row["amount"] != "24.05" {
			t.Fatalf("%s: order identity, status or amount differed", phase)
		}
		return orderID
	}
	capture := func(phase string, result reply, orderID string) string {
		t.Helper()
		order(phase, result, "COMPLETED", orderID)
		captures, ok := result.data["captures"].([]any)
		if !ok || len(captures) != 1 {
			t.Fatalf("%s: expected one capture", phase)
		}
		row, _ := captures[0].(obj)
		id, _ := row["id"].(string)
		amount, _ := row["amount"].(obj)
		if id == "" || row["status"] != "COMPLETED" || amount["currency_code"] != "USD" || amount["value"] != "24.05" {
			t.Fatalf("%s: expected one completed capture for the original amount", phase)
		}
		return id
	}

	merchant.loseNextCreate()
	first := expect("order persisted before upstream HTTP 408",
		operation(a, "create_order", createKey, createBody), 502, "outcome_unknown")
	afterTimeout := merchant.stats()
	if afterTimeout.CreateAttempts != 1 || afterTimeout.CreateEffects != 1 || afterTimeout.LostCreateResponses != 1 {
		t.Fatal("fixture did not persist exactly one order before the response was lost")
	}
	idA := order("retry original create", operation(a, "create_order", createKey, createBody), "APPROVED", "")
	afterRetry := merchant.stats()
	if afterRetry.CreateAttempts != 2 || afterRetry.CreateEffects != 1 || len(afterRetry.CreateRequestIDs) != 2 ||
		afterRetry.CreateRequestIDs[0] == "" || afterRetry.CreateRequestIDs[0] != afterRetry.CreateRequestIDs[1] {
		t.Fatal("original create retry did not use the same provider key and existing order")
	}
	idB := order("same caller key in second tenant", operation(b, "create_order", createKey, createBody), "APPROVED", "")
	afterSecond := merchant.stats()
	if idB == idA || afterSecond.CreateEffects != 2 || len(afterSecond.CreateRequestIDs) != 3 ||
		afterSecond.CreateRequestIDs[2] == "" || afterSecond.CreateRequestIDs[0] == afterSecond.CreateRequestIDs[2] {
		t.Fatal("same merchant and caller key were not isolated by tenant")
	}

	orderA := obj{"order_id": idA}
	foreign := expect("foreign order capture", operation(b, "capture_order", captureKey, orderA), 404, "not_found")
	if s := merchant.stats(); s.CaptureAttempts != 0 || s.OrderReads != afterSecond.OrderReads+1 {
		t.Fatal("foreign order did not stop after the ownership read")
	}
	merchant.loseNextCapture()
	lostCapture := expect("capture persisted before response loss",
		operation(a, "capture_order", captureKey, orderA), 502, "outcome_unknown")
	afterCapture := merchant.stats()
	if afterCapture.CaptureAttempts != 1 || afterCapture.CaptureEffects != 1 || afterCapture.LostCaptureResponses != 1 ||
		len(afterCapture.CaptureRequestIDs) != 1 || afterCapture.CaptureRequestIDs[0] == "" {
		t.Fatal("fixture did not commit exactly one capture before losing its response")
	}
	lookup := operation(a, "get_order", "read-after-capture", orderA)
	captureID := capture("reconcile via get_order", lookup, idA)
	replayed := operation(a, "capture_order", captureKey, orderA)
	if capture("repeat original capture", replayed, idA) != captureID {
		t.Fatal("recovered capture ID changed on replay")
	}
	afterRecovery := merchant.stats()
	if afterRecovery.OrderReads != afterCapture.OrderReads+2 || afterRecovery.CaptureAttempts != 1 || afterRecovery.CaptureEffects != 1 {
		t.Fatal("capture recovery did not use two read-only provider order lookups")
	}
	order("second tenant order unchanged", operation(b, "get_order", "read-second", obj{"order_id": idB}), "APPROVED", idB)

	changedBody := obj{"currency": "USD", "amount_minor": 3405}
	mismatch := expect("merchant deduplicated changed amount to original order",
		operation(a, "create_order", createKey, changedBody), 409, "payment_mismatch")
	if capture("original amount after changed replay", operation(a, "get_order", "read-original", orderA), idA) != captureID {
		t.Fatal("conflicting create replay changed the captured order")
	}
	final := merchant.stats()
	if final.CreateAttempts != 4 || final.CreateEffects != 2 || len(final.CreateRequestIDs) != 4 ||
		final.CreateRequestIDs[3] != final.CreateRequestIDs[0] || final.CaptureAttempts != 1 || final.CaptureEffects != 1 {
		t.Fatal("provider ledger changed unexpectedly after recovery and conflict checks")
	}
	metrics := obj{
		"frozen_tenants": 2, "token_attempts": final.TokenAttempts,
		"provider_create_attempts": final.CreateAttempts, "provider_create_effects": final.CreateEffects,
		"provider_capture_attempts": final.CaptureAttempts, "provider_capture_effects": final.CaptureEffects,
		"provider_order_reads": final.OrderReads, "lost_create_responses": final.LostCreateResponses,
		"lost_capture_responses": final.LostCaptureResponses, "lost_create_http": first.status,
		"lost_create_code": first.code, "lost_capture_http": lostCapture.status, "lost_capture_code": lostCapture.code,
		"same_tenant_retry_same_provider_key": final.CreateRequestIDs[0] == final.CreateRequestIDs[1],
		"second_tenant_distinct_provider_key": final.CreateRequestIDs[0] != final.CreateRequestIDs[2],
		"distinct_order_ids":                  idA != idB, "foreign_capture_http": foreign.status,
		"reconciliation_state": lookup.data["status"], "replay_state": replayed.data["status"],
		"changed_amount_http": mismatch.status, "changed_amount_code": mismatch.code,
		"captured_amount": lookup.data["amount"], "currency": lookup.data["currency"],
	}
	encoded, err := json.Marshal(metrics)
	if err != nil {
		t.Fatal("could not serialize the recovery counters")
	}
	t.Logf("payment_recovery %s", encoded)
}
