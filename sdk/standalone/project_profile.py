"""Coverage and executable contract for a fresh role-scoped Laravel CRUD deployment."""
import re

from export_flask import ExportError
from inventory_profile import NAME, RESERVED_FIELDS

TYPES = {"text": "text", "string": "text", "int": "integer", "bigint": "integer",
         "integer": "integer", "boolean": "boolean", "bool": "boolean", "uuid": "uuid"}
METHODS = ("GET", "POST", "PATCH", "DELETE")
MODULES = ("workflows", "functions", "schedules", "triggers")
SYSTEM_FIELDS = RESERVED_FIELDS | {"rowid", "oid", "_rowid_"}
MAX_INT = 2**63 - 1


def pointer(parent, key):
    return parent + "/" + str(key).replace("~", "~0").replace("/", "~1")


def name(value):
    return isinstance(value, str) and NAME.fullmatch(value) is not None


def matches_type(value, kind):
    if kind == "text":
        return isinstance(value, str) and "\0" not in value and not re.search(r"[\ud800-\udfff]", value)
    if kind == "integer":
        return type(value) is int and -MAX_INT-1 <= value <= MAX_INT
    return kind == "boolean" and type(value) is bool


class Inspection:
    def __init__(self):
        self.issues = []
        self.inventory = {k: [] for k in ("resources", "fields", "references", "policies", "grants", *MODULES, "integrations")}
        self.resources = {}
        self.policies = {}
        self.references = {}

    def issue(self, path, code, message):
        self.issues.append({"path": path, "code": code, "message": message})

    def object(self, value, path, allowed):
        if not isinstance(value, dict):
            self.issue(path, "invalid_shape", "Expected a JSON object.")
            return False
        for key in sorted(value.keys() - allowed):
            self.issue(pointer(path, key), "unsupported_member", "This member has no implementation in the target.")
        return True

    def entries(self, obj, key, path, limit, minimum=0):
        value = obj.get(key)
        if not isinstance(value, list) or not minimum <= len(value) <= limit:
            self.issue(pointer(path, key), "invalid_list", f"Expected a list with {minimum} to {limit} entries.")
            return []
        return value

    def add_named(self, value, path, seen, forbidden=()):
        if not name(value) or value in forbidden or value in seen:
            self.issue(path, "invalid_name", "Expected a unique supported lowercase identifier.")
            return False
        return True

    def resource(self, res, path):
        self.inventory["resources"].append(path)
        if not self.object(res, path, {"name", "fields"}):
            return
        fields = {}
        if self.add_named(res.get("name"), path + "/name", self.resources):
            self.resources[res["name"]] = {"fields": fields}
        for i, field in enumerate(self.entries(res, "fields", path, 128, 1)):
            fp = f"{path}/fields/{i}"
            self.inventory["fields"].append(fp)
            if not self.object(field, fp, {"name", "type", "private", "required", "references"}):
                continue
            n, kind = field.get("name"), field.get("type")
            valid_name = self.add_named(n, fp + "/name", fields, SYSTEM_FIELDS)
            kind = TYPES.get(kind) if isinstance(kind, str) else None
            if kind is None:
                self.issue(fp + "/type", "unsupported_type", "Use text, integer, boolean or a UUID resource reference.")
            definition = {"type": kind, "private": field.get("private", False), "required": field.get("required", False)}
            if "references" in field:
                ref_path = fp + "/references"
                self.inventory["references"].append(ref_path)
                if kind != "uuid":
                    self.issue(ref_path, "invalid_reference", "A resource reference requires a UUID field.")
                elif not name(field["references"]):
                    self.issue(ref_path, "invalid_reference", "Expected the name of a declared resource.")
                else:
                    definition["references"] = field["references"]
                    self.references[ref_path] = field["references"]
            elif kind == "uuid":
                self.issue(fp + "/type", "unsupported_uuid_without_reference", "UUID fields must reference a declared resource.")
            for flag in ("required", "private"):
                if type(field.get(flag, False)) is not bool:
                    self.issue(fp + "/" + flag, "invalid_flag", "Expected a boolean field flag.")
            if valid_name:
                fields[n] = definition

    def grants(self, policies, path):
        if not isinstance(policies, dict) or not 1 <= len(policies) <= 64:
            self.issue(path, "invalid_policies", "Expected one to 64 named service roles.")
            return
        for role, grants in sorted(policies.items()):
            rp = pointer(path, role)
            self.inventory["policies"].append(rp)
            if not name(role) or not isinstance(grants, dict):
                self.issue(rp, "invalid_role", "Expected a role identifier with an object of resource grants.")
                continue
            self.policies[role] = {}
            for resource, grant in sorted(grants.items()):
                gp = pointer(rp, resource)
                self.inventory["grants"].append(gp)
                fields = self.resources.get(resource, {}).get("fields", {})
                if resource not in self.resources:
                    self.issue(gp, "unknown_resource", "The grant must refer to a declared resource.")
                if not self.object(grant, gp, {"methods", "fields", "match"}):
                    continue
                methods = self.entries(grant, "methods", gp, 4, 1)
                visible = self.entries(grant, "fields", gp, 128)
                for i, m in enumerate(methods):
                    if m not in METHODS or m in methods[:i]:
                        self.issue(f"{gp}/methods/{i}", "invalid_method", "Expected a distinct CRUD method.")
                for i, n in enumerate(visible):
                    if not name(n) or n not in fields or fields[n]["private"] or n in visible[:i]:
                        self.issue(f"{gp}/fields/{i}", "invalid_grant_field", "Expected a distinct declared public field.")
                match = grant.get("match", {})
                if not isinstance(match, dict) or len(match) > 16:
                    self.issue(gp + "/match", "invalid_match", "Expected up to 16 fixed predicates.")
                    continue
                for n, v in sorted(match.items()):
                    if n in fields and fields[n]["type"] == "uuid":
                        self.issue(pointer(gp + "/match", n), "unsupported_uuid_match",
                                   "Fixed UUID predicates cannot be exported to a fresh database.")
                    elif n not in fields or not matches_type(v, fields[n]["type"]):
                        self.issue(pointer(gp + "/match", n), "invalid_match", "Use a non-null literal matching the field type.")
                self.policies[role][resource] = {"methods": list(methods), "fields": list(visible), "match": dict(match)}

    def inspect(self, schema, project_id):
        if not self.object(schema, "", {"spec", "mode", "version", "digest", "release_target", "project_id", "id"}):
            return
        if schema.get("mode") != "production":
            self.issue("/mode", "project_not_frozen", "Export requires a frozen project definition.")
        if type(schema.get("version")) is not int or not 1 <= schema["version"] <= MAX_INT:
            self.issue("/version", "invalid_version", "Expected a positive definition version.")
        if not isinstance(schema.get("digest"), str) or not re.fullmatch(r"[0-9a-f]{64}", schema["digest"]):
            self.issue("/digest", "invalid_digest", "Expected a native SHA-256 definition digest.")
        if not isinstance(project_id, str) or not re.fullmatch(r"[0-9a-f]{24}", project_id):
            self.issue("/project_id", "invalid_project", "Expected the selected native project identity.")
        for key in ("id", "project_id"):
            if key in schema and schema[key] != project_id:
                self.issue("/" + key, "project_mismatch", "The definition belongs to another project.")
        if schema.get("release_target", "production") not in ("production", "staging"):
            self.issue("/release_target", "invalid_target", "Expected a staging or production release target.")
        spec = schema.get("spec")
        if not self.object(spec, "/spec", {"resources", "policies", *MODULES, "integrations"}):
            return
        for module in (*MODULES, "integrations"):
            if module not in spec:
                continue
            path = pointer("/spec", module)
            value = spec[module]
            if not isinstance(value, dict) or module == "integrations" and not value:
                self.issue(path, "unsupported_module", "This module has no target implementation.")
            if isinstance(value, dict):
                for member in sorted(value):
                    item = pointer(path, member)
                    self.inventory[module].append(item)
                    self.issue(item, "unsupported_module", "This definition item has no target implementation.")
        for i, res in enumerate(self.entries(spec, "resources", "/spec", 128, 1)):
            self.resource(res, f"/spec/resources/{i}")
        for path, target in self.references.items():
            if target not in self.resources:
                self.issue(path, "unknown_reference", "The referenced resource is missing from the definition.")
        self.grants(spec.get("policies"), "/spec/policies")


def preflight(schema, project_id):
    """Return JSON-safe coverage for the entire definition without emitting target files."""
    scan = Inspection()
    scan.inspect(schema, project_id)
    return {"format": "nexuscore.laravel-project-preflight.v1", "supported": not scan.issues,
            "counts": {k: len(v) for k, v in scan.inventory.items()}, "inventory": scan.inventory,
            "issues": sorted(scan.issues, key=lambda issue: (issue["path"], issue["code"])),
            "scope": "Frozen definition and named service-role CRUD on a fresh database. Existing rows, accounts, "
                     "credentials, files and integrations configured outside the definition are outside this export."}


def compile_profile(schema, project_id):
    """Produce runtime metadata only when every part of the frozen definition passes."""
    scan = Inspection()
    scan.inspect(schema, project_id)
    if scan.issues:
        issue = scan.issues[0]
        raise ExportError(f"{issue['code']} at {issue['path']}: {issue['message']}")
    return {"resources": scan.resources, "policies": scan.policies}
