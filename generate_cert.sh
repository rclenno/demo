#!/bin/bash
# 生成自签名 SSL 证书（供 Flask / Gunicorn HTTPS 使用）
# 用法:
#   本地使用:   bash generate_cert.sh
#   远程服务器: bash generate_cert.sh 121.196.173.104

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
CERT_FILE="$SCRIPT_DIR/cert.pem"
KEY_FILE="$SCRIPT_DIR/key.pem"
SERVER_IP="${1:-}"

# 构建 SAN（Subject Alternative Names）
if [ -n "$SERVER_IP" ]; then
    echo "为服务器 IP $SERVER_IP 生成证书..."
    SAN="IP:127.0.0.1,IP:$SERVER_IP,IP:0.0.0.0,DNS:localhost"
    CN="$SERVER_IP"
else
    echo "生成本地通用证书..."
    SAN="IP:127.0.0.1,IP:0.0.0.0,DNS:localhost"
    CN="Warehouse-Local-Server"
fi

# 如果已存在且无 -f 参数，提示
if [ -f "$CERT_FILE" ] && [ -f "$KEY_FILE" ]; then
    echo "证书文件已存在:"
    echo "  $CERT_FILE"
    echo "  $KEY_FILE"
    echo "如需重新生成，请先删除: rm -f $CERT_FILE $KEY_FILE"
    exit 0
fi

echo "正在生成自签名 SSL 证书..."
openssl req -x509 -newkey rsa:4096 -nodes \
    -keyout "$KEY_FILE" \
    -out "$CERT_FILE" \
    -days 3650 \
    -subj "/CN=$CN" \
    -addext "subjectAltName=$SAN"

if [ $? -ne 0 ]; then
    echo "❌ 证书生成失败，请检查 openssl 是否已安装"
    exit 1
fi

echo ""
echo "✅ 证书已生成（有效期 10 年）:"
echo "   $CERT_FILE"
echo "   $KEY_FILE"
echo ""
if [ -n "$SERVER_IP" ]; then
    echo "服务器访问: https://$SERVER_IP:8000"
else
    echo "本机访问:   https://127.0.0.1:3001"
    echo "手机访问:   https://<本机IP>:3001"
fi
echo ""
echo "⚠️  首次访问浏览器会提示证书不受信任，点击「继续/高级→继续前往」即可"
echo "⚠️  Android APK 已内置信任自签名证书，无需额外操作"
