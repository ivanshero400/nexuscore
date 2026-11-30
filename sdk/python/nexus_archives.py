"""Private host-side transfer files, addressed by opaque archive IDs."""
import os
from pathlib import Path
import re
import secrets
import stat


def directory():
    config = os.getenv("NEXUS_ARCHIVE_DIR")
    if not config:
        raise ValueError("Configure an absolute, private NEXUS_ARCHIVE_DIR on this host")
    path = Path(config)
    if not path.is_absolute():
        raise ValueError("NEXUS_ARCHIVE_DIR must be absolute")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    mode = os.fstat(fd)
    if mode.st_uid != os.getuid() or stat.S_IMODE(mode.st_mode) != 0o700:
        os.close(fd)
        raise ValueError("Use a private archive directory owned by the current process user (0700)")
    return fd


def save(client):
    dirfd = directory()
    try:
        data = client.export_archive()
        archive_id = secrets.token_hex(16)
        filename = archive_id + ".json"
        fd = os.open(filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dirfd)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            os.unlink(filename, dir_fd=dirfd)
            raise
        return {"archive_id": archive_id, "bytes": len(data), "filename": filename}
    finally:
        os.close(dirfd)


def restore(client, archive_id):
    if not isinstance(archive_id, str) or not re.fullmatch("[a-f0-9]{32}", archive_id):
        raise ValueError("Invalid archive ID")
    dirfd = directory()
    try:
        fd = os.open(archive_id + ".json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= 32 << 20:
                raise ValueError("Expected a private regular project archive (0600), up to 32 MiB")
            return client.import_archive(f.read((32 << 20) + 1))
    finally:
        os.close(dirfd)
