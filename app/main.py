"""FastAPI 应用：月度日志导入、违规月报表、工单核查详情、整批换报。

运行：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
文档：启动后访问 ``/docs``（Swagger）与 ``/redoc``。
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__, analysis, config, db, domain, ingest
from .schemas import Basis, SupplementBatchIn, MonthImportIn


def create_app(db_path: str | None = None) -> FastAPI:
    """构造应用；``db_path`` 主要供测试注入临时 SQLite 文件。"""

    path = db_path or config.default_db_path()
    db.init_db(path)

    app = FastAPI(
        title="车间工单放行合规核查 API",
        version=__version__,
        description=(
            "按月导入工单日志（返工/复检合格/放行，≤12 条/单），按 UTC 分钟与"
            "系统流水号还原偏序；判定在所有可能顺序下都违规的工单，并从现行"
            "补证中求条数最少的定案子集。"
        ),
    )
    app.state.db_path = path

    @app.exception_handler(ingest.ImportValidationError)
    async def _import_validation_handler(_request: Request, exc: ingest.ImportValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "error_code": "IMPORT_VALIDATION_FAILED",
                    "message": "月度日志未通过校验，整月未导入",
                    "errors": exc.errors,
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    async def _request_validation_handler(_request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "error_code": "REQUEST_VALIDATION_FAILED",
                    "message": "请求参数不满足接口约束",
                    "errors": exc.errors(),
                }
            },
        )

    @app.get("/healthz", tags=["meta"])
    def healthz(request: Request):
        # 顺带验证数据库可查询。
        conn = db.connect(request.app.state.db_path)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"status": "ok", "version": __version__, "db_path": request.app.state.db_path}

    @app.get("/", tags=["meta"])
    def root():
        return {
            "service": "gsb-workorder-release-compliance",
            "version": __version__,
            "docs": "/docs",
            "endpoints": {
                "import_month": f"POST {config.API_PREFIX}/months/{{month}}/import",
                "month_report": f"GET {config.API_PREFIX}/months/{{month}}/report",
                "month_violations": f"GET {config.API_PREFIX}/months/{{month}}/violations",
                "order_detail": f"GET {config.API_PREFIX}/orders/{{order_no}}",
                "submit_batch": f"POST {config.API_PREFIX}/orders/{{order_no}}/supplement-batches",
                "batch_history": f"GET {config.API_PREFIX}/orders/{{order_no}}/supplement-batches",
            },
        }

    # ------------------------------------------------------------------
    # 月份索引
    # ------------------------------------------------------------------

    @app.get(f"{config.API_PREFIX}/months", tags=["monthly-log"])
    def list_months(request: Request):
        with db.session(request.app.state.db_path) as conn:
            rows = conn.execute(
                "SELECT month, source, imported_at, order_count, event_count "
                "FROM months ORDER BY month"
            ).fetchall()
        return {
            "months": [dict(r) for r in rows],
            "count": len(rows),
            "generated_at": db.utc_now_iso(),
        }

    # ------------------------------------------------------------------
    # 月度导入
    # ------------------------------------------------------------------

    @app.post(
        f"{config.API_PREFIX}/months/{{month}}/import",
        tags=["monthly-log"],
        status_code=201,
    )
    def import_month(month: str, body: MonthImportIn, request: Request):
        ingest.validate_month(month)
        payload = body.model_dump(mode="json")
        # 语义校验失败会抛 ImportValidationError，由上面的处理器统一返回 422。
        normalized = ingest.normalize_import(month, payload)
        payload_hash = db.sha256_json(payload)

        # BEGIN IMMEDIATE：与补证提交共用同一把写锁，重导与补证不会互相穿插；
        # 整月替换在一个事务内提交，读侧要么看到旧月份、要么看到完整新月份。
        with db.session(request.app.state.db_path, write=True) as conn:
            existed = conn.execute(
                "SELECT 1 FROM months WHERE month = ?", (month,)
            ).fetchone() is not None
            summary = db.replace_month_import(
                conn,
                month=month,
                source=body.source,
                normalized_orders=normalized,
                payload_hash=payload_hash,
            )

        return {
            "month": month,
            "source": body.source,
            "imported_at": db.utc_now_iso(),
            "replaced_existing_month": existed,
            "payload_sha256": payload_hash,
            **summary,
        }

    # ------------------------------------------------------------------
    # 按月报表 / 违规清单
    # ------------------------------------------------------------------

    @app.get(f"{config.API_PREFIX}/months/{{month}}/report", tags=["report"])
    def month_report(month: str, request: Request):
        ingest.validate_month(month)
        # 单事务读快照：重导进行期间整个报表要么基于旧月份、要么基于新月份，
        # 不会在同一响应里混用替换前后的数据。
        with db.session(request.app.state.db_path) as conn:
            month_row = conn.execute(
                "SELECT * FROM months WHERE month = ?", (month,)
            ).fetchone()
            if month_row is None:
                raise HTTPException(
                    status_code=404,
                    detail={
                        "error_code": "MONTH_NOT_FOUND",
                        "month": month,
                        "hint": "请先 POST /api/v1/months/{month}/import 导入该月完整日志",
                    },
                )
            orders = db.list_orders_for_month(conn, month)
            items = [analysis.analyze_order(conn, o) for o in orders]
            imported_at = month_row["imported_at"]
            source = month_row["source"]
            event_count = int(month_row["event_count"])

        log_definite = sum(1 for a in items if a["log_alone_convicts"])
        effective_definite = sum(1 for a in items if a["effective_convicts"])
        return {
            "month": month,
            "imported_at": imported_at,
            "source": source,
            "order_count": len(items),
            "event_count": event_count,
            "summary": {
                "log_alone_definite_violations": log_definite,
                "effective_definite_violations": effective_definite,
                "not_convicted_under_effective": len(items) - effective_definite,
            },
            "orders": items,
            "generated_at": db.utc_now_iso(),
        }

    @app.get(f"{config.API_PREFIX}/months/{{month}}/violations", tags=["report"])
    def month_violations(
        month: str,
        request: Request,
        basis: Basis = Query(
            "effective",
            description=(
                "effective=按日志+现行已生效补证的所有可能顺序判定（默认）；"
                "log=仅按日志偏序判定，此口径下 minimal_evidence 恒为空集。"
            ),
        ),
    ):
        ingest.validate_month(month)
        violation_orders: list[dict] = []
        with db.session(request.app.state.db_path) as conn:
            month_row = conn.execute(
                "SELECT 1 FROM months WHERE month = ?", (month,)
            ).fetchone()
            if month_row is None:
                raise HTTPException(
                    status_code=404,
                    detail={
                        "error_code": "MONTH_NOT_FOUND",
                        "month": month,
                        "hint": "请先 POST /api/v1/months/{month}/import 导入该月完整日志",
                    },
                )
            orders = db.list_orders_for_month(conn, month)
            for order_row in orders:
                analyzed = analysis.analyze_order(conn, order_row)
                if basis == "log":
                    if analyzed["log_alone_convicts"]:
                        violation_orders.append(
                            analysis.violation_item(analyzed, basis="log")
                        )
                elif analyzed["effective_convicts"]:
                    violation_orders.append(
                        analysis.violation_item(analyzed, basis="effective")
                    )

        return {
            "month": month,
            "basis": basis,
            "count": len(violation_orders),
            "criterion": "violates_in_every_possible_order_consistent_with_the_constraints",
            "orders": violation_orders,
            "generated_at": db.utc_now_iso(),
        }

    # ------------------------------------------------------------------
    # 工单详情 / 换报
    # ------------------------------------------------------------------

    @app.get(f"{config.API_PREFIX}/orders/{{order_no}}", tags=["order"])
    def order_detail(order_no: str, request: Request):
        with db.session(request.app.state.db_path) as conn:
            order_row = db.get_order_by_no(conn, order_no)
            if order_row is None:
                raise HTTPException(
                    status_code=404,
                    detail={"error_code": "ORDER_NOT_FOUND", "order_no": order_no},
                )
            return analysis.analyze_order(conn, order_row)

    @app.get(
        f"{config.API_PREFIX}/orders/{{order_no}}/supplement-batches",
        tags=["supplement"],
    )
    def list_supplement_batches(order_no: str, request: Request):
        with db.session(request.app.state.db_path) as conn:
            order_row = db.get_order_by_no(conn, order_no)
            if order_row is None:
                raise HTTPException(
                    status_code=404,
                    detail={"error_code": "ORDER_NOT_FOUND", "order_no": order_no},
                )
            batches = db.list_batches_for_order(conn, int(order_row["id"]))
            result = []
            for b in batches:
                rels = db.list_relations(conn, int(b["id"]))
                result.append(analysis._batch_dict(b, rels))
            effective_version = int(order_row["effective_version"])
            current_batch_id = order_row["current_batch_id"]
        return {
            "order_no": order_no,
            "effective_version": effective_version,
            "current_batch_id": current_batch_id,
            "batches": result,
        }

    @app.post(
        f"{config.API_PREFIX}/orders/{{order_no}}/supplement-batches",
        tags=["supplement"],
        status_code=201,
    )
    def submit_supplement_batch(
        order_no: str, body: SupplementBatchIn, request: Request
    ):
        """整批换报至多 6 条事件先后关系（与月度重导并发安全）。

        并发口径（月度日志重导可能在本请求处理期间发生）：

        * 整个处理在一个 ``BEGIN IMMEDIATE`` 写事务内，与月度重导的写事务
          由 SQLite 串行化。拿锁后**按工单号重新读取当前工单及其事件**——
          若重导已先提交，这里读到的必然是新日志：
            - 工单号在新月份中已不存在 -> 404，且不向任何工单写入该批；
            - 新日志下批次矛盾（联合后有环）-> 409 退回并留 rejected 档，
              该单现行补证照旧；
            - 新日志下仍相容 -> 201，批次挂在新日志的同一工单号上并生效，
              响应按本批生效那一刻的数据生成；
          若补证先拿锁，则重导等待本事务提交后再整月替换、照常清掉旧批次。
        * 所有响应数据在提交前物化为普通 dict；即便提交后、回包前工单又被
          下一次重导移除，回包仍描述本批生效时的数据（HTTP 成功不依赖工单
          之后是否仍存在）。
        """

        relations = [r.model_dump() for r in body.relations]

        # write=True -> BEGIN IMMEDIATE：若重导正持有写锁，这里在 busy_timeout
        # 内等待；重导提交后才拿锁，因此下面读到的一定是拿锁时刻的最新数据。
        with db.session(request.app.state.db_path, write=True) as conn:
            order_row = db.get_order_by_no(conn, order_no)
            if order_row is None:
                # 工单已被（先生效的）月度重导移除：未找到，且不新增任何批次。
                raise HTTPException(
                    status_code=404,
                    detail={"error_code": "ORDER_NOT_FOUND", "order_no": order_no},
                )

            event_rows = db.list_events(conn, int(order_row["id"]))
            events = analysis._to_events(event_rows)
            event_index = {ev.event_no: i for i, ev in enumerate(events)}

            errors: list[str] = []
            seen_pairs: set[tuple[str, str]] = set()
            for pos, rel in enumerate(relations):
                before, after = rel["before_event_no"], rel["after_event_no"]
                if before == after:
                    errors.append(
                        f"relations[{pos}]: 先后关系两端不能是同一事件 {before}"
                    )
                if before not in event_index:
                    errors.append(
                        f"relations[{pos}]: before_event_no={before!r} 不属于工单 {order_no}"
                    )
                if after not in event_index:
                    errors.append(
                        f"relations[{pos}]: after_event_no={after!r} 不属于工单 {order_no}"
                    )
                pair = (before, after)
                if pair in seen_pairs:
                    errors.append(
                        f"relations[{pos}]: 批次内重复关系 {before} -> {after}"
                    )
                seen_pairs.add(pair)
            if errors:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error_code": "RELATION_VALIDATION_FAILED",
                        "message": "补证关系语义校验失败，整批未受理",
                        "errors": errors,
                    },
                )

            base_edges = domain.log_edges(events)
            combined_edges = set(base_edges)
            relation_edges: list[tuple[int, int]] = []
            for rel in relations:
                edge = (
                    event_index[rel["before_event_no"]],
                    event_index[rel["after_event_no"]],
                )
                relation_edges.append(edge)
                combined_edges.add(edge)

            cycle = domain.extract_cycle(len(events), combined_edges)
            if cycle is not None:
                cycle_event_nos = [events[i].event_no for i in cycle]
                reason = (
                    "补证关系与日志约束联合后存在环，不存在同时符合日志和补证的顺序"
                )
                rejected_id = db.insert_batch(
                    conn,
                    order_id=int(order_row["id"]),
                    relations=relations,
                    status="rejected",
                    submitted_by=body.submitted_by,
                    note=body.note,
                    reason=reason,
                )
                # 退回档先单独落库提交；current_batch_id / effective_version
                # 不动，所有查询继续读到原已生效数据。提交后再抛 409，避免
                # 会话的异常回滚把审计记录一起回滚掉。
                effective_relations = analysis._current_relation_dicts(conn, order_row)
                conn.commit()
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error_code": "SUPPLEMENT_INCONSISTENT",
                        "message": reason,
                        "batch_id": rejected_id,
                        "cycle_event_nos": cycle_event_nos,
                        "order_no": order_no,
                        "effective_version": int(order_row["effective_version"]),
                        "current_batch_id": order_row["current_batch_id"],
                        "effective_relations": effective_relations,
                        "note": "该批已退回并记录为 rejected；工单继续使用原已生效数据",
                    },
                )

            batch_id = db.insert_batch(
                conn,
                order_id=int(order_row["id"]),
                relations=relations,
                status="accepted",
                submitted_by=body.submitted_by,
                note=body.note,
                reason=None,
            )
            new_version = db.activate_batch(
                conn, int(order_row["id"]), batch_id
            )

            # 在同一事务内、提交之前物化完整响应。此后即便工单在回包前被
            # 另一次重导移除，本响应仍按本批生效时的数据返回。
            refreshed = db.get_order_by_no(conn, order_no)
            result = analysis.analyze_order(conn, refreshed)
            response = {
                "batch_id": batch_id,
                "order_no": order_no,
                "status": "accepted",
                "effective_version": new_version,
                "message": "整批补证与日志相容，已生效并替换该单现行补证",
                "relation_count": len(relations),
                "effective_convicts": result["effective_convicts"],
                "log_alone_convicts": result["log_alone_convicts"],
                "minimal_evidence_size": result["minimal_evidence_size"],
                "minimal_evidence": result["minimal_evidence"],
                "order": result,
            }
        # 离开 with 块即提交（写锁释放，等待中的重导此时才能继续）。
        return response

    return app


# uvicorn app.main:app
app = create_app()
