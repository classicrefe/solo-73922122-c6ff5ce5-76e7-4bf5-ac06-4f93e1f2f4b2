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

* ``completed=true`` -- the whole passage was walked and the tail locked.  Only
  the needle positions **inside the cut segment named by the claim's pass** are
  struck off (needle numbers are per segment, so two segments may legitimately
  share the same numbers).  The claim closes, and the order returns to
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

Legacy database recovery
-----------------------

The first release struck a completed pass's ``covered`` ranges against **every**
segment, so when two cut segments had overlapping needle numbers, finishing one
segment erased the other segment's pending positions and could close the order
early.  The old SQLite file is opened as-is; on first read of a legacy order
(no ``order_recovery`` marker) the accounts are reconciled from
``segments.initial_intervals`` (the creation records, never mutated by the old
bug) minus the ``covered`` ranges of that same segment's **completed** claims.

* No open claim: the restored intervals are re-planned against the **current**
  remaining threading count (consumed threadings stay consumed); the new list is
  activated immediately, and infeasibility stops the order.
* An unreported claimed segment exists: the old claim keeps being reported
  against its original pass (仍按原领段接报); only after it settles does the
  order switch to the recovery re-plan (结清后再换清单).
* Reconciliation is per order and marker-persisted: recovering one order never
  blocks another, and a restart never repeats the switch (重启不重复换清单).
* If reconciliation fails, the recovery transaction rolls back (original
  accounts are kept), a ``failed`` marker is persisted, and claiming that order
  is rejected with ``recovery_failed`` (暂停发放该单工段); reports of an already
  issued claim and replays keep working.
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

RECOVERY_CLEAN = "clean"
RECOVERY_RECOVERED = "recovered"
RECOVERY_HELD = "held"
RECOVERY_FAILED = "failed"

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
        _upsert_recovery(conn, order_id, RECOVERY_CLEAN,
                         detail={"note": "本版新建工单，账目未受跨段误销影响"})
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
    recovery = ensure_recovered(order_id)
    with db.reader() as conn:
        return _serialize_order(conn, order_id, recovery=recovery)


def list_orders() -> list[dict]:
    with db.reader() as conn:
        rows = conn.execute("SELECT id FROM orders ORDER BY created_at DESC, id").fetchall()
        order_ids = [r["id"] for r in rows]
    result = []
    for order_id in order_ids:
        # Recovery is per order and marker-persisted; one legacy order being
        # reconciled never blocks reads/claims/reports of the others.
        recovery = ensure_recovered(order_id)
        with db.reader() as conn:
            result.append(_serialize_order(conn, order_id, recovery=recovery))
    return result


def get_recovery_status(order_id: str) -> dict:
    recovery = ensure_recovered(order_id)
    if recovery is None:
        raise ServiceError(404, "order_not_found", f"工单 {order_id} 不存在")
    return _recovery_dict(recovery)


def _serialize_order(conn, order_id: str, recovery: dict | None = None) -> dict:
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
        "recovery": _recovery_dict(recovery),
        "created_at": order["created_at"],
        "updated_at": order["updated_at"],
    }


def _recovery_dict(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {
        "status": row["status"],
        "open_claim_id": row["open_claim_id"],
        "staged_version": row["staged_version"],
        "activated_version": row["activated_version"],
        "error": row["error"],
        "detail": db.loads(row["detail"]) or {},
        "updated_at": row["updated_at"],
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
    recovery = ensure_recovered(order_id)
    with db.transaction() as conn:
        order = _read_order(conn, order_id)
        claims = _read_claims(conn, order_id)

        if request_id is not None:
            existing = next((c for c in claims if c["request_id"] == request_id), None)
            if existing is not None:
                return _claim_response(order, existing, reused=True)

        if recovery is not None and recovery["status"] == RECOVERY_FAILED:
            raise ServiceError(
                409, "recovery_failed",
                "旧单恢复失败，已保留原账；该工单工段暂停发放，请人工核对 SQLite 账目后再处理",
            )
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
    # Recovery is reconciled lazily on first contact; a held legacy order keeps
    # its open claim on the original list until that claim is settled.
    recovery = ensure_recovered(order_id)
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

        held_switch = (
            recovery is not None
            and recovery["status"] == RECOVERY_HELD
            and recovery["open_claim_id"] == claim_id
        )

        replan_info = None
        recovery_switch = None
        if completed:
            _apply_completion(conn, order_id, claim, claimed_pass)
            if held_switch:
                # 旧领段已按原指令结清（报工只划本段），此刻才换成恢复清单。
                recovery_switch = _finalize_held_recovery_completed(
                    conn, order_id, claim)
        else:
            replan_info = _apply_incomplete(conn, order_id, claim, claimed_pass)
            notice = replan_info["notice"]
            if held_switch:
                # _apply_incomplete 已经按恢复后的账目重排并换了清单版本。
                recovery_switch = _mark_recovery_recovered(
                    conn, order_id, replan_info["plan_version"],
                    settled="incomplete")
        if completed:
            notice = None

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
            "recovery": recovery_switch,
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
    # 针号按剪线段各自编号，两段针号可以重叠。报工只能划去「领工记录所指
    # 剪线段」内已确认补完的针位，绝不能把 covered 套用到其他剪线段。
    target_name = claimed_pass.get("segment")
    target = next((s for s in segments if s["name"] == target_name), None)
    if target is None:
        raise ServiceError(
            500, "segment_missing",
            f"领取记录 {claim['id']} 所指剪线段 {target_name!r} 不在工单中",
        )
    _strike_off([target], claimed_pass["covered"])
    conn.execute("UPDATE segments SET intervals=? WHERE order_id=? AND seq=?",
                 (db.dumps(target["intervals"]), order_id, target["seq"]))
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
         {"claim_id": claim["id"], "segment": target_name,
          "struck_off": claimed_pass["covered"]})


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


def _replan(conn, order_id: str, *, event_kind: str = "replanned",
            event_detail: dict | None = None) -> dict:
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
    detail = {"plan_version": next_version, "feasible": version["feasible"],
              "reason": outcome.reason,
              "remaining_threadings": order["remaining_threadings"]}
    if event_detail:
        detail.update(event_detail)
    _log(conn, order_id, event_kind, detail)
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


# --------------------------------------------------------------------- recovery


def _canonical_intervals(intervals: list) -> list[list[int]]:
    """Sort interval lists and merge overlapping/adjacent ranges."""

    pairs = sorted((int(a), int(b)) for a, b in intervals if int(b) >= int(a))
    merged: list[list[int]] = []
    for left, right in pairs:
        if merged and left <= merged[-1][1] + 1:
            if right > merged[-1][1]:
                merged[-1][1] = right
        else:
            merged.append([left, right])
    return merged


def _subtract_cuts(intervals: list[list[int]], cuts: list[list[int]]) -> list[list[int]]:
    pieces = [list(iv) for iv in intervals]
    for cut in cuts:
        pieces = [piece for iv in pieces for piece in _subtract(iv, list(cut))]
    return pieces


def _reconstruct_pending(segments: list[dict], claims: list[dict]) -> dict[str, list[list[int]]]:
    """Recover the true pending intervals of every segment from old accounts.

    Source of truth: the creation-time ``initial_intervals`` (the buggy build
    never rewrote them) minus the ``covered_broken_intervals`` of claims that
    were reported completed **for that same segment**.  A completed claim of
    another segment whose needle numbers coincide must never subtract here --
    that cross-segment subtraction was the bug being repaired.
    """

    completed_cuts_by_segment: dict[str, list[list[list[int]]]] = {}
    for claim in claims:
        if claim["report_completed"] != 1:
            continue
        try:
            payload = db.loads(claim["pass_payload"]) or {}
        except (ValueError, TypeError) as exc:
            raise ServiceError(
                500, "recovery_corrupt",
                f"领取记录 {claim['id']} 的工段数据损坏，无法恢复：{exc}",
            ) from exc
        name = payload.get("segment")
        cuts = payload.get("covered_broken_intervals") or []
        if not isinstance(name, str) or not isinstance(cuts, list):
            raise ServiceError(
                500, "recovery_corrupt",
                f"领取记录 {claim['id']} 的工段数据缺少剪线段或覆盖针位，无法恢复",
            )
        completed_cuts_by_segment.setdefault(name, []).append(cuts)

    reconstructed: dict[str, list[list[int]]] = {}
    for seg in segments:
        remaining = [list(iv) for iv in seg["initial_intervals"]]
        for cuts in completed_cuts_by_segment.get(seg["name"], []):
            remaining = _subtract_cuts(remaining, cuts)
        reconstructed[seg["name"]] = _canonical_intervals(remaining)
    return reconstructed


def _upsert_recovery(conn, order_id: str, status: str, *,
                     open_claim_id: int | None = None,
                     activated_version: int | None = None,
                     detail: dict | None = None,
                     error: str | None = None) -> None:
    now = _now()
    conn.execute(
        """INSERT INTO order_recovery
               (order_id, status, open_claim_id, staged_version, activated_version,
                detail, error, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(order_id) DO UPDATE SET
               status=excluded.status,
               open_claim_id=excluded.open_claim_id,
               staged_version=excluded.staged_version,
               activated_version=excluded.activated_version,
               detail=excluded.detail,
               error=excluded.error,
               updated_at=excluded.updated_at""",
        (order_id, status, open_claim_id, None, activated_version,
         db.dumps(detail or {}), error, now, now),
    )


def _read_recovery_row(conn, order_id: str):
    return conn.execute(
        "SELECT * FROM order_recovery WHERE order_id=?", (order_id,)
    ).fetchone()


def ensure_recovered(order_id: str) -> dict | None:
    """Reconcile a legacy order at most once; return its marker row as dict.

    Orders created by the fixed code carry a ``clean`` row at creation.  A
    legacy order without a marker is reconciled in one transaction.  On failure
    the recovery writes roll back (original accounts preserved) and a
    ``failed`` marker is persisted so claim issuance stays suspended across
    restarts.
    """

    with db.reader() as conn:
        row = _read_recovery_row(conn, order_id)
    if row is not None:
        return dict(row)

    try:
        with db.transaction() as conn:
            row = _read_recovery_row(conn, order_id)
            if row is not None:
                return dict(row)
            return _run_recovery(conn, order_id)
    except ServiceError as exc:
        if exc.code == "order_not_found":
            raise
        _persist_recovery_failure(order_id, exc)
    except Exception as exc:  # recovery bookkeeping must not 500 the read path
        _persist_recovery_failure(order_id, exc)

    with db.reader() as conn:
        row = _read_recovery_row(conn, order_id)
    return dict(row) if row is not None else None


def _persist_recovery_failure(order_id: str, exc: Exception) -> None:
    message = getattr(exc, "message", None) or str(exc) or exc.__class__.__name__
    code = getattr(exc, "code", "recovery_error")
    try:
        with db.transaction() as conn:
            _upsert_recovery(
                conn, order_id, RECOVERY_FAILED,
                detail={"code": code, "message": str(message)[:500]},
                error=str(message)[:500],
            )
            _log(conn, order_id, "recovery_failed",
                 {"code": code, "message": str(message)[:500]})
    except Exception:
        # The failed recovery transaction already rolled back, so the original
        # accounts are intact; nothing else we can do from here.
        pass


def _run_recovery(conn, order_id: str) -> dict:
    order = _read_order(conn, order_id)  # noqa: F841 - raises 404 when absent
    segments = _read_segments(conn, order_id)
    claims = _read_claims(conn, order_id)
    reconstructed = _reconstruct_pending(segments, claims)

    discrepancies = []
    for seg in segments:
        true_iv = reconstructed[seg["name"]]
        stored_iv = _canonical_intervals(seg["intervals"])
        if true_iv != stored_iv:
            discrepancies.append({
                "segment": seg["name"],
                "stored_pending": stored_iv,
                "restored_pending": true_iv,
            })

    if not discrepancies:
        # Accounts already agree with the creation records and own completions.
        _upsert_recovery(conn, order_id, RECOVERY_CLEAN,
                         detail={"affected": False})
        _log(conn, order_id, "recovery_checked", {"affected": False})
        return dict(_read_recovery_row(conn, order_id))

    # Corruption found: restore the wrongly struck needle positions.
    for seg in segments:
        conn.execute("UPDATE segments SET intervals=? WHERE order_id=? AND seq=?",
                     (db.dumps(reconstructed[seg["name"]]), order_id, seg["seq"]))

    detail: dict[str, Any] = {
        "affected": True,
        "discrepancies": discrepancies,
        "completed_claims": [c["id"] for c in claims if c["report_completed"] == 1],
        "open_claim_id": None,
    }
    open_claim = next((c for c in claims if c["reported_at"] is None), None)

    if open_claim is not None:
        # 有已领未报的段：当前清单版本保持不变，旧领段仍按原领段接报；
        # 等该领取记录结清后，report 流程再调用 _mark_recovery_recovered 换清单。
        detail["open_claim_id"] = open_claim["id"]
        _upsert_recovery(conn, order_id, RECOVERY_HELD,
                         open_claim_id=open_claim["id"], detail=detail)
        _log(conn, order_id, "recovery_restored", detail)
        _log(conn, order_id, "recovery_hold", {
            "open_claim_id": open_claim["id"],
            "plan_version": open_claim["plan_version"],
            "pass_seq": open_claim["pass_seq"],
            "note": "旧领段未报工，仍按原领段接报，结清后再换恢复清单",
        })
        return dict(_read_recovery_row(conn, order_id))

    # No open claim: re-plan against the remaining threading count now and
    # activate the recovered list.  Infeasibility flips the order to stopped.
    _log(conn, order_id, "recovery_restored", detail)
    replan = _replan(conn, order_id, event_kind="recovery_replanned",
                     event_detail={"recovery": True})
    _upsert_recovery(conn, order_id, RECOVERY_RECOVERED,
                     activated_version=replan["plan_version"],
                     detail={**detail, "replan": replan})
    _log(conn, order_id, "recovery_activated", {
        "plan_version": replan["plan_version"],
        "feasible": replan["feasible"],
        "reason": replan["reason"],
    })
    return dict(_read_recovery_row(conn, order_id))


def _mark_recovery_recovered(conn, order_id: str, plan_version: int, *,
                             settled: str) -> dict:
    row = _read_recovery_row(conn, order_id)
    open_claim_id = row["open_claim_id"] if row is not None else None
    _upsert_recovery(conn, order_id, RECOVERY_RECOVERED,
                     activated_version=plan_version,
                     detail={"settled_claim": open_claim_id, "settled": settled,
                             "activated_plan_version": plan_version})
    _log(conn, order_id, "recovery_switched", {
        "open_claim_id": open_claim_id, "settled": settled,
        "plan_version": plan_version,
    })
    return {"status": RECOVERY_RECOVERED, "open_claim_id": open_claim_id,
            "plan_version": plan_version}


def _finalize_held_recovery_completed(conn, order_id: str, claim: dict) -> dict:
    """Settle a held legacy open claim with completed=true, then switch lists."""

    # The original claimed segment is now settled via the fixed, segment-scoped
    # strike on the restored accounts; the old list is superseded and the
    # recovered re-plan (against the unchanged remaining threading budget)
    # becomes the current list.
    _close_plan(conn, order_id, claim["plan_version"])
    replan = _replan(conn, order_id, event_kind="recovery_replanned",
                     event_detail={"recovery": True, "after_claim": claim["id"],
                                   "settled": "completed"})
    if replan["pass_count"] == 0:
        conn.execute(
            "UPDATE orders SET status=?, machine_stopped=0, updated_at=? WHERE id=?",
            (STATUS_FINISHED, _now(), order_id),
        )
        replan["order_status"] = STATUS_FINISHED
    switch = _mark_recovery_recovered(conn, order_id, replan["plan_version"],
                                     settled="completed")
    switch.update({"feasible": replan["feasible"], "reason": replan["reason"],
                   "notice": replan["notice"], "pass_count": replan["pass_count"]})
    return switch


# ----------------------------------------------------------------------- misc


def _log(conn, order_id: str, kind: str, detail: dict) -> None:
    conn.execute(
        "INSERT INTO events (order_id, kind, detail, created_at) VALUES (?,?,?,?)",
        (order_id, kind, db.dumps(detail), _now()),
    )


def get_order_events(order_id: str) -> list[dict]:
    ensure_recovered(order_id)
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
