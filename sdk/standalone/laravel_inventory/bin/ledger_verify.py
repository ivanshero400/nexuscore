"""Validate release identity, ownership and the conservation of each inventory item's stock."""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat


NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
PROJECT = re.compile(r"[0-9a-f]{24}")
DIGEST = re.compile(r"[0-9a-f]{64}")
FENCE_ID = re.compile(r"[0-9a-f]{32}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._~-]{1,128}")
PROFILE_FIELDS = ("operation", "quantity_input", "item_input", "take_step", "insert_step", "stock_resource", "stock_field")
MANIFEST_FIELDS = {"format", "project_id", "definition_version", "definition_digest", "scopes",
                   "dataset_id", "seed_sha256", *PROFILE_FIELDS}
CAPTURE_BINDINGS = ("project_id", "definition_version", "definition_digest", "dataset_id", "seed_sha256")
ACQUISITION_FIELDS = ("generation", "fence_id", "definition_version", "definition_digest")
MAX_INT = (1 << 63) - 1
# Source snapshots allow eight scopes of at most 2,000 UUIDs each, with no other payload.
MAX_SEED_BYTES = 64 << 20

HISTORY_SQL = """
CREATE TABLE inventory_migrations (
    sequence INTEGER PRIMARY KEY CHECK(sequence > 0),
    source_dataset TEXT NOT NULL UNIQUE CHECK(length(source_dataset) = 64),
    target_dataset TEXT NOT NULL UNIQUE CHECK(length(target_dataset) = 64 AND target_dataset <> source_dataset),
    source_release_sha256 TEXT NOT NULL CHECK(length(source_release_sha256) = 64),
    target_release_sha256 TEXT NOT NULL CHECK(length(target_release_sha256) = 64),
    backup_sha256 TEXT NOT NULL CHECK(length(backup_sha256) = 64)
)
"""


@dataclass(frozen=True)
class Release:
    root: Path
    manifest: dict
    handoff: dict | None
    opening: tuple[tuple[str, str, int], ...]

    @property
    def seed(self) -> Path:
        return self.root / "seed.sqlite"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def bounded_int(value, minimum=1):
    return type(value) is int and minimum <= value <= MAX_INT


def read_file(path, limit):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o022,
                "Use trusted regular release files protected from other writers.")
        require(info.st_size <= limit, "Release file exceeds the supported size.")
        data = stream.read(limit + 1)
        require(len(data) == info.st_size, "Release file changed while being read.")
        return data


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, "Repeated JSON property in release metadata.")
        obj[key] = value
    return obj


def read_metadata(path):
    doc = json.loads(read_file(path, 65536).decode("utf-8"), object_pairs_hook=unique_object)
    require(isinstance(doc, dict), "Expected a release metadata object.")
    return doc


def validate_manifest(m):
    require(m.keys() == MANIFEST_FIELDS and m["format"] == "nexuscore.laravel-inventory.v1",
            "Unsupported inventory manifest format.")
    require(matches(m["project_id"], PROJECT) and bounded_int(m["definition_version"])
            and all(matches(m[k], DIGEST) for k in ("dataset_id", "seed_sha256", "definition_digest")),
            "Invalid project, definition or dataset identity.")
    require(all(matches(m[k], NAME) for k in PROFILE_FIELDS) and m["item_input"] != m["quantity_input"]
            and m["take_step"] != m["insert_step"], "Invalid reservation operation contract.")
    scopes = m["scopes"]
    require(isinstance(scopes, list) and 1 <= len(scopes) <= 8 and all(matches(s, NAME) for s in scopes)
            and len(set(scopes)) == len(scopes), "Invalid inventory scopes.")


def validate_handoff(capture):
    """Check a trusted export's receipt before using it as a source or target."""
    require(isinstance(capture, dict), "Expected a handoff receipt object.")
    version = capture.get("format")
    require(version in ("nexuscore.inventory-handoff.v1", "nexuscore.inventory-handoff.v2"),
            "Unknown inventory handoff format.")
    fields = {"format", *CAPTURE_BINDINGS, "generation", "fence_id"}
    if version == "nexuscore.inventory-handoff.v2":
        fields.add("continuity")
    require(capture.keys() == fields and matches(capture["project_id"], PROJECT)
            and bounded_int(capture["definition_version"]) and bounded_int(capture["generation"])
            and matches(capture["fence_id"], FENCE_ID)
            and all(matches(capture[k], DIGEST) for k in ("definition_digest", "dataset_id", "seed_sha256")),
            "Handoff receipt must match its release manifest.")
    if "continuity" in fields:
        validate_continuity(capture["continuity"], capture)


def validate_continuity(link, target):
    previous_fields = {"previous_" + key for key in ACQUISITION_FIELDS}
    require(isinstance(link, dict) and link.keys() == {"project_id", *ACQUISITION_FIELDS, *previous_fields, "release_sha256"},
            "Incomplete or unknown continuity receipt.")
    # Validate the numeric fields separately. JSON true and floating-point 1.0
    # compare equal to the integer 1 in Python.
    require(all(bounded_int(link[k]) for k in ("generation", "previous_generation"))
            and all(type(link[k]) is int and 1 <= link[k] < 1 << 31
                    for k in ("definition_version", "previous_definition_version"))
            and all(link[k] == target[k] for k in ("project_id", *ACQUISITION_FIELDS)),
            "Continuity receipt does not identify this acquisition.")
    require(link["generation"] == link["previous_generation"] + 1
            and link["definition_version"] == link["previous_definition_version"] + 1
            and matches(link["previous_fence_id"], FENCE_ID) and link["previous_fence_id"] != link["fence_id"]
            and matches(link["previous_definition_digest"], DIGEST)
            and link["previous_definition_digest"] != link["definition_digest"]
            and matches(link["release_sha256"], DIGEST), "Invalid signed release transition.")


def read_capture(root, manifest):
    try:
        capture = read_metadata(root / "handoff.json")
    except FileNotFoundError:
        return None
    validate_handoff(capture)
    require(all(capture[k] == manifest[k] for k in CAPTURE_BINDINGS),
            "Handoff receipt does not match its release manifest.")
    return capture


def schema_objects(db, limit):
    # Schema text includes column declarations, constraints, collations and index definitions.
    # ANALYZE can legitimately add engine-owned planner statistics without changing the ledger.
    rows = db.execute("SELECT type,name,tbl_name,sql FROM main.sqlite_schema ORDER BY type,name LIMIT ?", (limit,))
    stats = {"sqlite_stat1": "CREATE TABLE sqlite_stat1(tbl,idx,stat)",
             "sqlite_stat4": "CREATE TABLE sqlite_stat4(tbl,idx,neq,nlt,ndlt,sample)"}
    return tuple(tuple(row) for row in rows if not (row[0] == "table" and row[1] == row[2]
                 and row[1] in stats and row[3] == stats[row[1]]))


@cache
def expected_schema(version):
    with closing(sqlite3.connect(":memory:")) as template:
        template.executescript(Path(__file__).with_name("inventory-schema-v1.sql").read_text(encoding="utf-8"))
        if version == 2:
            template.execute("ALTER TABLE receipts RENAME TO inventory_receipts_v2")
            template.execute(HISTORY_SQL)
        return schema_objects(template, -1)


def check_database(db):
    version = db.execute("PRAGMA main.user_version").fetchone()[0]
    require(version in (0, 2), "Unsupported inventory storage version.")
    expected = expected_schema(version)
    require(schema_objects(db, len(expected) + 3) == expected, "Unexpected inventory tables, constraints or other schema objects.")
    require(db.execute("PRAGMA main.integrity_check(1)").fetchone()[0] == "ok", "SQLite ledger integrity check failed.")
    require(db.execute("PRAGMA main.foreign_key_check").fetchone() is None, "Inventory foreign key check failed.")
    return version


def dataset_id(db):
    rows = db.execute("SELECT dataset_id FROM main.meta LIMIT 2").fetchall()
    require(len(rows) == 1 and matches(rows[0][0], DIGEST), "Invalid ledger dataset identity.")
    return rows[0][0]


def load_release(directory):
    root = Path(directory).absolute()
    require(root.resolve(strict=True) == root and root.is_dir(), "Use a canonical release directory.")
    manifest = read_metadata(root / "manifest.json")
    validate_manifest(manifest)
    handoff = read_capture(root, manifest)
    seed = read_file(root / "seed.sqlite", MAX_SEED_BYTES)
    require(hashlib.sha256(seed).hexdigest() == manifest["seed_sha256"], "Opening seed checksum mismatch.")
    with closing(sqlite3.connect(":memory:")) as db:
        # Inspect exactly the bytes that matched the manifest, even if the directory is later replaced.
        db.deserialize(seed)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        require(check_database(db) == 0 and dataset_id(db) == manifest["dataset_id"], "Seed database identity mismatch.")
        require(db.execute("SELECT 1 FROM reservations LIMIT 1").fetchone() is None
                and db.execute("SELECT 1 FROM receipts LIMIT 1").fetchone() is None, "Opening seed contains sales.")
        per_scope = Counter()
        opening = []
        for item, scope, units in db.execute("SELECT id,scope,units FROM inventory ORDER BY id"):
            require(matches(item, UUID) and scope in manifest["scopes"] and bounded_int(units, minimum=0),
                    "Invalid item, seller scope or stock in opening seed.")
            per_scope[scope] += 1
            require(per_scope[scope] <= 2000, "Opening seed exceeds the supported scoped snapshot limit.")
            opening.append((item, scope, units))
    return Release(root, manifest, handoff, tuple(opening))


def release_sha256(release):
    encoded = json.dumps({"manifest": release.manifest, "handoff": release.handoff},
                         sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def check_guarded_pair(source, target):
    """Match two validated captures to one native acquisition or its direct signed successor."""
    require(source is not None and target is not None and source["project_id"] == target["project_id"],
            "Guarded releases require the same project and two handoff receipts.")
    if all(source[k] == target[k] for k in ACQUISITION_FIELDS):
        if "continuity" in source and "continuity" in target:
            require(source["continuity"] == target["continuity"], "Conflicting history for the same source acquisition.")
        return
    link = target.get("continuity")
    require(link is not None and all(source[k] == link["previous_" + k] for k in ACQUISITION_FIELDS),
            "Guarded releases require the same source acquisition or its direct signed successor.")


def check_compatibility(source, target):
    old, new = source.manifest, target.manifest
    require(old["dataset_id"] != new["dataset_id"], "The target requires a distinctly exported dataset.")
    require(old["project_id"] == new["project_id"] and all(old[k] == new[k] for k in PROFILE_FIELDS),
            "Project or reservation operation differs between releases.")
    require(new["definition_version"] >= old["definition_version"], "Refusing a definition downgrade.")
    if new["definition_version"] == old["definition_version"]:
        require(new["definition_digest"] == old["definition_digest"], "Conflicting definition at the same version.")
    if source.handoff is not None or target.handoff is not None:
        check_guarded_pair(source.handoff, target.handoff)
    require(set(new["scopes"]) == set(old["scopes"]) and source.opening == target.opening,
            "Seller scopes, item identifiers or opening balances changed.")


def check_history(db, release):
    history = db.execute("SELECT sequence,source_dataset,target_dataset,source_release_sha256,"
                         "target_release_sha256,backup_sha256 FROM main.inventory_migrations ORDER BY sequence")
    initial = previous_dataset = previous_release = None
    for index, row in enumerate(history, start=1):
        sequence, source, target, old_hash, new_hash, backup_hash = row
        require(sequence == index and all(matches(v, DIGEST) for v in (source, target, old_hash, new_hash, backup_hash)),
                "Invalid migration history entry.")
        if index == 1:
            initial = source
        else:
            require(source == previous_dataset and old_hash == previous_release, "Discontinuous migration history.")
        # A UNIQUE target prevents later repeats. The first source can never be a target either.
        require(target != initial and target != source and old_hash != new_hash, "Repeated dataset in migration history.")
        previous_dataset, previous_release = target, new_hash
    require(previous_dataset == release.manifest["dataset_id"] and previous_release == release_sha256(release),
            "Migration history does not identify this release.")


def verify_ledger(db, release):
    """Inspect one caller-held transaction. Keep memory proportional to the bounded opening inventory."""
    version = check_database(db)
    identity = dataset_id(db)
    require(identity == release.manifest["dataset_id"], "Ledger belongs to a different dataset.")
    if version == 2:
        check_history(db, release)
    receipts = "inventory_receipts_v2" if version == 2 else "receipts"
    available = {item: opening for item, _scope, opening in release.opening}
    saved = db.execute(f"""SELECT r.id,r.item_id,r.quantity,r.principal,r.scope,k.idempotency_key
        FROM main.reservations r LEFT JOIN main.{receipts} k ON k.reservation_id=r.id""")
    count = 0
    for sale, item, quantity, principal, scope, key in saved:
        require(matches(sale, UUID) and item in available and bounded_int(quantity) and matches(principal, NAME)
                and scope in release.manifest["scopes"] and matches(key, IDEMPOTENCY_KEY),
                "Invalid reservation or missing matching receipt.")
        available[item] -= quantity
        require(available[item] >= 0, "Reservations exceed an item's opening stock.")
        count += 1
    # Foreign keys bind the receipt's item, scope, principal and quantity to the reservation.
    # The unique reservation_id and the left join above require exactly one receipt for each sale.
    inventory = db.execute("SELECT id,scope,units FROM main.inventory ORDER BY id")
    for item, scope, _opening in release.opening:
        row = inventory.fetchone()
        require(row is not None and tuple(row) == (item, scope, available[item]) and type(row[2]) is int,
                "Current inventory differs from opening stock minus recorded sales.")
    require(inventory.fetchone() is None, "Current inventory contains an item outside the source dataset.")
    return {"storage_version": 2 if version == 2 else 1, "dataset_id": identity, "items": len(release.opening),
            "reservations": count, "receipts": count, "scopes": len(release.manifest["scopes"])}
