package server

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"nexuscore/internal/store"
)

func TestBatchIdempotencyHTTP(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL in NEXUS_TEST_DSN")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("cannot open disposable database")
	}
	defer db.Close()
	project, editor, _, err := db.Create(ctx, "batch replay")
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if _, err := db.Control.ExecContext(ctx, "UPDATE nexus_control.projects SET status='archived' WHERE id=$1", project.ID); err != nil {
			t.Error("cannot archive the test project")
		}
	}()
	handler := (&API{DB: db}).Handler()
	as := func(token, method, suffix, key, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, "/v1/projects/"+project.ID+suffix, strings.NewReader(body)).WithContext(ctx)
		req.Header.Set("Authorization", "Bearer "+token)
		req.Header.Set("Content-Type", "application/json")
		if key != "" {
			req.Header.Set("Idempotency-Key", key)
		}
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, req)
		return response
	}
	call := func(method, suffix, key, body string) *httptest.ResponseRecorder {
		return as(editor, method, suffix, key, body)
	}
	expect := func(response *httptest.ResponseRecorder, status int) {
		t.Helper()
		if response.Code != status {
			t.Fatalf("got HTTP %d, want %d: %.200s", response.Code, status, response.Body.String())
		}
		if status == 409 {
			var reply struct{ Error struct{ Code string } }
			if err := json.Unmarshal(response.Body.Bytes(), &reply); err != nil || reply.Error.Code != "idempotency_conflict" {
				t.Fatalf("expected idempotency_conflict: %.200s", response.Body.String())
			}
		}
	}
	const initialSchema = `{"base_version":0,"spec":{"resources":[{"name":"notes","realtime":true,"fields":[{"name":"label","type":"text"}]}]}}`
	expect(call("POST", "/schema", "", initialSchema), 200)
	const writeA = `{"operations":[{"method":"POST","resource":"notes","body":{"label":"alpha"}}]}`
	const writeB = `{"operations":[{"method":"POST","resource":"notes","body":{"label":"beta"}}]}`
	const read = `{"operations":[{"method":"GET","resource":"notes"}]}`
	// Start equal-sized groups with different bodies against a single fresh key.
	// Either group may commit. Every client must see either its original row or a conflict.
	bodies := []string{writeA, writeB, writeA, writeB, writeA, writeB, writeA, writeB}
	responses := make([]*httptest.ResponseRecorder, len(bodies))
	start := make(chan struct{})
	var workers sync.WaitGroup
	for i, body := range bodies {
		workers.Add(1)
		go func() {
			defer workers.Done()
			<-start
			responses[i] = call("POST", "/batch", "contested", body)
		}()
	}
	close(start)
	workers.Wait()
	type row struct{ ID, Label string }
	var committed row
	var winningBody string
	for i, res := range responses {
		if res.Code == 200 {
			var result []row
			if err := json.Unmarshal(res.Body.Bytes(), &result); err != nil || len(result) != 1 || result[0].ID == "" {
				t.Fatal("invalid batch receipt")
			}
			committed, winningBody = result[0], bodies[i]
			break
		}
	}
	if winningBody == "" {
		t.Fatal("neither batch committed")
	}
	if (winningBody == writeA && committed.Label != "alpha") || (winningBody == writeB && committed.Label != "beta") {
		t.Fatal("winning receipt has another request's payload")
	}
	for i, res := range responses {
		if bodies[i] != winningBody {
			expect(res, 409)
			continue
		}
		expect(res, 200)
		var replay []row
		if err := json.Unmarshal(res.Body.Bytes(), &replay); err != nil || len(replay) != 1 || replay[0] != committed {
			t.Fatal("repeat submitted concurrently received different rows")
		}
	}
	records := call("GET", "/data/notes", "", "")
	expect(records, 200)
	var persisted []row
	if err := json.Unmarshal(records.Body.Bytes(), &persisted); err != nil || len(persisted) != 1 || persisted[0] != committed {
		t.Fatal("response disagrees with persisted rows")
	}

	// A record insertion and a batch share a credential's key namespace in either order.
	const direct = `{"label":"direct"}`
	expect(call("POST", "/data/notes", "contested", direct), 409)
	// A read-only batch can see current rows and never reserves a mutation key.
	list := func(key string, size int) {
		t.Helper()
		res := call("POST", "/batch", key, read)
		expect(res, 200)
		var lists [][]row
		if err := json.Unmarshal(res.Body.Bytes(), &lists); err != nil || len(lists) != 1 || len(lists[0]) != size {
			t.Fatalf("read-only batch did not return exactly %d current rows", size)
		}
	}
	list("record-first", 1)
	expect(call("POST", "/data/notes", "record-first", direct), 200)
	expect(call("POST", "/batch", "record-first", writeA), 409)
	list("record-first", 2)

	const nextSchema = `{"base_version":1,"spec":{"resources":[{"name":"notes","realtime":true,"fields":[{"name":"label","type":"text"},{"name":"edition","type":"integer"}]}]}}`
	expect(call("POST", "/schema", "", nextSchema), 200)
	expect(call("POST", "/batch", "contested", winningBody), 409)
	list("contested", 2)

	tx, err := db.Begin(ctx, project.ID, false)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback()
	var receipts, audits, events int
	err = tx.QueryRowContext(ctx, `SELECT
		(SELECT count(*) FROM nexus.idempotency),
		(SELECT count(*) FROM nexus.audit WHERE event='data.batch'),
		(SELECT count(*) FROM nexus.events WHERE resource='notes')`).Scan(&receipts, &audits, &events)
	if err != nil {
		t.Fatal(err)
	}
	// One committed batch and one direct insertion each produced a receipt and a change event.
	if receipts != 2 || audits != 1 || events != 2 {
		t.Fatalf("got %d mutation receipts, %d batch audits, %d change events", receipts, audits, events)
	}

	// Park two ordinary requests after authentication. One wants an existing receipt
	// and one wants a fresh mutation. Revocation must stop both after the wait.
	issued := call("POST", "/keys", "", `{"role":"writer"}`)
	expect(issued, 200)
	var writer struct{ ID, Key string }
	if err := json.Unmarshal(issued.Body.Bytes(), &writer); err != nil || writer.ID == "" || writer.Key == "" {
		t.Fatal("could not issue a writer credential")
	}
	expect(as(writer.Key, "POST", "/batch", "committed", writeA), 200)
	lock, err := db.Begin(ctx, project.ID, false)
	if err != nil {
		t.Fatal(err)
	}
	var parked sync.WaitGroup
	defer func() {
		lock.Rollback()
		parked.Wait()
	}()
	keys := []string{"committed", "unseen"}
	for _, key := range keys {
		if err := lockMutationKey(ctx, lock, writer.ID, key); err != nil {
			t.Fatal(err)
		}
	}
	var blocker int
	if err := lock.QueryRowContext(ctx, "SELECT pg_backend_pid()").Scan(&blocker); err != nil {
		t.Fatal(err)
	}
	done := make(chan *httptest.ResponseRecorder, len(keys))
	for _, key := range keys {
		parked.Add(1)
		go func() {
			defer parked.Done()
			done <- as(writer.Key, "POST", "/batch", key, writeA)
		}()
	}
	observe, stopObserving := context.WithTimeout(ctx, 4*time.Second)
	defer stopObserving()
	for {
		var waiters int
		err := db.Control.QueryRowContext(observe, `SELECT count(*) FROM pg_locks
			WHERE locktype='advisory' AND NOT granted AND $1 = ANY(pg_blocking_pids(pid))`, blocker).Scan(&waiters)
		if err != nil {
			t.Fatal("could not observe both admitted callers waiting for their receipt locks")
		}
		if waiters == len(keys) {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	expect(call("DELETE", "/keys/"+writer.ID, "", ""), 200)
	if err := lock.Rollback(); err != nil {
		t.Fatal(err)
	}
	for range keys {
		rejected := <-done
		expect(rejected, 403)
		var payload map[string]json.RawMessage
		if err := json.Unmarshal(rejected.Body.Bytes(), &payload); err != nil || len(payload) != 1 || payload["error"] == nil {
			t.Fatal("revoked writer received data in refusal")
		}
	}
	list("", 3) // Includes the writer's pre-revocation mutation.
	var writerReceipts int
	if err := tx.QueryRowContext(ctx, "SELECT count(*) FROM nexus.idempotency WHERE actor=$1", writer.ID).Scan(&writerReceipts); err != nil || writerReceipts != 1 {
		t.Fatal("revoked writer created a second receipt")
	}
}
