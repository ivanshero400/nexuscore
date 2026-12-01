"""Publish and verify private SQLite rollback snapshots for an inventory migration."""
from contextlib import closing
import ctypes
import errno
import hashlib
from itertools import zip_longest
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import sys
import time


SIDECARS = ("-journal", "-wal", "-shm")
STAGING = ".inventory-migration-"


def _private_parent(path):
    parent = path.parent
    if not path.is_absolute() or parent.resolve(strict=True) != parent:
        raise ValueError("Use a canonical absolute database or backup path.")
    info = parent.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("Use a private state directory with mode 0700.")
    return info


def _regular(info, backup):
    mode = stat.S_IMODE(info.st_mode)
    expected = 0o400 if backup else 0o600
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or mode != expected:
        raise ValueError("Expected a singly linked 0600 live database or 0400 rollback snapshot.")


def _check_names(path, releases):
    if (not path.name or any(ord(c) < 32 or ord(c) == 127 for c in str(path))
            or path.name.startswith((STAGING, ".inventory-init-")) or path.name.endswith(SIDECARS)
            or any(path.is_relative_to(Path(r).resolve(strict=True)) for r in releases)):
        raise ValueError("Use a data filename outside the releases, separate from SQLite and migration work files.")
    _private_parent(path)


def _sidecars(path, backup):
    for suffix in SIDECARS:
        try:
            info = path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        if (backup or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_nlink > 1):
            raise ValueError("Unexpected SQLite sidecar or sidecar permissions.")


def validate_paths(database: Path, backup: Path, releases: tuple[Path, ...]) -> None:
    """Validate operator paths without opening a DB or creating a rollback file."""
    if database == backup:
        raise ValueError("Use separate paths for the active ledger and rollback snapshot.")
    for path, is_backup in ((database, False), (backup, True)):
        _check_names(path, releases)
        _sidecars(path, is_backup)
        try:
            info = path.lstat()
        except FileNotFoundError:
            if is_backup:
                continue
            raise
        _regular(info, is_backup)


def verify_live_identity(database: Path, expected: os.stat_result) -> None:
    _private_parent(database)
    now = database.lstat()
    _regular(now, False)
    _sidecars(database, False)
    if not os.path.samestat(now, expected) or now.st_uid != expected.st_uid:
        raise ValueError("The live ledger path changed during migration.")


def _revision(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _sealed_digest(path, *, sync=False):
    _private_parent(path)
    _sidecars(path, True)
    info = path.lstat()
    _regular(info, True)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if _revision(os.fstat(stream.fileno())) != _revision(info):
            raise ValueError("The rollback snapshot changed before verification.")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if sync:
            os.fsync(stream.fileno())
        if _revision(os.fstat(stream.fileno())) != _revision(info):
            raise ValueError("The rollback snapshot changed during verification.")
    if _revision(path.lstat()) != _revision(info):
        raise ValueError("The rollback snapshot was replaced.")
    return digest


def verify_published_backup(backup: Path, expected_sha256: str) -> None:
    if _sealed_digest(backup) != expected_sha256:
        raise ValueError("The rollback snapshot differs from the committed migration receipt.")


def _readonly(path, *, sealed):
    query = "?mode=ro&immutable=1" if sealed else "?mode=ro"
    conn = sqlite3.connect(path.as_uri() + query, uri=True, timeout=5, isolation_level=None)
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1 << 20)
    conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    conn.execute("PRAGMA trusted_schema=OFF")
    conn.execute("PRAGMA query_only=ON")
    return conn


def _same_contents(left, right):
    # Physical page layout and counters can differ after maintenance. Compare
    # the verified main schema first, then rows in primary-key order using bounded memory.
    schema = "SELECT type,name,tbl_name,sql FROM main.sqlite_schema ORDER BY type,name"
    objects = left.execute(schema).fetchall()
    if objects != right.execute(schema).fetchmany(len(objects) + 1):
        return False
    for pragma in ("user_version", "application_id", "encoding"):
        if left.execute("PRAGMA main." + pragma).fetchone() != right.execute("PRAGMA main." + pragma).fetchone():
            return False
    if right.execute("PRAGMA main.integrity_check(1)").fetchone() != ("ok",):
        return False
    if right.execute("PRAGMA main.foreign_key_check").fetchone() is not None:
        return False
    for kind, name, _, _ in objects:
        if kind != "table":
            continue
        table = '"' + name.replace('"', '""') + '"'
        columns = left.execute("PRAGMA main.table_info(" + table + ")").fetchall()
        pk = sorted((c[5], c[0] + 1) for c in columns if c[5])
        if not pk:
            return False
        query = "SELECT * FROM main." + table + " ORDER BY " + ",".join(str(pos) for _, pos in pk)
        for a, b in zip_longest(left.execute(query), right.execute(query)):
            if a != b or any(type(x) is not type(y) for x, y in zip(a, b)):
                return False
    return True


def check_existing_backup(db: sqlite3.Connection, backup: Path) -> None:
    """Check a preexisting snapshot against the caller's pinned main DB without writing."""
    _private_parent(backup)
    _sidecars(backup, True)
    try:
        info = backup.lstat()
    except FileNotFoundError:
        return
    _regular(info, True)
    with closing(_readonly(backup, sealed=True)) as previous:
        if not _same_contents(db, previous):
            raise ValueError("Rollback path already contains different data. Choose a new backup path.")
    if _revision(backup.lstat()) != _revision(info):
        raise ValueError("The existing rollback file changed during comparison.")


def _publish(dirfd, temp, dest):
    # link/unlink would briefly create a two-link backup if the operator were
    # killed between syscalls. Publish the completed inode with no replacement.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(dirfd, os.fsencode(temp), dirfd, os.fsencode(dest), 1)  # RENAME_NOREPLACE
    elif sys.platform == "darwin" and hasattr(libc, "renameatx_np"):
        result = libc.renameatx_np(dirfd, os.fsencode(temp), dirfd, os.fsencode(dest), 4)  # RENAME_EXCL
    else:
        raise ValueError("This filesystem platform cannot publish an exclusive rollback snapshot.")
    if result != 0:
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError("A file was published at the rollback path.")
        raise OSError(code, os.strerror(code))


def _copy(database, temp):
    busy_since = None

    def progress(status, _remaining, _total):
        nonlocal busy_since
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            if busy_since is None:
                busy_since = time.monotonic()
            if time.monotonic() - busy_since >= 5:
                raise ValueError("The live ledger remained busy while taking its rollback snapshot.")
        else:
            busy_since = None

    with closing(_readonly(database, sealed=False)) as reader:
        with closing(sqlite3.connect(temp.as_uri() + "?mode=rw", uri=True, timeout=5)) as dest:
            dest.execute("PRAGMA trusted_schema=OFF")
            reader.backup(dest, pages=512, progress=progress, sleep=0.05)
            # A WAL source may set the destination's journal mode in its header.
            # The published rollback is a single database with no WAL dependency.
            if dest.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ValueError("Could not checkpoint the rollback snapshot.")


def snapshot(database: Path, backup: Path, releases: tuple[Path, ...], live_identity: os.stat_result) -> str:
    """Return the durable rollback SHA-256. The caller holds BEGIN IMMEDIATE on database."""
    validate_paths(database, backup, releases)
    verify_live_identity(database, live_identity)
    parent = backup.parent
    dirfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        expected_dir = os.fstat(dirfd)
        if not os.path.samestat(expected_dir, _private_parent(backup)):
            raise ValueError("The rollback directory was replaced.")
        temp = parent / (STAGING + secrets.token_hex(16))
        fd = os.open(temp.name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=dirfd)
        try:
            _copy(database, temp)
            verify_live_identity(database, live_identity)
            if not os.path.samestat(os.fstat(fd), temp.lstat()):
                raise ValueError("The temporary rollback path was replaced.")
            os.fchmod(fd, 0o400)
            os.fsync(fd)
            digest = _sealed_digest(temp)
            try:
                _publish(dirfd, temp.name, backup.name)
            except FileExistsError:
                previous = _sealed_digest(backup)
                if previous != digest:
                    with closing(_readonly(temp, sealed=True)) as checked:
                        check_existing_backup(checked, backup)
                if _sealed_digest(backup, sync=True) != previous:
                    raise ValueError("The previous rollback file changed during comparison.")
                digest = previous
            else:
                published = backup.lstat()
                _regular(published, True)
                _sidecars(backup, True)
                if not os.path.samestat(published, os.fstat(fd)):
                    raise ValueError("The published rollback file was replaced.")
            os.fsync(dirfd)
            if not os.path.samestat(expected_dir, _private_parent(backup)):
                raise ValueError("The rollback directory changed during publication.")
            return digest
        finally:
            try:
                remainder = os.stat(temp.name, dir_fd=dirfd, follow_symlinks=False)
                if os.path.samestat(os.fstat(fd), remainder):
                    os.unlink(temp.name, dir_fd=dirfd)
            except FileNotFoundError:
                pass
            finally:
                os.close(fd)
    finally:
        os.close(dirfd)
