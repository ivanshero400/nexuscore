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
    database=$1
    shift
    # PGDATABASE supplies a literal libpq default. A database name passed via
    # psql -d can instead be interpreted as a URI or connection string.
    compose exec -T --user postgres -e "PGDATABASE=$database" db psql -X --no-password \
        --set ON_ERROR_STOP=1 -h /var/run/postgresql -U "$NEXUS_RESTORE_USER" "$@"
}
# ON_ERROR_STOP rejects a partial restore. SQL is read inside the isolated
# container as the OS postgres user and cannot connect to the source cluster.
psql_restore postgres < "$backup" > /dev/null

# The dump can predate a logout or consumption of a one-time login. Enumerate
# completed tenants from the restored control plane while the cluster is isolated.
project_ids=$(psql_restore "${NEXUS_RESTORE_CONTROL_DB:-nexus}" -qAt <<'SQL'
SET search_path TO pg_catalog;
DO $check$
BEGIN
    IF NOT EXISTS (SELECT FROM nexus_control.instance WHERE singleton) THEN
        RAISE EXCEPTION 'The restored control database has no instance';
    END IF;
    IF EXISTS (SELECT FROM nexus_control.projects
               WHERE id IS NULL OR id COLLATE "C" !~ '^[0-9a-f]{24}$'
                  OR status IS NULL OR status NOT IN ('active', 'archived', 'provisioning')) THEN
        RAISE EXCEPTION 'The restored project registry contains an invalid entry';
    END IF;
END;
$check$;
-- Interrupted provisioning is unroutable and the kernel cleans it at startup.
SELECT id FROM nexus_control.projects WHERE status IN ('active', 'archived') ORDER BY id;
SQL
)
project_count=0
# The query emits only validated 24-digit hexadecimal IDs.
for id in $project_ids; do
    psql_restore "nx_$id" -q <<'SQL'
TRUNCATE nexus.auth_sessions, nexus.auth_challenges, nexus.auth_oauth_state,
         nexus.auth_phone, nexus.auth_passkey_flow RESTRICT;
SQL
    project_count=$((project_count + 1))
done
psql_restore postgres -c "ALTER ROLE $NEXUS_RESTORE_USER NOLOGIN PASSWORD NULL" >/dev/null
completed=true
printf 'Invalidated restored sessions and pending sign-ins in %s projects.\n' "$project_count"
printf 'Restored into %s. The database has no published host port.\n' "$volume"
