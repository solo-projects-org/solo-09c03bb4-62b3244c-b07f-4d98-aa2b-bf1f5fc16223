"""CLI 工具测试：init-db / seed 可在全新数据库上直接导入样例月度日志。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from app import cli

ROOT = Path(__file__).resolve().parent.parent


def test_cli_init_and_seed(tmp_path, capsys):
    db_path = str(tmp_path / "cli.db")
    nov = str(ROOT / "data" / "sample_month_2026-11.json")
    dec = str(ROOT / "data" / "sample_month_2026-12.json")

    rc = cli.main(["--db-path", db_path, "init-db"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "数据库已初始化" in out

    rc = cli.main(["--db-path", db_path, "seed", "--file", nov, dec])
    assert rc == 0
    out = capsys.readouterr().out
    assert "7 单 / 32 事件" in out
    assert "2 单 / 4 事件" in out

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 9
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 36
        months = {r[0] for r in conn.execute("SELECT month FROM months")}
        assert months == {"2026-11", "2026-12"}
    finally:
        conn.close()


def test_cli_seed_creates_schema_on_fresh_db(tmp_path):
    # 不先 init-db，seed 也应自动建表（容器入口场景）。
    db_path = str(tmp_path / "fresh.db")
    rc = cli.main(
        [
            "--db-path",
            db_path,
            "seed",
            "--file",
            str(ROOT / "data" / "sample_month_2026-12.json"),
        ]
    )
    assert rc == 0
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 2
    finally:
        conn.close()
