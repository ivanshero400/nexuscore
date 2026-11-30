#!/bin/sh
# Serializes a local check without blocking another scheduled run.
set -eu
cd "$(dirname "$0")/.."
mkdir -p .nexus
exec 9>.nexus/verification.lock
if ! flock -n 9; then
    echo "A verification run is active."
    exit 0
fi
if go version 2>/dev/null | grep -q '^go version go'; then
    go test ./...
    go vet ./...
else
    # Keep checkout read-only and retain the compiler cache between local checks.
    set -- docker run --rm -v "$PWD:/src:ro" -w /src -v nexus-go-mod:/go/pkg/mod -v nexus-go-build:/root/.cache/go-build
    ca=${NEXUS_BUILD_CA:-/etc/ssl/certs/ca-certificates.crt}
    if [ -r "$ca" ]; then set -- "$@" -v "$ca:/run/build-ca.pem:ro" -e SSL_CERT_FILE=/run/build-ca.pem; fi
    "$@" golang:1.26.11-alpine sh -ec 'go test ./... && go vet ./...'
fi
