package integrations

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func mockGateway(t *testing.T, settings map[string]string, host string, handler http.HandlerFunc) gateway {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	target, err := url.Parse(server.URL)
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{CheckRedirect: providerClient.CheckRedirect}
	client.Transport = roundTripFunc(func(r *http.Request) (*http.Response, error) {
		if r.URL.Scheme != "https" || r.URL.Host != host {
			t.Errorf("unexpected provider host %q", r.URL.Host)
			return nil, ErrInvalid
		}
		// Redirect only the test transport to the local contract server.
		r = r.Clone(r.Context())
		r.URL.Scheme, r.URL.Host = target.Scheme, target.Host
		return http.DefaultTransport.RoundTrip(r)
	})
	return gateway{client, func(k string) string { return settings[k] }, "owner"}
}

func TestStripeContract(t *testing.T) {
	var calls int
	g := mockGateway(t, map[string]string{"STRIPE_KEY": "sk_test_local", "RETURN_URL": "https://merchant.example/paid", "CANCEL_URL": "https://merchant.example/cancel"}, "api.stripe.com", func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.Header.Get("Authorization") != "Bearer sk_test_local" || r.Header.Get("Stripe-Version") == "" {
			t.Error("missing provider auth/version")
		}
		switch r.URL.Path {
		case "/v1/checkout/sessions":
			if r.Method != "POST" || r.Header.Get("Idempotency-Key") != "stable" || r.FormValue("line_items[0][price]") != "price_Local" || r.FormValue("client_reference_id") != "owner" || r.FormValue("success_url") != "https://merchant.example/paid" {
				t.Error("incorrect Stripe request")
			}
		case "/v1/checkout/sessions/cs_test_Local":
			if r.Method != "GET" {
				t.Error("session lookup method")
			}
		default:
			t.Errorf("unexpected path %s", r.URL.Path)
		}
		fmt.Fprint(w, `{"id":"cs_test_Local","status":"open","payment_status":"unpaid","amount_total":2450,"currency":"usd","client_reference_id":"owner","customer_email":"private@example.org","url":"https://checkout.stripe.com/c/pay/test"}`)
	})
	out, err := g.stripe(context.Background(), "create_checkout", map[string]any{"price_id": "price_Local", "quantity": json.Number("2")}, "stable")
	if err != nil {
		t.Fatal(err)
	}
	response := out.(map[string]any)
	if response["checkout_url"] == nil || response["customer_email"] != nil {
		t.Error("incorrect redaction")
	}
	_, err = g.stripe(context.Background(), "get_checkout", map[string]any{"session_id": "cs_test_Local"}, "stable")
	if err != nil || calls != 2 {
		t.Fatalf("lookup: %v, calls: %d", err, calls)
	}
}

func TestPayPalContract(t *testing.T) {
	var calls []string
	g := mockGateway(t, map[string]string{"PAYPAL_CLIENT_ID": "demo", "PAYPAL_CLIENT_SECRET": "example", "RETURN_URL": "http://localhost:8080/paid", "CANCEL_URL": "http://localhost:8080/cancel"}, "api-m.sandbox.paypal.com", func(w http.ResponseWriter, r *http.Request) {
		calls = append(calls, r.Method+" "+r.URL.Path)
		switch r.URL.Path {
		case "/v1/oauth2/token":
			user, pass, ok := r.BasicAuth()
			if !ok || user != "demo" || pass != "example" || r.FormValue("grant_type") != "client_credentials" {
				t.Error("OAuth contract")
			}
			fmt.Fprint(w, `{"access_token":"token"}`)
			return
		case "/v2/checkout/orders":
			if r.Header.Get("Paypal-Request-Id") != "stable" {
				t.Error("missing write idempotency")
			}
			var payload order
			if err := json.NewDecoder(r.Body).Decode(&payload); err != nil || len(payload.Units) != 1 || payload.Units[0].Reference != "owner" || payload.Units[0].Amount.Value != "24.05" {
				t.Error("invalid PayPal units")
			}
		case "/v2/checkout/orders/EXAMPLE123":
			if r.Method != "GET" {
				t.Error("capture ownership preflight required")
			}
		case "/v2/checkout/orders/EXAMPLE123/capture":
			if r.Method != "POST" || r.Header.Get("Paypal-Request-Id") != "capturekey" {
				t.Error("capture contract")
			}
		default:
			t.Errorf("unknown path %s", r.URL.Path)
		}
		if r.Header.Get("Authorization") != "Bearer token" {
			t.Error("missing OAuth token")
		}
		fmt.Fprint(w, `{"id":"EXAMPLE123","status":"APPROVED","purchase_units":[{"reference_id":"owner","amount":{"currency_code":"USD","value":"24.05"}}],"links":[{"rel":"payer-action","href":"https://www.sandbox.paypal.com/checkoutnow?token=EXAMPLE123"}]}`)
	})
	out, err := g.paypal(context.Background(), "create_order", map[string]any{"currency": "USD", "amount_minor": float64(2405)}, "stable")
	if err != nil || out.(map[string]any)["approval_url"] == nil {
		t.Fatalf("create %v", err)
	}
	_, err = g.paypal(context.Background(), "capture_order", map[string]any{"order_id": "EXAMPLE123"}, "capturekey")
	if err != nil || len(calls) != 5 {
		t.Fatalf("capture %v %v", calls, err)
	}
}

func TestPaymentBoundaries(t *testing.T) {
	st := map[string]string{"STRIPE_KEY": "sk_live_denied", "PAYPAL_CLIENT_ID": "id", "PAYPAL_CLIENT_SECRET": "secret"}
	g := mockGateway(t, st, "api-m.sandbox.paypal.com", func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v1/oauth2/token":
			fmt.Fprint(w, `{"access_token":"token"}`)
		case "/v2/checkout/orders/EXAMPLE123":
			fmt.Fprint(w, `{"id":"EXAMPLE123","purchase_units":[{"reference_id":"another-project"}]}`)
		default:
			t.Error("cross-project capture attempted")
		}
	})
	_, err := g.stripe(context.Background(), "create_checkout", nil, "key")
	if !errors.Is(err, ErrConfig) {
		t.Error("live key accepted in test mode")
	}
	_, err = g.paypal(context.Background(), "capture_order", map[string]any{"order_id": "EXAMPLE123"}, "key")
	if !errors.Is(err, ErrOwnership) {
		t.Error("foreign order accepted")
	}
	for _, input := range []map[string]any{{"currency": "USD", "amount_minor": 1.1}, {"currency": "USD", "amount_minor": 2, "endpoint": "http://elsewhere.invalid"}, {"currency": "JPY", "amount_minor": 1}} {
		if _, err = g.paypal(context.Background(), "create_order", input, "key"); !errors.Is(err, ErrInvalid) {
			t.Error("invalid amount, currency or extra field accepted")
		}
	}
	if approvalURL("https://www.paypal.com.invalid/pay", "www.paypal.com") != "" {
		t.Error("untrusted approval URL accepted")
	}
	if CredentialPrefix("Project") == CredentialPrefix("project") {
		t.Error("project credentials collide")
	}
	if _, err = Execute(context.Background(), "paypal", "create_order", nil, "stable"); !errors.Is(err, ErrConfig) {
		t.Error("missing project accepted")
	}
	t.Setenv("NEXUS_PAYPAL_CLIENT_ID", "unexpected")
	if _, err = Execute(WithProject(context.Background(), "isolated"), "paypal", "create_order", nil, "stable"); !errors.Is(err, ErrConfig) {
		t.Error("global credentials accepted")
	}
	if _, err = Execute(WithProject(context.Background(), "isolated"), "paypal", "create_order", nil, "invalid key"); !errors.Is(err, ErrInvalid) {
		t.Error("invalid idempotency accepted")
	}
}

func TestProviderResponseBoundaries(t *testing.T) {
	for _, tc := range []struct {
		name   string
		status int
		body   string
		want   error
	}{
		{"upstream error", 400, "sensitive diagnostics", ErrProvider},
		{"retry", 503, "sensitive diagnostics", ErrUnknownOutcome},
		{"redirect", 302, "", ErrProvider},
		{"oversize", 200, strings.Repeat("x", (256<<10)+1), ErrUnknownOutcome},
		{"invalid json", 200, "not JSON", ErrUnknownOutcome},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := mockGateway(t, nil, "api.stripe.com", func(w http.ResponseWriter, r *http.Request) {
				if tc.status == 302 {
					w.Header().Set("Location", "https://outside.invalid")
				}
				w.WriteHeader(tc.status)
				io.WriteString(w, tc.body)
			})
			var out struct{}
			err := g.request(context.Background(), "GET", "https://api.stripe.com/v1/test", "", nil, nil, &out)
			if err != tc.want {
				t.Fatalf("got %v want %v", err, tc.want)
			}
		})
	}
}

func TestDiscoveryAndOperatorURLs(t *testing.T) {
	for _, id := range List().([]string) {
		d, found := Describe(id)
		if !found || len(d.(Guide).Operations) == 0 {
			t.Fatalf("missing recipe for %s", id)
		}
	}
	if _, ok := Describe("custom"); ok {
		t.Error("unknown provider advertised")
	}
	for _, v := range []string{"http://example.org", "https://user@merchant.example/path", "file:///tmp/path"} {
		g := gateway{setting: func(string) string { return v }}
		if _, _, err := g.checkoutURLs(); err != ErrConfig {
			t.Errorf("unsafe return URL %q", v)
		}
	}
}

func TestPayPalCreateRepresentation(t *testing.T) {
	for _, tc := range []struct {
		value, currency string
		want            error
	}{
		{"24.5", "USD", nil}, {"24.50", "USD", nil}, {"024.50", "USD", nil},
		{"24", "USD", ErrPaymentMismatch}, {"24.50", "EUR", ErrPaymentMismatch},
		{"", "USD", ErrUnknownOutcome}, {"24.50", "", ErrUnknownOutcome},
		{"24.501", "USD", ErrUnknownOutcome}, {"-24.50", "USD", ErrUnknownOutcome},
		{"25e0", "USD", ErrUnknownOutcome}, {"18446744073709551616", "USD", ErrUnknownOutcome},
	} {
		t.Run(tc.currency+"_"+tc.value, func(t *testing.T) {
			settings := map[string]string{"PAYPAL_CLIENT_ID": "fixture", "PAYPAL_CLIENT_SECRET": "fixture",
				"RETURN_URL": "https://merchant.test/return", "CANCEL_URL": "https://merchant.test/cancel"}
			g := mockGateway(t, settings, "api-m.sandbox.paypal.com", func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/v1/oauth2/token" {
					fmt.Fprint(w, `{"access_token":"fixture-token"}`)
					return
				}
				fmt.Fprintf(w, `{"id":"ORDER","status":"CREATED","purchase_units":[{"reference_id":"owner","amount":{"currency_code":%q,"value":%q}}]}`, tc.currency, tc.value)
			})
			_, err := g.paypal(context.Background(), "create_order", map[string]any{"amount_minor": 2450, "currency": "USD"}, "fixture-key")
			if !errors.Is(err, tc.want) {
				t.Fatalf("unexpected create result: got %v, want %v", err, tc.want)
			}
		})
	}
}
