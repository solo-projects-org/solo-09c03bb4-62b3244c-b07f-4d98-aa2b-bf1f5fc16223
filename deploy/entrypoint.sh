#!/bin/sh
# 容器入口：可选地在启动 uvicorn 前把随镜像的样例月度日志导入数据卷。
# AUTO_SEED=1 时执行；默认不自动播种（由调用方通过导入 API 写入自己的日志）。
set -e

if [ "${AUTO_SEED:-0}" = "1" ]; then
  echo "[entrypoint] AUTO_SEED=1：导入随镜像样例月度日志 (2026-11/2026-12)"
  python3 -m app.cli seed \
    --file data/sample_month_2026-11.json \
    data/sample_month_2026-12.json
fi

exec "$@"
