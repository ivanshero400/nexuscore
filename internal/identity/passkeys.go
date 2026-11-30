package identity

import (
	"context"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"

	"github.com/go-webauthn/webauthn/protocol"
	"github.com/go-webauthn/webauthn/webauthn"
)

const maxPasskeys = 16

var passkeyLimit = fault(409, "passkey_limit", "Remove a passkey before registering another.")

type passkeyUser struct {
	User
	credentials []webauthn.Credential
}

func (u passkeyUser) WebAuthnID() []byte { return []byte(u.ID) }
func (u passkeyUser) WebAuthnName() string {
	if u.Email != "" {
		return u.Email
	}
	return u.ID
}
func (u passkeyUser) WebAuthnDisplayName() string                { return u.WebAuthnName() }
func (u passkeyUser) WebAuthnCredentials() []webauthn.Credential { return u.credentials }

func passkeyConfig(project string) (*webauthn.WebAuthn, bool) {
	origin := os.Getenv("NEXUS_AUTH_" + strings.ToUpper(project) + "_PASSKEY_ORIGIN")
	if !validTLS(origin) {
		return nil, false
	}
	u, _ := url.Parse(origin)
	if u.Path != "" || u.RawQuery != "" {
		return nil, false
	}
	w, e := webauthn.New(&webauthn.Config{RPID: u.Hostname(), RPDisplayName: "NexusCore project", RPOrigins: []string{origin}, AuthenticatorSelection: protocol.AuthenticatorSelection{UserVerification: protocol.VerificationRequired, ResidentKey: protocol.ResidentKeyRequirementRequired}})
	return w, e == nil
}

type passkeyInput struct {
	Challenge  string          `json:"challenge"`
	Credential json.RawMessage `json:"credential"`
	ID         string          `json:"id"`
}

func recentUser(ctx context.Context, tx *sql.Tx, bearer string) (passkeyUser, error) {
	var user passkeyUser
	if !IsSessionToken(bearer) {
		return user, denied
	}
	// Sessions last eight hours. Enrollment and removal require fresh sign-in.
	e := tx.QueryRowContext(ctx, `SELECT u.id::text,COALESCE(u.email,'') FROM nexus.auth_users u JOIN nexus.auth_sessions s ON s.user_id=u.id WHERE s.digest=$1 AND s.expires_at>now()+interval '7 hours 55 minutes' FOR UPDATE OF u`, hashToken(bearer)).Scan(&user.ID, &user.Email)
	if errors.Is(e, sql.ErrNoRows) {
		return user, fault(401, "recent_login_required", "Sign in again before managing passkeys.")
	}
	if e != nil {
		return user, unavailable
	}
	rows, e := tx.QueryContext(ctx, "SELECT credential FROM nexus.auth_passkeys WHERE user_id=$1", user.ID)
	if e != nil {
		return user, unavailable
	}
	defer rows.Close()
	for rows.Next() {
		var raw []byte
		var c webauthn.Credential
		if rows.Scan(&raw) != nil || json.Unmarshal(raw, &c) != nil {
			return user, unavailable
		}
		user.credentials = append(user.credentials, c)
	}
	return user, rows.Err()
}

func (s *Service) passkey(r *http.Request, project, action string) (any, error) {
	w, ok := passkeyConfig(project)
	if !ok {
		return nil, fault(400, "provider_unavailable", "Passkeys are unavailable for this project.")
	}
	if (action == "passkeys" && r.Method != "GET") || (action != "passkeys" && r.Method != "POST") {
		return nil, bad
	}
	var in passkeyInput
	if strings.HasSuffix(action, "finish") || action == "passkey_remove" {
		d := json.NewDecoder(r.Body)
		d.DisallowUnknownFields()
		if d.Decode(&in) != nil || d.Decode(new(any)) != io.EOF {
			return nil, bad
		}
	}
	ctx := r.Context()
	tx, e := s.begin(ctx, project)
	if e != nil {
		return nil, e
	}
	defer tx.Rollback()
	var user passkeyUser
	bearer := ""
	if action != "passkey_login_start" && action != "passkey_login_finish" {
		bearer = getBearer(r)
		user, e = recentUser(ctx, tx, bearer)
		if e != nil {
			return nil, e
		}
	}
	switch action {
	case "passkeys":
		ids := make([]string, 0, len(user.credentials))
		for _, c := range user.credentials {
			ids = append(ids, base64.RawURLEncoding.EncodeToString(c.ID))
		}
		return map[string]any{"credentials": ids}, nil
	case "passkey_remove":
		raw, e := base64.RawURLEncoding.Strict().DecodeString(in.ID)
		if e != nil || len(raw) == 0 {
			return nil, bad
		}
		res, e := tx.ExecContext(ctx, "DELETE FROM nexus.auth_passkeys WHERE id=$1 AND user_id=$2", raw, user.ID)
		if e != nil {
			return nil, unavailable
		}
		n, _ := res.RowsAffected()
		return map[string]bool{"removed": n == 1}, tx.Commit()
	case "passkey_register_start", "passkey_login_start":
		var options any
		var ceremony *webauthn.SessionData
		if action == "passkey_register_start" {
			if len(user.credentials) >= maxPasskeys {
				return nil, passkeyLimit
			}
			options, ceremony, e = w.BeginRegistration(user, webauthn.WithResidentKeyRequirement(protocol.ResidentKeyRequirementRequired), webauthn.WithExclusions(webauthn.Credentials(user.credentials).CredentialDescriptors()))
		} else {
			options, ceremony, e = w.BeginDiscoverableLogin(webauthn.WithUserVerification(protocol.VerificationRequired))
		}
		if e != nil {
			return nil, unavailable
		}
		challenge, e := token("nw_")
		if e != nil {
			return nil, unavailable
		}
		blob, e := json.Marshal(ceremony)
		if e != nil {
			return nil, unavailable
		}
		if _, e = tx.ExecContext(ctx, "DELETE FROM nexus.auth_passkey_flow WHERE expires_at<now()"); e != nil {
			return nil, unavailable
		}
		if _, e = tx.ExecContext(ctx, `INSERT INTO nexus.auth_passkey_flow(digest,kind,session_digest,ceremony,expires_at) VALUES($1,$2,$3,$4,now()+interval '5 minutes')`, hashToken(challenge), strings.TrimSuffix(action, "_start"), hashToken(bearer), blob); e != nil {
			return nil, unavailable
		}
		return map[string]any{"challenge": challenge, "options": options}, tx.Commit()
	case "passkey_register_finish", "passkey_login_finish":
		if !isToken(in.Challenge, "nw_") {
			return nil, denied
		}
		var raw []byte
		e = tx.QueryRowContext(ctx, `DELETE FROM nexus.auth_passkey_flow WHERE digest=$1 AND kind=$2 AND session_digest=$3 AND expires_at>now() RETURNING ceremony`, hashToken(in.Challenge), strings.TrimSuffix(action, "_finish"), hashToken(bearer)).Scan(&raw)
		if errors.Is(e, sql.ErrNoRows) {
			return nil, denied
		}
		if e != nil {
			return nil, unavailable
		}
		var cer webauthn.SessionData
		if json.Unmarshal(raw, &cer) != nil {
			return nil, unavailable
		}
		reject := func(reason error) (any, error) {
			if err := tx.Commit(); err != nil {
				return nil, unavailable
			}
			return nil, reason
		}
		if action == "passkey_register_finish" {
			if len(user.credentials) >= maxPasskeys {
				return reject(passkeyLimit)
			}
			parsed, e := protocol.ParseCredentialCreationResponseBytes(in.Credential)
			if e != nil {
				return reject(denied)
			}
			c, e := w.CreateCredential(user, cer, parsed)
			if e != nil {
				return reject(denied)
			}
			blob, e := json.Marshal(c)
			if e != nil {
				return nil, unavailable
			}
			res, e := tx.ExecContext(ctx, "INSERT INTO nexus.auth_passkeys(id,user_id,credential) VALUES($1,$2,$3) ON CONFLICT DO NOTHING", c.ID, user.ID, blob)
			if e != nil {
				return nil, unavailable
			}
			n, _ := res.RowsAffected()
			if n != 1 {
				return reject(denied)
			}
			return map[string]bool{"registered": true}, tx.Commit()
		}
		parsed, e := protocol.ParseCredentialRequestResponseBytes(in.Credential)
		if e != nil {
			return reject(denied)
		}
		load := func(rawID, handle []byte) (webauthn.User, error) {
			var u passkeyUser
			var blob []byte
			e := tx.QueryRowContext(ctx, `SELECT u.id::text,COALESCE(u.email,''),k.credential FROM nexus.auth_passkeys k JOIN nexus.auth_users u ON u.id=k.user_id WHERE k.id=$1 AND u.id::text=$2 FOR UPDATE OF k`, rawID, string(handle)).Scan(&u.ID, &u.Email, &blob)
			if e != nil {
				return nil, denied
			}
			var c webauthn.Credential
			if json.Unmarshal(blob, &c) != nil {
				return nil, unavailable
			}
			u.credentials = []webauthn.Credential{c}
			return u, nil
		}
		resolved, c, e := w.ValidatePasskeyLogin(load, cer, parsed)
		if e != nil || c.Authenticator.CloneWarning {
			return reject(denied)
		}
		u := resolved.(passkeyUser)
		blob, e := json.Marshal(c)
		if e != nil {
			return nil, unavailable
		}
		if _, e = tx.ExecContext(ctx, "UPDATE nexus.auth_passkeys SET credential=$1 WHERE id=$2", blob, c.ID); e != nil {
			return nil, unavailable
		}
		result, e := issue(ctx, tx, u.User)
		if e != nil {
			return nil, e
		}
		return result, tx.Commit()
	}
	return nil, bad
}
