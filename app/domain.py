"""工单放行合规判定的纯领域逻辑（不依赖 FastAPI / SQLite）。

数据模型
--------
一张工单的日志由至多 12 条事件组成，事件类型只有三种：

* ``rework``               返工（R）
* ``reinspection_pass``    复检合格（P）
* ``release``              放行（L）

每条事件带 ``event_no``（事件号，单内唯一）、``source_system``（来源系统）、
``serial_no``（系统流水号，同一工单同一系统内唯一）与 ``minute_epoch``
（UTC 分钟，自纪元起的分钟数）。

日志给出的先后约束（偏序）
--------------------------
1. UTC 分钟不同：分钟小的事件一定在前（``minute_a < minute_b => a < b``）；
2. UTC 分钟相同且来源系统相同：按系统流水号升序（``serial_a < serial_b => a < b``）；
3. 同分钟但来源系统不同：日志不规定先后，两种排列都可能。

补证（supplement）是经核实的事件对先后关系，作为额外有向边并入同一偏序；
整批补证必须与日志联合后无环，否则该批退回、不生效。

流程违规的形式化
----------------
对任意一个满足偏序的全序（线性扩展），按时间扫描并维护状态 ``qualified``：

* 初始为 ``False``；
* 遇到返工 R：``qualified := False``（返工使此前的合格结论失效）；
* 遇到复检合格 P：``qualified := True``；
* 遇到放行 L：仅当 ``qualified is True`` 时合法；放行本身不改变状态。

这正好等价于题面两条规则：

* 每次放行前必须存在复检合格（否则放行时 ``qualified=False``）；
* 一次（起作用的）复检合格之后、到其后的放行之前不得出现返工——若合格后
  又返工且没有再次复检合格，``qualified`` 会被 R 置回 ``False``，放行即违规；
  若返工后重新复检合格再放行（R P R P L），则合法。

“在所有可能顺序下都违规” = 偏序的**每一个**线性扩展都无法通过上述扫描，
即不存在任何一个合规的线性扩展。事件数 ≤ 12，用子集 DP 精确判定，
无需枚举最多 12! 个排列。
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import Iterable, Sequence

# 规范事件类型
REWORK = "rework"
PASS = "reinspection_pass"
RELEASE = "release"

EVENT_TYPES = (REWORK, PASS, RELEASE)

# 接受中文 / 缩写等输入别名，统一归一化到规范类型。
TYPE_ALIASES: dict[str, str] = {
    "rework": REWORK,
    "rw": REWORK,
    "r": REWORK,
    "返工": REWORK,
    "返修": REWORK,
    "reinspection_pass": PASS,
    "reinspection": PASS,
    "pass": PASS,
    "qualified": PASS,
    "p": PASS,
    "复检合格": PASS,
    "复检通过": PASS,
    "复检": PASS,
    "合格": PASS,
    "放行": RELEASE,
    "release": RELEASE,
    "released": RELEASE,
    "l": RELEASE,
    "f": RELEASE,
    "出库放行": RELEASE,
}

# DP 中 reach[mask] 的状态位：前缀结束时 qualified 的两种取值。
Q_FALSE = 1 << 0
Q_TRUE = 1 << 1


@dataclass(frozen=True)
class Event:
    """一条工单日志事件。"""

    event_no: str
    source_system: str
    serial_no: int
    event_type: str
    minute_epoch: int
    minute_utc: str

    @property
    def type_label(self) -> str:
        return {REWORK: "返工", PASS: "复检合格", RELEASE: "放行"}[self.event_type]


def normalize_event_type(raw: str) -> str:
    """把外部输入的事件类型（英文码 / 中文 / 缩写）归一化。

    无法识别时抛出 ``ValueError``。
    """

    if raw is None:
        raise ValueError("事件类型为空")
    key = str(raw).strip().lower()
    if key in TYPE_ALIASES:
        return TYPE_ALIASES[key]
    # 中文别名不做 lower 影响，直接再按原文查一次。
    zh = str(raw).strip()
    if zh in TYPE_ALIASES:
        return TYPE_ALIASES[zh]
    raise ValueError(f"未知事件类型: {raw!r}")


def parse_utc_minute(raw: str) -> tuple[int, str]:
    """解析 UTC 分钟字符串，返回 ``(minute_epoch, 规范化字符串)``。

    接受 ``2026-11-03T09:00:00Z``、``2026-11-03 09:00``、带时区偏移等形式；
     naive 时间按 UTC 处理；秒以下部分向下取整到分钟（日志粒度为分钟）。
    """

    from datetime import datetime, timezone

    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("UTC 分钟为空")
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # 兼容 "2026-11-03 09:00" 这种空格分隔。
    text = text.replace(" ", "T", 1) if "T" not in text else text
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"无法解析 UTC 分钟: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    minute_epoch = int(dt_utc.timestamp() // 60)
    normalized = (
        datetime.fromtimestamp(minute_epoch * 60, tz=timezone.utc)
        .strftime("%Y-%m-%dT%H:%MZ")
    )
    return minute_epoch, normalized


def month_key_of_minute(minute_epoch: int) -> str:
    """返回 UTC 月份键 ``YYYY-MM``。"""

    from datetime import datetime, timezone

    return (
        datetime.fromtimestamp(minute_epoch * 60, tz=timezone.utc)
        .strftime("%Y-%m")
    )


def log_edges(events: Sequence[Event]) -> set[tuple[int, int]]:
    """根据日志排序规则生成全部强制有向边 ``(i, j)``（i 必须在 j 之前）。

    输入顺序不影响结果；返回的是逐对比较得到的约束集合（本身传递闭包性质，
    但补证边可能引入新的传递路径，DP 直接使用邻接/前驱掩码即可）。
    """

    edges: set[tuple[int, int]] = set()
    n = len(events)
    for i in range(n):
        a = events[i]
        for j in range(n):
            if i == j:
                continue
            b = events[j]
            if a.minute_epoch < b.minute_epoch:
                edges.add((i, j))
            elif (
                a.minute_epoch == b.minute_epoch
                and a.source_system == b.source_system
                and a.serial_no < b.serial_no
            ):
                edges.add((i, j))
    return edges


def extract_cycle(n: int, edges: Iterable[tuple[int, int]]) -> list[int] | None:
    """若有向图含环，返回环上的节点下标（按环顺序）；无环返回 ``None``。"""

    adj: list[list[int]] = [[] for _ in range(n)]
    for a, b in edges:
        adj[a].append(b)

    # 三色 DFS 提取一条真实环。
    color = [0] * n  # 0=未访问 1=在当前栈 2=完成
    stack: list[int] = []

    def dfs(u: int) -> list[int] | None:
        color[u] = 1
        stack.append(u)
        for v in adj[u]:
            if color[v] == 0:
                found = dfs(v)
                if found is not None:
                    return found
            elif color[v] == 1:
                # 找到环：从栈中 v 的位置截取到栈顶。
                start = stack.index(v)
                return stack[start:] + [v]
        stack.pop()
        color[u] = 2
        return None

    for u in range(n):
        if color[u] == 0:
            found = dfs(u)
            if found is not None:
                return found
    return None


def topological_order(n: int, edges: Iterable[tuple[int, int]]) -> list[int] | None:
    """Kahn 拓扑排序，节点按下标升序作为平局确定性选择；有环返回 None。"""

    adj: list[list[int]] = [[] for _ in range(n)]
    indeg = [0] * n
    for a, b in edges:
        adj[a].append(b)
        indeg[b] += 1
    queue = [i for i in range(n) if indeg[i] == 0]
    order: list[int] = []
    while queue:
        # 每次取最小下标，保证同一偏序下示例顺序可复现。
        queue.sort()
        u = queue.pop(0)
        order.append(u)
        for v in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                queue.append(v)
    return order if len(order) == n else None


def compliant_order(
    events: Sequence[Event], edges: Iterable[tuple[int, int]]
) -> list[int] | None:
    """判断偏序下是否存在至少一个**合规**线性扩展。

    用子集 DP 同时记录前缀结束时 ``qualified`` 的两种可能状态。
    若存在合规顺序，返回一个事件下标序列（可复现的构造）；否则返回 ``None``，
    即所有可能顺序都违规（单凭该约束集即可定案）。
    """

    n = len(events)
    if n == 0:
        return []
    edge_list = list(edges)
    if extract_cycle(n, edge_list) is not None:
        # 约束自相矛盾时不存在任何顺序；调用方应先做无环校验。
        return None

    pred_mask = [0] * n
    for a, b in edge_list:
        pred_mask[b] |= 1 << a

    total_masks = 1 << n
    full_mask = total_masks - 1
    # reach[mask] 的 bit q 表示该子集能否排成前缀且结束状态 q。
    reach = [0] * total_masks
    reach[0] = Q_FALSE  # 空前缀：尚未有任何合格记录。

    # 父指针用于复原一条合规顺序：par_mask[mask][q] / par_event / par_prev_q。
    par_mask = [[-1, -1] for _ in range(total_masks)]
    par_event = [[-1, -1] for _ in range(total_masks)]
    par_prev_q = [[-1, -1] for _ in range(total_masks)]

    for mask in range(total_masks):
        states = reach[mask]
        if states == 0:
            continue
        for e in range(n):
            e_bit = 1 << e
            if mask & e_bit:
                continue
            # 所有直接前驱都必须已在前缀中（边集已含全部约束）。
            if pred_mask[e] & ~mask:
                continue
            etype = events[e].event_type
            if etype == REWORK:
                new_q = 0  # qualified=False
            elif etype == PASS:
                new_q = 1  # qualified=True
            else:  # RELEASE：必须当前已合格
                if not (states & Q_TRUE):
                    continue
                new_q = 1
            # 选择一个确实可达的前驱状态，供复原合规顺序时回溯。
            if etype == RELEASE:
                prev_q = 1  # 放行只可能从 qualified=True 转移
            elif states & Q_TRUE:
                prev_q = 1
            else:
                prev_q = 0
            new_state_bit = 1 << new_q
            new_mask = mask | e_bit
            if not (reach[new_mask] & new_state_bit):
                reach[new_mask] |= new_state_bit
                par_mask[new_mask][new_q] = mask
                par_event[new_mask][new_q] = e
                par_prev_q[new_mask][new_q] = prev_q

    final_states = reach[full_mask]
    if final_states == 0:
        return None

    final_q = 1 if (final_states & Q_TRUE) else 0
    seq: list[int] = []
    mask, q = full_mask, final_q
    while mask:
        e = par_event[mask][q]
        if e < 0:  # 理论上不会发生
            return None
        seq.append(e)
        prev_q = par_prev_q[mask][q]
        mask = par_mask[mask][q]
        q = prev_q if prev_q >= 0 else 0
    seq.reverse()
    return seq


def is_universal_violation(
    events: Sequence[Event], edges: Iterable[tuple[int, int]]
) -> bool:
    """该约束集下是否“在所有可能顺序下都违规”。"""

    return compliant_order(events, edges) is None


def diagnose_sequence(
    events: Sequence[Event], order: Sequence[int]
) -> list[dict]:
    """对一个具体全序做流程扫描，返回全部违规放行的明细（供复核凭据）。"""

    problems: list[dict] = []
    qualified = False
    for pos, idx in enumerate(order):
        ev = events[idx]
        if ev.event_type == REWORK:
            qualified = False
        elif ev.event_type == PASS:
            qualified = True
        else:  # RELEASE
            if qualified:
                continue
            # 定位原因：区分“放行前根本没有复检合格”与“有过合格但之后又返工
            # 且未再次合格”两种定案事实。
            prior = order[:pos]
            prior_pass = [j for j in prior if events[j].event_type == PASS]
            prior_pr = [
                j for j in prior if events[j].event_type in (PASS, REWORK)
            ]
            last_pr_idx = prior_pr[-1] if prior_pr else None
            if not prior_pass:
                reason = "release_without_any_reinspection_pass"
                # 若紧邻的上一条 P/R 是返工，把该返工号一并作为定位凭据。
                witness_event_no = (
                    events[last_pr_idx].event_no
                    if last_pr_idx is not None
                    and events[last_pr_idx].event_type == REWORK
                    else None
                )
            elif last_pr_idx is not None and events[last_pr_idx].event_type == REWORK:
                reason = "rework_after_last_qualified_pass_before_release"
                witness_event_no = events[last_pr_idx].event_no
            else:
                reason = "release_before_reinspection_pass"
                witness_event_no = (
                    events[last_pr_idx].event_no if last_pr_idx is not None else None
                )
            problems.append(
                {
                    "release_event_no": ev.event_no,
                    "position_in_order": pos + 1,
                    "reason": reason,
                    "controlling_event_no": witness_event_no,
                }
            )
    return problems


def sequence_view(events: Sequence[Event], order: Sequence[int]) -> list[dict]:
    """把下标序列转成可序列化的事件序列视图。"""

    return [
        {
            "position": pos + 1,
            "event_no": events[i].event_no,
            "event_type": events[i].event_type,
            "type_label": events[i].type_label,
            "source_system": events[i].source_system,
            "serial_no": events[i].serial_no,
            "minute_utc": events[i].minute_utc,
        }
        for pos, i in enumerate(order)
    ]


def minimal_witness(
    events: Sequence[Event],
    base_edges: set[tuple[int, int]],
    relation_edges: Sequence[tuple[int, int]],
) -> list[int] | None:
    """从现行补证关系中求与日志合用即可定案的**条数最少**子集。

    参数
    ----
    base_edges: 日志本身导出的约束边。
    relation_edges: 现行补证批次中的关系边，顺序即批次内 position 顺序，
        每条 ``(before_idx, after_idx)`` 与补证关系一一对应。

    返回
    ----
    * ``[]`` 表示单凭日志即可在所有顺序下定案；
    * 否则返回一个最小子集在 ``relation_edges`` 中的下标列表（按 position
      升序、字典序最小的最小基数组合）；
    * 若即使全部补证合用也不能定案，返回 ``None``。

    现行批次至多 6 条，直接按基数递增枚举子集（最多 64 个），精确且确定。
    """

    if is_universal_violation(events, base_edges):
        return []

    k = len(relation_edges)
    for size in range(1, k + 1):
        for combo in combinations(range(k), size):
            edges = set(base_edges)
            for ci in combo:
                edges.add(relation_edges[ci])
            if extract_cycle(len(events), edges) is not None:
                continue
            if is_universal_violation(events, edges):
                return list(combo)
    return None


def build_conviction_package(
    events: Sequence[Event],
    base_edges: set[tuple[int, int]],
    witness_combo: Sequence[int],
    relation_edges: Sequence[tuple[int, int]],
) -> dict:
    """给定最小见证子集，构造可直接交给复核组的定案凭据包。

    包含：该子集 + 日志的约束下一个确定性拓扑顺序、按该顺序扫描出的违规
    明细。因为判定是“所有顺序都违规”，任取一个拓扑顺序都必然违规。
    """

    edges = set(base_edges)
    used_edges: list[tuple[int, int]] = []
    for ci in witness_combo:
        e = relation_edges[ci]
        edges.add(e)
        used_edges.append(e)
    order = topological_order(len(events), edges)
    if order is None:  # 不应发生：调用前已保证无环
        return {"proof_sequence": [], "violations": [], "acyclic": False}
    return {
        "acyclic": True,
        "proof_sequence": sequence_view(events, order),
        "violations": diagnose_sequence(events, order),
    }
