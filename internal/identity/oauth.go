package identity

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/coreos/go-oidc/v3/oidc"
	"golang.org/x/oauth2"
)

type provider struct {
	name, issuer, profile string
	config                oauth2.Config
	oidc                  *oidc.Provider
}

func oauthHTTPClient() *http.Client {
	return &http.Client{Timeout: 8 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}
func validTLS(raw string) bool {
	u, e := url.Parse(raw)
	return e == nil && u.Scheme == "https" && u.Hostname() != "" && u.User == nil && u.Fragment == ""
}

func settings(project, name string) (provider, bool) {
	p := provider{name: name}
	prefix := "NEXUS_AUTH_" + strings.ToUpper(project) + "_" + strings.ToUpper(name) + "_"
	p.config = oauth2.Config{ClientID: os.Getenv(prefix + "CLIENT_ID"), ClientSecret: os.Getenv(prefix + "CLIENT_SECRET"), RedirectURL: os.Getenv(prefix + "REDIRECT_URL")}
	if p.config.ClientID == "" || p.config.ClientSecret == "" || !validTLS(p.config.RedirectURL) {
		return p, false
	}
	switch name {
	case "google":
		p.issuer = "https://accounts.google.com"
	case "oidc":
		p.issuer = os.Getenv(prefix + "ISSUER")
		if !validTLS(p.issuer) {
			return p, false
		}
	case "facebook":
		p.issuer = "https://graph.facebook.com"
		p.config.Endpoint = oauth2.Endpoint{AuthURL: "https://www.facebook.com/v26.0/dialog/oauth", TokenURL: p.issuer + "/v26.0/oauth/access_token", AuthStyle: oauth2.AuthStyleInParams}
		p.profile = p.issuer + "/v26.0/me"
		p.config.Scopes = []string{"public_profile"}
	case "x":
		p.issuer = "https://api.x.com"
		p.config.Endpoint = oauth2.Endpoint{AuthURL: "https://x.com/i/oauth2/authorize", TokenURL: p.issuer + "/2/oauth2/token", AuthStyle: oauth2.AuthStyleInHeader}
		p.profile = p.issuer + "/2/users/me"
		p.config.Scopes = []string{"users.read", "tweet.read"}
	default:
		return p, false
	}
	if p.profile == "" {
		p.config.Scopes = []string{oidc.ScopeOpenID}
	}
	return p, true
}
func providers(project string) map[string]any {
	enabled := []string{}
	for _, name := range []string{"google", "facebook", "x", "oidc"} {
		if _, ok := settings(project, name); ok {
			enabled = append(enabled, name)
		}
	}
	_, phone := smsConfig(project)
	_, passkeys := passkeyConfig(project)
	return map[string]any{"instructions": "instructions?method={email|oauth|phone|passkeys}", "phone": phone, "passkeys": passkeys, "email_delivery": mailMode(project), "oauth": enabled, "start": "oauth_start", "exchange": "oauth_finish", "email": []string{"register", "login", "magic", "recover", "verify", "me", "logout"}}
}
func (p provider) realm() string {
	sum := sha256.Sum256([]byte(strings.Join([]string{p.name, p.issuer, p.config.ClientID}, "\x00")))
	return hex.EncodeToString(sum[:])
}
func (p *provider) discover(ctx context.Context) error {
	if p.profile != "" {
		return nil
	}
	metadata, e := oidc.NewProvider(ctx, p.issuer)
	if e != nil {
		return unavailable
	}
	var claims struct {
		JWKS             string   `json:"jwks_uri"`
		TokenAuthMethods []string `json:"token_endpoint_auth_methods_supported"`
	}
	p.config.Endpoint = metadata.Endpoint()
	if e = metadata.Claims(&claims); e != nil || !validTLS(claims.JWKS) || !validTLS(p.config.Endpoint.AuthURL) || !validTLS(p.config.Endpoint.TokenURL) {
		return unavailable
	}
	// Discovery defaults to client_secret_basic when the metadata member is omitted.
	// Pinning the method also prevents retrying a one-use grant using another client authentication method.
	switch {
	case claims.TokenAuthMethods == nil || slices.Contains(claims.TokenAuthMethods, "client_secret_basic"):
		p.config.Endpoint.AuthStyle = oauth2.AuthStyleInHeader
	case slices.Contains(claims.TokenAuthMethods, "client_secret_post"):
		p.config.Endpoint.AuthStyle = oauth2.AuthStyleInParams
	default:
		return unavailable
	}
	p.oidc = metadata
	return nil
}

func exchangeFailure(err error) error {
	var response *oauth2.RetrieveError
	if !errors.As(err, &response) || response.Response == nil {
		return unavailable
	}
	status := response.Response.StatusCode
	if status < 400 || status >= 500 || status == http.StatusRequestTimeout || status == http.StatusTooManyRequests {
		return unavailable
	}
	switch response.ErrorCode {
	case "server_error", "temporarily_unavailable", "invalid_client", "unauthorized_client":
		return unavailable
	}
	return denied
}

type oauthInput struct {
	Provider string `json:"provider"`
	State    string `json:"state"`
	Binding  string `json:"binding"`
	Code     string `json:"code"`
}

func (s *Service) oauth(r *http.Request, project, action string) (any, error) {
	var in oauthInput
	d := json.NewDecoder(r.Body)
	d.DisallowUnknownFields()
	if d.Decode(&in) != nil || d.Decode(new(any)) != io.EOF {
		return nil, bad
	}
	p, ok := settings(project, in.Provider)
	if !ok {
		return nil, fault(400, "provider_unavailable", "This sign-in provider is unavailable for the project.")
	}
	ctx := oidc.ClientContext(r.Context(), s.client)
	if action == "oauth_start" {
		if e := p.discover(ctx); e != nil {
			return nil, e
		}
		state, e := token("ns_")
		if e != nil {
			return nil, unavailable
		}
		// The binding stays with the initiating client. Only its digest is persisted.
		binding, e := token("nb_")
		if e != nil {
			return nil, unavailable
		}
		nonce, e := token("nn_")
		if e != nil {
			return nil, unavailable
		}
		opts := []oauth2.AuthCodeOption{oauth2.S256ChallengeOption(binding)}
		if p.oidc != nil {
			opts = append(opts, oidc.Nonce(nonce))
		}
		tx, e := s.begin(ctx, project)
		if e != nil {
			return nil, e
		}
		defer tx.Rollback()
		if _, e = tx.ExecContext(ctx, "DELETE FROM nexus.auth_oauth_state WHERE expires_at<now()"); e != nil {
			return nil, unavailable
		}
		if _, e = tx.ExecContext(ctx, `INSERT INTO nexus.auth_oauth_state(digest,binding_digest,provider,realm,nonce,expires_at) VALUES($1,$2,$3,$4,$5,now()+interval '10 minutes')`, hashToken(state), hashToken(binding), p.name, p.realm(), nonce); e != nil {
			return nil, unavailable
		}
		return map[string]string{"authorization_url": p.config.AuthCodeURL(state, opts...), "binding": binding, "state": state}, tx.Commit()
	}
	if !isToken(in.State, "ns_") || !isToken(in.Binding, "nb_") || in.Code == "" || len(in.Code) > 4096 {
		return nil, denied
	}
	nonce, e := s.consumeOAuth(ctx, project, in, p.realm())
	if e != nil {
		return nil, e
	}
	if e = p.discover(ctx); e != nil {
		return nil, e
	}
	t, e := p.config.Exchange(ctx, in.Code, oauth2.VerifierOption(in.Binding))
	if e != nil {
		return nil, exchangeFailure(e)
	}
	sub, e := p.subject(ctx, s.client, t, nonce)
	if e != nil {
		return nil, e
	}
	return s.federatedSession(ctx, project, p.realm(), sub)
}
func (s *Service) consumeOAuth(ctx context.Context, project string, in oauthInput, realm string) (string, error) {
	tx, e := s.begin(ctx, project)
	if e != nil {
		return "", e
	}
	defer tx.Rollback()
	var nonce string
	e = tx.QueryRowContext(ctx, `DELETE FROM nexus.auth_oauth_state WHERE digest=$1 AND binding_digest=$2 AND provider=$3 AND realm=$4 AND expires_at>now() RETURNING nonce`, hashToken(in.State), hashToken(in.Binding), in.Provider, realm).Scan(&nonce)
	if errors.Is(e, sql.ErrNoRows) {
		return "", denied
	}
	if e != nil {
		return "", unavailable
	}
	return nonce, tx.Commit()
}
func (p provider) subject(ctx context.Context, client *http.Client, t *oauth2.Token, nonce string) (string, error) {
	var sub string
	if p.oidc != nil {
		raw, ok := t.Extra("id_token").(string)
		if !ok {
			return "", denied
		}
		token, e := p.oidc.Verifier(&oidc.Config{ClientID: p.config.ClientID}).Verify(ctx, raw)
		if e != nil || subtle.ConstantTimeCompare([]byte(token.Nonce), []byte(nonce)) != 1 {
			return "", denied
		}
		var claims struct {
			Azp string `json:"azp"`
		}
		if token.Claims(&claims) != nil || (claims.Azp != "" && claims.Azp != p.config.ClientID) || (len(token.Audience) > 1 && claims.Azp != p.config.ClientID) {
			return "", denied
		}
		sub = token.Subject
	} else {
		endpoint := p.profile
		if p.name == "facebook" {
			h := hmac.New(sha256.New, []byte(p.config.ClientSecret))
			h.Write([]byte(t.AccessToken))
			endpoint += "?fields=id&appsecret_proof=" + hex.EncodeToString(h.Sum(nil))
		}
		req, e := http.NewRequestWithContext(ctx, "GET", endpoint, nil)
		if e != nil {
			return "", unavailable
		}
		req.Header.Set("Authorization", "Bearer "+t.AccessToken)
		resp, e := client.Do(req)
		if e != nil {
			return "", unavailable
		}
		defer resp.Body.Close()
		if resp.StatusCode != 200 {
			return "", denied
		}
		var u struct {
			ID   string `json:"id"`
			Data struct {
				ID string `json:"id"`
			} `json:"data"`
		}
		if json.NewDecoder(io.LimitReader(resp.Body, 1<<16)).Decode(&u) != nil {
			return "", denied
		}
		sub = u.ID
		if p.name == "x" {
			sub = u.Data.ID
		}
	}
	if sub == "" || len(sub) > 255 || strings.ContainsRune(sub, 0) {
		return "", denied
	}
	return sub, nil
}
func (s *Service) federatedSession(ctx context.Context, project, realm, sub string) (Session, error) {
	tx, e := s.begin(ctx, project)
	if e != nil {
		return Session{}, e
	}
	defer tx.Rollback()
	var u User
	if _, e = tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock(hashtextextended($1, 58))", realm+"/"+sub); e != nil {
		return Session{}, unavailable
	}
	e = tx.QueryRowContext(ctx, "SELECT user_id::text FROM nexus.auth_federated WHERE realm=$1 AND subject=$2", realm, sub).Scan(&u.ID)
	if errors.Is(e, sql.ErrNoRows) {
		if e = tx.QueryRowContext(ctx, "INSERT INTO nexus.auth_users DEFAULT VALUES RETURNING id::text").Scan(&u.ID); e != nil {
			return Session{}, unavailable
		}
		if _, e = tx.ExecContext(ctx, "INSERT INTO nexus.auth_federated(realm,subject,user_id) VALUES($1,$2,$3)", realm, sub, u.ID); e != nil {
			return Session{}, unavailable
		}
	} else if e != nil {
		return Session{}, unavailable
	}
	result, e := issue(ctx, tx, u)
	if e != nil {
		return Session{}, e
	}
	return result, tx.Commit()
}
