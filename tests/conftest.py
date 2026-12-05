"""pytest 共享夹具。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

ROOT = Path(__file__).resolve().parent.parent
NOV_SAMPLE = json.loads(
    (ROOT / "data" / "sample_month_2026-11.json").read_text(encoding="utf-8")
)
DEC_SAMPLE = json.loads(
    (ROOT / "data" / "sample_month_2026-12.json").read_text(encoding="utf-8")
)
EXAMPLES = ROOT / "examples"


@pytest.fixture()
def client(tmp_path):
    """每个测试一个全新的临时 SQLite 数据库。"""

    app = create_app(db_path=str(tmp_path / "pytest.db"))
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def nov_payload() -> dict:
    return NOV_SAMPLE


@pytest.fixture()
def dec_payload() -> dict:
    return DEC_SAMPLE


def example_payload(name: str) -> dict:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))
