"""SQLite 持久层：连接、建表与月度导入 / 换报写入。

所有请求都在单个连接的单个事务内完成；SQLite 启用 WAL 与外键。写路径
（月度重导、补证提交）统一以 ``BEGIN IMMEDIATE`` 立即取写锁，两类写操作由
SQLite 全局串行化：补证事务拿锁后按工单号重新读取**当前**工单与事件再做
校验，因此与月度重导交错时只会基于拿锁时刻的最新日志判定，重导删除的工单
不可能再挂上补证批次；读路径在单事务快照内完成，重导期间照常查询且不会
读到半批替换的数据。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import config


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS months (
    month        TEXT PRIMARY KEY,
    source       TEXT,
    imported_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    order_count  INTEGER NOT NULL DEFAULT 0,
    event_count  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS orders (
    id                   INTEGER PRIMARY KEY,
    order_no             TEXT NOT NULL UNIQUE,
    month                TEXT NOT NULL REFERENCES months(month) ON DELETE CASCADE,
    title                TEXT,
    meta_json            TEXT,
    effective_version    INTEGER NOT NULL DEFAULT 0,
    current_batch_id     INTEGER,
    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY,
    order_id      INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    event_no      TEXT NOT NULL,
    source_system TEXT NOT NULL,
    serial_no     INTEGER NOT NULL,
    event_type    TEXT NOT NULL,
    minute_utc    TEXT NOT NULL,
    minute_epoch  INTEGER NOT NULL,
    UNIQUE (order_id, event_no),
    UNIQUE (order_id, source_system, serial_no)
);

CREATE TABLE IF NOT EXISTS supplement_batches (
    id             INTEGER PRIMARY KEY,
    order_id       INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    submitted_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    submitted_by   TEXT,
    note           TEXT,
    status         TEXT NOT NULL CHECK (status IN ('accepted', 'rejected')),
    reason         TEXT,
    relation_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS supplement_relations (
    id               INTEGER PRIMARY KEY,
    batch_id         INTEGER NOT NULL REFERENCES supplement_batches(id) ON DELETE CASCADE,
    order_id         INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    position         INTEGER NOT NULL,
    before_event_no  TEXT NOT NULL,
    after_event_no   TEXT NOT NULL,
    UNIQUE (batch_id, position)
);

CREATE TABLE IF NOT EXISTS import_runs (
    id              INTEGER PRIMARY KEY,
    month           TEXT NOT NULL,
    source          TEXT,
    payload_sha256  TEXT,
    order_count     INTEGER NOT NULL DEFAULT 0,
    event_count     INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE INDEX IF NOT EXISTS idx_events_order ON events(order_id);
CREATE INDEX IF NOT EXISTS idx_orders_month ON orders(month);
CREATE INDEX IF NOT EXISTS idx_batches_order ON supplement_batches(order_id);
CREATE INDEX IF NOT EXISTS idx_rels_batch ON supplement_relations(batch_id);
CREATE INDEX IF NOT EXISTS idx_rels_order ON supplement_relations(order_id);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开一个启用外键 / WAL / 行工厂的连接。"""

    path = db_path or config.default_db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    # WAL 是数据库级持久属性；每次设置幂等，失败不应阻断只读测试。
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    return conn


def init_db(db_path: str | None = None) -> None:
    """建表（幂等）。"""

    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def transaction(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    """写事务上下文：成功提交，异常回滚，最终关闭。

    等价于 ``session(..., write=True)``：以 ``BEGIN IMMEDIATE`` 立即取得写锁，
    供 CLI 等单连接写路径使用。
    """

    with session(db_path, write=True) as conn:
        yield conn


@contextmanager
def session(
    db_path: str | None = None, *, write: bool = False
) -> Iterator[sqlite3.Connection]:
    """请求级事务会话：整段处理在同一个事务 / 同一份快照内完成。

    * ``write=True``：``BEGIN IMMEDIATE``，进入事务即取得 RESERVED 写锁。
      月度重导与补证提交都走这一路径，SQLite 据此把两类写操作**全局串行化**：
      后到的写事务在 ``busy_timeout`` 内等待，先到的事务提交后才拿锁，从而
      保证补证只可能针对“拿锁时刻”的最新日志做校验，不会读到被重导替换的
      旧工单 / 旧事件，也不会把批次挂到被删除后 rowid 被复用的别的工单上。
    * ``write=False``：普通延迟读事务，首个 SELECT 时建立 WAL 读快照，
      同一请求内的多条查询锚定同一份已生效数据；读不阻塞写、写不阻塞读，
      重导进行期间查询照常返回重导前或重导后的完整快照，不会读到半批替换。

    异常时回滚（无活动事务时 ``rollback`` 为空操作），正常退出时提交，
    最终关闭连接。
    """

    conn = connect(db_path)
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute("BEGIN")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def sha256_json(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# 月度导入
# ---------------------------------------------------------------------------

def replace_month_import(
    conn: sqlite3.Connection,
    *,
    month: str,
    source: str | None,
    normalized_orders: list[dict[str, Any]],
    payload_hash: str | None = None,
) -> dict[str, int]:
    """用一份完整月度日志整体替换该月数据（含该月工单的换报批次）。

    月度日志是权威完整导出；重复导入同一月份视为以新快照为准。返回计数。
    """

    event_count = sum(len(o["events"]) for o in normalized_orders)

    # 级联删除旧工单 -> 事件 / 换报批次 / 补证关系（外键 CASCADE 已开启）。
    conn.execute("DELETE FROM orders WHERE month = ?", (month,))
    conn.execute("DELETE FROM months WHERE month = ?", (month,))
    conn.execute(
        "INSERT INTO months (month, source, imported_at, order_count, event_count) "
        "VALUES (?, ?, ?, ?, ?)",
        (month, source, utc_now_iso(), len(normalized_orders), event_count),
    )

    for order in normalized_orders:
        cur = conn.execute(
            "INSERT INTO orders (order_no, month, title, meta_json) "
            "VALUES (?, ?, ?, ?)",
            (
                order["order_no"],
                month,
                order.get("title"),
                json.dumps(order.get("meta") or {}, ensure_ascii=False),
            ),
        )
        order_id = cur.lastrowid
        for ev in order["events"]:
            conn.execute(
                "INSERT INTO events "
                "(order_id, event_no, source_system, serial_no, event_type, "
                " minute_utc, minute_epoch) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    order_id,
                    ev["event_no"],
                    ev["source_system"],
                    ev["serial_no"],
                    ev["event_type"],
                    ev["minute_utc"],
                    ev["minute_epoch"],
                ),
            )

    conn.execute(
        "INSERT INTO import_runs (month, source, payload_sha256, order_count, event_count) "
        "VALUES (?, ?, ?, ?, ?)",
        (month, source, payload_hash, len(normalized_orders), event_count),
    )
    return {"orders_imported": len(normalized_orders), "events_imported": event_count}


# ---------------------------------------------------------------------------
# 查询辅助
# ---------------------------------------------------------------------------

def get_order_by_no(conn: sqlite3.Connection, order_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM orders WHERE order_no = ?", (order_no,)
    ).fetchone()


def list_orders_for_month(conn: sqlite3.Connection, month: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM orders WHERE month = ? ORDER BY order_no", (month,)
    ).fetchall()


def list_events(conn: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    """按日志判定所需的稳定顺序返回事件。

    领域层会自行逐对比较，这里的排序只影响下标平局与展示，不影响判定结果。
    """

    return conn.execute(
        "SELECT * FROM events WHERE order_id = ? "
        "ORDER BY minute_epoch, source_system, serial_no, event_no",
        (order_id,),
    ).fetchall()


def get_batch(conn: sqlite3.Connection, batch_id: int | None) -> sqlite3.Row | None:
    if batch_id is None:
        return None
    return conn.execute(
        "SELECT * FROM supplement_batches WHERE id = ?", (batch_id,)
    ).fetchone()


def list_relations(conn: sqlite3.Connection, batch_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM supplement_relations WHERE batch_id = ? ORDER BY position",
        (batch_id,),
    ).fetchall()


def list_batches_for_order(conn: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM supplement_batches WHERE order_id = ? ORDER BY id DESC",
        (order_id,),
    ).fetchall()


def insert_batch(
    conn: sqlite3.Connection,
    *,
    order_id: int,
    relations: list[dict[str, str]],
    status: str,
    submitted_by: str | None,
    note: str | None,
    reason: str | None,
) -> int:
    cur = conn.execute(
        "INSERT INTO supplement_batches "
        "(order_id, submitted_by, note, status, reason, relation_count) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (order_id, submitted_by, note, status, reason, len(relations)),
    )
    batch_id = int(cur.lastrowid)
    for pos, rel in enumerate(relations):
        conn.execute(
            "INSERT INTO supplement_relations "
            "(batch_id, order_id, position, before_event_no, after_event_no) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                batch_id,
                order_id,
                pos,
                rel["before_event_no"],
                rel["after_event_no"],
            ),
        )
    return batch_id


def activate_batch(conn: sqlite3.Connection, order_id: int, batch_id: int) -> int:
    """把已接受批次置为该单当前生效补证，版本号 +1，返回新版本号。"""

    row = conn.execute(
        "SELECT effective_version FROM orders WHERE id = ?", (order_id,)
    ).fetchone()
    new_version = int(row["effective_version"]) + 1
    conn.execute(
        "UPDATE orders SET current_batch_id = ?, effective_version = ? WHERE id = ?",
        (batch_id, new_version, order_id),
    )
    return new_version
