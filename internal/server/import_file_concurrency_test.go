package server

import (
	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http/httptest"
	"os"
	"testing"
	"time"

	"nexuscore/internal/files"
	"nexuscore/internal/store"
)

func TestImportWaitsForFileUpload(t *testing.T) {
	dsn := os.Getenv("NEXUS_TEST_DSN")
	if dsn == "" {
		t.Skip("requires disposable PostgreSQL")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	db, err := store.Open(ctx, dsn)
	if err != nil {
		t.Fatal("could not open disposable control database")
	}
	defer db.Close()
	project, key, _, err := db.Create(ctx, "import-file-lock-order")
	if err != nil {
		t.Fatal("could not provision disposable project")
	}
	defer func() {
		if _, err := db.Control.ExecContext(ctx, "UPDATE nexus_control.projects SET status='archived' WHERE id=$1", project.ID); err != nil {
			t.Error("could not archive fixture project")
		}
	}()
	path := "/v1/projects/" + project.ID
	handler := (&API{DB: db}).Handler()
	request := func(ctx context.Context, method, suffix string, body []byte) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path+suffix, bytes.NewReader(body)).WithContext(ctx)
		req.Header.Set("Authorization", "Bearer "+key)
		req.Header.Set("Content-Type", "application/json")
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, req)
		return response
	}
	const archiveName = "archived.txt"
	payload := []byte("portable attachment")
	digest := sha256.Sum256(append([]byte(archiveName+"\x00"), payload...))
	bundle, err := json.Marshal(obj{"format": transferFormat, "spec": obj{"resources": []any{}}, "records": obj{},
		"files": []transferFile{{ID: hex.EncodeToString(digest[:]), Name: archiveName, Content: payload}}})
	if err != nil {
		t.Fatal(err)
	}
	tenantDB, err := db.DB(project.ID, false)
	if err != nil {
		t.Fatal("could not open lock observer")
	}
	upload, err := db.BeginFiles(ctx, project.ID)
	if err != nil {
		t.Fatal("could not open the upload transaction")
	}
	defer upload.Rollback()
	var uploaderPID int
	if _, err := upload.ExecContext(ctx, "SELECT pg_advisory_xact_lock(6819342210)"); err != nil {
		t.Fatal("could not reserve attachment capacity")
	}
	if err := upload.QueryRowContext(ctx, "SELECT pg_backend_pid()").Scan(&uploaderPID); err != nil {
		t.Fatal("could not identify the upload transaction")
	}
	importCtx, stopImport := context.WithCancel(ctx)
	done := make(chan struct{})
	var result *httptest.ResponseRecorder
	go func() {
		defer close(done)
		result = request(importCtx, "POST", "/import", bundle)
	}()
	defer func() {
		stopImport()
		upload.Rollback()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Error("import handler did not exit after cancellation")
		}
	}()

	// Inspect the session genuinely waiting behind this upload. Relation lock
	// modes below conflict with the RowExclusiveLock taken by an ordinary INSERT.
	const inspect = `SELECT EXISTS (
		SELECT FROM pg_locks barrier WHERE barrier.pid=waiter.pid AND barrier.granted
		AND barrier.locktype='relation' AND barrier.relation='nexus.files'::regclass
		AND barrier.mode IN ('ShareLock','ShareRowExclusiveLock','ExclusiveLock','AccessExclusiveLock')
	) FROM pg_locks owner JOIN pg_locks waiter USING (database,classid,objid,objsubid)
	WHERE owner.pid=$1 AND owner.locktype='advisory' AND owner.granted
	AND waiter.locktype='advisory' AND NOT waiter.granted`
	observe, stopObserve := context.WithTimeout(ctx, 4*time.Second)
	defer stopObserve()
	for {
		var blocksUpload bool
		err := tenantDB.QueryRowContext(observe, inspect, uploaderPID).Scan(&blocksUpload)
		if err == nil {
			if blocksUpload {
				t.Fatal("import already blocked attachment inserts while waiting for upload capacity")
			}
			break
		}
		if !errors.Is(err, sql.ErrNoRows) {
			t.Fatal("could not observe import waiting on upload capacity within the deadline")
		}
		select {
		case <-done:
			t.Fatalf("import returned HTTP %d before the concurrent upload finished", result.Code)
		case <-observe.Done():
			t.Fatal("import did not wait for the upload's capacity lock")
		case <-time.After(10 * time.Millisecond):
		}
	}
	stored, err := files.Put(ctx, upload, "independent.txt", []byte("independent upload"))
	if err != nil {
		t.Fatal("concurrent upload could not write after obtaining capacity")
	}
	if err = upload.Commit(); err != nil {
		t.Fatal("concurrent upload could not commit")
	}
	select {
	case <-done:
	case <-time.After(6 * time.Second):
		t.Fatal("import did not resume after upload commit")
	}
	var failure struct{ Error struct{ Code string } }
	if result.Code != 409 || json.Unmarshal(result.Body.Bytes(), &failure) != nil || failure.Error.Code != "target_not_empty" {
		t.Fatalf("expected target_not_empty after independent upload, got HTTP %d", result.Code)
	}
	list := request(ctx, "GET", "/files", nil)
	var remaining []files.Metadata
	if list.Code != 200 || json.Unmarshal(list.Body.Bytes(), &remaining) != nil || len(remaining) != 1 || remaining[0].ID != stored.ID {
		t.Fatal("target must contain only the independent upload")
	}
	schema := request(ctx, "GET", "/schema", nil)
	var state struct{ Version *int }
	if schema.Code != 200 || json.Unmarshal(schema.Body.Bytes(), &state) != nil || state.Version == nil || *state.Version != 0 {
		t.Fatal("rejected import changed the target version")
	}
}
