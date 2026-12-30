#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
消息中心待发信息外发命令行入口（供 GitHub Actions 定时任务 / 服务器 crontab 调用）。

用法：
  python dispatch_notifications.py                 # 外发全部待发消息
  python dispatch_notifications.py --limit 50
  python dispatch_notifications.py --id 12 --id 15 # 外发指定消息
  python dispatch_notifications.py --channel email --force

所有凭据通过环境变量或后台设置提供，本脚本不保存任何密钥。
存在外发失败时以退出码 1 结束，便于 CI / 调度系统告警。
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault('TZ', 'Asia/Shanghai')
try:
    time.tzset()
except (AttributeError, OSError):
    pass

os.environ.setdefault('WAREHOUSE_DB_PATH', str(BASE_DIR / 'instance' / 'warehouse.db'))
os.environ.setdefault('BACKUP_DIR', str(BASE_DIR / 'backups'))
os.environ.setdefault('UPLOAD_FOLDER', str(BASE_DIR / 'uploads'))

# 应用初始化会输出迁移/备份日志，重定向到 stderr，保证 stdout 仅含可解析的 JSON 结果
import contextlib  # noqa: E402
with contextlib.redirect_stdout(sys.stderr):
    import app as app_module  # noqa: E402
    import notification_dispatch  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description='外发消息中心待发信息并记录结果')
    parser.add_argument('--id', dest='ids', action='append', type=int, help='指定消息 ID（可重复）')
    parser.add_argument('--limit', type=int, default=100, help='最多处理的待发消息数（默认 100）')
    parser.add_argument('--channel', dest='channels', action='append', default=None,
                        help='指定外发通道（可重复；默认使用配置中的通道）')
    parser.add_argument('--force', action='store_true', help='允许重发已成功外发的消息')
    args = parser.parse_args()

    with app_module.app.app_context():
        result = notification_dispatch.dispatch_messages(
            ids=args.ids,
            all_pending=not args.ids,
            limit=args.limit,
            channels=args.channels,
            force=args.force,
            operator='cli',
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if (result.get('failed', 0) > 0 or result.get('success') is False) else 0


if __name__ == '__main__':
    sys.exit(main())
