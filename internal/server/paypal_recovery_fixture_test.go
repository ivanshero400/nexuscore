package server

import (
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"

	"nexuscore/internal/integrations"
)

// The adapter still requests its normal sandbox hostname. The private test
// transport permits only that origin and verifies the local fixture's TLS certificate.
type recoveryPayPalTransport struct {
	origin *url.URL
	tls    http.RoundTripper
}

func (p recoveryPayPalTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.URL.Scheme != "https" || r.URL.Host != "api-m.sandbox.paypal.com" || r.URL.User != nil {
		return nil, errors.New("unconfigured fixture destination")
	}
	req := r.Clone(r.Context())
	req.URL.Host = p.origin.Host
	req.Host = p.origin.Host
	return p.tls.RoundTrip(req)
}

type payPalRecoveryStats struct {
	TokenAttempts, CreateAttempts, CreateEffects, CaptureAttempts, CaptureEffects, OrderReads int
	LostCreateResponses, LostCaptureResponses                                                 int
	CreateRequestIDs, CaptureRequestIDs                                                       []string
}

type recoveryPayPalAmount struct {
	Currency string `json:"currency_code"`
	Value    string `json:"value"`
}

type recoveryPayPalOrder struct {
	id, owner, capture string
	amount             recoveryPayPalAmount
}

func (o recoveryPayPalOrder) response() obj {
	unit := obj{"reference_id": o.owner, "amount": o.amount}
	status := "APPROVED"
	if o.capture != "" {
		status = "COMPLETED"
		unit["payments"] = obj{"captures": []obj{{"id": o.capture, "status": "COMPLETED", "amount": o.amount}}}
	}
	return obj{"id": o.id, "status": status, "purchase_units": []obj{unit}}
}

type payPalRecoveryFixture struct {
	sync.Mutex
	clientID, clientSecret, token string
	orders                        map[string]*recoveryPayPalOrder
	creates, captures             map[string]string // provider request ID -> order ID
	dropCreate, dropCapture       bool
	totals                        payPalRecoveryStats
}

func newPayPalRecoveryFixture(t *testing.T) *payPalRecoveryFixture {
	t.Helper()
	p := &payPalRecoveryFixture{
		clientID: rand.Text(), clientSecret: rand.Text(), token: rand.Text(),
		orders: map[string]*recoveryPayPalOrder{}, creates: map[string]string{}, captures: map[string]string{},
	}
	srv := httptest.NewTLSServer(http.HandlerFunc(p.serve))
	t.Cleanup(srv.Close)
	origin, err := url.Parse(srv.URL)
	if err != nil {
		t.Fatal("invalid fixture address")
	}
	original := http.DefaultTransport
	http.DefaultTransport = recoveryPayPalTransport{origin: origin, tls: srv.Client().Transport}
	t.Cleanup(func() { http.DefaultTransport = original })
	return p
}

func (p *payPalRecoveryFixture) configureProject(t *testing.T, project string) {
	t.Helper()
	prefix := integrations.CredentialPrefix(project)
	t.Setenv(prefix+"PAYPAL_CLIENT_ID", p.clientID)
	t.Setenv(prefix+"PAYPAL_CLIENT_SECRET", p.clientSecret)
	t.Setenv(prefix+"LIVE", "false")
	t.Setenv(prefix+"RETURN_URL", "https://127.0.0.1/return")
	t.Setenv(prefix+"CANCEL_URL", "https://127.0.0.1/cancel")
}

func (p *payPalRecoveryFixture) loseNextCreate() {
	p.Lock()
	defer p.Unlock()
	p.dropCreate = true
}

func (p *payPalRecoveryFixture) loseNextCapture() {
	p.Lock()
	defer p.Unlock()
	p.dropCapture = true
}

func (p *payPalRecoveryFixture) stats() payPalRecoveryStats {
	p.Lock()
	defer p.Unlock()
	s := p.totals
	s.CreateRequestIDs = slices.Clone(s.CreateRequestIDs)
	s.CaptureRequestIDs = slices.Clone(s.CaptureRequestIDs)
	return s
}

var recoveryPayPalRequestID = regexp.MustCompile(`^[a-f0-9]{36}$`)

func (p *payPalRecoveryFixture) serve(w http.ResponseWriter, r *http.Request) {
	p.Lock()
	defer p.Unlock()
	w.Header().Set("Content-Type", "application/json")
	if r.Method == "POST" && r.URL.Path == "/v1/oauth2/token" {
		p.totals.TokenAttempts++
		id, secret, ok := r.BasicAuth()
		if !ok || id != p.clientID || secret != p.clientSecret || r.PostFormValue("grant_type") != "client_credentials" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		json.NewEncoder(w).Encode(obj{"access_token": p.token, "token_type": "Bearer"})
		return
	}
	if r.Header.Get("Authorization") != "Bearer "+p.token {
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	const orders = "/v2/checkout/orders"
	if r.Method == "POST" && r.URL.Path == orders {
		p.create(w, r)
		return
	}
	id, ok := strings.CutPrefix(r.URL.Path, orders+"/")
	if !ok {
		w.WriteHeader(http.StatusNotFound)
		return
	}
	if r.Method == "POST" && strings.HasSuffix(id, "/capture") {
		p.capture(w, r, strings.TrimSuffix(id, "/capture"))
		return
	}
	if o := p.orders[id]; o != nil && r.Method == "GET" {
		p.totals.OrderReads++
		json.NewEncoder(w).Encode(o.response())
		return
	}
	w.WriteHeader(http.StatusNotFound)
}

func (p *payPalRecoveryFixture) create(w http.ResponseWriter, r *http.Request) {
	p.totals.CreateAttempts++
	key := r.Header.Get("PayPal-Request-Id")
	p.totals.CreateRequestIDs = append(p.totals.CreateRequestIDs, key)
	var payload struct {
		Intent string `json:"intent"`
		Units  []struct {
			Reference string               `json:"reference_id"`
			Amount    recoveryPayPalAmount `json:"amount"`
		} `json:"purchase_units"`
	}
	if !recoveryPayPalRequestID.MatchString(key) || json.NewDecoder(r.Body).Decode(&payload) != nil ||
		payload.Intent != "CAPTURE" || len(payload.Units) != 1 || payload.Units[0].Reference == "" ||
		payload.Units[0].Amount.Currency == "" || payload.Units[0].Amount.Value == "" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	// A replay returns the original committed representation, including its
	// amount even if the caller supplied a different one under the same key.
	o := p.orders[p.creates[key]]
	if o == nil {
		p.totals.CreateEffects++
		id := fmt.Sprintf("ORDER%d", p.totals.CreateEffects)
		o = &recoveryPayPalOrder{id: id, owner: payload.Units[0].Reference, amount: payload.Units[0].Amount}
		p.orders[id] = o
		p.creates[key] = id
	}
	if p.dropCreate {
		p.dropCreate = false
		p.totals.LostCreateResponses++
		w.WriteHeader(http.StatusRequestTimeout)
		return
	}
	json.NewEncoder(w).Encode(o.response())
}

func (p *payPalRecoveryFixture) capture(w http.ResponseWriter, r *http.Request, id string) {
	p.totals.CaptureAttempts++
	key := r.Header.Get("PayPal-Request-Id")
	p.totals.CaptureRequestIDs = append(p.totals.CaptureRequestIDs, key)
	o := p.orders[id]
	if o == nil || !recoveryPayPalRequestID.MatchString(key) {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	captured, replay := p.captures[key]
	if replay && captured != id || !replay && o.capture != "" {
		w.WriteHeader(http.StatusUnprocessableEntity)
		return
	}
	if !replay {
		p.totals.CaptureEffects++
		p.captures[key] = id
		o.capture = fmt.Sprintf("CAPTURE%d", p.totals.CaptureEffects)
	}
	if p.dropCapture {
		p.dropCapture = false
		p.totals.LostCaptureResponses++
		// The effect is committed. End this real HTTP response before its
		// declared body length, so the caller cannot receive a usable receipt.
		w.Header().Set("Content-Length", "20")
		w.WriteHeader(http.StatusOK)
		fmt.Fprint(w, "{")
		return
	}
	json.NewEncoder(w).Encode(o.response())
}
