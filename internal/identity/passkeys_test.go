package identity

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/fxamacker/cbor/v2"
	"io"
	"net/http"
	"strings"
	"testing"
)

func TestPostgresPhoneVerification(t *testing.T) {
	_, begin := identityDB(t)
	s := New(begin)
	sid := "AC" + strings.Repeat("0", 32)
	svc := "VA" + strings.Repeat("1", 32)
	t.Setenv("NEXUS_AUTH_TEST_TWILIO_ACCOUNT_SID", sid)
	t.Setenv("NEXUS_AUTH_TEST_TWILIO_AUTH_TOKEN", "configured")
	t.Setenv("NEXUS_AUTH_TEST_TWILIO_VERIFY_SERVICE", svc)
	s.client = &http.Client{Transport: socialRoundTrip(func(r *http.Request) (*http.Response, error) {
		name, secret, ok := r.BasicAuth()
		if !ok || name != sid || secret != "configured" || r.FormValue("To") != "+12025550101" {
			return nil, fmt.Errorf("bad request")
		}
		reply := smsResult{Service: svc, To: r.FormValue("To"), Status: "pending"}
		if strings.HasSuffix(r.URL.Path, "VerificationCheck") && r.FormValue("Code") == "654321" {
			reply.Status = "approved"
			reply.Valid = true
		}
		raw, _ := json.Marshal(reply)
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(string(raw)))}, nil
	})}
	start, err := request(t, s, "phone_start", `{"phone":"+12025550101"}`, "")
	if err != nil {
		t.Fatal(err)
	}
	challenge := start.(map[string]string)["challenge"]
	finish := func(code string) (any, error) {
		return request(t, s, "phone_finish", fmt.Sprintf(`{"challenge":%q,"code":%q}`, challenge, code), "")
	}
	if _, err = finish("000000"); !errors.Is(err, denied) {
		t.Fatal("invalid phone OTP accepted")
	}
	session, err := finish("654321")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = s.Authenticate(context.Background(), "test", session.(Session).Token); err != nil {
		t.Fatal(err)
	}
	if _, err = finish("654321"); !errors.Is(err, denied) {
		t.Fatal("phone OTP replay accepted")
	}
}

func TestPostgresPasskeyRegistrationAndAssertion(t *testing.T) {
	db, begin := identityDB(t)
	s := New(begin)
	const origin = "https://app.example.test"
	const domain = "app.example.test"
	t.Setenv("NEXUS_AUTH_TEST_PASSKEY_ORIGIN", origin)
	var user User
	if e := db.QueryRow("INSERT INTO nexus.auth_users(email) VALUES('tester@example.test') RETURNING id::text,email").Scan(&user.ID, &user.Email); e != nil {
		t.Fatal(e)
	}
	tx, e := db.Begin()
	if e != nil {
		t.Fatal(e)
	}
	session, e := issue(context.Background(), tx, user)
	if e != nil {
		t.Fatal(e)
	}
	if e = tx.Commit(); e != nil {
		t.Fatal(e)
	}
	start := func(action, token string) (string, string) {
		raw, err := request(t, s, action, "{}", token)
		if err != nil {
			t.Fatal(err)
		}
		envelope := raw.(map[string]any)
		b, _ := json.Marshal(envelope["options"])
		var options struct {
			PublicKey struct {
				Challenge string `json:"challenge"`
			} `json:"publicKey"`
		}
		if e = json.Unmarshal(b, &options); e != nil || options.PublicKey.Challenge == "" {
			t.Fatal("challenge missing", e)
		}
		return envelope["challenge"].(string), options.PublicKey.Challenge
	}
	finish := func(action, challenge, token string, credential map[string]any) (any, error) {
		raw, _ := json.Marshal(map[string]any{"challenge": challenge, "credential": credential})
		return request(t, s, action, string(raw), token)
	}
	key, e := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if e != nil {
		t.Fatal(e)
	}
	enc := base64.RawURLEncoding.EncodeToString
	credID := make([]byte, 32)
	if _, e = rand.Read(credID); e != nil {
		t.Fatal(e)
	}
	wrap := func(resp map[string]any) map[string]any {
		return map[string]any{"id": enc(credID), "rawId": enc(credID), "type": "public-key", "clientExtensionResults": map[string]any{}, "response": resp}
	}
	clientData := func(op, challenge, origin string) []byte {
		raw, _ := json.Marshal(map[string]any{"type": op, "challenge": challenge, "origin": origin, "crossOrigin": false})
		return raw
	}
	authData := func(flags byte, count uint32) []byte {
		rp := sha256.Sum256([]byte(domain))
		out := append([]byte{}, rp[:]...)
		out = append(out, flags)
		return binary.BigEndian.AppendUint32(out, count)
	}
	enroll, challenge := start("passkey_register_start", session.Token)
	cd := clientData("webauthn.create", challenge, origin)
	ad := authData(0x45, 0)
	ad = append(ad, make([]byte, 16)...)
	ad = binary.BigEndian.AppendUint16(ad, uint16(len(credID)))
	ad = append(ad, credID...)
	pub, e := cbor.Marshal(map[int]any{1: 2, 3: -7, -1: 1, -2: key.X.FillBytes(make([]byte, 32)), -3: key.Y.FillBytes(make([]byte, 32))})
	if e != nil {
		t.Fatal(e)
	}
	ad = append(ad, pub...)
	obj, e := cbor.Marshal(map[string]any{"fmt": "none", "authData": ad, "attStmt": map[string]any{}})
	if e != nil {
		t.Fatal(e)
	}
	creation := wrap(map[string]any{"clientDataJSON": enc(cd), "attestationObject": enc(obj)})
	if _, e = finish("passkey_register_finish", enroll, session.Token, creation); e != nil {
		t.Fatal("credential registration", e)
	}
	login, challenge := start("passkey_login_start", "")
	assert := func(origin, challenge string, count uint32) map[string]any {
		cd := clientData("webauthn.get", challenge, origin)
		ad := authData(0x05, count)
		cdh := sha256.Sum256(cd)
		message := sha256.Sum256(append(append([]byte{}, ad...), cdh[:]...))
		sig, e := ecdsa.SignASN1(rand.Reader, key, message[:])
		if e != nil {
			t.Fatal(e)
		}
		return wrap(map[string]any{"authenticatorData": enc(ad), "clientDataJSON": enc(cd), "signature": enc(sig), "userHandle": enc([]byte(user.ID))})
	}
	res, e := finish("passkey_login_finish", login, "", assert(origin, challenge, 1))
	if e != nil {
		t.Fatal("signed assertion", e)
	}
	if res.(Session).User.ID != user.ID {
		t.Fatal("passkey did not resolve expected user")
	}
	if _, e = finish("passkey_login_finish", login, "", assert(origin, challenge, 2)); !errors.Is(e, denied) {
		t.Fatal("assertion replay accepted")
	}
	wrong, challenge := start("passkey_login_start", "")
	if _, e = finish("passkey_login_finish", wrong, "", assert("https://wrong.example.test", challenge, 3)); !errors.Is(e, denied) {
		t.Fatal("wrong origin accepted")
	}
}
