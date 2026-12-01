"""Synchronous, dependency-free NexusCore HTTP client (Python 3.10+)."""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NexusError(Exception):
    def __init__(self, status: int, details):
        super().__init__(f"NexusCore request failed (HTTP {status})")
        self.status = status
        self.details = details


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def segment(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value):
        raise ValueError("Expected a resource, identifier or provider name")
    return value


def _user_uuid(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}", value):
        raise ValueError("Expected a project user UUID")
    return value


def _origin(value):
    parsed = urlsplit(value)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("NEXUS_URL must contain an HTTP(S) origin")
    if parsed.scheme == "http" and parsed.hostname != "localhost":
        try:
            local = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            local = False
        if not local:
            raise ValueError("Remote NexusCore connections require HTTPS")
    return value.rstrip("/")


class NexusClient:
    def __init__(self, url, project, token, timeout=15):
        self.origin = _origin(url)
        self.project = segment(project)
        if not token or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise ValueError("A project credential is required")
        self._token = token
        self._timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _NoRedirect)
        self._project_path = f"/v1/projects/{self.project}"

    @classmethod
    def from_env(cls):
        return cls(os.getenv("NEXUS_URL", "http://127.0.0.1:8080"),
                   os.environ["NEXUS_PROJECT_ID"], os.environ["NEXUS_PROJECT_KEY"])

    def _request(self, method, path, body=None, query=None, idempotency_key=None, *, binary=False, limit=4_194_304):
        url = self.origin + path + ("?" + urlencode(query) if query else "")
        headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
        data = None
        if isinstance(body, bytes):
            headers["Content-Type"] = "application/json" if path.endswith("/import") else "application/octet-stream"
            data = body
        elif body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, allow_nan=False).encode()
        if path == self._project_path + "/batch" and idempotency_key is not None:
            if not isinstance(idempotency_key, str) or not re.fullmatch(r"[!-~]{1,128}", idempotency_key):
                raise ValueError("A batch idempotency key must contain 1 to 128 visible ASCII characters")
            headers["Idempotency-Key"] = idempotency_key
        elif idempotency_key:
            headers["Idempotency-Key"] = segment(idempotency_key)
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self._timeout) as res:
                raw = res.read(limit + 1)
                if len(raw) > limit:
                    raise NexusError(502, {"code": "response_too_large"})
                return raw if binary else (json.loads(raw) if raw else None)
        except HTTPError as exc:
            with exc:
                raw = exc.read(16384)
                try:
                    details = json.loads(raw)
                except (ValueError, UnicodeError):
                    details = {"code": "upstream_error"}
                raise NexusError(exc.code, details) from None
        except (OSError, URLError, http.client.HTTPException, ValueError):
            raise NexusError(502, {"code": "invalid_upstream_response"}) from None

    def capabilities(self):
        return self._request("GET", "/v1/capabilities")

    def instructions(self, provider):
        return self._request("GET", f"/v1/integrations/{segment(provider)}/instructions")

    def schema(self, resource=None):
        return self._request("GET", self._project_path + "/schema", query={"resource": segment(resource)} if resource else None)

    def change_schema(self, base_version, spec, *, plan=True):
        path = "/schema/plan" if plan else "/schema"
        return self._request("POST", self._project_path + path, {"base_version": base_version, "spec": spec})

    def freeze(self):
        return self._request("POST", self._project_path + "/freeze", {})

    def write_fence(self):
        """Read this project's active write fence state and generation as an editor."""
        return self._request("GET", self._project_path + "/write-fence")

    def write_fence_continuity(self):
        """Read the current guarded release's transition receipt with editor authority."""
        raw = self._request("GET", self._project_path + "/write-fence/continuity", binary=True, limit=65536)

        def unique_fields(pairs):
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise ValueError("Repeated transition receipt field")
            return obj

        try:
            receipt = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
            counters = ("generation", "definition_version", "previous_generation", "previous_definition_version")
            ids = ("fence_id", "previous_fence_id")
            hashes = ("definition_digest", "previous_definition_digest", "release_sha256")
            if (not isinstance(receipt, dict) or receipt.keys() != {"project_id", *counters, *ids, *hashes}
                    or receipt["project_id"] != self.project
                    or not all(type(receipt[k]) is int and 1 <= receipt[k] < 1 << 63 for k in counters)
                    or not all(isinstance(receipt[k], str) and re.fullmatch("[0-9a-f]{32}", receipt[k]) for k in ids)
                    or not all(isinstance(receipt[k], str) and re.fullmatch("[0-9a-f]{64}", receipt[k]) for k in hashes)
                    or receipt["generation"] != receipt["previous_generation"] + 1
                    or receipt["definition_version"] != receipt["previous_definition_version"] + 1
                    or receipt["fence_id"] == receipt["previous_fence_id"]
                    or receipt["definition_digest"] == receipt["previous_definition_digest"]):
                raise ValueError("Invalid transition receipt")
            return receipt
        except (ValueError, RecursionError):
            raise NexusError(502, {"code": "invalid_upstream_response"}) from None

    def set_write_fence(self, expected_generation, active, definition_version, definition_digest, fence_id=None):
        """Change project write admission at the specified generation and frozen revision."""
        if type(expected_generation) is not int or not 0 <= expected_generation < 1 << 63:
            raise ValueError("Expected a nonnegative signed 64-bit write fence generation")
        if type(active) is not bool:
            raise ValueError("Expected a boolean write fence state")
        if type(definition_version) is not int or not 1 <= definition_version < 1 << 63:
            raise ValueError("Expected a positive signed 64-bit definition version")
        if not isinstance(definition_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", definition_digest):
            raise ValueError("Expected a lowercase SHA-256 definition digest")
        body = {
            "expected_generation": expected_generation, "active": active, "definition_version": definition_version,
            "definition_digest": definition_digest,
        }
        if active:
            if fence_id is not None:
                raise ValueError("The source assigns the fence ID at acquisition")
        elif isinstance(fence_id, str) and re.fullmatch(r"[0-9a-f]{32}", fence_id):
            body["fence_id"] = fence_id
        else:
            raise ValueError("Releasing a write fence requires its 32-digit lowercase hexadecimal ID")
        return self._request("PUT", self._project_path + "/write-fence", body)

    def records(self, resource, *, record_id=None, method="GET", data=None, query=None, idempotency_key=None):
        path = self._project_path + "/data/" + segment(resource)
        if record_id is not None:
            path += "/" + segment(record_id)
        if method not in ("GET", "POST", "PATCH", "DELETE"):
            raise ValueError("Unsupported record operation")
        if (method == "POST" and record_id is not None) or (method in ("PATCH", "DELETE") and not record_id):
            raise ValueError("Record operation has an invalid target")
        return self._request(method, path, data, query, idempotency_key)

    def openapi(self):
        return self._request("GET", self._project_path + "/openapi")

    def audit(self):
        return self._request("GET", self._project_path + "/audit")

    def keys(self):
        return self._request("GET", self._project_path + "/keys")

    def issue_key(self, role):
        return self._request("POST", self._project_path + "/keys", {"role": role})

    def revoke_key(self, key_id):
        return self._request("DELETE", self._project_path + "/keys/" + segment(key_id))

    def _account_role_path(self, user_id):
        return f"{self._project_path}/users/{_user_uuid(user_id)}/role"

    def list_role_reviews(self, limit=None, after=None):
        query = {}
        if limit is not None:
            if type(limit) is not int or not 1 <= limit <= 100:
                raise ValueError("Expected a page limit from 1 to 100")
            query["limit"] = limit
        if after is not None:
            query["after"] = _user_uuid(after)
        return self._request("GET", self._project_path + "/role-reviews", query=query)

    def get_account_role(self, user_id):
        return self._request("GET", self._account_role_path(user_id))

    def set_account_role(self, user_id, role):
        return self._request("PUT", self._account_role_path(user_id), {"role": role})

    def revoke_account_role(self, user_id):
        return self._request("DELETE", self._account_role_path(user_id))

    def versions(self):
        return self._request("GET", self._project_path + "/versions")

    def operation(self, name, data, idempotency_key):
        return self._request("POST", self._project_path + "/operations/" + segment(name), data, idempotency_key=idempotency_key)

    def integration(self, provider, operation, data, idempotency_key):
        path = self._project_path + "/integrations/" + segment(provider) + "/" + segment(operation)
        return self._request("POST", path, data, idempotency_key=idempotency_key)

    def guide(self, topic="index"):
        return self._request("GET", "/v1/guides/" + segment(topic))

    def metrics(self):
        return self._request("GET", self._project_path + "/metrics")

    def identity_instructions(self, method):
        return self._request("GET", self._project_path + "/auth/instructions", query={"method":segment(method)})

    def providers(self):
        return self._request("GET", self._project_path + "/auth/providers")

    def batch(self, operations, *, idempotency_key=None):
        # A stored receipt can fill 8 MiB. The JSON encoder appends one newline.
        limit = (8 << 20) + 1 if idempotency_key is not None else 4 << 20
        return self._request("POST", self._project_path + "/batch", {"operations": operations},
                             idempotency_key=idempotency_key, limit=limit)

    def function(self, name, args):
        return self._request("POST", self._project_path + "/functions/" + segment(name), {"args": args})

    def files(self):
        return self._request("GET", self._project_path + "/files")

    def upload(self, name, content: bytes):
        if not isinstance(content, bytes) or not 0 < len(content) <= 1 << 20:
            raise ValueError("Upload 1 byte to 1 MiB of binary content")
        return self._request("POST", self._project_path + "/files", content, {"name": name})

    def download(self, file_id):
        return self._request("GET", self._project_path + "/files/" + segment(file_id), binary=True, limit=1 << 20)

    def delete_file(self, file_id):
        return self._request("DELETE", self._project_path + "/files/" + segment(file_id))

    def enqueue(self, channel, payload, idempotency_key, *, delay_seconds=0):
        return self._request("POST", self._project_path + "/jobs", {"channel": channel, "payload": payload, "delay_seconds": delay_seconds}, idempotency_key=idempotency_key)

    def job(self, job_id):
        return self._request("GET", self._project_path + "/jobs/" + segment(job_id))

    def claim(self, channel):
        return self._request("POST", self._project_path + "/jobs/claim", {"channel": channel})

    def finish_job(self, job_id, channel, lease, *, success):
        action = "ack" if success else "fail"
        return self._request("POST", self._project_path + "/jobs/" + segment(job_id) + "/" + action, {"channel": channel, "lease": lease})

    def catalog_snapshot(self, resource, *, fence_generation=None, fence_id=None):
        path = self._project_path + "/catalog/" + segment(resource) + "/snapshot"
        if fence_generation is None and fence_id is None:
            return self._request("GET", path, binary=True, limit=8 << 20)
        if type(fence_generation) is not int or not 1 <= fence_generation < 1 << 63:
            raise ValueError("Expected a positive signed 64-bit write fence generation")
        if not isinstance(fence_id, str) or not re.fullmatch(r"[0-9a-f]{32}", fence_id):
            raise ValueError("Expected a 32-digit lowercase hexadecimal write fence ID")
        return self._request("GET", path, query={"fence_generation": fence_generation, "fence_id": fence_id},
                             binary=True, limit=8 << 20)

    def export_archive(self):
        return self._request("GET", self._project_path + "/export", binary=True, limit=32 << 20)

    def import_archive(self, archive: bytes):
        if not isinstance(archive, bytes) or not 0 < len(archive) <= 32 << 20:
            raise ValueError("Provide a portable JSON archive up to 32 MiB")
        return self._request("POST", self._project_path + "/import", archive)

    def events(self, resource, after=None):
        """Yield invalidation IDs from one server stream; reconnect with the last ID."""
        query = {"resource": segment(resource)}
        if after is not None:
            if type(after) is not int or after < 0:
                raise ValueError("Use a non-negative event ID")
            query["after"] = after
        url = self.origin + self._project_path + "/events?" + urlencode(query)
        req = Request(url, headers={"Authorization": "Bearer " + self._token, "Accept": "text/event-stream"})
        try:
            with self._opener.open(req, timeout=max(self._timeout, 20)) as res:
                if res.headers.get_content_type() != "text/event-stream":
                    raise NexusError(502, {"code":"invalid_event_stream"})
                event, sequence = "", None
                while line := res.readline(1025):
                    if len(line) > 1024:
                        raise NexusError(502, {"code":"invalid_event_frame"})
                    value = line.decode().strip()
                    if value.startswith("id:"):
                        sequence = int(value[3:].strip())
                    elif value.startswith("event:"):
                        event = value[6:].strip()
                    elif not value:
                        if event == "changed" and sequence is not None:
                            yield sequence
                        event, sequence = "", None
        except HTTPError as exc:
            with exc:
                raise NexusError(exc.code, {"code":"event_stream_unavailable"}) from None
        except (ValueError, OSError, URLError, http.client.HTTPException):
            raise NexusError(502, {"code":"invalid_event_stream"}) from None
