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
# An isolated recovery cluster disables its bootstrap login after verification.
# Allow the operator to select a current database role for subsequent backups.
if [ "${NEXUS_BACKUP_USER+x}" = x ]; then
    case $NEXUS_BACKUP_USER in
        ''|[!a-zA-Z_]*|*[!a-zA-Z0-9_.-]*)
            echo "NEXUS_BACKUP_USER must be a plain PostgreSQL role name." >&2
            exit 2 ;;
    esac
    if [ "${#NEXUS_BACKUP_USER}" -gt 63 ]; then
        echo "NEXUS_BACKUP_USER exceeds the PostgreSQL role name limit." >&2
        exit 2
    fi
fi
service=${NEXUS_DB_SERVICE:-db}
docker compose exec -T --user postgres -e "NEXUS_BACKUP_USER=${NEXUS_BACKUP_USER-}" "$service" sh -ec \
    'exec pg_dumpall --no-password --quote-all-identifiers --username="${NEXUS_BACKUP_USER:-${POSTGRES_USER:-postgres}}"' > "$tmp"
if ! tail -n 12 "$tmp" | grep -Fq -- '-- PostgreSQL database cluster dump complete'; then
    echo "Incomplete PostgreSQL cluster dump." >&2
    exit 1
fi
chmod 600 "$tmp"
# Publish only a complete dump, and refuse to overwrite on concurrent runs.
ln -T -- "$tmp" "$dest"
echo "Created $dest"
