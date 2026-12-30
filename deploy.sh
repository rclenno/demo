#!/bin/bash
# ==========================================
# 仓库管理系统 - 阿里云一键部署脚本
# 用法: bash deploy.sh
# 适用于: CentOS 7.x / Ubuntu 20.04+
# ==========================================

set -e

# ==========================================
# 配置项（均可通过环境变量覆盖，便于 GitHub Actions / 不同主机部署）
# ==========================================
PROJECT_DIR="${PROJECT_DIR:-/www/wwwroot/warehouse_app}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
PORT="${PORT:-8000}"
SERVICE_NAME="${SERVICE_NAME:-warehouse}"
RUN_AS="${WAREHOUSE_RUN_AS:-www}"

# 日志目录
LOG_DIR="${LOG_DIR:-/www/wwwlogs/python/warehouse_app}"

# 可选：环境变量文件（含 SECRET_KEY / INIT_ADMIN_PASSWORD / 邮件凭据等，不入库）
ENV_FILE="${ENV_FILE:-$PROJECT_DIR/.env}"

# 可选：Gunicorn 绑定与 worker 数
export WAREHOUSE_BIND="${WAREHOUSE_BIND:-0.0.0.0:$PORT}"
export WAREHOUSE_PIDFILE="${WAREHOUSE_PIDFILE:-$PROJECT_DIR/gunicorn.pid}"
export WAREHOUSE_ACCESSLOG="${WAREHOUSE_ACCESSLOG:-$LOG_DIR/gunicorn_access.log}"
export WAREHOUSE_ERRORLOG="${WAREHOUSE_ERRORLOG:-$LOG_DIR/gunicorn_error.log}"
export WAREHOUSE_RUN_AS="${RUN_AS}"
export GUNICORN_WORKERS="${GUNICORN_WORKERS:-2}"
export GUNICORN_THREADS="${GUNICORN_THREADS:-2}"

echo "=========================================="
echo "  仓库管理系统 - 部署脚本"
echo "=========================================="
echo ""

# ==========================================
# 1. 检查项目目录
# ==========================================
echo "[1/8] 检查项目目录..."
if [ ! -d "$PROJECT_DIR" ]; then
    echo "  创建项目目录: $PROJECT_DIR"
    mkdir -p "$PROJECT_DIR"
fi

if [ ! -f "$PROJECT_DIR/app.py" ]; then
    echo "  ❌ 未找到 app.py，请先将项目文件上传到 $PROJECT_DIR"
    echo "     scp -r app.py models.py requirements.txt gunicorn_conf.py templates/ static/ root@服务器IP:$PROJECT_DIR/"
    exit 1
fi
echo "  ✅ 项目目录正常"
cd "$PROJECT_DIR"
echo ""

# ==========================================
# 2. 检查 Python
# ==========================================
echo "[2/8] 检查 Python 环境..."
if ! command -v $PYTHON_BIN &> /dev/null; then
    echo "  ❌ 未安装 Python3，正在安装..."
    if command -v yum &> /dev/null; then
        yum install -y python3 python3-devel
    elif command -v apt &> /dev/null; then
        apt update && apt install -y python3 python3-dev python3-venv
    else
        echo "  ❌ 无法自动安装 Python3，请手动安装"
        exit 1
    fi
fi
echo "  ✅ Python: $($PYTHON_BIN --version 2>&1)"
echo ""

# ==========================================
# 3. 创建虚拟环境
# ==========================================
echo "[3/8] 创建 Python 虚拟环境..."
if [ ! -d "$PROJECT_DIR/venv" ]; then
    $PYTHON_BIN -m venv venv
    echo "  ✅ 虚拟环境已创建"
else
    echo "  ℹ️  虚拟环境已存在，跳过"
fi
echo ""

# ==========================================
# 4. 安装依赖
# ==========================================
echo "[4/8] 安装项目依赖..."
source venv/bin/activate
pip install --upgrade pip -q
pip install -r requirements.txt -q
echo "  ✅ 依赖安装完成"
echo ""

# ==========================================
# 5. 创建日志目录
# ==========================================
echo "[5/8] 创建日志目录..."
mkdir -p "$LOG_DIR"
echo "  ✅ 日志目录: $LOG_DIR"
echo ""

# ==========================================
# 6. 创建 www 用户
# ==========================================
echo "[6/8] 检查运行用户 ($RUN_AS)..."
if ! id "$RUN_AS" &> /dev/null; then
    useradd -r -s /sbin/nologin "$RUN_AS" 2>/dev/null || true
    echo "  ✅ $RUN_AS 用户已创建"
else
    echo "  ℹ️  $RUN_AS 用户已存在"
fi

# 确保 uploads、backups、instance 目录存在
mkdir -p uploads backups instance
# 设置目录权限
chown -R "$RUN_AS:$RUN_AS" "$PROJECT_DIR" 2>/dev/null || true
chown -R "$RUN_AS:$RUN_AS" "$LOG_DIR" 2>/dev/null || true
echo ""

# ==========================================
# 7. 停止旧服务
# ==========================================
echo "[7/8] 停止旧服务..."
if [ -f "$PROJECT_DIR/gunicorn.pid" ]; then
    OLD_PID=$(cat "$PROJECT_DIR/gunicorn.pid")
    if kill -0 "$OLD_PID" 2>/dev/null; then
        kill "$OLD_PID"
        sleep 2
        kill -9 "$OLD_PID" 2>/dev/null || true
        echo "  ✅ 旧 gunicorn 已停止 (PID: $OLD_PID)"
    else
        rm -f "$PROJECT_DIR/gunicorn.pid"
        echo "  ℹ️  旧进程不存在，跳过"
    fi
else
    echo "  ℹ️  无 PID 文件，跳过"
fi
pkill -f "gunicorn.*warehouse_app" 2>/dev/null || true
echo ""

# ==========================================
# 8. 启动服务
# ==========================================
if [ -f "$ENV_FILE" ]; then
    echo "  加载环境变量文件: $ENV_FILE"
    set -a
    # 仅读取 KEY=VALUE 行，忽略注释与空行
    source <(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$ENV_FILE" || true)
    set +a
fi
echo "[8/8] 启动 Gunicorn..."
gunicorn -c gunicorn_conf.py wsgi:application --daemon
sleep 2

# 验证启动
if [ -f "$PROJECT_DIR/gunicorn.pid" ]; then
    NEW_PID=$(cat "$PROJECT_DIR/gunicorn.pid")
    if kill -0 "$NEW_PID" 2>/dev/null; then
        echo "  ✅ Gunicorn 已启动 (PID: $NEW_PID)"
    else
        echo "  ❌ Gunicorn 启动失败"
        echo "  查看日志: tail -50 $LOG_DIR/gunicorn_error.log"
        exit 1
    fi
else
    echo "  ❌ PID 文件未生成"
    echo "  查看日志: tail -50 $LOG_DIR/gunicorn_error.log"
    exit 1
fi
echo ""

# ==========================================
# 验证访问
# ==========================================
echo "验证服务..."
sleep 1
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:$PORT 2>/dev/null || echo "000")
if [ "$HTTP_CODE" = "200" ] || [ "$HTTP_CODE" = "302" ]; then
    echo "  ✅ 服务正常 (HTTP $HTTP_CODE)"
else
    echo "  ⚠️  服务可能未就绪 (HTTP $HTTP_CODE)"
    echo "  等待几秒后重试: curl http://127.0.0.1:$PORT"
fi
echo ""

# ==========================================
# 设置 systemd 开机自启
# ==========================================
echo "设置 systemd 开机自启..."
cat > /etc/systemd/system/${SERVICE_NAME}.service << EOF
[Unit]
Description=Warehouse Management System (Gunicorn)
After=network.target

[Service]
Type=forking
User=root
Group=root
WorkingDirectory=${PROJECT_DIR}
Environment="PATH=${PROJECT_DIR}/venv/bin:/usr/bin:/bin"
Environment="TZ=Asia/Shanghai"
Environment="WAREHOUSE_BIND=${WAREHOUSE_BIND}"
Environment="WAREHOUSE_PIDFILE=${WAREHOUSE_PIDFILE}"
Environment="WAREHOUSE_ACCESSLOG=${WAREHOUSE_ACCESSLOG}"
Environment="WAREHOUSE_ERRORLOG=${WAREHOUSE_ERRORLOG}"
Environment="WAREHOUSE_RUN_AS=${RUN_AS}"
Environment="GUNICORN_WORKERS=${GUNICORN_WORKERS}"
Environment="GUNICORN_THREADS=${GUNICORN_THREADS}"
EnvironmentFile=-${ENV_FILE}
PIDFile=${PROJECT_DIR}/gunicorn.pid
ExecStart=${PROJECT_DIR}/venv/bin/gunicorn -c ${PROJECT_DIR}/gunicorn_conf.py wsgi:application --daemon
ExecReload=/bin/kill -HUP \$MAINPID
ExecStop=/bin/kill -TERM \$MAINPID
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable ${SERVICE_NAME}
echo "  ✅ 开机自启已设置"
echo ""

# ==========================================
# 完成
# ==========================================
SERVER_IP=$(curl -s --connect-timeout 5 ifconfig.me 2>/dev/null || echo "<服务器IP>")
echo "=========================================="
echo "  ✅ 部署完成！"
echo "=========================================="
echo ""
echo "  访问地址: http://$SERVER_IP:$PORT"
echo "  APK 配置: 输入 $SERVER_IP:$PORT"
echo ""
echo "  常用命令:"
echo "    查看状态:  systemctl status $SERVICE_NAME"
echo "    重启服务:  systemctl restart $SERVICE_NAME"
echo "    停止服务:  systemctl stop $SERVICE_NAME"
echo "    查看日志:  tail -f $LOG_DIR/gunicorn_error.log"
echo ""
echo "  ⚠️  请确保阿里云安全组放行端口 $PORT"
echo "=========================================="
