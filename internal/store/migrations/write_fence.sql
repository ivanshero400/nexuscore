-- Only an uninitialized tenant can start at generation zero. Surface damage
-- to an existing registry instead of silently opening a fenced project.
DO $registry$
BEGIN
    IF to_regclass('nexus.write_fence') IS NULL THEN
        IF to_regprocedure('nexus.reject_fenced_write()') IS NOT NULL
            OR to_regprocedure('nexus.set_write_fence_triggers(boolean)') IS NOT NULL THEN
            RAISE EXCEPTION 'Project write fence registry is missing';
        END IF;
    ELSIF NOT EXISTS (SELECT FROM nexus.write_fence WHERE singleton) THEN
        RAISE EXCEPTION 'Project write fence state is missing';
    END IF;
END;
$registry$;

CREATE TABLE IF NOT EXISTS nexus.write_fence (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    active boolean NOT NULL DEFAULT false,
    generation bigint NOT NULL DEFAULT 0 CHECK (generation >= 0),
    fence_id text NOT NULL DEFAULT '',
    definition_version integer NOT NULL DEFAULT 0,
    definition_digest text NOT NULL DEFAULT '',
    CHECK ((active AND fence_id COLLATE "C" ~ '^[0-9a-f]{32}$') OR (NOT active AND fence_id='')),
    CHECK (
        (generation = 0 AND NOT active AND definition_version = 0 AND definition_digest = '')
        OR (generation > 0 AND definition_version > 0 AND definition_digest COLLATE "C" ~ '^[0-9a-f]{64}$')
    )
);
REVOKE ALL ON TABLE nexus.write_fence FROM PUBLIC;
INSERT INTO nexus.write_fence (singleton) VALUES (true) ON CONFLICT DO NOTHING;

CREATE OR REPLACE FUNCTION nexus.reject_fenced_write() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
BEGIN
    RAISE EXCEPTION USING ERRCODE = 'NXF01', MESSAGE = 'Project business writes are fenced';
END;
$guard$;
REVOKE ALL ON FUNCTION nexus.reject_fenced_write() FROM PUBLIC;

-- Called only inside the operator's transaction holding the tenant definition
-- lock. The statement trigger works for previously deployed core versions too.
CREATE OR REPLACE FUNCTION nexus.set_write_fence_triggers(install boolean) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $ddl$
DECLARE
    target record;
BEGIN
    FOR target IN
        SELECT n.nspname, c.relname, c.oid
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE (n.nspname = 'app' AND left(c.relname, 2) = 'r_' AND c.relkind IN ('r', 'p'))
           OR (n.nspname = 'nexus' AND c.relname = 'state')
        ORDER BY n.nspname, c.relname
    LOOP
        IF install THEN
            EXECUTE format('CREATE TRIGGER nexus_write_fence BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON %I.%I FOR EACH STATEMENT EXECUTE FUNCTION nexus.reject_fenced_write()', target.nspname, target.relname);
        ELSE
            IF NOT EXISTS (
                SELECT FROM pg_trigger WHERE tgrelid = target.oid AND tgname = 'nexus_write_fence'
                    AND tgfoid = 'nexus.reject_fenced_write()'::regprocedure
            ) THEN
                RAISE EXCEPTION 'Unexpected project write fence trigger state';
            END IF;
            EXECUTE format('DROP TRIGGER nexus_write_fence ON %I.%I', target.nspname, target.relname);
        END IF;
    END LOOP;
END;
$ddl$;
REVOKE ALL ON FUNCTION nexus.set_write_fence_triggers(boolean) FROM PUBLIC;

-- Each row records one signed definition change made without reopening data
-- writes. Only the project administrator inserts rows. Release receipts are
-- inserted later in the same transaction, so check their existence at commit.
CREATE TABLE IF NOT EXISTS nexus.write_fence_revisions (
    generation bigint PRIMARY KEY,
    fence_id text NOT NULL UNIQUE CHECK (fence_id COLLATE "C" ~ '^[0-9a-f]{32}$'),
    definition_version integer NOT NULL,
    definition_digest text NOT NULL CHECK (definition_digest COLLATE "C" ~ '^[0-9a-f]{64}$'),
    previous_generation bigint NOT NULL CHECK (previous_generation >= 1),
    previous_fence_id text NOT NULL CHECK (previous_fence_id COLLATE "C" ~ '^[0-9a-f]{32}$'),
    previous_definition_version integer NOT NULL CHECK (previous_definition_version >= 1),
    previous_definition_digest text NOT NULL CHECK (previous_definition_digest COLLATE "C" ~ '^[0-9a-f]{64}$'),
    release_sha256 text NOT NULL UNIQUE CHECK (release_sha256 COLLATE "C" ~ '^[0-9a-f]{64}$')
        REFERENCES nexus.receipts(digest) DEFERRABLE INITIALLY DEFERRED,
    CHECK (generation - 1 = previous_generation AND fence_id <> previous_fence_id),
    CHECK (definition_version - 1 = previous_definition_version AND definition_digest <> previous_definition_digest)
);
REVOKE ALL ON TABLE nexus.write_fence_revisions FROM PUBLIC;
