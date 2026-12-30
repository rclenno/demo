#!/usr/bin/env bash
# ============================================================
# 部署 Cloudflare Worker（PythonAnywhere 反向代理 + 每日备份 Cron）
# 用法：bash cloudflare/setup_cron.sh
# 需先执行 npx wrangler login 授权 Cloudflare 账号
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${SCRIPT_DIR}/.env"
if [ -f "$ENV_FILE" ]; then
    set -a
    source <(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$ENV_FILE" || true)
    set +a
fi

ORIGIN_URL="${ORIGIN_URL:-}"
CRON_SECRET="${CRON_SECRET:-}"
if [ -z "$ORIGIN_URL" ]; then
    echo "❌ 请设置 ORIGIN_URL（例如 https://yourname.pythonanywhere.com）"
    exit 1
fi
if [ -z "$CRON_SECRET" ]; then
    echo "❌ 请设置 CRON_SECRET（需与 PythonAnywhere 应用环境变量一致）"
    exit 1
fi

cd "$SCRIPT_DIR"
echo "🚀 部署 Cloudflare Worker（反代 + 每日 Cron）..."
npx wrangler deploy
printf '%s' "$ORIGIN_URL" | npx wrangler secret put ORIGIN_URL
printf '%s' "$CRON_SECRET" | npx wrangler secret put CRON_SECRET
echo ""
echo "✅ 部署完成："
echo "   Worker 地址：见上方 wrangler 输出的 https://warehouse-daily-backup.<你的子域>.workers.dev"
echo "   每日备份：UTC 18:00（北京时间次日 02:00）直连 ${ORIGIN_URL}/api/cron/daily-backup"
