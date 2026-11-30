package integrations

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestStripeAuthenticatesExactPayloadAndFreshTimestamp(t *testing.T) {
	now := time.Unix(1800000000, 0)
	key := "whsec_local_contract_test"
	g := gateway{setting: func(k string) string {
		if k == "STRIPE_WEBHOOK_SECRET" {
			return key
		}
		return ""
	}}
	raw := []byte(`{"id":"evt_local","type":"checkout.session.completed","livemode":false,"data":{"object":{"id":"cs_test_Example","payment_status":"untrusted"}}}`)
	signed := func(ts int64) http.Header {
		stamp := strconv.FormatInt(ts, 10)
		h := hmac.New(sha256.New, []byte(key))
		h.Write([]byte(stamp + "."))
		h.Write(raw)
		headers := http.Header{}
		headers.Set("Stripe-Signature", "t="+stamp+",v1=ignored,v1="+hex.EncodeToString(h.Sum(nil)))
		return headers
	}
	e, err := g.stripeEvent(signed(now.Unix()), raw, now)
	if err != nil || e.Object != "cs_test_Example" {
		t.Fatalf("invalid event parse: %v", err)
	}
	if _, err = g.stripeEvent(signed(now.Unix()), append(raw, ' '), now); err != ErrSignature {
		t.Fatal("changed payload accepted")
	}
	if _, err = g.stripeEvent(signed(now.Unix()-301), raw, now); err != ErrSignature {
		t.Fatal("stale event accepted")
	}
}

func TestStripeFullRefundAndReconcile(t *testing.T) {
	calls := 0
	g := mockGateway(t, map[string]string{"STRIPE_KEY": "sk_test_local"}, "api.stripe.com", func(w http.ResponseWriter, r *http.Request) {
		calls++
		switch r.URL.Path {
		case "/v1/checkout/sessions/cs_test_Example":
			fmt.Fprint(w, `{"id":"cs_test_Example","status":"complete","payment_status":"paid","payment_intent":"pi_example","client_reference_id":"owner"}`)
			return
		case "/v1/refunds":
			if r.Method != "POST" || r.FormValue("payment_intent") != "pi_example" || r.FormValue("metadata[nexus_owner]") != "owner" || r.Header.Get("Idempotency-Key") != "refundkey" {
				t.Error("refund contract")
			}
		case "/v1/refunds/re_Example":
			if r.Method != "GET" {
				t.Error("refund fetch method")
			}
		default:
			t.Errorf("unexpected URL path %s", r.URL.Path)
		}
		fmt.Fprint(w, `{"id":"re_Example","status":"succeeded","currency":"usd","amount":2400,"metadata":{"nexus_owner":"owner","nexus_session":"cs_test_Example"}}`)
	})
	if _, err := g.stripe(context.Background(), "refund_checkout", map[string]any{"session_id": "cs_test_Example"}, "refundkey"); err != nil {
		t.Fatal(err)
	}
	result, err := g.reconcile(context.Background(), Event{"stripe", "evt_local", "refund.updated", "re_Example"})
	if err != nil || calls != 3 || result.(map[string]any)["status"] != "succeeded" {
		t.Fatalf("refund lookup failed: %v", err)
	}
}

func TestPayPalVerifiedEventAndReconcile(t *testing.T) {
	now := time.Now().UTC().Truncate(time.Second)
	settings := map[string]string{"PAYPAL_CLIENT_ID": "id", "PAYPAL_CLIENT_SECRET": "secret", "PAYPAL_WEBHOOK_ID": "hook"}
	verification := "SUCCESS"
	n := 0
	g := mockGateway(t, settings, "api-m.sandbox.paypal.com", func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/oauth2/token":
			fmt.Fprint(w, `{"access_token":"private"}`)
		case "/v1/notifications/verify-webhook-signature":
			n++
			var in map[string]any
			if err := json.NewDecoder(r.Body).Decode(&in); err != nil || in["webhook_id"] != "hook" || in["auth_algo"] != "SHA256withRSA" || in["transmission_sig"] != "encoded" || r.Header.Get("Authorization") != "Bearer private" {
				t.Error("incorrect verification wire format")
			}
			fmt.Fprintf(w, `{"verification_status":%q}`, verification)
		case "/v2/checkout/orders/ORDER1":
			fmt.Fprint(w, `{"id":"ORDER1","status":"COMPLETED","purchase_units":[{"reference_id":"owner","amount":{"currency_code":"USD","value":"2.40"},"payments":{"captures":[{"id":"CAPTURE1","amount":{"currency_code":"USD","value":"2.40"},"status":"COMPLETED"}]}}]}`)
		case "/v2/payments/captures/CAPTURE1/refund":
			var in map[string]any
			if json.NewDecoder(r.Body).Decode(&in) != nil || in["custom_id"] != "owner" || r.Header.Get("Paypal-Request-Id") != "idem" {
				t.Error("missing refund project tag or key")
			}
			fmt.Fprint(w, `{"id":"REFUND1","custom_id":"owner","status":"COMPLETED","amount":{"currency_code":"USD","value":"2.40"}}`)
		case "/v2/payments/refunds/REFUND1":
			fmt.Fprint(w, `{"id":"REFUND1","custom_id":"owner","status":"COMPLETED","amount":{"currency_code":"USD","value":"2.40"}}`)
		default:
			t.Errorf("unexpected URL path %s", r.URL.Path)
		}
	})
	h := http.Header{}
	h.Set("Paypal-Transmission-Time", now.Format(time.RFC3339))
	h.Set("Paypal-Auth-Algo", "SHA256withRSA")
	h.Set("Paypal-Cert-Url", "https://api.sandbox.paypal.com/v1/notifications/certs/CERT-123")
	h.Set("Paypal-Transmission-Id", "local-1")
	h.Set("Paypal-Transmission-Sig", "encoded")
	raw := []byte(`{"id":"WH-LOCAL","event_type":"PAYMENT.CAPTURE.COMPLETED","resource":{"status":"untrusted","supplementary_data":{"related_ids":{"order_id":"ORDER1"}}}}`)
	ctx := context.Background()
	e, err := g.paypalEvent(ctx, h, raw, now)
	if err != nil || e.Object != "ORDER1" {
		t.Fatalf("expected authenticated order: %v", err)
	}
	result, err := g.reconcile(ctx, *e)
	if err != nil || result.(map[string]any)["status"] != "COMPLETED" {
		t.Fatalf("no trusted state: %v", err)
	}
	if _, err = g.paypal(ctx, "refund_capture", map[string]any{"order_id": "ORDER1", "capture_id": "CAPTURE1"}, "idem"); err != nil {
		t.Fatal(err)
	}
	if _, err = g.paypal(ctx, "refund_capture", map[string]any{"order_id": "ORDER1", "capture_id": "FOREIGN"}, "idem"); err != ErrOwnership {
		t.Fatal("capture ownership check missing")
	}
	if _, err = g.reconcile(ctx, Event{"paypal", "WH-REFUNDED", "PAYMENT.CAPTURE.REFUNDED", "REFUND1"}); err != nil {
		t.Fatal(err)
	}
	verification = "FAILURE"
	if _, err = g.paypalEvent(ctx, h, raw, now); err != ErrSignature {
		t.Fatal("failed verification accepted")
	}
	h.Set("Paypal-Cert-Url", "https://outside.example/v1/notifications/certs/CERT1")
	if _, err = g.paypalEvent(ctx, h, raw, now); err != ErrSignature || n != 2 {
		t.Fatal("untrusted cert URL reached verifier")
	}
}

func TestRefundOwnership(t *testing.T) {
	g := mockGateway(t, map[string]string{"STRIPE_KEY": "sk_test_local"}, "api.stripe.com", func(w http.ResponseWriter, r *http.Request) {
		if strings.HasPrefix(r.URL.Path, "/v1/refunds") {
			t.Fatal("foreign session reached refund write")
		}
		fmt.Fprint(w, `{"id":"cs_test_Example","status":"complete","payment_status":"paid","client_reference_id":"another-project"}`)
	})
	if _, err := g.stripe(context.Background(), "refund_checkout", map[string]any{"session_id": "cs_test_Example"}, "idem"); err != ErrOwnership {
		t.Fatal("foreign checkout refund accepted")
	}
}

func TestProjectVaultSelection(t *testing.T) {
	ctx := context.Background()
	t.Setenv(CredentialPrefix("p1")+"STRIPE_KEY", "sk_test_fallback")
	for _, tc := range []struct {
		found   bool
		failure bool
		want    string
	}{
		{true, false, "sk_test_vault"}, {false, false, "sk_test_fallback"}, {false, true, ""},
	} {
		scoped := WithVault(ctx, func(_ context.Context, project, name string) (string, bool, error) {
			if project != "p1" || name != "STRIPE_KEY" {
				t.Fatalf("unexpected vault lookup %s/%s", project, name)
			}
			if tc.failure {
				return "", false, fmt.Errorf("unavailable")
			}
			return "sk_test_vault", tc.found, nil
		})
		g, err := projectGateway(scoped, "p1", "stripe", false)
		if tc.failure {
			if err != ErrConfig {
				t.Fatal("vault failure fell back to process settings")
			}
			continue
		}
		if err != nil || g.setting("STRIPE_KEY") != tc.want {
			t.Errorf("wrong vault selection: %v", err)
		}
	}
}

func TestPayPalResourceIDsDuringReconciliation(t *testing.T) {
	const approved = `{"id":"ORDER1","status":"APPROVED","purchase_units":[{"reference_id":"owner"}]}`
	const different = `{"id":"ORDER2","status":"COMPLETED","purchase_units":[{"reference_id":"owner","payments":{"captures":[{"id":"CAP1"}]}}]}`
	for _, tc := range []struct {
		name, operation string
		input           map[string]any
		lookup          string
		expectedWrites  int
	}{
		{"read order", "get_order", map[string]any{"order_id": "ORDER1"}, different, 0},
		{"preflight capture", "capture_order", map[string]any{"order_id": "ORDER1"}, different, 0},
		{"preflight refund", "refund_capture", map[string]any{"order_id": "ORDER1", "capture_id": "CAP1"}, different, 0},
		{"capture receipt", "capture_order", map[string]any{"order_id": "ORDER1"}, approved, 1},
		{"read refund", "get_refund", map[string]any{"refund_id": "REFUND1"}, "", 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			writes := 0
			g := mockGateway(t, map[string]string{"PAYPAL_CLIENT_ID": "fixture", "PAYPAL_CLIENT_SECRET": "fixture"},
				"api-m.sandbox.paypal.com", func(w http.ResponseWriter, r *http.Request) {
					switch r.URL.Path {
					case "/v1/oauth2/token":
						fmt.Fprint(w, `{"access_token":"fixture"}`)
					case "/v2/checkout/orders/ORDER1":
						fmt.Fprint(w, tc.lookup)
					case "/v2/payments/refunds/REFUND1":
						fmt.Fprint(w, `{"id":"REFUND2","status":"COMPLETED","custom_id":"owner","amount":{"currency_code":"USD","value":"3.00"}}`)
					case "/v2/checkout/orders/ORDER1/capture", "/v2/payments/captures/CAP1/refund":
						writes++
						fmt.Fprint(w, different)
					default:
						t.Errorf("unexpected fixture route")
						http.NotFound(w, r)
					}
				})
			_, err := g.paypal(context.Background(), tc.operation, tc.input, "fixture")
			if err != ErrUnknownOutcome || writes != tc.expectedWrites {
				t.Fatalf("got error %v and %d writes; expected unknown outcome and %d writes", err, writes, tc.expectedWrites)
			}
		})
	}
}
