package store

import (
	"context"
	"database/sql"
	"encoding/hex"
	"errors"
	"math"
	"strings"
	"time"
)

// FenceContinuity is the single signed transition that led to the currently
// active acquisition. It has no row for a normal acquisition or a released fence.
type FenceContinuity struct {
	ProjectID                 string `json:"project_id"`
	Generation                int64  `json:"generation"`
	FenceID                   string `json:"fence_id"`
	DefinitionVersion         int    `json:"definition_version"`
	DefinitionDigest          string `json:"definition_digest"`
	PreviousGeneration        int64  `json:"previous_generation"`
	PreviousFenceID           string `json:"previous_fence_id"`
	PreviousDefinitionVersion int    `json:"previous_definition_version"`
	PreviousDefinitionDigest  string `json:"previous_definition_digest"`
	ReleaseSHA256             string `json:"release_sha256"`
}

// WithFenceRevision gives a verified, fence-bound release one atomic transaction
// under the same project lock used for application writes and fence transitions.
func (s *Store) WithFenceRevision(ctx context.Context, id string, fn func(*sql.Tx) error) error {
	return s.withInstalledWriteFence(ctx, id, func() error {
		return s.withLockedProject(ctx, id, fn)
	})
}

// BeginFenceRevision demotes to the ordinary definition migrator for the
// actual schema change. Business-table guards stay active throughout.
func BeginFenceRevision(ctx context.Context, tx *sql.Tx, generation int64, fenceID string, baseVersion int, baseDigest string) error {
	var dbname string
	err := tx.QueryRowContext(ctx, `SELECT current_database()
		FROM nexus.write_fence f JOIN nexus.state s ON s.singleton = f.singleton
		WHERE f.singleton AND f.active AND f.generation=$1 AND f.fence_id=$2
		  AND f.definition_version=$3 AND f.definition_digest=$4 AND s.mode='production'
		  AND s.version=f.definition_version AND s.digest=f.definition_digest
		FOR UPDATE OF f`, generation, fenceID, baseVersion, baseDigest).Scan(&dbname)
	if errors.Is(err, sql.ErrNoRows) || generation == math.MaxInt64 {
		return ErrWriteFenceConflict
	}
	if err != nil {
		return err
	}
	project, ok := strings.CutPrefix(dbname, "nx_")
	if !ok || !validID.MatchString(project) {
		return errors.New("unexpected project database")
	}
	var guardsOK bool
	err = tx.QueryRowContext(ctx, `SELECT NOT EXISTS (
		SELECT FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
		WHERE ((n.nspname='app' AND left(c.relname,2)='r_' AND c.relkind IN ('r','p'))
			OR (n.nspname='nexus' AND c.relname='state'))
		AND NOT EXISTS (SELECT FROM pg_catalog.pg_trigger t WHERE t.tgrelid=c.oid
			AND t.tgname='nexus_write_fence' AND t.tgfoid='nexus.reject_fenced_write()'::regprocedure
			AND t.tgenabled IN ('O','A') AND t.tgtype=62 AND t.tgqual IS NULL AND t.tgnargs=0
			AND t.tgattr::text=''))`).Scan(&guardsOK)
	if err != nil {
		return err
	}
	if !guardsOK {
		return errors.New("active project write fence is incomplete")
	}
	_, err = tx.ExecContext(ctx, "ALTER TABLE nexus.state DISABLE TRIGGER nexus_write_fence; SET LOCAL ROLE nm_"+project+"; SET LOCAL search_path=app")
	return err
}

// FinishFenceRevision restores the state guard and binds the signed update to
// a fresh acquisition. Every step, including any private-field DDL, rolls back
// if the server fails to record its signed release receipt and commit.
func FinishFenceRevision(ctx context.Context, tx *sql.Tx, generation int64, fenceID string, baseVersion int, baseDigest string, nextVersion int, nextDigest, releaseSHA string) error {
	if _, err := tx.ExecContext(ctx, "SET LOCAL search_path=pg_catalog; RESET ROLE; ALTER TABLE nexus.state ENABLE TRIGGER nexus_write_fence"); err != nil {
		return err
	}
	nextID := hex.EncodeToString(Random(16))
	var updated int64
	err := tx.QueryRowContext(ctx, `UPDATE nexus.write_fence f SET generation=f.generation+1, fence_id=$5,
		definition_version=$6, definition_digest=$7 FROM nexus.state s
		WHERE f.singleton AND f.active AND f.generation=$1 AND f.fence_id=$2
		  AND f.definition_version=$3 AND f.definition_digest=$4 AND s.singleton AND s.mode='production'
		  AND s.version=$6 AND s.digest=$7 RETURNING f.generation`,
		generation, fenceID, baseVersion, baseDigest, nextID, nextVersion, nextDigest).Scan(&updated)
	if errors.Is(err, sql.ErrNoRows) {
		return ErrWriteFenceConflict
	}
	if err != nil {
		return err
	}
	_, err = tx.ExecContext(ctx, `INSERT INTO nexus.write_fence_revisions
		(generation,fence_id,definition_version,definition_digest,previous_generation,previous_fence_id,
		 previous_definition_version,previous_definition_digest,release_sha256)
		VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)`, updated, nextID, nextVersion, nextDigest, generation, fenceID, baseVersion, baseDigest, releaseSHA)
	return err
}

func (s *Store) ReadFenceContinuity(ctx context.Context, id string) (FenceContinuity, error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	if err := s.requireActiveProject(ctx, id); err != nil {
		return FenceContinuity{}, err
	}
	db, err := s.DB(id, true)
	if err != nil {
		return FenceContinuity{}, err
	}
	var result FenceContinuity
	err = s.withInstalledWriteFence(ctx, id, func() error {
		row, err := retryStaleConnection(ctx, func() (FenceContinuity, error) {
			c := FenceContinuity{ProjectID: id}
			err := db.QueryRowContext(ctx, `SELECT e.generation,e.fence_id,e.definition_version,e.definition_digest,
				e.previous_generation,e.previous_fence_id,e.previous_definition_version,e.previous_definition_digest,e.release_sha256
				FROM nexus.write_fence_revisions e JOIN nexus.write_fence f USING (generation,fence_id,definition_version,definition_digest)
				JOIN nexus.state s ON s.version=e.definition_version AND s.digest=e.definition_digest
				JOIN nexus.receipts r ON r.digest=e.release_sha256 AND r.version=e.definition_version
				JOIN nexus.versions old ON old.version=e.previous_definition_version AND old.digest=e.previous_definition_digest
				JOIN nexus.versions new ON new.version=e.definition_version AND new.digest=e.definition_digest
				WHERE f.singleton AND f.active AND s.singleton AND s.mode='production'`).Scan(
				&c.Generation, &c.FenceID, &c.DefinitionVersion, &c.DefinitionDigest, &c.PreviousGeneration,
				&c.PreviousFenceID, &c.PreviousDefinitionVersion, &c.PreviousDefinitionDigest, &c.ReleaseSHA256)
			return c, err
		})
		result = row
		return err
	})
	return result, err
}
