package wasmfunc

import (
	"errors"
	"strings"
	"testing"

	"nexuscore/internal/formula"
)

func TestExclusiveJobPayload(t *testing.T) {
	for _, job := range []Job{
		{}, {Module: []byte{}}, {Module: []byte{1}, Expression: "1"}, {Module: []byte{}, Expression: "1"},
		{Expression: strings.Repeat("1", formula.MaxSourceBytes+1)}, {Expression: "1", Args: make([]int64, MaxArgs+1)},
	} {
		if job.CheckPayload() == nil {
			t.Fatal("accepted missing, ambiguous or oversized job")
		}
	}
	for _, job := range []Job{{Module: []byte{1}}, {Expression: "arg0", Args: []int64{1}}} {
		if err := job.CheckPayload(); err != nil {
			t.Fatal(err)
		}
	}
}

func TestSectionPolicyClassification(t *testing.T) {
	header := []byte{0, 'a', 's', 'm', 1, 0, 0, 0}
	for _, id := range []byte{2, 4, 8, 9} {
		if err := CheckSections(append(header, id, 1, 0)); !errors.Is(err, ErrCapabilityDenied) {
			t.Fatalf("section %d must be refused by the worker policy", id)
		}
	}
	for _, raw := range [][]byte{nil, append(header, 2, 2, 0), append(header, 255, 1, 0)} {
		if err := CheckSections(raw); err == nil || errors.Is(err, ErrCapabilityDenied) {
			t.Fatal("expected a format error for malformed or unsupported section")
		}
	}
}
