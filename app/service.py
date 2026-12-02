"""Work-order domain service: create, claim, report, re-plan.

State machine
=============

``running``
    The current plan is feasible and no claim is open.  ``/claim`` may hand out
    the first unfinished pass of the current plan.

``claimed``
    Exactly one pass of the current plan is checked out.  A new claim is
    rejected until that pass is reported.  The threading was consumed at claim
    time (领出即扣一次穿线机会).

``stopped``
    The current plan is infeasible (or a re-plan found no solution).  The
    machine must stop; the order cannot be claimed any more.

``finished``
    Every broken interval has been struck off.  No further claims are possible.

Claiming
--------

Only the **first** unfinished pass of the current list may be claimed.  Claiming
consumes one threading immediately and returns a receipt (``claim_id``) plus the
pass instructions.  A second claim while one is open returns ``409``.  An
optional ``request_id`` makes the claim idempotent: replaying the same key
returns the original claim without consuming another threading.

Reporting
---------

A report references a ``claim_id``:

* ``completed=true`` -- the whole passage was walked and the tail locked.  Its
  broken intervals are struck off, the claim closes, and the order returns to
  ``running`` (or ``finished`` when nothing is left).
* ``completed=false`` -- the machine stopped mid-pass; the breaks are **kept**
  (脱线照旧), the claim closes, the consumed threading stays consumed, and the
  remaining intervals are re-planned against the remaining threading budget.
  If the re-plan is infeasible the new plan says so and the order stops (重排
  无解也照收报工).  A report always succeeds and returns a receipt.

Report idempotency: replaying a report for the same ``claim_id`` returns the
original stored receipt and never re-plans or re-consumes budget (报工重送沿用
原回执).  Superseded plan versions are closed; a claim referencing one cannot be
used to claim again (旧清单不能再领).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from . import db
from .model import (
    Interval,
    Outcome,
    PlanningError,
    Segment,
    solve_item,
)

STATUS_RUNNING = "running"
STATUS_CLAIMED = "claimed"
STATUS_STOPPED = "stopped"
STATUS_FINISHED = "finished"

PASS_PENDING = "pending"
PASS_CLAIMED = "claimed"
PASS_REPAIRED = "repaired"

STOP_NOTE_INCOMPLETE = "未收尾：机器已停机，脱线照旧，按剩余穿线次数重排"


class ServiceError(Exception):
    """A domain error carrying an HTTP status code and a stable code."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return uuid.uuid4().hex


# --------------------------------------------------------------------- create


def _build_segments(payload_segments: list[Any]) -> list[Segment]:
    return [
        Segment(
            item.name,
            item.length,
            tuple(Interval(iv.left, iv.right) for iv in item.broken_intervals),
            None if item.lock_needles is None else tuple(item.lock_needles),
        )
        for item in payload_segments
    ]


def create_order(payload) -> dict:
    """Persist a new order and produce its initial plan."""

    try:
        segments = _build_segments(payload.segments)
        outcome = solve_item(segments, payload.remaining_threadings,
                             payload.max_needles_per_pass)
    except PlanningError as exc:
        raise ServiceError(422, "invalid_order", str(exc)) from exc

    version = _make_version(1, outcome)
    total_intervals = sum(len(s.intervals) for s in segments)
    total_broken = sum(iv.length for s in segments for iv in s.intervals)

    if outcome.plan is not None and outcome.plan.pass_count == 0:
        status, stopped = STATUS_FINISHED, False
    elif outcome.plan is not None:
        status, stopped = STATUS_RUNNING, False
    else:
        status, stopped = STATUS_STOPPED, True

    order_id = _new_id()
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO orders (id, piece_code, status, machine_stopped,
                   remaining_threadings, initial_threadings, max_needles_per_pass,
                   current_plan_version, stop_notice, initial_interval_count,
                   initial_broken_needles, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order_id, payload.piece_code, status, int(stopped),
             payload.remaining_threadings, payload.remaining_threadings,
             payload.max_needles_per_pass, 1, version["notice"], total_intervals,
             total_broken, _now(), _now()),
        )
        for seq, seg in enumerate(segments, start=1):
            conn.execute(
                """INSERT INTO segments (order_id, seq, name, length, lock_needles,
                       initial_intervals, intervals) VALUES (?,?,?,?,?,?,?)""",
                (order_id, seq, seg.name, seg.length,
                 None if seg.lock_needles is None else db.dumps(list(seg.lock_needles)),
                 db.dumps([iv.as_list() for iv in seg.intervals]),
                 db.dumps([iv.as_list() for iv in seg.intervals])),
            )
        _insert_plan(conn, order_id, version)
        _log(conn, order_id, "created", {"plan_version": 1, "feasible": version["feasible"]})
        if stopped:
            _log(conn, order_id, "stopped", {"reason": outcome.reason, "plan_version": 1})

    return get_order(order_id)


def _make_version(version: int, outcome: Outcome) -> dict:
    if outcome.plan is not None:
        plan = outcome.plan
        return {
            "version": version,
            "feasible": True,
            "reason": None,
            "notice": None,
            "total_good": plan.total_good,
            "pass_count": plan.pass_count,
            "passes": [
                {"segment": p.segment, "start": p.start, "end": p.end,
                 "covered": [iv.as_list() for iv in p.covered], "good": p.good_cost,
                 "status": PASS_PENDING}
                for p in plan.passes
            ],
        }
    return {
        "version": version,
        "feasible": False,
        "reason": outcome.reason,
        "notice": outcome.message,
        "total_good": None,
        "pass_count": 0,
        "passes": [],
    }


def _insert_plan(conn, order_id: str, version: dict) -> None:
    payload = {
        "feasible": version["feasible"],
        "reason": version["reason"],
        "notice": version["notice"],
        "total_good": version["total_good"],
        "pass_count": version["pass_count"],
        "passes": version["passes"],
    }
    conn.execute(
        """INSERT INTO plans (order_id, version, feasible, reason, notice, total_good,
               pass_count, payload, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
        (order_id, version["version"], int(version["feasible"]), version["reason"],
         version["notice"], version["total_good"], version["pass_count"],
         db.dumps(payload), _now()),
    )


# ----------------------------------------------------------------------- read


def _read_order(conn, order_id: str) -> dict:
    row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "order_not_found", f"工单 {order_id} 不存在")
    return dict(row)


def _read_segments(conn, order_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM segments WHERE order_id=? ORDER BY seq", (order_id,)
    ).fetchall()
    segments = []
    for row in rows:
        r = dict(row)
        r["initial_intervals"] = db.loads(r["initial_intervals"])
        r["intervals"] = db.loads(r["intervals"])
        r["lock_needles"] = db.loads(r["lock_needles"])
        segments.append(r)
    return segments


def _read_plans(conn, order_id: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM plans WHERE order_id=? ORDER BY version", (order_id,)
    ).fetchall()]


def _read_claims(conn, order_id: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM claims WHERE order_id=? ORDER BY id", (order_id,)
    ).fetchall()]


def get_order(order_id: str) -> dict:
    with db.reader() as conn:
        return _serialize_order(conn, order_id)


def list_orders() -> list[dict]:
    with db.reader() as conn:
        rows = conn.execute("SELECT id FROM orders ORDER BY created_at DESC, id").fetchall()
        return [_serialize_order(conn, r["id"]) for r in rows]


def _serialize_order(conn, order_id: str) -> dict:
    order = _read_order(conn, order_id)
    segments = _read_segments(conn, order_id)
    plans = _read_plans(conn, order_id)
    claims = _read_claims(conn, order_id)
    current = next((p for p in plans if p["version"] == order["current_plan_version"]), None)
    if current is None:
        raise ServiceError(500, "plan_missing", "工单当前清单缺失")

    payload = db.loads(current["payload"])
    open_claim = next((c for c in claims if c["reported_at"] is None), None)
    remaining = order["remaining_threadings"]

    plan_out = {
        "version": current["version"],
        "feasible": bool(current["feasible"]),
        "reason": current["reason"],
        "stop_notice": current["notice"],
        "total_good_needles_resewn": current["total_good"],
        "pass_count": current["pass_count"],
        "passes": [
            {
                "seq": i,
                "segment": p["segment"],
                "start": p["start"],
                "end": p["end"],
                "needles_sewn": p["end"] - p["start"] + 1,
                "broken_needles": sum(b - a + 1 for a, b in p["covered"]),
                "good_needles_resewn": p["good"],
                "covered_broken_intervals": p["covered"],
                "status": p["status"],
            }
            for i, p in enumerate(payload["passes"], start=1)
        ],
    }

    return {
        "id": order["id"],
        "piece_code": order["piece_code"],
        "status": order["status"],
        "machine_stopped": bool(order["machine_stopped"]),
        "remaining_threadings": remaining,
        "max_needles_per_pass": order["max_needles_per_pass"],
        "stop_notice": order["stop_notice"],
        "plan": plan_out,
        "segments": [
            {
                "name": s["name"],
                "length": s["length"],
                "lock_needles": s["lock_needles"] if s["lock_needles"] is not None
                else [g for g in range(1, s["length"] + 1)
                      if not _inside_any(g, s["initial_intervals"])],
                "broken_intervals": s["initial_intervals"],
                "pending_intervals": s["intervals"],
                "repaired_intervals": [
                    iv for iv in s["initial_intervals"]
                    if not any(iv[0] <= r[0] <= r[1] <= iv[1] for r in s["intervals"])
                ],
            }
            for s in segments
        ],
        "progress": {
            "initial_intervals": order["initial_interval_count"],
            "repaired_intervals": order["initial_interval_count"]
            - sum(len(s["intervals"]) for s in segments),
            "pending_intervals": sum(len(s["intervals"]) for s in segments),
            "initial_broken_needles": order["initial_broken_needles"],
            "threadings_consumed": order["initial_threadings"] - remaining,
        },
        "open_claim": None if open_claim is None else _claim_dict(open_claim),
        "created_at": order["created_at"],
        "updated_at": order["updated_at"],
    }


def _inside_any(pos: int, intervals: list[list[int]]) -> bool:
    return any(a <= pos <= b for a, b in intervals)


def _claim_dict(claim: dict) -> dict:
    return {
        "claim_id": claim["id"],
        "plan_version": claim["plan_version"],
        "pass_seq": claim["pass_seq"],
        "pass": db.loads(claim["pass_payload"]),
        "threading_consumed": claim["threading_consumed"],
        "remaining_after": claim["remaining_after"],
        "created_at": claim["created_at"],
        "reported_at": claim["reported_at"],
        "report_completed": None if claim["report_completed"] is None
        else bool(claim["report_completed"]),
    }


# ---------------------------------------------------------------------- claim


def claim_first_pass(order_id: str, request_id: str | None = None) -> dict:
    with db.transaction() as conn:
        order = _read_order(conn, order_id)
        claims = _read_claims(conn, order_id)

        if request_id is not None:
            existing = next((c for c in claims if c["request_id"] == request_id), None)
            if existing is not None:
                return _claim_response(order, existing, reused=True)

        if order["status"] == STATUS_STOPPED:
            raise ServiceError(409, "stopped", "工单已停工，不能领取，请查看停工提示")
        if order["status"] == STATUS_FINISHED:
            raise ServiceError(409, "finished", "工单已全部补齐，没有可领取的工段")
        open_claim = next((c for c in claims if c["reported_at"] is None), None)
        if open_claim is not None:
            raise ServiceError(
                409, "claim_open",
                f"已领出工段（领取记录 {open_claim['id']}）尚未报工，报工后才能再领",
            )
        if order["remaining_threadings"] <= 0:
            raise ServiceError(409, "no_threading", "剩余穿线次数为 0，无法再领工")

        plans = _read_plans(conn, order_id)
        current = next((p for p in plans if p["version"] == order["current_plan_version"]), None)
        if current is None or not current["feasible"]:
            raise ServiceError(409, "no_plan", "当前清单无解，不能领工")

        payload = db.loads(current["payload"])
        pass_index = next(
            (i for i, p in enumerate(payload["passes"]) if p["status"] == PASS_PENDING), None
        )
        if pass_index is None:
            raise ServiceError(409, "no_pending", "当前清单没有待补工段")
        claimed = payload["passes"][pass_index]
        claimed["status"] = PASS_CLAIMED
        conn.execute("UPDATE plans SET payload=? WHERE order_id=? AND version=?",
                     (db.dumps(payload), order_id, current["version"]))

        threading_no = order["initial_threadings"] - order["remaining_threadings"] + 1
        remaining_after = order["remaining_threadings"] - 1
        conn.execute(
            "UPDATE orders SET remaining_threadings=?, status=?, updated_at=? WHERE id=?",
            (remaining_after, STATUS_CLAIMED, _now(), order_id),
        )

        pass_payload = {
            "seq": pass_index + 1,
            "segment": claimed["segment"],
            "start": claimed["start"],
            "end": claimed["end"],
            "needles_sewn": claimed["end"] - claimed["start"] + 1,
            "broken_needles": sum(b - a + 1 for a, b in claimed["covered"]),
            "good_needles_resewn": claimed["good"],
            "covered_broken_intervals": claimed["covered"],
        }
        cursor = conn.execute(
            """INSERT INTO claims (order_id, plan_version, pass_seq, pass_payload,
                   request_id, threading_consumed, remaining_after, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (order_id, current["version"], pass_index + 1, db.dumps(pass_payload),
             request_id, 1, remaining_after, _now()),
        )
        claim_id = cursor.lastrowid
        _log(conn, order_id, "claimed", {"claim_id": claim_id,
                                         "plan_version": current["version"],
                                         "pass_seq": pass_index + 1,
                                         "threading_no": threading_no})
        order_after = _read_order(conn, order_id)
        row = conn.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
        return _claim_response(order_after, dict(row), reused=False)


def _claim_response(order: dict, claim: dict, reused: bool) -> dict:
    return {
        "claim_id": claim["id"],
        "order_id": order["id"],
        "plan_version": claim["plan_version"],
        "pass": db.loads(claim["pass_payload"]),
        "threading_consumed": claim["threading_consumed"],
        "remaining_threadings": order["remaining_threadings"],
        "reused": reused,
    }


# --------------------------------------------------------------------- report


def report_pass(order_id: str, claim_id: int, completed: bool,
                request_id: str | None = None) -> dict:
    with db.transaction() as conn:
        order = _read_order(conn, order_id)
        row = conn.execute(
            "SELECT * FROM claims WHERE id=? AND order_id=?", (claim_id, order_id)
        ).fetchone()
        if row is None:
            raise ServiceError(404, "claim_not_found", f"领取记录 {claim_id} 不存在")
        claim = dict(row)

        if claim["reported_at"] is not None:
            # Replay: return the original receipt untouched.
            return _stored_receipt(claim)

        plans = _read_plans(conn, order_id)
        claim_plan = next((p for p in plans if p["version"] == claim["plan_version"]), None)
        if claim_plan is None:
            raise ServiceError(500, "plan_missing", "领取记录对应的清单版本缺失")
        claim_payload = db.loads(claim_plan["payload"])
        pass_index = claim["pass_seq"] - 1
        if not 0 <= pass_index < len(claim_payload["passes"]):
            raise ServiceError(500, "claim_corrupt", "领取记录对应的工段不存在")
        claimed_pass = claim_payload["passes"][pass_index]

        replan_info = None
        if completed:
            _apply_completion(conn, order_id, claim, claimed_pass)
            notice = None
        else:
            replan_info = _apply_incomplete(conn, order_id, claim, claimed_pass)
            notice = replan_info["notice"]

        order_after = _read_order(conn, order_id)
        receipt = {
            "claim_id": claim_id,
            "completed": completed,
            "plan_version": claim["plan_version"],
            "pass_seq": claim["pass_seq"],
            "struck_off_intervals": [list(iv) for iv in claimed_pass["covered"]]
            if completed else [],
            "breaks_kept": not completed,
            "remaining_threadings": order_after["remaining_threadings"],
            "order_status": order_after["status"],
            "machine_stopped": bool(order_after["machine_stopped"]),
            "stop_notice": notice,
            "replanned": replan_info,
            "reused": False,
        }
        conn.execute(
            """UPDATE claims SET reported_at=?, report_request_id=?, report_completed=?,
                   receipt=? WHERE id=?""",
            (_now(), request_id, int(completed), db.dumps(receipt), claim_id),
        )
        return receipt


def _stored_receipt(claim: dict) -> dict:
    receipt = dict(db.loads(claim["receipt"]) or {})
    receipt["reused"] = True
    return receipt


def _subtract(interval: list[int], cut: list[int]) -> list[list[int]]:
    left, right = interval
    a, b = cut
    if b < left or a > right:
        return [[left, right]]
    if a <= left and b >= right:
        return []
    if a <= left:
        return [[b + 1, right]]
    if b >= right:
        return [[left, a - 1]]
    return [[left, a - 1], [b + 1, right]]


def _strike_off(segments: list[dict], covered: list[list[int]]) -> None:
    for seg in segments:
        remaining: list[list[int]] = []
        for iv in seg["intervals"]:
            pieces = [iv]
            for cut in covered:
                pieces = [p for piece in pieces for p in _subtract(piece, cut)]
            remaining.extend(pieces)
        seg["intervals"] = sorted(remaining)


def _apply_completion(conn, order_id: str, claim: dict, claimed_pass: dict) -> None:
    segments = _read_segments(conn, order_id)
    _strike_off(segments, claimed_pass["covered"])
    for seg in segments:
        conn.execute("UPDATE segments SET intervals=? WHERE order_id=? AND seq=?",
                     (db.dumps(seg["intervals"]), order_id, seg["seq"]))
    _set_pass_status(conn, order_id, claim["plan_version"], claim["pass_seq"], PASS_REPAIRED)

    pending = sum(len(s["intervals"]) for s in segments)
    if pending == 0:
        conn.execute(
            "UPDATE orders SET status=?, machine_stopped=0, updated_at=? WHERE id=?",
            (STATUS_FINISHED, _now(), order_id),
        )
        _close_plan(conn, order_id, claim["plan_version"])
        _log(conn, order_id, "finished", {"claim_id": claim["id"],
                                          "plan_version": claim["plan_version"]})
    else:
        conn.execute(
            "UPDATE orders SET status=?, machine_stopped=0, updated_at=? WHERE id=?",
            (STATUS_RUNNING, _now(), order_id),
        )
    _log(conn, order_id, "reported_complete",
         {"claim_id": claim["id"], "struck_off": claimed_pass["covered"]})


def _apply_incomplete(conn, order_id: str, claim: dict, claimed_pass: dict) -> dict:
    """机器停机、脱线照旧，按剩余穿线次数重排。"""

    _set_pass_status(conn, order_id, claim["plan_version"], claim["pass_seq"], PASS_PENDING)
    _close_plan(conn, order_id, claim["plan_version"])
    _log(conn, order_id, "reported_incomplete", {"claim_id": claim["id"]})
    return _replan(conn, order_id)


def _set_pass_status(conn, order_id: str, version: int, pass_seq: int, status: str) -> None:
    row = conn.execute("SELECT payload FROM plans WHERE order_id=? AND version=?",
                       (order_id, version)).fetchone()
    if row is None:
        return
    payload = db.loads(row["payload"])
    idx = pass_seq - 1
    if 0 <= idx < len(payload["passes"]):
        payload["passes"][idx]["status"] = status
        conn.execute("UPDATE plans SET payload=? WHERE order_id=? AND version=?",
                     (db.dumps(payload), order_id, version))


def _close_plan(conn, order_id: str, version: int) -> None:
    conn.execute(
        "UPDATE plans SET closed_at=? WHERE order_id=? AND version=? AND closed_at IS NULL",
        (_now(), order_id, version),
    )


# --------------------------------------------------------------------- re-plan


def _replan(conn, order_id: str) -> dict:
    order = _read_order(conn, order_id)
    rows = _read_segments(conn, order_id)
    segments = _segments_from_rows(rows)
    next_version = max((p["version"] for p in _read_plans(conn, order_id)), default=0) + 1

    outcome = solve_item(segments, order["remaining_threadings"],
                         order["max_needles_per_pass"])
    version = _make_version(next_version, outcome)
    _insert_plan(conn, order_id, version)

    stopped = outcome.plan is None
    status = STATUS_STOPPED if stopped else STATUS_RUNNING
    conn.execute(
        """UPDATE orders SET current_plan_version=?, status=?, machine_stopped=?,
               stop_notice=?, updated_at=? WHERE id=?""",
        (next_version, status, int(stopped), version["notice"], _now(), order_id),
    )
    _log(conn, order_id, "replanned",
         {"plan_version": next_version, "feasible": version["feasible"],
          "reason": outcome.reason,
          "remaining_threadings": order["remaining_threadings"]})
    if stopped:
        _log(conn, order_id, "stopped", {"reason": outcome.reason,
                                          "plan_version": next_version})
    return {
        "plan_version": next_version,
        "feasible": version["feasible"],
        "reason": outcome.reason,
        "notice": version["notice"],
        "pass_count": version["pass_count"],
        "remaining_threadings": order["remaining_threadings"],
    }


def _segments_from_rows(rows: list[dict]) -> list[Segment]:
    return [
        Segment(r["name"], r["length"],
                tuple(Interval(a, b) for a, b in r["intervals"]),
                None if r["lock_needles"] is None else tuple(r["lock_needles"]))
        for r in rows
    ]


# ----------------------------------------------------------------------- misc


def _log(conn, order_id: str, kind: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO events (order_id, kind, detail, created_at) VALUES (?,?,?,?)",
        (order_id, kind, db.dumps(detail), _now()),
    )


def get_order_events(order_id: str) -> list[dict]:
    with db.reader() as conn:
        _read_order(conn, order_id)
        rows = conn.execute(
            "SELECT id, kind, detail, created_at FROM events WHERE order_id=? ORDER BY id",
            (order_id,),
        ).fetchall()
        return [
            {"id": r["id"], "kind": r["kind"], "detail": db.loads(r["detail"]),
             "created_at": r["created_at"]}
            for r in rows
        ]
