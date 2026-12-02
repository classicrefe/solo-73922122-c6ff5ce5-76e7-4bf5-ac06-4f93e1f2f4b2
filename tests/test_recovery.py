"""Regression + legacy SQLite recovery tests.

Covers the two requirements from the overlap incident:

1. Reporting a completed pass only strikes needle positions inside the cut
   segment named by the claim -- two segments may share needle numbers.
2. An old buggy SQLite database is opened directly; on query the wrongly
   struck positions are reconstructed from ``segments.initial_intervals`` and
   the same segment's completed claims, with held-open-claim handling,
   replan gating, failure isolation, cross-order independence and
   restart-once marker persistence.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import seed_legacy_recovery as seeder  # noqa: E402
from app import db  # noqa: E402
from app.main import app  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Fixed reporting scope (fresh database through the public API)
# ---------------------------------------------------------------------------


def _overlap_order(client, **overrides):
    payload = {
        "piece_code": "OVERLAP-LIVE",
        "remaining_threadings": 4,
        "max_needles_per_pass": 100,
        "segments": [
            {"name": "S1", "length": 20,
             "broken_intervals": [{"left": 5, "right": 8}]},
            {"name": "S2", "length": 20,
             "broken_intervals": [{"left": 5, "right": 8}]},
        ],
    }
    payload.update(overrides)
    res = client.post("/orders", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


def test_overlapping_needle_numbers_report_only_own_segment(client):
    order = _overlap_order(client)
    oid = order["id"]
    assert [(p["segment"], p["start"], p["end"]) for p in order["plan"]["passes"]] == [
        ("S1", 4, 9), ("S2", 4, 9)]

    c1 = client.post(f"/orders/{oid}/claim", json={}).json()
    assert c1["pass"]["segment"] == "S1"
    r1 = client.post(f"/orders/{oid}/report",
                     json={"claim_id": c1["claim_id"], "completed": True})
    assert r1.status_code == 200
    receipt = r1.json()
    # The buggy build returned "finished" here after erasing S2 as well.
    assert receipt["order_status"] == "running"
    assert receipt["struck_off_intervals"] == [[5, 8]]

    view = client.get(f"/orders/{oid}").json()
    assert view["status"] == "running"
    s1 = next(s for s in view["segments"] if s["name"] == "S1")
    s2 = next(s for s in view["segments"] if s["name"] == "S2")
    assert s1["pending_intervals"] == []
    assert s2["pending_intervals"] == [[5, 8]]  # untouched by S1's report
    assert view["progress"]["repaired_intervals"] == 1
    assert view["progress"]["pending_intervals"] == 1

    # The S2 segment that was never worked is still claimable and finishable.
    c2 = client.post(f"/orders/{oid}/claim", json={}).json()
    assert c2["claim_id"] != c1["claim_id"]
    assert c2["pass"]["segment"] == "S2" and [c2["pass"]["start"], c2["pass"]["end"]] == [4, 9]
    r2 = client.post(f"/orders/{oid}/report",
                     json={"claim_id": c2["claim_id"], "completed": True}).json()
    assert r2["order_status"] == "finished"
    final = client.get(f"/orders/{oid}").json()
    assert final["status"] == "finished"
    assert [s["pending_intervals"] for s in final["segments"]] == [[], []]


def test_completion_strike_does_not_cross_segment_even_with_wider_covered(client):
    # S1's pass covers a grouped range whose numbers also exist in S2, but the
    # covered intervals are the ones from S1's own plan.
    order = _overlap_order(client, segments=[
        {"name": "S1", "length": 30,
         "broken_intervals": [{"left": 4, "right": 6}, {"left": 8, "right": 10}]},
        {"name": "S2", "length": 30,
         "broken_intervals": [{"left": 5, "right": 9}]},
    ], remaining_threadings=6)
    oid = order["id"]
    c1 = client.post(f"/orders/{oid}/claim", json={}).json()
    assert c1["pass"]["segment"] == "S1"
    # Grouped S1 pass [3,11] covers [[4,6],[8,10]].
    assert c1["pass"]["start"] == 3 and c1["pass"]["end"] == 11
    client.post(f"/orders/{oid}/report",
                json={"claim_id": c1["claim_id"], "completed": True})
    view = client.get(f"/orders/{oid}").json()
    s2 = next(s for s in view["segments"] if s["name"] == "S2")
    assert s2["pending_intervals"] == [[5, 9]]


# ---------------------------------------------------------------------------
# 2. Legacy database recovery
# ---------------------------------------------------------------------------


@pytest.fixture()
def legacy_open_client(tmp_path):
    path = str(tmp_path / "legacy-open.db")
    ids = seeder.seed_legacy_db(path, "open")
    db.init_db(path)
    with TestClient(app) as test_client:
        yield test_client, path, ids


def test_legacy_open_order_recovers_holds_then_old_claim_completes(legacy_open_client):
    client, path, ids = legacy_open_client
    oid = ids["open"]

    res = client.get(f"/orders/{oid}")
    assert res.status_code == 200
    view = res.json()
    rec = view["recovery"]
    assert rec["status"] == "held"
    assert rec["open_claim_id"] == view["open_claim"]["claim_id"] == 2
    # The old list stays current while the old claimed segment is unreported.
    assert view["plan"]["version"] == 1
    s1 = next(s for s in view["segments"] if s["name"] == "S1")
    s2 = next(s for s in view["segments"] if s["name"] == "S2")
    assert s1["pending_intervals"] == []
    # Restored from initial_intervals + S2's own (none completed) claims.
    assert s2["pending_intervals"] == [[5, 8], [25, 27]]
    assert view["remaining_threadings"] == 3  # consumed threadings untouched
    assert view["progress"]["threadings_consumed"] == 2

    # The old open claim is still served on its original pass.
    old_open = view["open_claim"]["pass"]
    assert old_open["segment"] == "S2"
    assert [old_open["start"], old_open["end"]] == [4, 9]
    assert old_open["covered_broken_intervals"] == [[5, 8]]

    # Required self-check: report the old claimed segment complete after recovery.
    res = client.post(f"/orders/{oid}/report",
                      json={"claim_id": 2, "completed": True})
    assert res.status_code == 200, res.text
    receipt = res.json()
    assert receipt["struck_off_intervals"] == [[5, 8]]
    assert receipt["recovery"]["status"] == "recovered"
    assert receipt["recovery"]["plan_version"] == 2
    assert receipt["order_status"] == "running"

    view2 = client.get(f"/orders/{oid}").json()
    assert view2["plan"]["version"] == 2
    assert [(p["segment"], p["start"], p["end"]) for p in view2["plan"]["passes"]] == [
        ("S2", 24, 28)]
    assert view2["recovery"]["status"] == "recovered"
    assert view2["recovery"]["activated_version"] == 2
    s2b = next(s for s in view2["segments"] if s["name"] == "S2")
    assert s2b["pending_intervals"] == [[25, 27]]

    # The recovered list is claimable and finishes the order.
    c2 = client.post(f"/orders/{oid}/claim", json={}).json()
    assert c2["plan_version"] == 2 and c2["pass"]["segment"] == "S2"
    assert [c2["pass"]["start"], c2["pass"]["end"]] == [24, 28]
    done = client.post(f"/orders/{oid}/report",
                       json={"claim_id": c2["claim_id"], "completed": True}).json()
    assert done["order_status"] == "finished"

    # Re-sending the old completed report returns the stored original receipt.
    replay = client.post(f"/orders/{oid}/report",
                         json={"claim_id": 1, "completed": True}).json()
    assert replay["reused"] is True
    assert replay["plan_version"] == 1
    assert replay["struck_off_intervals"] == [[5, 8]]
    assert replay["order_status"] == "running"  # receipt as stored by the old build

    # Recovery endpoint exposes the marker.
    rec_view = client.get(f"/orders/{oid}/recovery").json()
    assert rec_view["status"] == "recovered" and rec_view["activated_version"] == 2

    # Events trace the recovery.
    kinds = [e["kind"] for e in client.get(f"/orders/{oid}/events").json()]
    assert "recovery_restored" in kinds and "recovery_hold" in kinds
    assert "recovery_switched" in kinds


def test_legacy_finished_order_is_restored_and_replanned(tmp_path):
    path = str(tmp_path / "legacy-finished.db")
    ids = seeder.seed_legacy_db(path, "finished")
    fid = ids["finished"]
    db.init_db(path)
    with TestClient(app) as client:
        view = client.get(f"/orders/{fid}").json()
        assert view["status"] == "running"  # early "finished" undone by recovery
        rec = view["recovery"]
        assert rec["status"] == "recovered" and rec["activated_version"] == 2
        assert view["plan"]["version"] == 2 and view["plan"]["feasible"] is True
        assert [(p["segment"], p["start"], p["end"]) for p in view["plan"]["passes"]] == [
            ("S2", 4, 9)]
        s2 = next(s for s in view["segments"] if s["name"] == "S2")
        assert s2["pending_intervals"] == [[5, 8]]

        c = client.post(f"/orders/{fid}/claim", json={}).json()
        assert c["plan_version"] == 2 and c["pass"]["segment"] == "S2"
        r = client.post(f"/orders/{fid}/report",
                         json={"claim_id": c["claim_id"], "completed": True}).json()
        assert r["order_status"] == "finished"

        replay = client.post(f"/orders/{fid}/report",
                             json={"claim_id": 3, "completed": True}).json()
        assert replay["reused"] is True
        assert replay["order_status"] == "finished"


def test_recovery_restart_does_not_switch_list_again(tmp_path):
    path = str(tmp_path / "legacy-restart.db")
    ids = seeder.seed_legacy_db(path, "open")
    oid = ids["open"]
    db.init_db(path)
    with TestClient(app) as client:
        client.get(f"/orders/{oid}")  # triggers held recovery
        r = client.post(f"/orders/{oid}/report",
                        json={"claim_id": 2, "completed": True}).json()
        assert r["recovery"]["plan_version"] == 2
        c = client.post(f"/orders/{oid}/claim", json={}).json()
        client.post(f"/orders/{oid}/report",
                    json={"claim_id": c["claim_id"], "completed": True})

    # Simulate a process restart: open the same SQLite file and serve again.
    db.init_db(path)
    with TestClient(app) as client2:
        view = client2.get(f"/orders/{oid}").json()
        assert view["plan"]["version"] == 2
        assert view["status"] == "finished"
        rec = client2.get(f"/orders/{oid}/recovery").json()
        assert rec["status"] == "recovered" and rec["activated_version"] == 2

    with db.reader() as conn:
        versions = [r[0] for r in conn.execute(
            "SELECT version FROM plans WHERE order_id=? ORDER BY version", (oid,))]
        marker = conn.execute(
            "SELECT status, activated_version FROM order_recovery WHERE order_id=?",
            (oid,)).fetchone()
    assert versions == [1, 2]  # recovery created exactly one new list
    assert tuple(marker) == ("recovered", 2)


def test_recovering_one_legacy_order_keeps_other_orders_working(tmp_path):
    path = str(tmp_path / "legacy-isolation.db")
    ids = seeder.seed_legacy_db(path, "open")
    legacy_id = ids["open"]
    db.init_db(path)
    with TestClient(app) as client:
        legacy = client.get(f"/orders/{legacy_id}").json()
        assert legacy["recovery"]["status"] == "held"

        # A brand-new healthy order on the same database works end to end.
        created = client.post("/orders", json={
            "piece_code": "HEALTHY-OTHER",
            "remaining_threadings": 2,
            "max_needles_per_pass": 100,
            "segments": [{"name": "T", "length": 20,
                          "broken_intervals": [{"left": 10, "right": 12}]}],
        })
        assert created.status_code == 201, created.text
        other_id = created.json()["id"]
        c = client.post(f"/orders/{other_id}/claim", json={})
        assert c.status_code == 200, c.text
        r = client.post(f"/orders/{other_id}/report",
                        json={"claim_id": c.json()["claim_id"], "completed": True})
        assert r.status_code == 200 and r.json()["order_status"] == "finished"

        # The legacy order is still held with restored accounts, untouched by
        # the other order's claim/report (different order, different rows).
        again = client.get(f"/orders/{legacy_id}").json()
        assert again["recovery"]["status"] == "held"
        s2 = next(s for s in again["segments"] if s["name"] == "S2")
        assert s2["pending_intervals"] == [[5, 8], [25, 27]]


def test_held_legacy_claim_reported_incomplete_switches_once(legacy_open_client):
    client, path, ids = legacy_open_client
    oid = ids["open"]
    view = client.get(f"/orders/{oid}").json()
    assert view["recovery"]["status"] == "held"

    # Settle the old open claim with completed=false: breaks are kept and the
    # normal incomplete-report re-plan must double as the recovery switch --
    # exactly one new plan version, no double re-plan.
    res = client.post(f"/orders/{oid}/report",
                      json={"claim_id": 2, "completed": False})
    assert res.status_code == 200, res.text
    receipt = res.json()
    assert receipt["breaks_kept"] is True
    assert receipt["replanned"]["plan_version"] == 2
    assert receipt["recovery"]["status"] == "recovered"
    assert receipt["recovery"]["plan_version"] == 2

    view2 = client.get(f"/orders/{oid}").json()
    assert view2["plan"]["version"] == 2 and view2["plan"]["feasible"] is True
    assert [(p["segment"], p["start"], p["end"]) for p in view2["plan"]["passes"]] == [
        ("S2", 4, 9), ("S2", 24, 28)]
    s2 = next(s for s in view2["segments"] if s["name"] == "S2")
    assert s2["pending_intervals"] == [[5, 8], [25, 27]]  # kept + restored

    with db.reader() as conn:
        versions = [r[0] for r in conn.execute(
            "SELECT version FROM plans WHERE order_id=? ORDER BY version", (oid,))]
    assert versions == [1, 2]
    kinds = [e["kind"] for e in client.get(f"/orders/{oid}/events").json()]
    assert kinds.count("replanned") == 1
    assert "recovery_switched" in kinds

    # The recovered v2 list is now claimable normally.
    c = client.post(f"/orders/{oid}/claim", json={}).json()
    assert c["plan_version"] == 2 and c["pass"]["segment"] == "S2"


def test_recovery_failure_keeps_accounts_and_suspends_claims(tmp_path):
    path = str(tmp_path / "legacy-broken.db")
    ids = seeder.seed_legacy_db(path, "open")
    oid = ids["open"]

    # Corrupt a completed claim's stored pass payload so reconstruction fails.
    con = sqlite3.connect(path)
    con.execute("UPDATE claims SET pass_payload='{not-json' WHERE id=1")
    con.commit()
    con.close()

    db.init_db(path)
    with TestClient(app) as client:
        res = client.get(f"/orders/{oid}")
        assert res.status_code == 200  # read path still serves the original account
        view = res.json()
        assert view["recovery"]["status"] == "failed"
        assert view["recovery"]["error"]
        # Original (corrupted) accounts are preserved, not partially rewritten.
        s2 = next(s for s in view["segments"] if s["name"] == "S2")
        assert s2["pending_intervals"] == [[25, 27]]

        blocked = client.post(f"/orders/{oid}/claim", json={})
        assert blocked.status_code == 409
        assert blocked.json()["error"] == "recovery_failed"

        # The already-issued open claim can still be reported (报工不被恢复故障卡死).
        report = client.post(f"/orders/{oid}/report",
                             json={"claim_id": 2, "completed": True})
        assert report.status_code == 200, report.text

    # Failure marker persists across restart; claims stay suspended.
    db.init_db(path)
    with TestClient(app) as client2:
        view = client2.get(f"/orders/{oid}").json()
        assert view["recovery"]["status"] == "failed"
        blocked = client2.post(f"/orders/{oid}/claim", json={})
        assert blocked.status_code == 409
        assert blocked.json()["error"] == "recovery_failed"


def test_list_orders_triggers_per_order_recovery(tmp_path):
    path = str(tmp_path / "legacy-list.db")
    ids = seeder.seed_legacy_db(path, "all")
    db.init_db(path)
    with TestClient(app) as client:
        listing = client.get("/orders")
        assert listing.status_code == 200
        by_id = {o["id"]: o for o in listing.json()}
        assert by_id[ids["open"]]["recovery"]["status"] == "held"
        assert by_id[ids["finished"]]["recovery"]["status"] == "recovered"


def test_held_recovery_last_open_claim_completes_to_finished(tmp_path):
    # Defensive edge: the held old claim covers every restored remaining needle
    # position, so the post-settlement recovery re-plan is the empty plan and
    # the order must land on "finished" rather than a claimable empty list.
    path = str(tmp_path / "legacy-open-last.db")
    oid = "legacy-overlap-open-last-0003"
    t0, t1, t2, t3 = (seeder._now(-3600), seeder._now(-3000),
                      seeder._now(-2400), seeder._now(-1800))
    con = sqlite3.connect(path)
    try:
        con.executescript(seeder.OLD_SCHEMA)
        con.execute(
            """INSERT INTO orders (id, piece_code, status, machine_stopped,
                   remaining_threadings, initial_threadings, max_needles_per_pass,
                   current_plan_version, stop_notice, initial_interval_count,
                   initial_broken_needles, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (oid, "LEGACY-OVERLAP-OPEN-LAST", "claimed", 0, 2, 3, 100, 1, None,
             2, 8, t0, t3),
        )
        con.executemany(
            """INSERT INTO segments (order_id, seq, name, length, lock_needles,
                   initial_intervals, intervals) VALUES (?,?,?,?,?,?,?)""",
            [
                (oid, 1, "S1", 20, None, seeder._dumps([[5, 8]]), seeder._dumps([])),
                # S2's only break was over-struck by S1's old report; the old
                # list still carries S2's [4,9] pass as an open claim.
                (oid, 2, "S2", 20, None, seeder._dumps([[5, 8]]), seeder._dumps([])),
            ],
        )
        payload = {"feasible": True, "reason": None, "notice": None,
                   "total_good": 4, "pass_count": 2, "passes": [
                       {"segment": "S1", "start": 4, "end": 9,
                        "covered": [[5, 8]], "good": 2, "status": "repaired"},
                       {"segment": "S2", "start": 4, "end": 9,
                        "covered": [[5, 8]], "good": 2, "status": "claimed"},
                   ]}
        con.execute(
            """INSERT INTO plans (order_id, version, feasible, reason, notice,
                   total_good, pass_count, payload, created_at, closed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (oid, 1, 1, None, None, 4, 2, seeder._dumps(payload), t0, None),
        )
        con.execute(
            """INSERT INTO claims (id, order_id, plan_version, pass_seq, pass_payload,
                   request_id, threading_consumed, remaining_after, created_at,
                   reported_at, report_request_id, report_completed, receipt)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (1, oid, 1, 1,
             seeder._dumps(seeder._pass_snapshot(1, "S1", 4, 9, [[5, 8]], 2)),
             None, 1, 2, t1, t2, None, 1,
             seeder._dumps({"claim_id": 1, "completed": True, "reused": False})),
        )
        con.execute(
            """INSERT INTO claims (id, order_id, plan_version, pass_seq, pass_payload,
                   request_id, threading_consumed, remaining_after, created_at,
                   reported_at, report_request_id, report_completed, receipt)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (2, oid, 1, 2,
             seeder._dumps(seeder._pass_snapshot(2, "S2", 4, 9, [[5, 8]], 2)),
             None, 1, 2, t3, None, None, None, None),
        )
        con.commit()
    finally:
        con.close()

    db.init_db(path)
    with TestClient(app) as client:
        view = client.get(f"/orders/{oid}").json()
        assert view["recovery"]["status"] == "held"
        s2 = next(s for s in view["segments"] if s["name"] == "S2")
        assert s2["pending_intervals"] == [[5, 8]]  # ghost restored

        res = client.post(f"/orders/{oid}/report",
                          json={"claim_id": 2, "completed": True})
        assert res.status_code == 200, res.text
        receipt = res.json()
        assert receipt["order_status"] == "finished"
        assert receipt["recovery"]["status"] == "recovered"
        assert receipt["recovery"]["plan_version"] == 2
        assert receipt["recovery"]["pass_count"] == 0

        final = client.get(f"/orders/{oid}").json()
        assert final["status"] == "finished"
        assert final["plan"]["version"] == 2 and final["plan"]["pass_count"] == 0
        assert client.post(f"/orders/{oid}/claim", json={}).status_code == 409
