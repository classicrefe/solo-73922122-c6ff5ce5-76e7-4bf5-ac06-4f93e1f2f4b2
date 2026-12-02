"""SQLite persistence layer for repair work orders.

The service runs inside a single container with one worker, so a process-wide
lock plus ``BEGIN IMMEDIATE`` is enough to serialise state transitions.  The
database file lives on a mounted volume (``/data`` in Docker Compose) so that
progress survives restarts.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

DB_PATH = os.environ.get("REPAIR_DB_PATH", "/data/repair.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    piece_code TEXT NOT NULL,
    status TEXT NOT NULL,
    machine_stopped INTEGER NOT NULL DEFAULT 0,
    remaining_threadings INTEGER NOT NULL,
    initial_threadings INTEGER NOT NULL,
    max_needles_per_pass INTEGER NOT NULL,
    current_plan_version INTEGER NOT NULL,
    stop_notice TEXT,
    initial_interval_count INTEGER NOT NULL,
    initial_broken_needles INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segments (
    order_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    name TEXT NOT NULL,
    length INTEGER NOT NULL,
    lock_needles TEXT,
    initial_intervals TEXT NOT NULL,
    intervals TEXT NOT NULL,
    PRIMARY KEY (order_id, seq)
);

CREATE TABLE IF NOT EXISTS plans (
    order_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    feasible INTEGER NOT NULL,
    reason TEXT,
    notice TEXT,
    total_good INTEGER,
    pass_count INTEGER NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    closed_at TEXT,
    PRIMARY KEY (order_id, version)
);

CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    pass_seq INTEGER NOT NULL,
    pass_payload TEXT NOT NULL,
    request_id TEXT,
    threading_consumed INTEGER NOT NULL,
    remaining_after INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    reported_at TEXT,
    report_request_id TEXT,
    report_completed INTEGER,
    receipt TEXT,
    UNIQUE (order_id, request_id)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Per-order legacy-data recovery marker.  Orders created by the current code
-- get a ``clean`` row at creation; databases written by the buggy cross-segment
-- build have no row, so the first read reconciles the accounts once and records
-- the outcome here (restart never re-runs the recovery re-plan).
CREATE TABLE IF NOT EXISTS order_recovery (
    order_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,              -- clean | recovered | held | failed
    open_claim_id INTEGER,             -- held: the old unreported claim to settle first
    staged_version INTEGER,            -- reserved for a pre-staged recovery list
    activated_version INTEGER,         -- plan version switched to after recovery
    detail TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_claims_order ON claims(order_id);
CREATE INDEX IF NOT EXISTS idx_events_order ON events(order_id);
CREATE INDEX IF NOT EXISTS idx_recovery_status ON order_recovery(status);
"""


_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def init_db(path: str | None = None) -> None:
    """Open the database (creating the directory/file if needed) and migrate."""

    global _conn, DB_PATH
    if path:
        DB_PATH = path
    directory = os.path.dirname(DB_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
        _conn.executescript(_SCHEMA)
        _conn.commit()


def _connection() -> sqlite3.Connection:
    if _conn is None:
        init_db()
    assert _conn is not None
    return _conn


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """Serialised read-write transaction."""

    with _lock:
        conn = _connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            conn.rollback()
            raise
        else:
            conn.commit()


@contextmanager
def reader() -> Iterator[sqlite3.Connection]:
    with _lock:
        yield _connection()


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def loads(value):
    return json.loads(value) if value is not None else None
