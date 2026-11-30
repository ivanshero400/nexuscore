package identity

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
)

func TestSMSIncompleteReceipt(t *testing.T) {
	cfg := smsSettings{service: "local-service"}
	for _, body := range []string{`{"status":`, strings.Repeat(" ", 1<<16) + "{}"} {
		client := &http.Client{Transport: socialRoundTrip(func(*http.Request) (*http.Response, error) {
			return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(body))}, nil
		})}
		if _, err := cfg.call(context.Background(), client, "VerificationCheck", url.Values{"To": {"+12025550101"}}); !errors.Is(err, unavailable) {
			t.Fatal("incomplete or oversized provider reply should fail without classifying the user's code")
		}
	}
}

func TestPostgresCanceledSMSStartPreservesOtherChallenge(t *testing.T) {
	db, begin := identityDB(t)
	s := New(begin)
	service := "VA" + strings.Repeat("1", 32)
	t.Setenv("NEXUS_AUTH_TEST_TWILIO_ACCOUNT_SID", "AC"+strings.Repeat("2", 32))
	t.Setenv("NEXUS_AUTH_TEST_TWILIO_AUTH_TOKEN", "local-fixture")
	t.Setenv("NEXUS_AUTH_TEST_TWILIO_VERIFY_SERVICE", service)
	const phone = "+12025550101"
	payload := `{"phone":"` + phone + `"}`
	s.client = &http.Client{Transport: socialRoundTrip(func(*http.Request) (*http.Response, error) {
		body := `{"to":"` + phone + `","service_sid":"` + service + `","status":"pending"}`
		return &http.Response{StatusCode: 201, Body: io.NopCloser(strings.NewReader(body))}, nil
	})}
	active, err := request(t, s, "phone_start", payload, "")
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	s.client = &http.Client{Transport: socialRoundTrip(func(*http.Request) (*http.Response, error) {
		cancel()
		return nil, context.Canceled
	})}
	r := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/projects/test/auth/phone_start", strings.NewReader(payload))
	r.SetPathValue("id", "test")
	r.SetPathValue("action", "phone_start")
	if _, err = s.Handle(httptest.NewRecorder(), r); !errors.Is(err, unavailable) {
		t.Fatalf("unexpected interrupted send result: %v", err)
	}
	var total, original int
	err = db.QueryRow(`SELECT count(*), count(*) FILTER (WHERE digest=$1) FROM nexus.auth_phone WHERE phone=$2`, hashToken(active.(map[string]string)["challenge"]), phone).Scan(&total, &original)
	if err != nil || total != 1 || original != 1 {
		t.Fatalf("expected the original challenge only. Rows %d, matching %d, error %v", total, original, err)
	}
}
