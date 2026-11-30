package server

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"nexuscore/internal/integrations"
	"nexuscore/internal/jobs"
	"nexuscore/internal/store"
)

type testProviderTransport struct {
	server *url.URL
	base   http.RoundTripper
}

func (t testProviderTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.URL.Scheme != "https" || r.URL.Host != "api.stripe.com" {
		return nil, fmt.Errorf("unconfigured test destination")
	}
	request := r.Clone(r.Context())
	request.URL.Scheme = t.server.Scheme
	request.URL.Host = t.server.Host
	return t.base.RoundTrip(request)
}

func TestPaymentReceiptAndQueue(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("requires disposable NEXUS_TEST_DATABASE_URL")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	project, _, _, err := db.Create(ctx, "payment-webhook-contract")
	if err != nil {
		t.Fatal(err)
	}
	prefix := integrations.CredentialPrefix(project.ID)
	owner := strings.ToLower(strings.TrimSuffix(strings.TrimPrefix(prefix, "NEXUS_PAY_"), "_"))
	secret := "whsec_local_receiver_verification"
	t.Setenv(prefix+"STRIPE_WEBHOOK_SECRET", secret)
	t.Setenv(prefix+"STRIPE_KEY", "sk_test_contract")
	var calls atomic.Int32
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.Path != "/v1/checkout/sessions/cs_test_Local" || r.Header.Get("Authorization") != "Bearer sk_test_contract" {
			w.WriteHeader(400)
			return
		}
		fmt.Fprintf(w, `{"id":"cs_test_Local","status":"open","payment_status":"unpaid","currency":"usd","amount_total":256,"client_reference_id":%q,"url":"https://checkout.stripe.com/private"}`, owner)
	}))
	defer provider.Close()
	target, _ := url.Parse(provider.URL)
	original := http.DefaultTransport
	http.DefaultTransport = testProviderTransport{target, original}
	defer func() { http.DefaultTransport = original }()
	api := (&API{DB: db}).Handler()
	call := func(body []byte, secret string) (int, []byte) {
		r := httptest.NewRequest("POST", "/v1/projects/"+project.ID+"/payment-webhooks/stripe", bytes.NewReader(body))
		stamp := strconv.FormatInt(time.Now().Unix(), 10)
		m := hmac.New(sha256.New, []byte(secret))
		m.Write([]byte(stamp + "."))
		m.Write(body)
		r.Header.Set("Stripe-Signature", "t="+stamp+",v1="+hex.EncodeToString(m.Sum(nil)))
		w := httptest.NewRecorder()
		api.ServeHTTP(w, r)
		return w.Code, w.Body.Bytes()
	}
	body := []byte(`{"id":"evt_contract","livemode":false,"type":"checkout.session.completed","data":{"object":{"id":"cs_test_Local","payment_status":"paid"}}}`)
	if status, _ := call(body, "wrong secret"); status != 400 || calls.Load() != 0 {
		t.Fatal("unauthenticated event reached provider")
	}
	for _, want := range []string{"reconciled", "duplicate"} {
		status, data := call(body, secret)
		if status != 200 || !bytes.Contains(data, []byte(want)) {
			t.Fatalf("event receipt: %d %s", status, string(data))
		}
	}
	if calls.Load() != 1 {
		t.Errorf("unneeded provider lookup on replay: %d calls", calls.Load())
	}
	tx, err := db.BeginJobs(ctx, project.ID)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	job, err := jobs.Claim(ctx, tx, "local-worker", "payment_events")
	if err != nil || job == nil {
		t.Fatalf("missing queue job: %v", err)
	}
	var out struct {
		State map[string]any `json:"provider_state"`
	}
	if json.Unmarshal(job.Payload, &out) != nil || out.State["payment_status"] != "unpaid" || out.State["checkout_url"] != nil {
		t.Fatal("stored untrusted state or checkout link")
	}
	another, err := jobs.Claim(ctx, tx, "local-worker", "payment_events")
	if err != nil || another != nil {
		t.Fatal("duplicate reconciliation job")
	}
	var n int
	if err = tx.QueryRowContext(ctx, "SELECT count(*) FROM nexus.payment_receipts").Scan(&n); err != nil || n != 1 {
		t.Fatalf("wrong receipt count: %d, %v", n, err)
	}
}
