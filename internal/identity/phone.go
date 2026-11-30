package identity

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var validPhone = regexp.MustCompile(`^\+[1-9][0-9]{6,14}$`)
var validOTP = regexp.MustCompile(`^[0-9]{4,10}$`)
var twilioID = regexp.MustCompile(`^[0-9a-fA-F]{32}$`)

type smsSettings struct{ sid, secret, service string }

func smsConfig(project string) (smsSettings, bool) {
	pre := "NEXUS_AUTH_" + strings.ToUpper(project) + "_TWILIO_"
	cfg := smsSettings{os.Getenv(pre + "ACCOUNT_SID"), os.Getenv(pre + "AUTH_TOKEN"), os.Getenv(pre + "VERIFY_SERVICE")}
	return cfg, cfg.secret != "" && strings.HasPrefix(cfg.sid, "AC") && twilioID.MatchString(strings.TrimPrefix(cfg.sid, "AC")) && strings.HasPrefix(cfg.service, "VA") && twilioID.MatchString(strings.TrimPrefix(cfg.service, "VA"))
}

type smsResult struct {
	To      string `json:"to"`
	Service string `json:"service_sid"`
	Status  string `json:"status"`
	Valid   bool   `json:"valid"`
}

func (c smsSettings) call(ctx context.Context, client *http.Client, path string, form url.Values) (smsResult, error) {
	var out smsResult
	endpoint := "https://verify.twilio.com/v2/Services/" + c.service + "/" + path
	req, err := http.NewRequestWithContext(ctx, "POST", endpoint, strings.NewReader(form.Encode()))
	if err != nil {
		return out, unavailable
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.SetBasicAuth(c.sid, c.secret)
	res, err := client.Do(req)
	if err != nil {
		return out, unavailable
	}
	defer res.Body.Close()
	if res.StatusCode == http.StatusTooManyRequests {
		return out, congested
	}
	if res.StatusCode >= 500 || res.StatusCode == http.StatusUnauthorized || res.StatusCode == http.StatusRequestTimeout {
		return out, unavailable
	}
	if res.StatusCode < 200 || res.StatusCode >= 300 {
		return out, denied
	}
	const maxReceipt = 1 << 16
	body, err := io.ReadAll(io.LimitReader(res.Body, maxReceipt+1))
	if err != nil || len(body) > maxReceipt || json.Unmarshal(body, &out) != nil {
		return out, unavailable
	}
	if out.Service != c.service || out.To != form.Get("To") {
		return out, denied
	}
	return out, nil
}

func (s *Service) phone(r *http.Request, project, action string) (any, error) {
	c, ok := smsConfig(project)
	if !ok {
		return nil, fault(400, "provider_unavailable", "Phone sign-in is unavailable for this project.")
	}
	var in struct {
		Phone     string `json:"phone"`
		Challenge string `json:"challenge"`
		Code      string `json:"code"`
	}
	d := json.NewDecoder(r.Body)
	d.DisallowUnknownFields()
	if d.Decode(&in) != nil || d.Decode(new(any)) != io.EOF {
		return nil, bad
	}
	ctx := r.Context()
	realm := "phone:" + c.sid + ":" + c.service
	tx, err := s.begin(ctx, project)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	if action == "phone_start" {
		if !validPhone.MatchString(in.Phone) {
			return nil, bad
		}
		if _, err = tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock(hashtextextended($1, 72))", in.Phone); err != nil {
			return nil, unavailable
		}
		if _, err = tx.ExecContext(ctx, "DELETE FROM nexus.auth_phone WHERE expires_at<now()"); err != nil {
			return nil, unavailable
		}
		var count int
		if err = tx.QueryRowContext(ctx, "SELECT count(*) FROM nexus.auth_phone WHERE phone=$1 AND expires_at>now()", in.Phone).Scan(&count); err != nil {
			return nil, unavailable
		}
		if count >= 3 {
			return nil, congested
		}
		limit := 30
		if raw := os.Getenv("NEXUS_AUTH_" + strings.ToUpper(project) + "_TWILIO_MAX_PER_HOUR"); raw != "" {
			n, e := strconv.Atoi(raw)
			if e != nil || n < 1 || n > 10000 {
				return nil, unavailable
			}
			limit = n
		}
		if _, err = tx.ExecContext(ctx, "DELETE FROM nexus.auth_phone_usage WHERE hour<date_trunc('hour', statement_timestamp(), 'UTC')"); err != nil {
			return nil, unavailable
		}
		var used int
		err = tx.QueryRowContext(ctx, `INSERT INTO nexus.auth_phone_usage(hour,messages)
			VALUES(date_trunc('hour',statement_timestamp(),'UTC'),1)
			ON CONFLICT(hour) DO UPDATE SET messages=nexus.auth_phone_usage.messages+1
			WHERE nexus.auth_phone_usage.messages<$1 RETURNING messages`, limit).Scan(&used)
		if errors.Is(err, sql.ErrNoRows) {
			return nil, congested
		}
		if err != nil {
			return nil, unavailable
		}
		challenge, err := token("np_")
		if err != nil {
			return nil, unavailable
		}
		if _, err = tx.ExecContext(ctx, "INSERT INTO nexus.auth_phone(digest,phone,realm,expires_at) VALUES($1,$2,$3,now()+interval '10 minutes')", hashToken(challenge), in.Phone, realm); err != nil {
			return nil, unavailable
		}
		if err = tx.Commit(); err != nil {
			return nil, unavailable
		}
		resp, err := c.call(ctx, s.client, "Verifications", url.Values{"To": {in.Phone}, "Channel": {"sms"}})
		if err == nil && resp.Status == "pending" {
			return map[string]string{"challenge": challenge}, nil
		}
		// The caller never received this handle. Free its pending slot, while
		// keeping the hourly charge because the provider may already have sent an SMS.
		cleanupCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		defer cancel()
		cleanup, cleanupErr := s.begin(cleanupCtx, project)
		if cleanupErr != nil {
			return nil, unavailable
		}
		defer cleanup.Rollback()
		if _, cleanupErr = cleanup.ExecContext(cleanupCtx, "DELETE FROM nexus.auth_phone WHERE digest=$1", hashToken(challenge)); cleanupErr != nil {
			return nil, unavailable
		}
		if cleanup.Commit() != nil {
			return nil, unavailable
		}
		if err != nil {
			return nil, err
		}
		return nil, denied
	}
	if !isToken(in.Challenge, "np_") || !validOTP.MatchString(in.Code) {
		return nil, denied
	}
	var phone string
	err = tx.QueryRowContext(ctx, `UPDATE nexus.auth_phone SET attempts=attempts+1 WHERE digest=$1 AND realm=$2 AND expires_at>now() AND attempts<5 RETURNING phone`, hashToken(in.Challenge), realm).Scan(&phone)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, denied
	}
	if err != nil {
		return nil, unavailable
	}
	if err = tx.Commit(); err != nil {
		return nil, unavailable
	}
	resp, err := c.call(ctx, s.client, "VerificationCheck", url.Values{"To": {phone}, "Code": {in.Code}})
	if err != nil {
		return nil, err
	}
	if resp.Status != "approved" || !resp.Valid {
		return nil, denied
	}
	consume, err := s.begin(ctx, project)
	if err != nil {
		return nil, err
	}
	defer consume.Rollback()
	// Invalidate all pending challenges for this number after first success.
	if _, err = consume.ExecContext(ctx, "SELECT pg_advisory_xact_lock(hashtextextended($1, 72))", phone); err != nil {
		return nil, unavailable
	}
	var one int
	err = consume.QueryRowContext(ctx, "DELETE FROM nexus.auth_phone WHERE digest=$1 AND expires_at>now() RETURNING 1", hashToken(in.Challenge)).Scan(&one)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, denied
	}
	if err != nil {
		return nil, unavailable
	}
	if _, err = consume.ExecContext(ctx, "DELETE FROM nexus.auth_phone WHERE phone=$1", phone); err != nil {
		return nil, unavailable
	}
	if err = consume.Commit(); err != nil {
		return nil, unavailable
	}
	return s.federatedSession(ctx, project, realm, phone)
}
