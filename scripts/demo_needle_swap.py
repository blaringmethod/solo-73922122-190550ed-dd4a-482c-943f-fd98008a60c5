#!/usr/bin/env python3
"""End-to-end demo: register a needle, claim, swap the needle mid-pass, settle
the late report against the original needle.

Intended for the ``/docs`` acceptance step: start the stack with
``docker compose up --build``, then run::

    python3 scripts/demo_needle_swap.py --base-url http://127.0.0.1:8000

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
    parser.add_argument("--stamp", default="DEMO",
                        help="针号前缀；同一针号只能登记一次，重复演示请换一个")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    n1 = f"{args.stamp}-N1"
    n2 = f"{args.stamp}-N2"

    status, n1_body = call(base, "POST", "/needles",
                           {"needle_no": n1, "walkable_needles": 10})
    print(f"登记旧针 {n1}: HTTP {status}, 可走针数={n1_body.get('walkable_needles')}, "
          f"余额={n1_body.get('balance')}")
    if status != 201:
        print(f"针号只能登记一次（{n1_body.get('detail')}），本次演示结束；"
              f"换一个 --stamp 再试")
        return 1
    order = {
        "piece_code": f"{args.stamp}-SWAP",
        "remaining_threadings": 4,
        "max_needles_per_pass": 100,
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
    print(f"创建工单: HTTP {status}, 工段={[(p['start'], p['end']) for p in created['plan']['passes']]}")
    order_id = created["id"]

    status, claim = call(base, "POST", f"/orders/{order_id}/claim", {})
    print(f"旧针领首段: HTTP {status}, 针={claim.get('needle_no')}, "
          f"占用={claim.get('reserved_needles')} 针（首尾都算）, "
          f"余额={claim.get('needle_balance_after')}")

    status, n2_body = call(base, "POST", "/needles",
                           {"needle_no": n2, "walkable_needles": 50})
    print(f"领段未报工期间换针 {n2}: HTTP {status}, 当前针={n2_body.get('needle_no')}, "
          f"余额={n2_body.get('balance')}")

    status, receipt = call(base, "POST", f"/orders/{order_id}/report",
                           {"claim_id": claim["claim_id"], "completed": False,
                            "walked_needles": 2})
    print(f"停机迟报（实走 2 针）: HTTP {status}, 结账针={receipt.get('needle_no')}, "
          f"扣账={receipt.get('charged_needles')}, 退回={receipt.get('needle_refunded')}, "
          f"旧针余额={receipt.get('needle_balance_after')}")
    print(f"重排: {receipt.get('replanned')}")

    status, n1_view = call(base, "GET", f"/needles/{n1}")
    print(f"查到旧针 {n1} 余额: {n1_view.get('balance')}（新针不受影响："
          f"{call(base, 'GET', f'/needles/{n2}')[1].get('balance')}）")

    status, next_claim = call(base, "POST", f"/orders/{order_id}/claim", {})
    print(f"下一段用当前针: HTTP {status}, 针={next_claim.get('needle_no')}")

    status, replay = call(base, "POST", f"/orders/{order_id}/report",
                          {"claim_id": claim["claim_id"], "completed": False,
                           "walked_needles": 2})
    print(f"报工重送: HTTP {status}, 原回执={replay.get('reused')}, "
          f"旧针余额仍为 {call(base, 'GET', f'/needles/{n1}')[1].get('balance')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
