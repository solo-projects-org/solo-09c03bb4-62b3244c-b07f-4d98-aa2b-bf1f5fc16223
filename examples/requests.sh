#!/usr/bin/env bash
# =============================================================================
# GSB 车间工单放行合规核查 —— 可试跑 API 全流程脚本
#
# 前提：服务已启动（任选其一）
#   docker compose up --build        # 在仓库根目录
#   或本地：python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
#
# 运行：
#   bash examples/requests.sh
# 自定义地址：
#   BASE_URL=http://127.0.0.1:8000 bash examples/requests.sh
#
# 脚本会：导入 2026-11/2026-12 完整月度日志 -> 查看日志口径违规清单 ->
# 对 002/003 提交经核实补证 -> 演示 006 矛盾换报被 409 退回且查询不变 ->
# 演示 422 校验 -> 重新提交 006 正确补证 -> 输出最终有效口径月度清单。
# 重复运行安全：月度导入为整月替换，会重置该月补证。
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
EX="$ROOT/examples"
PY="${PYTHON:-python3}"

# call METHOD PATH [JSON_FILE] —— 打印 HTTP 状态码与美化后的响应体。
call() {
  local method="$1" path="$2" file="${3:-}"
  local tmp code
  tmp="$(mktemp)"
  local args=(-sS -X "$method" -o "$tmp" -w '%{http_code}')
  if [[ -n "$file" ]]; then
    args+=(-H 'Content-Type: application/json' --data-binary "@$file")
  fi
  echo
  echo "======================================================================"
  echo ">>> $method $BASE_URL$path${file:+  (body: ${file#"$ROOT"/})}"
  echo "======================================================================"
  code="$(curl "${args[@]}" "$BASE_URL$path" || true)"
  echo "[HTTP $code]"
  "$PY" - "$tmp" <<'PYEOF'
import json, sys
p = sys.argv[1]
s = open(p, encoding="utf-8").read()
try:
    print(json.dumps(json.loads(s), ensure_ascii=False, indent=2))
except Exception:
    print(s)
PYEOF
  rm -f "$tmp"
}

# 紧凑打印违规清单表格。
show_list() {
  local path="$1"
  echo
  echo "----------------------------------------------------------------------"
  echo ">>> 紧凑清单: GET $path"
  echo "----------------------------------------------------------------------"
  curl -sS "$BASE_URL$path" | "$PY" "$EX/show_violations.py"
}

echo "服务地址: $BASE_URL"
echo "仓库根目录: $ROOT"

# 0. 健康检查与服务目录
call GET /healthz
call GET /

# 1. 按月导入完整工单日志（2026-11 主样例 + 2026-12 跨月样例）
call POST /api/v1/months/2026-11/import "$ROOT/data/sample_month_2026-11.json"
call POST /api/v1/months/2026-12/import "$ROOT/data/sample_month_2026-12.json"

# 2. 导入后先看“仅凭日志”的按月违规清单：
#    预期 2026-11：WO-2026-11-001 / 004 / 007（minimal_evidence 均为空集）
#    2026-12：WO-2026-12-001
show_list /api/v1/months/2026-11/violations?basis=log
show_list /api/v1/months/2026-12/violations?basis=log

# 3. 全量月报（含每张工单的事件、约束、合规/违规示例与批次历史）
call GET /api/v1/months/2026-11/report

# 4. WO-2026-11-002：同分钟跨系统 R/P 顺序不明，提交 1 条核实关系
#    （P 早于 R），联合日志后所有顺序均为 P<R<L 违规 -> 最小凭据 1 条。
call POST /api/v1/orders/WO-2026-11-002/supplement-batches "$EX/batch_1102_convict.json"

# 5. WO-2026-11-003：三条同分钟跨系统事件，整批 3 条（含 1 条冗余传递关系）。
#    最小子集应为前 2 条链（P<R 且 R<L），第 3 条被剔除。
call POST /api/v1/orders/WO-2026-11-003/supplement-batches "$EX/batch_1103_chain.json"

# 6. WO-2026-11-006：先提交与日志分钟顺序矛盾的批次 -> 409 退回。
#    该批落 rejected 审计记录，但不生效。
call POST /api/v1/orders/WO-2026-11-006/supplement-batches "$EX/batch_1106_contradictory.json"

# 7. 换报被退回后查询沿用原结果：006 仍为 version=0、无现行补证、
#    且不在有效口径违规清单中（下面第 9 步可对照）。
call GET /api/v1/orders/WO-2026-11-006
call GET /api/v1/orders/WO-2026-11-006/supplement-batches

# 8. 错误请求演示：未知事件号 -> 422；单批 7 条超上限 -> 422。
call POST /api/v1/orders/WO-2026-11-002/supplement-batches "$EX/batch_unknown_event.json"
call POST /api/v1/orders/WO-2026-11-001/supplement-batches "$EX/batch_over_limit.json"
call GET /api/v1/orders/DOES-NOT-EXIST

# 9. 006 重新提交正确补证 -> 201 生效，最小凭据 1 条。
call POST /api/v1/orders/WO-2026-11-006/supplement-batches "$EX/batch_1106_correct.json"

# 10. 最终：默认 effective 口径月度清单（每次查询都读同一份已生效数据）
show_list /api/v1/months/2026-11/violations
show_list /api/v1/months/2026-11/violations?basis=log
show_list /api/v1/months/2026-12/violations

echo
echo "======================================================================"
echo "全流程完成。交互式体验请打开 Swagger: $BASE_URL/docs"
echo "======================================================================"
