package server

import (
	"context"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"regexp"
	"time"

	"nexuscore/internal/store"
)

const (
	maxCacheEntries = 4096
	maxCacheBytes   = 8 << 20
	maxCacheValue   = 16 << 10
)

var cacheName = regexp.MustCompile(`^[a-z][a-z0-9_]{0,47}$`)
var cacheKey = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]{0,95}$`)
var cacheVersion = regexp.MustCompile(`^[a-f0-9]{32}$`)
var cacheConflict = fail(409, "cache_conflict", "The entry no longer matches the requested version.")

type cacheWrite struct {
	Value    json.RawMessage `json:"value"`
	TTL      int             `json:"ttl_seconds"`
	Expected json.RawMessage `json:"if_version,omitempty"`
}
type cacheEntry struct {
	Value   json.RawMessage `json:"value"`
	Version string          `json:"version"`
	Expires time.Time       `json:"expires_at"`
}

func cacheInput(r *http.Request) (cacheWrite, string, error) {
	var change cacheWrite
	var expected string
	switch r.Method {
	case "PUT":
		if r.URL.RawQuery != "" || strict(r, &change) != nil || len(change.Value) == 0 || len(change.Value) > maxCacheValue || change.TTL < 1 || change.TTL > 86400 {
			return change, "", invalid
		}
		if len(change.Expected) != 0 {
			if json.Unmarshal(change.Expected, &expected) != nil || (expected != "absent" && !cacheVersion.MatchString(expected)) {
				return change, "", invalid
			}
		}
	case "DELETE":
		q, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil {
			return change, "", invalid
		}
		if len(q) > 0 {
			versions, ok := q["if_version"]
			if len(q) != 1 || !ok || len(versions) != 1 || !cacheVersion.MatchString(versions[0]) {
				return change, "", invalid
			}
			expected = versions[0]
		}
	default:
		if r.URL.RawQuery != "" {
			return change, "", invalid
		}
	}
	return change, expected, nil
}
func (a *API) cacheEndpoint(r *http.Request, c store.Credential) (any, error) {
	ns, key := r.PathValue("namespace"), r.PathValue("key")
	if !cacheName.MatchString(ns) || !cacheKey.MatchString(key) {
		return nil, invalid
	}
	if c.Role != "editor" && c.Role != "cache:"+ns {
		return nil, forbidden
	}
	change, expected, e := cacheInput(r)
	if e != nil {
		return nil, e
	}
	ctx := r.Context()
	t, e := a.DB.BeginCache(ctx, r.PathValue("id"))
	if e != nil {
		return nil, e
	}
	defer t.Rollback()
	var result any
	if r.Method == "GET" {
		var entry cacheEntry
		e = t.QueryRowContext(ctx, `SELECT value,version,expires_at FROM nexus.cache_entries WHERE namespace=$1 AND key=$2 AND expires_at>clock_timestamp()`, ns, key).Scan(&entry.Value, &entry.Version, &entry.Expires)
		result = entry
	} else {
		result, e = mutateCache(ctx, t, r.Method, ns, key, change, expected)
	}
	if e != nil {
		return nil, e
	}
	return result, t.Commit()
}
func mutateCache(ctx context.Context, t *sql.Tx, method, ns, key string, change cacheWrite, expected string) (any, error) {
	// Separate API replicas share the same project-local quota and CAS boundary.
	if _, e := t.ExecContext(ctx, "SELECT pg_advisory_xact_lock(6819342281)"); e != nil {
		return nil, e
	}
	var now time.Time
	if e := t.QueryRowContext(ctx, "SELECT clock_timestamp()").Scan(&now); e != nil {
		return nil, e
	}
	if _, e := t.ExecContext(ctx, "DELETE FROM nexus.cache_entries WHERE expires_at<=$1", now); e != nil {
		return nil, e
	}
	var previous string
	var oldSize int
	e := t.QueryRowContext(ctx, `SELECT version,octet_length(value) FROM nexus.cache_entries WHERE namespace=$1 AND key=$2`, ns, key).Scan(&previous, &oldSize)
	if e != nil && !errors.Is(e, sql.ErrNoRows) {
		return nil, e
	}
	exists := e == nil
	if expected == "absent" && exists || expected != "" && expected != "absent" && (!exists || expected != previous) {
		return nil, cacheConflict
	}
	if method == "DELETE" {
		if !exists {
			return nil, absent
		}
		_, e = t.ExecContext(ctx, "DELETE FROM nexus.cache_entries WHERE namespace=$1 AND key=$2", ns, key)
		return map[string]bool{"deleted": true}, e
	}
	var count, total int
	if e = t.QueryRowContext(ctx, "SELECT count(*),COALESCE(sum(octet_length(value)),0) FROM nexus.cache_entries").Scan(&count, &total); e != nil {
		return nil, e
	}
	if (!exists && count >= maxCacheEntries) || total-oldSize+len(change.Value) > maxCacheBytes {
		return nil, fail(429, "cache_quota", "This project has reached its cache size or entry limit.")
	}
	entry := cacheEntry{Value: change.Value, Version: hex.EncodeToString(store.Random(16)), Expires: now.Add(time.Duration(change.TTL) * time.Second)}
	_, e = t.ExecContext(ctx, `INSERT INTO nexus.cache_entries(namespace,key,value,version,expires_at) VALUES($1,$2,$3,$4,$5)
	ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value,version=excluded.version,expires_at=excluded.expires_at`, ns, key, []byte(change.Value), entry.Version, entry.Expires)
	return entry, e
}
