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
go test ./...
go vet ./...
