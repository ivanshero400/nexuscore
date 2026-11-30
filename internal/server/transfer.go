package server

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"

	"github.com/jackc/pgx/v5"
	"nexuscore/internal/engine"
	"nexuscore/internal/files"
	"nexuscore/internal/store"
)

const maxTransferBytes = 32 << 20
const maxTransferRows = 20000
const transferFormat = "nexuscore.project.v1"

var transferSlots = make(chan struct{}, 2)

func acquireTransfer() (func(), error) {
	select {
	case transferSlots <- struct{}{}:
		return func() { <-transferSlots }, nil
	default:
		return nil, fail(429, "transfer_busy", "Retry after another project transfer completes.")
	}
}

var transferLimit = fail(413, "transfer_limit", "A portable transfer supports up to 20,000 rows and 32 MiB of JSON. Use a cluster backup for larger projects.")
var transferOccupied = fail(409, "target_not_empty", "Import requires a fresh development project without schemas, records, attachments, users or unexpired sign-in challenges.")

// Records remain PostgreSQL-native JSON to preserve numeric precision and bytea.
// Only actual application tables from the validated definition are addressed.
type transferArchive struct {
	Format  string                     `json:"format"`
	Spec    Definition                 `json:"spec"`
	Records map[string]json.RawMessage `json:"records"`
	Files   json.RawMessage            `json:"files"`
}
type transferFile struct {
	ID      string `json:"id"`
	Name    string `json:"name"`
	Content []byte `json:"content"`
}

func transferTable(name string) string { return pgx.Identifier{"app", "r_" + name}.Sanitize() }

type archiveDownload []byte

func (b archiveDownload) WriteHTTP(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Content-Disposition", `attachment; filename="project.json"`)
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(b)
}

func (a *API) exportProject(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	free, err := acquireTransfer()
	if err != nil {
		return nil, err
	}
	defer free()
	ctx, id := r.Context(), r.PathValue("id")
	// Upgrade older attachment schemas before taking the portable snapshot.
	warm, e := a.DB.BeginFiles(ctx, id)
	if e != nil {
		return nil, e
	}
	if e = warm.Rollback(); e != nil {
		return nil, e
	}
	db, e := a.DB.DB(id, false)
	if e != nil {
		return nil, e
	}
	tx, e := db.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelRepeatableRead, ReadOnly: true})
	if e != nil {
		return nil, e
	}
	defer tx.Rollback()
	if _, e = tx.ExecContext(ctx, "SET LOCAL statement_timeout='8s'; SET LOCAL lock_timeout='5s'"); e != nil {
		return nil, e
	}
	// Acquire schema lock before the first data snapshot. A schema change that
	// won the race will be seen wholly, or the database will reject the read.
	if _, e = tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock_shared(691142)"); e != nil {
		return nil, e
	}
	s, e := fetch(ctx, tx)
	if e != nil {
		return nil, e
	}
	if e = engine.Validate(s.Spec.Spec); e != nil {
		return nil, e
	}
	bundle := transferArchive{Format: transferFormat, Spec: s.Spec, Records: make(map[string]json.RawMessage)}
	count, size := 0, 0
	for _, resource := range s.Spec.Resources {
		query := "SELECT to_jsonb(r) FROM (SELECT " + engine.TransferProjection(resource) + " FROM " + transferTable(resource.Name) + " ORDER BY id LIMIT $1) r ORDER BY id"
		rows, e := tx.QueryContext(ctx, query, maxTransferRows-count+1)
		if e != nil {
			return nil, e
		}
		var encoded bytes.Buffer
		encoded.WriteByte('[')
		for rows.Next() {
			var raw []byte
			if e = rows.Scan(&raw); e != nil {
				rows.Close()
				return nil, e
			}
			count++
			size += len(raw) + 1
			if count > maxTransferRows || size > maxTransferBytes {
				rows.Close()
				return nil, transferLimit
			}
			if encoded.Len() > 1 {
				encoded.WriteByte(',')
			}
			encoded.Write(raw)
		}
		e = rows.Err()
		rows.Close()
		if e != nil {
			return nil, e
		}
		encoded.WriteByte(']')
		bundle.Records[resource.Name] = encoded.Bytes()
	}
	list, e := files.List(ctx, tx)
	if e != nil {
		return nil, e
	}
	fs := make([]transferFile, 0, len(list))
	for _, item := range list {
		size += 4 * ((item.Size + 2) / 3)
		if size > maxTransferBytes {
			return nil, transferLimit
		}
		d, e := files.Get(ctx, tx, item.ID)
		if e != nil {
			return nil, e
		}
		fs = append(fs, transferFile{ID: item.ID, Name: d.Name, Content: d.Content})
	}
	bundle.Files, e = json.Marshal(fs)
	if e != nil {
		return nil, e
	}
	raw, e := json.Marshal(bundle)
	if e != nil {
		return nil, e
	}
	if len(raw) > maxTransferBytes {
		return nil, transferLimit
	}
	if e = tx.Commit(); e != nil {
		return nil, e
	}
	return archiveDownload(raw), nil
}

func (a *API) importProject(r *http.Request, c store.Credential) (any, error) {
	if c.Role != "editor" {
		return nil, forbidden
	}
	free, err := acquireTransfer()
	if err != nil {
		return nil, err
	}
	defer free()
	var bundle transferArchive
	if e := strict(r, &bundle); e != nil {
		return nil, e
	}
	if bundle.Format != transferFormat || bundle.Spec.Resources == nil || len(bundle.Records) != len(bundle.Spec.Resources) || bundle.Records == nil || !array(bundle.Files) {
		return nil, invalid
	}
	ctx := r.Context()
	var next state
	rowCount, fileCount := 0, 0
	err = a.DB.ImportProject(ctx, r.PathValue("id"), func(tx *sql.Tx) error {
		s, e := fetch(ctx, tx)
		if e != nil {
			return e
		}
		if s.Mode != "development" {
			return fail(409, "production_frozen", "Import into a fresh development project.")
		}
		if s.Version != 0 || len(s.Spec.Resources) > 0 {
			return transferOccupied
		}
		_, digest, e := check(r, s, 0, bundle.Spec)
		if e != nil {
			return e
		}
		next, e = apply(ctx, tx, s, bundle.Spec, digest)
		if e != nil {
			return e
		}
		rowCount, e = restoreRows(ctx, tx, bundle)
		return e
	}, func(tx *sql.Tx) error {
		d := json.NewDecoder(bytes.NewReader(bundle.Files))
		d.DisallowUnknownFields()
		if _, e := d.Token(); e != nil {
			return invalid
		}
		seen := make(map[string]bool)
		for d.More() {
			fileCount++
			if fileCount > files.MaxProjectFiles {
				return transferLimit
			}
			var f transferFile
			if e := d.Decode(&f); e != nil || len(f.ID) != 64 || seen[f.ID] {
				return invalid
			}
			m, e := files.Put(ctx, tx, f.Name, f.Content)
			if errors.Is(e, files.ErrName) || errors.Is(e, files.ErrSize) || errors.Is(e, files.ErrQuota) {
				return invalid
			}
			if e != nil {
				return e
			}
			if m.ID != f.ID {
				return fail(400, "file_digest_mismatch", "Attachment id differs from its name and content digest.")
			}
			seen[f.ID] = true
		}
		return audit(ctx, tx, "project.imported")
	})
	if errors.Is(err, store.ErrTransferOccupied) {
		return nil, transferOccupied
	}
	if err != nil {
		return nil, err
	}
	return map[string]any{"version": next.Version, "digest": next.Digest, "rows": rowCount, "files": fileCount}, nil
}

func array(raw json.RawMessage) bool {
	b := bytes.TrimSpace(raw)
	return len(b) >= 2 && b[0] == '['
}

func restoreRows(ctx context.Context, tx *sql.Tx, bundle transferArchive) (int, error) {
	clauses := make([]string, 0, len(bundle.Records))
	args := make([]any, 0, len(bundle.Records))
	count := 0
	for _, resource := range bundle.Spec.Resources {
		raw := bundle.Records[resource.Name]
		if !array(raw) {
			return 0, invalid
		}
		d := json.NewDecoder(bytes.NewReader(raw))
		d.UseNumber()
		if _, e := d.Token(); e != nil {
			return 0, invalid
		}
		for d.More() {
			count++
			if count > maxTransferRows {
				return 0, transferLimit
			}
			var row map[string]any
			if e := d.Decode(&row); e != nil {
				return 0, invalid
			}
			if e := engine.ValidateNativeRecord(resource, row); e != nil {
				return 0, e
			}
		}
		name := transferTable(resource.Name)
		args = append(args, string(raw))
		clauses = append(clauses, fmt.Sprintf("load_%d AS (INSERT INTO %s SELECT * FROM jsonb_populate_recordset(NULL::%s,$%d::jsonb))", len(args), name, name, len(args)))
	}
	if len(clauses) > 0 {
		// Immediate foreign keys are checked at the end of this single statement,
		// allowing cycles without disabling constraints or accepting dangling IDs.
		if _, e := tx.ExecContext(ctx, "WITH "+strings.Join(clauses, ",")+" SELECT 1", args...); e != nil {
			var sqlstate interface{ SQLState() string }
			if errors.As(e, &sqlstate) && (strings.HasPrefix(sqlstate.SQLState(), "22") || strings.HasPrefix(sqlstate.SQLState(), "23")) {
				return 0, fail(400, "invalid_transfer_records", "Rows violate the target schema, identity, uniqueness or relationship constraints.")
			}
			return 0, e
		}
	}
	return count, nil
}
