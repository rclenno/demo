#!/usr/bin/env python3
"""
执行一次数据库备份（供 PythonAnywhere 的 Scheduled tasks 调用）

在 PythonAnywhere 控制台 → Tasks → "Create a new scheduled task"：
    python3 /home/你的用户名/warehouse/backup_once.py
建议设置为每天 UTC 18:00（= 北京时间次日凌晨 2:00）。

也可在本地直接使用：python3 backup_once.py
"""

import os
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# 保持与应用一致的时区
os.environ.setdefault('TZ', 'Asia/Shanghai')
try:
    time.tzset()
except (AttributeError, OSError):
    pass


def main():
    from app import app, perform_backup

    with app.app_context():
        result = perform_backup(manual=False)
        from app import LAST_BACKUP_EMAIL_RESULT
        print(f"backup email: {LAST_BACKUP_EMAIL_RESULT}")

    if result:
        print(f"backup ok: {result}")
        return 0
    print("backup failed")
    return 1


if __name__ == '__main__':
    sys.exit(main())
