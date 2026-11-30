package server

import (
	"context"
	"database/sql"
	"errors"
	"io"
	"net/http"
	"time"

	"nexuscore/internal/integrations"
	"nexuscore/internal/jobs"
)

func checkReceipt(ctx context.Context, t *sql.Tx, event integrations.Event) (bool, error) {
	var kind, object string
	err := t.QueryRowContext(ctx, "SELECT event_type,object_id FROM nexus.payment_receipts WHERE provider=$1 AND event_id=$2", event.Provider, event.ID).Scan(&kind, &object)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	if kind != event.Type || object != event.Object {
		return false, fail(409, "event_conflict", "A different provider event already uses this ID.")
	}
	return true, nil
}

func callbackErr(err error) error {
	switch {
	case errors.Is(err, integrations.ErrConfig):
		return fail(503, "provider_unconfigured", "Provider callback is unavailable.")
	case errors.Is(err, integrations.ErrInvalid), errors.Is(err, integrations.ErrSignature):
		return fail(400, "invalid_provider_event", "Unable to authenticate the event.")
	case errors.Is(err, integrations.ErrOwnership):
		return absent
	default:
		return fail(502, "provider_unavailable", "Provider verification or reconciliation is unavailable.")
	}
}

func (a *API) paymentWebhook(r *http.Request) (any, error) {
	project := r.PathValue("id")
	provider := r.PathValue("provider")
	if provider != "stripe" && provider != "paypal" {
		return nil, absent
	}
	ctx, cancel := context.WithTimeout(a.secretContext(r.Context()), 25*time.Second)
	defer cancel()
	const max = 64 << 10
	body, err := io.ReadAll(io.LimitReader(r.Body, max+1))
	if err != nil || len(body) > max {
		return nil, fail(413, "event_size", "Payment event body exceeds the allowed size.")
	}
	event, err := integrations.AuthenticateEvent(ctx, project, provider, r.Header, body)
	if err != nil {
		return nil, callbackErr(err)
	}
	if event == nil {
		return map[string]string{"status": "ignored"}, nil
	}

	// Existing receipts can acknowledge authentic redelivery without contacting the provider again.
	read, err := a.DB.BeginPayments(ctx, project)
	if err != nil {
		return nil, err
	}
	seen, err := checkReceipt(ctx, read, *event)
	read.Rollback()
	if err != nil {
		return nil, err
	}
	if seen {
		return map[string]string{"status": "duplicate"}, nil
	}
	snapshot, err := integrations.Reconcile(ctx, project, *event)
	if err != nil {
		return nil, callbackErr(err)
	}
	t, err := a.DB.BeginPayments(ctx, project)
	if err != nil {
		return nil, err
	}
	defer t.Rollback()
	status, err := recordReconciled(ctx, t, *event, snapshot)
	if err != nil {
		return nil, err
	}
	if err = t.Commit(); err != nil {
		return nil, err
	}
	return map[string]string{"status": status}, nil
}

func recordReconciled(ctx context.Context, t *sql.Tx, event integrations.Event, snapshot any) (string, error) {
	res, err := t.ExecContext(ctx, `INSERT INTO nexus.payment_receipts(provider,event_id,event_type,object_id) VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING`, event.Provider, event.ID, event.Type, event.Object)
	if err != nil {
		return "", err
	}
	n, err := res.RowsAffected()
	if err != nil {
		return "", err
	}
	if n == 0 {
		_, err = checkReceipt(ctx, t, event)
		return "duplicate", err
	}
	job := jobs.Enqueue{Channel: "payment_events", Payload: map[string]any{"provider": event.Provider, "event_id": event.ID, "event_type": event.Type, "object_id": event.Object, "provider_state": snapshot}}
	if _, err = jobs.Add(ctx, t, "provider:"+event.Provider, event.ID, job); err != nil {
		if errors.Is(err, jobs.ErrQuota) {
			return "", fail(503, "job_quota", "Queue capacity is required to reconcile this event.")
		}
		return "", err
	}
	_, err = t.ExecContext(ctx, "INSERT INTO nexus.audit(event) VALUES ('payment.reconciled')")
	return "reconciled", err
}
