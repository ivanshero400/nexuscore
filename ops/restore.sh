#!/bin/sh
# Recover into a dedicated Compose project and data volume with no published port.
set -eu
umask 077
if [ "$#" -ne 1 ] || [ ! -r "$1" ] || [ ! -f "$1" ]; then
    echo "Usage: [NEXUS_RESTORE_KEY_INVENTORY=current.json] [NEXUS_RESTORE_HANDOFF_FILE=handoff.json] ops/restore.sh TRUSTED_BACKUP.sql" >&2
    exit 2
fi
backup=$1
if ! tail -n 12 "$backup" | grep -Fq -- '-- PostgreSQL database cluster dump complete'; then
    echo "Expected a complete NexusCore PostgreSQL cluster dump." >&2
    exit 1
fi
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
if [ ! -s "$here/smsquota/migration.sql" ]; then
    echo "The restore package is missing the SMS quota migration." >&2
    exit 1
fi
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
# Fail closed. The temporary credential and partial cluster are inaccessible
# while stopped. Preserve the new volume for inspection on any failure.
completed=false
allocating=false
key_script=$(mktemp -- "${TMPDIR:-/tmp}/nexus-restore-keys.XXXXXXXX")
tenant_script=
handoffs=
stop_partial() {
    if [ "$allocating" = true ] && [ "$completed" != true ]; then
        compose stop db >&2 || true
    fi
    rm -f -- "$key_script" || true
    if [ -n "$handoffs" ]; then rm -f -- "$handoffs" || true; fi
    if [ -n "$tenant_script" ]; then rm -f -- "$tenant_script" || true; fi
}
trap stop_partial EXIT
trap 'exit 1' HUP INT TERM

if [ "${NEXUS_RESTORE_HANDOFF_FILE+x}" = x ]; then
    handoffs=$(mktemp -- "${TMPDIR:-/tmp}/nexus-restore-handoffs.XXXXXXXX")
    python3 -I "$here/restore-key-inventory.py" --handoffs "$NEXUS_RESTORE_HANDOFF_FILE" > "$handoffs"
fi

# Stage only validated metadata before allocating a database. Building the full
# input file first prevents a failed inventory read from becoming a partial list.
cat > "$key_script" <<'SQL'
BEGIN;
SET LOCAL search_path TO pg_catalog;
CREATE TEMP TABLE retained_keys (
    project text COLLATE "C" NOT NULL, id text COLLATE "C" PRIMARY KEY, role text COLLATE "C" NOT NULL
) ON COMMIT DROP;
COPY pg_temp.retained_keys (project, id, role) FROM STDIN;
SQL
if [ "${NEXUS_RESTORE_KEY_INVENTORY+x}" = x ]; then
    python3 -I "$here/restore-key-inventory.py" "$NEXUS_RESTORE_KEY_INVENTORY" >> "$key_script"
fi
cat >> "$key_script" <<'SQL'
\.
DO $check$
BEGIN
    IF EXISTS (
        SELECT FROM pg_temp.retained_keys r WHERE NOT EXISTS (
            SELECT FROM nexus_control.keys k WHERE k.id = r.id AND k.project = r.project AND k.role = r.role
        )
    ) THEN
        RAISE EXCEPTION 'Service key inventory contains a key absent from the snapshot or with a different project or role';
    END IF;
END;
$check$;
DELETE FROM nexus_control.keys k WHERE NOT EXISTS (
    SELECT FROM pg_temp.retained_keys r WHERE r.id = k.id AND r.project = k.project AND r.role = k.role
);
CREATE TABLE IF NOT EXISTS nexus_control.key_recovery (
    singleton boolean PRIMARY KEY CHECK (singleton),
    generation text NOT NULL CHECK (generation COLLATE "C" ~ '^[0-9a-f]{24}$')
);
REVOKE ALL ON TABLE nexus_control.key_recovery FROM PUBLIC;
INSERT INTO nexus_control.key_recovery (singleton, generation) VALUES (true, :'generation')
ON CONFLICT (singleton) DO UPDATE SET generation = EXCLUDED.generation;
COMMIT;
SQL
docker info >/dev/null
if docker volume inspect "$volume" >/dev/null 2>&1; then
    echo "Recovery volume already exists. No restore attempted." >&2
    exit 1
fi
printf 'Recovery project %s, new data volume %s\n' "$project" "$volume" >&2
allocating=true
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

# Source SMS dispatchers must already be fenced. A single cutoff on the private
# database clock bounds the hours that may have been spent since the snapshot.
sms_cutoff=$(psql_restore postgres -qAt <<'SQL'
SET search_path TO pg_catalog;
SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"');
SQL
)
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
# A handoff receipt comes from the current operator inventory outside this backup.
# Verify the recovered database while it is still isolated, before retaining any service key.
if [ -n "$handoffs" ]; then
    while read -r id generation version digest fence_id prev_gen prev_ver prev_digest prev_fence release_sha; do
        if ! echo "$project_ids" | grep -Fxq "$id"; then
            echo "Restored source does not match the supplied active handoff (missing tenant)." >&2
            exit 1
        fi
        linked=false
        if [ -n "$release_sha" ]; then linked=true; fi
        if ! matched=$(psql_restore "nx_$id" -qAt --set "gen=$generation" --set "ver=$version" --set "digest=$digest" --set "fence_id=$fence_id" \
            --set "linked=$linked" --set "prev_gen=$prev_gen" --set "prev_ver=$prev_ver" \
            --set "prev_digest=$prev_digest" --set "prev_fence=$prev_fence" --set "release_sha=$release_sha" <<'SQL'
SET search_path TO pg_catalog;
WITH revision AS (
    SELECT v.spec FROM nexus.write_fence f CROSS JOIN nexus.state s
      JOIN nexus.versions v ON v.version = s.version AND v.digest = s.digest
     WHERE f.singleton AND f.active AND f.generation = :'gen'::bigint AND f.fence_id = :'fence_id'
       AND s.singleton AND s.mode = 'production' AND s.version = :'ver'::integer AND s.digest = :'digest'
       AND f.definition_version = s.version AND f.definition_digest = s.digest
       AND jsonb_typeof(v.spec->'resources') = 'array'
)
SELECT EXISTS (SELECT FROM revision) AND NOT EXISTS (
    SELECT FROM revision, jsonb_array_elements(spec->'resources') resource
     WHERE NOT EXISTS (
         SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = 'app' AND c.relname = 'r_' || (resource->>'name') AND c.relkind IN ('r','p')
     )
) AND NOT EXISTS (
    SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE ((n.nspname = 'app' AND left(c.relname, 2) = 'r_' AND c.relkind IN ('r', 'p'))
            OR (n.nspname = 'nexus' AND c.relname = 'state'))
       AND NOT EXISTS (
           SELECT FROM pg_trigger t WHERE t.tgrelid = c.oid AND t.tgname = 'nexus_write_fence'
             AND t.tgfoid = 'nexus.reject_fenced_write()'::regprocedure
             AND t.tgenabled IN ('O','A') AND t.tgtype = 62 AND t.tgqual IS NULL AND t.tgnargs = 0
       )
) AS guards_match \gset
\if :linked
SELECT :'guards_match'::boolean AND EXISTS (
    SELECT FROM nexus.write_fence_revisions l
      JOIN nexus.receipts r ON r.digest=l.release_sha256 AND r.version=l.definition_version
      JOIN nexus.versions v ON v.version=l.previous_definition_version AND v.digest=l.previous_definition_digest
     WHERE l.generation=:'gen'::bigint AND l.fence_id=:'fence_id'
       AND l.definition_version=:'ver'::integer AND l.definition_digest=:'digest'
       AND l.previous_generation=:'prev_gen'::bigint AND l.previous_fence_id=:'prev_fence'
       AND l.previous_definition_version=:'prev_ver'::integer AND l.previous_definition_digest=:'prev_digest'
       AND l.release_sha256=:'release_sha'
);
\else
SELECT :'guards_match'::boolean;
\endif
SQL
        ) || [ "$matched" != t ]; then
            echo "Restored source does not match the supplied active handoff." >&2
            exit 1
        fi
    done < "$handoffs"
fi
# Stage one complete transaction before applying it to any registered tenant.
tenant_script=$(mktemp -- "${TMPDIR:-/tmp}/nexus-restore-tenant.XXXXXXXX")
cat > "$tenant_script" <<'SQL'
BEGIN;
SET LOCAL search_path TO pg_catalog;
TRUNCATE nexus.auth_sessions, nexus.auth_challenges, nexus.auth_oauth_state,
         nexus.auth_phone, nexus.auth_passkey_flow, nexus.auth_passkeys RESTRICT;
DO $sms$
DECLARE
    usage_table regclass := 'nexus.auth_phone_usage'::regclass;
    usage_owner name;
BEGIN
    -- The runtime reserves an integer count with INSERT ... ON CONFLICT(hour).
    -- Check the stored contract even when no SMS has ever been sent.
    IF NOT EXISTS (
        SELECT FROM pg_attribute h
          JOIN pg_attribute m ON m.attrelid = h.attrelid
          JOIN pg_index i ON i.indrelid = h.attrelid
         WHERE h.attrelid = usage_table AND h.attname = 'hour' AND h.atttypid = 'timestamptz'::regtype
           AND h.attnotnull AND m.attname = 'messages' AND m.atttypid = 'integer'::regtype AND m.attnotnull
           AND i.indisunique AND i.indisvalid AND i.indimmediate AND i.indpred IS NULL AND i.indexprs IS NULL
           AND i.indnkeyatts = 1 AND i.indkey[0] = h.attnum
    ) THEN
        RAISE EXCEPTION 'The restored project has an invalid SMS usage table';
    END IF;
    SELECT pg_get_userbyid(relowner) INTO STRICT usage_owner FROM pg_class WHERE oid = usage_table AND relkind = 'r';
    CREATE OR REPLACE FUNCTION nexus.guard_recovery_sms_hour() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
        AS $guard$
        BEGIN
            -- INSERT triggers run before ON CONFLICT, including on older cores.
            -- No returned row means the caller's normal hourly-quota response.
            IF NEW.hour <= TG_ARGV[0]::timestamptz THEN
                RETURN NULL;
            END IF;
            RETURN NEW;
        END;
        $guard$;
    EXECUTE format('ALTER FUNCTION nexus.guard_recovery_sms_hour() OWNER TO %I', usage_owner);
    REVOKE ALL ON FUNCTION nexus.guard_recovery_sms_hour() FROM PUBLIC;
END;
$sms$;
CREATE OR REPLACE TRIGGER guard_recovery_sms_hour BEFORE INSERT ON nexus.auth_phone_usage
    FOR EACH ROW EXECUTE FUNCTION nexus.guard_recovery_sms_hour(:'sms_cutoff');
SELECT NOT EXISTS (
    SELECT FROM pg_trigger WHERE tgrelid = 'nexus.auth_phone_usage'::regclass AND tgname = 'canonical_sms_hour'
) AS first_utc_install \gset
SQL
# The same migration is embedded in the runtime. It also normalizes older
# peers' inserts and protects the active UTC row from their local-hour cleanup.
cat "$here/smsquota/migration.sql" >> "$tenant_script"
cat >> "$tenant_script" <<'SQL'
\if :first_utc_install
-- The source was fenced before the shared recovery cutoff. A late tenant may
-- already be in the following UTC hour. Applying an ordinary upgrade hold at
-- its local installation time would withhold that new hour unnecessarily.
CREATE OR REPLACE TRIGGER canonical_sms_hour BEFORE INSERT OR DELETE ON nexus.auth_phone_usage
    FOR EACH ROW EXECUTE FUNCTION nexus.canonical_sms_hour();
\endif
DO $emails$
DECLARE
    source_owner name;
    runtime_role name := 'nr_' || substr(current_database(), 4);
BEGIN
    SELECT pg_get_userbyid(relowner) INTO STRICT source_owner
      FROM pg_class WHERE oid = 'nexus.auth_users'::regclass;
    IF to_regclass('nexus.auth_email_reviews') IS NULL THEN
        CREATE TABLE nexus.auth_email_reviews (
            user_id uuid PRIMARY KEY REFERENCES nexus.auth_users(id) ON DELETE CASCADE,
            email text NOT NULL UNIQUE
        );
        EXECUTE format('ALTER TABLE nexus.auth_email_reviews OWNER TO %I', source_owner);
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = runtime_role) THEN
            EXECUTE format('GRANT SELECT ON nexus.auth_email_reviews TO %I', runtime_role);
        END IF;
    END IF;

    -- A repeat restore can contain held addresses. Skip only exact matches.
    -- Either uniqueness constraint rejects conflicting evidence without merging accounts.
    INSERT INTO nexus.auth_email_reviews (user_id, email)
    SELECT u.id, u.email FROM nexus.auth_users u
    WHERE u.email IS NOT NULL AND NOT EXISTS (
        SELECT FROM nexus.auth_email_reviews h WHERE h.user_id = u.id AND h.email COLLATE "C" = u.email
    );

    -- An older core may still try to claim an address during registration or
    -- magic-link verification. Enforce reservations on identity writes too.
    CREATE OR REPLACE FUNCTION nexus.guard_recovery_email() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
        AS $guard$
        BEGIN
            IF EXISTS (SELECT FROM nexus.auth_email_reviews WHERE email = NEW.email) THEN
                RAISE EXCEPTION 'The email binding requires recovery confirmation' USING ERRCODE = '23505';
            END IF;
            RETURN NEW;
        END;
        $guard$;
    EXECUTE format('ALTER FUNCTION nexus.guard_recovery_email() OWNER TO %I', source_owner);
    REVOKE ALL ON FUNCTION nexus.guard_recovery_email() FROM PUBLIC;
    CREATE OR REPLACE TRIGGER guard_recovery_email
        BEFORE INSERT OR UPDATE OF email ON nexus.auth_users
        FOR EACH ROW WHEN (NEW.email IS NOT NULL)
        EXECUTE FUNCTION nexus.guard_recovery_email();
EXCEPTION WHEN unique_violation THEN
    RAISE EXCEPTION 'The restored accounts have conflicting email bindings';
END;
$emails$;
UPDATE nexus.auth_users SET email = NULL, password_hash = NULL, password_salt = NULL
WHERE email IS NOT NULL OR password_hash IS NOT NULL OR password_salt IS NOT NULL;
DO $roles$
DECLARE
    source_owner name;
    runtime_role name := 'nr_' || substr(current_database(), 4);
    migrator_role name := 'nm_' || substr(current_database(), 4);
BEGIN
    IF to_regclass('nexus.auth_user_roles') IS NULL THEN
        -- Only a legacy definition can predate the membership table.
        IF to_regclass('nexus.auth_role_reviews') IS NOT NULL OR NOT EXISTS (
            SELECT FROM nexus.state WHERE singleton AND jsonb_typeof(spec) = 'object'
               AND NOT (spec ? 'session_access')
        ) THEN
            RAISE EXCEPTION 'The restored project is missing its account role table';
        END IF;
        RETURN;
    END IF;
    IF to_regclass('nexus.auth_role_reviews') IS NULL THEN
        -- Older assigned-role dumps have no review table. Create it before
        -- cutover, with the same definition as internal/identity/migration.sql.
        CREATE TABLE nexus.auth_role_reviews (
            user_id uuid PRIMARY KEY REFERENCES nexus.auth_users(id) ON DELETE CASCADE,
            role text NOT NULL CHECK (role COLLATE "C" ~ '^[a-z][a-z0-9_]{0,47}$')
        );
        SELECT pg_get_userbyid(relowner) INTO STRICT source_owner
          FROM pg_class WHERE oid = 'nexus.auth_user_roles'::regclass;
        EXECUTE format('ALTER TABLE nexus.auth_role_reviews OWNER TO %I', source_owner);
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = runtime_role) THEN
            EXECUTE format('GRANT SELECT ON nexus.auth_role_reviews TO %I', runtime_role);
        END IF;
        IF EXISTS (SELECT FROM pg_roles WHERE rolname = migrator_role) THEN
            EXECUTE format('GRANT SELECT,DELETE ON nexus.auth_role_reviews TO %I', migrator_role);
        END IF;
    END IF;
    -- A live assignment in this dump supersedes an earlier pending decision.
    -- Already-pending decisions for other accounts survive repeated restores.
    WITH held AS (DELETE FROM nexus.auth_user_roles RETURNING user_id, role)
    INSERT INTO nexus.auth_role_reviews (user_id, role) SELECT user_id, role FROM held
    ON CONFLICT (user_id) DO UPDATE SET role = EXCLUDED.role;
END;
$roles$;
COMMIT;
SQL
project_count=0
# The query emits only validated 24-digit hexadecimal IDs.
for id in $project_ids; do
    psql_restore "nx_$id" -q --set "sms_cutoff=$sms_cutoff" < "$tenant_script"
    project_count=$((project_count + 1))
done
psql_restore "${NEXUS_RESTORE_CONTROL_DB:-nexus}" -q --set "generation=$suffix" < "$key_script"
psql_restore postgres -c "ALTER ROLE $NEXUS_RESTORE_USER NOLOGIN PASSWORD NULL" >/dev/null
completed=true
printf 'Invalidated restored sessions, enrolled passkeys and pending sign-ins in %s projects.\n' "$project_count"
printf 'Held verification SMS for hours starting at or before %s.\n' "$sms_cutoff"
printf 'Cleared restored passwords and held historical email addresses for identity review.\n'
printf 'Restored account role assignments require editor review before use.\n'
printf 'Snapshot project keys outside the supplied current inventory were revoked.\n'
printf 'Restored into %s. The database has no published host port.\n' "$volume"
