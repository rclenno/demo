# Gunicorn 配置（全部支持环境变量覆盖，适配 Docker / GitHub Actions / PythonAnywhere / 自有服务器）
import os
from pathlib import Path

BASE_DIR = Path(os.environ.get('WAREHOUSE_CHDIR') or Path(__file__).resolve().parent)
chdir = str(BASE_DIR)

workers = int(os.environ.get('GUNICORN_WORKERS', '2'))
threads = int(os.environ.get('GUNICORN_THREADS', '2'))
worker_class = os.environ.get('GUNICORN_WORKER_CLASS', 'sync')
bind = os.environ.get('WAREHOUSE_BIND') or os.environ.get('BIND') or '0.0.0.0:{}'.format(
    os.environ.get('PORT', '8000'))

# 仅显式指定运行用户时才切换，容器环境默认以当前用户运行
_run_as = (os.environ.get('WAREHOUSE_RUN_AS') or '').strip()
if _run_as:
    user = _run_as

_pidfile = (os.environ.get('WAREHOUSE_PIDFILE') or '').strip()
if _pidfile:
    pidfile = _pidfile

# '-' 表示输出到标准输出/错误，便于 Docker / systemd / GitHub Actions 收集日志
accesslog = os.environ.get('WAREHOUSE_ACCESSLOG', '-')
errorlog = os.environ.get('WAREHOUSE_ERRORLOG', '-')
loglevel = os.environ.get('GUNICORN_LOGLEVEL', 'info')
timeout = int(os.environ.get('GUNICORN_TIMEOUT', '120'))
graceful_timeout = int(os.environ.get('GUNICORN_GRACEFUL_TIMEOUT', '30'))
keepalive = int(os.environ.get('GUNICORN_KEEPALIVE', '5'))
