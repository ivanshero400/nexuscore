// Package integrations provides project-scoped, server-side payment adapters.
package integrations

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"strings"
)

type projectKey struct{}

// WithProject binds calls to the immutable project ID selected by the authorization layer.
func WithProject(ctx context.Context, id string) context.Context {
	return context.WithValue(ctx, projectKey{}, id)
}

// CredentialPrefix returns the deterministic namespace for this project's operator settings.
func CredentialPrefix(project string) string {
	sum := sha256.Sum256([]byte(project))
	return "NEXUS_PAY_" + strings.ToUpper(hex.EncodeToString(sum[:])) + "_"
}

type Operation struct {
	Name    string            `json:"name"`
	Fields  map[string]string `json:"fields"`
	Example map[string]any    `json:"example"`
	Result  []string          `json:"result"`
}

type Callback struct {
	Path           string   `json:"path"`
	Events         []string `json:"subscriptions"`
	Channel        string   `json:"verified_queue"`
	SigningSetting string   `json:"signing_setting"`
}
type Guide struct {
	Callback   Callback    `json:"callback"`
	ID         string      `json:"id"`
	Request    string      `json:"request"`
	Headers    []string    `json:"headers"`
	Operations []Operation `json:"operations"`
	Settings   []string    `json:"project_setting_suffixes"`
	Rules      []string    `json:"security_rules"`
	Reference  string      `json:"reference"`
}

func List() any {
	return []string{"paypal", "stripe"}
}

func Describe(id string) (any, bool) {
	guide := Guide{
		ID: id, Request: "POST /v1/projects/{id}/integrations/" + id + "/{operation}",
		Headers: []string{"Authorization: Bearer <project editor credential>", "Content-Type: application/json", "Idempotency-Key: <unique stable value>"},
		Rules:   []string{"Call from a trusted backend. Keep operator credentials off browsers and out of model prompts.", "On HTTP 502 outcome_unknown, keep the order pending. Retrieve its provider status if the ID is known. Within the provider retention window, retry with the original Idempotency-Key and identical input. After expiry reconcile before issuing a new write.", "Derive price and currency from server-owned order data. Persist the local order to provider object association before fulfillment.", "A redirect alone does not prove payment. Retrieve and match the provider status, amount and currency."},
	}
	switch id {
	case "paypal":
		guide.Rules = append(guide.Rules, "On HTTP 409 payment_mismatch from create_order, stop checkout and reconcile the original order amount and currency. Only give the buyer a link after the amounts match.")
		result := []string{"id", "status", "currency", "amount", "approval_url (when available)", "captures (when available)"}
		guide.Operations = []Operation{
			{"create_order", map[string]string{"currency": "USD, EUR, or GBP", "amount_minor": "integer 1–99999999 in hundredths of the currency"}, map[string]any{"currency": "USD", "amount_minor": 2450}, result},
			{"get_order", map[string]string{"order_id": "PayPal order ID"}, map[string]any{"order_id": "5O190127TN364715T"}, result},
			{"capture_order", map[string]string{"order_id": "buyer-approved PayPal order ID"}, map[string]any{"order_id": "5O190127TN364715T"}, result},
		}
		guide.Operations = append(guide.Operations, Operation{"refund_capture", map[string]string{"order_id": "original PayPal order ID", "capture_id": "capture in that order; full remaining amount"}, map[string]any{"order_id": "5O190127TN364715T", "capture_id": "3Y662965014333303"}, []string{"id", "status", "amount"}})
		guide.Settings = []string{"PAYPAL_WEBHOOK_ID", "PAYPAL_CLIENT_ID", "PAYPAL_CLIENT_SECRET", "RETURN_URL", "CANCEL_URL", "LIVE (optional)"}
		guide.Callback = Callback{"POST /v1/projects/{id}/payment-webhooks/paypal", []string{"CHECKOUT.ORDER.APPROVED", "CHECKOUT.ORDER.COMPLETED", "PAYMENT.CAPTURE.COMPLETED", "PAYMENT.CAPTURE.PENDING", "PAYMENT.CAPTURE.DENIED", "PAYMENT.CAPTURE.REFUNDED"}, "payment_events", "PAYPAL_WEBHOOK_ID"}
		guide.Reference = "https://developer.paypal.com/api/orders/v2"
	case "stripe":
		guide.Rules = append(guide.Rules, "For refund_checkout, keep the original session_id and Idempotency-Key across retries. A mismatched provider object returns outcome_unknown. Verify the refund using get_refund or an authenticated payment_events delivery before updating your local order.")
		result := []string{"id", "status", "payment_status", "amount_total", "currency", "checkout_url (when available)"}
		guide.Operations = []Operation{
			{"create_checkout", map[string]string{"price_id": "preconfigured one-time Stripe price ID", "quantity": "integer 1–99"}, map[string]any{"price_id": "price_Example", "quantity": 1}, result},
			{"get_checkout", map[string]string{"session_id": "Stripe Checkout session ID"}, map[string]any{"session_id": "cs_test_Example"}, result},
		}
		guide.Operations = append(guide.Operations, Operation{"refund_checkout", map[string]string{"session_id": "paid checkout session ID; full remaining amount"}, map[string]any{"session_id": "cs_test_Example"}, []string{"id", "status", "amount", "currency", "session_id"}})
		guide.Settings = []string{"STRIPE_WEBHOOK_SECRET", "STRIPE_KEY", "RETURN_URL", "CANCEL_URL", "LIVE (optional)"}
		guide.Callback = Callback{"POST /v1/projects/{id}/payment-webhooks/stripe", []string{"checkout.session.completed", "checkout.session.expired", "checkout.session.async_payment_succeeded", "checkout.session.async_payment_failed", "refund.created", "refund.updated", "refund.failed"}, "payment_events", "STRIPE_WEBHOOK_SECRET"}
		guide.Reference = "https://docs.stripe.com/api/checkout/sessions"
	default:
		return nil, false
	}
	guide.Operations = append(guide.Operations, Operation{"get_refund", map[string]string{"refund_id": "refund ID returned by this project"}, map[string]any{"refund_id": map[string]string{"paypal": "0K35355239430361V", "stripe": "re_Example"}[id]}, []string{"id", "status", "amount"}})
	guide.Rules = append(guide.Rules, "Reconcile full refunds by get_refund. Authenticated payment webhooks feed the reserved payment_events queue. Read docs/integrations.md for subscriptions and receipt handling.")
	return guide, true
}
