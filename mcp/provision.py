"""Explicit local-only credential sink for the separately enabled provisioning session."""
import json
import os
from pathlib import Path
import secrets
import stat

from nexuscore import NexusClient, NexusError


class Provisioner:
    def __init__(self):
        self.transport = NexusClient(os.getenv("NEXUS_URL", "http://127.0.0.1:8080"), "provisioning", os.environ["NEXUS_ADMIN_TOKEN"])
        self.directory = Path(os.environ["NEXUS_CREDENTIALS_DIR"])
        if not self.directory.is_absolute():
            raise ValueError("NEXUS_CREDENTIALS_DIR must be absolute")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.dirfd = os.open(self.directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(self.dirfd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            os.close(self.dirfd)
            raise ValueError("Use a private credentials directory owned by the current user (0700)")

    def list_projects(self):
        return [{field: p.get(field) for field in ("id", "name", "status")}
                for p in self.transport._request("GET", "/v1/projects")]

    def create_project(self, name):
        if not isinstance(name, str) or not name.strip() or len(name.encode()) > 120:
            raise ValueError("Provide a project name up to 120 UTF-8 bytes")
        filename = "project-" + secrets.token_hex(12) + ".json"
        fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.dirfd)
        project = None
        try:
            with os.fdopen(fd, "w") as dest:
                project = self.transport._request("POST", "/v1/projects", {"name": name})
                json.dump(project, dest)
                dest.flush()
                os.fsync(dest.fileno())
            os.fsync(self.dirfd)
        except (OSError, NexusError):
            if project is not None:
                try:
                    self.transport._request("PATCH", "/v1/projects/" + project["id"], {"status": "archived"})
                except NexusError:
                    raise NexusError(500, {"code": "provisioning_recovery_required", "project": project["id"]}) from None
            os.unlink(filename, dir_fd=self.dirfd)
            raise
        return {"id": project["id"], "name": project["name"], "credential_file": str(self.directory / filename)}
