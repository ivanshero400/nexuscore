package identity

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"testing"
	"time"
)

func seedEmailReview(t *testing.T, db *sql.DB, address string) string {
	t.Helper()
	var user string
	err := db.QueryRow(`WITH owner AS (INSERT INTO nexus.auth_users DEFAULT VALUES RETURNING id)
        INSERT INTO nexus.auth_email_reviews(user_id,email) SELECT id,$1 FROM owner RETURNING user_id::text`, address).Scan(&user)
	if err != nil {
		t.Fatal(err)
	}
	return user
}

func seedEmailChallenge(t *testing.T, db *sql.DB, address, purpose string) string {
	t.Helper()
	link, err := token("nc_")
	if err != nil {
		t.Fatal(err)
	}
	_, err = db.Exec(`INSERT INTO nexus.auth_challenges(digest,email,purpose,expires_at)
        VALUES ($1,$2,$3,now()+interval '10 minutes')`, hashToken(link), address, purpose)
	if err != nil {
		t.Fatal(err)
	}
	return link
}

func TestHeldEmailAdmissions(t *testing.T) {
	db, begin := identityDB(t)
	s := New(begin)
	const address = "shopper@example.test"
	const password = "verified-before-restore"
	seedEmailReview(t, db, address)

	// Even a valid token from an older sender must be consumed without a grant.
	for _, purpose := range []string{"register", "magic", "recover"} {
		link := seedEmailChallenge(t, db, address, purpose)
		if _, err := request(t, s, "verify", fmt.Sprintf(`{"token":%q,"password":%q}`, link, password), ""); !errors.Is(err, denied) {
			t.Fatalf("held %s verification: expected denied, got %v", purpose, err)
		}
	}

	delivered := 0
	s.deliver = func(context.Context, string, string, string, string) error {
		delivered++
		return nil
	}
	for _, purpose := range []string{"register", "magic", "recover", "magic"} {
		body := `{"email":"SHOPPER@example.test"}`
		if purpose == "register" {
			body = fmt.Sprintf(`{"email":%q,"password":%q}`, address, password)
		}
		value, err := request(t, s, purpose, body, "")
		result, ok := value.(map[string]bool)
		if err != nil || !ok || len(result) != 1 || !result["accepted"] {
			t.Fatalf("held %s did not return the ordinary accepted response", purpose)
		}
	}
	if _, err := request(t, s, "recover", `{"email":"shopper@example.test"}`, ""); !errors.Is(err, congested) {
		t.Fatalf("held address did not reach the regular quota: %v", err)
	}
	if delivered != 0 {
		t.Fatalf("held address received %d messages", delivered)
	}
	var markers, challenges, users, sessions int
	err := db.QueryRow(`SELECT count(*) FILTER (WHERE octet_length(digest)=33 AND
            pending_hash IS NULL AND pending_salt IS NULL), count(*),
        (SELECT count(*) FROM nexus.auth_users), (SELECT count(*) FROM nexus.auth_sessions)
        FROM nexus.auth_challenges`).Scan(&markers, &challenges, &users, &sessions)
	if err != nil || markers != 4 || challenges != markers || users != 1 || sessions != 0 {
		t.Fatalf("unexpected held state: %d markers, %d challenges, %d users, %d sessions, %v", markers, challenges, users, sessions, err)
	}
	if _, err := request(t, s, "magic", `{"email":"other@example.test"}`, ""); err != nil || delivered != 1 {
		t.Fatalf("holding one address affected an unrelated address: %v", err)
	}

	// A prior binary could have registered another UUID at this address. Keep
	// its password inactive while the operator resolves the conflicting records.
	salt := []byte("example-salt-held")
	hash, err := s.derive(password, salt)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.Exec("INSERT INTO nexus.auth_users(email,password_hash,password_salt) VALUES ($1,$2,$3)", address, hash, salt); err != nil {
		t.Fatal(err)
	}
	if _, err := s.login(context.Background(), "test", input{Email: address, Password: password}); !errors.Is(err, denied) {
		t.Fatalf("a competing registration was allowed to log in while the email was held: %v", err)
	}
}

func TestVerifyWaitsForRestoredEmailDecision(t *testing.T) {
	db, begin := identityDB(t)
	s := New(begin)
	const address = "reader@example.test"
	user := seedEmailReview(t, db, address)
	old := seedEmailChallenge(t, db, address, "magic")

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	decision, err := begin(ctx, "test")
	if err != nil {
		t.Fatal(err)
	}
	defer decision.Rollback()
	if err := lockEmail(ctx, decision, address); err != nil {
		t.Fatal(err)
	}
	var holder int
	if err := decision.QueryRowContext(ctx, "SELECT pg_backend_pid()").Scan(&holder); err != nil {
		t.Fatal(err)
	}

	done := make(chan error, 1)
	go func() {
		_, err := s.verify(ctx, "test", input{Token: old})
		done <- err
	}()
	// Wait for the actual address-lock conflict before committing the operator's decision.
	for {
		var waiting bool
		err := db.QueryRowContext(ctx, `SELECT EXISTS (SELECT FROM pg_stat_activity
		    WHERE datname=current_database() AND $1=ANY(pg_blocking_pids(pid)))`, holder).Scan(&waiting)
		if err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		select {
		case err := <-done:
			t.Fatalf("verification completed before the decision: %v", err)
		case <-time.After(10 * time.Millisecond):
		}
	}
	if _, err := decision.ExecContext(ctx, "DELETE FROM nexus.auth_challenges WHERE email=$1", address); err != nil {
		t.Fatal(err)
	}
	if _, err := decision.ExecContext(ctx, "UPDATE nexus.auth_users SET email=$2 WHERE id=$1", user, address); err != nil {
		t.Fatal(err)
	}
	if _, err := decision.ExecContext(ctx, "DELETE FROM nexus.auth_email_reviews WHERE user_id=$1", user); err != nil {
		t.Fatal(err)
	}
	if err := decision.Commit(); err != nil {
		t.Fatal(err)
	}
	if err := <-done; !errors.Is(err, denied) {
		t.Fatalf("the old link changed the confirmed account: %v", err)
	}

	var fresh string
	s.deliver = func(_ context.Context, _, _, _, link string) error { fresh = link; return nil }
	if _, err := s.request(ctx, "test", "magic", input{Email: address}); err != nil {
		t.Fatal(err)
	}
	next, err := s.verify(ctx, "test", input{Token: fresh})
	if err != nil || next.(Session).User.ID != user {
		t.Fatalf("fresh proof did not sign in to the original UUID: %v", err)
	}
}
