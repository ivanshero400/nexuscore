package server

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"net/http"
	"net/http/httptest"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"testing"
)

type smsRecoveryTransport struct {
	origin *url.URL
	tls    http.RoundTripper
}

func (p smsRecoveryTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.URL.Scheme != "https" || r.URL.Host != "verify.twilio.com" || r.URL.User != nil {
		return nil, errors.New("unconfigured fixture destination")
	}
	req := r.Clone(r.Context())
	req.URL.Host = p.origin.Host
	req.Host = p.origin.Host
	return p.tls.RoundTrip(req)
}

type smsRecoveryStats struct {
	StartAttempts, CheckAttempts, Pending, Approved, WrongCode, Unavailable, Unauthorized, RateLimited int
}

type smsRecoveryService struct {
	account, secret, id string
	codes               map[string]string
	failures            map[string]int
	counts              smsRecoveryStats
}

type smsRecoveryFixture struct {
	mu       sync.Mutex
	projects map[string]*smsRecoveryService
	services map[string]*smsRecoveryService
	issued   map[string]bool
}

func newSMSRecoveryFixture(t *testing.T) *smsRecoveryFixture {
	t.Helper()
	p := &smsRecoveryFixture{
		projects: map[string]*smsRecoveryService{}, services: map[string]*smsRecoveryService{}, issued: map[string]bool{},
	}
	server := httptest.NewTLSServer(http.HandlerFunc(p.serve))
	t.Cleanup(server.Close)
	origin, err := url.Parse(server.URL)
	if err != nil {
		t.Fatal("invalid fixture TLS address")
	}
	// This process-local test transport accepts only the production adapter's
	// fixed Verify hostname. The TLS client trusts the local server's certificate.
	original := http.DefaultTransport
	http.DefaultTransport = smsRecoveryTransport{origin: origin, tls: server.Client().Transport}
	t.Cleanup(func() { http.DefaultTransport = original })
	return p
}

func smsFixtureID(prefix string) string {
	b := make([]byte, 16)
	rand.Read(b)
	return prefix + hex.EncodeToString(b)
}

func (p *smsRecoveryFixture) configureProject(t *testing.T, project string) {
	t.Helper()
	p.mu.Lock()
	defer p.mu.Unlock()
	s := p.projects[project]
	if s == nil {
		if len(p.projects) >= 16 {
			t.Fatal("too many fixture projects")
		}
		s = &smsRecoveryService{account: smsFixtureID("AC"), secret: rand.Text(), id: smsFixtureID("VA"),
			codes: map[string]string{}, failures: map[string]int{}}
		p.projects[project] = s
		p.services[s.id] = s
	}
	prefix := "NEXUS_AUTH_" + strings.ToUpper(project) + "_TWILIO_"
	t.Setenv(prefix+"ACCOUNT_SID", s.account)
	t.Setenv(prefix+"AUTH_TOKEN", s.secret)
	t.Setenv(prefix+"VERIFY_SERVICE", s.id)
}

func (p *smsRecoveryFixture) code(project, phone string) string {
	p.mu.Lock()
	defer p.mu.Unlock()
	if s := p.projects[project]; s != nil {
		return s.codes[phone]
	}
	return ""
}

func (p *smsRecoveryFixture) stats(project string) smsRecoveryStats {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.projects[project].counts
}

func (p *smsRecoveryFixture) failNext(project, action string, status int) {
	p.mu.Lock()
	defer p.mu.Unlock()
	s := p.projects[project]
	if s == nil || (action != "start" && action != "check") || (status != 401 && status != 429 && status != 503) || s.failures[action] != 0 {
		panic("invalid or already armed SMS fixture failure")
	}
	s.failures[action] = status
}

var fixtureE164 = regexp.MustCompile(`^\+[1-9][0-9]{6,14}$`)

// Never reuse a test code within the bounded fixture, even across service IDs
// for the same phone. Reserve 000000 and 999999 for deterministic wrong codes.
func (p *smsRecoveryFixture) nextCode() (string, bool) {
	if len(p.issued) >= 512 {
		return "", false
	}
	for {
		n, err := rand.Int(rand.Reader, big.NewInt(899999))
		if err != nil {
			return "", false
		}
		code := fmt.Sprint(100000 + n.Int64())
		if !p.issued[code] {
			p.issued[code] = true
			return code, true
		}
	}
}

func (p *smsRecoveryFixture) serve(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	const prefix = "/v2/Services/"
	rest, ok := strings.CutPrefix(r.URL.Path, prefix)
	serviceID, endpoint, _ := strings.Cut(rest, "/")
	if !ok || r.Method != http.MethodPost || r.URL.RawQuery != "" {
		w.WriteHeader(http.StatusNotFound)
		return
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	s := p.services[serviceID]
	if s == nil {
		w.WriteHeader(http.StatusNotFound)
		return
	}
	var action string
	switch endpoint {
	case "Verifications":
		action = "start"
		s.counts.StartAttempts++
	case "VerificationCheck":
		action = "check"
		s.counts.CheckAttempts++
	default:
		w.WriteHeader(http.StatusNotFound)
		return
	}
	account, secret, auth := r.BasicAuth()
	if !auth || account != s.account || secret != s.secret {
		s.counts.Unauthorized++
		w.WriteHeader(http.StatusUnauthorized)
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, 1024)
	if r.Header.Get("Content-Type") != "application/x-www-form-urlencoded" || r.ParseForm() != nil ||
		len(r.PostForm) != 2 || len(r.PostForm["To"]) != 1 || !fixtureE164.MatchString(r.PostForm.Get("To")) ||
		(action == "start" && (len(r.PostForm["Channel"]) != 1 || r.PostForm.Get("Channel") != "sms")) ||
		(action == "check" && (len(r.PostForm["Code"]) != 1 || r.PostForm.Get("Code") == "")) {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	if status := s.failures[action]; status != 0 {
		delete(s.failures, action)
		switch status {
		case 401:
			s.counts.Unauthorized++
		case 429:
			s.counts.RateLimited++
		case 503:
			s.counts.Unavailable++
		}
		w.WriteHeader(status)
		return
	}
	phone := r.PostForm.Get("To")
	status := "pending"
	if action == "start" {
		if s.codes[phone] == "" {
			code, ok := p.nextCode()
			if !ok {
				w.WriteHeader(503)
				return
			}
			s.codes[phone] = code
		}
		s.counts.Pending++
		w.WriteHeader(http.StatusCreated)
	} else if code := s.codes[phone]; code != "" && code == r.PostForm.Get("Code") {
		delete(s.codes, phone)
		status = "approved"
		s.counts.Approved++
	} else {
		s.counts.WrongCode++
	}
	json.NewEncoder(w).Encode(obj{"service_sid": s.id, "to": phone, "status": status, "valid": status == "approved"})
}
