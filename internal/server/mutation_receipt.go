package server

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
)

// Creation and batch mutations accept one opaque, visible ASCII header value.
func optionalIdempotencyKey(header http.Header) (string, error) {
	values := header.Values("Idempotency-Key")
	if len(values) == 0 {
		return "", nil
	}
	if len(values) != 1 || len(values[0]) == 0 || len(values[0]) > 128 {
		return "", invalid
	}
	for _, c := range values[0] {
		if c < '!' || c > '~' {
			return "", invalid
		}
	}
	return values[0], nil
}

// Record, workflow and batch mutations share a key namespace per project and actor.
func lockMutationKey(ctx context.Context, tx *sql.Tx, actor, key string) error {
	_, err := tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock(hashtextextended($1,0))", actor+"/"+key)
	return err
}

func mutationReceipt(ctx context.Context, tx *sql.Tx, actor, key, signature string) (json.RawMessage, error) {
	var stored string
	var result json.RawMessage
	err := tx.QueryRowContext(ctx, "SELECT signature,result FROM nexus.idempotency WHERE actor=$1 AND key=$2", actor, key).Scan(&stored, &result)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if stored != signature {
		return nil, fail(409, "idempotency_conflict", "The key is bound to another request or schema version.")
	}
	return result, nil
}

func storeMutationReceipt(ctx context.Context, tx *sql.Tx, actor, key, signature string, result []byte) error {
	_, err := tx.ExecContext(ctx, "INSERT INTO nexus.idempotency(actor,key,signature,result) VALUES($1,$2,$3,$4)", actor, key, signature, result)
	return err
}
