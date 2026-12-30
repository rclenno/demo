#!/bin/bash
# ==========================================
# 远程服务器 HTTPS 部署脚本
# 在服务器上执行: bash deploy_https.sh
# ==========================================

set -e

PROJECT_DIR="/www/wwwroot/warehouse_app"
SERVER_IP="${1:-}"
CERT_FILE="$PROJECT_DIR/cert.pem"
KEY_FILE="$PROJECT_DIR/key.pem"
GUNICORN_CONF="$PROJECT_DIR/gunicorn_conf.py"
PID_FILE="$PROJECT_DIR/gunicorn.pid"

echo "=========================================="
echo "  仓库管理系统 - HTTPS 部署"
echo "=========================================="
echo ""

# 检查项目目录
if [ ! -d "$PROJECT_DIR" ]; then
    echo "❌ 项目目录不存在: $PROJECT_DIR"
    echo "请确认项目已部署到该目录"
    exit 1
fi

cd "$PROJECT_DIR"

# 检测服务器公网 IP（如果未传入）
if [ -z "$SERVER_IP" ]; then
    echo "正在检测服务器公网 IP..."
    SERVER_IP=$(curl -s --connect-timeout 5 ifconfig.me 2>/dev/null || curl -s --connect-timeout 5 ip.sb 2>/dev/null || echo "")
    if [ -z "$SERVER_IP" ]; then
        echo "⚠️  无法自动检测公网 IP，请手动传入: bash deploy_https.sh <服务器IP>"
        echo "   例如: bash deploy_https.sh 121.196.173.104"
        exit 1
    fi
fi
echo "服务器 IP: $SERVER_IP"
echo ""

# 检查 openssl
if ! command -v openssl &> /dev/null; then
    echo "❌ 未安装 openssl，正在安装..."
    yum install -y openssl || apt-get install -y openssl
fi

# 1. 生成 SSL 证书
echo "[1/4] 生成 SSL 证书..."
if [ -f "$CERT_FILE" ] && [ -f "$KEY_FILE" ]; then
    echo "   证书已存在，跳过生成"
    echo "   如需重新生成: rm -f $CERT_FILE $KEY_FILE && bash deploy_https.sh $SERVER_IP"
else
    openssl req -x509 -newkey rsa:4096 -nodes \
        -keyout "$KEY_FILE" \
        -out "$CERT_FILE" \
        -days 3650 \
        -subj "/CN=$SERVER_IP" \
        -addext "subjectAltName=IP:127.0.0.1,IP:$SERVER_IP,DNS:localhost"
    echo "   ✅ 证书已生成（有效期 10 年）"
fi
echo ""

# 2. 检查 gunicorn
echo "[2/4] 检查 gunicorn..."
if ! command -v gunicorn &> /dev/null; then
    echo "   gunicorn 未安装，正在安装..."
    pip3 install gunicorn
else
    echo "   ✅ gunicorn 已安装: $(gunicorn --version 2>&1)"
fi
echo ""

# 3. 停止旧服务
echo "[3/4] 停止旧服务..."
if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE")
    if kill -0 "$OLD_PID" 2>/dev/null; then
        echo "   停止 gunicorn (PID: $OLD_PID)..."
        kill "$OLD_PID"
        sleep 2
        # 如果还没停，强制杀
        if kill -0 "$OLD_PID" 2>/dev/null; then
            kill -9 "$OLD_PID"
            sleep 1
        fi
        echo "   ✅ 旧服务已停止"
    else
        echo "   旧进程不存在，跳过"
        rm -f "$PID_FILE"
    fi
else
    echo "   无 PID 文件，跳过"
fi

# 也杀掉可能残留的 gunicorn 进程
pkill -f "gunicorn.*warehouse_app" 2>/dev/null || true
sleep 1
echo ""

# 4. 启动 HTTPS 服务
echo "[4/4] 启动 gunicorn HTTPS 服务..."
gunicorn -c "$GUNICORN_CONF" app:app --daemon

sleep 2

# 验证启动
if [ -f "$PID_FILE" ]; then
    NEW_PID=$(cat "$PID_FILE")
    if kill -0 "$NEW_PID" 2>/dev/null; then
        echo "   ✅ gunicorn 已启动 (PID: $NEW_PID)"
    else
        echo "   ❌ gunicorn 启动失败，请检查日志:"
        echo "   tail -50 /www/wwwlogs/python/warehouse_app/gunicorn_error.log"
        exit 1
    fi
else
    echo "   ❌ PID 文件未生成，gunicorn 可能启动失败"
    echo "   请检查日志: tail -50 /www/wwwlogs/python/warehouse_app/gunicorn_error.log"
    exit 1
fi

echo ""
echo "=========================================="
echo "  ✅ HTTPS 部署完成！"
echo "=========================================="
echo ""
echo "  访问地址: https://$SERVER_IP:8000"
echo "  APK 配置: 在 App 中输入 $SERVER_IP:8000"
echo "           (会自动补全为 https://$SERVER_IP:8000)"
echo ""
echo "  ⚠️  首次用浏览器访问会提示证书不受信任"
echo "     点击「高级」→「继续前往」即可"
echo ""
echo "  📱 APK 已内置信任自签名证书，无需额外操作"
echo ""
echo "  查看日志: tail -f /www/wwwlogs/python/warehouse_app/gunicorn_error.log"
echo "  停止服务: kill \$(cat $PID_FILE)"
echo "=========================================="
