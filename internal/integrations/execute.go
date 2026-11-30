package integrations

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var (
	ErrInvalid         = errors.New("invalid payment operation input")
	ErrConfig          = errors.New("payment integration is not configured")
	ErrProvider        = errors.New("payment provider did not complete the operation")
	ErrUnknownOutcome  = errors.New("payment outcome unknown; reconcile or retry with the original idempotency key")
	ErrPaymentMismatch = errors.New("provider order amount or currency differs from the request")
	ErrOwnership       = errors.New("payment resource unavailable in this project")
	idempotencyRE      = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,128}$`)
	priceRE            = regexp.MustCompile(`^price_[a-zA-Z0-9]{1,100}$`)
	sessionRE          = regexp.MustCompile(`^cs_(test|live)_[a-zA-Z0-9]{1,190}$`)
	orderRE            = regexp.MustCompile(`^[A-Z0-9]{1,32}$`)
)

var providerClient = &http.Client{
	Timeout:       8 * time.Second,
	CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
}

type gateway struct {
	client  *http.Client
	setting func(string) string
	owner   string
}

type vaultContextKey struct{}
type vaultLookup func(context.Context, string, string) (string, bool, error)

// WithVault attaches the trusted server-side project secret resolver. A vault
// read failure prevents fallback to a possibly different merchant account.
func WithVault(ctx context.Context, lookup func(context.Context, string, string) (string, bool, error)) context.Context {
	if lookup == nil {
		return ctx
	}
	return context.WithValue(ctx, vaultContextKey{}, vaultLookup(lookup))
}

func projectGateway(ctx context.Context, project, provider string, verify bool) (gateway, error) {
	prefix := CredentialPrefix(project)
	owner := strings.ToLower(strings.TrimSuffix(strings.TrimPrefix(prefix, "NEXUS_PAY_"), "_"))
	var names []string
	switch provider {
	case "stripe":
		if verify {
			names = []string{"STRIPE_WEBHOOK_SECRET"}
		} else {
			names = []string{"STRIPE_KEY"}
		}
	case "paypal":
		names = []string{"PAYPAL_CLIENT_ID", "PAYPAL_CLIENT_SECRET"}
		if verify {
			names = append(names, "PAYPAL_WEBHOOK_ID")
		}
	default:
		return gateway{}, ErrInvalid
	}
	resolved := make(map[string]string, len(names))
	if lookup, _ := ctx.Value(vaultContextKey{}).(vaultLookup); lookup != nil {
		for _, name := range names {
			v, found, err := lookup(ctx, project, name)
			if err != nil {
				return gateway{}, ErrConfig
			}
			if found {
				resolved[name] = v
			}
		}
	}
	return gateway{providerClient, func(name string) string {
		if v, ok := resolved[name]; ok {
			return v
		}
		return os.Getenv(prefix + name)
	}, owner}, nil
}

// Execute contacts only known provider hosts and returns an allowlisted response.
func Execute(ctx context.Context, provider, operation string, input map[string]any, idem string) (any, error) {
	project, _ := ctx.Value(projectKey{}).(string)
	if project == "" {
		return nil, ErrConfig
	}
	g, err := projectGateway(ctx, project, provider, false)
	if err != nil {
		return nil, err
	}
	callCtx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	if !idempotencyRE.MatchString(idem) {
		return nil, ErrInvalid
	}
	sum := sha256.Sum256([]byte(project + "\x00" + provider + "\x00" + operation + "\x00" + idem))
	// Both APIs accept keys this length. The namespace prevents collisions on shared merchant accounts.
	key := hex.EncodeToString(sum[:18])
	switch provider {
	case "paypal":
		return g.paypal(callCtx, operation, input, key)
	case "stripe":
		return g.stripe(callCtx, operation, input, key)
	default:
		return nil, ErrInvalid
	}
}

func (g gateway) checkoutURLs() (string, string, error) {
	success, cancel := g.setting("RETURN_URL"), g.setting("CANCEL_URL")
	for _, v := range []string{success, cancel} {
		u, err := url.Parse(v)
		if err != nil || len(v) > 1800 || u.Hostname() == "" || u.User != nil || u.Fragment != "" {
			return "", "", ErrConfig
		}
		if u.Scheme != "https" && !(g.setting("LIVE") != "true" && u.Scheme == "http" && (u.Hostname() == "localhost" || u.Hostname() == "127.0.0.1" || u.Hostname() == "::1")) {
			return "", "", ErrConfig
		}
	}
	return success, cancel, nil
}

func integer(v any, max int) (int, bool) {
	var n int
	switch v := v.(type) {
	case int:
		n = v
	case float64:
		if v < 1 || v > float64(max) || v != float64(int(v)) {
			return 0, false
		}
		n = int(v)
	case json.Number:
		i, err := strconv.Atoi(v.String())
		if err != nil {
			return 0, false
		}
		n = i
	default:
		return 0, false
	}
	return n, n >= 1 && n <= max
}

func (g gateway) request(ctx context.Context, method, target, contentType string, body []byte, headers http.Header, out any) error {
	req, err := http.NewRequestWithContext(ctx, method, target, bytes.NewReader(body))
	if err != nil {
		return ErrConfig
	}
	for key, values := range headers {
		for _, v := range values {
			req.Header.Add(key, v)
		}
	}
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	req.Header.Set("Accept", "application/json")
	res, err := g.client.Do(req)
	if err != nil {
		return ErrUnknownOutcome
	}
	defer res.Body.Close()
	if res.StatusCode >= 500 || res.StatusCode == http.StatusTooManyRequests || res.StatusCode == http.StatusRequestTimeout {
		return ErrUnknownOutcome
	}
	if res.StatusCode < 200 || res.StatusCode >= 300 {
		return ErrProvider
	}
	const limit = 256 << 10
	b, err := io.ReadAll(io.LimitReader(res.Body, limit+1))
	if err != nil || len(b) > limit || json.Unmarshal(b, out) != nil {
		return ErrUnknownOutcome
	}
	return nil
}

func approvalURL(value string, hosts ...string) string {
	u, err := url.Parse(value)
	if err != nil || u.Scheme != "https" || u.User != nil || len(value) > 8192 {
		return ""
	}
	for _, host := range hosts {
		if u.Host == host {
			return value
		}
	}
	return ""
}

func (g gateway) stripe(ctx context.Context, op string, input map[string]any, key string) (any, error) {
	live := g.setting("LIVE") == "true"
	secret := g.setting("STRIPE_KEY")
	mode := "test"
	if live {
		mode = "live"
	}
	if !strings.HasPrefix(secret, "sk_"+mode+"_") && !strings.HasPrefix(secret, "rk_"+mode+"_") {
		return nil, ErrConfig
	}
	headers := http.Header{"Authorization": {"Bearer " + secret}}
	headers.Set("Stripe-Version", "2024-06-20")
	if op == "get_refund" {
		ref, _ := input["refund_id"].(string)
		if len(input) != 1 || !refundID.MatchString(ref) {
			return nil, ErrInvalid
		}
		var refund stripeRefund
		if err := g.request(ctx, "GET", "https://api.stripe.com/v1/refunds/"+ref, "", nil, headers, &refund); err != nil {
			return nil, err
		}
		return refund.result(g.owner, ref, "")
	}
	method, target, typ := http.MethodGet, "https://api.stripe.com/v1/checkout/sessions", ""
	var body []byte
	switch op {
	case "create_checkout":
		price, _ := input["price_id"].(string)
		q, valid := integer(input["quantity"], 99)
		if len(input) != 2 || !priceRE.MatchString(price) || !valid {
			return nil, ErrInvalid
		}
		success, cancel, err := g.checkoutURLs()
		if err != nil {
			return nil, err
		}
		form := url.Values{"mode": {"payment"}, "line_items[0][price]": {price}, "line_items[0][quantity]": {strconv.Itoa(q)}, "success_url": {success}, "cancel_url": {cancel}, "client_reference_id": {g.owner}}
		method, typ, body = http.MethodPost, "application/x-www-form-urlencoded", []byte(form.Encode())
		headers.Set("Idempotency-Key", key)
	case "get_checkout", "refund_checkout":
		id, _ := input["session_id"].(string)
		if len(input) != 1 || !sessionRE.MatchString(id) || !strings.HasPrefix(id, "cs_"+mode+"_") {
			return nil, ErrInvalid
		}
		target += "/" + id
	default:
		return nil, ErrInvalid
	}
	var s struct {
		ID            string `json:"id"`
		Status        string `json:"status"`
		PaymentStatus string `json:"payment_status"`
		Intent        string `json:"payment_intent"`
		AmountTotal   *int64 `json:"amount_total"`
		Currency      string `json:"currency"`
		URL           string `json:"url"`
		Owner         string `json:"client_reference_id"`
	}
	if err := g.request(ctx, method, target, typ, body, headers, &s); err != nil {
		return nil, err
	}
	if s.Owner != g.owner {
		return nil, ErrOwnership
	}
	if method == http.MethodGet && s.ID != input["session_id"] {
		return nil, ErrUnknownOutcome
	}
	if !sessionRE.MatchString(s.ID) || !strings.HasPrefix(s.ID, "cs_"+mode+"_") || s.Status == "" {
		return nil, ErrUnknownOutcome
	}
	if op == "refund_checkout" {
		if s.PaymentStatus != "paid" || !paymentIntentID.MatchString(s.Intent) {
			return nil, ErrProvider
		}
		form := url.Values{"payment_intent": {s.Intent}, "metadata[nexus_owner]": {g.owner}, "metadata[nexus_session]": {s.ID}}
		headers.Set("Idempotency-Key", key)
		var refund stripeRefund
		if err := g.request(ctx, "POST", "https://api.stripe.com/v1/refunds", "application/x-www-form-urlencoded", []byte(form.Encode()), headers, &refund); err != nil {
			return nil, err
		}
		return refund.result(g.owner, "", s.ID)
	}
	out := map[string]any{"id": s.ID, "status": s.Status, "payment_status": s.PaymentStatus, "amount_total": s.AmountTotal, "currency": s.Currency}
	if link := approvalURL(s.URL, "checkout.stripe.com"); link != "" {
		out["checkout_url"] = link
	}
	return out, nil
}

type money struct {
	Currency string `json:"currency_code"`
	Value    string `json:"value"`
}

// parseMinor reads the provider's decimal amount in hundredths without floating-point rounding.
func parseMinor(value string) (uint64, error) {
	whole, fraction, hasPoint := strings.Cut(value, ".")
	if len(value) > 32 || whole == "" || (hasPoint && (fraction == "" || len(fraction) > 2)) {
		return 0, ErrUnknownOutcome
	}
	cents, err := strconv.ParseUint(whole+(fraction + "00")[:2], 10, 64)
	if err != nil {
		return 0, ErrUnknownOutcome
	}
	return cents, nil
}

type capture struct {
	ID     string `json:"id"`
	Status string `json:"status"`
	Amount money  `json:"amount"`
}
type order struct {
	ID     string `json:"id"`
	Status string `json:"status"`
	Units  []struct {
		Reference string `json:"reference_id"`
		Amount    money  `json:"amount"`
		Payments  struct {
			Captures []capture `json:"captures"`
		} `json:"payments"`
	} `json:"purchase_units"`
	Links []struct {
		Rel  string `json:"rel"`
		Href string `json:"href"`
	} `json:"links"`
}

func (g gateway) paypal(ctx context.Context, op string, input map[string]any, key string) (any, error) {
	id, secret := g.setting("PAYPAL_CLIENT_ID"), g.setting("PAYPAL_CLIENT_SECRET")
	if id == "" || secret == "" {
		return nil, ErrConfig
	}
	host, approvalHost := "https://api-m.sandbox.paypal.com", "www.sandbox.paypal.com"
	if g.setting("LIVE") == "true" {
		host, approvalHost = "https://api-m.paypal.com", "www.paypal.com"
	}
	if op == "get_refund" {
		ref, _ := input["refund_id"].(string)
		if len(input) != 1 || !orderRE.MatchString(ref) {
			return nil, ErrInvalid
		}
		h, err := g.paypalToken(ctx, host)
		if err != nil {
			return nil, err
		}
		var out paypalRefund
		if err = g.request(ctx, "GET", host+"/v2/payments/refunds/"+ref, "", nil, h, &out); err != nil {
			return nil, err
		}
		return out.result(g.owner, ref)
	}
	var expectedMinor int
	var expectedCurrency string
	target := host + "/v2/checkout/orders"
	method := http.MethodGet
	var body []byte
	switch op {
	case "create_order":
		amount, ok := integer(input["amount_minor"], 99999999)
		curr, _ := input["currency"].(string)
		if len(input) != 2 || !ok || (curr != "USD" && curr != "EUR" && curr != "GBP") {
			return nil, ErrInvalid
		}
		success, cancel, err := g.checkoutURLs()
		if err != nil {
			return nil, err
		}
		expectedMinor, expectedCurrency = amount, curr
		unit := map[string]any{"reference_id": g.owner, "amount": money{curr, fmt.Sprintf("%d.%02d", amount/100, amount%100)}}
		experience := map[string]string{"return_url": success, "cancel_url": cancel, "user_action": "PAY_NOW"}
		body, _ = json.Marshal(map[string]any{"intent": "CAPTURE", "purchase_units": []any{unit}, "payment_source": map[string]any{"paypal": map[string]any{"experience_context": experience}}})
		method = http.MethodPost
	case "capture_order", "get_order", "refund_capture":
		orderID, _ := input["order_id"].(string)
		expected := 1
		if op == "refund_capture" {
			captureID, _ := input["capture_id"].(string)
			if !orderRE.MatchString(captureID) {
				return nil, ErrInvalid
			}
			expected = 2
		}
		if len(input) != expected || !orderRE.MatchString(orderID) {
			return nil, ErrInvalid
		}
		target += "/" + orderID
	default:
		return nil, ErrInvalid
	}
	headers, err := g.paypalToken(ctx, host)
	if err != nil {
		return nil, err
	}
	if method == http.MethodPost {
		headers.Set("PayPal-Request-Id", key)
	}
	var o order
	if err := g.request(ctx, method, target, "application/json", body, headers, &o); err != nil {
		return nil, err
	}
	if len(o.Units) != 1 || o.Units[0].Reference != g.owner {
		return nil, ErrOwnership
	}
	if method == http.MethodGet && o.ID != input["order_id"] {
		return nil, ErrUnknownOutcome
	}
	if op == "create_order" {
		actual := o.Units[0].Amount
		minor, err := parseMinor(actual.Value)
		if err != nil || actual.Currency == "" {
			return nil, ErrUnknownOutcome
		}
		if minor != uint64(expectedMinor) || actual.Currency != expectedCurrency {
			return nil, ErrPaymentMismatch
		}
	}
	if op == "refund_capture" {
		targetID := input["capture_id"].(string)
		var found bool
		for _, capture := range o.Units[0].Payments.Captures {
			if capture.ID == targetID {
				found = true
			}
		}
		if !found {
			return nil, ErrOwnership
		}
		headers.Set("PayPal-Request-Id", key)
		body, _ := json.Marshal(map[string]string{"custom_id": g.owner})
		var refund paypalRefund
		if err := g.request(ctx, "POST", host+"/v2/payments/captures/"+targetID+"/refund", "application/json", body, headers, &refund); err != nil {
			return nil, err
		}
		return refund.result(g.owner, "")
	}
	if op == "capture_order" && o.Status != "COMPLETED" {
		headers.Set("PayPal-Request-Id", key)
		o = order{}
		if err := g.request(ctx, http.MethodPost, target+"/capture", "application/json", []byte("{}"), headers, &o); err != nil {
			return nil, err
		}
		if len(o.Units) != 1 || o.Units[0].Reference != g.owner {
			return nil, ErrOwnership
		}
		if o.ID != input["order_id"] {
			return nil, ErrUnknownOutcome
		}
	}
	if !orderRE.MatchString(o.ID) || o.Status == "" {
		return nil, ErrUnknownOutcome
	}
	unit := o.Units[0]
	out := map[string]any{"id": o.ID, "status": o.Status, "currency": unit.Amount.Currency, "amount": unit.Amount.Value}
	if len(unit.Payments.Captures) > 0 {
		out["captures"] = unit.Payments.Captures
	}
	for _, link := range o.Links {
		if link.Rel == "approve" || link.Rel == "payer-action" {
			if href := approvalURL(link.Href, approvalHost); href != "" {
				out["approval_url"] = href
			}
		}
	}
	return out, nil
}
