"""补证提交与月度日志重导交错的并发回归测试。

这些用例用一个独立数据库连接手动持有 ``BEGIN IMMEDIATE`` 写锁，确定性地复现
“补证请求正在处理时，月度重导先拿到写锁并提交新日志”的交错时序，验证：

* 重导先生效 -> 补证拿锁后按工单号读到的是**新日志**并重新校验：
  矛盾批 409 留档退回、现行补证照旧；相容批 201 照常生效；
* 工单已被新日志移除 -> 404，且任何工单都不新增该批；
* 批次只可能挂到工单号对应的当前工单，不会因 rowid 复用挂到别的工单；
* 补证先生效时，重导照常整月替换并清除旧批次（既有重导语义保持不变）；
* 重导持锁期间查询接口照常工作，读到的是重导前的完整一致快照。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db, ingest
from app.main import create_app

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"
MONTH = "2026-09"
ORDER = "WO-RACE-001"
OTHER_ORDER = "WO-RACE-002"
BATCH_PATH = "race_batch_contradicts_new_log.json"
COMPAT_BATCH_PATH = "race_batch_compatible.json"


def _load(name: str) -> dict:
    return json.loads((EXAMPLES_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture()
def ctx(tmp_path):
    app = create_app(db_path=str(tmp_path / "race.db"))
    client = TestClient(app)
    with client:
        client.post(f"/api/v1/months/{MONTH}/import", json=_load("race_month_2026-09_v1.json"))
        yield _Ctx(app, client)


class _Ctx:
    def __init__(self, app, client):
        self.app = app
        self.client = client

    def reimport_under_lock(self, payload_name: str):
        """返回 (线程, 已持锁事件, 放行事件)：线程内先拿写锁再等待放行。"""
        payload = _load(payload_name)
        lock_held = threading.Event()
        proceed = threading.Event()

        def run():
            conn = db.connect(self.app.state.db_path)
            try:
                conn.execute("BEGIN IMMEDIATE")
                normalized = ingest.normalize_import(MONTH, payload)
                lock_held.set()
                proceed.wait(10)
                db.replace_month_import(
                    conn,
                    month=MONTH,
                    source=payload["source"],
                    normalized_orders=normalized,
                    payload_hash=db.sha256_json(payload),
                )
                conn.commit()
            finally:
                conn.close()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        assert lock_held.wait(10), "重导线程未能在时限内取得写锁"
        return t, proceed

    def post_batch_concurrent(self, batch_name: str, order_no: str = ORDER):
        """在独立线程里发起补证请求（独立 TestClient/独立连接）。"""
        holder: dict = {}

        def run():
            # 每个工作线程独立 TestClient，避免跨线程共享 portal。
            with TestClient(self.app) as c:
                holder["resp"] = c.post(
                    f"/api/v1/orders/{order_no}/supplement-batches",
                    json=_load(batch_name),
                )

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t, holder


def test_reimport_first_contradictory_batch_rejected_against_new_log(ctx):
    # 重导先持写锁并在放行后提交 v2（新日志强制 RA-E1 < RA-E2）。
    t_reimport, proceed = ctx.reimport_under_lock("race_month_2026-09_v2_contradiction.json")
    # 补证请求在重导持锁期间发出：BEGIN IMMEDIATE 阻塞等待写锁。
    t_post, holder = ctx.post_batch_concurrent(BATCH_PATH)
    t_post.join(0.5)
    assert t_post.is_alive(), "补证请求应在写锁上等待，而非提前返回"

    proceed.set()
    t_reimport.join(10)
    t_post.join(10)
    assert not t_reimport.is_alive() and not t_post.is_alive()

    resp = holder["resp"]
    # 关键：按新日志重新校验，本批与新日志成环 -> 409 退回（旧实现会误判 201）。
    assert resp.status_code == 409, resp.text
    err = resp.json()["detail"]
    assert err["error_code"] == "SUPPLEMENT_INCONSISTENT"
    assert {"RA-E1", "RA-E2"} <= set(err["cycle_event_nos"])
    assert err["effective_version"] == 0
    assert err["effective_relations"] == []

    # 留档退回：批次历史里有且仅有一条 rejected，现行补证照旧。
    detail = ctx.client.get(f"/api/v1/orders/{ORDER}").json()
    assert detail["effective_version"] == 0
    assert detail["current_batch"] is None
    assert detail["effective_convicts"] is False
    history = ctx.client.get(
        f"/api/v1/orders/{ORDER}/supplement-batches"
    ).json()
    assert len(history["batches"]) == 1
    assert history["batches"][0]["status"] == "rejected"
    assert history["batches"][0]["batch_id"] == err["batch_id"]

    # 新日志 v2 下 R(08:00)->P(08:01)->L(08:02) 本身是合规序列，且补证已退回，
    # 因此该单不在违规清单中（清单按新日志及其生效补证出数）。
    listing = ctx.client.get(f"/api/v1/months/{MONTH}/violations").json()
    nos = {o["order_no"] for o in listing["orders"]}
    assert ORDER not in nos


def test_reimport_first_order_removed_returns_404_and_no_batch_anywhere(ctx):
    t_reimport, proceed = ctx.reimport_under_lock(
        "race_month_2026-09_v3_order_removed.json"
    )
    t_post, holder = ctx.post_batch_concurrent(BATCH_PATH)
    t_post.join(0.5)
    assert t_post.is_alive()

    proceed.set()
    t_reimport.join(10)
    t_post.join(10)

    resp = holder["resp"]
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"]["error_code"] == "ORDER_NOT_FOUND"

    # 工单确实已不存在；任何工单都不新增该批。
    assert ctx.client.get(f"/api/v1/orders/{ORDER}").status_code == 404
    other_history = ctx.client.get(
        f"/api/v1/orders/{OTHER_ORDER}/supplement-batches"
    ).json()
    assert other_history["batches"] == []
    with db.transaction(ctx.app.state.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM supplement_batches").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM supplement_relations").fetchone()[0] == 0


def test_reimport_first_compatible_batch_accepted_against_new_log(ctx):
    t_reimport, proceed = ctx.reimport_under_lock(
        "race_month_2026-09_v4_compatible.json"
    )
    t_post, holder = ctx.post_batch_concurrent(COMPAT_BATCH_PATH)
    t_post.join(0.5)
    assert t_post.is_alive()

    proceed.set()
    t_reimport.join(10)
    t_post.join(10)

    resp = holder["resp"]
    assert resp.status_code == 201, resp.text
    body = resp.json()
    # 用新日志重新校验后仍相容：生效，版本 1，且回包按本批生效时的数据生成。
    assert body["status"] == "accepted"
    assert body["effective_version"] == 1
    assert body["order"]["order_no"] == ORDER
    assert body["effective_convicts"] is True
    assert body["minimal_evidence_size"] == 1

    detail = ctx.client.get(f"/api/v1/orders/{ORDER}").json()
    assert detail["effective_version"] == 1
    assert [(r["before_event_no"], r["after_event_no"])
            for r in detail["current_relations"]] == [("RA-E2", "RA-E1")]


def test_accepted_batch_never_attaches_to_another_order_after_rowid_reuse(ctx):
    # v3 移除 ORDER（rowid 空出），重导后先确认当前工单 id 布局，再对 ORDER
    # 之外的同月工单做补证：批次必须挂在该工单号自己的 id 上。
    r = ctx.client.post(
        f"/api/v1/months/{MONTH}/import",
        json=_load("race_month_2026-09_v3_order_removed.json"),
    )
    assert r.status_code == 201
    # 再导回 v4，ORDER 被重建（SQLite 可能复用之前的 rowid）。
    r = ctx.client.post(
        f"/api/v1/months/{MONTH}/import",
        json=_load("race_month_2026-09_v4_compatible.json"),
    )
    assert r.status_code == 201

    resp = ctx.client.post(
        f"/api/v1/orders/{OTHER_ORDER}/supplement-batches",
        json={
            "relations": [
                {"before_event_no": "RB-E2", "after_event_no": "RB-E1"}
            ]
        },
    )
    assert resp.status_code == 201, resp.text
    batch_id = resp.json()["batch_id"]

    with db.transaction(ctx.app.state.db_path) as conn:
        row = conn.execute(
            "SELECT b.order_id, o.order_no FROM supplement_batches b "
            "JOIN orders o ON o.id = b.order_id WHERE b.id = ?",
            (batch_id,),
        ).fetchone()
        assert row is not None
        assert row["order_no"] == OTHER_ORDER
        # ORDER 名下没有任何批次。
        assert conn.execute(
            "SELECT COUNT(*) FROM supplement_batches b "
            "JOIN orders o ON o.id = b.order_id WHERE o.order_no = ?",
            (ORDER,),
        ).fetchone()[0] == 0


def test_supplement_first_reimport_still_replaces_and_clears_old_batches(ctx):
    # 补证先生效。
    resp = ctx.client.post(
        f"/api/v1/orders/{ORDER}/supplement-batches",
        json=_load(COMPAT_BATCH_PATH),
    )
    assert resp.status_code == 201
    assert resp.json()["effective_version"] == 1

    # 重导照常整月替换：旧工单及其批次被级联清除，新工单版本归零。
    r = ctx.client.post(
        f"/api/v1/months/{MONTH}/import",
        json=_load("race_month_2026-09_v4_compatible.json"),
    )
    assert r.status_code == 201
    assert r.json()["replaced_existing_month"] is True

    detail = ctx.client.get(f"/api/v1/orders/{ORDER}").json()
    assert detail["effective_version"] == 0
    assert detail["current_batch"] is None
    assert detail["batch_history"] == []
    with db.transaction(ctx.app.state.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM supplement_batches").fetchone()[0] == 0


def test_successful_response_survives_order_removed_before_reply(ctx, monkeypatch):
    # 模拟“补证已提交生效，但回包前工单被下一次重导移除”：
    # 在写会话提交完成、端点 return 之前，用另一连接整月重导为 v3（移除工单）。
    from app import main as main_module

    original_session = db.session
    removed = {"done": False}

    def wrapped_session(db_path=None, *, write=False):
        cm = original_session(db_path, write=write)
        if not write:
            return cm

        class _Wrap:
            def __enter__(self_inner):
                self_inner.conn = cm.__enter__()
                return self_inner.conn

            def __exit__(self_inner, exc_type, exc, tb):
                result = cm.__exit__(exc_type, exc, tb)
                # 补证写事务提交后（无异常），立即在独立事务里重导移除该工单。
                if exc_type is None and not removed["done"]:
                    removed["done"] = True
                    payload = _load("race_month_2026-09_v3_order_removed.json")
                    with original_session(db_path, write=True) as remover:
                        normalized = ingest.normalize_import(MONTH, payload)
                        db.replace_month_import(
                            remover,
                            month=MONTH,
                            source=payload["source"],
                            normalized_orders=normalized,
                            payload_hash=db.sha256_json(payload),
                        )
                return result

        return _Wrap()

    monkeypatch.setattr(main_module.db, "session", wrapped_session)

    resp = ctx.client.post(
        f"/api/v1/orders/{ORDER}/supplement-batches",
        json=_load(COMPAT_BATCH_PATH),
    )
    # 即便工单在回包前已被移除，成功回包仍按本批生效时的数据生成。
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "accepted"
    assert body["effective_version"] == 1
    assert body["order"]["order_no"] == ORDER
    assert body["order"]["effective_version"] == 1
    assert body["minimal_evidence_size"] == 1
    # 回包之后工单确实已不存在。
    assert ctx.client.get(f"/api/v1/orders/{ORDER}").status_code == 404


def test_reads_continue_during_reimport_and_see_consistent_snapshot(ctx):
    t_reimport, proceed = ctx.reimport_under_lock(
        "race_month_2026-09_v2_contradiction.json"
    )
    try:
        # 重导事务尚未提交：所有读接口照常 200，且读到重导前的完整快照。
        for path in (
            f"/api/v1/months/{MONTH}/report",
            f"/api/v1/months/{MONTH}/violations",
            f"/api/v1/months/{MONTH}/violations?basis=log",
            f"/api/v1/orders/{ORDER}",
            f"/api/v1/orders/{ORDER}/supplement-batches",
        ):
            r = ctx.client.get(path)
            assert r.status_code == 200, (path, r.status_code, r.text)

        detail = ctx.client.get(f"/api/v1/orders/{ORDER}").json()
        # 重导前 RA-E2 仍是 08:00（同分钟歧义），单凭日志不能定案。
        assert detail["events"][1]["minute_utc"] == "2026-09-01T08:00Z"
        assert detail["log_alone_convicts"] is False
    finally:
        proceed.set()
        t_reimport.join(10)

    # 重导完成后按新日志出数：RA-E2 已挪到 08:01，R->P->L 分钟全固定且合规，
    # 单凭日志不能定案（与重导前同分钟歧义的结论来源不同）。
    detail = ctx.client.get(f"/api/v1/orders/{ORDER}").json()
    assert detail["events"][1]["minute_utc"] == "2026-09-01T08:01Z"
    assert detail["log_alone_convicts"] is False
    assert detail["effective_convicts"] is False
    # 分钟边已固定为 E1<E2、E2<E3、E1<E3。
    constraint_pairs = {
        (c["before_event_no"], c["after_event_no"])
        for c in detail["log_constraints"]
    }
    assert ("RA-E1", "RA-E2") in constraint_pairs
