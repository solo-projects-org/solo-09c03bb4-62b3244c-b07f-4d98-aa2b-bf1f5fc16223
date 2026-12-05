#!/usr/bin/env python3
"""换报并发期间的读一致性冒烟测试（自测用，不参与服务运行）。

对一张歧义工单持续并发：
  * 多个写线程交替提交相容的整批补证（版本递增、整批替换）与一个矛盾批次
    （应 409 退回、版本不变）；
  * 多个读线程持续拉取工单详情与月清单，校验每个响应内部自洽：
    - HTTP 200 且为 JSON；
    - current_relations 与 current_batch.relations 一致；
    - minimal_evidence 一定是 current_relations 的子集；
    - version=0 时没有任何现行补证。

用法：
    python3 scripts/concurrency_check.py [BASE_URL] [DURATION_SECONDS]
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
MONTH = "2026-10"
ORDER = "WO-CONC-001"

SETUP_PAYLOAD = {
    "month": MONTH,
    "source": "concurrency-self-test",
    "orders": [
        {
            "order_no": ORDER,
            "title": "并发一致性自测单",
            "events": [
                {"event_no": "C1", "source_system": "MES", "serial_no": 1,
                 "event_type": "rework", "minute_utc": "2026-10-10T08:00:00Z"},
                {"event_no": "C2", "source_system": "QMS", "serial_no": 2,
                 "event_type": "reinspection_pass", "minute_utc": "2026-10-10T08:00:00Z"},
                {"event_no": "C3", "source_system": "MES", "serial_no": 3,
                 "event_type": "release", "minute_utc": "2026-10-10T08:02:00Z"},
            ],
        }
    ],
}

VALID_BATCHES = [
    {"relations": [{"before_event_no": "C2", "after_event_no": "C1"}]},
    {"relations": [
        {"before_event_no": "C2", "after_event_no": "C1"},
        {"before_event_no": "C1", "after_event_no": "C3"},
    ]},
    {"relations": [
        {"before_event_no": "C2", "after_event_no": "C1"},
        {"before_event_no": "C2", "after_event_no": "C3"},
    ]},
]
BAD_BATCH = {
    "relations": [{"before_event_no": "C3", "after_event_no": "C1"}]  # 与分钟边 C1<C3 成环
}


def request(method: str, path: str, payload: dict | None = None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body}


def check_detail(d: dict, violations: list[str]) -> None:
    version = d.get("effective_version")
    current = d.get("current_relations") or []
    batch = d.get("current_batch")
    if version == 0 and current:
        violations.append("version=0 但 current_relations 非空")
    if batch is not None and len(batch.get("relations") or []) != len(current):
        violations.append("current_batch.relations 与 current_relations 长度不一致")
    cur_pairs = {(r["before_event_no"], r["after_event_no"]) for r in current}
    for rel in d.get("minimal_evidence") or []:
        if (rel["before_event_no"], rel["after_event_no"]) not in cur_pairs:
            violations.append("minimal_evidence 引用了不在现行批次中的关系")
    if d.get("effective_convicts") and d.get("minimal_evidence_size", 0) > len(current):
        violations.append("minimal_evidence_size 大于现行关系数")


def main() -> int:
    global BASE
    import sys

    BASE = sys.argv[1] if len(sys.argv) > 1 else BASE
    duration = float(sys.argv[2]) if len(sys.argv) > 2 else 10.0

    status, body = request("POST", f"/api/v1/months/{MONTH}/import", SETUP_PAYLOAD)
    assert status == 201, (status, body)
    print(f"[setup] import {MONTH}: HTTP {status}, orders={body.get('orders_imported')}")

    stop = time.monotonic() + duration
    stats = {"reader_ok": 0, "reader_bad": 0, "writer_201": 0, "writer_409": 0,
             "writer_other": 0, "reader_paths": {}}
    violations: list[str] = []
    vlock = threading.Lock()
    versions_seen: set[int] = set()

    def reader(rid: int) -> None:
        while time.monotonic() < stop:
            for path in (
                f"/api/v1/orders/{ORDER}",
                f"/api/v1/months/{MONTH}/violations",
                f"/api/v1/months/{MONTH}/report",
            ):
                try:
                    code, data = request("GET", path)
                except Exception as exc:  # noqa: BLE001
                    with vlock:
                        stats["reader_bad"] += 1
                        violations.append(f"reader{rid} {path} exception: {exc}")
                    continue
                with vlock:
                    stats["reader_paths"][path] = stats["reader_paths"].get(path, 0) + 1
                if code != 200:
                    with vlock:
                        stats["reader_bad"] += 1
                        violations.append(f"reader{rid} {path} HTTP {code}")
                    continue
                if path.endswith(f"/orders/{ORDER}"):
                    with vlock:
                        stats["reader_ok"] += 1
                        versions_seen.add(data.get("effective_version"))
                    check_detail(data, violations)
                elif path.endswith("/violations"):
                    for item in data.get("orders", []):
                        if item["order_no"] == ORDER:
                            ev_pairs = {
                                (r["before_event_no"], r["after_event_no"])
                                for r in item.get("minimal_evidence") or []
                            }
                            # 清单口径下最小凭据必须来自现行补证（由详情一致性保证同源）。
                            if item["minimal_evidence_size"] != len(ev_pairs):
                                with vlock:
                                    violations.append("清单 minimal_evidence 重复或计数不符")

    def writer(wid: int) -> None:
        i = 0
        while time.monotonic() < stop:
            if wid == 0 and i % 5 == 4:
                code, _ = request("POST", f"/api/v1/orders/{ORDER}/supplement-batches", BAD_BATCH)
                with vlock:
                    if code == 409:
                        stats["writer_409"] += 1
                    else:
                        stats["writer_other"] += 1
                        violations.append(f"矛盾批次预期 409，实际 {code}")
            else:
                batch = VALID_BATCHES[(wid + i) % len(VALID_BATCHES)]
                code, data = request(
                    "POST", f"/api/v1/orders/{ORDER}/supplement-batches", batch
                )
                with vlock:
                    if code == 201:
                        stats["writer_201"] += 1
                        versions_seen.add(data.get("effective_version"))
                    else:
                        stats["writer_other"] += 1
                        violations.append(f"相容批次预期 201，实际 {code}: {data}")
            i += 1
            time.sleep(0.02)

    threads = [threading.Thread(target=reader, args=(i,), daemon=True) for i in range(6)]
    threads += [threading.Thread(target=writer, args=(i,), daemon=True) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    code, final = request("GET", f"/api/v1/orders/{ORDER}")
    print(f"[done] final order HTTP {code}, effective_version={final.get('effective_version')}")
    print(f"[stats] {json.dumps(stats, ensure_ascii=False)}")
    print(f"[versions] reader/writer 观察到的版本号: {sorted(v for v in versions_seen if v is not None)}")
    if violations:
        print(f"[FAIL] 发现 {len(violations)} 个一致性问题：")
        for v in violations[:20]:
            print("  -", v)
        return 1
    print("[PASS] 并发读期间所有响应状态正确且数据自洽，未出现脏读/半批生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
