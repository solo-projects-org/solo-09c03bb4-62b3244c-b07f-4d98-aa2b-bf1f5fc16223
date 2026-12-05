# 运行镜像：Python 3.11 + FastAPI + SQLite（stdlib）
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DB_PATH=/data/quality.db

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用代码与随镜像提供的样例月度日志
COPY app ./app
COPY data ./data
COPY deploy/entrypoint.sh /usr/local/bin/gsb-entrypoint.sh
RUN chmod +x /usr/local/bin/gsb-entrypoint.sh

# 非 root 运行；/data 为 SQLite 数据卷挂载点
RUN groupadd -r appuser && useradd -r -g appuser -d /app -s /usr/sbin/nologin appuser \
    && mkdir -p /data && chown -R appuser:appuser /data /app
USER appuser

EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3); raise SystemExit(0 if r.status == 200 else 1)"

ENTRYPOINT ["gsb-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
