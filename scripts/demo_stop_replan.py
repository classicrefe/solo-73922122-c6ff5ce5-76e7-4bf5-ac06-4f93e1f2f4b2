#!/usr/bin/env python3
"""End-to-end demo of the stop-and-re-plan flow against a running service.

Intended for the ``/docs`` acceptance step: start the stack with
``docker compose up --build``, then run::

    python3 scripts/demo_stop_replan.py --base-url http://127.0.0.1:8000

It only uses the standard library (urllib) so it runs from the host without
installing anything.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request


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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--threadings", type=int, default=2,
                        help="剩余穿线次数；2 次时第一次未收尾后重排只剩 1 次，必然无解")
    parser.add_argument("--max-needles-per-pass", type=int, default=8,
                        help="单次针数上限；8 时两处脱线只能分两次走针，重排无解")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    order = {
        "piece_code": "DEMO-STOP-REPLAN",
        "remaining_threadings": args.threadings,
        "max_needles_per_pass": args.max_needles_per_pass,
        "segments": [
            {
                "name": "S1",
                "length": 40,
                "broken_intervals": [
                    {"left": 5, "right": 8},
                    {"left": 25, "right": 27},
                ],
            }
        ],
    }

    status, created = call(base, "POST", "/orders", order)
    print(f"创建工单: HTTP {status}, 状态={created['status']}, "
          f"工段数={created['plan']['pass_count']}, "
          f"重扎完好针={created['plan']['total_good_needles_resewn']}")
    print("清单:", [(p["start"], p["end"]) for p in created["plan"]["passes"]])
    order_id = created["id"]

    status, claim = call(base, "POST", f"/orders/{order_id}/claim", {})
    print(f"领首段: HTTP {status}, 领取记录={claim['claim_id']}, "
          f"工段=[{claim['pass']['start']},{claim['pass']['end']}], "
          f"剩余穿线={claim['remaining_threadings']}（已扣 1 次）")

    status, blocked = call(base, "POST", f"/orders/{order_id}/claim", {})
    print(f"未报工再领: HTTP {status}, {blocked.get('detail')}")

    status, receipt = call(base, "POST", f"/orders/{order_id}/report",
                           {"claim_id": claim["claim_id"], "completed": False})
    print(f"停机未收尾报工: HTTP {status}, 订单状态={receipt['order_status']}, "
          f"停机={receipt['machine_stopped']}, 脱线保留={receipt['breaks_kept']}")
    print(f"重排结果: {receipt['replanned']}")
    if receipt["stop_notice"]:
        print(f"停工提示: {receipt['stop_notice']}")

    status, view = call(base, "GET", f"/orders/{order_id}")
    print(f"当前清单版本={view['plan']['version']} 可行={view['plan']['feasible']} "
          f"待补区间={view['progress']['pending_intervals']}")

    status, replay = call(base, "POST", f"/orders/{order_id}/report",
                          {"claim_id": claim["claim_id"], "completed": False})
    print(f"报工重送: HTTP {status}, 沿用原回执={replay['reused']}, "
          f"清单未再重排(版本={replay['plan_version']})")

    status, claim2 = call(base, "POST", f"/orders/{order_id}/claim", {})
    print(f"再次领工: HTTP {status}, "
          f"{claim2.get('detail', '') or ('新清单版本=' + str(claim2['plan_version']))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
