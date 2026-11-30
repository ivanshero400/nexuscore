-- Both ordinary project migration and offline restore run this in a transaction.
LOCK TABLE nexus.auth_phone_usage IN ACCESS EXCLUSIVE MODE;

CREATE OR REPLACE FUNCTION nexus.canonical_sms_hour() RETURNS trigger
    LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
    AS $canonical$
DECLARE
    current_hour timestamptz := date_trunc('hour', clock_timestamp(), 'UTC');
BEGIN
    IF TG_OP = 'DELETE' THEN
        -- An older replica can issue DELETE with a later, local hour boundary.
        IF OLD.hour >= current_hour THEN
            RETURN NULL;
        END IF;
        RETURN OLD;
    END IF;

    -- The one-time upgrade hold is an absolute Unix hour start in seconds.
    IF TG_NARGS > 0 AND current_hour <= to_timestamp(TG_ARGV[0]::bigint) THEN
        RETURN NULL;
    END IF;
    NEW.hour := current_hour;
    RETURN NEW;
END;
$canonical$;

DO $install$
DECLARE
    install_hour timestamptz;
    hold_argument text := '';
    hold_epoch bigint;
    installed pg_catalog.pg_trigger%ROWTYPE;
    usage_owner name;
BEGIN
    SELECT pg_catalog.pg_get_userbyid(relowner) INTO STRICT usage_owner
        FROM pg_catalog.pg_class WHERE oid = 'nexus.auth_phone_usage'::regclass;
    EXECUTE pg_catalog.format('ALTER FUNCTION nexus.canonical_sms_hour() OWNER TO %I', usage_owner);
    REVOKE ALL ON FUNCTION nexus.canonical_sms_hour() FROM PUBLIC;

    -- Keep the original installation time across restarts and restores.
    SELECT * INTO installed FROM pg_catalog.pg_trigger
        WHERE tgrelid = 'nexus.auth_phone_usage'::regclass AND tgname = 'canonical_sms_hour';
    IF NOT FOUND THEN
        install_hour := pg_catalog.date_trunc('hour', pg_catalog.clock_timestamp(), 'UTC');
        -- A legacy peer may have removed another peer's overlapping ledger row.
        -- Even a sole UTC-aligned row cannot certify the remaining allowance.
        IF EXISTS (SELECT FROM nexus.auth_phone_usage WHERE hour > install_hour - interval '1 hour') THEN
            hold_argument := pg_catalog.format('%L', extract(epoch FROM install_hour)::bigint);
        END IF;
        -- PostgreSQL orders BEFORE triggers by name, so the separate recovery
        -- guard receives the canonical key before INSERT ... ON CONFLICT.
        EXECUTE pg_catalog.format('CREATE TRIGGER canonical_sms_hour BEFORE INSERT OR DELETE ON nexus.auth_phone_usage
                            FOR EACH ROW EXECUTE FUNCTION nexus.canonical_sms_hour(%s)', hold_argument);
    ELSIF installed.tgfoid <> 'nexus.canonical_sms_hour()'::regprocedure OR installed.tgtype <> 15
          OR installed.tgenabled NOT IN ('O','A') OR installed.tgqual IS NOT NULL OR installed.tgisinternal
          OR installed.tgnargs NOT IN (0,1)
          OR (installed.tgnargs = 0 AND pg_catalog.octet_length(installed.tgargs) <> 0) THEN
        RAISE EXCEPTION 'Invalid canonical SMS quota trigger on the project ledger';
    ELSIF installed.tgnargs = 1 THEN
        -- pg_trigger stores each argument as a NUL-terminated byte string.
        hold_epoch := pg_catalog.convert_from(pg_catalog.substr(installed.tgargs, 1,
                                      pg_catalog.octet_length(installed.tgargs)-1), 'UTF8')::bigint;
        IF installed.tgargs <> (pg_catalog.convert_to(hold_epoch::text,'UTF8') || pg_catalog.decode('00','hex'))
            OR hold_epoch % 3600 <> 0 THEN
            RAISE EXCEPTION 'Invalid canonical SMS quota hold on the project ledger';
        END IF;
        PERFORM pg_catalog.to_timestamp(hold_epoch); -- Reject an unrepresentable timestamp during migration.
    END IF;
END;
$install$;
