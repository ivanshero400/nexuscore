package identity

import (
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/big"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"

	"golang.org/x/oauth2"
)

type localOIDC struct {
	issuer, nonce, challenge string
	wrongNonce               bool
	key                      *rsa.PrivateKey
}

func (p *localOIDC) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	out := map[string]any{}
	switch r.URL.Path {
	case "/.well-known/openid-configuration":
		out = map[string]any{"issuer": p.issuer, "authorization_endpoint": p.issuer + "/auth", "token_endpoint": p.issuer + "/token", "jwks_uri": p.issuer + "/keys", "id_token_signing_alg_values_supported": []string{"RS256"}}
	case "/keys":
		out["keys"] = []map[string]string{{"kty": "RSA", "use": "sig", "kid": "local", "alg": "RS256", "n": base64.RawURLEncoding.EncodeToString(p.key.N.Bytes()), "e": base64.RawURLEncoding.EncodeToString(big.NewInt(int64(p.key.E)).Bytes())}}
	case "/token":
		binding := r.FormValue("code_verifier")
		digest := sha256.Sum256([]byte(binding))
		if r.FormValue("code") != "test-authorization-code" || base64.RawURLEncoding.EncodeToString(digest[:]) != p.challenge {
			http.Error(w, "code rejected", 400)
			return
		}
		nonce := p.nonce
		if p.wrongNonce {
			nonce = "different"
		}
		enc := base64.RawURLEncoding.EncodeToString
		header := enc([]byte(`{"alg":"RS256","kid":"local"}`))
		claims, _ := json.Marshal(map[string]any{"iss": p.issuer, "sub": "provider-account", "aud": "client-id", "nonce": nonce, "exp": time.Now().Add(time.Hour).Unix(), "iat": time.Now().Unix()})
		payload := header + "." + enc(claims)
		digest = sha256.Sum256([]byte(payload))
		signature, e := rsa.SignPKCS1v15(rand.Reader, p.key, crypto.SHA256, digest[:])
		if e != nil {
			http.Error(w, "signing failed", 500)
			return
		}
		out = map[string]any{"access_token": "local-provider-opaque-token", "token_type": "Bearer", "id_token": payload + "." + enc(signature)}
	default:
		http.NotFound(w, r)
		return
	}
	_ = json.NewEncoder(w).Encode(out)
}

func TestPostgresOIDCCodeExchange(t *testing.T) {
	_, begin := identityDB(t)
	key, e := rsa.GenerateKey(rand.Reader, 2048)
	if e != nil {
		t.Fatal(e)
	}
	provider := &localOIDC{key: key}
	upstream := httptest.NewTLSServer(provider)
	defer upstream.Close()
	provider.issuer = upstream.URL
	prefix := "NEXUS_AUTH_TEST_OIDC_"
	t.Setenv(prefix+"ISSUER", provider.issuer)
	t.Setenv(prefix+"CLIENT_ID", "client-id")
	t.Setenv(prefix+"CLIENT_SECRET", "test-secret")
	t.Setenv(prefix+"REDIRECT_URL", "https://app.example.test/callback/oidc")
	s := New(begin)
	s.client = upstream.Client()
	start := func() map[string]string {
		raw, e := request(t, s, "oauth_start", `{"provider":"oidc"}`, "")
		if e != nil {
			t.Fatal(e)
		}
		ctx := raw.(map[string]string)
		u, e := url.Parse(ctx["authorization_url"])
		if e != nil {
			t.Fatal(e)
		}
		provider.nonce = u.Query().Get("nonce")
		provider.challenge = u.Query().Get("code_challenge")
		if provider.nonce == "" || provider.challenge == "" || u.Query().Get("code_challenge_method") != "S256" || u.Query().Get("state") != ctx["state"] {
			t.Fatal("incomplete authorize request")
		}
		return ctx
	}
	exchange := func(c map[string]string, binding string) (Session, error) {
		b, _ := json.Marshal(map[string]string{"state": c["state"], "binding": binding, "provider": "oidc", "code": "test-authorization-code"})
		v, e := request(t, s, "oauth_finish", string(b), "")
		if e != nil {
			return Session{}, e
		}
		return v.(Session), nil
	}
	first := start()
	wrong, _ := token("nb_")
	if _, e = exchange(first, wrong); !errors.Is(e, denied) {
		t.Fatal("wrong browser binding accepted")
	}
	a, e := exchange(first, first["binding"])
	if e != nil {
		t.Fatal(e)
	}
	if _, e = exchange(first, first["binding"]); !errors.Is(e, denied) {
		t.Fatal("OAuth replay accepted")
	}
	second := start()
	b, e := exchange(second, second["binding"])
	if e != nil || b.User.ID != a.User.ID {
		t.Fatal("stable subject mapping failed", e)
	}
	if _, e = request(t, s, "me", "", a.Token); e != nil {
		t.Fatal(e)
	}
	invalid := start()
	provider.wrongNonce = true
	if _, e = exchange(invalid, invalid["binding"]); !errors.Is(e, denied) {
		t.Fatal("wrong ID token nonce accepted")
	}
}

type socialRoundTrip func(*http.Request) (*http.Response, error)

func (f socialRoundTrip) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestSocialProfileAdapters(t *testing.T) {
	for _, name := range []string{"facebook", "x"} {
		prefix := "NEXUS_AUTH_TEST_" + strings.ToUpper(name) + "_"
		t.Setenv(prefix+"CLIENT_ID", "app")
		t.Setenv(prefix+"CLIENT_SECRET", "secret")
		t.Setenv(prefix+"REDIRECT_URL", "https://app.example.test/callback/"+name)
		p, ok := settings("test", name)
		if !ok {
			t.Fatal("missing provider")
		}
		c := &http.Client{Transport: socialRoundTrip(func(r *http.Request) (*http.Response, error) {
			if r.Header.Get("Authorization") != "Bearer profile-test" || !strings.HasPrefix(r.URL.String(), p.profile) {
				return nil, fmt.Errorf("bad identity request")
			}
			body := `{"data":{"id":"12345"}}`
			if name == "facebook" {
				if len(r.URL.Query().Get("appsecret_proof")) != 64 {
					return nil, fmt.Errorf("missing app proof")
				}
				body = `{"id":"54321"}`
			}
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(body))}, nil
		})}
		id, e := p.subject(context.Background(), c, &oauth2.Token{AccessToken: "profile-test"}, "")
		if e != nil || id == "" {
			t.Fatal("social proof failed", e)
		}
	}
}

func TestOIDCTokenAuthDiscovery(t *testing.T) {
	for _, tc := range []struct {
		name    string
		methods []string
		want    oauth2.AuthStyle
		err     error
	}{
		{"omitted", nil, oauth2.AuthStyleInHeader, nil},
		{"basic", []string{"client_secret_basic"}, oauth2.AuthStyleInHeader, nil},
		{"post", []string{"client_secret_post"}, oauth2.AuthStyleInParams, nil},
		{"both", []string{"client_secret_post", "client_secret_basic"}, oauth2.AuthStyleInHeader, nil},
		{"unsupported", []string{"private_key_jwt"}, 0, unavailable},
		{"empty", []string{}, 0, unavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				issuer := "https://" + r.Host
				doc := map[string]any{"issuer": issuer, "authorization_endpoint": issuer + "/authorize", "token_endpoint": issuer + "/token", "jwks_uri": issuer + "/jwks"}
				if tc.methods != nil {
					doc["token_endpoint_auth_methods_supported"] = tc.methods
				}
				w.Header().Set("Content-Type", "application/json")
				_ = json.NewEncoder(w).Encode(doc)
			}))
			defer server.Close()
			p := provider{issuer: server.URL}
			ctx := context.WithValue(context.Background(), oauth2.HTTPClient, server.Client())
			if err := p.discover(ctx); err != tc.err || p.config.Endpoint.AuthStyle != tc.want {
				t.Fatalf("discovery returned style %d, error %v", p.config.Endpoint.AuthStyle, err)
			}
		})
	}
}

func TestOAuthExchangeFailure(t *testing.T) {
	for _, tc := range []struct {
		status int
		code   string
		want   error
	}{
		{400, "invalid_grant", denied}, {401, "invalid_client", unavailable},
		{400, "unauthorized_client", unavailable}, {400, "temporarily_unavailable", unavailable},
		{400, "server_error", unavailable}, {408, "", unavailable}, {429, "", unavailable},
		{503, "", unavailable}, {302, "", unavailable}, {200, "", unavailable},
	} {
		err := &oauth2.RetrieveError{Response: &http.Response{StatusCode: tc.status}, ErrorCode: tc.code}
		if got := exchangeFailure(err); got != tc.want {
			t.Errorf("status %d, code %q: got %v", tc.status, tc.code, got)
		}
	}
	if got := exchangeFailure(context.DeadlineExceeded); got != unavailable {
		t.Errorf("timeout: got %v", got)
	}
}
