package main

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"errors"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"nexuscore/internal/release"
	"nexuscore/internal/server"
	"nexuscore/internal/store"
	"nexuscore/internal/vault"
)

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	root := os.Getenv("NEXUS_ADMIN_TOKEN")
	if len(root) < 32 {
		log.Fatal("set NEXUS_ADMIN_TOKEN to at least 32 random characters")
	}
	url := os.Getenv("NEXUS_DATABASE_URL")
	if url == "" {
		log.Fatal("set NEXUS_DATABASE_URL to the dedicated PostgreSQL control database")
	}
	key := publicKeyFile("NEXUS_RELEASE_PUBLIC_KEY_FILE")
	trustRoot := publicKeyFile("NEXUS_RELEASE_ROOT_KEY_FILE")
	if len(trustRoot) > 0 && bytes.Equal(key, trustRoot) {
		log.Fatal("release root and release signer must be distinct")
	}
	checkpoint, e := release.LoadTrustCheckpoint(os.Getenv("NEXUS_RELEASE_TRUST_CHECKPOINT_FILE"), trustRoot)
	if e != nil {
		log.Fatalf("release trust checkpoint initialization failed: %v", e)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	db, e := store.Open(ctx, url)
	defer cancel()
	if e != nil {
		log.Fatalf("database initialization failed (%T)", e)
	}
	defer db.Close()
	secrets, e := vault.Open(ctx, db.Control, os.Getenv("NEXUS_VAULT_KEY_FILE"))
	if e != nil {
		log.Fatalf("vault initialization failed: %s", vault.StartupMessage(e))
	}
	addr := os.Getenv("NEXUS_LISTEN")
	if addr == "" {
		addr = "127.0.0.1:8080"
	}
	api := &server.API{Vault: secrets, DB: db, Root: root, Trust: key, TrustRoot: trustRoot, TrustCheckpoint: checkpoint}
	srv := &http.Server{Addr: addr, Handler: api.Handler(), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 15 * time.Second, WriteTimeout: 35 * time.Second, IdleTimeout: 45 * time.Second, MaxHeaderBytes: 16 << 10}
	stop, done := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer done()
	drained := make(chan error, 1)
	go func() {
		<-stop.Done()
		ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		drained <- srv.Shutdown(ctx)
	}()
	log.Printf("NexusCore listening on %s", addr)
	if e = srv.ListenAndServe(); e != nil && !errors.Is(e, http.ErrServerClosed) {
		log.Fatal(e)
	}
	// ListenAndServe returns as soon as Shutdown closes the listeners.
	// Keep the database and the process alive for admitted HTTP handlers.
	if err := <-drained; err != nil {
		log.Printf("HTTP shutdown did not finish within the grace period: %v", err)
		if err := srv.Close(); err != nil {
			log.Printf("closing active HTTP connections: %v", err)
		}
	}
}

func publicKeyFile(name string) ed25519.PublicKey {
	file := os.Getenv(name)
	if file == "" {
		return nil
	}
	raw, e := os.ReadFile(file)
	if e != nil {
		log.Fatalf("cannot read %s", name)
	}
	key, e := release.PublicKey(strings.TrimSpace(string(raw)))
	if e != nil {
		log.Fatalf("invalid key in %s", name)
	}
	return key
}
