#!/usr/bin/env python3
"""End-to-end demo of legacy cross-segment overlap recovery.

Prerequisites
-------------
1. Start the stack:            ``docker compose up --build``
2. Seed the buggy-era database:
   ``docker compose exec repair python scripts/seed_legacy_recovery.py``
   (or ``python3 scripts/seed_legacy_recovery.py --db <path>`` for a local run)
3. Run this driver from the host (stdlib only)::

       python3 scripts/demo_recovery.py --base-url http://127.0.0.1:8000

It walks, with hard assertions:

* the seeded ``LEGACY-OVERLAP-OPEN`` order is reconciled on first GET: the
  wrongly erased S2 [5,8] interval is restored, recovery is ``held`` because
  claim 2 (S2's old [4,9] pass) is still unreported, and the current list
  stays at v1;
* a second, healthy order created over the same service still claims and
  reports normally while the legacy order is held;
* reporting the old open claim complete switches the order to the recovered
  v2 list ("结清后再换清单"); the remaining S2 pass is then claimed and
  completed -> finished;
* re-sending the old completed report returns the original receipt with
  ``reused=true``;
* the seeded ``LEGACY-OVERLAP-FINISHED`` order (early-closed by the bug) is
  restored and re-planned to a feasible v2 list and can be finished.

Restart idempotency is checked separately: restart the container/process and
GET the order again -- the plan version must not advance.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

OPEN_PIECE = "LEGACY-OVERLAP-OPEN"
FINISHED_PIECE = "LEGACY-OVERLAP-FINISHED"

failures: list[str] = []
checks = 0


def call(base: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def check(name: str, condition: bool, extra: object = None) -> None:
    global checks
    checks += 1
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {name}" + (f" -> {extra}" if extra is not None and not condition else ""))
    if not condition:
        failures.append(name)


def segment(view: dict, name: str) -> dict:
    return next(s for s in view["segments"] if s["name"] == name)


def reported_claim_ids(base: str, oid: str) -> list[int]:
    status, events = call(base, "GET", f"/orders/{oid}/events")
    assert status == 200, events
    return [e["detail"]["claim_id"] for e in events if e["kind"] == "reported_complete"]


def demo_open_order(base: str, oid: str) -> None:
    print(f"\n== 旧单 A：{OPEN_PIECE} ({oid}) —— 有已领未报的旧段 ==")
    status, view = call(base, "GET", f"/orders/{oid}")
    check("GET 旧单 200", status == 200, view)
    rec = view.get("recovery") or {}
    print("  recovery:", json.dumps(rec, ensure_ascii=False))
    check("恢复状态为 held（旧领段未结清）", rec.get("status") == "held", rec)
    check("held 记录指向未报领取记录", rec.get("open_claim_id") == view["open_claim"]["claim_id"],
          (rec, view.get("open_claim")))
    check("恢复期间当前清单仍是旧 v1（不提前换清单）", view["plan"]["version"] == 1,
          view["plan"]["version"])
    s1, s2 = segment(view, "S1"), segment(view, "S2")
    check("S1 自身已补完，待补为空", s1["pending_intervals"] == [], s1["pending_intervals"])
    check("S2 被误销的 [5,8] 已恢复，且保留 [25,27]",
          s2["pending_intervals"] == [[5, 8], [25, 27]], s2["pending_intervals"])
    check("未报旧领段仍是 S2 [4,9] 覆盖 [5,8]",
          view["open_claim"]["pass"]["segment"] == "S2"
          and [view["open_claim"]["pass"]["start"], view["open_claim"]["pass"]["end"]] == [4, 9]
          and view["open_claim"]["pass"]["covered_broken_intervals"] == [[5, 8]],
          view["open_claim"]["pass"])
    check("已耗穿线次数照记（初始 5 - 剩余 3 = 2）",
          view["progress"]["threadings_consumed"] == 2
          and view["remaining_threadings"] == 3, view["progress"])

    # --- Other orders keep working while this legacy order is held. ---
    print("\n-- 并行验证：恢复一张旧单时，其他工单照常领工/报工 --")
    healthy = {
        "piece_code": "DEMO-OTHER-WHILE-RECOVERY",
        "remaining_threadings": 2,
        "max_needles_per_pass": 100,
        "segments": [{"name": "S9", "length": 20,
                      "broken_intervals": [{"left": 10, "right": 12}]}],
    }
    status, other = call(base, "POST", "/orders", healthy)
    check("其他工单创建 201", status == 201, other)
    oother = other["id"]
    status, c = call(base, "POST", f"/orders/{oother}/claim", {})
    check("其他工单领工成功", status == 200 and c["pass"]["segment"] == "S9", (status, c))
    status, r = call(base, "POST", f"/orders/{oother}/report",
                     {"claim_id": c["claim_id"], "completed": True})
    check("其他工单报工结单成功", status == 200 and r["order_status"] == "finished",
          (status, r))

    # --- Settle the old open claim against its original pass. ---
    open_claim_id = view["open_claim"]["claim_id"]
    print(f"\n-- 恢复后报完旧领段：report claim {open_claim_id} completed=true --")
    status, receipt = call(base, "POST", f"/orders/{oid}/report",
                           {"claim_id": open_claim_id, "completed": True})
    check("旧领段报工 200", status == 200, (status, receipt))
    check("回执只划本段覆盖 [[5,8]]",
          receipt.get("struck_off_intervals") == [[5, 8]], receipt)
    sw = receipt.get("recovery") or {}
    check("结清后切换到恢复清单（recovery.recovered, v2）",
          sw.get("status") == "recovered" and sw.get("plan_version") == 2, sw)
    check("报工后订单继续 running（还有 S2 [25,27]）",
          receipt.get("order_status") == "running", receipt.get("order_status"))

    status, view2 = call(base, "GET", f"/orders/{oid}")
    check("查单显示当前清单 v2", view2["plan"]["version"] == 2, view2["plan"]["version"])
    check("v2 清单只剩 S2 [24,28] 覆盖 [25,27]",
          [(p["segment"], p["start"], p["end"]) for p in view2["plan"]["passes"]]
          == [("S2", 24, 28)], view2["plan"]["passes"])
    check("恢复标记 activated_version=2",
          (view2.get("recovery") or {}).get("activated_version") == 2,
          view2.get("recovery"))
    check("S2 待补仅剩 [25,27]",
          segment(view2, "S2")["pending_intervals"] == [[25, 27]],
          segment(view2, "S2")["pending_intervals"])

    status, claim2 = call(base, "POST", f"/orders/{oid}/claim", {})
    check("恢复清单可再领（v2 首段 S2 [24,28]）",
          status == 200 and claim2["plan_version"] == 2
          and claim2["pass"]["segment"] == "S2"
          and [claim2["pass"]["start"], claim2["pass"]["end"]] == [24, 28],
          (status, claim2))
    status, done = call(base, "POST", f"/orders/{oid}/report",
                        {"claim_id": claim2["claim_id"], "completed": True})
    check("v2 末段报完，旧单结清 finished",
          status == 200 and done["order_status"] == "finished", (status, done))

    # --- Re-send the old completed report: original receipt, reused. ---
    old_ids = reported_claim_ids(base, oid)
    check("流水里能找到旧的已完工领段", bool(old_ids), old_ids)
    if old_ids:
        old_cid = old_ids[0]
        status, replay = call(base, "POST", f"/orders/{oid}/report",
                             {"claim_id": old_cid, "completed": True})
        check(f"重送旧报工 claim {old_cid} 返回原回执 reused=true",
              status == 200 and replay.get("reused") is True
              and replay.get("plan_version") == 1
              and replay.get("struck_off_intervals") == [[5, 8]],
              (status, replay))

    status, rec = call(base, "GET", f"/orders/{oid}/recovery")
    check("GET /recovery 可核对恢复状态", status == 200 and rec["status"] == "recovered",
          (status, rec))


def demo_finished_order(base: str, oid: str) -> None:
    print(f"\n== 旧单 B：{FINISHED_PIECE} ({oid}) —— 被误销后提前结单 ==")
    status, view = call(base, "GET", f"/orders/{oid}")
    check("GET 提前结单旧单 200", status == 200, view)
    rec = view.get("recovery") or {}
    check("无未报领段：恢复即重排并激活 recovered",
          rec.get("status") == "recovered" and rec.get("activated_version") == 2, rec)
    check("被提前结单的订单回到 running", view["status"] == "running", view["status"])
    check("恢复清单 v2 可行且含 S2 [4,9]",
          view["plan"]["version"] == 2 and view["plan"]["feasible"] is True
          and [(p["segment"], p["start"], p["end"]) for p in view["plan"]["passes"]]
          == [("S2", 4, 9)], view["plan"])
    check("S2 的 [5,8] 被恢复为待补",
          segment(view, "S2")["pending_intervals"] == [[5, 8]],
          segment(view, "S2")["pending_intervals"])

    status, c = call(base, "POST", f"/orders/{oid}/claim", {})
    check("恢复后可领 S2 旧针位段",
          status == 200 and c["plan_version"] == 2 and c["pass"]["segment"] == "S2",
          (status, c))
    status, r = call(base, "POST", f"/orders/{oid}/report",
                     {"claim_id": c["claim_id"], "completed": True})
    check("补完 S2 后订单真正 finished",
          status == 200 and r["order_status"] == "finished", (status, r))

    old_ids = reported_claim_ids(base, oid)
    if old_ids:
        status, replay = call(base, "POST", f"/orders/{oid}/report",
                              {"claim_id": old_ids[0], "completed": True})
        check("旧报工重送仍拿原回执 reused=true（原回执曾记 finished）",
              status == 200 and replay.get("reused") is True
              and replay.get("order_status") == "finished", (status, replay))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    status, _ = call(base, "GET", "/health")
    if status != 200:
        print(f"服务不可用：{base}/health -> HTTP {status}。请先 docker compose up --build。")
        return 2

    status, orders = call(base, "GET", "/orders")
    if status != 200:
        print(f"无法列出工单：HTTP {status} {orders}")
        return 2
    by_piece = {o["piece_code"]: o["id"] for o in orders}
    open_id = by_piece.get(OPEN_PIECE)
    finished_id = by_piece.get(FINISHED_PIECE)
    if not open_id and not finished_id:
        print("未发现旧库演示工单。请先运行：")
        print("  docker compose exec repair python scripts/seed_legacy_recovery.py")
        print("（本地直跑：python3 scripts/seed_legacy_recovery.py --db /data/repair.db）")
        return 2

    if open_id:
        demo_open_order(base, open_id)
    if finished_id:
        demo_finished_order(base, finished_id)

    print(f"\n核对完成：{checks} 项检查，{len(failures)} 项失败。")
    if failures:
        print("失败项：" + "；".join(failures))
        return 1
    print("全部通过。重启服务（docker compose restart）后再 GET 旧单，")
    print("清单版本应保持不变（恢复只换一次清单，重启不重复换清单）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
