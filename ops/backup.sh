#!/bin/sh
# Run after stopping writers on the dedicated NexusCore cluster.
set -eu
umask 077

if [ "$#" -ne 1 ]; then
    echo "Usage: ops/backup.sh PATH_TO_NEW_BACKUP.sql" >&2
    exit 2
fi
dest=$1
if [ -e "$dest" ] || [ -L "$dest" ]; then
    echo "Backup destination already exists." >&2
    exit 1
fi
dir=$(dirname -- "$dest")
tmp=$(mktemp -- "$dir/.nexus-backup.XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
service=${NEXUS_DB_SERVICE:-db}
docker compose exec -T --user postgres "$service" sh -ec \
    'exec pg_dumpall --no-password --quote-all-identifiers --username "${POSTGRES_USER:-postgres}"' > "$tmp"
if ! tail -n 12 "$tmp" | grep -Fq -- '-- PostgreSQL database cluster dump complete'; then
    echo "Incomplete PostgreSQL cluster dump." >&2
    exit 1
fi
chmod 600 "$tmp"
# Publish only a complete dump, and refuse to overwrite on concurrent runs.
ln -T -- "$tmp" "$dest"
echo "Created $dest"
