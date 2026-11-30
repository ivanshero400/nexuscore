#!/bin/sh
# Run from any directory. Only the public trust key enters the core container.
set -eu
cd "$(dirname "$0")/.."
umask 077
mkdir -p .nexus
if [ ! -f .env ]; then
  (
    set -C
    { printf 'NEXUS_DB_PASSWORD=%s\n' "$(openssl rand -hex 32)"
      printf 'NEXUS_ADMIN_TOKEN=%s\n' "$(openssl rand -hex 32)"
    } > .env
  )
fi
if [ ! -s .nexus/release.pub ]; then
  ops/build.sh
  mkdir -p .nexus/offline
  docker run --rm --network none --user "$(id -u):$(id -g)" \
    -v "$PWD/.nexus:/keys" --entrypoint nexus-sign nexuscore:local keygen \
    -private /keys/offline/release.key -public /keys/release.pub
  chmod 0644 .nexus/release.pub
fi
printf '%s\n' 'Local settings are ready. Run docker compose up -d --no-build.'
