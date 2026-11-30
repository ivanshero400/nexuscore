"""Prove decryption of restored project secrets using local Stripe webhook authentication."""

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import secrets
import time


CREDENTIAL = "STRIPE_WEBHOOK_SECRET"


@dataclass(repr=False)
class Tenant:
    id: str
    editor: str
    deploy: str
    reader: str
    signing_key: str
    revision: int

    @property
    def path(self):
        return "/v1/projects/" + self.id


@dataclass(repr=False)
class VaultEventsState:
    tenants: tuple
    previous_key: str
    metadata: tuple = ()

    @property
    def project_ids(self):
        return tuple(tenant.id for tenant in self.tenants)

    def assert_no_plaintext(self, raw):
        for value in (self.previous_key, *(tenant.signing_key for tenant in self.tenants)):
            # PostgreSQL bytea dumps can spell the original bytes in hex.
            key = value.encode("ascii")
            if any(form in raw for form in (key, key.hex().encode("ascii"), base64.b64encode(key))):
                raise AssertionError("A synthetic vault value appeared in metadata, a response or the backup")


def _tenant(api, project, revision):
    path = "/v1/projects/" + project["id"]
    reader = api.call("POST", path + "/keys", project["key"], {"role":"reader"})["key"]
    return Tenant(project["id"], project["key"], project["deploy_key"], reader,
                  "whsec_" + secrets.token_hex(32), revision)


def _metadata(state, row, revision):
    state.assert_no_plaintext(json.dumps(row).encode())
    if (not isinstance(row, dict) or set(row) != {"name", "revision", "updated_at"}
            or row["name"] != CREDENTIAL or row["revision"] != revision
            or not isinstance(row["updated_at"], str) or not row["updated_at"]):
        raise AssertionError("Vault metadata did not match its public name, revision and timestamp contract")


def _put(api, state, tenant, value, revision):
    row = api.call("PUT", tenant.path + "/secrets/" + CREDENTIAL, tenant.deploy, {"value":value})
    _metadata(state, row, revision)
    return row


def _event(api, state, target, signing_key, *, accepted, age_seconds=0):
    event = {"id":"evt_" + secrets.token_hex(12), "type":"customer.created", "livemode":False,
             "data":{"object":{"id":"cus_" + secrets.token_hex(8)}}}
    payload = json.dumps(event, separators=(",", ":")).encode("utf-8")
    stamp = str(int(time.time()) - age_seconds)
    digest = hmac.new(signing_key.encode("ascii"), stamp.encode("ascii") + b"." + payload, hashlib.sha256)
    headers = {"Stripe-Signature": f"t={stamp},v1={digest.hexdigest()}"}
    status, raw = api.raw("POST", target.path + "/payment-webhooks/stripe",
                          data=payload, content_type="application/json", headers=headers)
    state.assert_no_plaintext(raw)
    expected = 200 if accepted else 400
    if status != expected:
        raise AssertionError(f"Local Stripe authentication returned HTTP {status}; expected {expected}")
    try:
        response = json.loads(raw)
    except (ValueError, UnicodeError) as err:
        raise AssertionError("Unexpected response encoding from Stripe authentication") from err
    if accepted:
        if response != {"status":"ignored"}:
            raise AssertionError("Authenticated out-of-scope event did not return ignored")
    else:
        if not isinstance(response, dict) or set(response) != {"error"}:
            raise AssertionError("Invalid signature did not receive a structured error")
        error = response["error"]
        if (not isinstance(error, dict) or set(error) != {"code", "message"}
                or error["code"] != "invalid_provider_event" or not isinstance(error["message"], str)
                or not error["message"]):
            raise AssertionError("Invalid signature received an unexpected authentication error")


def prepare_vault_events(api, admin, project):
    """Seed, rotate and verify two independent tenants; return private in-memory recovery state."""
    other = api.call("POST", "/v1/projects", admin, {"name":"Recovery vault second tenant"})
    first, second = _tenant(api, project, 2), _tenant(api, other, 1)
    state = VaultEventsState((first, second), "whsec_" + secrets.token_hex(32))
    _put(api, state, first, state.previous_key, 1)
    second_metadata = _put(api, state, second, second.signing_key, 1)
    _event(api, state, first, state.previous_key, accepted=True)
    _event(api, state, first, first.signing_key, accepted=False)
    first_metadata = _put(api, state, first, first.signing_key, 2)
    state.metadata = (first_metadata, second_metadata)
    verify_vault_events(api, state)
    return state


def verify_vault_events(api, state):
    """Use current keys only for accepted signatures; return a shareable summary without secrets."""
    first, second = state.tenants
    for tenant, other, saved in ((first, second, state.metadata[0]), (second, first, state.metadata[1])):
        url = tenant.path + "/secrets"
        rows = api.call("GET", url, tenant.deploy)
        state.assert_no_plaintext(json.dumps(rows).encode())
        if not isinstance(rows, list) or len(rows) != 1:
            raise AssertionError("Deploy credential did not see exactly its own vault entry")
        _metadata(state, rows[0], tenant.revision)
        if rows[0] != saved:
            raise AssertionError("Vault metadata changed across verification")
        for unprivileged in (tenant.editor, tenant.reader, other.deploy):
            denied = api.call("GET", url, unprivileged, expected=403)
            state.assert_no_plaintext(json.dumps(denied).encode())
        _event(api, state, tenant, tenant.signing_key, accepted=True)
        _event(api, state, tenant, other.signing_key, accepted=False)
        _event(api, state, tenant, tenant.signing_key, accepted=False, age_seconds=600)
    _event(api, state, first, state.previous_key, accepted=False)
    return {
        "tenant_count": 2,
        "credential_name": CREDENTIAL,
        "revisions": [first.revision, second.revision],
        "local_verified_ignored_events": 2,
        "cross_tenant_signature_rejections": 2,
        "rotated_key_signature_rejections": 1,
        "expired_signature_rejections": 2,
        "metadata_access_denials": 6,
    }
