package server

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"slices"
	"strings"
	"sync"
	"testing"

	"nexuscore/internal/integrations"
)

type stripeRecoveryStats struct {
	CheckoutReads, RefundReads, RefundAttempts, RefundEffects int
	LostRefundResponses, StaleCheckoutResponses               int
	StaleRefundResponses, WrongSessionResponses               int
	RefundRequestIDs                                          []string
}

type recoveryCheckout struct {
	id, owner, intent string
	amount            int
}

func (c recoveryCheckout) checkout() obj {
	return obj{"id": c.id, "client_reference_id": c.owner, "status": "complete", "payment_status": "paid",
		"payment_intent": c.intent, "currency": "usd", "amount_total": c.amount, "url": "https://checkout.stripe.com/c/pay/fixture"}
}

func (c recoveryCheckout) refund(id, session string) obj {
	return obj{"id": id, "status": "succeeded", "currency": "usd", "amount": c.amount, "payment_intent": c.intent,
		"metadata": obj{"nexus_owner": c.owner, "nexus_session": session}}
}

type stripeRecoveryFixture struct {
	mu                           sync.Mutex
	merchant                     string
	hook                         map[string]string // project -> inbound signing credential
	checkouts                    map[string]recoveryCheckout
	refunds                      map[string]string // refund ID -> checkout ID
	refunded                     map[string]string // checkout ID -> full refund
	ledger                       map[string]string // provider idempotency key -> committed refund
	staleCheckouts, staleRefunds map[string]string
	truncateNext                 bool
	wrongSession                 string
	totals                       stripeRecoveryStats
}

func newStripeRecoveryFixture(t *testing.T) *stripeRecoveryFixture {
	t.Helper()
	p := &stripeRecoveryFixture{
		merchant: "sk_test_" + rand.Text(), hook: map[string]string{}, checkouts: map[string]recoveryCheckout{},
		refunds: map[string]string{}, refunded: map[string]string{}, ledger: map[string]string{},
		staleCheckouts: map[string]string{}, staleRefunds: map[string]string{},
	}
	server := httptest.NewTLSServer(http.HandlerFunc(p.serve))
	t.Cleanup(server.Close)
	origin, err := url.Parse(server.URL)
	if err != nil {
		t.Fatal("invalid fixture TLS address")
	}
	original := http.DefaultTransport
	// The existing test transport permits only https://api.stripe.com. This
	// TLS client verifies the loopback listener against its own certificate.
	http.DefaultTransport = testProviderTransport{server: origin, base: server.Client().Transport}
	t.Cleanup(func() { http.DefaultTransport = original })
	return p
}

func (p *stripeRecoveryFixture) configureProject(t *testing.T, project string) string {
	t.Helper()
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.hook[project] == "" {
		p.hook[project] = "whsec_" + rand.Text()
	}
	prefix := integrations.CredentialPrefix(project)
	t.Setenv(prefix+"STRIPE_KEY", p.merchant)
	t.Setenv(prefix+"STRIPE_WEBHOOK_SECRET", p.hook[project])
	t.Setenv(prefix+"LIVE", "false")
	return p.hook[project]
}

func (p *stripeRecoveryFixture) seedCheckout(project string, amountMinor int) string {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.hook[project] == "" || amountMinor <= 0 || len(p.checkouts) >= 64 {
		panic("invalid fixture checkout")
	}
	n := len(p.checkouts) + 1
	id := fmt.Sprintf("cs_test_Fixture%d", n)
	owner := strings.ToLower(strings.TrimSuffix(strings.TrimPrefix(integrations.CredentialPrefix(project), "NEXUS_PAY_"), "_"))
	p.checkouts[id] = recoveryCheckout{id: id, owner: owner, intent: fmt.Sprintf("pi_Fixture%d", n), amount: amountMinor}
	return id
}

func (p *stripeRecoveryFixture) recordRefund(session string) string {
	id := fmt.Sprintf("re_Fixture%d", len(p.refunds)+1)
	p.refunds[id] = session
	p.refunded[session] = id
	return id
}

func (p *stripeRecoveryFixture) seedRefund(session string) string {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.checkouts[session].id == "" || p.refunded[session] != "" {
		panic("fixture refund must reference a paid, unrefunded session")
	}
	return p.recordRefund(session)
}

func (p *stripeRecoveryFixture) refundFor(session string) string {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.refunded[session]
}

func (p *stripeRecoveryFixture) staleNextCheckout(wanted, replacement string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if wanted == replacement || p.checkouts[wanted].id == "" || p.checkouts[replacement].id == "" {
		panic("invalid fixture checkout substitution")
	}
	p.staleCheckouts[wanted] = replacement
}

func (p *stripeRecoveryFixture) staleNextRefund(wanted, replacement string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if wanted == replacement || p.refunds[wanted] == "" || p.refunds[replacement] == "" {
		panic("invalid fixture refund substitution")
	}
	p.staleRefunds[wanted] = replacement
}

func (p *stripeRecoveryFixture) loseNextRefund() {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.truncateNext = true
}

func (p *stripeRecoveryFixture) wrongNextRefundSession(session string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.checkouts[session].id == "" {
		panic("invalid fixture refund metadata substitution")
	}
	p.wrongSession = session
}

func (p *stripeRecoveryFixture) stats() stripeRecoveryStats {
	p.mu.Lock()
	defer p.mu.Unlock()
	s := p.totals
	s.RefundRequestIDs = slices.Clone(s.RefundRequestIDs)
	return s
}

func (p *stripeRecoveryFixture) serve(w http.ResponseWriter, r *http.Request) {
	p.mu.Lock()
	defer p.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	if r.Header.Get("Authorization") != "Bearer "+p.merchant || r.Header.Get("Stripe-Version") != "2024-06-20" {
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	if session, ok := strings.CutPrefix(r.URL.Path, "/v1/checkout/sessions/"); ok && r.Method == "GET" {
		p.totals.CheckoutReads++
		if replacement := p.staleCheckouts[session]; replacement != "" {
			delete(p.staleCheckouts, session)
			session = replacement
			p.totals.StaleCheckoutResponses++
		}
		if c, ok := p.checkouts[session]; ok {
			json.NewEncoder(w).Encode(c.checkout())
			return
		}
	} else if id, ok := strings.CutPrefix(r.URL.Path, "/v1/refunds/"); ok && r.Method == "GET" {
		p.totals.RefundReads++
		if replacement := p.staleRefunds[id]; replacement != "" {
			delete(p.staleRefunds, id)
			id = replacement
			p.totals.StaleRefundResponses++
		}
		if session := p.refunds[id]; session != "" {
			json.NewEncoder(w).Encode(p.checkouts[session].refund(id, session))
			return
		}
	} else if r.URL.Path == "/v1/refunds" && r.Method == "POST" {
		p.postRefund(w, r)
		return
	}
	w.WriteHeader(http.StatusNotFound)
}

func (p *stripeRecoveryFixture) postRefund(w http.ResponseWriter, r *http.Request) {
	p.totals.RefundAttempts++
	key := r.Header.Get("Idempotency-Key")
	if len(p.totals.RefundRequestIDs) >= 512 {
		w.WriteHeader(http.StatusTooManyRequests)
		return
	}
	p.totals.RefundRequestIDs = append(p.totals.RefundRequestIDs, key)
	_, err := hex.DecodeString(key)
	r.Body = http.MaxBytesReader(w, r.Body, 4096)
	if len(key) != 36 || err != nil || r.ParseForm() != nil || len(r.PostForm) != 3 {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	session := r.PostForm.Get("metadata[nexus_session]")
	c, ok := p.checkouts[session]
	if !ok || r.PostForm.Get("metadata[nexus_owner]") != c.owner || r.PostForm.Get("payment_intent") != c.intent {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	id := p.ledger[key]
	switch {
	case id != "" && p.refunds[id] != session:
		w.WriteHeader(http.StatusConflict)
		return
	case id == "" && p.refunded[session] != "":
		w.WriteHeader(http.StatusBadRequest)
		return
	case id == "":
		id = p.recordRefund(session)
		p.ledger[key] = id
		p.totals.RefundEffects++
	}
	if p.truncateNext {
		p.truncateNext = false
		p.totals.LostRefundResponses++
		w.Header().Set("Content-Length", "20")
		w.WriteHeader(http.StatusOK)
		fmt.Fprint(w, "{")
		return
	}
	if p.wrongSession != "" {
		session, p.wrongSession = p.wrongSession, ""
		p.totals.WrongSessionResponses++
	}
	json.NewEncoder(w).Encode(c.refund(id, session))
}
