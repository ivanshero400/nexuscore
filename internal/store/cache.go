package store

import (
	"context"
	"database/sql"
	_ "embed"
)

//go:embed migrations/cache.sql
var cacheMigration string

func (s *Store) BeginCache(ctx context.Context, id string) (*sql.Tx, error) {
	return s.beginModule(ctx, id, "nexus.cache_entries")
}
