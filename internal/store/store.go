// Package store provisions isolated PostgreSQL databases and separate runtime and migration logins.
package store

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	_ "embed"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"regexp"
	"sync"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
	"nexuscore/internal/identity"
)

//go:embed migrations/control.sql
var controlSQL string

//go:embed migrations/events.sql
var eventsSQL string

//go:embed migrations/project.sql
var projectSQL string

type Store struct {
	Control *sql.DB
	config  *pgx.ConnConfig
	seed    []byte
	mu      sync.Mutex
	pools   map[string]*sql.DB
}
type Credential struct {
	Budget  int       `json:"-"`
	ID      string    `json:"id"`
	Role    string    `json:"role"`
	Created time.Time `json:"created_at"`
}
type Project struct {
	ID     string `json:"id"`
	Name   string `json:"name"`
	Status string `json:"status"`
}

var validID = regexp.MustCompile("^[0-9a-f]{24}$")

func Random(n int) []byte {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		panic(err)
	}
	return b
}
func token() string { return base64.RawURLEncoding.EncodeToString(Random(32)) }
func Open(ctx context.Context, url string) (*Store, error) {
	cfg, err := pgx.ParseConfig(url)
	if err != nil {
		return nil, errors.New("invalid database configuration")
	}
	db := stdlib.OpenDB(*cfg)
	db.SetMaxOpenConns(16)
	db.SetMaxIdleConns(12)
	db.SetConnMaxIdleTime(30 * time.Second)
	s := &Store{Control: db, config: cfg, pools: map[string]*sql.DB{}}
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		db.Close()
		return nil, err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock(6819342201)"); err == nil {
		_, err = tx.ExecContext(ctx, controlSQL)
	}
	if err == nil {
		_, err = tx.ExecContext(ctx, "INSERT INTO nexus_control.instance VALUES(true,$1) ON CONFLICT DO NOTHING", Random(32))
	}
	if err == nil {
		err = tx.QueryRowContext(ctx, "SELECT seed FROM nexus_control.instance WHERE singleton").Scan(&s.seed)
	}
	if err == nil {
		err = tx.Commit()
	}
	if err != nil {
		db.Close()
		return nil, err
	}
	if err = s.maintain(ctx); err != nil {
		db.Close()
		return nil, err
	}
	return s, nil
}
func (s *Store) Close() {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, p := range s.pools {
		p.Close()
	}
	s.Control.Close()
}
func (s *Store) password(role string) string {
	h := hmac.New(sha256.New, s.seed)
	h.Write([]byte("postgres-role-v1/" + role))
	return hex.EncodeToString(h.Sum(nil))
}
func (s *Store) DB(id string, migrate bool) (*sql.DB, error) {
	if !validID.MatchString(id) {
		return nil, sql.ErrNoRows
	}
	role := "nr_" + id
	if migrate {
		role = "nm_" + id
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if db := s.pools[role]; db != nil {
		return db, nil
	}
	cfg := s.config.Copy()
	cfg.Database = "nx_" + id
	cfg.User = role
	cfg.Password = s.password(role)
	p := stdlib.OpenDB(*cfg)
	p.SetMaxOpenConns(8)
	p.SetMaxIdleConns(8)
	p.SetConnMaxIdleTime(30 * time.Second)
	s.pools[role] = p
	return p, nil
}
func (s *Store) projectAdmin(id string) *sql.DB {
	cfg := s.config.Copy()
	cfg.Database = "nx_" + id
	return stdlib.OpenDB(*cfg)
}
func (s *Store) Create(ctx context.Context, name string) (Project, string, string, error) {
	return s.CreateEnvironment(ctx, name, "", "primary")
}
func (s *Store) CreateEnvironment(ctx context.Context, name, family, environment string) (Project, string, string, error) {
	if environment != "primary" && environment != "production" && environment != "staging" {
		return Project{}, "", "", errors.New("invalid environment")
	}
	lock, e := s.allocator(ctx)
	if e != nil {
		return Project{}, "", "", e
	}
	defer lock.Rollback()
	return s.createAllocated(ctx, name, family, environment, nil)
}

func (s *Store) createAllocated(ctx context.Context, name, family, environment string, request *creationRequest) (Project, string, string, error) {
	id := hex.EncodeToString(Random(12))
	if family == "" {
		family = id
	}
	p := Project{ID: id, Name: name, Status: "active"}
	// Record the generated namespace before nontransactional CREATE DATABASE. Interrupted
	// provisioning is visible to the operator and is never routable.
	var digest []byte
	var requestedName any
	var editor, deploy string
	if request != nil {
		digest = request.digest
		requestedName = name
		editor, deploy = request.keys(id)
	} else {
		editor, deploy = token(), token()
	}
	if _, e := s.Control.ExecContext(ctx, "INSERT INTO nexus_control.projects(id,name,family,environment,creation_key_digest,creation_name) VALUES($1,$2,$3,$4,$5,$6)", id, name, family, environment, digest, requestedName); e != nil {
		return p, "", "", e
	}
	err := s.provision(ctx, id, environment, editor, deploy)
	if err != nil {
		c, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		s.cleanup(c, id)
	}
	if err != nil {
		return p, "", "", err
	}
	return p, editor, deploy, nil
}
func (s *Store) cleanup(ctx context.Context, id string) {
	if !validID.MatchString(id) {
		return
	}
	// Only fresh, failed allocations are eligible.
	var status string
	if err := s.Control.QueryRowContext(ctx, "SELECT status FROM nexus_control.projects WHERE id=$1", id).Scan(&status); err != nil || status != "provisioning" {
		return
	}
	for _, stmt := range []string{"DROP DATABASE IF EXISTS nx_" + id + " WITH (FORCE)", "DROP ROLE IF EXISTS nr_" + id, "DROP ROLE IF EXISTS nm_" + id} {
		if _, err := s.Control.ExecContext(ctx, stmt); err != nil {
			return
		}
	}
	s.Control.ExecContext(ctx, "DELETE FROM nexus_control.projects WHERE id=$1 AND status='provisioning'", id)
}
func (s *Store) provision(ctx context.Context, id, environment, editor, deploy string) error {
	runtime, migrator, dbname := "nr_"+id, "nm_"+id, "nx_"+id
	tx, e := s.Control.BeginTx(ctx, nil)
	if e != nil {
		return e
	}
	defer tx.Rollback()
	for _, role := range []string{runtime, migrator} {
		// Identifiers and passwords are exclusively fixed-prefix and internally generated hex.
		if _, e = tx.ExecContext(ctx, fmt.Sprintf("CREATE ROLE %s LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD '%s'", role, s.password(role))); e != nil {
			return e
		}
	}
	if e = tx.Commit(); e != nil {
		return e
	}
	if _, e = s.Control.ExecContext(ctx, "CREATE DATABASE "+dbname+" TEMPLATE template0"); e != nil {
		return e
	}
	db := s.projectAdmin(id)
	defer db.Close()
	t, e := db.BeginTx(ctx, nil)
	if e != nil {
		return e
	}
	defer t.Rollback()
	stmts := []string{"REVOKE ALL ON DATABASE " + dbname + " FROM PUBLIC", "GRANT CONNECT ON DATABASE " + dbname + " TO " + runtime + "," + migrator,
		"REVOKE ALL ON SCHEMA public FROM PUBLIC", projectSQL, eventsSQL, "GRANT SELECT,INSERT,UPDATE ON nexus.schedule_ticks TO " + runtime, "GRANT SELECT,INSERT ON nexus.events TO " + runtime, identity.MigrationSQL, identity.Grants(runtime, migrator),
		"ALTER SCHEMA app OWNER TO " + migrator,
		"GRANT USAGE ON SCHEMA app,nexus TO " + runtime,
		"GRANT USAGE ON SCHEMA nexus TO " + migrator,
		"GRANT SELECT,UPDATE ON nexus.state TO " + migrator,
		"GRANT SELECT, INSERT ON nexus.versions,nexus.receipts,nexus.audit TO " + migrator,
		"GRANT USAGE ON ALL SEQUENCES IN SCHEMA nexus TO " + migrator + "," + runtime,
		"GRANT SELECT ON nexus.state,nexus.versions,nexus.audit TO " + runtime,
		"GRANT SELECT,INSERT ON nexus.idempotency TO " + runtime,
		"GRANT INSERT ON nexus.audit TO " + runtime,
		"ALTER DEFAULT PRIVILEGES FOR ROLE " + migrator + " IN SCHEMA app GRANT SELECT,INSERT,UPDATE,DELETE ON TABLES TO " + runtime}
	for _, q := range stmts {
		if _, e = t.ExecContext(ctx, q); e != nil {
			return e
		}
	}
	if environment == "staging" {
		if _, e = t.ExecContext(ctx, "UPDATE nexus.state SET release_target='staging' WHERE singleton"); e != nil {
			return e
		}
	}
	if e = applyServiceMigrations(ctx, t, id); e != nil {
		return e
	}
	if e = t.Commit(); e != nil {
		return e
	}
	ctl, e := s.Control.BeginTx(ctx, nil)
	if e != nil {
		return e
	}
	defer ctl.Rollback()
	_, e = issueKey(ctx, ctl, id, "editor", editor)
	if e != nil {
		return e
	}
	_, e = issueKey(ctx, ctl, id, "deploy", deploy)
	if e != nil {
		return e
	}
	_, e = ctl.ExecContext(ctx, "UPDATE nexus_control.projects SET status='active' WHERE id=$1", id)
	if e != nil {
		return e
	}
	return ctl.Commit()
}

type Executor interface {
	ExecContext(context.Context, string, ...any) (sql.Result, error)
}

func Issue(ctx context.Context, db Executor, project, role string) (string, string, error) {
	key := token()
	id, e := issueKey(ctx, db, project, role, key)
	return key, id, e
}
func issueKey(ctx context.Context, db Executor, project, role, key string) (string, error) {
	digest := sha256.Sum256([]byte(key))
	id := hex.EncodeToString(Random(12))
	_, e := db.ExecContext(ctx, "INSERT INTO nexus_control.keys(id,project,digest,role) VALUES($1,$2,$3,$4)", id, project, digest[:], role)
	return id, e
}
func (s *Store) Auth(ctx context.Context, project, key string) (Credential, error) {
	var c Credential
	if !validID.MatchString(project) || len(key) != 43 {
		return c, sql.ErrNoRows
	}
	h := sha256.Sum256([]byte(key))
	return retryStaleConnection(ctx, func() (Credential, error) {
		e := s.Control.QueryRowContext(ctx, `SELECT k.id,k.role,k.created_at,p.rate_limit FROM nexus_control.keys k JOIN nexus_control.projects p ON p.id=k.project
 WHERE k.project=$1 AND digest=$2 AND p.status='active'`, project, h[:]).Scan(&c.ID, &c.Role, &c.Created, &c.Budget)
		return c, e
	})
}
func (s *Store) Begin(ctx context.Context, id string, migrate bool) (*sql.Tx, error) {
	db, e := s.DB(id, migrate)
	if e != nil {
		return nil, e
	}
	return retryStaleConnection(ctx, func() (*sql.Tx, error) {
		t, e := db.BeginTx(ctx, nil)
		if e != nil {
			return nil, e
		}
		if _, e = t.ExecContext(ctx, "SET LOCAL search_path=app; SET LOCAL statement_timeout='8s'; SET LOCAL lock_timeout='5s'"); e != nil {
			t.Rollback()
			return nil, e
		}
		return t, nil
	})
}
