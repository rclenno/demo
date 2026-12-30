"""
PythonAnywhere WSGI 入口文件

在 PythonAnywhere 的 Web 应用配置页面，把 "WSGI configuration file" 指向本文件，
例如：/home/你的用户名/warehouse/wsgi.py

注意：PythonAnywhere 要求 WSGI 文件中暴露名为 application 的可调用对象。
"""

import os
import sys
import time
from pathlib import Path

# ==================== 项目路径 ====================
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# ==================== 时区（必须在导入 app 之前设置） ====================
# PythonAnywhere 服务器默认 UTC。业务时间（出入库流水、操作日志）由 timeutil.now_cn()
# 按「UTC+8」计算，与服务器时区无关；此处设置 TZ 只是兜底，保证日志、备份文件名等
# 场景也符合北京时间预期。
os.environ.setdefault('TZ', 'Asia/Shanghai')
try:
    time.tzset()
except (AttributeError, OSError):
    pass

# ==================== 可选环境变量（也可在 PythonAnywhere 的 Web 页面配置） ====================
# 数据库文件绝对路径；默认使用项目下 instance/warehouse.db
os.environ.setdefault('WAREHOUSE_DB_PATH', str(BASE_DIR / 'instance' / 'warehouse.db'))
os.environ.setdefault('BACKUP_DIR', str(BASE_DIR / 'backups'))
os.environ.setdefault('UPLOAD_FOLDER', str(BASE_DIR / 'uploads'))
# 生产环境务必设置自己的 SECRET_KEY（建议在 Web 页面的环境变量里配置）
# os.environ.setdefault('SECRET_KEY', '请替换为随机字符串')

from app import app as application  # noqa: E402

if __name__ == '__main__':
    application.run()
