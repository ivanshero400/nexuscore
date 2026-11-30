#!/bin/sh
# Recover into a dedicated Compose project and data volume with no published port.
set -eu
umask 077
if [ "$#" -ne 1 ] || [ ! -r "$1" ] || [ ! -f "$1" ]; then
    echo "Usage: ops/restore.sh TRUSTED_BACKUP.sql" >&2
    exit 2
fi
backup=$1
if ! tail -n 12 "$backup" | grep -Fq -- '-- PostgreSQL database cluster dump complete'; then
    echo "Expected a complete NexusCore PostgreSQL cluster dump." >&2
    exit 1
fi
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
suffix=$(openssl rand -hex 12)
project="nexus-restore-$suffix"
volume="${project}_pgdata"
# Supplying a fresh cluster superuser prevents collisions with restored roles.
NEXUS_RESTORE_USER="recovery_$suffix"
NEXUS_RESTORE_PASSWORD=$(openssl rand -hex 32)
export NEXUS_RESTORE_USER NEXUS_RESTORE_PASSWORD
compose() {
    docker compose -p "$project" -f "$here/restore.compose.yaml" "$@"
}
docker info >/dev/null
if docker volume inspect "$volume" >/dev/null 2>&1; then
    echo "Recovery volume already exists. No restore attempted." >&2
    exit 1
fi
printf 'Recovery project %s, new data volume %s\n' "$project" "$volume" >&2
# Fail closed. The temporary credential and partial cluster are inaccessible
# while stopped. Preserve the new volume for inspection on any failure.
completed=false
stop_partial() {
    if [ "$completed" != true ]; then
        compose stop db >&2 || true
    fi
}
trap stop_partial EXIT
trap 'exit 1' HUP INT TERM
compose up -d db >&2
attempt=0
until compose exec -T --user postgres db pg_isready -q -h 127.0.0.1 -U "$NEXUS_RESTORE_USER" -d postgres; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 60 ]; then
        echo "The recovery database did not become ready." >&2
        exit 1
    fi
    sleep 1
done
psql_restore() {
    compose exec -T --user postgres db psql -X --no-password --set ON_ERROR_STOP=1 -U "$NEXUS_RESTORE_USER" -d postgres "$@"
}
# ON_ERROR_STOP rejects a partial restore. SQL is read inside the isolated
# container as the OS postgres user and cannot connect to the source cluster.
psql_restore < "$backup" > /dev/null
psql_restore -c "ALTER ROLE $NEXUS_RESTORE_USER NOLOGIN PASSWORD NULL" >/dev/null
completed=true
printf 'Restored into %s. The database has no published host port.\n' "$volume"
