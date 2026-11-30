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

	"nexuscore/ops/smsquota"
)

func TestSMSQuotaLegacyMigration(t *testing.T) {
	db, _ := identityDB(t)
	for _, scenario := range []struct {
		name     string
		seed     string
		wantHold bool
	}{
		{"fresh", "", false},
		{"expired", "-2 hours", false},
		{"previous aligned hour", "-1 hour", false},
		{"overlapping fractional hour", "-45 minutes", true},
		{"apparently aligned live hour", "0 minutes", true},
		{"later fractional hour", "15 minutes", true},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			tx, err := db.Begin()
			if err != nil {
				t.Fatal(err)
			}
			defer tx.Rollback()
			if _, err = tx.Exec("DROP TRIGGER canonical_sms_hour ON nexus.auth_phone_usage"); err != nil {
				t.Fatal(err)
			}
			if scenario.seed != "" {
				if _, err = tx.Exec(`INSERT INTO nexus.auth_phone_usage
					VALUES (date_trunc('hour',clock_timestamp(),'UTC') + $1::interval,7)`, scenario.seed); err != nil {
					t.Fatal(err)
				}
			}
			if _, err = tx.Exec(smsquota.MigrationSQL); err != nil {
				t.Fatal(err)
			}
			var hold bool
			if err = tx.QueryRow(`SELECT tgnargs=1 FROM pg_trigger WHERE
				tgrelid='nexus.auth_phone_usage'::regclass AND tgname='canonical_sms_hour'`).Scan(&hold); err != nil || hold != scenario.wantHold {
				t.Fatalf("migration hold %v, want %v, error %v", hold, scenario.wantHold, err)
			}
			if scenario.seed != "" {
				var count int
				if err = tx.QueryRow("SELECT messages FROM nexus.auth_phone_usage").Scan(&count); err != nil || count != 7 {
					t.Fatalf("migration changed the existing count: %d, error %v", count, err)
				}
			}
		})
	}
}

func TestSMSQuotaLegacyPeerCleanupAfterRestart(t *testing.T) {
	db, _ := identityDB(t)
	tx, err := db.Begin()
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	if _, err = tx.Exec("SET LOCAL TimeZone = 'Asia/Kathmandu'"); err != nil {
		t.Fatal(err)
	}
	// This is the previous executable's normal reservation using a local hour.
	const reserve = `INSERT INTO nexus.auth_phone_usage AS u VALUES(date_trunc('hour',now()),1)
		ON CONFLICT(hour) DO UPDATE SET messages=u.messages+1 WHERE u.messages<2 RETURNING messages`
	var used int
	if err = tx.QueryRow(reserve).Scan(&used); err != nil || used != 1 {
		t.Fatalf("first admission: %d, error %v", used, err)
	}
	if _, err = tx.Exec(smsquota.MigrationSQL); err != nil {
		t.Fatal(err)
	}
	// An old peer whose local window starts later would select the live UTC row
	// for deletion. Future horizons keep the check independent of the wall minute.
	deleted, err := tx.Exec("DELETE FROM nexus.auth_phone_usage WHERE hour < now() + interval '1 hour'")
	if err != nil {
		t.Fatal(err)
	}
	if n, err := deleted.RowsAffected(); err != nil || n != 0 {
		t.Fatalf("removed %d live buckets, error %v", n, err)
	}
	if err = tx.QueryRow(reserve).Scan(&used); err != nil || used != 2 {
		t.Fatalf("last admission after restart: %d, error %v", used, err)
	}
	var utc bool
	if err = tx.QueryRow("SELECT hour=date_trunc('hour',hour,'UTC') FROM nexus.auth_phone_usage").Scan(&utc); err != nil || !utc {
		t.Fatalf("expected a UTC-aligned ledger, error %v", err)
	}
}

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
