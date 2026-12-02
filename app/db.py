"""SQLite storage layer: schema, connections, transactions.

The database holds two copies of settlement rows:

* ``ledger_old``  -- old warehouse, the source of truth until a lake copy of a
  sequence range has been verified and published.
* ``ledger_lake`` -- serving copy delivered by the lakehouse, grouped by batch.

Rows are keyed by (business date, store, sequence number) and amounts are
integer cents.  Business data is never routed through floats.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

SCHEMA_VERSION = "2"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS store_days (
    biz_date   TEXT NOT NULL,
    store_code TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('closed', 'open')),
    PRIMARY KEY (biz_date, store_code)
);

CREATE TABLE IF NOT EXISTS ledger_old (
    biz_date     TEXT    NOT NULL,
    store_code   TEXT    NOT NULL,
    seq_no       INTEGER NOT NULL,
    amount_cents INTEGER NOT NULL,
    PRIMARY KEY (biz_date, store_code, seq_no)
);

CREATE INDEX IF NOT EXISTS idx_old_page
    ON ledger_old (biz_date, store_code, seq_no);

CREATE TABLE IF NOT EXISTS ledger_lake (
    biz_date     TEXT    NOT NULL,
    store_code   TEXT    NOT NULL,
    seq_no       INTEGER NOT NULL,
    amount_cents INTEGER NOT NULL,
    batch_id     INTEGER NOT NULL REFERENCES batches(id),
    PRIMARY KEY (biz_date, store_code, seq_no)
);

CREATE INDEX IF NOT EXISTS idx_lake_batch ON ledger_lake (batch_id);

CREATE TABLE IF NOT EXISTS batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    biz_date      TEXT    NOT NULL,
    store_code    TEXT    NOT NULL,
    start_seq     INTEGER NOT NULL CHECK (start_seq > 0),
    end_seq       INTEGER NOT NULL CHECK (end_seq >= start_seq),
    state         TEXT    NOT NULL CHECK (
                      state IN ('pending', 'verified', 'mismatch', 'published', 'cleaned')
                  ),
    old_rows      INTEGER,
    old_sum_cents INTEGER,
    lake_rows     INTEGER,
    lake_sum_cents INTEGER,
    first_mismatch TEXT,
    reason        TEXT,
    created_at    TEXT    NOT NULL,
    published_at  TEXT,
    cleaned_at    TEXT
);

CREATE INDEX IF NOT EXISTS idx_batches_range
    ON batches (biz_date, store_code, start_seq, end_seq);
CREATE INDEX IF NOT EXISTS idx_batches_state ON batches (state);

-- Bank receipt reconciliation ------------------------------------------------
-- A bank batch is delivered by bank batch number plus a revision number.
-- Every revision is retained, including rejected ones.  Only one revision of a
-- bank batch is 'effective' at a time; a higher valid revision supersedes it
-- atomically and may reassign or release the store-days the old revision held.
CREATE TABLE IF NOT EXISTS receipt_batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_batch_no TEXT    NOT NULL,
    revision      INTEGER NOT NULL CHECK (revision > 0),
    status        TEXT    NOT NULL CHECK (
                      status IN ('effective', 'superseded', 'rejected')
                  ),
    reject_reason TEXT,
    created_at    TEXT    NOT NULL,
    effective_at  TEXT,
    superseded_at TEXT
);

-- Not a UNIQUE index: a rejected revision may be re-submitted under the same
-- number; revision ordering is enforced by the service layer.
CREATE INDEX IF NOT EXISTS idx_receipt_batches_no
    ON receipt_batches (bank_batch_no, revision);

CREATE TABLE IF NOT EXISTS receipts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id      INTEGER NOT NULL REFERENCES receipt_batches(id),
    receipt_no    TEXT    NOT NULL,
    -- No CHECK here: rejected submissions are retained verbatim; the service
    -- layer enforces amount_cents > 0 for a batch to become effective.
    -- No UNIQUE on (batch_id, receipt_no): a batch with duplicate receipt
    -- numbers is rejected by the service layer but retained verbatim.
    amount_cents  INTEGER NOT NULL,
    net_sum_cents INTEGER
);

CREATE INDEX IF NOT EXISTS idx_receipts_batch ON receipts (batch_id);

-- Every store-day listed on a receipt, at every submitted revision (including
-- rejected and superseded ones), so the audit trail is never rewritten.  No
-- UNIQUE constraint: a submission that lists a store-day twice is rejected by
-- the service layer but still retained verbatim here.
CREATE TABLE IF NOT EXISTS receipt_settlements (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id       INTEGER NOT NULL REFERENCES receipts(id),
    batch_id         INTEGER NOT NULL REFERENCES receipt_batches(id),
    biz_date         TEXT    NOT NULL,
    store_code       TEXT    NOT NULL,
    net_cents        INTEGER
);

CREATE INDEX IF NOT EXISTS idx_rs_receipt ON receipt_settlements (receipt_id);
CREATE INDEX IF NOT EXISTS idx_rs_batch
    ON receipt_settlements (batch_id);
CREATE INDEX IF NOT EXISTS idx_rs_day
    ON receipt_settlements (biz_date, store_code);

-- The single source of truth for "which store-day is currently written off by
-- which effective receipt".  The primary key enforces at the storage layer
-- that a store-day appears at most once across ALL effective receipts.
CREATE TABLE IF NOT EXISTS receipt_active_links (
    biz_date        TEXT    NOT NULL,
    store_code      TEXT    NOT NULL,
    batch_id        INTEGER NOT NULL REFERENCES receipt_batches(id),
    receipt_id      INTEGER NOT NULL REFERENCES receipts(id),
    receipt_no      TEXT    NOT NULL,
    bank_batch_no   TEXT    NOT NULL,
    net_cents       INTEGER NOT NULL,
    linked_at       TEXT    NOT NULL,
    PRIMARY KEY (biz_date, store_code)
);

CREATE INDEX IF NOT EXISTS idx_active_receipt ON receipt_active_links (receipt_id);
CREATE INDEX IF NOT EXISTS idx_active_batch ON receipt_active_links (batch_id);
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


_INITIALIZED: set[str] = set()


def init_db(db_path: str) -> None:
    """Create the schema once per process.

    WAL is a persistent database property, so it is part of this one-time
    initialisation rather than being reset on every connection.
    """
    if db_path in _INITIALIZED:
        return
    conn = connect(db_path)
    try:
        # WAL lets readers keep a stable snapshot while a migration/cleanup
        # transaction commits, which is what makes cursor continuation safe.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        # Upsert: fresh databases insert the version, pre-existing volumes
        # (e.g. a v1 database with the reconciliation tables added by the
        # CREATE TABLE IF NOT EXISTS statements above) get bumped.
        conn.execute(
            """
            INSERT INTO meta(key, value) VALUES ('schema_version', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (SCHEMA_VERSION,),
        )
    finally:
        conn.close()
    _INITIALIZED.add(db_path)


@contextmanager
def read_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A single snapshot covering both warehouse reads of one page."""
    conn.execute("BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
