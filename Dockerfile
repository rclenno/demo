# 仓库管理系统生产镜像（适配 GitHub Actions / GHCR / 任意容器平台）
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PORT=8000 \
    WAREHOUSE_CHDIR=/app \
    WAREHOUSE_DB_PATH=/app/data/warehouse.db \
    SECRET_KEY_FILE=/app/data/.secret_key \
    BACKUP_DIR=/app/data/backups \
    UPLOAD_FOLDER=/app/data/uploads \
    WAREHOUSE_BIND=0.0.0.0:8000 \
    WAREHOUSE_PIDFILE=/app/data/gunicorn.pid \
    WAREHOUSE_ACCESSLOG=- \
    WAREHOUSE_ERRORLOG=- \
    GUNICORN_WORKERS=2 \
    GUNICORN_THREADS=2

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN useradd --create-home --uid 10001 appuser && \
    mkdir -p /app/data/backups /app/data/uploads /app/instance && \
    chown -R appuser:appuser /app/data /app/instance

USER appuser
VOLUME ["/app/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/ping', timeout=3).status == 200 else 1)"

CMD ["gunicorn", "-c", "gunicorn_conf.py", "wsgi:application"]
