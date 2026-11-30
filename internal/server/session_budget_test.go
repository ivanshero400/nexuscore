package server

import (
	"sync"
	"testing"
	"time"
)

func TestSessionLookupBudgetConcurrentReservations(t *testing.T) {
	const ip = "192.0.2.1"
	const limit, failed = 60, 8
	var a API
	// Unsuccessful lookups consume their slots for the whole window.
	for i := 0; i < failed; i++ {
		if a.reserveSessionLookup(ip) == nil {
			t.Fatal("unexpected rejection while recording unsuccessful lookups")
		}
	}
	start := make(chan struct{})
	results := make(chan *bucket, limit)
	for i := 0; i < limit; i++ {
		go func() {
			<-start
			results <- a.reserveSessionLookup(ip)
		}()
	}
	close(start)
	var admitted []*bucket
	for i := 0; i < limit; i++ {
		if b := <-results; b != nil {
			admitted = append(admitted, b)
		}
	}
	if len(admitted) != limit-failed || a.reserveSessionLookup(ip) != nil {
		t.Fatalf("admitted %d concurrent lookups with %d slots already consumed", len(admitted), failed)
	}
	for _, prefix := range []string{"auth:", "logout:"} {
		for i := 0; i < limit; i++ {
			if !a.allowed(prefix+ip, limit) {
				t.Fatalf("%s budget ended early at %d", prefix, i)
			}
		}
		if a.allowed(prefix+ip, limit) {
			t.Fatalf("%s budget exceeded its limit", prefix)
		}
	}
	var done sync.WaitGroup
	for _, b := range admitted {
		done.Add(1)
		go func(b *bucket) {
			defer done.Done()
			a.releaseSessionLookup(b)
		}(b)
	}
	done.Wait()
	for i := 0; i < limit-failed; i++ {
		if a.reserveSessionLookup(ip) == nil {
			t.Fatalf("only %d successful lookup slots were refunded", i)
		}
	}
	if a.reserveSessionLookup(ip) != nil {
		t.Fatal("successful completions refunded unsuccessful lookups")
	}
}

func TestSessionLookupBudgetRollover(t *testing.T) {
	const ip = "192.0.2.2"
	var a API
	old := a.reserveSessionLookup(ip)
	if old == nil {
		t.Fatal("first lookup denied")
	}
	a.mu.Lock()
	old.start = time.Time{}
	a.sweep = time.Time{}
	a.mu.Unlock()
	for i := 0; i < 60; i++ {
		if a.reserveSessionLookup(ip) == nil {
			t.Fatalf("new window only allowed %d reservations", i)
		}
	}
	a.releaseSessionLookup(old)
	if a.reserveSessionLookup(ip) != nil {
		t.Fatal("completion from expired window replenished the current budget")
	}
}
