import os
import sys
import time
import ssl
import secrets
import uuid
import json
import random
import io
import re
import sqlite3
import threading
import contextlib
import pandas as pd
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, send_file, send_from_directory, current_app, has_request_context, g
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

# APScheduler 为可选项：PythonAnywhere 上不使用常驻后台线程
try:
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger
except Exception:  # pragma: no cover - 未安装时静默降级
    BackgroundScheduler = None
    CronTrigger = None
import shutil

from models import db, User, Material, Transaction, OperationLog, Role, user_roles, InventoryCheck, InventoryCheckItem, Roller, RunningRecord, GrindingDetail, WorkSchedule, Notification
import wechat_notify
import notification_dispatch
import backup_email
from sqlalchemy import func, case, not_, or_
from sqlalchemy import event as _sa_event
from pathlib import Path
from timeutil import now_cn, today_cn
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, Border, Side, PatternFill, numbers
from openpyxl.utils import get_column_letter
import calendar
from dateutil.relativedelta import relativedelta

# ==================== 时区修正 ====================
# PythonAnywhere 服务器默认使用 UTC，直接用 datetime.now() 会比北京时间晚 8 小时，
# 影响出入库时间、排班日期与每日备份触发判断。这里强制设为北京时间作为兜底。
# 业务时间的写入一律走 timeutil.now_cn()：它基于「UTC + 8 小时」计算，与服务器本地
# 时区无关，因此在 UTC 环境和已设为 Asia/Shanghai 的环境下结果一致，不会重复加偏移。
os.environ.setdefault('TZ', 'Asia/Shanghai')
try:
    time.tzset()  # 仅 Unix/Linux 有效，Windows 无此方法
except (AttributeError, OSError):
    pass

BASE_DIR = Path(__file__).parent.absolute()


def _resolve_secret_key():
    """从环境变量读取 SECRET_KEY；未设置时生成本地随机密钥，绝不硬编码默认值。

    Docker / GitHub Actions / 云平台部署必须在环境变量或 .env 中配置 SECRET_KEY；
    多 worker 部署时需保证 instance/.secret_key 位于共享可写卷上，否则会话会失效。
    """
    env_key = (os.environ.get('SECRET_KEY') or '').strip()
    if env_key:
        return env_key
    key_file = Path(os.environ.get('SECRET_KEY_FILE') or (BASE_DIR / 'instance' / '.secret_key'))
    try:
        key_file.parent.mkdir(parents=True, exist_ok=True)
        if key_file.exists():
            existing = key_file.read_text(encoding='utf-8').strip()
            if len(existing) >= 32:
                return existing
        generated = secrets.token_hex(32)
        fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(generated)
        print('[security] 未配置 SECRET_KEY，已生成随机本地密钥；生产环境请设置环境变量 SECRET_KEY')
        return generated
    except Exception as e:
        print(f'[security] 无法写入本地密钥文件，改用本次进程临时密钥: {e}')
        return secrets.token_hex(32)


app = Flask(__name__)
app.secret_key = _resolve_secret_key()

# 备份配置
BACKUP_DIR = Path(os.environ.get('BACKUP_DIR') or (BASE_DIR / 'backups'))
BACKUP_RETENTION_DAYS = int(os.environ.get('BACKUP_RETENTION_DAYS', '20'))  # 保留天数
os.makedirs(BACKUP_DIR, exist_ok=True)
LAST_BACKUP_EMAIL_RESULT = {'ok': None, 'message': ''}

# ==================== 数据库路径（绝对路径，兼容 PythonAnywhere） ====================
# 注意：Flask-SQLAlchemy 3.x 会把相对路径 sqlite:///warehouse.db 解析到 instance/ 目录，
# 而旧代码的 DB_PATH 指向项目根目录的 warehouse.db，两者不一致会导致备份/迁移操作错误的库。
# 这里统一使用同一个绝对路径，并可通过环境变量 WAREHOUSE_DB_PATH 覆盖。
DB_PATH = Path(os.environ.get('WAREHOUSE_DB_PATH') or (BASE_DIR / 'instance' / 'warehouse.db'))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

EXCEL_PATH = BASE_DIR / '库存.xlsx'
UPLOAD_FOLDER = Path(os.environ.get('UPLOAD_FOLDER') or (BASE_DIR / 'uploads'))

app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{DB_PATH.as_posix()}"
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# SQLite 在多 worker / 多线程场景下需要放宽线程检查并延长锁等待时间
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'connect_args': {'check_same_thread': False, 'timeout': 30}
}
app.config['UPLOAD_FOLDER'] = str(UPLOAD_FOLDER)
app.config['MAX_CONTENT_LENGTH'] = int(os.environ.get('MAX_CONTENT_LENGTH', 32 * 1024 * 1024))
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
db.init_app(app)


@app.after_request
def _no_store_dynamic(response):
    """
    动态页面与接口一律禁止浏览器缓存。
    出入库明细、操作日志这类数据必须每次都拿到最新结果，
    否则浏览器/Service Worker 会返回旧数据，表现为"看不到最新操作"。
    """
    try:
        ctype = (response.headers.get('Content-Type') or '').lower()
        path = request.path or ''
        if path.startswith('/api/') or 'text/html' in ctype or 'application/json' in ctype:
            response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            response.headers['Pragma'] = 'no-cache'
            response.headers['Expires'] = '0'
    except Exception:
        pass
    return response


def _setup_sqlite_pragmas():
    """为 SQLite 开启 WAL 模式与更长的锁等待，提升并发读写稳定性"""
    try:
        with app.app_context():
            @_sa_event.listens_for(db.engine, 'connect')
            def _sqlite_pragma(dbapi_connection, connection_record):
                try:
                    cursor = dbapi_connection.cursor()
                    cursor.execute('PRAGMA journal_mode=WAL')
                    cursor.execute('PRAGMA busy_timeout=30000')
                    cursor.close()
                except Exception:
                    pass
    except Exception as e:
        print(f"[sqlite] 注册 PRAGMA 失败（可忽略）: {e}")


_setup_sqlite_pragmas()


# ==================== 低库存企业微信推送（统一监听库存变更） ====================
# 所有物料数量的修改（入库/出库/批量导入/调拨/良品不良互转/日志回滚等）都会
# 触发 Material 的 ORM 更新事件，这里统一收集变更的物料 ID，在请求结束后
# 由 after_request 一次性检查并推送，避免在每个业务路由里重复埋点。
@_sa_event.listens_for(Material, 'after_update')
def _collect_changed_material(mapper, connection, target):
    if not has_request_context():
        return
    ids = getattr(g, '_stock_alert_ids', None)
    if ids is None:
        ids = set()
        g._stock_alert_ids = ids
    ids.add(target.id)


@app.after_request
def _flush_stock_alerts(response):
    ids = getattr(g, '_stock_alert_ids', None) if has_request_context() else None
    if ids:
        g._stock_alert_ids = None
        try:
            wechat_notify.check_and_notify(list(ids))
        except Exception as e:
            app.logger.error('低库存推送检查失败: {}'.format(e), exc_info=True)
    return response


@app.context_processor
def inject_globals():
    """向所有模板注入全局变量：用户权限"""
    perms = {}
    if 'user_id' in session:
        user = db.session.get(User, session['user_id'])
        if user:
            perms = user.get_permissions() or {}
    return {
        'current_user_perms': perms,
        'notification_unread_count': wechat_notify.unread_count() if 'user_id' in session else 0
    }

# ==================== 辅助函数（新增：月度用量统计） ====================
def get_month_range(date):
    """返回指定日期所在月的第一天和最后一天"""
    start = date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = start + relativedelta(months=1)
    end = next_month - timedelta(seconds=1)
    return start, end

def get_month_usage_from_transaction(material_code, target_date):
    """
    获取某个物料在指定月份的出库总数量（基于 Transaction 表）
    排除内部调整类别：移库出库、移库撤销、库存调整、日志回滚、车间调拨
    """
    exclude_categories = ['移库出库', '移库撤销', '库存调整', '日志回滚', '车间调拨', '良品转不良', '不良转良品']
    start, end = get_month_range(target_date)
    total = db.session.query(func.sum(Transaction.quantity)).filter(
        Transaction.material_code == material_code,
        Transaction.type == 'out',
        Transaction.category.notin_(exclude_categories),
        Transaction.transaction_date >= start,
        Transaction.transaction_date <= end
    ).scalar()
    return total or 0

# ==================== 原有辅助函数（保持不变） ====================
def get_client_ip():
    if not has_request_context():
        return ''
    if request.headers.get('X-Forwarded-For'):
        return request.headers.get('X-Forwarded-For').split(',')[0]
    return request.remote_addr

def log_operation(action, details=''):
    if has_request_context() and 'user_id' in session:
        user_id = session['user_id']
        username = session.get('username', 'unknown')
    else:
        user_id = None
        username = 'anonymous'
    log = OperationLog(
        user_id=user_id,
        username=username,
        action=action,
        details=details,
        ip_address=get_client_ip()
    )
    db.session.add(log)
    db.session.commit()
    
# ==================== 数据备份功能 ====================

def perform_backup(manual=False, app_instance=None):
    """
    执行数据库备份
    使用SQLite在线备份API，保证数据一致性
    """
    
    # 获取app实例
    _app = app_instance or app
    
    with _app.app_context():
        try:
            # 生成备份文件名：warehouse_20250101_020000.db
            timestamp = now_cn().strftime('%Y%m%d_%H%M%S')
            backup_filename = f"warehouse_{timestamp}.db"
            backup_path = BACKUP_DIR / backup_filename
            
            # 源数据库路径
            source_db_path = DB_PATH
            
            if not source_db_path.exists():
                raise FileNotFoundError(f"数据库文件不存在: {source_db_path}")
            
            # 使用SQLite在线备份
            source_conn = sqlite3.connect(str(source_db_path))
            dest_conn = sqlite3.connect(str(backup_path))
            
            try:
                source_conn.backup(dest_conn)
            finally:
                source_conn.close()
                dest_conn.close()
            
            # 获取备份文件大小
            file_size = backup_path.stat().st_size
            size_mb = file_size / (1024 * 1024)
            
            # 记录日志
            action = '手动备份' if manual else '自动备份'
            details = f'备份文件: {backup_filename}, 大小: {size_mb:.2f}MB'
            
            log_entry = OperationLog(
                user_id=session.get('user_id') if manual else None,
                username=session.get('username', 'system') if manual else 'system',
                action=action,
                details=details,
                ip_address=get_client_ip() if manual else 'system'
            )
            db.session.add(log_entry)
            db.session.commit()
            
            # 清理旧备份
            cleanup_old_backups()

            # 将备份压缩后通过已配置的邮件通道发送到指定邮箱
            mail_ok, mail_msg = backup_email.send_backup_email(backup_path, backup_dir=BACKUP_DIR)
            global LAST_BACKUP_EMAIL_RESULT
            LAST_BACKUP_EMAIL_RESULT = {'ok': mail_ok, 'message': mail_msg}
            try:
                db.session.add(OperationLog(
                    user_id=None,
                    username='system',
                    action='备份邮件发送成功' if mail_ok else '备份邮件发送失败',
                    details='{}：{}'.format(backup_filename, mail_msg),
                    ip_address='system'
                ))
                db.session.commit()
            except Exception as log_err:
                db.session.rollback()
                print(f"备份邮件日志写入失败: {log_err}")
            print(f"📧 备份邮件: {'成功' if mail_ok else '未发送'} - {mail_msg}")

            print(f"✅ 备份成功: {backup_filename} ({size_mb:.2f}MB)")
            return backup_filename
            
        except Exception as e:
            error_msg = f"备份失败: {str(e)}"
            print(f"❌ {error_msg}")
            
            # 记录失败日志
            log_entry = OperationLog(
                user_id=session.get('user_id') if manual else None,
                username=session.get('username', 'system') if manual else 'system',
                action='备份失败',
                details=error_msg,
                ip_address=get_client_ip() if manual else 'system'
            )
            db.session.add(log_entry)
            db.session.commit()
            return None


def cleanup_old_backups():
    """清理超过保留天数的备份文件"""
    try:
        now = now_cn()
        deleted_count = 0
        deleted_size = 0
        
        for backup_file in BACKUP_DIR.glob("warehouse_*.db"):
            # 获取文件修改时间
            mtime = datetime.fromtimestamp(backup_file.stat().st_mtime)
            age_days = (now - mtime).days
            
            if age_days > BACKUP_RETENTION_DAYS:
                file_size = backup_file.stat().st_size
                deleted_size += file_size
                backup_file.unlink()
                deleted_count += 1
        
        if deleted_count > 0:
            size_mb = deleted_size / (1024 * 1024)
            print(f"🧹 清理旧备份: 删除 {deleted_count} 个文件, 释放 {size_mb:.2f}MB")
            
            # 记录清理日志
            log_entry = OperationLog(
                user_id=None,
                username='system',
                action='清理旧备份',
                details=f'删除 {deleted_count} 个过期备份文件，释放 {size_mb:.2f}MB',
                ip_address='system'
            )
            db.session.add(log_entry)
            db.session.commit()
            
    except Exception as e:
        print(f"清理旧备份失败: {e}")


def get_backup_list():
    """获取备份文件列表（按时间倒序）"""
    backups = []
    for backup_file in sorted(BACKUP_DIR.glob("warehouse_*.db"), key=lambda x: x.stat().st_mtime, reverse=True):
        stat = backup_file.stat()
        backups.append({
            'filename': backup_file.name,
            'size': stat.st_size,
            'size_mb': round(stat.st_size / (1024 * 1024), 2),
            'created_at': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S')
        })
    return backups


# ==================== 自动备份触发策略（PythonAnywhere 兼容） ====================
# 说明：PythonAnywhere 的 Web worker 空闲时会被回收，常驻后台线程（APScheduler）不可靠。
# 因此默认使用「请求触发 + 每日最多一次」的惰性备份：每次请求检查距上次备份是否已超过
# BACKUP_INTERVAL_HOURS，超过则在本次请求中完成备份（数据库很小，耗时毫秒级）。
# 部署在自有服务器/VPS 时，可设置环境变量 ENABLE_BACKUP_SCHEDULER=1 启用常驻调度器。
BACKUP_INTERVAL_HOURS = float(os.environ.get('BACKUP_INTERVAL_HOURS', '20'))
AUTO_BACKUP_ENABLED = os.environ.get('DISABLE_AUTO_BACKUP', '0') != '1'

_LAST_BACKUP_MARKER = BACKUP_DIR / '.last_backup'
_backup_lock = threading.Lock()


def _read_last_backup_time():
    """读取上次备份时间标记；无标记时以最新备份文件的修改时间为准"""
    try:
        if _LAST_BACKUP_MARKER.exists():
            txt = _LAST_BACKUP_MARKER.read_text(encoding='utf-8').strip()
            if txt:
                return datetime.fromisoformat(txt)
    except Exception:
        pass
    try:
        files = sorted(BACKUP_DIR.glob('warehouse_*.db'),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        if files:
            return datetime.fromtimestamp(files[0].stat().st_mtime)
    except Exception:
        pass
    return None


def _write_last_backup_time(t):
    try:
        _LAST_BACKUP_MARKER.write_text(t.isoformat(), encoding='utf-8')
    except Exception:
        pass


def maybe_auto_backup():
    """惰性自动备份：幂等、线程安全，任何异常都不会影响正常请求"""
    if not AUTO_BACKUP_ENABLED:
        return
    # 拿不到锁说明已有备份正在进行，直接跳过
    if not _backup_lock.acquire(blocking=False):
        return
    try:
        if not DB_PATH.exists():
            return
        now = now_cn()
        last = _read_last_backup_time()
        if last is not None and (now - last).total_seconds() < BACKUP_INTERVAL_HOURS * 3600:
            return
        perform_backup(manual=False)
        _write_last_backup_time(now)
        print(f"🗂 已执行自动备份（间隔阈值 {BACKUP_INTERVAL_HOURS}h）")
    except Exception as e:
        print(f"[auto-backup] 跳过: {e}")
    finally:
        _backup_lock.release()


def init_scheduler():
    """常驻定时备份调度器（仅本地/VPS 使用；PythonAnywhere 请勿启用）"""
    if BackgroundScheduler is None:
        print("ℹ️ APScheduler 未安装，跳过常驻调度器，改用惰性自动备份")
        return None

    scheduler = BackgroundScheduler()

    # 每天凌晨2点执行备份
    scheduler.add_job(
        func=lambda: perform_backup(manual=False),
        trigger=CronTrigger(hour=2, minute=0),
        id='daily_backup',
        name='每日数据库备份',
        replace_existing=True,
        coalesce=True  # 如果错过执行时间，只执行一次
    )

    scheduler.start()
    print("⏰ 定时备份调度器已启动，每天凌晨2:00自动备份")

    return scheduler


def add_column_if_not_exists(table_name, column_name, column_type):
    conn = None
    try:
        conn = sqlite3.connect(str(DB_PATH))
        cursor = conn.cursor()
        # 检查表是否存在
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
        if not cursor.fetchone():
            print(f"⚠️ 表 {table_name} 不存在，跳过添加列")
            return 

        # 检查列是否存在      
        cursor.execute(f"PRAGMA table_info({table_name})")
        columns = [col[1] for col in cursor.fetchall()]
        if column_name not in columns:
            print(f"🔄 正在为表 {table_name} 添加列 {column_name}...")
            cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")
            conn.commit()
            print(f"已添加列 {column_name} 到表 {table_name}")
        else:
            print(f"ℹ️ 列 {column_name} 已存在，无需添加")
    except Exception as e:
        print(f"添加列失败: {e}")
    finally:
        if conn:
            conn.close()

def table_exists(table_name):
    conn = sqlite3.connect(str(DB_PATH))
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
    exists = cursor.fetchone() is not None
    conn.close()
    return exists

def generate_check_no():
    return f"PC{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"

# 权限装饰器
def permission_required(perm_key):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                flash('请先登录', 'warning')
                return redirect(url_for('login'))
            user = db.session.get(User, session['user_id'])
            if not user:
                session.clear()
                flash('用户不存在，请重新登录', 'danger')
                return redirect(url_for('login'))
            if user.role == 'admin' or user.has_permission(perm_key):
                return f(*args, **kwargs)
            else:
                flash('您没有权限访问该页面', 'danger')
                return redirect(url_for('dashboard'))
        return decorated_function
    return decorator

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash('请先登录', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash('请先登录', 'warning')
            return redirect(url_for('login'))
        user = db.session.get(User, session['user_id'])
        if not user or user.role != 'admin':
            flash('需要管理员权限', 'danger')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated_function

def api_admin_required(f):
    """API 专用管理员校验：失败返回 JSON，避免 AJAX 收到登录页 HTML。"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'success': False, 'message': '请先登录'}), 401
        user = db.session.get(User, session['user_id'])
        if not user or user.role != 'admin':
            return jsonify({'success': False, 'message': '需要管理员权限'}), 403
        return f(*args, **kwargs)
    return decorated_function


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in {'xlsx', 'xls', 'png', 'jpg', 'jpeg', 'gif'}

def get_current_user():
    user_id = session.get('user_id')
    if user_id:
        user = db.session.get(User, user_id)
        if user and user.name:
            return user.name
    return session.get('username', '当前用户')

# 上下文处理器
@app.context_processor
def inject_permissions():
    if 'user_id' in session:
        user = db.session.get(User, session['user_id'])
        if user:
            return {'current_user_perms': user.get_permissions()}
    return {'current_user_perms': {}}

@contextlib.contextmanager
def _startup_init_lock():
    """Gunicorn 多 worker 并发加载应用时串行化数据库初始化，避免 SQLite 竞争。"""
    if str(DB_PATH) == ':memory:':
        yield
        return
    import fcntl
    lock_path = Path(str(DB_PATH) + '.init.lock')
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except (OSError, ImportError):
        yield
        return
    try:
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


# ==================== 初始化数据库 ====================
def ensure_rt_module_column():
    """如果 users 表不存在 rt_module 列则创建之"""
    import sys
    conn = None
    try:
        # Windows 下以 utf-8 打开连接，避免默认 gbk 编码报
        if sys.platform.startswith('win'):
            conn = sqlite3.connect(str(DB_PATH))
        else:
            conn = sqlite3.connect(str(DB_PATH))
        cursor = conn.cursor()
        # 全新空库尚未建 users 表，交由下方 db.create_all() 建表即可，无需误报失败
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
        if not cursor.fetchone():
            return
        cursor.execute("PRAGMA table_info(users)")
        cols = [row[1] for row in cursor.fetchall()]
        if 'rt_module' not in cols:
            print("[MIGRATE] adding users.rt_module column...")
            cursor.execute("ALTER TABLE users ADD COLUMN rt_module BOOLEAN DEFAULT 0")
            conn.commit()
            print("[MIGRATE] users.rt_module added")
    except Exception as e:
        print("[MIGRATE] add rt_module column failed: {}".format(e))
    finally:
        if conn:
            conn.close()


# 先于 app context 在独立连接上添加 rt_module 字段，避免后续查询报错
with _startup_init_lock():
    ensure_rt_module_column()
    # 初始化数据库（容错：任何异常都不应导致 WSGI 加载失败）
    try:
        with app.app_context():
            db.create_all()
            # 自愈建表：db.create_all() 在部分部署环境（服务未重启/旧进程）下可能未创建
            # 后期新增的表，导致站内消息中心 500、消息写不进去。这里用原始 SQL 幂等补齐，
            # 不影响已有数据，保证消息功能开箱可用。
            try:
                _conn = sqlite3.connect(str(DB_PATH))
                _cur = _conn.cursor()
                _cur.execute("""CREATE TABLE IF NOT EXISTS app_settings (
                    key VARCHAR(80) NOT NULL PRIMARY KEY, value TEXT)""")
                _cur.execute("""CREATE TABLE IF NOT EXISTS stock_alert_states (
                    id INTEGER NOT NULL PRIMARY KEY,
                    material_id INTEGER NOT NULL UNIQUE,
                    status VARCHAR(20),
                    last_notified_at DATETIME)""")
                _cur.execute("CREATE INDEX IF NOT EXISTS ix_stock_alert_states_material_id "
                             "ON stock_alert_states (material_id)")
                _cur.execute("""CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER NOT NULL PRIMARY KEY,
                    title VARCHAR(200),
                    content TEXT,
                    level VARCHAR(20),
                    material_id INTEGER,
                    is_read BOOLEAN,
                    created_at DATETIME,
                    read_at DATETIME,
                    created_by INTEGER,
                    updated_by INTEGER,
                    updated_at DATETIME,
                    dispatch_status VARCHAR(20),
                    dispatched_at DATETIME,
                    last_dispatch_error TEXT)""")
                # 老库补列：admin 手工发布/编辑消息需要记录操作人；外发状态与失败摘要
                for _col, _type in (('created_by', 'INTEGER'), ('updated_by', 'INTEGER'),
                                    ('updated_at', 'DATETIME'), ('dispatch_status', 'VARCHAR(20)'),
                                    ('dispatched_at', 'DATETIME'), ('last_dispatch_error', 'TEXT')):
                    _cur.execute("PRAGMA table_info(notifications)")
                    if _col not in [row[1] for row in _cur.fetchall()]:
                        _cur.execute(f"ALTER TABLE notifications ADD COLUMN {_col} {_type}")
                # 历史消息默认标记为无需外发，避免定时队列把旧提醒全部重发一遍
                _cur.execute("UPDATE notifications SET dispatch_status = 'none' "
                             "WHERE dispatch_status IS NULL OR dispatch_status = ''")
                _cur.execute("CREATE INDEX IF NOT EXISTS ix_notifications_is_read "
                             "ON notifications (is_read)")
                _cur.execute("CREATE INDEX IF NOT EXISTS ix_notifications_created_at "
                             "ON notifications (created_at)")
                _cur.execute("CREATE INDEX IF NOT EXISTS ix_notifications_dispatch_status "
                             "ON notifications (dispatch_status)")
                # 消息中心外发记录表
                _cur.execute("""CREATE TABLE IF NOT EXISTS notification_dispatches (
                    id INTEGER NOT NULL PRIMARY KEY,
                    notification_id INTEGER NOT NULL,
                    channel VARCHAR(40) NOT NULL,
                    status VARCHAR(20) NOT NULL,
                    result TEXT,
                    recipients VARCHAR(500),
                    sent_by VARCHAR(80),
                    created_at DATETIME)""")
                _cur.execute("CREATE INDEX IF NOT EXISTS ix_notification_dispatches_notification_id "
                             "ON notification_dispatches (notification_id)")
                _cur.execute("CREATE INDEX IF NOT EXISTS ix_notification_dispatches_created_at "
                             "ON notification_dispatches (created_at)")
                _conn.commit()
                _conn.close()
                print("[MIGRATE] 消息推送相关表已就绪")
            except Exception as _tbl_err:
                print(f"[MIGRATE] 消息表自愈失败: {_tbl_err}")
            conn = sqlite3.connect(str(DB_PATH))
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(users)")
            cols = [row[1] for row in cursor.fetchall()]
            if 'name' not in cols:
                cursor.execute("ALTER TABLE users ADD COLUMN name VARCHAR(100)")
                print("✅ 已为 users 表添加 name 列")
            conn.commit()
            conn.close()
            if table_exists('transactions'):
                add_column_if_not_exists('transactions', 'storage_location', 'VARCHAR(100)')
    
            if Role.query.count() == 0:
                admin_role = Role(name='admin', description='管理员')
                user_role = Role(name='user', description='普通用户')
                db.session.add_all([admin_role, user_role])
                db.session.commit()
    
            if table_exists('users'):
                add_column_if_not_exists('users', 'name', 'VARCHAR(100)')
        
            if not User.query.filter_by(username='admin').first():
                add_column_if_not_exists('users', 'name', 'VARCHAR(100)')
                # 初始管理员密码只从环境变量读取；未提供时生成随机密码并仅打印一次，禁止硬编码
                init_admin_password = (os.environ.get('INIT_ADMIN_PASSWORD') or '').strip()
                if not init_admin_password:
                    init_admin_password = secrets.token_urlsafe(16)
                    print('[security] 未配置 INIT_ADMIN_PASSWORD，已为初始管理员 admin 生成随机密码（仅此一次）：'
                          + init_admin_password)
                admin = User(username='admin', password=generate_password_hash(init_admin_password),
                             role='admin', name='管理员')
                full_perms = {
                    'dashboard': True, 'inventory': True, 'inbound': True, 'outbound': True,
                    'batch_import': True, 'material_maintain': True, 'user_manage': True,
                    'role_manage': True, 'log_view': True, 'inventory_check': True
                }
                admin.set_permissions(full_perms)
                db.session.add(admin)
                db.session.commit()
                admin_role = Role.query.filter_by(name='admin').first()
                if admin_role:
                    admin.roles.append(admin_role)
                    db.session.commit()
                log_operation('系统初始化', '创建默认管理员账户并分配所有权限')
    
            # 物料初始化（优先Excel，没有则创建演示数据）
            if Material.query.count() == 0:
                imported = False
                if EXCEL_PATH.exists():
                    try:
                        df = pd.read_excel(EXCEL_PATH, sheet_name='Sheet1')
                        count = 0
                        for _, row in df.iterrows():
                            code = str(row['物料编码']) if pd.notna(row['物料编码']) else ''
                            if not code:
                                continue
                            material = Material(
                                material_code=code,
                                material_category=row['物料大类'] if pd.notna(row['物料大类']) else '',
                                category_detail=row['物料类别'] if pd.notna(row['物料类别']) else '',
                                name=row['物料名称'] if pd.notna(row['物料名称']) else '',
                                specification=row['规格'] if pd.notna(row['规格']) else '',
                                unit=row['单位'] if pd.notna(row['单位']) else '',
                                total_qty=float(row['总库存']) if pd.notna(row['总库存']) else 0,
                                available_qty=float(row['可用库存']) if pd.notna(row['可用库存']) else 0,
                                sf1_qty=float(row['生箔一车间']) if pd.notna(row['生箔一车间']) else 0,
                                sf2_qty=float(row['生箔二车间']) if pd.notna(row['生箔二车间']) else 0,
                                fq1_qty=float(row['分切一车间']) if pd.notna(row['分切一车间']) else 0,
                                fq2_qty=float(row['分切二车间']) if pd.notna(row['分切二车间']) else 0,
                                defective_qty=float(row['不良库存']) if pd.notna(row['不良库存']) else 0,
                                safety_stock=float(row['安全库存']) if pd.notna(row['安全库存']) else 0,
                                location=row['库位'] if pd.notna(row['库位']) else ''
                            )
                            db.session.add(material)
                            count += 1
                        db.session.commit()
                        imported = True
                        print(f"✅ Excel导入成功，共 {count} 条物料数据")
                        log_operation('批量导入', f'从Excel文件导入初始库存数据，共{count}条')
                    except Exception as e:
                        print(f"❌ Excel导入失败: {e}")
                        db.session.rollback()
                if not imported:
                    print("⚠️ 未找到有效Excel，创建演示物料...")
                    demo_materials = [
                        ('40110001', '缠绕膜', '500mm*0.018mm', '箱', 100, 100, 50, 50, 0, 0, 'A1库位'),
                        ('40110019', '珍珠棉', '1250mm*5mm', '卷', 50, 50, 20, 30, 0, 0, 'B2库位'),
                        ('40110046', '磨刷布蓝色', '1100*1600mm', '块', 25, 25, 25, 0, 0, 0, 'C3库位'),
                    ]
                    for (code, name, spec, unit, total, avail, sf1, sf2, fq1, fq2, loc) in demo_materials:
                        m = Material(
                            material_code=code, name=name, specification=spec, unit=unit,
                            total_qty=total, available_qty=avail,
                            sf1_qty=sf1, sf2_qty=sf2, fq1_qty=fq1, fq2_qty=fq2,
                            defective_qty=0, safety_stock=0, location=loc
                        )
                        db.session.add(m)
                    db.session.commit()
                    print(f"✅ 创建演示物料 {len(demo_materials)} 条")
                    log_operation('系统初始化', '由于无Excel，已创建演示物料数据')
    
            # 企业微信低库存提醒：为存量物料建立状态基线（静默，不推送）
            try:
                wechat_notify.seed_all_materials()
            except Exception as _notify_err:
                print(f"[notify] 初始化库存提醒状态失败（不影响启动）: {_notify_err}")

            print(f"当前物料总数: {Material.query.count()}")
    except Exception as _init_err:
        print(f"[init] 数据库初始化失败（不影响启动）: {_init_err}")
        try:
            db.session.rollback()
        except Exception:
            pass


# ==================== 路由（原有全部保留，仅修改 /api/inventory 增加用量字段） ====================
@app.route('/')
def index():
    return redirect(url_for('login'))

@app.route('/api/ping')
def api_ping():
    """供 APK 测试服务器连通性，支持跨域。

    同时返回服务器原始时间与北京时间（now_cn），便于部署后一眼确认时区是否生效：
    若 server_local_now 与 beijing_now 相差 8 小时，说明服务器是 UTC，
    而业务时间已由 now_cn() 统一校正，记录不会出错。
    """
    resp = jsonify({
        'status': 'ok',
        'server_time': now_cn().isoformat(),
        'beijing_now': now_cn().strftime('%Y-%m-%d %H:%M:%S'),
        'server_local_now': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'utc_now': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
        'tz': os.environ.get('TZ', '(未设置)'),
    })
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    resp.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    return resp

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        user = User.query.filter_by(username=username).first()
        if user and check_password_hash(user.password, password):
            session['user_id'] = user.id
            session['username'] = user.username
            session['role'] = user.role
            log_operation('登录', f'用户 {username} 登录成功')
            flash('登录成功', 'success')
            return redirect(url_for('dashboard'))
        else:
            log_operation('登录失败', f'用户名 {username} 尝试登录失败')
            flash('用户名或密码错误', 'danger')
    return render_template('login.html')

@app.route('/logout')
def logout():
    if 'user_id' in session:
        log_operation('退出登录', f'用户 {session["username"]} 退出系统')
    session.clear()
    flash('已退出登录', 'info')
    return redirect(url_for('login'))

# 本地调试用：直接以指定用户名登录（默认禁用，仅显式开启调试时可用）
@app.route('/_debug/login-as/<username>')
def debug_login_as(username):
    if not (app.debug or os.environ.get('ALLOW_DEBUG_LOGIN') == '1'):
        return jsonify({'success': False, 'message': 'not found'}), 404
    user = User.query.filter_by(username=username).first()
    if not user:
        return jsonify({'success': False, 'message': 'user not found'}), 404
    session['user_id'] = user.id
    session['username'] = user.username
    session['role'] = user.role
    return jsonify({'success': True, 'message': f'logged in as {username}'})

@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    user = db.session.get(User, session['user_id'])
    if request.method == 'POST':
        name = request.form.get('name', '')
        password = request.form.get('password', '')
        if name:
            user.name = name
        if password:
            user.password = generate_password_hash(password)
        db.session.commit()
        log_operation('修改个人信息', f'用户 {user.username} 修改了个人信息')
        flash('个人信息已更新', 'success')
        return redirect(url_for('profile'))
    return render_template('profile.html', user=user)

@app.route('/dashboard')
@login_required
@permission_required('dashboard')
def dashboard():
    # 首页滚动展示最新未读站内消息（表缺失时 recent_notifications 安全返回空）
    return render_template('dashboard.html',
                           dashboard_notifications=wechat_notify.recent_notifications(limit=30))

@app.route('/app-download')
@login_required
def app_download():
    """APK/iOS 下载及使用说明页面"""
    import os
    apk_path = os.path.join(app.static_folder, 'downloads', 'warehouse-manager.apk')
    apk_size = os.path.getsize(apk_path) if os.path.exists(apk_path) else 0
    apk_size_mb = round(apk_size / 1024 / 1024, 1) if apk_size else 0
    return render_template('app_download.html', apk_size=apk_size_mb)

@app.route('/download/apk')
@login_required
def download_apk():
    """下载 APK 文件"""
    return send_file(
        os.path.join(app.static_folder, 'downloads', 'warehouse-manager.apk'),
        as_attachment=True,
        download_name='warehouse-manager.apk',
        mimetype='application/vnd.android.package-archive'
    )

@app.route('/roller-management')
@login_required
@permission_required('inventory')
def roller_management_page():
    return render_template('roller_management.html')

@app.route('/api/rollers', methods=['GET'])
@login_required
@permission_required('inventory')
def get_rollers():
    search = request.args.get('search', '')
    query = Roller.query.filter(Roller.status.in_(['available', 'grinding_wait']))
    if search:
        query = query.filter(or_(
            Roller.code.like(f'%{search}%'),
            Roller.name.like(f'%{search}%'),
            Roller.spec.like(f'%{search}%')
        ))
    rollers = query.all()
    return jsonify([r.to_dict() for r in rollers])

@app.route('/api/rollers', methods=['POST'])
@login_required
@permission_required('inventory')
def add_roller():
    data = request.json
    if not data:
        return jsonify({'success': False, 'error': '无效数据'}), 400
    for field in ['receive_date', 'code', 'name', 'spec']:
        if not data.get(field):
            return jsonify({'success': False, 'error': f'{field} 不能为空'}), 400
    roller = Roller(
        receive_date=datetime.strptime(data['receive_date'], '%Y-%m-%d'),
        code=data['code'],
        name=data['name'],
        spec=data['spec'],
        grind_count=data.get('grind_count', 0),
        is_qualified=data.get('is_qualified', '合格'),
        hardness=data.get('hardness', ''),
        runout=data.get('runout', ''),
        straightness=data.get('straightness', ''),
        roughness=data.get('roughness', ''),
        thickness=data.get('thickness', ''),
        surface_quality=data.get('surface_quality', ''),
        receiver=data.get('receiver', get_current_user()),
        remark1=data.get('remark1', ''),
        remark2=data.get('remark2', ''),
        inspection_image='',
        status='available'
    )
    if data.get('inspection_images') and len(data['inspection_images']) > 0:
        roller.inspection_image = json.dumps(data['inspection_images'])
    elif data.get('inspection_image'):
        roller.inspection_image = data['inspection_image']
    db.session.add(roller)
    db.session.commit()
    return jsonify({'success': True, 'id': roller.id})

@app.route('/api/rollers/<int:rid>', methods=['PUT'])
@login_required
@permission_required('inventory')
def update_roller(rid):
    roller = Roller.query.get_or_404(rid)
    data = request.json
    roller.receive_date = datetime.strptime(data['receive_date'], '%Y-%m-%d')
    roller.code = data['code']
    roller.name = data['name']
    roller.spec = data['spec']
    roller.grind_count = data.get('grind_count', 0)
    roller.is_qualified = data.get('is_qualified', '合格')
    roller.hardness = data.get('hardness', '')
    roller.runout = data.get('runout', '')
    roller.straightness = data.get('straightness', '')
    roller.roughness = data.get('roughness', '')
    roller.thickness = data.get('thickness', '')
    roller.surface_quality = data.get('surface_quality', '')
    roller.receiver = data.get('receiver', '')
    roller.remark1 = data.get('remark1', '')
    roller.remark2 = data.get('remark2', '')
    if data.get('inspection_images') and len(data['inspection_images']) > 0:
        roller.inspection_image = json.dumps(data['inspection_images'])
    elif data.get('inspection_image'):
        roller.inspection_image = data['inspection_image']
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/rollers/<int:rid>', methods=['DELETE'])
@login_required
@permission_required('inventory')
def delete_roller(rid):
    roller = Roller.query.get_or_404(rid)
    db.session.delete(roller)
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/start-using', methods=['POST'])
@login_required
@permission_required('inventory')
def start_using():
    data = request.json
    roller_ids = data.get('roller_ids', [])
    machine_no = data.get('machine_no')
    responsible_person = data.get('responsible_person')
    start_time_str = data.get('start_time')
    if start_time_str:
        try:
            start_time = datetime.strptime(start_time_str, '%Y-%m-%d %H:%M:%S')
        except ValueError:
            start_time = now_cn()
    else:
        start_time = now_cn()
    theoretical_end_time = start_time + timedelta(days=60)
    invalid_codes = []
    for rid in roller_ids:
        roller = Roller.query.get(rid)
        if not roller:
            continue
        if roller.status != 'available' or roller.is_qualified == '待测':
            invalid_codes.append(roller.code)
    if invalid_codes:
        return jsonify({'success': False, 'error': f'以下胶辊不能上机：{"，".join(invalid_codes)}'}), 400
    for rid in roller_ids:
        roller = Roller.query.get(rid)
        if not roller:
            continue
        running = RunningRecord(
            code=roller.code,
            name=roller.name,
            spec=roller.spec,
            machine_no=machine_no,
            responsible_person=responsible_person,
            start_time=start_time,
            theoretical_end_time=theoretical_end_time,
            original_hardness=roller.hardness,
            original_runout=roller.runout,
            original_straightness=roller.straightness,
            original_roughness=roller.roughness,
            original_thickness=roller.thickness,
            original_surface_quality=roller.surface_quality,
            original_is_qualified=roller.is_qualified,
            original_grind_count=roller.grind_count,
            original_remark1=roller.remark1,
            original_remark2=roller.remark2,
            original_inspection_image=roller.inspection_image
        )
        db.session.add(running)
        db.session.delete(roller)
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/stop-using', methods=['POST'])
@login_required
@permission_required('inventory')
def stop_using():
    data = request.json
    record_ids = data.get('record_ids', [])
    actual_end_time = now_cn()
    for rid in record_ids:
        record = RunningRecord.query.get(rid)
        if not record:
            continue
        roller = Roller(
            receive_date=today_cn(),
            code=record.code,
            name=record.name,
            spec=record.spec,
            grind_count=record.original_grind_count,
            is_qualified='待测',
            hardness=record.original_hardness,
            runout=record.original_runout,
            straightness=record.original_straightness,
            roughness=record.original_roughness,
            thickness=record.original_thickness,
            surface_quality=record.original_surface_quality,
            receiver='',
            remark1=record.original_remark1,
            remark2=record.original_remark2,
            inspection_image=record.original_inspection_image,
            status='grinding_wait'
        )
        db.session.add(roller)
        record.actual_end_time = actual_end_time
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/running-records', methods=['GET'])
@login_required
@permission_required('inventory')
def get_running_records():
    search = request.args.get('search', '')
    query = RunningRecord.query.filter(RunningRecord.actual_end_time.is_(None))
    if search:
        query = query.filter(or_(
            RunningRecord.code.like(f'%{search}%'),
            RunningRecord.name.like(f'%{search}%'),
            RunningRecord.spec.like(f'%{search}%')
        ))
    records = query.all()
    return jsonify([r.to_dict() for r in records])

@app.route('/api/send-grinding', methods=['POST'])
@login_required
@permission_required('inventory')
def send_grinding():
    data = request.json
    roller_ids = data.get('roller_ids', [])
    send_date = today_cn()
    for rid in roller_ids:
        roller = Roller.query.get(rid)
        if not roller or roller.status != 'grinding_wait':
            return jsonify({'success': False, 'error': f'胶辊{roller.code if roller else rid}状态不是待磨，不能送磨'}), 400
        roller.grind_count += 1
        grinding = GrindingDetail(
            code=roller.code,
            name=roller.name,
            spec=roller.spec,
            send_date=send_date,
            grind_count=roller.grind_count,
            original_hardness=roller.hardness,
            original_runout=roller.runout,
            original_straightness=roller.straightness,
            original_roughness=roller.roughness,
            original_thickness=roller.thickness,
            original_surface_quality=roller.surface_quality,
            original_is_qualified=roller.is_qualified,
            original_remark1=roller.remark1,
            original_remark2=roller.remark2,
            original_inspection_image=roller.inspection_image
        )
        db.session.add(grinding)
        db.session.delete(roller)
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/grinding-details', methods=['GET'])
@login_required
@permission_required('inventory')
def get_grinding_details():
    search = request.args.get('search', '')
    query = GrindingDetail.query
    if search:
        query = query.filter(or_(
            GrindingDetail.code.like(f'%{search}%'),
            GrindingDetail.name.like(f'%{search}%'),
            GrindingDetail.spec.like(f'%{search}%')
        ))
    details = query.all()
    return jsonify([d.to_dict() for d in details])

@app.route('/api/take-material', methods=['POST'])
@login_required
@permission_required('inventory')
def take_material():
    data = request.json
    detail_ids = data.get('detail_ids', [])
    is_inspect = data.get('is_inspect', False)
    inspect_data = data.get('inspect_data', {})
    for did in detail_ids:
        detail = GrindingDetail.query.get(did)
        if not detail:
            continue
        roller = Roller(
            receive_date=today_cn(),
            code=detail.code,
            name=detail.name,
            spec=detail.spec,
            grind_count=detail.grind_count,
            is_qualified=inspect_data.get('is_qualified', detail.original_is_qualified) if is_inspect else '合格',
            hardness=inspect_data.get('hardness', detail.original_hardness) if is_inspect else detail.original_hardness,
            runout=inspect_data.get('runout', detail.original_runout) if is_inspect else detail.original_runout,
            straightness=inspect_data.get('straightness', detail.original_straightness) if is_inspect else detail.original_straightness,
            roughness=inspect_data.get('roughness', detail.original_roughness) if is_inspect else detail.original_roughness,
            thickness=inspect_data.get('thickness', detail.original_thickness) if is_inspect else detail.original_thickness,
            surface_quality=inspect_data.get('surface_quality', detail.original_surface_quality) if is_inspect else detail.original_surface_quality,
            receiver=get_current_user(),
            remark1='抽检胶辊' if is_inspect else detail.original_remark1,
            remark2=detail.original_remark2,
            inspection_image=inspect_data.get('inspection_image') if is_inspect and inspect_data.get('inspection_image') else detail.original_inspection_image,
            status='available'
        )
        db.session.add(roller)
        db.session.delete(detail)
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/import-excel', methods=['POST'])
@login_required
@permission_required('inventory')
def import_excel():
    table_type = request.form.get('table_type')
    file = request.files.get('file')
    if not file or not allowed_file(file.filename):
        return jsonify({'success': False, 'error': '无效文件'}), 400
    df = pd.read_excel(file)
    if table_type == 'roller':
        for _, row in df.iterrows():
            code = str(row.get('编号', ''))
            if Roller.query.filter_by(code=code).first():
                continue
            roller = Roller(
                receive_date=pd.to_datetime(row.get('领用日期', now_cn())).date(),
                code=code,
                name=str(row.get('名称', '')),
                spec=str(row.get('规格', '')),
                grind_count=int(row.get('研磨次数', 0)) if pd.notna(row.get('研磨次数')) else 0,
                is_qualified=str(row.get('是否合格', '合格')),
                hardness=str(row.get('胶面硬度极差土2HA', '')) if pd.notna(row.get('胶面硬度极差土2HA')) else '',
                runout=str(row.get('圆跳动≤ 0.02mm', '')) if pd.notna(row.get('圆跳动≤ 0.02mm')) else '',
                straightness=str(row.get('直线度≤ 0.02mm', '')) if pd.notna(row.get('直线度≤ 0.02mm')) else '',
                roughness=str(row.get('粗糙度 ≤ RA1.0μm', '')) if pd.notna(row.get('粗糙度 ≤ RA1.0μm')) else '',
                thickness=str(row.get('胶层厚度≥5mm', '')) if pd.notna(row.get('胶层厚度≥5mm')) else '',
                surface_quality=str(row.get('表面无龟裂、 分层、针孔', '')) if pd.notna(row.get('表面无龟裂、 分层、针孔')) else '',
                receiver=str(row.get('领用人', '')) if pd.notna(row.get('领用人')) else '',
                remark1=str(row.get('备注1', '')) if pd.notna(row.get('备注1')) else '',
                remark2=str(row.get('备注2', '')) if pd.notna(row.get('备注2')) else '',
                status='available'
            )
            db.session.add(roller)
    elif table_type == 'running':
        for _, row in df.iterrows():
            code = str(row.get('编号', ''))
            running = RunningRecord(
                code=code,
                name=str(row.get('名称', '')),
                spec=str(row.get('规格', '')),
                machine_no=str(row.get('机台', '')) if pd.notna(row.get('机台')) else '',
                responsible_person=str(row.get('超期责任人', '')) if pd.notna(row.get('超期责任人')) else '',
                start_time=pd.to_datetime(row.get('上机时间', now_cn())),
                theoretical_end_time=pd.to_datetime(row.get('理论下机时间', now_cn())) if pd.notna(row.get('理论下机时间')) else None,
                actual_end_time=pd.to_datetime(row.get('胶辊实际下机日期')) if pd.notna(row.get('胶辊实际下机日期')) else None
            )
            db.session.add(running)
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/upload-image', methods=['POST'])
@login_required
@permission_required('inventory')
def upload_image():
    file = request.files.get('file')
    if not file:
        return jsonify({'success': False, 'error': '无文件'}), 400
    filename = secure_filename(f"{uuid.uuid4().hex}_{file.filename}")
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    file.save(filepath)
    return jsonify({'success': True, 'url': f'/uploads/{filename}'})

@app.route('/uploads/<filename>')
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)

@app.route('/transfer-records')
@login_required
@permission_required('transfer')
def transfer_records_page():
    return render_template('transfer_records.html')

@app.route('/stock-adjust')
@login_required
@admin_required
def stock_adjust_page():
    return render_template('stock_adjust.html')

@app.route('/api/stock/adjust', methods=['POST'])
@admin_required
def stock_adjust():
    try:
        data = request.json
        material_code = data.get('material_code')
        storage_location = data.get('storage_location')
        adjust_qty = float(data.get('adjust_qty', 0))
        remark = data.get('remark', '')
        if not material_code or not storage_location:
            return jsonify({'success': False, 'message': '参数不完整'})
        if adjust_qty == 0:
            return jsonify({'success': False, 'message': '调整数量不能为0'})
        material = Material.query.filter_by(material_code=material_code).first()
        if not material:
            return jsonify({'success': False, 'message': '物料不存在'})
        result = db.session.query(
            func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
            func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
        ).filter(
            Transaction.material_code == material_code,
            Transaction.storage_location == storage_location
        ).first()
        current_net = (result.in_qty or 0) - (result.out_qty or 0)
        if adjust_qty < 0 and current_net < -adjust_qty:
            return jsonify({'success': False, 'message': f'库位 {storage_location} 当前净库存 {current_net}，无法减少 {-adjust_qty}'})
        adjust_no = f"ADJ{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"
        if adjust_qty > 0:
            trans = Transaction(
                transaction_no=adjust_no,
                material_code=material_code,
                type='in',
                category='库存调整',
                quantity=adjust_qty,
                location='',
                storage_location=storage_location,
                user_id=session['user_id'],
                remark=f'手工增加库位库存，原因：{remark}'
            )
        else:
            trans = Transaction(
                transaction_no=adjust_no,
                material_code=material_code,
                type='out',
                category='库存调整',
                quantity=-adjust_qty,
                location='',
                storage_location=storage_location,
                user_id=session['user_id'],
                remark=f'手工减少库位库存，原因：{remark}'
            )
        db.session.add(trans)
        db.session.commit()
        log_operation('库位库存调整', f'物料:{material_code}, 库位:{storage_location}, 调整量:{adjust_qty}, 原因:{remark}, 单号:{adjust_no}')
        return jsonify({'success': True, 'message': '调整成功'})
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"库存调整失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'调整失败: {str(e)}'})

@app.route('/api/roller-chart-data')
@login_required
def roller_chart_data():
    available_count = Roller.query.filter_by(status='available').count()
    running_count = RunningRecord.query.filter(RunningRecord.actual_end_time.is_(None)).count()
    grinding_count = GrindingDetail.query.count()
    grinding_wait_count = Roller.query.filter_by(status='grinding_wait').count()
    return jsonify({
        'available': available_count,
        'running': running_count,
        'grinding': grinding_count,
        'grinding_wait': grinding_wait_count
    })

@app.route('/api/chart-data')
@login_required
def chart_data():
    materials = Material.query.all()
    total_qty = sum(m.total_qty for m in materials)
    total_defective_qty = sum(m.defective_qty for m in materials)
    sf1_qty = sum(m.sf1_qty for m in materials)
    sf2_qty = sum(m.sf2_qty for m in materials)
    fq1_qty = sum(m.fq1_qty for m in materials)
    fq2_qty = sum(m.fq2_qty for m in materials)
    # dashboard 统计口径：
    # - 本月入库：只统计"批量入库"（入库category='采购入库'）
    # - 本月出库：只统计"生产领料"、"销售出库"、"报废出库"、"不良出库"
    # 调拨、移库、库位调整(库存调整)、良品/不良转换、日志回滚等不参与统计
    # 入库明细/出库明细接口另算，统计所有数据
    dashboard_inbound_categories = ['采购入库']
    dashboard_outbound_categories = ['生产领料', '销售出库', '报废出库', '不良出库']
    now = now_cn()
    year = now.year
    month = now.month
    month_inbound_total = db.session.query(func.sum(Transaction.quantity)).filter(
        Transaction.type == 'in',
        Transaction.category.in_(dashboard_inbound_categories),
        func.strftime('%Y', Transaction.transaction_date) == str(year),
        func.strftime('%m', Transaction.transaction_date) == f"{month:02d}"
    ).scalar() or 0
    month_outbound_total = db.session.query(func.sum(Transaction.quantity)).filter(
        Transaction.type == 'out',
        Transaction.category.in_(dashboard_outbound_categories),
        func.strftime('%Y', Transaction.transaction_date) == str(year),
        func.strftime('%m', Transaction.transaction_date) == f"{month:02d}"
    ).scalar() or 0
    last_day = calendar.monthrange(year, month)[1]
    dates = [datetime(year, month, day) for day in range(1, last_day + 1)]
    date_labels = [d.strftime('%m-%d') for d in dates]
    inbound_month = []
    outbound_month = []
    for dt in dates:
        day_start = dt
        day_end = dt + timedelta(days=1)
        day_in = db.session.query(func.sum(Transaction.quantity)).filter(
            Transaction.type == 'in',
            Transaction.category.in_(dashboard_inbound_categories),
            Transaction.transaction_date >= day_start,
            Transaction.transaction_date < day_end
        ).scalar() or 0
        day_out = db.session.query(func.sum(Transaction.quantity)).filter(
            Transaction.type == 'out',
            Transaction.category.in_(dashboard_outbound_categories),
            Transaction.transaction_date >= day_start,
            Transaction.transaction_date < day_end
        ).scalar() or 0
        inbound_month.append(int(day_in))
        outbound_month.append(int(day_out))
    return jsonify({
        'total_qty': int(total_qty),
        'total_defective_qty': int(total_defective_qty),
        'sf1_qty': int(sf1_qty),
        'sf2_qty': int(sf2_qty),
        'fq1_qty': int(fq1_qty),
        'fq2_qty': int(fq2_qty),
        'month_inbound_total': int(month_inbound_total),
        'month_outbound_total': int(month_outbound_total),
        'dates': date_labels,
        'inbound_data': inbound_month,
        'outbound_data': outbound_month
    })

@app.route('/inventory')
@login_required
@permission_required('inventory')
def inventory():
    return render_template('inventory.html')

# ==================== 关键修改：/api/inventory 增加本月用量、上月用量、去年同月用量 ====================
@app.route('/api/inventory')
@login_required
def api_inventory():
    material_code = request.args.get('material_code', '')
    name = request.args.get('name', '')
    specification = request.args.get('specification', '')
    query = Material.query.filter(Material.total_qty != 0)
    if material_code:
        query = query.filter(Material.material_code.contains(material_code))
    if name:
        query = query.filter(Material.name.contains(name))
    if specification:
        query = query.filter(Material.specification.contains(specification))
    materials = query.all()

    # 获取当前时间（用于统计本月、上月、去年同月）
    now = now_cn()
    current_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_date = current_month_start - timedelta(days=1)
    last_year_month_date = current_month_start - relativedelta(years=1)

    data = []
    for m in materials:
        # 统计自定义库位净库存
        location_stats = db.session.query(
            Transaction.storage_location,
            func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
            func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
        ).filter(
            Transaction.material_code == m.material_code,
            Transaction.storage_location != '',
            Transaction.storage_location.isnot(None)
        ).group_by(Transaction.storage_location).all()
        loc_map = {}
        for stat in location_stats:
            net = (stat.in_qty or 0) - (stat.out_qty or 0)
            if net != 0:
                loc_map[stat.storage_location] = int(net)
        if loc_map:
            sorted_locs = sorted(loc_map.items())
            cargo_str = '<br>'.join([f"{loc}:{qty}" for loc, qty in sorted_locs])
        else:
            cargo_str = '无'

        # ========== 新增：月度出库用量统计 ==========
        month_usage = get_month_usage_from_transaction(m.material_code, now)
        prev_month_usage = get_month_usage_from_transaction(m.material_code, last_month_date)
        last_year_month_usage = get_month_usage_from_transaction(m.material_code, last_year_month_date)

        data.append({
            'material_code': m.material_code,
            'name': m.name,
            'specification': m.specification,
            'unit': m.unit,
            'total_qty': int(m.total_qty),
            'available_qty': int(m.available_qty),
            'location_detail': f"生箔一车间:{int(m.sf1_qty)} 生箔二车间:{int(m.sf2_qty)} 分切一车间:{int(m.fq1_qty)} 分切二车间:{int(m.fq2_qty)}",
            'cargo_locations': cargo_str,
            'defective_qty': int(m.defective_qty),
            # 以下三个字段为前端提供原始数据，用于计算环比/同比
            'month_usage': month_usage,
            'prev_month_usage': prev_month_usage,
            'last_year_month_usage': last_year_month_usage
        })
    return jsonify(data)

@app.route('/inbound', methods=['GET', 'POST'])
@login_required
@permission_required('inbound')
def inbound():
    if request.method == 'POST':
        material_code = request.form['material_code']
        quantity = float(request.form['quantity'])
        category = request.form['category']
        location = request.form['location']
        storage_location = request.form.get('storage_location', '')
        transaction_no = request.form.get('transaction_no', '')
        remark = request.form.get('remark', '')
        material = Material.query.filter_by(material_code=material_code).first()
        if not material:
            flash('物料编码不存在', 'danger')
            return redirect(url_for('inbound'))
        if location == '生箔一车间':
            material.sf1_qty += quantity
        elif location == '生箔二车间':
            material.sf2_qty += quantity
        elif location == '分切一车间':
            material.fq1_qty += quantity
        elif location == '分切二车间':
            material.fq2_qty += quantity
        else:
            flash('无效的车间位置', 'danger')
            return redirect(url_for('inbound'))
        material.total_qty += quantity
        material.available_qty += quantity
        transaction = Transaction(
            transaction_no=transaction_no,
            material_code=material_code,
            type='in',
            category=category,
            quantity=quantity,
            location=location,
            storage_location=storage_location,
            user_id=session['user_id'],
            remark=remark
        )
        db.session.add(transaction)
        db.session.commit()
        log_operation('入库', f'物料编码:{material_code}, 数量:{quantity}, 车间:{location}, 库位:{storage_location}, 单号:{transaction_no}')
        flash('入库成功', 'success')
        return redirect(url_for('inbound'))
    return render_template('inbound.html')

@app.route('/api/batch-inbound', methods=['POST'])
@login_required
@permission_required('inbound')
def batch_inbound():
    try:
        data = request.json
        transaction_no = data.get('transaction_no', '').strip()
        items = data.get('items', [])
        category = data.get('category', '采购入库').strip()
        # 允许的入库类别：采购入库、其他入库、样品入库
        if category not in ('采购入库', '其他入库', '样品入库'):
            category = '采购入库'
        if not items:
            return jsonify({'success': False, 'message': '无入库明细'})
        if not transaction_no:
            transaction_no = f"IN{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"
        success_count = 0
        error_messages = []
        for idx, item in enumerate(items):
            material_code = item.get('material_code', '').strip()
            quantity = float(item.get('quantity', 0))
            location = item.get('location')
            storage_location = item.get('storage_location', '').strip()
            remark = item.get('remark', '').strip()
            if not material_code:
                error_messages.append(f"第{idx+1}条：物料编码不能为空")
                continue
            if quantity <= 0:
                error_messages.append(f"第{idx+1}条：数量必须大于0")
                continue
            if not location:
                error_messages.append(f"第{idx+1}条：存放车间不能为空")
                continue
            material = Material.query.filter_by(material_code=material_code).first()
            if not material:
                error_messages.append(f"第{idx+1}条：物料编码 {material_code} 不存在")
                continue
            try:
                if location == '生箔一车间':
                    material.sf1_qty += quantity
                elif location == '生箔二车间':
                    material.sf2_qty += quantity
                elif location == '分切一车间':
                    material.fq1_qty += quantity
                elif location == '分切二车间':
                    material.fq2_qty += quantity
                else:
                    error_messages.append(f"第{idx+1}条：无效的车间位置 {location}")
                    continue
                material.total_qty += quantity
                material.available_qty += quantity
                trans = Transaction(
                    transaction_no=transaction_no,
                    material_code=material_code,
                    type='in',
                    category=category,
                    quantity=quantity,
                    location=location,
                    storage_location=storage_location,
                    user_id=session['user_id'],
                    remark=remark
                )
                db.session.add(trans)
                success_count += 1
            except Exception as e:
                error_messages.append(f"第{idx+1}条：{str(e)}")
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            return jsonify({'success': False, 'message': f'数据库提交失败: {str(e)}'})
        if success_count == 0:
            return jsonify({'success': False, 'message': '全部入库失败', 'errors': error_messages})
        elif error_messages:
            return jsonify({
                'success': True,
                'message': f'入库完成，成功{success_count}条，失败{len(error_messages)}条',
                'errors': error_messages
            })
        else:
            log_operation('批量入库', f'单号:{transaction_no}, 类别:{category}, 共{success_count}条物料')
            return jsonify({'success': True, 'message': f'入库成功，共{success_count}条', 'transaction_no': transaction_no})
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"批量入库失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'入库失败: {str(e)}'})

@app.route('/outbound', methods=['GET', 'POST'])
@login_required
@permission_required('outbound')
def outbound():
    if request.method == 'POST':
        material_code = request.form['material_code']
        quantity = float(request.form['quantity'])
        category = request.form['category']
        location = request.form.get('location', '')
        storage_location = request.form.get('storage_location', '')
        transaction_no = request.form.get('transaction_no', '')
        remark = request.form.get('remark', '')
        material = Material.query.filter_by(material_code=material_code).first()
        if not transaction_no:  
            transaction_no = f"OUT{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"
        if not material:
            flash('物料编码不存在', 'danger')
            return redirect(url_for('outbound'))
        if category == '不良出库':
            if material.defective_qty < quantity:
                flash(f'不良品库存不足，当前不良库存: {material.defective_qty}', 'danger')
                return redirect(url_for('outbound'))
            material.defective_qty -= quantity
            material.total_qty -= quantity
            trans = Transaction(
                transaction_no=transaction_no,
                material_code=material_code,
                type='out',
                category=category,
                quantity=quantity,
                location='',
                storage_location=storage_location,
                user_id=session['user_id'],
                remark=remark
            )
            db.session.add(trans)
            log_operation('不良出库', f'物料:{material_code}, 数量:{quantity}, 类别:不良出库, 库位:{storage_location}, 单号:{transaction_no}')
            db.session.commit()
            flash('不良出库成功', 'success')
            return redirect(url_for('outbound'))
        if location == '生箔一车间':
            if material.sf1_qty < quantity:
                flash(f'生箔一车间良品库存不足，当前库存: {material.sf1_qty}', 'danger')
                return redirect(url_for('outbound'))
            material.sf1_qty -= quantity
        elif location == '生箔二车间':
            if material.sf2_qty < quantity:
                flash(f'生箔二车间良品库存不足，当前库存: {material.sf2_qty}', 'danger')
                return redirect(url_for('outbound'))
            material.sf2_qty -= quantity
        elif location == '分切一车间':
            if material.fq1_qty < quantity:
                flash(f'分切一车间良品库存不足，当前库存: {material.fq1_qty}', 'danger')
                return redirect(url_for('outbound'))
            material.fq1_qty -= quantity
        elif location == '分切二车间':
            if material.fq2_qty < quantity:
                flash(f'分切二车间良品库存不足，当前库存: {material.fq2_qty}', 'danger')
                return redirect(url_for('outbound'))
            material.fq2_qty -= quantity
        else:
            flash('无效的车间位置', 'danger')
            return redirect(url_for('outbound'))
        material.total_qty -= quantity
        material.available_qty -= quantity
        trans = Transaction(
            transaction_no=transaction_no,
            material_code=material_code,
            type='out',
            category=category,
            quantity=quantity,
            location=location,
            storage_location=storage_location,
            user_id=session['user_id'],
            remark=remark
        )
        db.session.add(trans)
        db.session.commit()
        log_operation('出库', f'物料:{material_code}, 数量:{quantity}, 车间:{location}, 库位:{storage_location}, 单号:{transaction_no}')
        flash('出库成功', 'success')
        return redirect(url_for('outbound'))
    return render_template('outbound.html')

@app.route('/api/material/<material_code>')
@login_required
def get_material(material_code):
    material = Material.query.filter_by(material_code=material_code).first()
    if material:
        return jsonify({
            'exists': True,
            'total_qty': material.total_qty,
            'available_qty': material.available_qty,
            'location': material.location,
            'sf1_qty': material.sf1_qty,
            'sf2_qty': material.sf2_qty,
            'fq1_qty': material.fq1_qty,
            'fq2_qty': material.fq2_qty,
            'name': material.name,
            'specification': material.specification,
            'unit': material.unit
        })
    else:
        return jsonify({'exists': False})

@app.route('/api/material/stock-info/<material_code>')
@login_required
def material_stock_info(material_code):
    material = Material.query.filter_by(material_code=material_code).first()
    if not material:
        return jsonify({'success': False, 'message': '物料不存在'})
    workshops = {
        '生箔一车间': material.sf1_qty,
        '生箔二车间': material.sf2_qty,
        '分切一车间': material.fq1_qty,
        '分切二车间': material.fq2_qty
    }
    available_workshops = {k: int(v) for k, v in workshops.items() if v > 0}
    location_stats = db.session.query(
        Transaction.storage_location,
        func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
        func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
    ).filter(
        Transaction.material_code == material_code,
        Transaction.storage_location != '',
        Transaction.storage_location.isnot(None)
    ).group_by(Transaction.storage_location).all()
    locations = []
    for stat in location_stats:
        net = (stat.in_qty or 0) - (stat.out_qty or 0)
        if net > 0:
            locations.append({'name': stat.storage_location, 'net': int(net)})
    recommended_location = ''
    if locations:
        positive_locations = [loc['name'] for loc in locations]
        latest_positive = db.session.query(Transaction.storage_location).filter(
            Transaction.material_code == material_code,
            Transaction.storage_location.in_(positive_locations),
            Transaction.storage_location != '',
            Transaction.storage_location.isnot(None)
        ).order_by(Transaction.transaction_date.desc()).first()
        recommended_location = latest_positive[0] if latest_positive else locations[0]['name']
    return jsonify({
        'success': True,
        'material': {
            'code': material.material_code,
            'name': material.name,
            'specification': material.specification,
            'unit': material.unit
        },
        'workshops': available_workshops,
        'locations': locations,
        'recommended_location': recommended_location,
        'defective_qty': int(material.defective_qty)
    })

@app.route('/api/material/locations/<material_code>')
@login_required
def get_material_locations(material_code):
    location_stats = db.session.query(
        Transaction.storage_location,
        func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
        func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
    ).filter(
        Transaction.material_code == material_code,
        Transaction.storage_location != '',
        Transaction.storage_location.isnot(None)
    ).group_by(Transaction.storage_location).all()
    locations = []
    for stat in location_stats:
        in_qty = stat.in_qty or 0
        out_qty = stat.out_qty or 0
        net = in_qty - out_qty
        if net > 0:
            locations.append({'name': stat.storage_location, 'net': int(net)})
    locations.sort(key=lambda x: x['net'], reverse=True)
    recommended = ''
    if locations:
        positive_locations = [loc['name'] for loc in locations]
        latest_positive = Transaction.query.filter(
            Transaction.material_code == material_code,
            Transaction.storage_location.in_(positive_locations),
            Transaction.storage_location != '',
            Transaction.storage_location.isnot(None)
        ).order_by(Transaction.transaction_date.desc()).first()
        recommended = latest_positive.storage_location if latest_positive else locations[0]['name']
    return jsonify({'locations': locations, 'recommended': recommended})

@app.route('/batch-import', methods=['GET', 'POST'])
@login_required
@permission_required('batch_import')
def batch_import():
    if request.method == 'POST':
        file = request.files['excel_file']
        if file and file.filename.endswith(('.xlsx', '.xls')):
            try:
                df = pd.read_excel(file)
                created = 0
                updated = 0
                for _, row in df.iterrows():
                    material_code = str(row['物料编码']) if pd.notna(row['物料编码']) else ''
                    if not material_code:
                        continue
                    material = Material.query.filter_by(material_code=material_code).first()
                    if material:
                        material.material_category = row['物料大类'] if pd.notna(row['物料大类']) else material.material_category
                        material.category_detail = row['物料类别'] if pd.notna(row['物料类别']) else material.category_detail
                        material.name = row['物料名称'] if pd.notna(row['物料名称']) else material.name
                        material.specification = row['规格'] if pd.notna(row['规格']) else material.specification
                        material.unit = row['单位'] if pd.notna(row['单位']) else material.unit
                        material.total_qty = float(row['总库存']) if pd.notna(row['总库存']) else material.total_qty
                        material.available_qty = float(row['可用库存']) if pd.notna(row['可用库存']) else material.available_qty
                        material.sf1_qty = float(row['生箔一车间']) if pd.notna(row['生箔一车间']) else material.sf1_qty
                        material.sf2_qty = float(row['生箔二车间']) if pd.notna(row['生箔二车间']) else material.sf2_qty
                        material.fq1_qty = float(row['分切一车间']) if pd.notna(row['分切一车间']) else material.fq1_qty
                        material.fq2_qty = float(row['分切二车间']) if pd.notna(row['分切二车间']) else material.fq2_qty
                        material.defective_qty = float(row['不良库存']) if pd.notna(row['不良库存']) else material.defective_qty
                        material.safety_stock = float(row['安全库存']) if pd.notna(row['安全库存']) else material.safety_stock
                        material.location = row['库位'] if pd.notna(row['库位']) else material.location
                        updated += 1
                    else:
                        new_material = Material(
                            material_code=material_code,
                            material_category=row['物料大类'] if pd.notna(row['物料大类']) else '',
                            category_detail=row['物料类别'] if pd.notna(row['物料类别']) else '',
                            name=row['物料名称'] if pd.notna(row['物料名称']) else '',
                            specification=row['规格'] if pd.notna(row['规格']) else '',
                            unit=row['单位'] if pd.notna(row['单位']) else '',
                            total_qty=float(row['总库存']) if pd.notna(row['总库存']) else 0,
                            available_qty=float(row['可用库存']) if pd.notna(row['可用库存']) else 0,
                            sf1_qty=float(row['生箔一车间']) if pd.notna(row['生箔一车间']) else 0,
                            sf2_qty=float(row['生箔二车间']) if pd.notna(row['生箔二车间']) else 0,
                            fq1_qty=float(row['分切一车间']) if pd.notna(row['分切一车间']) else 0,
                            fq2_qty=float(row['分切二车间']) if pd.notna(row['分切二车间']) else 0,
                            defective_qty=float(row['不良库存']) if pd.notna(row['不良库存']) else 0,
                            safety_stock=float(row['安全库存']) if pd.notna(row['安全库存']) else 0,
                            location=row['库位'] if pd.notna(row['库位']) else ''
                        )
                        db.session.add(new_material)
                        created += 1
                db.session.commit()
                log_operation('批量导入', f'新增{created}条，更新{updated}条')
                flash(f'批量导入成功：新增{created}条，更新{updated}条', 'success')
            except Exception as e:
                flash(f'导入失败: {str(e)}', 'danger')
        else:
            flash('请上传Excel文件(.xlsx或.xls)', 'warning')
        return redirect(url_for('batch_import'))
    return render_template('batch_import.html')

@app.route('/material-maintain')
@login_required
@permission_required('material_maintain')
def material_maintain():
    return render_template('material_maintain.html')

@app.route('/api/materials')
@login_required
def api_materials():
    materials = Material.query.all()
    data = [{
        'id': m.id,
        'material_code': m.material_code,
        'name': m.name,
        'specification': m.specification,
        'unit': m.unit,
        'total_qty': m.total_qty,
        'safety_stock': m.safety_stock,
        'location': m.location
    } for m in materials]
    return jsonify(data)

@app.route('/api/material', methods=['POST'])
@login_required
@permission_required('material_maintain')
def add_material():
    data = request.json
    if Material.query.filter_by(material_code=data['material_code']).first():
        return jsonify({'success': False, 'message': '物料编码已存在'})
    material = Material(
        material_code=data['material_code'],
        name=data['name'],
        specification=data.get('specification', ''),
        unit=data.get('unit', ''),
        safety_stock=float(data.get('safety_stock', 0)),
        location=data.get('location', ''),
        total_qty=0,
        available_qty=0
    )
    db.session.add(material)
    db.session.commit()
    log_operation('新增物料', f'物料编码:{material.material_code}, 名称:{material.name}')
    return jsonify({'success': True})

@app.route('/api/material/<int:id>', methods=['PUT', 'DELETE'])
@login_required
@permission_required('material_maintain')
def api_material_detail(id):
    material = db.session.get(Material, id)
    if not material:
        return jsonify({'success': False, 'message': '物料不存在'}), 404
    if request.method == 'PUT':
        data = request.json
        old_code = material.material_code
        material.material_code = data.get('material_code', material.material_code)
        material.name = data.get('name', material.name)
        material.specification = data.get('specification', material.specification)
        material.unit = data.get('unit', material.unit)
        material.safety_stock = data.get('safety_stock', material.safety_stock)
        material.location = data.get('location', material.location)
        db.session.commit()
        log_operation('编辑物料', f'原物料编码:{old_code}, 新信息:{json.dumps(data)}')
        return jsonify({'success': True})
    elif request.method == 'DELETE':
        log_operation('删除物料', f'物料编码:{material.material_code}, 名称:{material.name}')
        db.session.delete(material)
        db.session.commit()
        return jsonify({'success': True})

@app.route('/user-manage')
@admin_required
def user_manage():
    return render_template('user_manage.html')

@app.route('/api/users')
@admin_required
def api_users():
    users = User.query.all()
    data = []
    for u in users:
        data.append({
            'id': u.id,
            'username': u.username,
            'name': u.name or '',
            'role': u.role,
            'permissions': u.get_permissions()
        })
    return jsonify(data)

@app.route('/api/user', methods=['POST', 'PUT', 'DELETE'])
@admin_required
def api_user():
    if request.method == 'POST':
        data = request.json
        if User.query.filter_by(username=data['username']).first():
            return jsonify({'success': False, 'message': '用户名已存在'})
        user = User(username=data['username'], password=generate_password_hash(data['password']), role=data.get('role', 'user'),
                    name=data.get('name', ''))
        default_perms = {
            'dashboard': True, 'inventory': True, 'inbound': False, 'outbound': False,
            'batch_import': False, 'material_maintain': False, 'user_manage': False,
            'role_manage': False, 'log_view': False, 'inventory_check': False,
            'transfer': False
        }
        user.set_permissions(default_perms)
        db.session.add(user)
        db.session.commit()
        log_operation('新增用户', f'用户名:{user.username}, 姓名:{user.name}, 角色:{user.role}')
        return jsonify({'success': True})
    elif request.method == 'PUT':
        data = request.json
        user = db.session.get(User, data['id'])
        if user:
            if 'password' in data and data['password']:
                user.password = generate_password_hash(data['password'])
            if 'name' in data:
                user.name = data['name']
            user.role = data.get('role', user.role)
            if 'permissions' in data:
                user.set_permissions(data['permissions'])
            db.session.commit()
            log_operation('编辑用户', f'用户ID:{user.id}, 姓名:{user.name}, 新角色:{user.role}, 权限已更新')
            return jsonify({'success': True})
        return jsonify({'success': False})
    elif request.method == 'DELETE':
        user_id = request.json.get('id')
        user = db.session.get(User, user_id)
        if user and user.username != 'admin':
            log_operation('删除用户', f'用户名:{user.username}')
            db.session.delete(user)
            db.session.commit()
            return jsonify({'success': True})
        return jsonify({'success': False})

@app.route('/role-manage')
@admin_required
@permission_required('role_manage')
def role_manage():
    roles = Role.query.all()
    return render_template('role_manage.html', roles=roles)

@app.route('/api/roles', methods=['GET', 'POST', 'PUT', 'DELETE'])
@admin_required
def api_roles():
    if request.method == 'GET':
        roles = Role.query.all()
        data = []
        for r in roles:
            data.append({
                'id': r.id,
                'name': r.name,
                'description': r.description or '',
                'user_count': r.users.count(),
                'users': [u.username for u in r.users]
            })
        return jsonify(data)
    elif request.method == 'POST':
        data = request.json or {}
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'success': False, 'message': '角色名不能为空'}), 400
        if Role.query.filter_by(name=name).first():
            return jsonify({'success': False, 'message': '角色名已存在'}), 400
        role = Role(name=name, description=(data.get('description') or '').strip())
        db.session.add(role)
        db.session.commit()
        log_operation('新增角色', f'管理员 {session["username"]} 创建了角色: {name}')
        return jsonify({'success': True, 'role': {'id': role.id, 'name': role.name}})
    elif request.method == 'PUT':
        data = request.json or {}
        if not data.get('id'):
            return jsonify({'success': False, 'message': '缺少角色ID'}), 400
        role = db.session.get(Role, data.get('id'))
        if not role:
            return jsonify({'success': False, 'message': '角色不存在'}), 404
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'success': False, 'message': '角色名不能为空'}), 400
        dup = Role.query.filter(Role.name == name, Role.id != role.id).first()
        if dup:
            return jsonify({'success': False, 'message': '角色名已存在'}), 400
        old_name = role.name
        role.name = name
        role.description = (data.get('description') or '').strip()
        db.session.commit()
        log_operation('编辑角色', f'管理员 {session["username"]} 将角色 {old_name} 修改为 {name}')
        return jsonify({'success': True})
    elif request.method == 'DELETE':
        data = request.json or {}
        if not data.get('id'):
            return jsonify({'success': False, 'message': '缺少角色ID'}), 400
        role = db.session.get(Role, data.get('id'))
        if not role:
            return jsonify({'success': False, 'message': '角色不存在'}), 404
        if role.name in ('admin', 'user'):
            return jsonify({'success': False, 'message': '内置角色不可删除'}), 400
        if role.users.count() > 0:
            return jsonify({'success': False, 'message': '该角色已分配给用户，请先取消分配'}), 400
        log_operation('删除角色', f'管理员 {session["username"]} 删除了角色: {role.name}')
        db.session.delete(role)
        db.session.commit()
        return jsonify({'success': True})


# ==================== 消息推送设置（多通道） ====================
@app.route('/wechat-settings')
@admin_required
def wechat_settings():
    materials = Material.query.all()
    return render_template('wechat_settings.html',
                           channels=wechat_notify.get_channels(),
                           channel_options=wechat_notify.CHANNELS,
                           channel_status=wechat_notify.channel_status(),
                           wecom=wechat_notify.get_wecom_config(),
                           email=wechat_notify.get_email_config(),
                           webhook_url=wechat_notify.get_webhook_url(),
                           enabled=wechat_notify.is_enabled(),
                           env_configured=wechat_notify.uses_env_config(),
                           pythonanywhere=wechat_notify.is_pythonanywhere(),
                           low_count=sum(1 for m in materials
                                         if 0 < (m.total_qty or 0) < wechat_notify.LOW_STOCK_THRESHOLD),
                           empty_count=sum(1 for m in materials
                                           if (m.total_qty or 0) <= 0))


@app.route('/api/wechat-settings', methods=['GET', 'POST'])
@admin_required
def api_wechat_settings():
    if request.method == 'GET':
        return jsonify({
            'channels': wechat_notify.get_channels(),
            'enabled': wechat_notify.is_enabled(),
            'env_configured': wechat_notify.uses_env_config(),
            'wecom': wechat_notify.get_wecom_config(),
            'email': wechat_notify.get_email_config(),
            'webhook_url': wechat_notify.get_webhook_url(),
            'channel_status': wechat_notify.channel_status()
        })
    data = request.json or {}
    webhook_url = (data.get('webhook_url') or '').strip()
    if webhook_url and not webhook_url.startswith(('http://', 'https://')):
        return jsonify({'success': False, 'message': 'Webhook 地址必须以 http:// 或 https:// 开头'})
    wechat_notify.set_channels(data.get('channels') or [])
    wechat_notify.set_setting('wechat_notify_enabled', '1' if data.get('enabled') else '0')
    for key in ('corpid', 'secret', 'agentid', 'touser', 'toparty'):
        wechat_notify.set_setting('wecom_' + key, (data.get(key) or '').strip())
    for key in ('transport', 'smtp_host', 'smtp_port', 'use_ssl', 'username', 'password',
                'sender_name', 'recipients', 'api_provider', 'api_key', 'from_email'):
        wechat_notify.set_setting('mail_' + key, (data.get(key) or '').strip())
    wechat_notify.set_setting('wechat_webhook_url', webhook_url)
    log_operation('推送设置', f'管理员 {session["username"]} 更新了消息推送配置')
    return jsonify({'success': True})


@app.route('/api/wechat-test', methods=['POST'])
@admin_required
def api_wechat_test():
    ok, message = wechat_notify.send_test()
    return jsonify({'success': ok, 'message': message})


@app.route('/api/email-diagnose', methods=['POST'])
@admin_required
def api_email_diagnose():
    """分步诊断邮件配置：网络 -> 加密握手 -> 登录，返回详细报告"""
    ok, message = wechat_notify.diagnose_email()
    return jsonify({'success': ok, 'message': message})


@app.route('/api/email-send', methods=['POST'])
@api_admin_required
def api_email_send():
    """管理员手动发送一封邮件（走当前配置的 SMTP 或 HTTPS API 通道）"""
    data = request.json or {}
    subject = (data.get('subject') or '').strip()
    content = (data.get('content') or '').strip()
    if not subject:
        return jsonify({'success': False, 'message': '请填写邮件主题'})
    if not content:
        return jsonify({'success': False, 'message': '请填写邮件内容'})
    if len(subject) > 200 or len(content) > 10000:
        return jsonify({'success': False, 'message': '主题或内容过长'})
    ok, message = wechat_notify.send_email(content, subject=subject)
    log_operation('发送邮件', '管理员 {} 手动发送邮件「{}」：{}'.format(
        session.get('username', ''), subject, '成功' if ok else message))
    return jsonify({'success': ok, 'message': message})


# ==================== 站内消息中心 ====================
@app.route('/notifications')
@login_required
def notifications():
    page = request.args.get('page', 1, type=int)
    per_page = 50
    try:
        query = Notification.query.order_by(Notification.created_at.desc())
        total = query.count()
        items = query.offset((page - 1) * per_page).limit(per_page).all()
    except Exception:
        # 表尚未建立时给出友好提示，而不是 500
        total, items = 0, []
        flash('消息表尚未初始化，请重启服务后再试', 'warning')
    cfg = notification_dispatch.get_outbound_config()
    return render_template('notifications.html',
                           notifications=items,
                           page=page,
                           total_pages=max(1, (total + per_page - 1) // per_page),
                           unread_count=wechat_notify.unread_count(),
                           dispatch_config=cfg,
                           pending_count=notification_dispatch.pending_count(),
                           dispatch_logs=notification_dispatch.get_dispatch_logs(30)
                           if session.get('role') == 'admin' else [])


@app.route('/api/notifications/unread-count')
@login_required
def api_notifications_unread_count():
    return jsonify({'count': wechat_notify.unread_count()})


@app.route('/api/notifications/read', methods=['POST'])
@login_required
def api_notifications_read():
    data = request.json or {}
    count = wechat_notify.mark_read(
        notification_id=data.get('id'),
        all_unread=bool(data.get('all'))
    )
    return jsonify({'success': True, 'count': count})


def _notification_form(data):
    """校验消息表单，返回 (字段字典, 错误信息)"""
    title = (data.get('title') or '').strip()
    content = (data.get('content') or '').strip()
    level = (data.get('level') or 'info').strip()
    if not title:
        return None, '标题不能为空'
    if len(title) > 200:
        return None, '标题不能超过 200 个字符'
    if not content:
        return None, '内容不能为空'
    if level not in ('info', 'low', 'empty'):
        return None, '消息级别不合法'
    return {'title': title, 'content': content, 'level': level}, None


@app.route('/api/notifications/<int:notification_id>', methods=['GET'])
@login_required
def api_notification_detail(notification_id):
    item = db.session.get(Notification, notification_id)
    if not item:
        return jsonify({'success': False, 'message': '消息不存在'}), 404
    return jsonify({
        'success': True,
        'id': item.id,
        'title': item.title or '',
        'content': item.content or '',
        'level': item.level or 'info',
        'is_read': bool(item.is_read)
    })


@app.route('/api/notifications/create', methods=['POST'])
@api_admin_required
def api_notification_create():
    """管理员手工发布站内消息"""
    fields, err = _notification_form(request.json or {})
    if err:
        return jsonify({'success': False, 'message': err}), 400
    data = request.json or {}
    is_read = bool(data.get('is_read'))
    item = Notification(
        title=fields['title'], content=fields['content'], level=fields['level'],
        is_read=is_read, read_at=now_cn() if is_read else None,
        created_by=session['user_id'], created_at=now_cn(),
        dispatch_status='pending'
    )
    try:
        db.session.add(item)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': '发布失败：{}'.format(e)}), 500
    log_operation('发布站内消息', '管理员 {} 发布了消息「{}」'.format(session.get('username', ''), item.title))
    # 可选：新建消息后立即按配置自动外发（OUTBOUND_AUTO_DISPATCH=1 或后台开关）
    dispatch_result = None
    if notification_dispatch.get_outbound_config()['auto_dispatch']:
        dispatch_result = notification_dispatch.dispatch_notification(
            item, operator=session.get('username', 'admin'))
    return jsonify({'success': True, 'id': item.id, 'dispatch': dispatch_result})


@app.route('/api/notifications/update', methods=['POST'])
@api_admin_required
def api_notification_update():
    """管理员修改站内消息（标题 / 内容 / 级别 / 已读状态）"""
    data = request.json or {}
    try:
        notification_id = int(data.get('id'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '缺少消息 ID'}), 400
    item = db.session.get(Notification, notification_id)
    if not item:
        return jsonify({'success': False, 'message': '消息不存在'}), 404
    fields, err = _notification_form(data)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    old_title = item.title
    item.title = fields['title']
    item.content = fields['content']
    item.level = fields['level']
    if 'is_read' in data:
        item.is_read = bool(data.get('is_read'))
        item.read_at = now_cn() if item.is_read else None
    if item.dispatch_status == 'failed':
        # 修改失败消息后重新进入待外发队列
        item.dispatch_status = 'pending'
        item.last_dispatch_error = None
    item.updated_by = session['user_id']
    item.updated_at = now_cn()
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': '修改失败：{}'.format(e)}), 500
    log_operation('修改站内消息', '管理员 {} 修改了消息 #{}「{}」'.format(
        session.get('username', ''), notification_id, old_title))
    return jsonify({'success': True})


@app.route('/api/notifications/delete', methods=['POST'])
@api_admin_required
def api_notification_delete():
    """管理员删除站内消息：支持单条 id、多条 ids 或全部 all"""
    data = request.json or {}
    raw_ids = data.get('ids') or ([data['id']] if data.get('id') is not None else [])
    if not isinstance(raw_ids, list):
        return jsonify({'success': False, 'message': '参数格式错误'}), 400
    try:
        ids = {int(i) for i in raw_ids if i is not None}
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '消息 ID 格式错误'}), 400
    if data.get('all'):
        query = Notification.query
    elif ids:
        query = Notification.query.filter(Notification.id.in_(ids))
    else:
        return jsonify({'success': False, 'message': '请选择要删除的消息'}), 400
    items = query.all()
    if not items:
        return jsonify({'success': False, 'message': '消息不存在'}), 404
    titles = '、'.join(item.title or '' for item in items[:10])
    try:
        for item in items:
            db.session.delete(item)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': '删除失败：{}'.format(e)}), 500
    log_operation('删除站内消息', '管理员 {} 删除了 {} 条消息：{}'.format(
        session.get('username', ''), len(items), titles))
    return jsonify({'success': True, 'count': len(items)})


# ==================== 消息中心外发（选择/触发待发、记录结果与失败原因） ====================
@app.route('/api/notifications/dispatch-settings', methods=['GET', 'POST'])
@api_admin_required
def api_notification_dispatch_settings():
    """读取/保存消息外发配置；密钥类信息只返回是否已配置，不回显明文"""
    if request.method == 'GET':
        cfg = notification_dispatch.get_outbound_config()
        return jsonify({
            'success': True,
            'enabled': cfg['enabled'],
            'auto_dispatch': cfg['auto_dispatch'],
            'channels': cfg['channels'],
            'channel_options': [{'key': k, 'label': v} for k, v in cfg['channel_options']],
            'channel_status': cfg['channel_status'],
            'webhook_url': cfg['webhook_url_masked'],
            'webhook_secret_configured': cfg['webhook_secret_configured'],
            'uses_env_config': cfg['uses_env_config'],
            'pending_count': notification_dispatch.pending_count(),
        })
    ok, message = notification_dispatch.save_outbound_settings(request.json or {})
    log_operation('消息外发设置', '管理员 {} 更新了消息外发配置：{}'.format(
        session.get('username', ''), '成功' if ok else message))
    return jsonify({'success': ok, 'message': message}), (200 if ok else 400)


@app.route('/api/notifications/pending')
@api_admin_required
def api_notifications_pending():
    """查看待外发消息列表"""
    limit = min(max(request.args.get('limit', 50, type=int) or 50, 1), 200)
    items = Notification.query.filter(
        Notification.dispatch_status.in_(notification_dispatch.PENDING_STATUSES)
    ).order_by(Notification.created_at.asc()).limit(limit).all()
    return jsonify({
        'success': True,
        'count': notification_dispatch.pending_count(),
        'items': [{
            'id': i.id, 'title': i.title or '', 'content': i.content or '',
            'level': i.level or 'info', 'dispatch_status': i.dispatch_status or 'none',
            'last_dispatch_error': i.last_dispatch_error or '',
            'created_at': i.created_at.strftime('%Y-%m-%d %H:%M:%S') if i.created_at else '',
        } for i in items],
    })


@app.route('/api/notifications/dispatch', methods=['POST'])
@api_admin_required
def api_notifications_dispatch():
    """管理员手动外发：ids 选择指定消息，或 all_pending=true 触发全部待发消息"""
    data = request.json or {}
    channels = data.get('channels') or None
    if channels is not None:
        if not isinstance(channels, list):
            return jsonify({'success': False, 'message': 'channels 参数必须是数组'}), 400
        bad = [c for c in channels if c not in notification_dispatch.VALID_OUTBOUND_CHANNELS]
        if bad:
            return jsonify({'success': False, 'message': '不支持的外发通道：{}'.format(', '.join(bad))}), 400
    try:
        limit = int(data.get('limit') or 100)
    except (TypeError, ValueError):
        limit = 100
    result = notification_dispatch.dispatch_messages(
        ids=data.get('ids'),
        all_pending=bool(data.get('all_pending')),
        limit=limit,
        channels=channels,
        force=bool(data.get('force')),
        operator=session.get('username', 'admin'),
        recipients_override=(data.get('recipients_override') or '').strip() or None,
    )
    if not result.get('success'):
        return jsonify(result), 400
    log_operation('消息中心外发', '管理员 {} 触发外发 {} 条：成功 {} / 部分 {} / 失败 {} / 跳过 {}'.format(
        session.get('username', ''), result.get('total', 0), result.get('sent', 0),
        result.get('partial', 0), result.get('failed', 0), result.get('skipped', 0)))
    return jsonify(result)


@app.route('/api/notifications/dispatch-logs')
@api_admin_required
def api_notifications_dispatch_logs():
    """查看外发结果及失败原因（收件人/URL 已脱敏）"""
    limit = min(max(request.args.get('limit', 50, type=int) or 50, 1), 200)
    return jsonify({'success': True, 'logs': notification_dispatch.get_dispatch_logs(limit)})


@app.route('/api/cron/dispatch-notifications', methods=['POST', 'GET'])
def api_cron_dispatch_notifications():
    """定时触发待发消息外发：与每日备份共用 CRON_SECRET Bearer 鉴权"""
    import hmac
    secret = (os.environ.get('CRON_SECRET') or '').strip()
    if not secret:
        return jsonify({'success': False, 'message': '未配置 CRON_SECRET，定时外发已禁用'}), 503
    auth_header = request.headers.get('Authorization', '')
    provided = auth_header[7:].strip() if auth_header.lower().startswith('bearer ') else ''
    provided = provided or request.headers.get('X-Cron-Secret', '')
    if not hmac.compare_digest(provided, secret):
        return jsonify({'success': False, 'message': '定时触发鉴权失败'}), 403
    result = notification_dispatch.dispatch_messages(all_pending=True, limit=100, operator='cron')
    log_operation('定时消息外发', '定时任务触发待发消息外发：{} 条'.format(result.get('total', 0)))
    return jsonify(result)


@app.route('/assign-role/<int:user_id>', methods=['GET', 'POST'])
@admin_required
def assign_role(user_id):
    user = db.session.get(User, user_id)
    if not user:
        flash('用户不存在', 'danger')
        return redirect(url_for('user_manage'))
    if request.method == 'POST':
        role_ids = request.form.getlist('roles')
        user.roles = []
        for role_id in role_ids:
            role = db.session.get(Role, role_id)
            if role:
                user.roles.append(role)
        db.session.commit()
        log_operation('分配角色', f'管理员 {session["username"]} 为用户 {user.username} 分配了角色: {role_ids}')
        flash('角色分配成功', 'success')
        return redirect(url_for('user_manage'))
    roles = Role.query.all()
    user_role_ids = [role.id for role in user.roles]
    return render_template('assign_role.html', user=user, roles=roles, user_role_ids=user_role_ids)

@app.route('/log-view')
@admin_required
@permission_required('log_view')
def log_view():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    per_page = min(max(per_page, 10), 200)
    material_code = request.args.get('material_code', '')
    query = OperationLog.query
    if material_code:
        query = query.filter(OperationLog.details.contains(material_code))
    # 二级排序：同一时间写入的日志按 id 倒序，保证最新一条排在最前
    logs = query.order_by(OperationLog.created_at.desc(), OperationLog.id.desc()) \
               .paginate(page=page, per_page=per_page, error_out=False)
    return render_template('log_view.html', logs=logs, per_page=per_page)

# 盘点功能
@app.route('/inventory-check')
@login_required
@permission_required('inventory_check')
def inventory_check_page():
    return render_template('inventory_check.html')

@app.route('/api/inventory-check/create', methods=['POST'])
@login_required
@permission_required('inventory_check')
def create_inventory_check():
    try:
        data = request.json
        check_type = data.get('check_type')
        if check_type not in ['full', 'spot']:
            return jsonify({'success': False, 'message': '盘点类型错误'})
        check_no = generate_check_no()
        new_check = InventoryCheck(
            check_no=check_no,
            check_type=check_type,
            status='draft',
            created_by=session['user_id']
        )
        db.session.add(new_check)
        db.session.commit()
        items = []
        if check_type == 'full':
            materials = Material.query.filter(Material.total_qty > 0).all()
            if not materials:
                db.session.delete(new_check)
                db.session.commit()
                return jsonify({'success': False, 'message': '没有需要盘点的物料（所有物料库存为0）'})
            for m in materials:
                items.append(InventoryCheckItem(
                    check_id=new_check.id,
                    material_code=m.material_code,
                    material_name=m.name,
                    specification=m.specification,
                    unit=m.unit,
                    system_qty=m.total_qty,
                    status='pending'
                ))
        else:
            today = today_cn()
            active_materials = db.session.query(Transaction.material_code).filter(
                db.func.date(Transaction.transaction_date) == today
            ).distinct().all()
            active_codes = [row[0] for row in active_materials]
            all_materials = Material.query.filter(Material.total_qty > 0).all()
            all_codes = [m.material_code for m in all_materials]
            inactive_codes = [code for code in all_codes if code not in active_codes]
            random_inactive = random.sample(inactive_codes, min(10, len(inactive_codes)))
            selected_codes = list(set(active_codes + random_inactive))
            if not selected_codes:
                db.session.delete(new_check)
                db.session.commit()
                return jsonify({'success': False, 'message': '没有符合条件的盘点物料'})
            for code in selected_codes:
                material = Material.query.filter_by(material_code=code).first()
                if material:
                    items.append(InventoryCheckItem(
                        check_id=new_check.id,
                        material_code=material.material_code,
                        material_name=material.name,
                        specification=material.specification,
                        unit=material.unit,
                        system_qty=material.total_qty,
                        status='pending'
                    ))
        if not items:
            db.session.delete(new_check)
            db.session.commit()
            return jsonify({'success': False, 'message': '未能生成盘点明细，请检查物料数据'})
        db.session.add_all(items)
        db.session.commit()
        log_operation('创建盘点单', f'盘点单号:{check_no}, 类型:{check_type}, 明细数量:{len(items)}')
        return jsonify({'success': True, 'check_no': check_no, 'check_id': new_check.id})
    except Exception as e:
        db.session.rollback()
        log_operation('创建盘点单失败', str(e))
        return jsonify({'success': False, 'message': f'创建失败: {str(e)}'})

@app.route('/api/inventory-check/list')
@login_required
@permission_required('inventory_check')
def inventory_check_list():
    checks = InventoryCheck.query.order_by(InventoryCheck.created_at.desc()).all()
    data = [{
        'id': c.id,
        'check_no': c.check_no,
        'check_type': c.check_type,
        'status': c.status,
        'created_at': c.created_at.strftime('%Y-%m-%d %H:%M:%S'),
        'total_items': InventoryCheckItem.query.filter_by(check_id=c.id).count(),
        'completed_items': InventoryCheckItem.query.filter_by(check_id=c.id, status='counted').count()
    } for c in checks]
    return jsonify(data)

@app.route('/api/inventory-check/detail/<int:check_id>')
@login_required
@permission_required('inventory_check')
def inventory_check_detail(check_id):
    check = db.session.get(InventoryCheck, check_id)
    if not check:
        return jsonify({'success': False, 'message': '盘点单不存在'})
    items = InventoryCheckItem.query.filter_by(check_id=check_id).order_by(InventoryCheckItem.id).all()
    items_data = [{
        'id': item.id,
        'material_code': item.material_code,
        'material_name': item.material_name,
        'specification': item.specification,
        'unit': item.unit,
        'system_qty': item.system_qty,
        'counted_qty': item.counted_qty,
        'diff_qty': item.diff_qty,
        'location': item.location,
        'status': item.status,
        'remark': item.remark
    } for item in items]
    return jsonify({
        'success': True,
        'check': {
            'id': check.id,
            'check_no': check.check_no,
            'check_type': check.check_type,
            'status': check.status
        },
        'items': items_data
    })

@app.route('/api/inventory-check/count', methods=['POST'])
@login_required
@permission_required('inventory_check')
def inventory_check_count():
    try:
        data = request.json
        check_id = data.get('check_id')
        material_code = data.get('material_code')
        counted_qty = float(data.get('counted_qty', 0))
        location = data.get('location', '')
        remark = data.get('remark', '')
        item = InventoryCheckItem.query.filter_by(check_id=check_id, material_code=material_code).first()
        if not item:
            return jsonify({'success': False, 'message': '该物料不在盘点清单中'})
        if item.status == 'counted':
            return jsonify({'success': False, 'message': '该物料已盘点过'})
        item.counted_qty = counted_qty
        item.diff_qty = counted_qty - item.system_qty
        item.location = location
        item.status = 'counted'
        item.counted_at = now_cn()
        item.counted_by = session['user_id']
        item.remark = remark
        db.session.commit()
        log_operation('盘点录入', f'盘点单:{item.check_id}, 物料:{material_code}, 账面:{item.system_qty}, 实盘:{counted_qty}, 差异:{item.diff_qty}')
        check = db.session.get(InventoryCheck, check_id)
        total_items = InventoryCheckItem.query.filter_by(check_id=check_id).count()
        counted_items = InventoryCheckItem.query.filter_by(check_id=check_id, status='counted').count()
        if total_items == counted_items and check.status == 'draft':
            check.status = 'completed'
            check.completed_at = now_cn()
            db.session.commit()
            log_operation('完成盘点', f'盘点单:{check.check_no} 已全部完成')
        return jsonify({'success': True, 'diff_qty': item.diff_qty})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'盘点失败: {str(e)}'})

@app.route('/api/inventory-check/update', methods=['POST'])
@login_required
@permission_required('inventory_check')
def inventory_check_update():
    try:
        data = request.json
        item_id = data.get('item_id')
        counted_qty = float(data.get('counted_qty', 0))
        location = data.get('location', '')
        remark = data.get('remark', '')
        item = db.session.get(InventoryCheckItem, item_id)
        if not item:
            return jsonify({'success': False, 'message': '盘点项不存在'})
        old_qty = item.counted_qty
        item.counted_qty = counted_qty
        item.diff_qty = counted_qty - item.system_qty
        item.location = location
        item.remark = remark
        item.counted_at = now_cn()
        item.counted_by = session['user_id']
        db.session.commit()
        log_operation('修改盘点数据', f'盘点项ID:{item_id}, 原实盘:{old_qty}, 新实盘:{counted_qty}')
        return jsonify({'success': True, 'diff_qty': item.diff_qty})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'修改失败: {str(e)}'})

@app.route('/api/inventory-check/complete', methods=['POST'])
@login_required
@permission_required('inventory_check')
def complete_inventory_check():
    try:
        data = request.json
        check_id = data.get('check_id')
        check = db.session.get(InventoryCheck, check_id)
        if not check:
            return jsonify({'success': False, 'message': '盘点单不存在'})
        if check.status == 'completed':
            return jsonify({'success': False, 'message': '盘点单已完成'})
        check.status = 'completed'
        check.completed_at = now_cn()
        db.session.commit()
        log_operation('强制完成盘点', f'盘点单号:{check.check_no}, 由管理员强制结束')
        return jsonify({'success': True, 'message': '盘点已结束'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

@app.route('/label/material')
@login_required
def material_label_page():
    materials = Material.query.order_by(Material.material_code).all()
    return render_template('material_label_a.html', materials=materials)

@app.route('/label/location')
@login_required
def location_label_page():
    locations = db.session.query(Transaction.storage_location).filter(
        Transaction.storage_location != '',
        Transaction.storage_location.isnot(None)
    ).distinct().all()
    location_list = sorted(set([loc[0] for loc in locations if loc[0]]))
    if not location_list:
        location_list = ['A01', 'A02', 'B01', 'B02']
    return render_template('location_label_a.html', locations=location_list)

@app.route('/api/print-material-labels', methods=['POST'])
@login_required
def print_material_labels():
    data = request.get_json()
    material_codes = data.get('material_codes', [])
    if not material_codes:
        return jsonify({'error': '请选择物料'}), 400
    materials = Material.query.filter(Material.material_code.in_(material_codes)).all()
    materials.sort(key=lambda x: material_codes.index(x.material_code))
    html = render_template('print_labels.html', items=materials, label_type='material')
    return html, 200, {'Content-Type': 'text/html'}

@app.route('/api/print-location-labels', methods=['POST'])
@login_required
def print_location_labels():
    data = request.get_json()
    locations = data.get('locations', [])
    if not locations:
        return jsonify({'error': '请选择库位'}), 400
    html = render_template('print_labels.html', items=locations, label_type='location')
    return html, 200, {'Content-Type': 'text/html'}

@app.route('/transfer')
@login_required
@permission_required('transfer')
def transfer_page():
    return render_template('transfer.html')

@app.route('/api/transfer/query/<material_code>')
@login_required
@permission_required('transfer')
def query_material_locations(material_code):
    location_stats = db.session.query(
        Transaction.material_code,
        Transaction.storage_location,
        func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
        func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
    ).filter(
        Transaction.material_code == material_code,
        Transaction.storage_location != '',
        Transaction.storage_location.isnot(None)
    ).group_by(Transaction.storage_location).all()
    location_map = {}
    for stat in location_stats:
        net = (stat.in_qty or 0) - (stat.out_qty or 0)
        if net > 0:
            location_map[stat.storage_location] = int(net)
     
    material = Material.query.filter_by(material_code=material_code).first()
    if not material:
        return jsonify({'success': False, 'message': '物料编码不存在'})
    locations = [{'name': loc, 'net': qty} for loc, qty in location_map.items()]
    locations.sort(key=lambda x: x['name'])
    return jsonify({
        'success': True,
        'material': {
            'code': material.material_code,
            'name': material.name,
            'specification': material.specification,
            'unit': material.unit,
            'preset_location': material.location or ''
        },
        'locations': locations
    })

@app.route('/api/check-stock')
@login_required
def check_stock():
    material_code = request.args.get('material_code', '')
    storage_location = request.args.get('storage_location', '')
    if not material_code or not storage_location:
        return jsonify({'success': False, 'net_qty': 0, 'message': '参数不完整'})
    
    result = db.session.query(
        func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
        func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')

    ).filter(
        Transaction.material_code == material_code,
        Transaction.storage_location == storage_location
    ).first()
    
    net = (result.in_qty or 0) - (result.out_qty or 0)
    return jsonify({'success': True, 'net_qty': int(net)})

@app.route('/api/transfer/execute', methods=['POST'])
@login_required
@permission_required('transfer')
def execute_transfer():
    try:
        data = request.json
        transfer_type = data.get('transfer_type', 'location')
        material_code = data.get('material_code')
        from_location = data.get('from_location', '').strip()
        to_location = data.get('to_location', '').strip()
        from_workshop = data.get('from_workshop', '').strip()
        to_workshop = data.get('to_workshop', '').strip()
        quantity = float(data.get('quantity', 0))
        remark = data.get('remark', '')
        if not material_code or quantity <= 0:
            return jsonify({'success': False, 'message': '参数不完整'})
        material = Material.query.filter_by(material_code=material_code).first()
        if not material:
            return jsonify({'success': False, 'message': '物料不存在'})
        transfer_no = f"MOVE{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"
        if transfer_type == 'workshop':
            if not from_workshop or not to_workshop:
                return jsonify({'success': False, 'message': '请选择源车间和目标车间'})
            if from_workshop == to_workshop:
                return jsonify({'success': False, 'message': '源车间和目标车间不能相同'})
            wksp_attr = {
                '生箔一车间': 'sf1_qty',
                '生箔二车间': 'sf2_qty',
                '分切一车间': 'fq1_qty',
                '分切二车间': 'fq2_qty'
            }
            if from_workshop not in wksp_attr or to_workshop not in wksp_attr:
                return jsonify({'success': False, 'message': '无效的车间名称'})
            from_attr = wksp_attr[from_workshop]
            current = getattr(material, from_attr)
            if current < quantity:
                return jsonify({'success': False, 'message': f'{from_workshop}库存不足，当前库存: {current}'})
            setattr(material, wksp_attr[from_workshop], current - quantity)
            setattr(material, wksp_attr[to_workshop], getattr(material, wksp_attr[to_workshop]) + quantity)
            out_trans = Transaction(
                transaction_no=transfer_no,
                material_code=material_code,
                type='out',
                category='车间调拨',
                quantity=quantity,
                location=from_workshop,
                storage_location='',
                user_id=session['user_id'],
                remark=f'车间调拨至{to_workshop}，{remark}'
            )
            in_trans = Transaction(
                transaction_no=transfer_no,
                material_code=material_code,
                type='in',
                category='车间调拨',
                quantity=quantity,
                location=to_workshop,
                storage_location='',
                user_id=session['user_id'],
                remark=f'车间调拨自{from_workshop}，{remark}'
            )
            db.session.add(out_trans)
            db.session.add(in_trans)
            db.session.commit()
            log_operation('车间调拨', f'物料:{material_code}, 数量:{quantity}, 从{from_workshop}调拨至{to_workshop}, 单号:{transfer_no}')
            return jsonify({'success': True, 'message': '车间调拨成功', 'transfer_no': transfer_no})
        else:
            if from_location and from_location != to_location:
                from_qty = db.session.query(
                    # func.sum(Transaction.quantity).filter(Transaction.type == 'in').label('in_qty'),
                    # func.sum(Transaction.quantity).filter(Transaction.type == 'out').label('out_qty')
                    func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
                    func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
                ).filter(
                    Transaction.material_code == material_code,
                    Transaction.storage_location == from_location
                ).first()
                current_qty = (from_qty.in_qty or 0) - (from_qty.out_qty or 0)
                if current_qty < quantity:
                    return jsonify({'success': False, 'message': f'移出库位 {from_location} 库存不足，当前库存: {current_qty}'})
            transfer_no = f"MOVE{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"
            if from_location:
                out_trans = Transaction(
                    transaction_no=transfer_no,
                    material_code=material_code,
                    type='out',
                    category='移库出库',
                    quantity=quantity,
                    location='',
                    storage_location=from_location,
                    user_id=session['user_id'],
                    remark=f'移库至{to_location}，{remark}'
                )
                db.session.add(out_trans)
            in_trans = Transaction(
                transaction_no=transfer_no,
                material_code=material_code,
                type='in',
                category='移库入库',
                quantity=quantity,
                location='',
                storage_location=to_location,
                user_id=session['user_id'],
                remark=f'自{from_location if from_location else "外部"}移入，{remark}'
            )
            db.session.add(in_trans)
            if material.location:
                material.location = None
                db.session.add(material)
            db.session.commit()
            log_operation('移库', f'物料:{material_code}, 数量:{quantity}, 从{from_location if from_location else "外部"}移至{to_location}, 单号:{transfer_no}')
            return jsonify({'success': True, 'message': '移库成功，预设库位已清除', 'transfer_no': transfer_no})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'移库失败: {str(e)}'})

@app.route('/api/location-map')
@login_required
def location_map():
    stats = db.session.query(
        Transaction.material_code,
        Transaction.storage_location,
        func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
        func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
    ).filter(
        Transaction.storage_location != '',
        Transaction.storage_location.isnot(None)
    ).group_by(Transaction.material_code, Transaction.storage_location).all()
    materials = {m.material_code: {'name': m.name, 'spec': m.specification} for m in Material.query.all()}
    groups = {}
    for s in stats:
        net = (s.in_qty or 0) - (s.out_qty or 0)
        if net <= 0:
            continue
        loc = s.storage_location
        parts = loc.split('-')
        if len(parts) >= 3 and parts[0].isalpha() and parts[1].isdigit():
            group_key = f"{parts[0]}-{parts[1]}"
        elif len(parts) == 2 and parts[0].isalpha() and parts[1].isdigit():
            group_key = loc
        else:
            group_key = loc[0] if loc else '其他'
        item = {
            'material_code': s.material_code,
            'material_name': materials.get(s.material_code, {}).get('name', '未知'),
            'spec': materials.get(s.material_code, {}).get('spec', ''),
            'location': loc,
            'quantity': net
        }
        groups.setdefault(group_key, []).append(item)
    for key in groups:
        groups[key].sort(key=lambda x: x['location'])
    result = [{'major': k, 'items': v} for k, v in sorted(groups.items())]
    return jsonify(result)

@app.route('/api/location-list')
@login_required
def location_list():
    locations = db.session.query(Transaction.storage_location).filter(
        Transaction.storage_location != '',
        Transaction.storage_location.isnot(None)
    ).distinct().all()
    location_names = sorted([loc[0] for loc in locations])
    return jsonify(location_names)

@app.route('/api/location/stock/<material_code>/<storage_location>')
@login_required
def location_stock(material_code, storage_location):
    result = db.session.query(
        func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
        func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
    ).filter(
        Transaction.material_code == material_code,
        Transaction.storage_location == storage_location
    ).first()
    net = (result.in_qty or 0) - (result.out_qty or 0)
    return jsonify({'success': True, 'net_qty': int(net)})

@app.route('/api/transfer/list')
@login_required
@permission_required('transfer')
def transfer_records():
    trans = Transaction.query.filter(
        or_(
            Transaction.category.in_(['移库出库', '移库入库']),
            Transaction.category == '车间调拨'
        )
    ).order_by(Transaction.transaction_date.desc()).all()
    groups = {}
    for t in trans:
        tn = t.transaction_no
        if tn not in groups:
            groups[tn] = {'out': None, 'in': None, 'material_code': t.material_code, 'date': t.transaction_date}
        if t.category == '移库出库' or (t.category == '车间调拨' and t.type == 'out'):
            groups[tn]['out'] = t
        elif t.category == '移库入库' or (t.category == '车间调拨' and t.type == 'in'):
            groups[tn]['in'] = t
    records = []
    for tn, g in groups.items():
        if not g['in']:
            continue
        in_t = g['in']
        out_t = g['out']
        mat = Material.query.filter_by(material_code=in_t.material_code).first()
        if not mat:
            continue
        if in_t.category == '车间调拨':
            category = 'workshop'
            from_loc = out_t.location if out_t else ''
            to_loc = in_t.location
            qty = in_t.quantity
        else:
            category = 'location'
            from_loc = out_t.storage_location if out_t else ''
            to_loc = in_t.storage_location
            qty = in_t.quantity
        records.append({
            'transfer_no': tn,
            'material_code': in_t.material_code,
            'material_name': mat.name,
            'category': category,
            'from_location': from_loc or '',
            'to_location': to_loc or '',
            'quantity': qty,
            'date': in_t.transaction_date.strftime('%Y-%m-%d %H:%M:%S'),
            'username': db.session.get(User, in_t.user_id).username if in_t.user_id else '',
            'remark': in_t.remark or ''
        })
    return jsonify(records)

@app.route('/api/transfer/delete', methods=['POST'])
@login_required
@permission_required('transfer')
def delete_transfer_record():
    try:
        data = request.json
        transfer_no = data.get('transfer_no')
        if not transfer_no:
            return jsonify({'success': False, 'message': '移库单号不能为空'})
        out_trans = Transaction.query.filter_by(transaction_no=transfer_no, category='移库出库').first()
        in_trans = Transaction.query.filter_by(transaction_no=transfer_no, category='移库入库').first()
        if not out_trans or not in_trans:
            return jsonify({'success': False, 'message': '未找到完整的移库记录'})
        reverse_no = f"REV{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"
        reverse_out = Transaction(
            transaction_no=reverse_no,
            material_code=out_trans.material_code,
            type='out',
            category='移库撤销',
            quantity=out_trans.quantity,
            location='',
            storage_location=in_trans.storage_location,
            user_id=session['user_id'],
            remark=f'撤销移库单号{transfer_no}，恢复库存'
        )
        reverse_in = Transaction(
            transaction_no=reverse_no,
            material_code=out_trans.material_code,
            type='in',
            category='移库撤销',
            quantity=out_trans.quantity,
            location='',
            storage_location=out_trans.storage_location,
            user_id=session['user_id'],
            remark=f'撤销移库单号{transfer_no}，恢复库存'
        )
        db.session.add(reverse_out)
        db.session.add(reverse_in)
        db.session.delete(out_trans)
        db.session.delete(in_trans)
        db.session.commit()
        log_operation('删除移库记录', f'移库单号:{transfer_no}, 物料:{out_trans.material_code}, 数量:{out_trans.quantity}')
        return jsonify({'success': True, 'message': '移库记录已删除，库存已恢复'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'删除失败: {str(e)}'})

@app.route('/api/transfer/modify', methods=['POST'])
@login_required
@permission_required('transfer')
def modify_transfer_record():
    try:
        data = request.json
        old_transfer_no = data.get('old_transfer_no')
        new_from_location = data.get('from_location')
        new_to_location = data.get('to_location')
        new_quantity = float(data.get('quantity', 0))
        new_remark = data.get('remark', '')
        if not all([old_transfer_no, new_from_location, new_to_location, new_quantity]):
            return jsonify({'success': False, 'message': '参数不完整'})
        if new_quantity <= 0:
            return jsonify({'success': False, 'message': '数量必须大于0'})
        out_trans = Transaction.query.filter_by(transaction_no=old_transfer_no, category='移库出库').first()
        in_trans = Transaction.query.filter_by(transaction_no=old_transfer_no, category='移库入库').first()
        if not out_trans or not in_trans:
            return jsonify({'success': False, 'message': '未找到完整的移库记录'})
        reverse_no = f"REV{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"
        reverse_out = Transaction(
            transaction_no=reverse_no,
            material_code=out_trans.material_code,
            type='out',
            category='移库撤销',
            quantity=out_trans.quantity,
            location='',
            storage_location=in_trans.storage_location,
            user_id=session['user_id'],
            remark=f'修改移库单号{old_transfer_no}，撤销原移库'
        )
        reverse_in = Transaction(
            transaction_no=reverse_no,
            material_code=out_trans.material_code,
            type='in',
            category='移库撤销',
            quantity=out_trans.quantity,
            location='',
            storage_location=out_trans.storage_location,
            user_id=session['user_id'],
            remark=f'修改移库单号{old_transfer_no}，撤销原移库'
        )
        db.session.add(reverse_out)
        db.session.add(reverse_in)
        db.session.delete(out_trans)
        db.session.delete(in_trans)
        db.session.commit()
        new_transfer_no = f"MOVE{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"
        if new_from_location and new_from_location != new_to_location:
            from_qty = db.session.query(
                # func.sum(Transaction.quantity).filter(Transaction.type == 'in').label('in_qty'),
                # func.sum(Transaction.quantity).filter(Transaction.type == 'out').label('out_qty')
                func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
                func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
                
            ).filter(
                Transaction.material_code == out_trans.material_code,
                Transaction.storage_location == new_from_location
            ).first()
            current_qty = (from_qty.in_qty or 0) - (from_qty.out_qty or 0)
            if current_qty < new_quantity:
                raise Exception(f'移出库位 {new_from_location} 库存不足，当前库存: {current_qty}')
        if new_from_location:
            new_out = Transaction(
                transaction_no=new_transfer_no,
                material_code=out_trans.material_code,
                type='out',
                category='移库出库',
                quantity=new_quantity,
                location='',
                storage_location=new_from_location,
                user_id=session['user_id'],
                remark=f'修改后移库至{new_to_location}，{new_remark}'
            )
            db.session.add(new_out)
        new_in = Transaction(
            transaction_no=new_transfer_no,
            material_code=out_trans.material_code,
            type='in',
            category='移库入库',
            quantity=new_quantity,
            location='',
            storage_location=new_to_location,
            user_id=session['user_id'],
            remark=f'修改后自{new_from_location if new_from_location else "外部"}移入，{new_remark}'
        )
        db.session.add(new_in)
        db.session.commit()
        log_operation('修改移库记录', f'原单号:{old_transfer_no}, 新单号:{new_transfer_no}, 物料:{out_trans.material_code}, 数量:{new_quantity}')
        return jsonify({'success': True, 'message': '修改成功', 'new_transfer_no': new_transfer_no})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'修改失败: {str(e)}'})

@app.route('/api/log/<int:log_id>', methods=['DELETE'])
@admin_required
def delete_log(log_id):
    log = db.session.get(OperationLog, log_id)
    if not log:
        return jsonify({'success': False, 'message': '日志不存在'})
    try:
        if not reverse_operation(log):
            return jsonify({'success': False, 'message': '无法逆向该操作，请手动处理'})
        db.session.delete(log)
        db.session.commit()
        return jsonify({'success': True, 'message': '日志已删除，相关数据已回滚'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'回滚失败: {str(e)}'})

@app.route('/api/debug/inventory')
@login_required
def debug_inventory():
    materials = Material.query.all()
    return jsonify([{
        'code': m.material_code,
        'name': m.name,
        'total_qty': m.total_qty
    } for m in materials])

def reverse_operation(log):
    """回滚操作：恢复库存并删除原始交易记录（不新增回滚交易）"""
    action = log.action
    details = log.details

    # 从日志详情中提取交易单号（支持多种格式）
    def extract_transaction_no(detail_str):
        # 匹配 "单号:xxx" 或 "单号：xxx"
        match = re.search(r'单号[:\：]\s*([A-Za-z0-9]+)', detail_str)
        if match:
            return match.group(1)
        # 匹配 "单号:XXX" （无冒号后空格）
        match = re.search(r'单号:(\S+)', detail_str)
        if match:
            return match.group(1)
        return None

    # 根据单号删除所有相关 Transaction 记录
    def delete_transactions_by_no(trans_no):
        if not trans_no:
            return False
        trans_list = Transaction.query.filter_by(transaction_no=trans_no).all()
        for t in trans_list:
            db.session.delete(t)
        return len(trans_list) > 0

    try:
        # ==================== 入库 ====================
        if action == '入库':
            match = re.search(r'物料编码:([^,]+), 数量:([\d\.]+), 车间:([^,]+), 库位:([^,]*), 单号:(\S+)', details)
            if match:
                material_code, qty_str, location, storage_loc, t_no = match.groups()
                qty = float(qty_str)
                material = Material.query.filter_by(material_code=material_code).first()
                if material:
                    if location == '生箔一车间':
                        material.sf1_qty -= qty
                    elif location == '生箔二车间':
                        material.sf2_qty -= qty
                    elif location == '分切一车间':
                        material.fq1_qty -= qty
                    elif location == '分切二车间':
                        material.fq2_qty -= qty
                    material.total_qty -= qty
                    material.available_qty -= qty
                    delete_transactions_by_no(t_no)
                    return True
            return False

        # ==================== 出库 ====================
        if action == '出库':
            match = re.search(r'物料:([^,]+), 数量:([\d\.]+), 车间:([^,]+), 库位:([^,]*), 单号:(\S+)', details)
            if match:
                material_code, qty_str, location, storage_loc, t_no = match.groups()
                qty = float(qty_str)
                material = Material.query.filter_by(material_code=material_code).first()
                if material:
                    if location == '生箔一车间':
                        material.sf1_qty += qty
                    elif location == '生箔二车间':
                        material.sf2_qty += qty
                    elif location == '分切一车间':
                        material.fq1_qty += qty
                    elif location == '分切二车间':
                        material.fq2_qty += qty
                    material.total_qty += qty
                    material.available_qty += qty
                    delete_transactions_by_no(t_no)
                    return True
            return False

        # ==================== 不良出库 ====================
        if action == '不良出库':
            match = re.search(r'物料:\s*([^,]+),\s*数量:\s*([\d\.]+),\s*类别:不良出库,\s*库位:([^,]*),\s*单号:(\S+)', details)
            if match:
                material_code, qty_str, storage_loc, t_no = match.groups()
                qty = float(qty_str)
                material = Material.query.filter_by(material_code=material_code).first()
                if material:
                    material.defective_qty += qty
                    material.total_qty += qty
                    material.available_qty += qty
                    delete_transactions_by_no(t_no)
                    return True
            return False

        # ==================== 良品转不良 ====================
        if action == '良品转不良':
            match = re.search(r'物料:([^,]+), 数量:([\d\.]+), 车间:([^,]*), 原因:([^,]*), 单号:(\S+)', details)
            if match:
                material_code, qty_str, location, reason, t_no = match.groups()
                qty = float(qty_str)
                material = Material.query.filter_by(material_code=material_code).first()
                if material:
                    if location:
                        attr_map = {'生箔一车间': 'sf1_qty', '生箔二车间': 'sf2_qty',
                                    '分切一车间': 'fq1_qty', '分切二车间': 'fq2_qty'}
                        if location in attr_map:
                            setattr(material, attr_map[location], getattr(material, attr_map[location]) + qty)
                    else:
                        material.available_qty += qty
                    material.defective_qty -= qty
                    delete_transactions_by_no(t_no)
                    return True
            return False

        # ==================== 不良转良品 ====================
        if action == '不良转良品':
            match = re.search(r'物料:([^,]+), 数量:([\d\.]+), 车间:([^,]*), 原因:([^,]*), 单号:(\S+)', details)
            if match:
                material_code, qty_str, location, reason, t_no = match.groups()
                qty = float(qty_str)
                material = Material.query.filter_by(material_code=material_code).first()
                if material:
                    if location:
                        attr_map = {'生箔一车间': 'sf1_qty', '生箔二车间': 'sf2_qty',
                                    '分切一车间': 'fq1_qty', '分切二车间': 'fq2_qty'}
                        if location in attr_map:
                            setattr(material, attr_map[location], getattr(material, attr_map[location]) - qty)
                    else:
                        material.available_qty -= qty
                    material.defective_qty += qty
                    delete_transactions_by_no(t_no)
                    return True
            return False

        # ==================== 移库（仅删除记录，不调整物料表） ====================
        if action == '移库':
            match = re.search(r'物料:([^,]+), 数量:([\d\.]+), 从([^,]+)移至([^,]+), 单号:(\S+)', details)
            if match:
                material_code, qty_str, from_loc, to_loc, t_no = match.groups()
                delete_transactions_by_no(t_no)
                return True
            return False

        # ==================== 车间调拨 ====================
        if action == '车间调拨':
            match = re.search(r'物料:([^,]+), 数量:([\d\.]+), 从([^,]+)调拨至([^,]+), 单号:(\S+)', details)
            if match:
                material_code, qty_str, from_ws, to_ws, t_no = match.groups()
                qty = float(qty_str)
                material = Material.query.filter_by(material_code=material_code).first()
                if material:
                    attr_map = {'生箔一车间': 'sf1_qty', '生箔二车间': 'sf2_qty',
                                '分切一车间': 'fq1_qty', '分切二车间': 'fq2_qty'}
                    setattr(material, attr_map[to_ws], getattr(material, attr_map[to_ws]) - qty)
                    setattr(material, attr_map[from_ws], getattr(material, attr_map[from_ws]) + qty)
                    delete_transactions_by_no(t_no)
                    return True
            return False

        # ==================== 库位库存调整 ====================
        if action == '库位库存调整':
            # 日志格式：物料:xxx, 库位:xxx, 调整量:xxx, 原因:xxx, 单号:xxx
            match = re.search(r'物料:([^,]+), 库位:([^,]+), 调整量:([\-\d\.]+), 原因:([^,]*), 单号:(\S+)', details)
            if match:
                material_code, storage_location, adjust_qty_str, reason, t_no = match.groups()
                # 删除原调整记录即可自动恢复库位净库存
                delete_transactions_by_no(t_no)
                return True
            return False

        # ==================== 批量入库 ====================
        if action == '批量入库':
            trans_no = extract_transaction_no(details)
            if trans_no:
                trans_list = Transaction.query.filter_by(transaction_no=trans_no, type='in').filter(
                    Transaction.category.in_(['采购入库', '其他入库', '样品入库'])
                ).all()
                for t in trans_list:
                    material = Material.query.filter_by(material_code=t.material_code).first()
                    if material:
                        if t.location == '生箔一车间':
                            material.sf1_qty -= t.quantity
                        elif t.location == '生箔二车间':
                            material.sf2_qty -= t.quantity
                        elif t.location == '分切一车间':
                            material.fq1_qty -= t.quantity
                        elif t.location == '分切二车间':
                            material.fq2_qty -= t.quantity
                        material.total_qty -= t.quantity
                        material.available_qty -= t.quantity
                    db.session.delete(t)
                return True
            return False

        # ==================== 批量出库 ====================
        if action == '批量出库':
            trans_no = extract_transaction_no(details)
            if trans_no:
                trans_list = Transaction.query.filter_by(transaction_no=trans_no, type='out', category='生产领料').all()
                for t in trans_list:
                    material = Material.query.filter_by(material_code=t.material_code).first()
                    if material:
                        if t.location == '生箔一车间':
                            material.sf1_qty += t.quantity
                        elif t.location == '生箔二车间':
                            material.sf2_qty += t.quantity
                        elif t.location == '分切一车间':
                            material.fq1_qty += t.quantity
                        elif t.location == '分切二车间':
                            material.fq2_qty += t.quantity
                        material.total_qty += t.quantity
                        material.available_qty += t.quantity
                    db.session.delete(t)
                return True
            return False

        return False

    except Exception as e:
        db.session.rollback()
        print(f"回滚操作异常: {e}")
        return False

@app.route('/api/export-roller-report')
@login_required
@permission_required('inventory')
def export_roller_report():
    now = now_cn()
    filename = f"{now.strftime('%Y年%m月%d日')}生产一厂胶辊明细表.xlsx"
    wb = Workbook()
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin')
    )
    header_fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
    def write_header_row(ws, row, headers):
        for col, header in enumerate(headers, start=1):
            cell = ws.cell(row=row, column=col, value=header)
            cell.font = Font(bold=True, size=11)
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.fill = header_fill
            cell.border = thin_border
    def write_data_rows(ws, start_row, data_rows):
        for ri, row_data in enumerate(data_rows, start=start_row):
            for col, value in enumerate(row_data, start=1):
                cell = ws.cell(row=ri, column=col, value=value)
                cell.alignment = Alignment(horizontal='center', vertical='center')
                cell.border = thin_border
            ws.row_dimensions[ri].height = 18
    ws1 = wb.active
    ws1.title = "胶辊一览表"
    title1 = f"{now.strftime('%Y年%m月%d日')}生产一厂胶辊明细表"
    ws1.merge_cells('A1:R1')
    ws1['A1'].value = title1
    ws1['A1'].font = Font(size=16, bold=True)
    ws1['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws1.row_dimensions[1].height = 30
    headers1 = ['序号', '编号', '名称', '规格', '领用日期', '研磨次数', '是否合格',
                '硬度', '圆跳动', '直线度', '粗糙度', '胶层厚度', '表面质量',
                '领用人', '备注1', '备注2', '抽检图', '状态']
    write_header_row(ws1, 2, headers1)
    data1 = []
    rollers = Roller.query.filter(Roller.status.in_(['available', 'grinding_wait'])).order_by(Roller.code).all()
    for idx, r in enumerate(rollers, start=1):
        status_text = '待磨' if r.status == 'grinding_wait' else '可用'
        data1.append([
            idx, r.code, r.name, r.spec,
            r.receive_date.strftime('%Y-%m-%d') if r.receive_date else '',
            r.grind_count, r.is_qualified,
            r.hardness or '', r.runout or '', r.straightness or '',
            r.roughness or '', r.thickness or '', r.surface_quality or '',
            r.receiver or '', r.remark1 or '', r.remark2 or '',
            r.inspection_image or '', status_text
        ])
    write_data_rows(ws1, 3, data1)
    col_widths1 = [6, 15, 18, 12, 12, 10, 10, 14, 14, 14, 14, 12, 18, 10, 10, 20, 30, 8]
    for i, w in enumerate(col_widths1, start=1):
        ws1.column_dimensions[get_column_letter(i)].width = w
    ws2 = wb.create_sheet("上机记录表")
    title2 = f"{now.strftime('%Y年%m月%d日')}上机记录"
    ws2.merge_cells('A1:J1')
    ws2['A1'].value = title2
    ws2['A1'].font = Font(size=16, bold=True)
    ws2['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws2.row_dimensions[1].height = 30
    headers2 = ['序号', '编号', '名称', '规格', '机台', '责任人', '上机时间', '理论下机时间', '运行时长(天)', '超期时长(天)']
    write_header_row(ws2, 2, headers2)
    data2 = []
    running_records = RunningRecord.query.filter(RunningRecord.actual_end_time.is_(None)).all()
    for idx, r in enumerate(running_records, start=1):
        now_dt = now_cn()
        run_days = (now_dt - r.start_time).days if r.start_time else 0
        overdue_days = (now_dt - r.start_time).days - 30 if r.start_time else ''
        overdue_display = '' if (isinstance(overdue_days, int) and overdue_days <= 0) else str(overdue_days)
        data2.append([
            idx, r.code, r.name, r.spec,
            r.machine_no or '', r.responsible_person or '',
            r.start_time.strftime('%Y-%m-%d %H:%M:%S') if r.start_time else '',
            r.theoretical_end_time.strftime('%Y-%m-%d') if r.theoretical_end_time else '',
            run_days, overdue_display
        ])
    write_data_rows(ws2, 3, data2)
    col_widths2 = [6, 15, 18, 12, 12, 12, 20, 14, 14, 14]
    for i, w in enumerate(col_widths2, start=1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    ws3 = wb.create_sheet("送磨明细表")
    title3 = f"{now.strftime('%Y年%m月%d日')}送磨明细"
    ws3.merge_cells('A1:G1')
    ws3['A1'].value = title3
    ws3['A1'].font = Font(size=16, bold=True)
    ws3['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws3.row_dimensions[1].height = 30
    headers3 = ['序号', '编号', '名称', '规格', '送磨日期', '研磨时长(天)', '当前研磨次数']
    write_header_row(ws3, 2, headers3)
    data3 = []
    grinding_details = GrindingDetail.query.all()
    for idx, d in enumerate(grinding_details, start=1):
        grinding_days = (today_cn() - d.send_date).days if d.send_date else 0
        data3.append([
            idx, d.code, d.name, d.spec,
            d.send_date.strftime('%Y-%m-%d') if d.send_date else '',
            grinding_days, d.grind_count
        ])
    write_data_rows(ws3, 3, data3)
    col_widths3 = [6, 15, 18, 12, 12, 14, 14]
    for i, w in enumerate(col_widths3, start=1):
        ws3.column_dimensions[get_column_letter(i)].width = w
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )

@app.route('/api/export-stock-report')
@login_required
def export_stock_report():
    now = now_cn()
    year = now.year
    month = now.month

    # 上月和去年同月参考日期
    last_month_date = now.replace(day=1) - timedelta(days=1)
    last_year_month_date = last_month_date.replace(year=last_month_date.year - 1)

    filename = f"{now.strftime('%Y年%m月%d日')}库存明细.xlsx"
    wb = Workbook()
    ws_stock = wb.active
    ws_stock.title = "库存明细"

    materials = Material.query.filter(Material.total_qty != 0).order_by(Material.material_code).all()

    stock_rows = []
    for idx, m in enumerate(materials, start=1):
        # 库位统计（原有）
        loc_stats = db.session.query(
            Transaction.storage_location,
            func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
            func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
        ).filter(
            Transaction.material_code == m.material_code,
            Transaction.storage_location != '',
            Transaction.storage_location.isnot(None)
        ).group_by(Transaction.storage_location).all()
        location_parts = []
        for loc in loc_stats:
            net = (loc.in_qty or 0) - (loc.out_qty or 0)
            if net != 0:
                location_parts.append(f"{loc.storage_location}:{int(net)}")
        location_text = ', '.join(location_parts) if location_parts else '无'

        # ---------- 新增用量统计 ----------
        this_month_usage = get_month_usage_from_transaction(m.material_code, now)
        last_month_usage = get_month_usage_from_transaction(m.material_code, last_month_date)
        last_year_usage = get_month_usage_from_transaction(m.material_code, last_year_month_date)

        # 环比、同比
        if last_month_usage != 0:
            mom = (this_month_usage - last_month_usage) / last_month_usage
            mom_display = mom
        else:
            mom_display = '—'
        if last_year_usage != 0:
            yoy = (this_month_usage - last_year_usage) / last_year_usage
            yoy_display = yoy
        else:
            yoy_display = '—'

        # 组装行：注意顺序与表头一致
        stock_rows.append([
            idx, m.material_code, m.name, m.specification or '', m.unit or '',
            int(m.total_qty), int(m.available_qty),
            int(m.sf1_qty), int(m.sf2_qty), int(m.fq1_qty), int(m.fq2_qty),
            int(m.defective_qty), location_text,
            last_month_usage,      # 14 上月用量
            this_month_usage,      # 15 本月已用
            mom_display,           # 16 环比
            yoy_display            # 17 同比
        ])

    # 写入标题
    ws_stock.merge_cells('A1:Q1')
    ws_stock['A1'].value = f"{year}年{month}月库存表"
    ws_stock['A1'].font = Font(size=14, bold=True)
    ws_stock['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws_stock.row_dimensions[1].height = 20

    headers = ['序号', '物料编码', '物料名称', '规格', '单位', '总库存', '可用库存',
               '生箔一车间', '生箔二车间', '分切一车间', '分切二车间', '不良库存', '库位',
               '上月用量', '本月已用', '环比', '同比']
    for col, header in enumerate(headers, start=1):
        cell = ws_stock.cell(row=2, column=col, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
        cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                             top=Side(style='thin'), bottom=Side(style='thin'))
    ws_stock.row_dimensions[2].height = 15

    # 写入数据并设置格式
    for row_idx, row_data in enumerate(stock_rows, start=3):
        for col_idx, value in enumerate(row_data, start=1):
            cell = ws_stock.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                                 top=Side(style='thin'), bottom=Side(style='thin'))
            # 环比列（第16）和同比列（第17）如果是数值，设置百分比格式
            if col_idx == 16 and isinstance(value, (int, float)):
                cell.number_format = '0.00%'
            elif col_idx == 17 and isinstance(value, (int, float)):
                cell.number_format = '0.00%'
        ws_stock.row_dimensions[row_idx].height = 15

    # 列宽自适应
    for col in range(1, len(headers)+1):
        max_len = len(headers[col-1])
        for row in range(3, 3+len(stock_rows)):
            val = ws_stock.cell(row=row, column=col).value
            if val:
                max_len = max(max_len, len(str(val)))
        ws_stock.column_dimensions[get_column_letter(col)].width = min(max_len + 4, 30)

    # 以下两个 sheet（入库明细、出库明细）保持不变，这里省略...
    ws_in = wb.create_sheet("当月入库明细")
    exclude_categories = ['移库出库', '移库撤销', '库存调整', '日志回滚', '车间调拨', '良品转不良', '不良转良品']
    inbound_items = Transaction.query.filter(
        Transaction.type == 'in',
        Transaction.category.notin_(exclude_categories),
        func.strftime('%Y', Transaction.transaction_date) == str(year),
        func.strftime('%m', Transaction.transaction_date) == f"{month:02d}"
    ).order_by(Transaction.transaction_date.desc()).all()
    inbound_rows = []
    for t in inbound_items:
        mat = Material.query.filter_by(material_code=t.material_code).first()
        department = t.location or ''
        if not department and t.remark:
            department = t.remark
        inbound_rows.append([
            t.transaction_date.strftime('%Y-%m-%d %H:%M:%S'),
            t.transaction_no or '',
            t.material_code,
            mat.name if mat else '',
            mat.specification if mat else '',
            mat.unit if mat else '',
            int(t.quantity),
            department,
            t.storage_location or '',
            t.remark or ''
        ])
    in_headers = ['日期', '入库单号', '物料编码', '物料名称', '规格', '单位', '数量', '入库部门', '库位', '备注']
    for col, header in enumerate(in_headers, start=1):
        cell = ws_in.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
        cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                             top=Side(style='thin'), bottom=Side(style='thin'))
    ws_in.row_dimensions[1].height = 15
    for row_idx, row_data in enumerate(inbound_rows, start=2):
        for col_idx, value in enumerate(row_data, start=1):
            cell = ws_in.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                                 top=Side(style='thin'), bottom=Side(style='thin'))
        ws_in.row_dimensions[row_idx].height = 15
    for col in range(1, len(in_headers)+1):
        max_len = len(in_headers[col-1])
        for row in range(2, 2+len(inbound_rows)):
            val = ws_in.cell(row=row, column=col).value
            if val:
                max_len = max(max_len, len(str(val)))
        ws_in.column_dimensions[get_column_letter(col)].width = min(max_len + 4, 30)
    ws_out = wb.create_sheet("当月出库明细")
    outbound_items = Transaction.query.filter(
        Transaction.type == 'out',
        Transaction.category.notin_(exclude_categories),
        func.strftime('%Y', Transaction.transaction_date) == str(year),
        func.strftime('%m', Transaction.transaction_date) == f"{month:02d}"
    ).order_by(Transaction.transaction_date.desc()).all()
    outbound_rows = []
    for t in outbound_items:
        mat = Material.query.filter_by(material_code=t.material_code).first()
        department = t.location or ''
        if t.remark:
            department = t.remark
        outbound_rows.append([
            t.transaction_date.strftime('%Y-%m-%d %H:%M:%S'),
            t.transaction_no or '',
            t.material_code,
            mat.name if mat else '',
            mat.specification if mat else '',
            mat.unit if mat else '',
            int(t.quantity),
            department,
            t.storage_location or '',
            t.remark or ''
        ])
    out_headers = ['日期', '出库单号', '物料编码', '物料名称', '规格', '单位', '数量', '领料部门', '库位', '备注']
    for col, header in enumerate(out_headers, start=1):
        cell = ws_out.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
        cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                             top=Side(style='thin'), bottom=Side(style='thin'))
    ws_out.row_dimensions[1].height = 15
    for row_idx, row_data in enumerate(outbound_rows, start=2):
        for col_idx, value in enumerate(row_data, start=1):
            cell = ws_out.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                                 top=Side(style='thin'), bottom=Side(style='thin'))
        ws_out.row_dimensions[row_idx].height = 15
    for col in range(1, len(out_headers)+1):
        max_len = len(out_headers[col-1])
        for row in range(2, 2+len(outbound_rows)):
            val = ws_out.cell(row=row, column=col).value
            if val:
                max_len = max(max_len, len(str(val)))
        ws_out.column_dimensions[get_column_letter(col)].width = min(max_len + 4, 30)


    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    now = now_cn()
    year = now.year
    month = now.month
    # ---------- 计算上月和去年同月的“目标日期” ----------
    # 上个月最后一天，函数内部会取它所在的月份
    last_month_date = now.replace(day=1) - timedelta(days=1)
    # 去年同月的最后一天（假设去年同月的天数可能与今年不同，但函数只取月份）
    last_year_month_date = last_month_date.replace(year=last_month_date.year - 1)

    filename = f"{now.strftime('%Y年%m月%d日')}库存明细.xlsx"
    wb = Workbook()
    ws_stock = wb.active
    ws_stock.title = "库存明细"
    materials = Material.query.filter(Material.total_qty != 0).order_by(Material.material_code).all()
    stock_rows = []
    for idx, m in enumerate(materials, start=1):
        loc_stats = db.session.query(
            Transaction.storage_location,
            func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
            func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
        ).filter(
            Transaction.material_code == m.material_code,
            Transaction.storage_location != '',
            Transaction.storage_location.isnot(None)
        ).group_by(Transaction.storage_location).all()
        location_parts = []
        for loc in loc_stats:
            net = (loc.in_qty or 0) - (loc.out_qty or 0)
            if net != 0:
                location_parts.append(f"{loc.storage_location}:{int(net)}")
        location_text = ', '.join(location_parts) if location_parts else '无'

        # ---------- 新增：月度用量统计 ----------
        this_month_usage = get_month_usage_from_transaction(m.material_code, now)
        last_month_usage = get_month_usage_from_transaction(m.material_code, last_month_date)
        last_year_usage = get_month_usage_from_transaction(m.material_code, last_year_month_date)
        print(f"物料 {m.material_code}: 本月={this_month_usage}, 上月={last_month_usage}, 去年同月={last_year_usage}")

        # 环比 = (本月-上月) / 上月
        if last_month_usage != 0:
            mom_value = (this_month_usage - last_month_usage) / last_month_usage
            mom_display = mom_value  # 浮点数，之后用百分比格式显示
        else:
            mom_display = '—'       # 上月为0时显示—
        # 同比 = (本月-去年同月) / 去年同月
        if last_year_usage != 0:
            yoy_value = (this_month_usage - last_year_usage) / last_year_usage
            yoy_display = yoy_value
        else:
            yoy_display = '—'

       # 构建行数据：原13列 + 4列新增
        stock_rows.append([
            idx, m.material_code, m.name, m.specification or '', m.unit or '',
            int(m.total_qty), int(m.available_qty),
            int(m.sf1_qty), int(m.sf2_qty), int(m.fq1_qty), int(m.fq2_qty),
            int(m.defective_qty), location_text
        ])
    ws_stock.merge_cells('A1:Q1')
    ws_stock['A1'].value = f"{year}年{month}月库存表"
    ws_stock['A1'].font = Font(size=14, bold=True)
    ws_stock['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws_stock.row_dimensions[1].height = 20

    headers = ['序号', '物料编码', '物料名称', '规格', '单位', '总库存', '可用库存',
               '生箔一车间', '生箔二车间', '分切一车间', '分切二车间', '不良库存', '库位',"上月用量","本月已用","环比","同比"]
    for col, header in enumerate(headers, start=1):
        cell = ws_stock.cell(row=2, column=col, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
        cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                             top=Side(style='thin'), bottom=Side(style='thin'))
    ws_stock.row_dimensions[2].height = 15

    # 填充数据并设置百分比格式
    for row_idx, row_data in enumerate(stock_rows, start=3):
        for col_idx, value in enumerate(row_data, start=1):
            cell = ws_stock.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                                 top=Side(style='thin'), bottom=Side(style='thin'))
            # 为环比（第16列）和同比（第17列）设置百分比格式（仅当数值时）
            if col_idx == 16 and isinstance(value, (int, float)):
                cell.number_format = '0.00%'
            elif col_idx == 17 and isinstance(value, (int, float)):
                cell.number_format = '0.00%'            
        ws_stock.row_dimensions[row_idx].height = 15

    # 设置列宽（此处可保持原有逻辑，适当调整新增列的宽度）
    for col in range(1, len(headers)+1):
        max_len = len(headers[col-1])
        for row in range(3, 3+len(stock_rows)):
            val = ws_stock.cell(row=row, column=col).value
            if val:
                max_len = max(max_len, len(str(val)))
        ws_stock.column_dimensions[get_column_letter(col)].width = min(max_len + 4, 30)
    ws_in = wb.create_sheet("当月入库明细")
    exclude_categories = ['移库出库', '移库撤销', '库存调整', '日志回滚', '车间调拨', '良品转不良', '不良转良品']
    inbound_items = Transaction.query.filter(
        Transaction.type == 'in',
        Transaction.category.notin_(exclude_categories),
        func.strftime('%Y', Transaction.transaction_date) == str(year),
        func.strftime('%m', Transaction.transaction_date) == f"{month:02d}"
    ).order_by(Transaction.transaction_date.desc()).all()
    inbound_rows = []
    for t in inbound_items:
        mat = Material.query.filter_by(material_code=t.material_code).first()
        department = t.location or ''
        if not department and t.remark:
            department = t.remark
        inbound_rows.append([
            t.transaction_date.strftime('%Y-%m-%d %H:%M:%S'),
            t.transaction_no or '',
            t.material_code,
            mat.name if mat else '',
            mat.specification if mat else '',
            mat.unit if mat else '',
            int(t.quantity),
            department,
            t.storage_location or '',
            t.remark or ''
        ])
    in_headers = ['日期', '入库单号', '物料编码', '物料名称', '规格', '单位', '数量', '入库部门', '库位', '备注']
    for col, header in enumerate(in_headers, start=1):
        cell = ws_in.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
        cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                             top=Side(style='thin'), bottom=Side(style='thin'))
    ws_in.row_dimensions[1].height = 15
    for row_idx, row_data in enumerate(inbound_rows, start=2):
        for col_idx, value in enumerate(row_data, start=1):
            cell = ws_in.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                                 top=Side(style='thin'), bottom=Side(style='thin'))
        ws_in.row_dimensions[row_idx].height = 15
    for col in range(1, len(in_headers)+1):
        max_len = len(in_headers[col-1])
        for row in range(2, 2+len(inbound_rows)):
            val = ws_in.cell(row=row, column=col).value
            if val:
                max_len = max(max_len, len(str(val)))
        ws_in.column_dimensions[get_column_letter(col)].width = min(max_len + 4, 30)
    ws_out = wb.create_sheet("当月出库明细")
    outbound_items = Transaction.query.filter(
        Transaction.type == 'out',
        Transaction.category.notin_(exclude_categories),
        func.strftime('%Y', Transaction.transaction_date) == str(year),
        func.strftime('%m', Transaction.transaction_date) == f"{month:02d}"
    ).order_by(Transaction.transaction_date.desc()).all()
    outbound_rows = []
    for t in outbound_items:
        mat = Material.query.filter_by(material_code=t.material_code).first()
        department = t.location or ''
        if t.remark:
            department = t.remark
        outbound_rows.append([
            t.transaction_date.strftime('%Y-%m-%d %H:%M:%S'),
            t.transaction_no or '',
            t.material_code,
            mat.name if mat else '',
            mat.specification if mat else '',
            mat.unit if mat else '',
            int(t.quantity),
            department,
            t.storage_location or '',
            t.remark or ''
        ])
    out_headers = ['日期', '出库单号', '物料编码', '物料名称', '规格', '单位', '数量', '领料部门', '库位', '备注']
    for col, header in enumerate(out_headers, start=1):
        cell = ws_out.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
        cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                             top=Side(style='thin'), bottom=Side(style='thin'))
    ws_out.row_dimensions[1].height = 15
    for row_idx, row_data in enumerate(outbound_rows, start=2):
        for col_idx, value in enumerate(row_data, start=1):
            cell = ws_out.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = Alignment(horizontal='center', vertical='center')
            cell.border = Border(left=Side(style='thin'), right=Side(style='thin'),
                                 top=Side(style='thin'), bottom=Side(style='thin'))
        ws_out.row_dimensions[row_idx].height = 15
    for col in range(1, len(out_headers)+1):
        max_len = len(out_headers[col-1])
        for row in range(2, 2+len(outbound_rows)):
            val = ws_out.cell(row=row, column=col).value
            if val:
                max_len = max(max_len, len(str(val)))
        ws_out.column_dimensions[get_column_letter(col)].width = min(max_len + 4, 30)
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )

@app.route('/api/material/workshop-stock/<material_code>')
@login_required
def workshop_stock(material_code):
    m = Material.query.filter_by(material_code=material_code).first()
    if not m:
        return jsonify({'success': False})
    return jsonify({
        'sf1_qty': m.sf1_qty,
        'sf2_qty': m.sf2_qty,
        'fq1_qty': m.fq1_qty,
        'fq2_qty': m.fq2_qty
    })

@app.route('/quality-transfer')
@login_required
@permission_required('quality_transfer')
def quality_transfer_page():
    return render_template('quality_transfer.html')

@app.route('/api/quality-transfer', methods=['POST'])
@login_required
@permission_required('quality_transfer')
def quality_transfer():
    try:
        data = request.json
        material_code = data.get('material_code')
        transfer_type = data.get('transfer_type')
        quantity = float(data.get('quantity', 0))
        location = data.get('location', '').strip()  # 新增车间参数
        remark = data.get('remark', '')
        if not material_code or quantity <= 0:
            return jsonify({'success': False, 'message': '参数错误'})
        if quantity <= 0:
            return jsonify({'success': False, 'message': '数量必须大于0'})
        material = Material.query.filter_by(material_code=material_code).first()
        if not material:
            return jsonify({'success': False, 'message': '物料不存在'})
        
        # 车间字段映射
        workshop_attr = {
            '生箔一车间': 'sf1_qty',
            '生箔二车间': 'sf2_qty',
            '分切一车间': 'fq1_qty',
            '分切二车间': 'fq2_qty'
        }

        if transfer_type == 'good_to_defective':
            # 良品转不良
            if location and location in workshop_attr:
                # 从指定车间扣减良品
                attr = workshop_attr[location]
                current = getattr(material, attr)
                if current < quantity:
                    return jsonify({'success': False, 'message': f'{location}良品库存不足，当前库存: {current}'})
                setattr(material, attr, current - quantity)
            else:
                # 未选车间，扣减总可用库存（兼容旧逻辑）
                if material.available_qty < quantity:
                    return jsonify({'success': False, 'message': f'良品库存不足，当前良品库存: {material.available_qty}'})
                material.available_qty -= quantity
            
            material.defective_qty += quantity
            action_cn = '良品转不良'
            trans_type = 'out'
            trans_category = '良品转不良'
            
        elif transfer_type == 'defective_to_good':
            # 不良转良品
            if material.defective_qty < quantity:
                return jsonify({'success': False, 'message': f'不良品库存不足，当前不良品库存: {material.defective_qty}'})
            material.defective_qty -= quantity
            
            if location and location in workshop_attr:
                # 增加到指定车间良品
                attr = workshop_attr[location]
                setattr(material, attr, getattr(material, attr) + quantity)
            else:
                # 未选车间，增加总可用库存
                material.available_qty += quantity
            
            action_cn = '不良转良品'
            trans_type = 'in'
            trans_category = '不良转良品'
        else:
            return jsonify({'success': False, 'message': '无效的转换类型'})
        
        # 记录交易
        trans_no = f"QT{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"
        trans = Transaction(
            transaction_no=trans_no,
            material_code=material_code,
            type=trans_type,
            category=trans_category,
            quantity=quantity,
            location=location,
            storage_location='',
            user_id=session['user_id'],
            remark=f'{action_cn}，车间:{location if location else "无"}，{remark}'
        )
        db.session.add(trans)
        db.session.commit()
        
        log_operation(action_cn, f'物料:{material_code}, 数量:{quantity}, 车间:{location}, 原因:{remark}, 单号:{trans_no}')
        return jsonify({
            'success': True, 
            'message': f'{action_cn}成功',
            'available_qty': material.available_qty,
            'defective_qty': material.defective_qty
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'操作失败: {str(e)}'})

@app.route('/api/export-material-labels-excel', methods=['POST'])
@login_required
def export_material_labels_excel():
    data = request.json
    material_codes = data.get('material_codes', [])
    materials = Material.query.filter(Material.material_code.in_(material_codes)).all()
    materials.sort(key=lambda x: x.material_code)
    rows = []
    for m in materials:
        rows.append({
            '物料编码': m.material_code,
            '物料名称': m.name,
            '规格': m.specification or '',
            '单位': m.unit or '',
            '预设库位': m.location or ''
        })
    df = pd.DataFrame(rows)
    filename = f"物料标签_{now_cn().strftime('%Y%m%d%H%M%S')}.xlsx"
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='物料标签', index=False)
        worksheet = writer.sheets['物料标签']
        worksheet.column_dimensions['A'].width = 20
        worksheet.column_dimensions['B'].width = 25
        worksheet.column_dimensions['C'].width = 20
        worksheet.column_dimensions['D'].width = 10
        worksheet.column_dimensions['E'].width = 15
        worksheet.print_area = 'A1:E' + str(len(rows)+1)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name=filename, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/api/export-location-labels-excel', methods=['POST'])
@login_required
def export_location_labels_excel():
    data = request.json
    locations = data.get('locations', [])
    rows = [{'库位编码': loc, '库位名称': loc} for loc in locations]
    df = pd.DataFrame(rows)
    filename = f"库位标签_{now_cn().strftime('%Y%m%d%H%M%S')}.xlsx"
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='库位标签', index=False)
        worksheet = writer.sheets['库位标签']
        worksheet.column_dimensions['A'].width = 20
        worksheet.column_dimensions['B'].width = 20
    output.seek(0)
    return send_file(output, as_attachment=True, download_name=filename, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/api/workshop/locations/<material_code>/<workshop>')
@login_required
def workshop_locations(material_code, workshop):
    material = Material.query.filter_by(material_code=material_code).first()
    if not material:
        return jsonify({'success': False})
    workshop_qty = 0
    if workshop == '生箔一车间':
        workshop_qty = material.sf1_qty
    elif workshop == '生箔二车间':
        workshop_qty = material.sf2_qty
    elif workshop == '分切一车间':
        workshop_qty = material.fq1_qty
    elif workshop == '分切二车间':
        workshop_qty = material.fq2_qty
    loc_stats = db.session.query(
        Transaction.storage_location,
        func.sum(case((Transaction.type == 'in', Transaction.quantity), else_=0)).label('in_qty'),
        func.sum(case((Transaction.type == 'out', Transaction.quantity), else_=0)).label('out_qty')
    ).filter(
        Transaction.material_code == material_code,
        Transaction.storage_location != '',
        Transaction.storage_location.isnot(None)
    ).group_by(Transaction.storage_location).all()
    locations = []
    for stat in loc_stats:
        net = (stat.in_qty or 0) - (stat.out_qty or 0)
        if net > 0:
            locations.append({'name': stat.storage_location, 'net': int(net)})
    locations.sort(key=lambda x: x['net'], reverse=True)
    recommended = ''
    if locations:
        positive_locations = [loc['name'] for loc in locations]
        latest_positive = Transaction.query.filter(
            Transaction.material_code == material_code,
            Transaction.location == workshop,
            Transaction.storage_location.in_(positive_locations),
            Transaction.storage_location != '',
            Transaction.storage_location.isnot(None)
        ).order_by(Transaction.transaction_date.desc()).first()
        recommended = latest_positive.storage_location if latest_positive else locations[0]['name']
    return jsonify({
        'success': True,
        'workshop_qty': int(workshop_qty),
        'locations': locations,
        'recommended_location': recommended
    })

@app.route('/inbound-details')
@login_required
def inbound_details_page():
    return render_template('transaction_details.html', detail_type='inbound')



# ==================== 出入库明细：查询辅助 ====================
# 这些类别属于内部调整/回滚，不计入对外的出入库明细
DETAIL_EXCLUDE_CATEGORIES = ['移库出库', '移库撤销', '库存调整', '日志回滚', '车间调拨', '良品转不良', '不良转良品']
# 默认只返回最近若干条，避免一次传输几千条拖慢页面（尤其部署在 PythonAnywhere 时）
DETAIL_DEFAULT_LIMIT = int(os.environ.get('DETAIL_DEFAULT_LIMIT', '500'))
DETAIL_MAX_LIMIT = int(os.environ.get('DETAIL_MAX_LIMIT', '5000'))


def build_transaction_query(tx_type, start_date='', end_date='', material_code=''):
    """
    构建出入库明细查询。
    排序使用「日期倒序 + id 倒序」：批量操作会在同一秒写入多条记录，
    只按日期排序时这些记录的顺序是不确定的，最新的一条未必排在最前面。
    """
    query = Transaction.query.filter(
        Transaction.type == tx_type,
        Transaction.category.notin_(DETAIL_EXCLUDE_CATEGORIES)
    )
    if start_date:
        query = query.filter(Transaction.transaction_date >= start_date)
    if end_date:
        query = query.filter(Transaction.transaction_date <= end_date + ' 23:59:59')
    if material_code:
        query = query.filter(Transaction.material_code.contains(material_code))
    return query.order_by(Transaction.transaction_date.desc(), Transaction.id.desc())


def fetch_material_map(codes):
    """一次性批量取出物料，避免在循环里逐条查询（N+1 问题）"""
    codes = {c for c in codes if c}
    if not codes:
        return {}
    rows = Material.query.filter(Material.material_code.in_(list(codes))).all()
    return {m.material_code: m for m in rows}


def serialize_transaction(t, material):
    return {
        'id': t.id,
        'date': t.transaction_date.strftime('%Y-%m-%d %H:%M:%S'),
        'transaction_no': t.transaction_no or '',
        'material_code': t.material_code,
        'material_name': material.name if material else '',
        'specification': material.specification if material else '',
        'unit': material.unit if material else '',
        'quantity': int(t.quantity),
        'category': t.category,
        'location': t.location or '',
        'storage_location': t.storage_location or '',
        'remark': t.remark or ''
    }


def query_transaction_details(tx_type):
    """执行出入库明细查询并返回可直接 jsonify 的结果"""
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')
    material_code = request.args.get('material_code', '')
    try:
        limit = int(request.args.get('limit', DETAIL_DEFAULT_LIMIT))
    except (TypeError, ValueError):
        limit = DETAIL_DEFAULT_LIMIT
    limit = max(1, min(limit, DETAIL_MAX_LIMIT))

    query = build_transaction_query(tx_type, start_date, end_date, material_code)
    total = query.count()
    transactions = query.limit(limit).all()

    materials = fetch_material_map(t.material_code for t in transactions)
    data = [serialize_transaction(t, materials.get(t.material_code)) for t in transactions]

    return {
        'rows': data,
        'total': total,
        'returned': len(data),
        'truncated': total > len(data),
        'server_time': now_cn().strftime('%Y-%m-%d %H:%M:%S')
    }


# ==================== 入库明细查询接口 ====================
@app.route('/api/inbound-details')
@login_required
def inbound_details():
    return jsonify(query_transaction_details('in'))

@app.route('/outbound-details')
@login_required
def outbound_details_page():
    return render_template('transaction_details.html', detail_type='outbound')

# ==================== 出库明细查询接口 ====================
@app.route('/api/outbound-details')
@login_required
def outbound_details():
    return jsonify(query_transaction_details('out'))

# ==================== 新增：导出入库明细Excel ====================
@app.route('/api/export-inbound-details')
@login_required
def export_inbound_details():
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')

    query = build_transaction_query('in', start_date, end_date)
    transactions = query.all()
    materials = fetch_material_map(t.material_code for t in transactions)
    
    wb = Workbook()
    ws = wb.active
    ws.title = "入库明细"
    
    # 标题
    title = f"入库明细_{start_date}_{end_date}" if start_date or end_date else "入库明细"
    ws.merge_cells('A1:K1')
    ws['A1'] = title
    ws['A1'].font = Font(size=14, bold=True)
    ws['A1'].alignment = Alignment(horizontal='center')
    
    headers = ['日期', '单号', '物料编码', '物料名称', '规格', '单位', '数量', '入库类别', '车间', '库位', '备注']
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=2, column=col, value=header)
        cell.font = Font(bold=True)
        cell.fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
        cell.alignment = Alignment(horizontal='center')
    
    row_num = 3
    for t in transactions:
        material = materials.get(t.material_code)
        ws.cell(row=row_num, column=1, value=t.transaction_date.strftime('%Y-%m-%d %H:%M:%S'))
        ws.cell(row=row_num, column=2, value=t.transaction_no or '')
        ws.cell(row=row_num, column=3, value=t.material_code)
        ws.cell(row=row_num, column=4, value=material.name if material else '')
        ws.cell(row=row_num, column=5, value=material.specification if material else '')
        ws.cell(row=row_num, column=6, value=material.unit if material else '')
        ws.cell(row=row_num, column=7, value=int(t.quantity))
        ws.cell(row=row_num, column=8, value=t.category)
        ws.cell(row=row_num, column=9, value=t.location or '')
        ws.cell(row=row_num, column=10, value=t.storage_location or '')
        ws.cell(row=row_num, column=11, value=t.remark or '')
        row_num += 1
    
    # 调整列宽
    for col in range(1, 12):
        ws.column_dimensions[get_column_letter(col)].width = 18
    
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    filename = f"入库明细_{now_cn().strftime('%Y%m%d')}.xlsx"
    return send_file(output, as_attachment=True, download_name=filename, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

# ==================== 新增：导出入库明细Excel ====================
@app.route('/api/export-outbound-details')
@login_required
def export_outbound_details():
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')

    query = build_transaction_query('out', start_date, end_date)
    transactions = query.all()
    materials = fetch_material_map(t.material_code for t in transactions)
    
    wb = Workbook()
    ws = wb.active
    ws.title = "出库明细"
    
    title = f"出库明细_{start_date}_{end_date}" if start_date or end_date else "出库明细"
    ws.merge_cells('A1:K1')
    ws['A1'] = title
    ws['A1'].font = Font(size=14, bold=True)
    ws['A1'].alignment = Alignment(horizontal='center')
    
    headers = ['日期', '单号', '物料编码', '物料名称', '规格', '单位', '数量', '出库类别', '车间', '库位', '备注']
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=2, column=col, value=header)
        cell.font = Font(bold=True)
        cell.fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
        cell.alignment = Alignment(horizontal='center')
    
    row_num = 3
    for t in transactions:
        material = materials.get(t.material_code)
        ws.cell(row=row_num, column=1, value=t.transaction_date.strftime('%Y-%m-%d %H:%M:%S'))
        ws.cell(row=row_num, column=2, value=t.transaction_no or '')
        ws.cell(row=row_num, column=3, value=t.material_code)
        ws.cell(row=row_num, column=4, value=material.name if material else '')
        ws.cell(row=row_num, column=5, value=material.specification if material else '')
        ws.cell(row=row_num, column=6, value=material.unit if material else '')
        ws.cell(row=row_num, column=7, value=int(t.quantity))
        ws.cell(row=row_num, column=8, value=t.category)
        ws.cell(row=row_num, column=9, value=t.location or '')
        ws.cell(row=row_num, column=10, value=t.storage_location or '')
        ws.cell(row=row_num, column=11, value=t.remark or '')
        row_num += 1
    
    for col in range(1, 12):
        ws.column_dimensions[get_column_letter(col)].width = 18
    
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    filename = f"出库明细_{now_cn().strftime('%Y%m%d')}.xlsx"
    return send_file(output, as_attachment=True, download_name=filename, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

# ==================== 新增：批量出库页面 ====================
@app.route('/batch-outbound')
@login_required
@permission_required('outbound')
def batch_outbound_page():
    return render_template('batch_outbound.html')

# ==================== 新增：批量出库API ====================
@app.route('/api/batch-outbound', methods=['POST'])
@login_required
@permission_required('outbound')
def batch_outbound():
    try:
        data = request.json
        transaction_no = data.get('transaction_no', '').strip()
        items = data.get('items', [])
        if not items:
            return jsonify({'success': False, 'message': '无出库明细'})
        if not transaction_no:
            transaction_no = f"OUT{now_cn().strftime('%Y%m%d%H%M%S')}{uuid.uuid4().hex[:4]}"
        success_count = 0
        error_messages = []
        for idx, item in enumerate(items):
            material_code = item.get('material_code', '').strip()
            quantity = float(item.get('quantity', 0))
            category = item.get('category', '生产领料')
            location = item.get('location', '').strip()
            storage_location = item.get('storage_location', '').strip()
            remark = item.get('remark', '').strip()
            if not material_code:
                error_messages.append(f"第{idx+1}条：物料编码不能为空")
                continue
            if quantity <= 0:
                error_messages.append(f"第{idx+1}条：数量必须大于0")
                continue
            material = Material.query.filter_by(material_code=material_code).first()
            if not material:
                error_messages.append(f"第{idx+1}条：物料编码 {material_code} 不存在")
                continue
            try:
                if category == '不良出库':
                    if material.defective_qty < quantity:
                        error_messages.append(f"第{idx+1}条：不良品库存不足，当前: {material.defective_qty}")
                        continue
                    material.defective_qty -= quantity
                    material.total_qty -= quantity
                    trans = Transaction(
                        transaction_no=transaction_no,
                        material_code=material_code,
                        type='out',
                        category=category,
                        quantity=quantity,
                        location='',
                        storage_location=storage_location,
                        user_id=session['user_id'],
                        remark=remark
                    )
                    db.session.add(trans)
                else:
                    if not location:
                        error_messages.append(f"第{idx+1}条：请选择出库车间")
                        continue
                    attr_map = {'生箔一车间': 'sf1_qty', '生箔二车间': 'sf2_qty', '分切一车间': 'fq1_qty', '分切二车间': 'fq2_qty'}
                    if location not in attr_map:
                        error_messages.append(f"第{idx+1}条：无效的车间位置 {location}")
                        continue
                    current_qty = getattr(material, attr_map[location])
                    if current_qty < quantity:
                        error_messages.append(f"第{idx+1}条：{location}良品库存不足，当前: {current_qty}")
                        continue
                    setattr(material, attr_map[location], current_qty - quantity)
                    material.total_qty -= quantity
                    material.available_qty -= quantity
                    trans = Transaction(
                        transaction_no=transaction_no,
                        material_code=material_code,
                        type='out',
                        category=category,
                        quantity=quantity,
                        location=location,
                        storage_location=storage_location,
                        user_id=session['user_id'],
                        remark=remark
                    )
                    db.session.add(trans)
                success_count += 1
            except Exception as e:
                error_messages.append(f"第{idx+1}条：{str(e)}")
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            return jsonify({'success': False, 'message': f'数据库提交失败: {str(e)}'})
        if success_count == 0:
            return jsonify({'success': False, 'message': '全部出库失败', 'errors': error_messages})
        elif error_messages:
            return jsonify({
                'success': True,
                'message': f'出库完成，成功{success_count}条，失败{len(error_messages)}条',
                'errors': error_messages
            })
        else:
            log_operation('批量出库', f'单号:{transaction_no}, 共{success_count}条物料')
            return jsonify({'success': True, 'message': f'出库成功，共{success_count}条', 'transaction_no': transaction_no})
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"批量出库失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'出库失败: {str(e)}'})

# ==================== 溶铜模块蓝图路由注册 ====================
# ==================== 采购辅助 ====================
@app.route('/purchase-assist')
@login_required
@permission_required('inventory')
def purchase_assist_page():
    """采购辅助页面"""
    return render_template('purchase_assist.html')

@app.route('/api/purchase-assist')
@login_required
def api_purchase_assist():
    """采购辅助API：返回所有物料的库存、用量及预购量数据
    - 其他出库不参与统计
    - 记录两个月用量（上月、上上月）
    - 平均用量 = 本月前所有用量 / 总月数
    """
    now = now_cn()
    current_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_end = current_month_start - timedelta(seconds=1)
    last_month_start = last_month_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # 上上月
    prev_month_end = last_month_start - timedelta(seconds=1)
    prev_month_start = prev_month_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # 排除类别：内部调整 + 其他出库
    exclude_categories = ['移库出库', '移库撤销', '库存调整', '日志回滚', '车间调拨', '良品转不良', '不良转良品', '其他出库']
    materials = Material.query.order_by(Material.material_code).all()
    data = []
    for m in materials:
        # ---- 上月用量 ----
        last_month_usage = db.session.query(func.sum(Transaction.quantity)).filter(
            Transaction.material_code == m.material_code, Transaction.type == 'out',
            Transaction.category.notin_(exclude_categories),
            Transaction.transaction_date >= last_month_start, Transaction.transaction_date <= last_month_end
        ).scalar() or 0
        # ---- 上上月用量 ----
        prev_month_usage = db.session.query(func.sum(Transaction.quantity)).filter(
            Transaction.material_code == m.material_code, Transaction.type == 'out',
            Transaction.category.notin_(exclude_categories),
            Transaction.transaction_date >= prev_month_start, Transaction.transaction_date <= prev_month_end
        ).scalar() or 0
        # ---- 上月各车间用量 ----
        workshops = ['生箔一车间', '生箔二车间', '分切一车间', '分切二车间']
        workshop_usage = {}
        for ws in workshops:
            ws_qty = db.session.query(func.sum(Transaction.quantity)).filter(
                Transaction.material_code == m.material_code, Transaction.type == 'out',
                Transaction.category.notin_(exclude_categories), Transaction.location == ws,
                Transaction.transaction_date >= last_month_start, Transaction.transaction_date <= last_month_end
            ).scalar() or 0
            workshop_usage[ws] = ws_qty or 0
        # ---- 平均用量：本月前所有用量 / 总月数 ----
        # 找到该物料最早的出库记录
        earliest = db.session.query(func.min(Transaction.transaction_date)).filter(
            Transaction.material_code == m.material_code, Transaction.type == 'out',
            Transaction.category.notin_(exclude_categories)
        ).scalar()
        avg_usage = 0
        if earliest:
            # 本月前所有用量（从最早记录到上月底）
            all_usage_before = db.session.query(func.sum(Transaction.quantity)).filter(
                Transaction.material_code == m.material_code, Transaction.type == 'out',
                Transaction.category.notin_(exclude_categories),
                Transaction.transaction_date >= earliest, Transaction.transaction_date <= last_month_end
            ).scalar() or 0
            # 总月数 = 从最早记录月份到上月的月数
            total_months = (last_month_end.year - earliest.year) * 12 + (last_month_end.month - earliest.month) + 1
            if total_months > 0:
                avg_usage = all_usage_before / total_months
        pre_purchase = max(0, last_month_usage - (m.available_qty or 0))
        data.append({
            'material_code': m.material_code, 'name': m.name,
            'specification': m.specification or '', 'unit': m.unit or '',
            'total_qty': int(m.total_qty), 'available_qty': int(m.available_qty),
            'prev_month_usage': int(prev_month_usage),
            'last_month_usage': int(last_month_usage),
            'avg_usage': round(avg_usage, 1),
            'sf1_usage': int(workshop_usage['生箔一车间']), 'sf2_usage': int(workshop_usage['生箔二车间']),
            'fq1_usage': int(workshop_usage['分切一车间']), 'fq2_usage': int(workshop_usage['分切二车间']),
            'pre_purchase': int(pre_purchase)
        })
    return jsonify(data)

@app.route('/api/purchase-assist/export')
@login_required
def export_purchase_assist():
    """导出采购辅助数据为Excel
    - 其他出库不参与统计
    - 记录两个月用量（上月、上上月）
    - 平均用量 = 本月前所有用量 / 总月数
    """
    import io as _io
    now = now_cn()
    current_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_end = current_month_start - timedelta(seconds=1)
    last_month_start = last_month_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_month_end = last_month_start - timedelta(seconds=1)
    prev_month_start = prev_month_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    exclude_categories = ['移库出库', '移库撤销', '库存调整', '日志回滚', '车间调拨', '良品转不良', '不良转良品', '其他出库']
    materials = Material.query.order_by(Material.material_code).all()
    rows = []
    for m in materials:
        last_month_usage = db.session.query(func.sum(Transaction.quantity)).filter(
            Transaction.material_code == m.material_code, Transaction.type == 'out',
            Transaction.category.notin_(exclude_categories),
            Transaction.transaction_date >= last_month_start, Transaction.transaction_date <= last_month_end
        ).scalar() or 0
        prev_month_usage = db.session.query(func.sum(Transaction.quantity)).filter(
            Transaction.material_code == m.material_code, Transaction.type == 'out',
            Transaction.category.notin_(exclude_categories),
            Transaction.transaction_date >= prev_month_start, Transaction.transaction_date <= prev_month_end
        ).scalar() or 0
        workshops = ['生箔一车间', '生箔二车间', '分切一车间', '分切二车间']
        workshop_usage = {}
        for ws in workshops:
            ws_qty = db.session.query(func.sum(Transaction.quantity)).filter(
                Transaction.material_code == m.material_code, Transaction.type == 'out',
                Transaction.category.notin_(exclude_categories), Transaction.location == ws,
                Transaction.transaction_date >= last_month_start, Transaction.transaction_date <= last_month_end
            ).scalar() or 0
            workshop_usage[ws] = ws_qty or 0
        # 平均用量
        earliest = db.session.query(func.min(Transaction.transaction_date)).filter(
            Transaction.material_code == m.material_code, Transaction.type == 'out',
            Transaction.category.notin_(exclude_categories)
        ).scalar()
        avg_usage = 0
        if earliest:
            all_usage_before = db.session.query(func.sum(Transaction.quantity)).filter(
                Transaction.material_code == m.material_code, Transaction.type == 'out',
                Transaction.category.notin_(exclude_categories),
                Transaction.transaction_date >= earliest, Transaction.transaction_date <= last_month_end
            ).scalar() or 0
            total_months = (last_month_end.year - earliest.year) * 12 + (last_month_end.month - earliest.month) + 1
            if total_months > 0:
                avg_usage = all_usage_before / total_months
        pre_purchase = max(0, last_month_usage - (m.available_qty or 0))
        rows.append({
            '物料编码': m.material_code, '物料名称': m.name,
            '规格': m.specification or '', '单位': m.unit or '',
            '总库存': int(m.total_qty), '可用库存': int(m.available_qty),
            '上上月用量': int(prev_month_usage),
            '上月用量': int(last_month_usage),
            '平均用量': round(avg_usage, 1),
            '生箔一用量': int(workshop_usage['生箔一车间']), '生箔二用量': int(workshop_usage['生箔二车间']),
            '分切一用量': int(workshop_usage['分切一车间']), '分切二用量': int(workshop_usage['分切二车间']),
            '预购量': int(pre_purchase)
        })
    df = pd.DataFrame(rows)
    filename = '采购辅助_' + now.strftime('%Y%m%d') + '.xlsx'
    output = _io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='采购辅助', index=False)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name=filename, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')



# ==================== 备份管理路由 ====================

@app.route('/backup')
@admin_required
def backup_page():
    """备份管理页面"""
    return render_template('backup.html',
                           backup_email_cfg=backup_email.get_backup_email_config(BACKUP_DIR),
                           mail_channel_ready=wechat_notify._email_ready(wechat_notify.get_email_config()))


@app.route('/api/backup-email/settings', methods=['GET', 'POST'])
@admin_required
def api_backup_email_settings():
    """读取/保存备份邮件配置（发信凭据复用消息推送的邮件通道）"""
    if request.method == 'GET':
        cfg = backup_email.get_backup_email_config(BACKUP_DIR)
        return jsonify({
            'success': True,
            'enabled': cfg['enabled'],
            'to': cfg['to'],
            'subject': cfg['subject'],
            'compress': cfg['compress'],
            'mail_ready': wechat_notify._email_ready(wechat_notify.get_email_config()),
            'mail_recipients': wechat_notify.get_email_config().get('recipients') or '',
            'last_result': LAST_BACKUP_EMAIL_RESULT,
        })
    data = request.json or {}
    wechat_notify.set_setting('backup_email_enabled', '1' if data.get('enabled') else '0')
    wechat_notify.set_setting('backup_email_to', (data.get('to') or '').strip())
    wechat_notify.set_setting('backup_email_subject', (data.get('subject') or '').strip())
    wechat_notify.set_setting('backup_email_compress', '1' if data.get('compress', True) else '0')
    log_operation('备份邮件设置', '管理员 {} 更新了备份邮件配置'.format(session.get('username', '')))
    return jsonify({'success': True})


@app.route('/api/backup-email/test', methods=['POST'])
@admin_required
def api_backup_email_test():
    """用最新备份文件发送一封测试邮件（验证附件与收件人）"""
    backups = get_backup_list()
    latest = (BACKUP_DIR / backups[0]['filename']) if backups else None
    ok, message = backup_email.send_backup_email(latest, backup_dir=BACKUP_DIR, force=True, test=True)
    log_operation('备份邮件测试', '管理员 {} 测试备份邮件：{}'.format(
        session.get('username', ''), '成功' if ok else message))
    return jsonify({'success': ok, 'message': message})


@app.route('/api/cron/daily-backup', methods=['POST', 'GET'])
def api_cron_daily_backup():
    """
    供 Cloudflare Workers Cron / PythonAnywhere Scheduled Tasks 调用的每日备份入口。
    必须配置 CRON_SECRET 并通过 Authorization: Bearer <secret> 或 X-Cron-Secret 鉴权。
    未配置密钥时一律返回 503，避免未授权触发。
    """
    import hmac
    secret = (os.environ.get('CRON_SECRET') or '').strip()
    if not secret:
        return jsonify({'success': False, 'message': '未配置 CRON_SECRET，定时触发已禁用'}), 503
    auth_header = request.headers.get('Authorization', '')
    provided = auth_header[7:].strip() if auth_header.lower().startswith('bearer ') else ''
    provided = provided or request.headers.get('X-Cron-Secret', '') or request.args.get('secret', '')
    if not hmac.compare_digest(provided, secret):
        return jsonify({'success': False, 'message': '定时触发鉴权失败'}), 403

    filename = perform_backup(manual=False)
    email_result = LAST_BACKUP_EMAIL_RESULT
    if not filename:
        return jsonify({'success': False, 'message': '数据库备份失败', 'email': email_result}), 500
    return jsonify({
        'success': True,
        'filename': filename,
        'timestamp': now_cn().isoformat(),
        'email_sent': bool(email_result.get('ok')),
        'email': email_result,
    })


@app.route('/api/backup/list')
@admin_required
def api_backup_list():
    """获取备份列表"""
    backups = get_backup_list()
    return jsonify({'success': True, 'backups': backups})


@app.route('/api/backup/manual', methods=['POST'])
@admin_required
def api_backup_manual():
    """手动执行备份"""
    filename = perform_backup(manual=True)
    if filename:
        return jsonify({'success': True, 'message': f'备份成功: {filename}', 'filename': filename})
    else:
        return jsonify({'success': False, 'message': '备份失败，请查看日志'})


@app.route('/api/backup/download/<filename>')
@admin_required
def api_backup_download(filename):
    """下载备份文件"""
    # 安全检查：防止路径遍历攻击
    if '..' in filename or not filename.startswith('warehouse_') or not filename.endswith('.db'):
        flash('非法文件名', 'danger')
        return redirect(url_for('backup_page'))
    
    backup_path = BACKUP_DIR / filename
    if not backup_path.exists():
        flash('备份文件不存在', 'danger')
        return redirect(url_for('backup_page'))
    
    return send_file(
        backup_path,
        as_attachment=True,
        download_name=filename,
        mimetype='application/x-sqlite3'
    )


@app.route('/api/backup/delete', methods=['POST'])
@admin_required
def api_backup_delete():
    """删除备份文件"""
    data = request.json
    filename = data.get('filename', '')
    
    # 安全检查
    if '..' in filename or not filename.startswith('warehouse_') or not filename.endswith('.db'):
        return jsonify({'success': False, 'message': '非法文件名'})
    
    backup_path = BACKUP_DIR / filename
    if not backup_path.exists():
        return jsonify({'success': False, 'message': '备份文件不存在'})
    
    try:
        file_size = backup_path.stat().st_size
        backup_path.unlink()
        
        # 记录日志
        log_operation('删除备份', f'删除备份文件: {filename}, 大小: {file_size/(1024*1024):.2f}MB')
        
        return jsonify({'success': True, 'message': f'已删除 {filename}'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'删除失败: {str(e)}'})

# ==================== 人员排班管理 ====================
@app.route('/schedule')
@login_required
@admin_required
def schedule_page():
    """人员排班管理页面"""
    return render_template('schedule.html')

@app.route('/api/schedule/today')
@login_required
def api_schedule_today():
    """获取今天上班人员列表（用于首页循环播放）
    只返回上班人员（白班/夜班），休息人员不显示
    """
    today = today_cn()
    schedules = WorkSchedule.query.filter_by(schedule_date=today).order_by(WorkSchedule.department, WorkSchedule.worker_name).all()
    data = [{
        'id': s.id,
        'worker_name': s.worker_name,
        'shift': s.shift or '',
        'department': s.department or '',
        'remark': s.remark or ''
    } for s in schedules if s.shift and '休息' not in s.shift and '休' not in s.shift]
    return jsonify(data)

@app.route('/api/schedule/list')
@login_required
@admin_required
def api_schedule_list():
    """获取排班列表（支持按日期范围筛选）"""
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')
    query = WorkSchedule.query
    if start_date:
        query = query.filter(WorkSchedule.schedule_date >= start_date)
    if end_date:
        query = query.filter(WorkSchedule.schedule_date <= end_date)
    query = query.order_by(WorkSchedule.schedule_date.desc(), WorkSchedule.department, WorkSchedule.worker_name)
    schedules = query.all()
    data = [{
        'id': s.id,
        'schedule_date': s.schedule_date.strftime('%Y-%m-%d'),
        'shift': s.shift or '',
        'worker_name': s.worker_name,
        'department': s.department or '',
        'remark': s.remark or '',
        'created_at': s.created_at.strftime('%Y-%m-%d %H:%M:%S') if s.created_at else ''
    } for s in schedules]
    return jsonify(data)

@app.route('/api/schedule/import', methods=['POST'])
@login_required
@admin_required
def api_schedule_import():
    """从Excel导入排班数据
    支持两种格式：
    1. 标准格式：列头为 日期、姓名、班次、部门、备注
    2. 复杂考勤表：横向日期列，纵向人员行，单元格为白/夜/休等
    """
    try:
        file = request.files.get('file')
        if not file or not allowed_file(file.filename):
            return jsonify({'success': False, 'message': '请上传有效的Excel文件'})
        
        # 先尝试作为标准格式读取
        df = pd.read_excel(file, header=None)
        
        # 检查是否为标准格式（存在'日期'列头）
        first_row_values = [str(v).strip() for v in df.iloc[0].values if pd.notna(v)]
        is_standard = '日期' in first_row_values
        
        if is_standard:
            return _import_standard_format(file)
        else:
            return _import_attendance_format(file)
            
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"排班导入失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'导入失败: {str(e)}'})


def _import_standard_format(file):
    """处理标准格式排班导入（日期、姓名、班次、部门、备注）"""
    try:
        df = pd.read_excel(file)
        required_cols = ['日期', '姓名']
        for col in required_cols:
            if col not in df.columns:
                return jsonify({'success': False, 'message': f'缺少必要列: {col}'})
        
        success_count = 0
        error_messages = []
        for idx, row in df.iterrows():
            try:
                date_val = row['日期']
                if pd.isna(date_val):
                    error_messages.append(f"第{idx+2}行：日期为空")
                    continue
                if isinstance(date_val, datetime):
                    schedule_date = date_val.date()
                elif isinstance(date_val, pd.Timestamp):
                    schedule_date = date_val.date()
                else:
                    schedule_date = datetime.strptime(str(date_val), '%Y-%m-%d').date()
                
                worker_name = str(row['姓名']).strip()
                if not worker_name:
                    error_messages.append(f"第{idx+2}行：姓名为空")
                    continue
                
                shift = str(row.get('班次', '')).strip() if pd.notna(row.get('班次')) else ''
                department = str(row.get('部门', '')).strip() if pd.notna(row.get('部门')) else ''
                remark = str(row.get('备注', '')).strip() if pd.notna(row.get('备注')) else ''
                
                # 检查是否已存在相同日期+姓名记录
                existing = WorkSchedule.query.filter_by(
                    schedule_date=schedule_date,
                    worker_name=worker_name
                ).first()
                if existing:
                    existing.shift = shift
                    existing.department = department
                    existing.remark = remark
                else:
                    ws = WorkSchedule(
                        schedule_date=schedule_date,
                        shift=shift,
                        worker_name=worker_name,
                        department=department,
                        remark=remark
                    )
                    db.session.add(ws)
                success_count += 1
            except Exception as e:
                error_messages.append(f"第{idx+2}行：{str(e)}")
        
        db.session.commit()
        log_operation('排班导入', f'成功导入{success_count}条排班记录(标准格式)')
        
        if error_messages:
            return jsonify({'success': True, 'message': f'导入完成：成功{success_count}条，失败{len(error_messages)}条', 'errors': error_messages})
        return jsonify({'success': True, 'message': f'排班导入成功，共{success_count}条'})
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"排班导入失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'导入失败: {str(e)}'})


def _import_attendance_format(file):
    """处理复杂考勤表格式：横向为日期列，纵向为人员行，单元格为白/夜/休等标记"""
    try:
        # 读取所有sheet
        xls = pd.ExcelFile(file)
        sheet_names = xls.sheet_names
        
        total_success = 0
        all_errors = []
        all_details = []
        
        for sheet_name in sheet_names:
            result = _parse_attendance_sheet(file, sheet_name)
            if result.get('success'):
                # 保存到数据库
                records = result.get('records', [])
                saved_count = 0
                for rec in records:
                    schedule_date = rec['date']
                    worker_name = rec['worker_name']
                    shift = rec.get('shift', '')
                    department = rec.get('department', '')
                    remark = rec.get('remark', '')
                    
                    existing = WorkSchedule.query.filter_by(
                        schedule_date=schedule_date,
                        worker_name=worker_name
                    ).first()
                    if existing:
                        existing.shift = shift
                        existing.department = department
                        existing.remark = remark
                    else:
                        ws = WorkSchedule(
                            schedule_date=schedule_date,
                            shift=shift,
                            worker_name=worker_name,
                            department=department,
                            remark=remark
                        )
                        db.session.add(ws)
                    saved_count += 1
                
                total_success += saved_count
                all_details.extend(result.get('details', []))
                all_errors.extend(result.get('errors', []))
            else:
                all_errors.append(f"Sheet '{sheet_name}': {result.get('message', '解析失败')}")
        
        db.session.commit()
        log_operation('排班导入', f'成功导入{total_success}条排班记录(考勤表格式,共{len(sheet_names)}个sheet)')
        
        return jsonify({
            'success': True,
            'message': f'考勤表导入完成，共{total_success}条记录',
            'details': all_details,
            'errors': all_errors if all_errors else None
        })
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"考勤表导入失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'考勤表导入失败: {str(e)}'})


def _parse_attendance_sheet(file, sheet_name):
    """解析单个考勤表Sheet"""
    try:
        # 读取sheet，不设header
        df = pd.read_excel(file, sheet_name=sheet_name, header=None)
        if df.empty:
            return {'success': False, 'message': '空sheet'}
        
        # 打印前几行用于调试
        import io as _io_
        buf = _io_.StringIO()
        df.head(20).to_string(buf)
        debug_info = buf.getvalue()
        
        # ----- 第一步：定位表头和数据区 -----
        # 查找包含'姓名'或年份(如2026)的行，作为表头行
        header_row_idx = None
        date_row_idx = None
        dept_name = ''
        year = None
        month = None
        
        for idx in range(min(15, len(df))):
            row_values = [str(v).strip() for v in df.iloc[idx].values if pd.notna(v)]
            row_str = ' '.join(row_values)
            
            # 识别部门/年份行：包含"年"和"月"
            if '年' in row_str and '月' in row_str:
                year_match = None
                month_match = None
                for v in row_values:
                    m = re.search(r'(\d{4})\s*年', v)
                    if m:
                        year = int(m.group(1))
                    m2 = re.search(r'(\d+)\s*月', v)
                    if m2:
                        month = int(m2.group(1))
            
            # 找包含"部门:"的行获取部门名称
            if '部门:' in row_str:
                for v in row_values:
                    if '部门:' in v:
                        parts = v.split('部门:')
                        if len(parts) > 1:
                            dept_name = parts[-1].strip()
            
            # 找包含"姓名"且序号列的行（表头行）
            if '姓名' in row_str and ('序号' in row_str or '日期' in row_str):
                header_row_idx = idx
                # 继续检查下一行是否是日期行
                if idx + 1 < len(df):
                    next_row = [str(v).strip() for v in df.iloc[idx + 1].values if pd.notna(v)]
                    # 检查是否包含英文月份缩写或星期
                    date_row_idx = idx + 1
        
        if header_row_idx is None:
            # 更宽松的查找：找姓名列的位置
            for idx in range(min(15, len(df))):
                row_values = [str(v).strip() for v in df.iloc[idx].values if pd.notna(v)]
                for v in row_values:
                    if '姓名' in v:
                        header_row_idx = idx
                        break
                if header_row_idx is not None:
                    break
        
        if header_row_idx is None:
            return {'success': False, 'message': '未找到表头行(包含"姓名")'}
        
        # ----- 第二步：解析日期列 -----
        # 表头行通常包含：序号、姓名、[日期列...]、统计列
        header_row = df.iloc[header_row_idx]
        
        # 找到"姓名"所在列
        name_col_idx = None
        for ci in range(len(header_row)):
            val = str(header_row.iloc[ci]).strip()
            if '姓名' in val:
                name_col_idx = ci
                break
        
        if name_col_idx is None:
            return {'success': False, 'message': '未找到"姓名"列'}
        
        # 表头行中"姓名"之后的列就是日期列（去除序号等）
        # 收集可能的日期列索引
        date_columns = {}  # col_idx -> date_obj
        date_fallback = {}  # 备用：无法解析为日期的列但可能包含班次标记
        
        # 尝试从 header_row 或 date_row_idx 行获取日期
        date_source_row = date_row_idx if date_row_idx else header_row_idx
        
        for ci in range(name_col_idx + 1, len(df.columns)):
            # 先从表头行取
            cell_val = str(df.iloc[date_source_row, ci]).strip() if ci < len(df.iloc[date_source_row]) else ''
            if not cell_val or cell_val in ('nan', ''):
                continue
            
            # 尝试解析日期
            parsed_date = None
            
            # 格式1: 数字序列（Excel序列号）
            if cell_val.replace('.', '', 1).isdigit():
                try:
                    serial = float(cell_val)
                    # Excel序列号转日期（1900年日期系统）
                    if 40000 < serial < 60000:  # 合理日期范围
                        from datetime import date as dt_date
                        excel_epoch = dt_date(1899, 12, 30)
                        parsed_date = excel_epoch + timedelta(days=int(serial))
                except:
                    pass
            
            # 格式2: 中文日期格式
            if not parsed_date:
                for fmt in ['%Y-%m-%d', '%Y/%m/%d', '%m/%d/%Y', '%Y年%m月%d日']:
                    try:
                        parsed_date = datetime.strptime(cell_val, fmt).date()
                        break
                    except:
                        pass
            
            # 格式3: 英文日期 (Mon Jun 01 2026...)
            if not parsed_date:
                try:
                    parsed_date = datetime.strptime(cell_val.split('GMT')[0].strip()[:15], '%a %b %d %Y').date()
                except:
                    pass
            
            # 格式4: 从表头的上一行获取数字序列（有的表日期在上一行是数字）
            if not parsed_date and ci < len(df.iloc[header_row_idx]):
                alt_val = str(df.iloc[header_row_idx, ci]).strip()
                if alt_val.replace('.', '', 1).isdigit():
                    try:
                        serial = float(alt_val)
                        if 40000 < serial < 60000:
                            from datetime import date as dt_date
                            excel_epoch = dt_date(1899, 12, 30)
                            parsed_date = excel_epoch + timedelta(days=int(serial))
                    except:
                        pass
            
            if parsed_date:
                # 如果有年月信息，校正日期
                if year and month:
                    try:
                        parsed_date = parsed_date.replace(year=year, month=month)
                    except:
                        pass
                date_columns[ci] = parsed_date
        
        if not date_columns:
            return {'success': False, 'message': '未找到日期列'}
        
        # 按列索引排序
        date_columns = dict(sorted(date_columns.items()))
        date_range_str = f"{min(date_columns.values())} ~ {max(date_columns.values())}"
        
        # ----- 第三步：解析人员数据 -----
        records = []
        details = []
        errors = []
        data_start = header_row_idx + 2  # 数据从表头行下两行开始（跳过日期行）
        
        for ri in range(data_start, len(df)):
            # 获取姓名
            name_val = str(df.iloc[ri, name_col_idx]).strip() if name_col_idx < len(df.columns) else ''
            if not name_val or name_val in ('nan', '', '合计', '小计', '白', '夜', '休'):
                continue
            
            # 跳过统计行（包含"四川"等非人名）
            if re.match(r'^[白夜休\s\d]+$', name_val) and len(name_val) <= 3:
                continue
            if len(name_val) > 10:
                continue  # 太长不可能是人名
            
            # 获取部门和班次类型前缀（C列可能包含常白、B等）
            dept_col_idx = name_col_idx - 1
            shift_prefix = ''
            if dept_col_idx >= 0:
                prefix_val = str(df.iloc[ri, dept_col_idx]).strip() if dept_col_idx < len(df.columns) else ''
                if prefix_val not in ('nan', '') and len(prefix_val) <= 5:
                    shift_prefix = prefix_val
            
            # 真正的部门名称
            worker_dept = dept_name or shift_prefix or ''
            
            # 该人员的排班记录数
            day_count = 0
            
            for ci, sched_date in date_columns.items():
                if ci >= len(df.columns):
                    continue
                cell_raw = df.iloc[ri, ci]
                cell_val = str(cell_raw).strip() if pd.notna(cell_raw) else ''
                
                if not cell_val or cell_val == 'nan':
                    continue
                
                # 班次映射：白->白班，夜->夜班，休->休息
                shift_type = ''
                remark_note = ''
                
                if cell_val == '白' or cell_val.startswith('白'):
                    shift_type = '白班'
                elif cell_val == '夜' or cell_val.startswith('夜'):
                    shift_type = '夜班'
                elif cell_val == '休' or cell_val == '休休':
                    shift_type = '休息'
                    remark_note = '排休'
                elif cell_val == '休':
                    shift_type = '休息'
                    remark_note = '排休'
                elif cell_val in ('/', '—', '-', ''):
                    shift_type = '休息'
                    remark_note = '公休'
                # 其他特殊符号
                elif cell_val in ('△', '×', '※', '☆', '☒', '∧', '⨂', '∽', '○', 'Φ', '＋', '◇', '＃'):
                    shift_type = '休息'
                    remark_note = cell_val
                else:
                    # 有内容但不识别的，当作白班处理
                    shift_type = '白班'
                    remark_note = cell_val
                
                records.append({
                    'date': sched_date,
                    'worker_name': name_val,
                    'shift': shift_type,
                    'department': worker_dept,
                    'remark': remark_note
                })
                day_count += 1
            
            if day_count > 0:
                details.append({
                    'worker_name': name_val,
                    'date_range': date_range_str,
                    'day_count': day_count,
                    'status': 'success'
                })
        
        return {
            'success': True,
            'records': records,
            'details': details,
            'errors': errors
        }
        
    except Exception as e:
        app.logger.error(f"Sheet '{sheet_name}'解析失败: {str(e)}", exc_info=True)
        return {'success': False, 'message': str(e)}

@app.route('/api/schedule/delete', methods=['POST'])
@login_required
@admin_required
def api_schedule_delete():
    """删除排班记录"""
    try:
        data = request.json
        record_id = data.get('id')
        if not record_id:
            return jsonify({'success': False, 'message': '参数不完整'})
        record = db.session.get(WorkSchedule, record_id)
        if not record:
            return jsonify({'success': False, 'message': '记录不存在'})
        db.session.delete(record)
        db.session.commit()
        log_operation('删除排班', f'删除排班记录: {record.worker_name} {record.schedule_date}')
        return jsonify({'success': True, 'message': '删除成功'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

@app.route('/api/schedule/clear-date', methods=['POST'])
@login_required
@admin_required
def api_schedule_clear_date():
    """清空指定日期的排班"""
    try:
        data = request.json
        date_str = data.get('date')
        if not date_str:
            return jsonify({'success': False, 'message': '请选择日期'})
        schedule_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        WorkSchedule.query.filter_by(schedule_date=schedule_date).delete()
        db.session.commit()
        log_operation('清空排班', f'清空{date_str}排班')
        return jsonify({'success': True, 'message': f'已清空{date_str}的排班'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

@app.route('/api/schedule/workers')
@login_required
@admin_required
def api_schedule_workers():
    """获取所有排班人员名单（去重）"""
    workers = db.session.query(WorkSchedule.worker_name).distinct().order_by(WorkSchedule.worker_name).all()
    return jsonify([w[0] for w in workers])

@app.route('/api/schedule/template')
@login_required
@admin_required
def api_schedule_template():
    """下载排班导入模板"""
    wb = Workbook()
    ws = wb.active
    ws.title = "排班模板"
    headers = ['日期', '姓名', '班次', '部门', '备注']
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True)
        cell.fill = PatternFill(start_color="ADD8E6", end_color="ADD8E6", fill_type="solid")
        cell.alignment = Alignment(horizontal='center')
    # 示例数据
    example = [
        ['2026-07-01', '张三', '白班', '生箔车间', ''],
        ['2026-07-01', '李四', '夜班', '分切车间', '组长'],
        ['2026-07-02', '王五', '白班', '生箔车间', ''],
    ]
    for ri, row_data in enumerate(example, start=2):
        for ci, val in enumerate(row_data, start=1):
            ws.cell(row=ri, column=ci, value=val)
    ws.column_dimensions['A'].width = 15
    ws.column_dimensions['B'].width = 12
    ws.column_dimensions['C'].width = 10
    ws.column_dimensions['D'].width = 15
    ws.column_dimensions['E'].width = 20
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name='排班导入模板.xlsx', mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

# ==================== 登录后模块选择 ====================
def _dashboard_endpoint():
    """根据用户权限返回应跳转的 dashboard 端点名"""
    user_id = session.get('user_id')
    if not user_id:
        return 'login'
    user = db.session.get(User, user_id)
    if not user:
        return 'login'
    return 'dashboard'


# ==================== PWA 路由 ====================

@app.route('/sw.js')
def service_worker():
    """从根路径提供 Service Worker，使其能控制全站"""
    sw_path = Path(app.static_folder) / 'sw.js'
    response = send_file(sw_path, mimetype='application/javascript')
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['Service-Worker-Allowed'] = '/'
    return response

@app.route('/manifest.json')
def manifest():
    """从根路径提供 PWA manifest"""
    return send_file(Path(app.static_folder) / 'manifest.json', mimetype='application/manifest+json')

@app.route('/offline')
def offline():
    """离线页面"""
    return render_template('base.html'), 200

@app.context_processor
def inject_mobile_info():
    """注入移动端检测信息到模板"""
    ua = request.headers.get('User-Agent', '').lower() if has_request_context() else ''
    is_mobile = bool(re.search(r'mobile|android|iphone|ipod|blackberry|opera mini|iemobile', ua))
    return {'is_mobile': is_mobile}

# ==================== 自动备份钩子 ====================
@app.before_request
def _auto_backup_hook():
    """请求触发的惰性每日备份（PythonAnywhere 环境下替代常驻调度器）"""
    # 静态资源请求无需检查
    if request.endpoint == 'static':
        return
    maybe_auto_backup()


# 启动定时备份调度器（仅当显式设置 ENABLE_BACKUP_SCHEDULER=1 时启用，适用于自有服务器）
if os.environ.get('ENABLE_BACKUP_SCHEDULER') == '1':
    scheduler = init_scheduler()
else:
    scheduler = None
    print("ℹ️ 使用惰性自动备份模式（适合 PythonAnywhere）")


if __name__ == '__main__':
    # 本地开发启动入口；PythonAnywhere 通过 wsgi.py 加载，不会执行到这里
    cert_dir = os.path.dirname(os.path.abspath(__file__))
    cert_file = os.path.join(cert_dir, 'cert.pem')
    key_file = os.path.join(cert_dir, 'key.pem')
    host = os.environ.get('HOST', '0.0.0.0')
    port = int(os.environ.get('PORT', '3001'))
    if os.path.exists(cert_file) and os.path.exists(key_file):
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(cert_file, key_file)
        print("=" * 50)
        print("🔒 HTTPS 已启用")
        print(f"   本机访问: https://127.0.0.1:{port}")
        print("   手机访问: https://<本机IP>:{port}".replace('{port}', str(port)))
        print("   ⚠️ 首次访问需在浏览器中信任证书")
        print("=" * 50)
        app.run(debug=False, host=host, port=port, ssl_context=ssl_ctx)
    else:
        print("⚠️ 未找到 cert.pem/key.pem，以 HTTP 模式启动")
        print("   扫码功能需要 HTTPS，请运行 generate_cert.sh 生成证书")
        app.run(debug=False, host=host, port=port)
