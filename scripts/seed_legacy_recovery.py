#!/usr/bin/env python3
"""Seed a *legacy* SQLite database with the cross-segment overlap corruption.

The first release of the repair service struck a completed pass's covered
needle ranges against **every** segment.  When two cut segments used the same
needle numbers (numbering is per segment), finishing one segment erased the
other segment's pending positions and could close the order early.

This script writes the kind of rows the old build left behind, using only the
original tables/columns (no ``order_recovery`` marker), so the fixed service
opens the file directly and performs the one-shot recovery on first read::

    # Docker Compose stack is running and the volume is mounted at /data:
    docker compose exec repair python scripts/seed_legacy_recovery.py
    # or against a local file:
    python3 scripts/seed_legacy_recovery.py --db /tmp/run/legacy.db

It is idempotent: re-running replaces the seeded legacy orders.  The pytest
suite imports ``seed_legacy_db`` from this module to build the same fixtures.

Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

OPEN_ORDER_ID = "legacy-overlap-open-0001"
FINISHED_ORDER_ID = "legacy-overlap-finished-0002"
OTHER_HINT = "LEGACY-OVERLAP"

# Schema as shipped by the buggy first release (no order_recovery table).
OLD_SCHEMA = """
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
CREATE INDEX IF NOT EXISTS idx_claims_order ON claims(order_id);
CREATE INDEX IF NOT EXISTS idx_events_order ON events(order_id);
"""


def _now(offset_seconds: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
            ).isoformat(timespec="seconds")


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _pass_snapshot(seq: int, segment: str, start: int, end: int,
                   covered: list[list[int]], good: int) -> dict:
    return {
        "seq": seq,
        "segment": segment,
        "start": start,
        "end": end,
        "needles_sewn": end - start + 1,
        "broken_needles": sum(b - a + 1 for a, b in covered),
        "good_needles_resewn": good,
        "covered_broken_intervals": covered,
    }


def _plan_payload(passes: list[dict]) -> str:
    return _dumps({
        "feasible": True,
        "reason": None,
        "notice": None,
        "total_good": sum(p["good"] for p in passes),
        "pass_count": len(passes),
        "passes": passes,
    })


def _seed_open_scenario(con: sqlite3.Connection, t0: str) -> None:
    """Open legacy order with one completed corrupting claim and one open claim.

    S1 and S2 both have a broken interval [5,8].  The old buggy report of
    claim 1 (S1) erased [5,8] from S2 as well, leaving S2 with only [25,27]
    in ``segments.intervals``.  Claim 2 (S2's [4,9] pass covering [5,8]) is
    still unreported -- the required "恢复后报完旧领段" situation.
    """

    t1, t2, t3 = _now(60), _now(120), _now(180)
    oid = OPEN_ORDER_ID
    con.execute(
        """INSERT INTO orders (id, piece_code, status, machine_stopped,
               remaining_threadings, initial_threadings, max_needles_per_pass,
               current_plan_version, stop_notice, initial_interval_count,
               initial_broken_needles, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (oid, "LEGACY-OVERLAP-OPEN", "claimed", 0, 3, 5, 100, 1, None, 3, 11, t0, t3),
    )
    con.executemany(
        """INSERT INTO segments (order_id, seq, name, length, lock_needles,
               initial_intervals, intervals) VALUES (?,?,?,?,?,?,?)""",
        [
            (oid, 1, "S1", 30, None, _dumps([[5, 8]]), _dumps([])),
            (oid, 2, "S2", 30, None,
             _dumps([[5, 8], [25, 27]]), _dumps([[25, 27]])),
        ],
    )
    plan_passes = [
        {"segment": "S1", "start": 4, "end": 9, "covered": [[5, 8]],
         "good": 2, "status": "repaired"},
        {"segment": "S2", "start": 4, "end": 9, "covered": [[5, 8]],
         "good": 2, "status": "claimed"},
        {"segment": "S2", "start": 24, "end": 28, "covered": [[25, 27]],
         "good": 2, "status": "pending"},
    ]
    con.execute(
        """INSERT INTO plans (order_id, version, feasible, reason, notice,
               total_good, pass_count, payload, created_at, closed_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (oid, 1, 1, None, None, 6, 3, _plan_payload(plan_passes), t0, None),
    )
    receipt1 = {
        "claim_id": 1,
        "completed": True,
        "plan_version": 1,
        "pass_seq": 1,
        "struck_off_intervals": [[5, 8]],
        "breaks_kept": False,
        "remaining_threadings": 4,
        "order_status": "running",
        "machine_stopped": False,
        "stop_notice": None,
        "replanned": None,
        "reused": False,
    }
    con.execute(
        """INSERT INTO claims (id, order_id, plan_version, pass_seq, pass_payload,
               request_id, threading_consumed, remaining_after, created_at,
               reported_at, report_request_id, report_completed, receipt)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (1, oid, 1, 1,
         _dumps(_pass_snapshot(1, "S1", 4, 9, [[5, 8]], 2)),
         None, 1, 4, t1, t2, None, 1, _dumps(receipt1)),
    )
    con.execute(
        """INSERT INTO claims (id, order_id, plan_version, pass_seq, pass_payload,
               request_id, threading_consumed, remaining_after, created_at,
               reported_at, report_request_id, report_completed, receipt)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (2, oid, 1, 2,
         _dumps(_pass_snapshot(2, "S2", 4, 9, [[5, 8]], 2)),
         None, 1, 3, t3, None, None, None, None),
    )
    con.executemany(
        "INSERT INTO events (order_id, kind, detail, created_at) VALUES (?,?,?,?)",
        [
            (oid, "created", _dumps({"plan_version": 1, "feasible": True}), t0),
            (oid, "claimed",
             _dumps({"claim_id": 1, "plan_version": 1, "pass_seq": 1,
                     "threading_no": 1}), t1),
            (oid, "reported_complete",
             _dumps({"claim_id": 1, "segment": "S1", "struck_off": [[5, 8]]}), t2),
            (oid, "claimed",
             _dumps({"claim_id": 2, "plan_version": 1, "pass_seq": 2,
                     "threading_no": 2}), t3),
        ],
    )


def _seed_finished_scenario(con: sqlite3.Connection, t0: str) -> None:
    """Legacy order that early-finished: S1's report wiped S2's only interval."""

    t1, t2 = _now(60), _now(120)
    oid = FINISHED_ORDER_ID
    con.execute(
        """INSERT INTO orders (id, piece_code, status, machine_stopped,
               remaining_threadings, initial_threadings, max_needles_per_pass,
               current_plan_version, stop_notice, initial_interval_count,
               initial_broken_needles, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (oid, "LEGACY-OVERLAP-FINISHED", "finished", 0, 3, 4, 100, 1, None,
         2, 8, t0, t2),
    )
    con.executemany(
        """INSERT INTO segments (order_id, seq, name, length, lock_needles,
               initial_intervals, intervals) VALUES (?,?,?,?,?,?,?)""",
        [
            (oid, 1, "S1", 20, None, _dumps([[5, 8]]), _dumps([])),
            (oid, 2, "S2", 20, None, _dumps([[5, 8]]), _dumps([])),
        ],
    )
    plan_passes = [
        {"segment": "S1", "start": 4, "end": 9, "covered": [[5, 8]],
         "good": 2, "status": "repaired"},
        {"segment": "S2", "start": 4, "end": 9, "covered": [[5, 8]],
         "good": 2, "status": "pending"},
    ]
    con.execute(
        """INSERT INTO plans (order_id, version, feasible, reason, notice,
               total_good, pass_count, payload, created_at, closed_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (oid, 1, 1, None, None, 4, 2, _plan_payload(plan_passes), t0, t2),
    )
    receipt = {
        "claim_id": 3,
        "completed": True,
        "plan_version": 1,
        "pass_seq": 1,
        "struck_off_intervals": [[5, 8]],
        "breaks_kept": False,
        "remaining_threadings": 3,
        "order_status": "finished",
        "machine_stopped": False,
        "stop_notice": None,
        "replanned": None,
        "reused": False,
    }
    con.execute(
        """INSERT INTO claims (id, order_id, plan_version, pass_seq, pass_payload,
               request_id, threading_consumed, remaining_after, created_at,
               reported_at, report_request_id, report_completed, receipt)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (3, oid, 1, 1,
         _dumps(_pass_snapshot(1, "S1", 4, 9, [[5, 8]], 2)),
         None, 1, 3, t1, t2, None, 1, _dumps(receipt)),
    )
    con.executemany(
        "INSERT INTO events (order_id, kind, detail, created_at) VALUES (?,?,?,?)",
        [
            (oid, "created", _dumps({"plan_version": 1, "feasible": True}), t0),
            (oid, "claimed",
             _dumps({"claim_id": 3, "plan_version": 1, "pass_seq": 1,
                     "threading_no": 1}), t1),
            (oid, "reported_complete",
             _dumps({"claim_id": 3, "segment": "S1", "struck_off": [[5, 8]]}), t2),
            (oid, "finished",
             _dumps({"claim_id": 3, "plan_version": 1}), t2),
        ],
    )


def seed_legacy_db(path: str, scenario: str = "all") -> dict[str, str]:
    """Create/refresh the legacy fixture at ``path`` and return order ids."""

    if scenario not in ("all", "open", "finished"):
        raise ValueError(f"unknown scenario: {scenario}")
    con = sqlite3.connect(path)
    try:
        con.executescript(OLD_SCHEMA)
        ids = [OPEN_ORDER_ID, FINISHED_ORDER_ID]
        # Idempotent refresh: remove previously seeded rows (and any recovery
        # marker the fixed service may have written).
        for table in ("events", "claims", "plans", "segments"):
            con.execute(f"DELETE FROM {table} WHERE order_id IN (?, ?)", ids)
        con.execute("DELETE FROM orders WHERE id IN (?, ?)", ids)
        try:
            con.execute("DELETE FROM order_recovery WHERE order_id IN (?, ?)", ids)
        except sqlite3.OperationalError:
            pass  # fixed service has not created the marker table yet
        t0 = _now(-3600)
        if scenario in ("all", "open"):
            _seed_open_scenario(con, t0)
        if scenario in ("all", "finished"):
            _seed_finished_scenario(con, t0)
        con.commit()
    finally:
        con.close()
    return {
        "open": OPEN_ORDER_ID if scenario in ("all", "open") else "",
        "finished": FINISHED_ORDER_ID if scenario in ("all", "finished") else "",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Seed legacy cross-segment-overlap corruption for recovery demos/tests.")
    default_db = os.environ.get("REPAIR_DB_PATH", "/data/repair.db")
    parser.add_argument("--db", default=default_db,
                        help=f"SQLite path (default: $REPAIR_DB_PATH or {default_db})")
    parser.add_argument("--scenario", choices=("all", "open", "finished"),
                        default="all", help="which legacy order(s) to seed")
    args = parser.parse_args(argv)

    directory = os.path.dirname(os.path.abspath(args.db))
    os.makedirs(directory, exist_ok=True)
    ids = seed_legacy_db(args.db, args.scenario)
    print(f"已写入旧库演示数据: {args.db} (scenario={args.scenario})")
    if ids["open"]:
        print(f"  旧单(已领未报, 恢复后报完旧领段): {ids['open']}")
    if ids["finished"]:
        print(f"  旧单(被误销后提前结单):           {ids['finished']}")
    print("现在打开 /docs 或运行 scripts/demo_recovery.py 观察自动恢复。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
