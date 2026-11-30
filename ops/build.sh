#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
certs=${NEXUS_BUILD_CA:-/etc/ssl/certs/ca-certificates.crt}
if [ -r "$certs" ]; then
    exec docker build --secret "id=go_ca,src=$certs" -t nexuscore:local .
fi
exec docker build -t nexuscore:local .
