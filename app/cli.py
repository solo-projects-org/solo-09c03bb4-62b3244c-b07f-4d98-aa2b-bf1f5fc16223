"""命令行工具：初始化数据库 / 直接把样例月度日志导入 DB。

用法::

    python -m app.cli init-db
    python -m app.cli seed --file data/sample_month_2026-11.json
    DB_PATH=/data/quality.db python -m app.cli seed
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import config, db, ingest


def _load_payload(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli", description="工单合规核查服务的本地运维工具"
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help=f"SQLite 路径（默认取 DB_PATH 或 {config.default_db_path()}）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="创建/升级表结构（幂等）")

    seed_p = sub.add_parser("seed", help="导入一个月度日志 JSON 文件")
    seed_p.add_argument(
        "--file",
        default=str(config.DATA_DIR / "sample_month_2026-11.json"),
        help="月度日志 JSON 路径",
    )
    seed_p.add_argument("--month", default=None, help="覆盖路径月份")
    seed_p.add_argument(
        "extra_files",
        nargs="*",
        help="可选：额外的月度 JSON 文件（如 2026-12 样例）",
    )

    args = parser.parse_args(argv)
    db_path = args.db_path or config.default_db_path()

    if args.command == "init-db":
        db.init_db(db_path)
        print(f"[ok] 数据库已初始化: {db_path}")
        return 0

    # seed 可能运行在全新数据卷上（如容器入口先于服务启动），先确保表存在。
    db.init_db(db_path)
    files = [Path(args.file)] + [Path(p) for p in args.extra_files]
    total = {"orders_imported": 0, "events_imported": 0}
    for path in files:
        payload = _load_payload(path)
        month = args.month or payload.get("month")
        if not month:
            print(f"[skip] {path}: 缺少 month 字段且未指定 --month", file=sys.stderr)
            return 2
        normalized = ingest.normalize_import(month, payload)
        payload_hash = db.sha256_json(payload)
        with db.transaction(db_path) as conn:
            summary = db.replace_month_import(
                conn,
                month=month,
                source=payload.get("source") or path.name,
                normalized_orders=normalized,
                payload_hash=payload_hash,
            )
        total["orders_imported"] += summary["orders_imported"]
        total["events_imported"] += summary["events_imported"]
        print(
            f"[ok] {path.name} -> month={month}: "
            f"{summary['orders_imported']} 单 / {summary['events_imported']} 事件"
        )
    print(f"[done] 合计 {total['orders_imported']} 单 / {total['events_imported']} 事件 -> {db_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
