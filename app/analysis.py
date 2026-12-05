"""把数据库中的工单 / 事件 / 现行补证装配成核查结论。"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import domain, db


def _to_events(event_rows: list[sqlite3.Row]) -> list[domain.Event]:
    return [
        domain.Event(
            event_no=r["event_no"],
            source_system=r["source_system"],
            serial_no=int(r["serial_no"]),
            event_type=r["event_type"],
            minute_epoch=int(r["minute_epoch"]),
            minute_utc=r["minute_utc"],
        )
        for r in event_rows
    ]


def _relation_dicts(rel_rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [
        {
            "id": r["id"],
            "position": r["position"],
            "before_event_no": r["before_event_no"],
            "after_event_no": r["after_event_no"],
        }
        for r in rel_rows
    ]


def _batch_dict(batch: sqlite3.Row | None, rel_rows: list[sqlite3.Row]) -> dict[str, Any] | None:
    if batch is None:
        return None
    return {
        "batch_id": batch["id"],
        "status": batch["status"],
        "submitted_at": batch["submitted_at"],
        "submitted_by": batch["submitted_by"],
        "note": batch["note"],
        "reason": batch["reason"],
        "relation_count": batch["relation_count"],
        "relations": _relation_dicts(rel_rows),
    }


def _current_relation_dicts(
    conn: sqlite3.Connection, order_row: sqlite3.Row
) -> list[dict[str, Any]]:
    """返回工单当前生效批次的关系（无现行补证时为空列表）。

    供补证退回（409）回包在同一事务内快速取“现行补证照旧”的数据，
    语义与 :func:`analyze_order` 输出的 ``current_relations`` 完全一致。
    """

    current_batch = db.get_batch(conn, order_row["current_batch_id"])
    if current_batch is None or current_batch["status"] != "accepted":
        return []
    rel_rows = db.list_relations(conn, int(current_batch["id"]))
    return _relation_dicts(rel_rows)


def analyze_order(conn: sqlite3.Connection, order_row: sqlite3.Row) -> dict[str, Any]:
    """计算单工单在“日志”和“日志+现行已生效补证”两种约束集下的结论。"""

    order_id = int(order_row["id"])
    event_rows = db.list_events(conn, order_id)
    events = _to_events(event_rows)
    index = {ev.event_no: i for i, ev in enumerate(events)}

    base_edges = domain.log_edges(events)

    current_batch = db.get_batch(conn, order_row["current_batch_id"])
    current_rel_rows = (
        db.list_relations(conn, int(current_batch["id"]))
        if current_batch is not None and current_batch["status"] == "accepted"
        else []
    )
    current_relations = _relation_dicts(current_rel_rows)

    # 现行补证边；提交时已校验端点存在与无环，这里再防御性过滤。
    relation_edges: list[tuple[int, int]] = []
    valid_relations: list[dict[str, Any]] = []
    for rel, row in zip(current_relations, current_rel_rows):
        b = index.get(rel["before_event_no"])
        a = index.get(rel["after_event_no"])
        if b is None or a is None:
            continue
        relation_edges.append((b, a))
        valid_relations.append(rel)

    effective_edges = set(base_edges) | set(relation_edges)

    log_compliant_idx = domain.compliant_order(events, base_edges)
    log_convicts = log_compliant_idx is None

    effective_compliant_idx = domain.compliant_order(events, effective_edges)
    effective_convicts = effective_compliant_idx is None

    # 最小见证子集（仅在现行数据下已能定案时才有意义）。
    witness_combo: list[int] | None = None
    witness_relations: list[dict[str, Any]] = []
    conviction_package: dict[str, Any] | None = None

    if effective_convicts:
        witness_combo = domain.minimal_witness(events, base_edges, relation_edges)
        if witness_combo is None:
            # 理论不可达：effective_convicts 由全部 relation_edges 合成。
            witness_combo = list(range(len(relation_edges)))
        witness_relations = [valid_relations[i] for i in witness_combo]
        conviction_package = domain.build_conviction_package(
            events, base_edges, witness_combo, relation_edges
        )

    # 日志下的违规示例 / 合规示例，用于解释“为什么单凭日志能否定案”。
    log_proof: dict[str, Any] | None = None
    if log_convicts:
        order_idx = domain.topological_order(len(events), base_edges) or list(
            range(len(events))
        )
        log_proof = {
            "proof_sequence": domain.sequence_view(events, order_idx),
            "violations": domain.diagnose_sequence(events, order_idx),
        }

    log_compliant_example = (
        domain.sequence_view(events, log_compliant_idx)
        if log_compliant_idx is not None
        else None
    )
    effective_compliant_example = (
        domain.sequence_view(events, effective_compliant_idx)
        if effective_compliant_idx is not None
        else None
    )

    batches = db.list_batches_for_order(conn, order_id)
    history = []
    for b in batches:
        rels = db.list_relations(conn, int(b["id"]))
        history.append(_batch_dict(b, rels))

    return {
        "order_no": order_row["order_no"],
        "month": order_row["month"],
        "title": order_row["title"],
        "event_count": len(events),
        "events": [
            {
                "event_no": ev.event_no,
                "event_type": ev.event_type,
                "type_label": ev.type_label,
                "source_system": ev.source_system,
                "serial_no": ev.serial_no,
                "minute_utc": ev.minute_utc,
            }
            for ev in events
        ],
        "log_constraints": [
            {"before_event_no": events[a].event_no, "after_event_no": events[b].event_no}
            for a, b in sorted(base_edges, key=lambda e: (e[0], e[1]))
        ],
        "effective_version": int(order_row["effective_version"]),
        "current_batch": _batch_dict(current_batch, current_rel_rows),
        "current_relations": valid_relations,
        "log_alone_convicts": log_convicts,
        "effective_convicts": effective_convicts,
        "minimal_evidence": witness_relations,
        "minimal_evidence_size": len(witness_relations),
        "conviction_package": conviction_package,
        "log_proof": log_proof,
        "log_compliant_example": log_compliant_example,
        "effective_compliant_example": effective_compliant_example,
        "batch_history": history,
    }


def violation_item(analysis: dict[str, Any], *, basis: str) -> dict[str, Any]:
    """按月违规列表中的单条工单结论（含交复核组的最小凭据）。"""

    if basis == "log":
        return {
            "order_no": analysis["order_no"],
            "month": analysis["month"],
            "title": analysis["title"],
            "event_count": analysis["event_count"],
            "basis": "log",
            "conviction": "log",
            "log_alone_convicts": True,
            "effective_version": analysis["effective_version"],
            "minimal_evidence": [],
            "minimal_evidence_size": 0,
            "conviction_package": analysis["log_proof"],
        }

    log_only = analysis["log_alone_convicts"]
    return {
        "order_no": analysis["order_no"],
        "month": analysis["month"],
        "title": analysis["title"],
        "event_count": analysis["event_count"],
        "basis": "effective",
        "conviction": "log" if log_only else "supplement",
        "log_alone_convicts": log_only,
        "effective_version": analysis["effective_version"],
        "minimal_evidence": analysis["minimal_evidence"],
        "minimal_evidence_size": analysis["minimal_evidence_size"],
        "conviction_package": analysis["conviction_package"],
    }
