"""领域算法单元测试：排序约束、合规 DP、全顺序违规、最小见证。"""

from __future__ import annotations

import time

import pytest

from app import domain


def make_event(
    no: str,
    etype: str,
    *,
    minute: str = "2026-11-01T00:00Z",
    system: str = "MES",
    serial: int = 1,
) -> domain.Event:
    epoch, norm = domain.parse_utc_minute(minute)
    return domain.Event(
        event_no=no,
        source_system=system,
        serial_no=serial,
        event_type=domain.normalize_event_type(etype),
        minute_epoch=epoch,
        minute_utc=norm,
    )


def edges_for(events):
    return domain.log_edges(events)


# ---------------------------------------------------------------------------
# 日志偏序规则
# ---------------------------------------------------------------------------

def test_minute_orders_across_systems():
    events = [
        make_event("A", "release", minute="2026-11-01T10:00Z", system="ERP", serial=9),
        make_event("B", "rework", minute="2026-11-01T08:00Z", system="MES", serial=1),
    ]
    edges = edges_for(events)
    # B(08:00, 下标1) 必须在 A(10:00, 下标0) 之前 -> 边 (1,0)
    assert edges == {(1, 0)}


def test_same_minute_same_system_uses_serial():
    events = [
        make_event("LOW", "rework", minute="2026-11-01T09:00Z", system="MES", serial=10),
        make_event("HIGH", "release", minute="2026-11-01T09:00Z", system="MES", serial=20),
    ]
    edges = edges_for(events)
    # 下标0 serial10 < 下标1 serial20 -> (0,1)
    assert edges == {(0, 1)}


def test_same_minute_different_systems_unconstrained():
    events = [
        make_event("R1", "rework", minute="2026-11-01T09:00Z", system="MES", serial=1),
        make_event("P1", "reinspection_pass", minute="2026-11-01T09:00Z", system="QMS", serial=2),
        make_event("L1", "release", minute="2026-11-01T09:00Z", system="ERP", serial=3),
    ]
    assert edges_for(events) == set()


def test_serial_tiebreak_only_within_same_minute_and_system():
    # 同系统但不同分钟：分钟优先，即使流水号更大也按分钟排。
    events = [
        make_event("EARLY_BIG_SERIAL", "rework", minute="2026-11-01T08:00Z", system="MES", serial=999),
        make_event("LATE_SMALL_SERIAL", "release", minute="2026-11-01T09:00Z", system="MES", serial=1),
    ]
    assert edges_for(events) == {(0, 1)}


def test_parse_minute_floors_seconds_and_handles_naive():
    epoch, norm = domain.parse_utc_minute("2026-11-03T09:00:45Z")
    assert norm == "2026-11-03T09:00Z"
    assert domain.month_key_of_minute(epoch) == "2026-11"
    epoch2, norm2 = domain.parse_utc_minute("2026-11-03 09:00")
    assert norm2 == "2026-11-03T09:00Z"
    assert epoch == epoch2


# ---------------------------------------------------------------------------
# 流程合规 DP
# ---------------------------------------------------------------------------

def test_compliant_r_p_l_fixed_minutes():
    events = [
        make_event("R", "返工", minute="2026-11-01T08:00Z"),
        make_event("P", "复检合格", minute="2026-11-01T09:00Z", system="QMS"),
        make_event("L", "放行", minute="2026-11-01T10:00Z", system="ERP"),
    ]
    order = domain.compliant_order(events, edges_for(events))
    assert order is not None
    assert [events[i].event_no for i in order] == ["R", "P", "L"]
    assert domain.is_universal_violation(events, edges_for(events)) is False


def test_violating_p_r_l_fixed_minutes():
    events = [
        make_event("P", "pass", minute="2026-11-01T08:00Z", system="QMS"),
        make_event("R", "rework", minute="2026-11-01T09:00Z"),
        make_event("L", "release", minute="2026-11-01T10:00Z", system="ERP"),
    ]
    assert domain.compliant_order(events, edges_for(events)) is None
    assert domain.is_universal_violation(events, edges_for(events)) is True


def test_single_release_without_pass_convicts():
    events = [make_event("L", "release", system="ERP")]
    assert domain.compliant_order(events, set()) is None


def test_p_l_l_is_compliant_under_literal_rules():
    # 同一份合格记录之后有两次放行、中间无返工：按题面两条规则均不违规。
    events = [
        make_event("P", "pass", minute="2026-11-01T08:00Z", system="QMS"),
        make_event("L1", "release", minute="2026-11-01T09:00Z", system="ERP"),
        make_event("L2", "release", minute="2026-11-01T10:00Z", system="ERP", serial=2),
    ]
    order = domain.compliant_order(events, edges_for(events))
    assert order is not None
    assert domain.diagnose_sequence(events, order) == []


def test_p_l_r_l_second_release_violates():
    events = [
        make_event("P", "pass", minute="2026-11-01T08:00Z", system="QMS"),
        make_event("L1", "release", minute="2026-11-01T09:00Z", system="ERP"),
        make_event("R", "rework", minute="2026-11-01T10:00Z"),
        make_event("L2", "release", minute="2026-11-01T11:00Z", system="ERP", serial=2),
    ]
    assert domain.compliant_order(events, edges_for(events)) is None
    topo = domain.topological_order(len(events), edges_for(events))
    problems = domain.diagnose_sequence(events, topo)
    assert [p["release_event_no"] for p in problems] == ["L2"]
    assert problems[0]["reason"] == "rework_after_last_qualified_pass_before_release"
    assert problems[0]["controlling_event_no"] == "R"


def test_r_p_r_p_l_is_compliant():
    seq = [("R1", "rework", "MES"), ("P1", "pass", "QMS"),
           ("R2", "rework", "MES"), ("P2", "pass", "QMS"),
           ("L", "release", "ERP")]
    events = [
        make_event(no, t, minute=f"2026-11-01T{8 + i:02d}:00Z", system=sys_, serial=i + 1)
        for i, (no, t, sys_) in enumerate(seq)
    ]
    assert domain.compliant_order(events, edges_for(events)) is not None


def test_same_minute_ambiguity_has_compliant_and_violating_extensions():
    # WO-1102 型：R/P 同分钟跨系统，L 在稍后分钟固定居后。
    events = [
        make_event("R", "rework", minute="2026-11-03T09:00Z", system="MES", serial=1),
        make_event("P", "pass", minute="2026-11-03T09:00Z", system="QMS", serial=2),
        make_event("L", "release", minute="2026-11-03T09:02Z", system="MES", serial=3),
    ]
    base = edges_for(events)
    assert domain.compliant_order(events, base) is not None  # 存在 R<P<L
    # 补一条 P < R（下标 1 -> 0）后，所有顺序都变成 P<R<L 违规。
    convict_edges = set(base) | {(1, 0)}
    assert domain.compliant_order(events, convict_edges) is None


def test_cycle_extraction():
    edges = {(0, 1), (1, 2), (2, 0)}
    cycle = domain.extract_cycle(3, edges)
    assert cycle is not None and cycle[0] == cycle[-1]
    assert domain.extract_cycle(3, {(0, 1), (1, 2)}) is None
    assert domain.topological_order(3, edges) is None


# ---------------------------------------------------------------------------
# 最小见证子集
# ---------------------------------------------------------------------------

def test_minimal_witness_returns_empty_when_log_alone_convicts():
    events = [
        make_event("P", "pass", minute="2026-11-01T08:00Z", system="QMS"),
        make_event("R", "rework", minute="2026-11-01T09:00Z"),
        make_event("L", "release", minute="2026-11-01T10:00Z", system="ERP"),
    ]
    base = edges_for(events)
    assert domain.minimal_witness(events, base, [(0, 1)]) == []


def test_minimal_witness_single_relation_case():
    events = [
        make_event("R", "rework", minute="2026-11-03T09:00Z", system="MES"),
        make_event("P", "pass", minute="2026-11-03T09:00Z", system="QMS"),
        make_event("L", "release", minute="2026-11-03T09:02Z", system="MES", serial=3),
    ]
    base = edges_for(events)
    # 现行补证只有 P(下标1) -> R(下标0)
    combo = domain.minimal_witness(events, base, [(1, 0)])
    assert combo == [0]


def test_minimal_witness_three_way_chain_needs_two_and_drops_redundant():
    # WO-1103 型：三事件同分钟、三系统、日志无约束。
    events = [
        make_event("P", "pass", minute="2026-11-04T11:30Z", system="QMS", serial=1),
        make_event("R", "rework", minute="2026-11-04T11:30Z", system="MES", serial=2),
        make_event("L", "release", minute="2026-11-04T11:30Z", system="ERP", serial=3),
    ]
    base: set[tuple[int, int]] = set()
    rels = [(0, 1), (1, 2), (0, 2)]  # P<R, R<L, P<L(冗余)

    # 任意单条都不能定案（存在合规线性扩展）
    for i, rel in enumerate(rels):
        assert domain.is_universal_violation(events, {rel}) is False

    combo = domain.minimal_witness(events, base, rels)
    assert combo == [0, 1]  # 基数最小且字典序最早


def test_minimal_witness_none_when_evidence_insufficient():
    events = [
        make_event("R", "rework", minute="2026-11-01T09:00Z", system="MES"),
        make_event("P", "pass", minute="2026-11-01T09:00Z", system="QMS"),
        make_event("L", "release", minute="2026-11-01T09:02Z", system="MES", serial=3),
    ]
    base = edges_for(events)
    # 一条与定罪方向相反的关系 R<P：只会锁定合规顺序，永远不能定案。
    assert domain.minimal_witness(events, base, [(0, 1)]) is None


def test_twelve_event_antichain_performance():
    # 12 条满额、同分钟、12 个不同系统：日志无约束，DP 仍应秒级完成。
    types = ["pass", "rework", "release"] * 4
    events = [
        make_event(
            f"E{i}", types[i], minute="2026-11-20T12:00Z",
            system=f"SYS{i:02d}", serial=i + 1,
        )
        for i in range(12)
    ]
    start = time.perf_counter()
    order = domain.compliant_order(events, set())
    elapsed = time.perf_counter() - start
    assert order is not None
    assert elapsed < 2.0

    # 6 条补证下的最小子集搜索（最坏 64 个子集 × DP）。
    rels = [(i, i + 1) for i in range(6)]
    start = time.perf_counter()
    domain.minimal_witness(events, set(), rels)
    assert time.perf_counter() - start < 2.0
