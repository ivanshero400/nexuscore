package integrations

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var (
	ErrSignature    = errors.New("payment event authentication failed")
	eventID         = regexp.MustCompile(`^[A-Za-z0-9_-]{1,128}$`)
	refundID        = regexp.MustCompile(`^re_[A-Za-z0-9]{1,128}$`)
	paymentIntentID = regexp.MustCompile(`^pi_[A-Za-z0-9]{1,128}$`)
	certificatePath = regexp.MustCompile(`^/v1/notifications/certs/[A-Za-z0-9_-]{1,128}$`)
)

type paypalRefund struct {
	ID     string `json:"id"`
	Status string `json:"status"`
	Amount money  `json:"amount"`
	Owner  string `json:"custom_id"`
}

func (r paypalRefund) result(owner, expectedID string) (any, error) {
	if r.Owner != owner {
		return nil, ErrOwnership
	}
	if expectedID != "" && r.ID != expectedID {
		return nil, ErrUnknownOutcome
	}
	if !orderRE.MatchString(r.ID) || r.Status == "" {
		return nil, ErrUnknownOutcome
	}
	return map[string]any{"id": r.ID, "status": r.Status, "amount": r.Amount}, nil
}

type stripeRefund struct {
	ID       string `json:"id"`
	Status   string `json:"status"`
	Amount   int64  `json:"amount"`
	Currency string `json:"currency"`
	Metadata struct {
		Owner   string `json:"nexus_owner"`
		Session string `json:"nexus_session"`
	} `json:"metadata"`
}

func (r stripeRefund) result(owner, expectedID, expectedSession string) (any, error) {
	if r.Metadata.Owner != owner {
		return nil, ErrOwnership
	}
	if (expectedID != "" && r.ID != expectedID) || (expectedSession != "" && r.Metadata.Session != expectedSession) {
		return nil, ErrUnknownOutcome
	}
	if !refundID.MatchString(r.ID) || r.Status == "" || !sessionRE.MatchString(r.Metadata.Session) {
		return nil, ErrUnknownOutcome
	}
	return map[string]any{"id": r.ID, "status": r.Status, "amount": r.Amount, "currency": r.Currency, "session_id": r.Metadata.Session}, nil
}

func (g gateway) paypalToken(ctx context.Context, host string) (http.Header, error) {
	id, secret := g.setting("PAYPAL_CLIENT_ID"), g.setting("PAYPAL_CLIENT_SECRET")
	if id == "" || secret == "" {
		return nil, ErrConfig
	}
	auth, _ := http.NewRequest("POST", host, nil)
	auth.SetBasicAuth(id, secret)
	var token struct {
		AccessToken string `json:"access_token"`
	}
	if err := g.request(ctx, "POST", host+"/v1/oauth2/token", "application/x-www-form-urlencoded", []byte("grant_type=client_credentials"), auth.Header, &token); err != nil {
		return nil, err
	}
	if token.AccessToken == "" {
		return nil, ErrProvider
	}
	return http.Header{"Authorization": {"Bearer " + token.AccessToken}, "Prefer": {"return=representation"}}, nil
}

type Event struct{ Provider, ID, Type, Object string }

// AuthenticateEvent verifies the exact Stripe raw payload or calls PayPal's official verification API.
// Authenticated events outside the configured subscriptions return a nil event.
func AuthenticateEvent(ctx context.Context, project, provider string, h http.Header, raw []byte) (*Event, error) {
	if project == "" || len(raw) == 0 || len(raw) > 65536 {
		return nil, ErrInvalid
	}
	g, err := projectGateway(ctx, project, provider, true)
	if err != nil {
		return nil, err
	}
	switch provider {
	case "stripe":
		return g.stripeEvent(h, raw, time.Now())
	case "paypal":
		return g.paypalEvent(ctx, h, raw, time.Now())
	default:
		return nil, ErrInvalid
	}
}

func (g gateway) stripeEvent(h http.Header, raw []byte, now time.Time) (*Event, error) {
	secret := g.setting("STRIPE_WEBHOOK_SECRET")
	if !strings.HasPrefix(secret, "whsec_") || len(secret) < 16 {
		return nil, ErrConfig
	}
	signature := h.Get("Stripe-Signature")
	if len(signature) == 0 || len(signature) > 2048 {
		return nil, ErrSignature
	}
	var stamp string
	var signatures [][]byte
	for _, part := range strings.Split(signature, ",") {
		k, v, ok := strings.Cut(strings.TrimSpace(part), "=")
		if !ok {
			continue
		}
		if k == "t" {
			if stamp != "" {
				return nil, ErrSignature
			}
			stamp = v
		}
		if k == "v1" {
			if b, err := hex.DecodeString(v); err == nil && len(b) == 32 {
				signatures = append(signatures, b)
			}
		}
	}
	n, err := strconv.ParseInt(stamp, 10, 64)
	if err != nil || n < now.Unix()-300 || n > now.Unix()+300 {
		return nil, ErrSignature
	}
	m := hmac.New(sha256.New, []byte(secret))
	m.Write([]byte(stamp + "."))
	m.Write(raw)
	want := m.Sum(nil)
	ok := false
	for _, candidate := range signatures {
		if hmac.Equal(candidate, want) {
			ok = true
		}
	}
	if !ok {
		return nil, ErrSignature
	}
	var e struct {
		ID   string `json:"id"`
		Type string `json:"type"`
		Live *bool  `json:"livemode"`
		Data struct {
			Object struct {
				ID string `json:"id"`
			} `json:"object"`
		} `json:"data"`
	}
	if json.Unmarshal(raw, &e) != nil || e.Live == nil || *e.Live != (g.setting("LIVE") == "true") || !eventID.MatchString(e.ID) || !strings.HasPrefix(e.ID, "evt_") {
		return nil, ErrInvalid
	}
	switch e.Type {
	case "checkout.session.completed", "checkout.session.expired", "checkout.session.async_payment_succeeded", "checkout.session.async_payment_failed":
		if !sessionRE.MatchString(e.Data.Object.ID) {
			return nil, ErrInvalid
		}
	case "refund.created", "refund.updated", "refund.failed":
		if !refundID.MatchString(e.Data.Object.ID) {
			return nil, ErrInvalid
		}
	default:
		return nil, nil
	}
	return &Event{"stripe", e.ID, e.Type, e.Data.Object.ID}, nil
}

func (g gateway) paypalEvent(ctx context.Context, h http.Header, raw []byte, now time.Time) (*Event, error) {
	hook := g.setting("PAYPAL_WEBHOOK_ID")
	if hook == "" {
		return nil, ErrConfig
	}
	stamp := h.Get("Paypal-Transmission-Time")
	t, err := time.Parse(time.RFC3339Nano, stamp)
	if err != nil || t.Before(now.Add(-5*time.Minute)) || t.After(now.Add(5*time.Minute)) {
		return nil, ErrSignature
	}
	host := "https://api-m.sandbox.paypal.com"
	certHosts := []string{"api.sandbox.paypal.com", "api-m.sandbox.paypal.com"}
	if g.setting("LIVE") == "true" {
		host = "https://api-m.paypal.com"
		certHosts = []string{"api.paypal.com", "api-m.paypal.com"}
	}
	cert := approvalURL(h.Get("Paypal-Cert-Url"), certHosts...)
	u, err := url.Parse(cert)
	if err != nil || cert == "" || !certificatePath.MatchString(u.EscapedPath()) || u.RawQuery != "" || u.Fragment != "" {
		return nil, ErrSignature
	}
	sig := h.Get("Paypal-Transmission-Sig")
	transmission := h.Get("Paypal-Transmission-Id")
	if sig == "" || len(sig) > 2048 || !eventID.MatchString(transmission) || h.Get("Paypal-Auth-Algo") != "SHA256withRSA" {
		return nil, ErrSignature
	}
	var e struct {
		ID       string `json:"id"`
		Type     string `json:"event_type"`
		Resource struct {
			ID         string `json:"id"`
			Supplement struct {
				Related struct {
					Order string `json:"order_id"`
				} `json:"related_ids"`
			} `json:"supplementary_data"`
		} `json:"resource"`
	}
	if json.Unmarshal(raw, &e) != nil || !eventID.MatchString(e.ID) {
		return nil, ErrInvalid
	}
	input := map[string]any{"auth_algo": "SHA256withRSA", "cert_url": cert, "transmission_id": transmission, "transmission_sig": sig, "transmission_time": stamp, "webhook_id": hook, "webhook_event": json.RawMessage(raw)}
	body, err := json.Marshal(input)
	if err != nil {
		return nil, ErrInvalid
	}
	headers, err := g.paypalToken(ctx, host)
	if err != nil {
		return nil, err
	}
	var result struct {
		Status string `json:"verification_status"`
	}
	if err = g.request(ctx, "POST", host+"/v1/notifications/verify-webhook-signature", "application/json", body, headers, &result); err != nil {
		return nil, err
	}
	if result.Status != "SUCCESS" {
		return nil, ErrSignature
	}
	var object string
	switch e.Type {
	case "CHECKOUT.ORDER.APPROVED", "CHECKOUT.ORDER.COMPLETED", "PAYMENT.CAPTURE.REFUNDED":
		object = e.Resource.ID
	case "PAYMENT.CAPTURE.COMPLETED", "PAYMENT.CAPTURE.PENDING", "PAYMENT.CAPTURE.DENIED":
		object = e.Resource.Supplement.Related.Order
	default:
		return nil, nil
	}
	if !orderRE.MatchString(object) {
		return nil, ErrInvalid
	}
	return &Event{"paypal", e.ID, e.Type, object}, nil
}

func Reconcile(ctx context.Context, project string, event Event) (any, error) {
	g, err := projectGateway(ctx, project, event.Provider, false)
	if err != nil {
		return nil, err
	}
	return g.reconcile(ctx, event)
}
func (g gateway) reconcile(ctx context.Context, event Event) (any, error) {
	switch {
	case event.Provider == "paypal" && event.Type == "PAYMENT.CAPTURE.REFUNDED":
		return g.paypal(ctx, "get_refund", map[string]any{"refund_id": event.Object}, "")
	case event.Provider == "paypal":
		out, err := g.paypal(ctx, "get_order", map[string]any{"order_id": event.Object}, "")
		if err == nil {
			delete(out.(map[string]any), "approval_url")
		}
		return out, err
	case event.Provider == "stripe" && strings.HasPrefix(event.Type, "checkout.session."):
		out, err := g.stripe(ctx, "get_checkout", map[string]any{"session_id": event.Object}, "")
		if err == nil {
			delete(out.(map[string]any), "checkout_url")
		}
		return out, err
	case event.Provider == "stripe" && strings.HasPrefix(event.Type, "refund.") && refundID.MatchString(event.Object):
		return g.stripe(ctx, "get_refund", map[string]any{"refund_id": event.Object}, "")
	default:
		return nil, ErrInvalid
	}
}
