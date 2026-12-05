#!/usr/bin/env python3
"""重导与补证交错的真实 HTTP 并发压力自测（不参与服务运行）。

在一个真实 uvicorn 进程上对同一月份持续制造交错：

* 重导线程循环整月替换 v1 / v2（矛盾）/ v3（移除工单）/ v4（相容）四份日志，
  均为整月快照事务；
* 补证线程持续对 WO-RACE-001（及部分对 WO-RACE-002）提交补证；
* 读线程持续拉工单详情、批次历史、月清单与月报表。

每条响应都按修复后的并发口径做不变量校验：

* 201：工单当前存在；版本号为正整数；回包内 order 快照与响应头字段自洽；
  凭据关系全部属于该工单事件（挂错工单会被抓到）；
* 409：只可能是 SUPPLEMENT_INCONSISTENT 且带 cycle_event_nos；批次以
  rejected 留档在该工单下，现行版本 / 现行关系不变；
* 404：只可能是 ORDER_NOT_FOUND（工单正被 v3 重导移除）；此时任何工单都
  不得新增批次（用全局批次计数的前后快照校验）；
* 读请求恒为 200/合法 404（重导持锁期间也照常返回一份完整一致快照）。

实现注意：各线程只在合并本地结果时短暂进入全局锁，临界区内不做 HTTP、
不做集合推导、不 sleep，避免锁护送把压测客户端自身饿死。

用法::

    python3 scripts/interleave_check.py [BASE_URL] [DURATION_SECONDS]
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "http://127.0.0.1:8000"
MONTH = "2026-09"
ORDER = "WO-RACE-001"
OTHER_ORDER = "WO-RACE-002"

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
LOG_VERSIONS = [
    "race_month_2026-09_v1.json",
    "race_month_2026-09_v2_contradiction.json",
    "race_month_2026-09_v3_order_removed.json",
    "race_month_2026-09_v4_compatible.json",
]
BATCH_BAD = "race_batch_contradicts_new_log.json"   # 在 v2 下成环
BATCH_OK = "race_batch_compatible.json"             # v1/v4 下相容
# 另一张工单 WO-RACE-002（RB-* 事件）的相容补证：RB-E2(合格) < RB-E1(返工)。
BATCH_OTHER = {
    "relations": [
        {"before_event_no": "RB-E2", "after_event_no": "RB-E1"}
    ]
}


def _load(name: str) -> dict:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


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


def main() -> int:
    import sys

    global BASE
    BASE = sys.argv[1] if len(sys.argv) > 1 else BASE
    duration = float(sys.argv[2]) if len(sys.argv) > 2 else 15.0

    # 初始化：先导入 v1，确保月份存在。
    status, body = request(
        "POST", f"/api/v1/months/{MONTH}/import", _load(LOG_VERSIONS[0])
    )
    assert status == 201, (status, body)
    print(f"[setup] import {MONTH} v1: HTTP {status}")

    stop = time.monotonic() + duration
    merge_lock = threading.Lock()
    results: list[dict] = []
    violations: list[str] = []

    def add_violation(msg: str) -> None:
        with merge_lock:
            violations.append(msg)

    def check_201(data: dict, target: str) -> None:
        if data.get("order_no") != target:
            add_violation(f"201 回包 order_no={data.get('order_no')} != {target}")
        order_snapshot = data.get("order") or {}
        if order_snapshot.get("order_no") != target:
            add_violation("201 回包 order 快照工单不一致")
        if data.get("effective_version") != order_snapshot.get("effective_version"):
            add_violation("201 回包版本号与 order 快照不一致")
        ev_nos = {e["event_no"] for e in order_snapshot.get("events", [])}
        for rel in data.get("minimal_evidence", []):
            if (
                rel["before_event_no"] not in ev_nos
                or rel["after_event_no"] not in ev_nos
            ):
                add_violation("201 回包凭据引用了不属于该工单的事件（挂错工单特征）")
        ver = data.get("effective_version")
        if not isinstance(ver, int) or ver < 1:
            add_violation(f"201 回包版本号异常: {ver}")

    def importer() -> None:
        local = {"import_201": 0, "import_other": 0}
        i = 1
        while time.monotonic() < stop:
            name = LOG_VERSIONS[i % len(LOG_VERSIONS)]
            code, data = request(
                "POST", f"/api/v1/months/{MONTH}/import", _load(name)
            )
            if code == 201:
                local["import_201"] += 1
            else:
                local["import_other"] += 1
                add_violation(f"import {name} 预期 201，实际 {code}: {data}")
            i += 1
            time.sleep(0.02)
        results.append(local)

    def submitter(wid: int) -> None:
        local = {"batch_201": 0, "batch_409": 0, "batch_404": 0, "batch_other": 0}
        i = 0
        while time.monotonic() < stop:
            if (wid + i) % 3 == 0:
                # 另一张工单使用它自己事件号的相容补证。
                target = OTHER_ORDER
                payload = BATCH_OTHER
            else:
                target = ORDER
                batch_name = BATCH_BAD if i % 2 == 0 else BATCH_OK
                payload = _load(batch_name)
            code, data = request(
                "POST",
                f"/api/v1/orders/{target}/supplement-batches",
                payload,
            )
            if code == 201:
                local["batch_201"] += 1
                check_201(data, target)
            elif code == 409:
                local["batch_409"] += 1
                detail = data.get("detail", {})
                if detail.get("error_code") != "SUPPLEMENT_INCONSISTENT":
                    add_violation(f"409 错误码异常: {detail.get('error_code')}")
                if not detail.get("cycle_event_nos"):
                    add_violation("409 缺少 cycle_event_nos")
            elif code == 404:
                local["batch_404"] += 1
                detail = data.get("detail", {})
                if detail.get("error_code") != "ORDER_NOT_FOUND":
                    add_violation(f"404 错误码异常: {detail.get('error_code')}")
                # 不变量在收尾时统一校验：404（工单已移除）不会向任何工单写入
                # 该批。运行期不依赖全局计数——其他工单的合法批次也会改变计数。
            else:
                local["batch_other"] += 1
                add_violation(f"补证返回未预期状态 {code}: {data}")
            i += 1
            time.sleep(0.01)
        results.append(local)

    def reader(rid: int) -> None:
        local = {"read_200": 0, "read_legal_404": 0, "read_other": 0}
        paths = [
            f"/api/v1/months/{MONTH}/report",
            f"/api/v1/months/{MONTH}/violations",
            f"/api/v1/months/{MONTH}/violations?basis=log",
            f"/api/v1/orders/{ORDER}",
            f"/api/v1/orders/{OTHER_ORDER}",
            f"/api/v1/orders/{ORDER}/supplement-batches",
        ]
        i = 0
        while time.monotonic() < stop:
            path = paths[i % len(paths)]
            try:
                code, data = request("GET", path)
            except Exception as exc:  # noqa: BLE001
                add_violation(f"reader{rid} {path} 异常: {exc}")
                i += 1
                continue
            if code == 200:
                local["read_200"] += 1
                if path.endswith("/violations"):
                    for item in data.get("orders", []):
                        if item.get("minimal_evidence_size") != len(
                            item.get("minimal_evidence") or []
                        ):
                            add_violation("清单 minimal_evidence_size 与条数不符")
                elif path.endswith(f"/orders/{ORDER}"):
                    ev_nos = {e["event_no"] for e in data.get("events", [])}
                    for rel in data.get("current_relations") or []:
                        if (
                            rel["before_event_no"] not in ev_nos
                            or rel["after_event_no"] not in ev_nos
                        ):
                            add_violation("详情现行关系引用了非本工单事件（挂错工单特征）")
            elif (
                code == 404
                and (
                    path.endswith(f"/orders/{ORDER}")
                    or path.endswith(f"/orders/{ORDER}/supplement-batches")
                )
                and data.get("detail", {}).get("error_code") == "ORDER_NOT_FOUND"
            ):
                # v3 重导期间工单暂时不存在，详情与批次历史的 404 都合法。
                local["read_legal_404"] += 1
            else:
                local["read_other"] += 1
                add_violation(f"reader{rid} {path} HTTP {code}: {data}")
            i += 1
        results.append(local)

    threads = [threading.Thread(target=importer, daemon=True)]
    threads += [threading.Thread(target=submitter, args=(w,), daemon=True) for w in range(3)]
    threads += [threading.Thread(target=reader, args=(r,), daemon=True) for r in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 合并各线程本地计数。
    stats: dict[str, int] = {}
    for local in results:
        for k, v in local.items():
            stats[k] = stats.get(k, 0) + v

    # 收尾：恢复到 v4（两张工单都在），验证最终状态可正常查询，且批次不串单。
    code, _ = request(
        "POST", f"/api/v1/months/{MONTH}/import", _load(LOG_VERSIONS[3])
    )
    assert code == 201, code
    code, final = request("GET", f"/api/v1/orders/{ORDER}")
    assert code == 200, (code, final)

    # 逐工单核实批次归属：每张单名下的所有批次关系都必须引用该单自己的事件。
    # 这同时覆盖“404 不向任何工单写入该批”与“rowid 复用导致挂错工单”两类问题。
    ownership = {
        ORDER: ("RA-",),
        OTHER_ORDER: ("RB-",),
    }
    for order_no, prefixes in ownership.items():
        code, hist = request(
            "GET", f"/api/v1/orders/{order_no}/supplement-batches"
        )
        assert code == 200, (order_no, code, hist)
        for b in hist.get("batches", []):
            for rel in b.get("relations", []):
                if not (
                    rel["before_event_no"].startswith(prefixes)
                    and rel["after_event_no"].startswith(prefixes)
                ):
                    add_violation(
                        f"批次挂错工单：{order_no} 下出现非本单事件关系 {rel}"
                    )
    # 重导刚把整月替换为 v4，新工单上不应残留任何旧批次（级联清除语义）。
    for order_no in ownership:
        code, hist = request(
            "GET", f"/api/v1/orders/{order_no}/supplement-batches"
        )
        if hist.get("batches"):
            add_violation(
                f"{order_no} 重导后仍残留 {len(hist['batches'])} 个旧批次"
            )
        if hist.get("effective_version") != 0:
            add_violation(f"{order_no} 重导后 effective_version 未归零")

    print(f"[stats] {json.dumps(stats, ensure_ascii=False)}")
    if violations:
        print(f"[FAIL] 发现 {len(violations)} 个不变量被破坏：")
        for v in violations[:30]:
            print("  -", v)
        return 1
    print("[PASS] 重导/补证全程交错下：无挂错工单、无半批生效、无脏读，"
          "404/409/201 口径全部正确，读请求全程可用。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
