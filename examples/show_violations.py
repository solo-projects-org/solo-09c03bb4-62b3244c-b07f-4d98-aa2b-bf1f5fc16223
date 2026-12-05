#!/usr/bin/env python3
"""把 GET /api/v1/months/{month}/violations 的响应压成可读表格。

用法：
    curl -sS http://127.0.0.1:8000/api/v1/months/2026-11/violations \
        | python3 examples/show_violations.py
也可直接传 URL：
    python3 examples/show_violations.py http://127.0.0.1:8000/api/v1/months/2026-11/violations
"""

from __future__ import annotations

import json
import sys
import urllib.request


def main() -> int:
    if len(sys.argv) > 1:
        with urllib.request.urlopen(sys.argv[1], timeout=10) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))
    else:
        data = json.load(sys.stdin)

    print(
        f"月份 {data.get('month')} | 口径 basis={data.get('basis')} | "
        f"违规工单 {data.get('count')} 单"
    )
    print("-" * 78)
    for order in data.get("orders", []):
        evidence = order.get("minimal_evidence") or []
        if evidence:
            ev_text = " ; ".join(
                f"{r['before_event_no']} < {r['after_event_no']}" for r in evidence
            )
        else:
            ev_text = "（空集：单凭日志即可定案）"
        print(
            f"* {order['order_no']}  [{order.get('conviction')}]  "
            f"事件数={order.get('event_count')}  最小补证={order.get('minimal_evidence_size')} 条"
        )
        print(f"    凭据: {ev_text}")
        pkg = order.get("conviction_package") or {}
        violations = pkg.get("violations") or []
        for v in violations[:3]:
            print(
                f"    违规点: 放行 {v['release_event_no']} @序{v['position_in_order']} "
                f"-> {v['reason']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
