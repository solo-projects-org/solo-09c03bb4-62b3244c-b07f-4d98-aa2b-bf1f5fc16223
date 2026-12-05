"""月度日志导入的语义校验与归一化。

HTTP 层的 Pydantic 只保证字段类型；这里负责业务规则：
月份匹配、每单 1..12 条、事件号唯一、类型可识别、UTC 分钟可解析且属于
路径月份、同一工单内 (来源系统, 流水号) 唯一（同分钟同系统排序才有定义）。
"""

from __future__ import annotations

import re
from typing import Any

from . import config, domain


class ImportValidationError(ValueError):
    """聚合所有导入错误，便于接口一次性返回。"""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


_MONTH_RE = re.compile(config.MONTH_PATTERN)


def validate_month(month: str) -> str:
    if not isinstance(month, str) or not _MONTH_RE.match(month):
        raise ImportValidationError(
            [f"月份格式必须为 YYYY-MM（例如 2026-11），收到: {month!r}"]
        )
    year, mon = (int(x) for x in month.split("-"))
    if not (1 <= mon <= 12):
        raise ImportValidationError([f"非法月份: {month!r}"])
    return month


def normalize_import(
    month: str, payload: dict[str, Any]
) -> list[dict[str, Any]]:
    """把导入 JSON 归一化为可直接落库的工单结构。"""

    validate_month(month)
    errors: list[str] = []

    if not isinstance(payload, dict):
        raise ImportValidationError(["请求体必须是 JSON 对象"])
    if "orders" not in payload or not isinstance(payload["orders"], list):
        raise ImportValidationError(["请求体必须包含 orders 数组"])

    # 允许在 body 中附带 month；若有则必须与路径月份一致。
    body_month = payload.get("month")
    if body_month is not None and str(body_month) != month:
        errors.append(
            f"路径月份 {month} 与报文中的 month={body_month!r} 不一致"
        )

    raw_orders = payload["orders"]
    if len(raw_orders) == 0:
        errors.append("orders 不能为空（按月导入完整工单日志）")

    normalized_orders: list[dict[str, Any]] = []
    seen_order_nos: set[str] = set()

    for oi, raw_order in enumerate(raw_orders):
        loc = f"orders[{oi}]"
        if not isinstance(raw_order, dict):
            errors.append(f"{loc}: 工单必须是对象")
            continue
        order_no = str(raw_order.get("order_no", "")).strip()
        if not order_no:
            errors.append(f"{loc}: 缺少 order_no")
            continue
        loc = f"工单 {order_no}"
        if order_no in seen_order_nos:
            errors.append(f"{loc}: 工单号在本次导入中重复")
            continue
        seen_order_nos.add(order_no)

        raw_events = raw_order.get("events")
        if not isinstance(raw_events, list) or len(raw_events) == 0:
            errors.append(f"{loc}: events 必须是非空数组")
            continue
        if len(raw_events) > config.MAX_EVENTS_PER_ORDER:
            errors.append(
                f"{loc}: 每单最多 {config.MAX_EVENTS_PER_ORDER} 条记录，"
                f"实际 {len(raw_events)} 条"
            )
            # 超过上限仍继续校验其余字段，但不进入归一化结果。
            continue

        norm_events: list[dict[str, Any]] = []
        seen_event_nos: set[str] = set()
        seen_system_serials: set[tuple[str, int]] = set()

        for ei, raw_ev in enumerate(raw_events):
            eloc = f"{loc} events[{ei}]"
            if not isinstance(raw_ev, dict):
                errors.append(f"{eloc}: 事件必须是对象")
                continue
            event_no = str(raw_ev.get("event_no", "")).strip()
            if not event_no:
                errors.append(f"{eloc}: 缺少 event_no")
                continue
            if event_no in seen_event_nos:
                errors.append(f"{eloc}: 事件号 {event_no} 在单内重复")
            seen_event_nos.add(event_no)

            system = str(raw_ev.get("source_system", "")).strip()
            if not system:
                errors.append(f"{eloc} ({event_no}): 缺少 source_system")

            serial_raw = raw_ev.get("serial_no")
            serial: int | None
            try:
                if isinstance(serial_raw, bool):  # bool 是 int 子类，排除
                    raise ValueError
                serial = int(serial_raw)
            except (TypeError, ValueError):
                errors.append(
                    f"{eloc} ({event_no}): serial_no 必须是整数，收到 {serial_raw!r}"
                )
                serial = None
            if serial is not None and serial < 0:
                errors.append(f"{eloc} ({event_no}): serial_no 不能为负")

            try:
                etype = domain.normalize_event_type(raw_ev.get("event_type"))
            except ValueError as exc:
                errors.append(f"{eloc} ({event_no}): {exc}")
                etype = None  # type: ignore[assignment]

            minute_raw = raw_ev.get("minute_utc")
            minute_epoch: int | None = None
            minute_utc: str | None = None
            try:
                minute_epoch, minute_utc = domain.parse_utc_minute(
                    str(minute_raw)
                )
                ev_month = domain.month_key_of_minute(minute_epoch)
                if ev_month != month:
                    errors.append(
                        f"{eloc} ({event_no}): UTC 分钟 {minute_utc} "
                        f"属于月份 {ev_month}，与导入月份 {month} 不符"
                    )
            except ValueError as exc:
                errors.append(f"{eloc} ({event_no}): {exc}")

            if system and serial is not None:
                key = (system, serial)
                if key in seen_system_serials:
                    errors.append(
                        f"{eloc} ({event_no}): 来源系统 {system} 的流水号 "
                        f"{serial} 在单内重复（同分钟排序依赖它）"
                    )
                seen_system_serials.add(key)

            # 只有关键字段齐全才保留，避免落库 NOT NULL 失败。
            if (
                event_no
                and system
                and serial is not None
                and etype
                and minute_epoch is not None
                and minute_utc
            ):
                norm_events.append(
                    {
                        "event_no": event_no,
                        "source_system": system,
                        "serial_no": serial,
                        "event_type": etype,
                        "minute_epoch": minute_epoch,
                        "minute_utc": minute_utc,
                    }
                )

        if len(norm_events) == len(raw_events):
            normalized_orders.append(
                {
                    "order_no": order_no,
                    "title": (str(raw_order.get("title")).strip()
                              if raw_order.get("title") is not None else None),
                    "meta": raw_order.get("meta")
                    if isinstance(raw_order.get("meta"), dict)
                    else {},
                    "events": norm_events,
                }
            )

    if errors:
        raise ImportValidationError(errors)
    return normalized_orders
