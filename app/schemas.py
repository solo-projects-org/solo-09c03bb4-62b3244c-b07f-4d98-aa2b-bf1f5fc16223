"""Pydantic 请求 / 响应模型（请求体形状与长度约束）。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from . import config


class EventIn(BaseModel):
    event_no: str = Field(min_length=1, max_length=64)
    source_system: str = Field(min_length=1, max_length=64)
    serial_no: int
    event_type: str = Field(min_length=1, max_length=32)
    minute_utc: str = Field(min_length=1, max_length=40)


class OrderIn(BaseModel):
    order_no: str = Field(min_length=1, max_length=64)
    title: str | None = Field(default=None, max_length=200)
    meta: dict | None = None
    events: list[EventIn] = Field(min_length=1, max_length=config.MAX_EVENTS_PER_ORDER)


class MonthImportIn(BaseModel):
    month: str | None = Field(default=None, pattern=config.MONTH_PATTERN)
    source: str | None = Field(default=None, max_length=120)
    orders: list[OrderIn] = Field(min_length=1)


class RelationIn(BaseModel):
    before_event_no: str = Field(min_length=1, max_length=64)
    after_event_no: str = Field(min_length=1, max_length=64)


class SupplementBatchIn(BaseModel):
    relations: list[RelationIn] = Field(
        min_length=1, max_length=config.MAX_SUPPLEMENT_RELATIONS
    )
    submitted_by: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=500)


Basis = Literal["effective", "log"]
