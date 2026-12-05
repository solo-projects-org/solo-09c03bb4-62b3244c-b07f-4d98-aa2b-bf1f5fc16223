#!/usr/bin/env bash
# =============================================================================
# GSB 月度日志重导 × 补证提交 交错场景试跑脚本
#
# 前提：服务已启动（docker compose up --build -d，或本地 uvicorn）。
# 运行：
#   bash examples/race_requests.sh
#   BASE_URL=http://host:8000 bash examples/race_requests.sh
#
# 脚本使用 2026-09 演示月份（不影响 requests.sh 使用的 2026-11/12 样例），
# 逐条演示修复后的并发口径：
#   A. 基线：导入 v1 日志 -> 补证相容 -> 201 生效（版本 1）
#   B. 重导先生效-矛盾批：替换为 v2（新日志强制 E1<E2）-> 同一补证重新校验
#      成环 -> 409 留档退回，现行补证照旧（版本仍为 0，因为重导已清旧批）
#   C. 重导先生效-工单移除：替换为 v3（WO-RACE-001 消失）-> 补证返回 404，
#      且任何工单都不新增该批（WO-RACE-002 批次历史为空）
#   D. 重导先生效-相容批：替换为 v4（仍为同分钟歧义）-> 补证 201 照常生效
#   E. 补证先生效：再提交一次补证（版本 2）-> 重导 v4 整月替换，旧批次被
#      级联清除、版本归零（“重导照常清除旧批次”）
#   F. 重导完成后按新日志及其生效补证出数：月清单 / 工单详情 / 批次历史
# 真正的多线程并发压测见 scripts/interleave_check.py。
# 重复运行安全：每次开头都重新导入 v1 整月快照。
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
EX="$ROOT/examples"
PY="${PYTHON:-python3}"
MONTH="2026-09"
ORDER="WO-RACE-001"
OTHER="WO-RACE-002"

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
s = open(sys.argv[1], encoding="utf-8").read()
try:
    print(json.dumps(json.loads(s), ensure_ascii=False, indent=2))
except Exception:
    print(s)
PYEOF
  rm -f "$tmp"
}

echo "服务地址: $BASE_URL | 演示月份: $MONTH"

# --- A. 基线：v1 初始日志 + 相容补证 201 生效 -------------------------------
call POST "/api/v1/months/$MONTH/import" "$EX/race_month_2026-09_v1.json"
call POST "/api/v1/orders/$ORDER/supplement-batches" "$EX/race_batch_compatible.json"
call GET  "/api/v1/orders/$ORDER/supplement-batches"

# --- B. 重导先生效（v2 新日志）-> 矛盾批 409 退回留档，现行补证照旧 ----------
# 先重导（整月替换会清掉 A 的批次，版本归零），再提交同一补证：
# v2 中 RA-E1(08:00) < RA-E2(08:01) 已是日志强制边，补证要求 E2<E1，成环。
call POST "/api/v1/months/$MONTH/import" "$EX/race_month_2026-09_v2_contradiction.json"
call POST "/api/v1/orders/$ORDER/supplement-batches" "$EX/race_batch_contradicts_new_log.json"
call GET  "/api/v1/orders/$ORDER"
call GET  "/api/v1/orders/$ORDER/supplement-batches"

# --- C. 重导先生效（v3 移除工单）-> 404，任何工单都不新增该批 ---------------
call POST "/api/v1/months/$MONTH/import" "$EX/race_month_2026-09_v3_order_removed.json"
call POST "/api/v1/orders/$ORDER/supplement-batches" "$EX/race_batch_compatible.json"
call GET  "/api/v1/orders/$ORDER"
call GET  "/api/v1/orders/$OTHER/supplement-batches"

# --- D. 重导先生效（v4 仍歧义）-> 相容批 201 照常生效 ------------------------
call POST "/api/v1/months/$MONTH/import" "$EX/race_month_2026-09_v4_compatible.json"
call POST "/api/v1/orders/$ORDER/supplement-batches" "$EX/race_batch_compatible.json"

# --- E. 补证先生效（再报一次，版本 2）-> 重导照常清除旧批次 -----------------
call POST "/api/v1/orders/$ORDER/supplement-batches" "$EX/race_batch_compatible.json"
call POST "/api/v1/months/$MONTH/import" "$EX/race_month_2026-09_v4_compatible.json"
call GET  "/api/v1/orders/$ORDER"

# --- F. 重导完成后按新日志及其生效补证出数 ----------------------------------
call GET  "/api/v1/months/$MONTH/violations"
call GET  "/api/v1/months/$MONTH/violations?basis=log"
call GET  "/api/v1/months/$MONTH/report"

echo
echo "======================================================================"
echo "交错场景演示完成。多线程真实并发压测请运行："
echo "  python3 scripts/interleave_check.py $BASE_URL 15"
echo "======================================================================"
