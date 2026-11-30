package server

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strconv"
	"testing"
	"time"

	"nexuscore/internal/store"
)

func TestStripeRefundRecovery(t *testing.T) {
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
		t.Fatal("could not initialize local release trust")
	}
	root := rand.Text()
	core := httptest.NewServer((&API{DB: db, Root: root, Trust: pub}).Handler())
	t.Cleanup(core.Close)
	provider := newStripeRecoveryFixture(t)
	// Keep the API client separate from the provider-only test transport.
	transport := &http.Transport{Proxy: nil}
	t.Cleanup(transport.CloseIdleConnections)
	client := &http.Client{Transport: transport, Timeout: 10 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}}
	type reply struct {
		status int
		code   string
		data   obj
	}
	encode := func(body obj) []byte {
		t.Helper()
		if body == nil {
			return nil
		}
		raw, err := json.Marshal(body)
		if err != nil {
			t.Fatal("failed to encode test body")
		}
		return raw
	}
	call := func(method, path, bearer string, raw []byte, headers http.Header) reply {
		t.Helper()
		req, err := http.NewRequestWithContext(ctx, method, core.URL+path, bytes.NewReader(raw))
		if err != nil {
			t.Fatal("could not construct local HTTP request")
		}
		if headers != nil {
			req.Header = headers.Clone()
		}
		if bearer != "" {
			req.Header.Set("Authorization", "Bearer "+bearer)
		}
		if raw != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		res, err := client.Do(req)
		if err != nil {
			t.Fatal("local core HTTP request failed")
		}
		defer res.Body.Close()
		var data obj
		if json.NewDecoder(io.LimitReader(res.Body, 1<<20)).Decode(&data) != nil {
			t.Fatalf("invalid JSON from local core: HTTP %d", res.StatusCode)
		}
		code := ""
		if detail, ok := data["error"].(obj); ok {
			code, _ = detail["code"].(string)
			switch code {
			case "outcome_unknown", "provider_unavailable", "provider_error", "not_found", "invalid_provider_event", "forbidden":
			default:
				code = "other"
			}
		}
		return reply{res.StatusCode, code, data}
	}
	expect := func(phase string, r reply, status int, code string) obj {
		t.Helper()
		if r.status != status || r.code != code {
			t.Fatalf("%s: core returned HTTP %d %s, expected %d %s", phase, r.status, r.code, status, code)
		}
		return r.data
	}
	const channel = "payment_events"
	type tenant struct{ id, path, editor, worker, webhookSecret string }
	provision := func(name string) tenant {
		t.Helper()
		p := expect("create tenant", call("POST", "/v1/projects", root, encode(obj{"name": name}), nil), 200, "")
		id, _ := p["id"].(string)
		editor, _ := p["key"].(string)
		if id == "" || editor == "" {
			t.Fatal("missing new project identity")
		}
		path := "/v1/projects/" + id
		t.Cleanup(func() {
			expect("archive tenant", call("PATCH", path, root, encode(obj{"status": "archived"}), nil), 200, "")
		})
		secret := provider.configureProject(t, id)
		keys := expect("issue queue worker", call("POST", path+"/keys", editor, encode(obj{"role": "queue:" + channel}), nil), 200, "")
		worker, _ := keys["key"].(string)
		frozen := expect("freeze", call("POST", path+"/freeze", editor, encode(obj{}), nil), 200, "")
		if worker == "" || frozen["mode"] != "production" {
			t.Fatal("expected a frozen project with scoped queue worker")
		}
		return tenant{id, path, editor, worker, secret}
	}
	a, b := provision("stripe-recovery-a"), provision("stripe-recovery-b")
	const amount = 2405
	a1 := provider.seedCheckout(a.id, amount)
	a2 := provider.seedCheckout(a.id, 3700)
	b1 := provider.seedCheckout(b.id, 1900)
	if a1 == a2 || b1 == a1 || b1 == a2 {
		t.Fatal("expected distinct provider sessions")
	}
	const key = "refund-one-payment"
	integrate := func(p tenant, operation string, payload obj) reply {
		return call("POST", p.path+"/integrations/stripe/"+operation, p.editor, encode(payload), http.Header{"Idempotency-Key": {key}})
	}
	refund := func(p tenant, checkout string) reply {
		return integrate(p, "refund_checkout", obj{"session_id": checkout})
	}
	lookup := func(p tenant, refundID string) reply { return integrate(p, "get_refund", obj{"refund_id": refundID}) }

	// A genuine same-merchant, same-project response can still identify the wrong
	// payment. Reject it before using its PaymentIntent for a financial write.
	provider.staleNextCheckout(a1, a2)
	staleCheckout := refund(a, a1)
	staleStats := provider.stats()
	if staleCheckout.status != 502 || staleCheckout.code != "outcome_unknown" || staleStats.RefundAttempts != 0 ||
		staleStats.RefundEffects != 0 || staleStats.StaleCheckoutResponses != 1 {
		t.Fatalf("stale same-project checkout: core HTTP %d %s, provider refund POSTs %d, effects %d; expected HTTP 502 outcome_unknown and no refund POST",
			staleCheckout.status, staleCheckout.code, staleStats.RefundAttempts, staleStats.RefundEffects)
	}

	provider.loseNextRefund()
	lost := refund(a, a1)
	expect("committed refund with lost response", lost, 502, "outcome_unknown")
	id := provider.refundFor(a1)
	afterLoss := provider.stats()
	if id == "" || afterLoss.RefundAttempts != 1 || afterLoss.RefundEffects != 1 || afterLoss.LostRefundResponses != 1 {
		t.Fatal("lost response must follow exactly one committed refund")
	}
	provider.wrongNextRefundSession(a2)
	incorrect := refund(a, a1)
	expect("retry returned refund tagged to a different checkout", incorrect, 502, "outcome_unknown")
	retried := refund(a, a1)
	refundData := expect("original input and idempotency key", retried, 200, "")
	expected := obj{"id": id, "session_id": a1, "amount": float64(amount), "currency": "usd", "status": "succeeded"}
	if !reflect.DeepEqual(refundData, expected) {
		t.Fatal("retry did not return exactly the five public fields for the original refund")
	}
	recovered := provider.stats()
	if recovered.RefundEffects != 1 || recovered.RefundAttempts != 3 || recovered.WrongSessionResponses != 1 ||
		len(recovered.RefundRequestIDs) != 3 || recovered.RefundRequestIDs[0] == "" ||
		recovered.RefundRequestIDs[0] != recovered.RefundRequestIDs[1] || recovered.RefundRequestIDs[0] != recovered.RefundRequestIDs[2] {
		t.Fatal("refund retries changed upstream key or produced another effect")
	}
	if !reflect.DeepEqual(expect("get original refund", lookup(a, id), 200, ""), expected) {
		t.Fatal("refund lookup disagrees with original amount, checkout or allowed fields")
	}
	foreignCheckout := refund(a, b1)
	expect("foreign paid checkout", foreignCheckout, 404, "not_found")
	foreignRefund := lookup(b, id)
	expect("foreign refund", foreignRefund, 404, "not_found")
	if provider.stats().RefundAttempts != recovered.RefundAttempts {
		t.Fatal("foreign checkout reached refund write")
	}

	// Seed a second real ledger entry for a different checkout owned by A. The
	// signed notification identifies refund one; its supplied status is intentionally stale.
	other := provider.seedRefund(a2)
	if other == "" || other == id {
		t.Fatal("expected independent second provider refund")
	}
	const eventID = "evt_refundRecovery"
	const eventType = "refund.updated"
	event := encode(obj{"id": eventID, "livemode": false, "type": eventType, "data": obj{"object": obj{
		"id": id, "amount": 1, "status": "pending", "metadata": obj{"nexus_session": a2},
	}}})
	webhook := func(p tenant, secret string) reply {
		stamp := strconv.FormatInt(time.Now().Unix(), 10)
		mac := hmac.New(sha256.New, []byte(secret))
		mac.Write([]byte(stamp + "."))
		mac.Write(event)
		signature := "t=" + stamp + ",v1=" + hex.EncodeToString(mac.Sum(nil))
		return call("POST", p.path+"/payment-webhooks/stripe", "", event, http.Header{"Stripe-Signature": {signature}})
	}
	receipts := func(p tenant) int {
		t.Helper()
		tx, err := db.BeginPayments(ctx, p.id)
		if err != nil {
			t.Fatal("could not inspect project receipt count")
		}
		defer tx.Rollback()
		var count int
		if tx.QueryRowContext(ctx, "SELECT count(*) FROM nexus.payment_receipts WHERE provider='stripe' AND event_id=$1", eventID).Scan(&count) != nil {
			t.Fatal("could not read project receipt count")
		}
		return count
	}
	claim := func(p tenant) obj {
		t.Helper()
		res := expect("claim payment event", call("POST", p.path+"/jobs/claim", p.worker, encode(obj{"channel": channel}), nil), 200, "")
		j, _ := res["job"].(obj)
		if _, ok := res["job"]; !ok || (j == nil && res["job"] != nil) {
			t.Fatal("unexpected claim response")
		}
		return j
	}
	foreignSignature := webhook(b, a.webhookSecret)
	expect("signature scoped to different project", foreignSignature, 400, "invalid_provider_event")
	provider.staleNextRefund(id, other)
	inconsistent := webhook(a, a.webhookSecret)
	expect("signed event reconciled against wrong same-tenant refund", inconsistent, 502, "provider_unavailable")
	beforeRetryReceipts := receipts(a)
	if beforeRetryReceipts != 0 || claim(a) != nil {
		t.Fatal("unreconciled event created a receipt or queue job")
	}
	beforeRetryReads := provider.stats().RefundReads
	reconciled := expect("retry signed event", webhook(a, a.webhookSecret), 200, "")
	afterRetryReads := provider.stats().RefundReads
	if reconciled["status"] != "reconciled" || afterRetryReads != beforeRetryReads+1 {
		t.Fatal("valid delivery did not reconcile once from provider")
	}
	duplicate := expect("redeliver same signed event", webhook(a, a.webhookSecret), 200, "")
	final := provider.stats()
	if duplicate["status"] != "duplicate" || final.RefundReads != afterRetryReads || final.StaleRefundResponses != 1 {
		t.Fatal("duplicate delivery did not acknowledge existing receipt without another provider lookup")
	}
	job := claim(a)
	payload, _ := job["payload"].(obj)
	if job["channel"] != channel || job["attempts"] != float64(1) || !reflect.DeepEqual(payload, obj{
		"provider": "stripe", "event_id": eventID, "event_type": eventType, "object_id": id, "provider_state": expected,
	}) {
		t.Fatal("claimed job omitted verified provider state, carried untrusted fields, or targeted a different object")
	}
	jobID, _ := job["id"].(string)
	lease, _ := job["lease"].(string)
	if jobID == "" || lease == "" {
		t.Fatal("missing claimed job or lease")
	}
	ack := expect("ack verified payment job", call("POST", a.path+"/jobs/"+jobID+"/ack", a.worker, encode(obj{"lease": lease, "channel": channel}), nil), 200, "")
	finalReceipts, foreignReceipts := receipts(a), receipts(b)
	if ack["status"] != "done" || claim(a) != nil || claim(b) != nil || finalReceipts != 1 || foreignReceipts != 0 {
		t.Fatal("expected one acknowledged job and receipt isolated to the owning project")
	}
	metrics := obj{
		"frozen_tenants": 2, "stale_checkout_http": staleCheckout.status, "stale_checkout_code": staleCheckout.code,
		"refund_posts_after_stale_checkout": staleStats.RefundAttempts, "lost_response_http": lost.status, "lost_response_code": lost.code,
		"wrong_checkout_on_retry_http": incorrect.status, "retry_http": retried.status, "refund_attempts": final.RefundAttempts, "refund_effects": final.RefundEffects,
		"lost_refund_responses": final.LostRefundResponses, "reused_provider_key": true, "refund_amount_minor": refundData["amount"], "refund_currency": refundData["currency"],
		"foreign_checkout_http": foreignCheckout.status, "foreign_refund_http": foreignRefund.status, "foreign_signature_http": foreignSignature.status,
		"checkout_reads": final.CheckoutReads, "refund_reads": final.RefundReads, "stale_checkout_responses": final.StaleCheckoutResponses,
		"wrong_session_responses": final.WrongSessionResponses, "stale_refund_responses": final.StaleRefundResponses,
		"stale_webhook_http": inconsistent.status, "stale_webhook_code": inconsistent.code, "receipts_before_recovery": beforeRetryReceipts,
		"reconciled_callback": reconciled["status"], "repeated_callback": duplicate["status"], "repeat_provider_reads": final.RefundReads - afterRetryReads,
		"own_receipts_after_recovery": finalReceipts, "foreign_receipts_after_recovery": foreignReceipts, "jobs_claimed_and_acked": 1, "job_status": ack["status"],
	}
	encoded, err := json.Marshal(metrics)
	if err != nil {
		t.Fatal("could not encode counters")
	}
	t.Logf("stripe_recovery %s", encoded)
}
