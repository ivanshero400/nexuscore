CREATE TABLE meta (
    dataset_id TEXT NOT NULL PRIMARY KEY CHECK(length(dataset_id) = 64)
) WITHOUT ROWID;

CREATE TABLE inventory (
    id TEXT NOT NULL PRIMARY KEY,
    scope TEXT NOT NULL,
    units INTEGER NOT NULL CHECK(typeof(units) = 'integer' AND units >= 0),
    UNIQUE(id, scope)
) WITHOUT ROWID;

CREATE TABLE reservations (
    id TEXT NOT NULL PRIMARY KEY,
    item_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK(typeof(quantity) = 'integer' AND quantity > 0),
    principal TEXT NOT NULL,
    scope TEXT NOT NULL,
    FOREIGN KEY(item_id, scope) REFERENCES inventory(id, scope),
    UNIQUE(id, item_id, quantity, principal, scope)
) WITHOUT ROWID;

CREATE TABLE receipts (
    principal TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    scope TEXT NOT NULL,
    item_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK(typeof(quantity) = 'integer' AND quantity > 0),
    reservation_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY(principal, idempotency_key),
    FOREIGN KEY(reservation_id, item_id, quantity, principal, scope)
        REFERENCES reservations(id, item_id, quantity, principal, scope)
) WITHOUT ROWID;
