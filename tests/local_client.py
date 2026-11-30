"""Small HTTP client for the local acceptance and capacity tools."""

import http.client
import ipaddress
import json
import os
import secrets
from urllib.parse import quote, urlencode, urlsplit


def local_address(base):
    url = urlsplit(base)
    if url.scheme != "http" or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("Use a plain loopback HTTP origin, e.g. http://127.0.0.1:8080")
    host = url.hostname
    if host != "localhost" and not ipaddress.ip_address(host).is_loopback:
        raise ValueError("Capacity and acceptance tools are limited to loopback")
    return host, url.port or 80


class Api:
    def __init__(self, base, token=None):
        self.host, self.port = local_address(base)
        self.token = token
        self.connection = None

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def raw(self, method, path, body=None, headers=None):
        status, content, _ = self.raw_with_headers(method, path, body, headers)
        return status, content

    def raw_with_headers(self, method, path, body=None, headers=None):
        if self.connection is None:
            self.connection = http.client.HTTPConnection(self.host, self.port, timeout=10)
        request_headers = {"Accept": "application/json"}
        if self.token:
            request_headers["Authorization"] = f"Bearer {self.token}"
        if headers:
            request_headers.update(headers)
        payload = None
        if body is not None:
            payload = json.dumps(body, separators=(",", ":")).encode()
            request_headers["Content-Type"] = "application/json"
        try:
            self.connection.request(method, path, body=payload, headers=request_headers)
            response = self.connection.getresponse()
            return response.status, response.read(), response.headers
        except (OSError, http.client.HTTPException):
            self.close()
            raise

    def call(self, method, path, body=None, *, expect=(200, 201, 202, 204), headers=None):
        status, content = self.raw(method, path, body, headers)
        if status not in expect:
            # Response bodies can contain credentials. Print only a structured code when available.
            try:
                err = json.loads(content).get("error", {})
                code = err.get("code", "unknown") if isinstance(err, dict) else "unknown"
            except (ValueError, AttributeError):
                code = "unknown"
            raise AssertionError(f"{method} {path} returned {status} ({code}), expected {expect}")
        return json.loads(content) if content else None


class Project:
    def __init__(self, base, root_key, label):
        root = Api(base, root_key)
        try:
            project = root.call("POST", "/v1/projects", {"name": f"{label}-{secrets.token_hex(4)}"})
        finally:
            root.close()
        self.base = base
        self.path = "/v1/projects/" + quote(project["id"], safe="")
        self.editor = Api(base, project["key"])
        self.deploy = Api(base, project["deploy_key"])

    def provision(self, spec):
        schema = self.editor.call("GET", self.path + "/schema")
        change = {"base_version": schema["version"], "spec": spec}
        self.editor.call("POST", self.path + "/schema/plan", change)
        self.editor.call("POST", self.path + "/schema", change)
        active = self.editor.call("GET", self.path + "/schema")
        if active["version"] <= schema["version"]:
            raise AssertionError("Applying the definition did not advance the schema version")
        return active["version"]

    def issue(self, role):
        key = self.editor.call("POST", self.path + "/keys", {"role": role})["key"]
        return Api(self.base, key)

    def data(self, resource, record=None, **params):
        path = self.path + "/data/" + quote(resource, safe="")
        if record is not None:
            path += "/" + quote(str(record), safe="")
        return path + ("?" + urlencode(params) if params else "")


def admin_key():
    token = os.getenv("NEXUS_ADMIN_TOKEN")
    if not token:
        raise SystemExit("Set NEXUS_ADMIN_TOKEN to the root credential of a disposable local instance")
    return token
