"""Confirm a restored account's independently verified current email on an isolated recovery host."""

import argparse
import hashlib
from pathlib import Path
import re
import subprocess
import sys

# Isolated Python does not put the command's directory on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from recover_editor import RecoveryError, database_command, output, recovery_target


def read_email_digest(source):
    data = source.read(257)
    if data.endswith(b"\r\n"):
        data = data[:-2]
    elif data.endswith(b"\n"):
        data = data[:-1]
    if (not 3 <= len(data) <= 254 or data.lower() != data or b"@" not in data
            or data.startswith(b"@") or data.endswith(b"@") or not all(33 <= c <= 126 for c in data)):
        raise RecoveryError("Provide one canonical verified email address on standard input.")
    return hashlib.sha256(data).hexdigest()


def confirm(project, project_id, user_id, source):
    generation, eligible = recovery_target(project, project_id)
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", user_id):
        raise RecoveryError("Expected a canonical lowercase account UUID.")
    digest = read_email_digest(source)
    command = database_command(project)
    event = f"identity.email_restore_confirmed {user_id} generation={generation}"

    # The client sends only validated identifiers and a digest. PostgreSQL gets
    # the actual address from its own registry. Both connections use the same
    # pinned container, Unix socket, and privileged local database role.
    result = output(command, rf"""
        DO $control$
        BEGIN
            IF NOT EXISTS ({eligible})
               OR NOT EXISTS (SELECT FROM pg_roles WHERE rolname=current_user AND rolsuper) THEN
                RAISE EXCEPTION 'Incomplete recovery or ineligible project';
            END IF;
        END;
        $control$;
\connect nx_{project_id}
        BEGIN ISOLATION LEVEL READ COMMITTED;
        SET LOCAL search_path TO pg_catalog;
        SET LOCAL lock_timeout TO '5s';
        SET LOCAL statement_timeout TO '10s';
        DO $lock$
        DECLARE candidate text;
        BEGIN
            SELECT coalesce(h.email,u.email) INTO candidate FROM nexus.auth_users u
              LEFT JOIN nexus.auth_email_reviews h ON h.user_id=u.id WHERE u.id='{user_id}';
            IF candidate IS NULL OR sha256(convert_to(candidate,'UTF8')) <> decode('{digest}','hex') THEN
                RAISE EXCEPTION 'No matching account binding';
            END IF;
            PERFORM pg_advisory_xact_lock(hashtextextended(candidate,24));
        END;
        $lock$;
        DO $confirm$
        DECLARE
            active_email text;
            held_email text;
            has_verifier boolean;
        BEGIN
            SELECT email,(password_hash IS NOT NULL OR password_salt IS NOT NULL)
              INTO STRICT active_email,has_verifier FROM nexus.auth_users WHERE id='{user_id}' FOR UPDATE;
            SELECT email INTO held_email FROM nexus.auth_email_reviews WHERE user_id='{user_id}' FOR UPDATE;
            IF held_email IS NULL AND active_email IS NOT NULL
               AND sha256(convert_to(active_email,'UTF8'))=decode('{digest}','hex')
               AND EXISTS (SELECT FROM nexus.audit WHERE event='{event}') THEN
                RETURN;
            END IF;
            IF held_email IS NULL OR active_email IS NOT NULL OR has_verifier
               OR sha256(convert_to(held_email,'UTF8')) <> decode('{digest}','hex')
               OR EXISTS (SELECT FROM nexus.auth_users WHERE email=held_email) THEN
                RAISE EXCEPTION 'Cannot confirm this account binding';
            END IF;
            DELETE FROM nexus.auth_challenges WHERE email=held_email;
            -- Release the reservation before reattaching this exact address. The
            -- restore-only database trigger also guards older API replicas.
            DELETE FROM nexus.auth_email_reviews WHERE user_id='{user_id}' AND email=held_email;
            UPDATE nexus.auth_users SET email=held_email WHERE id='{user_id}';
            INSERT INTO nexus.audit(event) VALUES ('{event}');
        END;
        $confirm$;
        COMMIT;
        SELECT 'confirmed';
    """)
    if result != "confirmed":
        raise RecoveryError("Could not confirm the restored email binding.")
    return "Confirmed the restored account email binding."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recovery_compose_project")
    parser.add_argument("project_id")
    parser.add_argument("user_uuid")
    args, extra = parser.parse_known_args()
    if extra:
        parser.error("Expected three identifiers. Supply the current email on standard input.")
    try:
        print(confirm(args.recovery_compose_project, args.project_id, args.user_uuid, sys.stdin.buffer))
    except RecoveryError as exc:
        sys.exit(str(exc))
    except (OSError, subprocess.SubprocessError):
        sys.exit("Could not finish email confirmation. Check the recovery target and retry.")
