"""API 端到端测试：导入 -> 日志口径清单 -> 换报 -> 退回 -> 最小凭据。"""

from __future__ import annotations

import json
from pathlib import Path

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"


def example_payload(name: str) -> dict:
    return json.loads((EXAMPLES_DIR / name).read_text(encoding="utf-8"))


NOV_VIOLATIONS_LOG = {
    "WO-2026-11-001",
    "WO-2026-11-004",
    "WO-2026-11-007",
}


def _violation_map(resp_json: dict) -> dict[str, dict]:
    return {o["order_no"]: o for o in resp_json["orders"]}


def test_health_and_root(client):
    r = client.get("/healthz")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ok"
    r = client.get("/")
    assert r.status_code == 200
    assert "/api/v1/months/{month}/violations" in r.json()["endpoints"]["month_violations"]


def test_import_sample_months(client, nov_payload, dec_payload):
    r = client.post("/api/v1/months/2026-11/import", json=nov_payload)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["orders_imported"] == 7
    assert body["events_imported"] == 32
    assert body["replaced_existing_month"] is False

    r2 = client.post("/api/v1/months/2026-12/import", json=dec_payload)
    assert r2.status_code == 201, r2.text
    assert r2.json()["orders_imported"] == 2
    assert r2.json()["events_imported"] == 4


def test_log_basis_monthly_list_with_empty_witness(client, nov_payload, dec_payload):
    client.post("/api/v1/months/2026-11/import", json=nov_payload)
    client.post("/api/v1/months/2026-12/import", json=dec_payload)
    r = client.get("/api/v1/months/2026-11/violations?basis=log")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["basis"] == "log"
    assert set(_violation_map(data)) == NOV_VIOLATIONS_LOG

    for order_no, item in _violation_map(data).items():
        assert item["minimal_evidence"] == []
        assert item["minimal_evidence_size"] == 0
        assert item["conviction"] == "log"
        assert item["conviction_package"]["violations"]

    by = _violation_map(data)
    v001 = by["WO-2026-11-001"]["conviction_package"]["violations"][0]
    assert v001["release_event_no"] == "1101-E2"
    assert v001["reason"] == "release_without_any_reinspection_pass"

    v007 = by["WO-2026-11-007"]["conviction_package"]["violations"][0]
    assert v007["release_event_no"] == "1107-E7"
    assert v007["reason"] == "rework_after_last_qualified_pass_before_release"
    assert v007["controlling_event_no"] == "1107-E6"

    # 12 月只有单独放行的 1201-E1 被定案，合规单 12-002 不在清单。
    r12 = client.get("/api/v1/months/2026-12/violations?basis=log")
    assert set(_violation_map(r12.json())) == {"WO-2026-12-001"}


def test_default_effective_list_equals_log_before_any_batch(client, nov_payload):
    client.post("/api/v1/months/2026-11/import", json=nov_payload)
    r = client.get("/api/v1/months/2026-11/violations")
    assert r.status_code == 200
    assert set(_violation_map(r.json())) == NOV_VIOLATIONS_LOG


def test_month_report_diagnostics(client, nov_payload):
    client.post("/api/v1/months/2026-11/import", json=nov_payload)
    r = client.get("/api/v1/months/2026-11/report")
    assert r.status_code == 200, r.text
    report = r.json()
    assert report["order_count"] == 7
    assert report["summary"] == {
        "log_alone_definite_violations": 3,
        "effective_definite_violations": 3,
        "not_convicted_under_effective": 4,
    }
    by = {o["order_no"]: o for o in report["orders"]}
    compliant_005 = by["WO-2026-11-005"]
    assert compliant_005["log_alone_convicts"] is False
    assert compliant_005["effective_convicts"] is False
    assert [e["event_no"] for e in compliant_005["log_compliant_example"]] == [
        "1105-E1", "1105-E2", "1105-E3", "1105-E4", "1105-E5", "1105-E6"
    ]
    # 002 在日志下存在合规顺序 R<P<L，可作为“不能单凭日志定案”的证据。
    o002 = by["WO-2026-11-002"]
    assert o002["log_alone_convicts"] is False
    assert [e["event_no"] for e in o002["log_compliant_example"]] == [
        "1102-E1", "1102-E2", "1102-E3"
    ]


def test_submit_1102_one_relation_minimal_witness(client, nov_payload):
    client.post("/api/v1/months/2026-11/import", json=nov_payload)
    payload = example_payload("batch_1102_convict.json")
    r = client.post(
        "/api/v1/orders/WO-2026-11-002/supplement-batches", json=payload
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "accepted"
    assert body["effective_version"] == 1
    assert body["effective_convicts"] is True
    assert body["log_alone_convicts"] is False
    assert body["minimal_evidence_size"] == 1
    assert body["minimal_evidence"][0]["before_event_no"] == "1102-E2"
    assert body["minimal_evidence"][0]["after_event_no"] == "1102-E1"

    detail = client.get("/api/v1/orders/WO-2026-11-002").json()
    assert detail["effective_version"] == 1
    assert detail["current_batch"]["status"] == "accepted"
    pkg = detail["conviction_package"]
    assert [s["event_no"] for s in pkg["proof_sequence"]] == [
        "1102-E2", "1102-E1", "1102-E3"
    ]
    assert pkg["violations"][0]["release_event_no"] == "1102-E3"

    listing = client.get("/api/v1/months/2026-11/violations").json()
    item = _violation_map(listing)["WO-2026-11-002"]
    assert item["conviction"] == "supplement"
    assert item["minimal_evidence_size"] == 1


def test_submit_1103_chain_minimal_is_two_drops_redundant(client, nov_payload):
    client.post("/api/v1/months/2026-11/import", json=nov_payload)
    payload = example_payload("batch_1103_chain.json")
    r = client.post(
        "/api/v1/orders/WO-2026-11-003/supplement-batches", json=payload
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["minimal_evidence_size"] == 2
    pairs = {
        (x["before_event_no"], x["after_event_no"])
        for x in body["minimal_evidence"]
    }
    assert pairs == {("1103-E1", "1103-E2"), ("1103-E2", "1103-E3")}
    assert ("1103-E1", "1103-E3") not in pairs

    detail = client.get("/api/v1/orders/WO-2026-11-003").json()
    # 现行批次仍完整保留 3 条（整批生效，最小子集只是定案取用）。
    assert len(detail["current_relations"]) == 3
    assert detail["minimal_evidence_size"] == 2


def test_contradictory_batch_rejected_and_queries_unchanged(client, nov_payload):
    client.post("/api/v1/months/2026-11/import", json=nov_payload)

    before = client.get("/api/v1/orders/WO-2026-11-006").json()
    assert before["effective_version"] == 0
    assert before["current_relations"] == []
    assert before["effective_convicts"] is False

    bad = example_payload("batch_1106_contradictory.json")
    r = client.post(
        "/api/v1/orders/WO-2026-11-006/supplement-batches", json=bad
    )
    assert r.status_code == 409, r.text
    err = r.json()["detail"]
    assert err["error_code"] == "SUPPLEMENT_INCONSISTENT"
    assert {"1106-E1", "1106-E3"} <= set(err["cycle_event_nos"])
    assert err["effective_version"] == 0
    assert err["effective_relations"] == []

    after = client.get("/api/v1/orders/WO-2026-11-006").json()
    assert after["effective_version"] == 0
    assert after["current_batch"] is None
    assert after["current_relations"] == []
    assert after["effective_convicts"] is False
    # 退回的批次留有审计记录，但状态为 rejected。
    history = client.get(
        "/api/v1/orders/WO-2026-11-006/supplement-batches"
    ).json()
    assert history["effective_version"] == 0
    assert len(history["batches"]) == 1
    assert history["batches"][0]["status"] == "rejected"
    assert history["batches"][0]["reason"]

    listing = client.get("/api/v1/months/2026-11/violations").json()
    assert "WO-2026-11-006" not in _violation_map(listing)


def test_correct_batch_after_rejection_and_final_list(client, nov_payload):
    client.post("/api/v1/months/2026-11/import", json=nov_payload)

    bad = example_payload("batch_1106_contradictory.json")
    assert client.post(
        "/api/v1/orders/WO-2026-11-006/supplement-batches", json=bad
    ).status_code == 409

    good = example_payload("batch_1106_correct.json")
    r = client.post(
        "/api/v1/orders/WO-2026-11-006/supplement-batches", json=good
    )
    assert r.status_code == 201, r.text
    assert r.json()["effective_version"] == 1
    assert r.json()["minimal_evidence_size"] == 1

    # 完整走完 requests.sh 的所有换报后，最终有效口径清单。
    client.post(
        "/api/v1/orders/WO-2026-11-002/supplement-batches",
        json=example_payload("batch_1102_convict.json"),
    )
    client.post(
        "/api/v1/orders/WO-2026-11-003/supplement-batches",
        json=example_payload("batch_1103_chain.json"),
    )
    listing = client.get("/api/v1/months/2026-11/violations").json()
    by = _violation_map(listing)
    assert listing["count"] == 6
    assert set(by) == {
        "WO-2026-11-001", "WO-2026-11-002", "WO-2026-11-003",
        "WO-2026-11-004", "WO-2026-11-006", "WO-2026-11-007",
    }
    expected_sizes = {
        "WO-2026-11-001": 0,
        "WO-2026-11-004": 0,
        "WO-2026-11-007": 0,
        "WO-2026-11-002": 1,
        "WO-2026-11-003": 2,
        "WO-2026-11-006": 1,
    }
    for order_no, size in expected_sizes.items():
        assert by[order_no]["minimal_evidence_size"] == size
        assert by[order_no]["conviction_package"]["violations"]
    assert by["WO-2026-11-001"]["conviction"] == "log"
    assert by["WO-2026-11-002"]["conviction"] == "supplement"


def test_request_validation_errors(client, nov_payload):
    client.post("/api/v1/months/2026-11/import", json=nov_payload)

    # 未知事件号 -> 422 语义校验
    r = client.post(
        "/api/v1/orders/WO-2026-11-002/supplement-batches",
        json=example_payload("batch_unknown_event.json"),
    )
    assert r.status_code == 422
    assert r.json()["detail"]["error_code"] == "RELATION_VALIDATION_FAILED"

    # 7 条超过每单 6 条上限 -> 422 请求体校验
    r = client.post(
        "/api/v1/orders/WO-2026-11-001/supplement-batches",
        json=example_payload("batch_over_limit.json"),
    )
    assert r.status_code == 422

    # 不存在的工单 -> 404
    r = client.post(
        "/api/v1/orders/NOPE/supplement-batches",
        json=example_payload("batch_1102_convict.json"),
    )
    assert r.status_code == 404
    assert client.get("/api/v1/orders/NOPE").status_code == 404

    # 空关系批次 -> 422
    r = client.post(
        "/api/v1/orders/WO-2026-11-002/supplement-batches",
        json={"relations": []},
    )
    assert r.status_code == 422


def test_import_validation_failures_are_atomic(client):
    # 13 条事件超过每单 12 条上限（Pydantic 层）。
    events = [
        {
            "event_no": f"E{i}",
            "source_system": "MES",
            "serial_no": i + 1,
            "event_type": "rework" if i % 3 == 0 else "reinspection_pass",
            "minute_utc": f"2026-11-01T{i:02d}:00:00Z",
        }
        for i in range(13)
    ]
    payload = {"month": "2026-11", "orders": [{"order_no": "WO-BAD-13", "events": events}]}
    r = client.post("/api/v1/months/2026-11/import", json=payload)
    assert r.status_code == 422
    # 整月未导入：后续查询 404。
    assert client.get("/api/v1/months/2026-11/report").status_code == 404

    # 月份与事件分钟不符 -> 422 聚合错误。
    wrong_month = {
        "month": "2026-12",
        "orders": [
            {
                "order_no": "WO-WRONG-MONTH",
                "events": [
                    {"event_no": "E1", "source_system": "MES", "serial_no": 1,
                     "event_type": "release", "minute_utc": "2026-11-01T00:00:00Z"}
                ],
            }
        ],
    }
    r = client.post("/api/v1/months/2026-12/import", json=wrong_month)
    assert r.status_code == 422
    assert r.json()["detail"]["error_code"] == "IMPORT_VALIDATION_FAILED"
    assert any("不符" in e for e in r.json()["detail"]["errors"])

    # 无法识别的事件类型 -> 422。
    bad_type = {
        "orders": [
            {
                "order_no": "WO-BAD-TYPE",
                "events": [
                    {"event_no": "E1", "source_system": "MES", "serial_no": 1,
                     "event_type": "外星事件", "minute_utc": "2026-11-01T00:00:00Z"}
                ],
            }
        ]
    }
    r = client.post("/api/v1/months/2026-11/import", json=bad_type)
    assert r.status_code == 422

    # 非法月份路径 -> 422。
    r = client.post("/api/v1/months/11/import", json={"orders": []})
    assert r.status_code == 422


def test_chinese_event_types_accepted_and_normalized(client):
    payload = {
        "month": "2026-11",
        "orders": [
            {
                "order_no": "WO-CN-001",
                "events": [
                    {"event_no": "C1", "source_system": "MES", "serial_no": 1,
                     "event_type": "返工", "minute_utc": "2026-11-15T08:00:00Z"},
                    {"event_no": "C2", "source_system": "QMS", "serial_no": 2,
                     "event_type": "复检合格", "minute_utc": "2026-11-15T09:00:00Z"},
                    {"event_no": "C3", "source_system": "ERP", "serial_no": 3,
                     "event_type": "放行", "minute_utc": "2026-11-15T10:00:00Z"},
                ],
            }
        ],
    }
    r = client.post("/api/v1/months/2026-11/import", json=payload)
    assert r.status_code == 201, r.text
    detail = client.get("/api/v1/orders/WO-CN-001").json()
    assert [e["event_type"] for e in detail["events"]] == [
        "rework", "reinspection_pass", "release"
    ]
    assert detail["log_alone_convicts"] is False  # R<P<L 合规


def test_reimport_replaces_month_and_resets_supplements(client, nov_payload):
    client.post("/api/v1/months/2026-11/import", json=nov_payload)
    client.post(
        "/api/v1/orders/WO-2026-11-002/supplement-batches",
        json=example_payload("batch_1102_convict.json"),
    )
    detail = client.get("/api/v1/orders/WO-2026-11-002").json()
    assert detail["effective_version"] == 1

    r = client.post("/api/v1/months/2026-11/import", json=nov_payload)
    assert r.status_code == 201
    assert r.json()["replaced_existing_month"] is True

    detail = client.get("/api/v1/orders/WO-2026-11-002").json()
    assert detail["effective_version"] == 0
    assert detail["current_relations"] == []
    assert detail["batch_history"] == []
    listing = client.get("/api/v1/months/2026-11/violations").json()
    assert "WO-2026-11-002" not in _violation_map(listing)
