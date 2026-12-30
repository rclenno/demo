from flask_sqlalchemy import SQLAlchemy
from datetime import datetime
import json

from timeutil import now_cn, today_cn

db = SQLAlchemy()

user_roles = db.Table('user_roles',
    db.Column('user_id', db.Integer, db.ForeignKey('users.id'), primary_key=True),
    db.Column('role_id', db.Integer, db.ForeignKey('roles.id'), primary_key=True)
)

class Role(db.Model):
    __tablename__ = 'roles'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    description = db.Column(db.String(200))

class User(db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    name = db.Column(db.String(100), default='')
    role = db.Column(db.String(20), default='user')
    permissions = db.Column(db.Text, default='{}')
    # ==================== 溶铜模块访问权限 ====================
    # rt_module: 0/False=仅原项目（默认），1/True=同时具备“溶铜”模块访问权限
    # admin 用户不受此限制，默认拥有两个模块的访问权
    rt_module = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=now_cn)
    roles = db.relationship('Role', secondary=user_roles, backref=db.backref('users', lazy='dynamic'))

    def get_permissions(self):
        if self.permissions:
            return json.loads(self.permissions)
        return {}

    def set_permissions(self, perm_dict):
        self.permissions = json.dumps(perm_dict)

    def has_permission(self, perm_key):
        perms = self.get_permissions()
        return perms.get(perm_key, False)

    def can_access_rt(self):
        """是否可访问“溶铜”模块：管理员默认True；普通用户看rt_module字段"""
        if self.role == 'admin':
            return True
        return bool(self.rt_module)

class Material(db.Model):
    __tablename__ = 'materials'
    id = db.Column(db.Integer, primary_key=True)
    material_code = db.Column(db.String(50), unique=True, nullable=False)
    material_category = db.Column(db.String(100))
    category_detail = db.Column(db.String(100))
    name = db.Column(db.String(200), nullable=False)
    specification = db.Column(db.String(200))
    unit = db.Column(db.String(20))
    total_qty = db.Column(db.Float, default=0)
    available_qty = db.Column(db.Float, default=0)
    sf1_qty = db.Column(db.Float, default=0)
    sf2_qty = db.Column(db.Float, default=0)
    fq1_qty = db.Column(db.Float, default=0)
    fq2_qty = db.Column(db.Float, default=0)
    defective_qty = db.Column(db.Float, default=0)
    safety_stock = db.Column(db.Float, default=0)
    location = db.Column(db.String(100))  # 预设库位
    created_at = db.Column(db.DateTime, default=now_cn)
    updated_at = db.Column(db.DateTime, default=now_cn, onupdate=now_cn)
    # 关联库存（一对一）
    inventory = db.relationship('Inventory', backref='material', uselist=False)
    # 关联出库记录
    out_records = db.relationship('OutRecord', backref='material', lazy='dynamic')
class Inventory(db.Model):
    """库存表"""
    __tablename__ = 'inventories'
    id = db.Column(db.Integer, primary_key=True)
    material_id = db.Column(db.Integer, db.ForeignKey('materials.id'), unique=True)
    total_qty = db.Column(db.Float, default=0)          # 总库存
    available_qty = db.Column(db.Float, default=0)      # 可用库存
    defective_qty = db.Column(db.Float, default=0)      # 不良库存
    location_detail = db.Column(db.Text, default='')    # 车间库存明细（文本描述）
    cargo_locations = db.Column(db.Text, default='')    # 货位信息，如 "A区:100, B区:200"
class OutRecord(db.Model):
    """出库记录表（用于统计用量）"""
    __tablename__ = 'out_records'
    id = db.Column(db.Integer, primary_key=True)
    material_id = db.Column(db.Integer, db.ForeignKey('materials.id'), nullable=False)
    quantity = db.Column(db.Float, nullable=False)      # 出库数量
    out_date = db.Column(db.DateTime, nullable=False, default=now_cn, index=True)
    remark = db.Column(db.String(200))

class Transaction(db.Model):
    __tablename__ = 'transactions'
    id = db.Column(db.Integer, primary_key=True)
    transaction_no = db.Column(db.String(50))
    material_code = db.Column(db.String(50), nullable=False)
    type = db.Column(db.String(10))  # in / out
    category = db.Column(db.String(50))
    quantity = db.Column(db.Float, nullable=False)
    location = db.Column(db.String(50))      # 车间位置
    storage_location = db.Column(db.String(100))  # 自定义库位
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    remark = db.Column(db.String(200))
    transaction_date = db.Column(db.DateTime, default=now_cn)

class AppSetting(db.Model):
    """系统配置（键值对），用于保存企业微信机器人 Webhook 等配置"""
    __tablename__ = 'app_settings'
    key = db.Column(db.String(80), primary_key=True)
    value = db.Column(db.Text)


class StockAlertState(db.Model):
    """物料库存提醒状态：记录每个物料最近一次提醒时的库存档位，避免重复推送
    status: normal(>=10) / low(0~10) / empty(0)
    """
    __tablename__ = 'stock_alert_states'
    id = db.Column(db.Integer, primary_key=True)
    material_id = db.Column(db.Integer, db.ForeignKey('materials.id'), unique=True, nullable=False, index=True)
    status = db.Column(db.String(20), default='normal')
    last_notified_at = db.Column(db.DateTime)
    material = db.relationship('Material', backref=db.backref('alert_state', uselist=False))


class Notification(db.Model):
    """站内消息：低库存/用完提醒、测试消息等，用户登录后在消息中心查看"""
    __tablename__ = 'notifications'
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200))
    content = db.Column(db.Text)
    level = db.Column(db.String(20), default='info')  # low / empty / info
    material_id = db.Column(db.Integer, db.ForeignKey('materials.id'), nullable=True)
    is_read = db.Column(db.Boolean, default=False, index=True)
    created_at = db.Column(db.DateTime, default=now_cn, index=True)
    read_at = db.Column(db.DateTime)
    # 手工发布/编辑的消息记录操作人，自动推送的消息这些字段为空
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    updated_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    updated_at = db.Column(db.DateTime)
    # 消息中心外发状态：pending(待外发) / sent(已外发) / partial(部分成功) / failed(外发失败) / none(无需外发)
    dispatch_status = db.Column(db.String(20), default='pending', index=True)
    dispatched_at = db.Column(db.DateTime)
    last_dispatch_error = db.Column(db.Text)


class NotificationDispatch(db.Model):
    """消息中心外发日志：逐条记录每次外发的目标通道、结果与失败原因（不保存密钥）"""
    __tablename__ = 'notification_dispatches'
    id = db.Column(db.Integer, primary_key=True)
    notification_id = db.Column(db.Integer, db.ForeignKey('notifications.id'), nullable=False, index=True)
    channel = db.Column(db.String(40), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='failed')  # success / failed
    result = db.Column(db.Text)          # 成功信息或失败原因
    recipients = db.Column(db.String(500))  # 脱敏后的收件人/目标地址
    sent_by = db.Column(db.String(80))   # 触发人（管理员用户名 / cron / cli）
    created_at = db.Column(db.DateTime, default=now_cn, index=True)


class OperationLog(db.Model):
    __tablename__ = 'operation_logs'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    username = db.Column(db.String(80))
    action = db.Column(db.String(100))
    details = db.Column(db.Text)
    ip_address = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=now_cn)

class InventoryCheck(db.Model):
    __tablename__ = 'inventory_checks'
    id = db.Column(db.Integer, primary_key=True)
    check_no = db.Column(db.String(50), unique=True, nullable=False)
    check_type = db.Column(db.String(20))  # full / spot
    status = db.Column(db.String(20), default='draft')
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'))
    created_at = db.Column(db.DateTime, default=now_cn)
    completed_at = db.Column(db.DateTime)
    remark = db.Column(db.String(200))

class InventoryCheckItem(db.Model):
    __tablename__ = 'inventory_check_items'
    id = db.Column(db.Integer, primary_key=True)
    check_id = db.Column(db.Integer, db.ForeignKey('inventory_checks.id'))
    material_code = db.Column(db.String(50), nullable=False)
    material_name = db.Column(db.String(200))
    specification = db.Column(db.String(200))
    unit = db.Column(db.String(20))
    system_qty = db.Column(db.Float, default=0)
    counted_qty = db.Column(db.Float, default=0)
    diff_qty = db.Column(db.Float, default=0)
    location = db.Column(db.String(100))
    status = db.Column(db.String(20), default='pending')
    counted_at = db.Column(db.DateTime)
    counted_by = db.Column(db.Integer, db.ForeignKey('users.id'))
    remark = db.Column(db.String(200))

class Roller(db.Model):
    __tablename__ = 'roller'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    receive_date = db.Column(db.Date, nullable=False)
    code = db.Column(db.String(50), nullable=False, unique=True)
    name = db.Column(db.String(100), nullable=False)
    spec = db.Column(db.String(50), nullable=False)
    grind_count = db.Column(db.Integer, default=0)
    is_qualified = db.Column(db.String(20), default='合格')
    hardness = db.Column(db.String(50))
    runout = db.Column(db.String(50))
    straightness = db.Column(db.String(50))
    roughness = db.Column(db.String(50))
    thickness = db.Column(db.String(50))
    surface_quality = db.Column(db.String(100))
    receiver = db.Column(db.String(50))
    remark1 = db.Column(db.String(100))
    remark2 = db.Column(db.String(200))
    inspection_image = db.Column(db.Text)
    status = db.Column(db.String(20), default='available')

    def to_dict(self):
        images = []
        if self.inspection_image:
            try:
                images = json.loads(self.inspection_image)
            except (json.JSONDecodeError, TypeError):
                images = [self.inspection_image] if self.inspection_image else []
        return {
            'id': self.id,
            'receive_date': self.receive_date.strftime('%Y-%m-%d') if self.receive_date else '',
            'code': self.code,
            'name': self.name,
            'spec': self.spec,
            'grind_count': self.grind_count,
            'is_qualified': self.is_qualified,
            'hardness': self.hardness or '',
            'runout': self.runout or '',
            'straightness': self.straightness or '',
            'roughness': self.roughness or '',
            'thickness': self.thickness or '',
            'surface_quality': self.surface_quality or '',
            'receiver': self.receiver or '',
            'remark1': self.remark1 or '',
            'remark2': self.remark2 or '',
            'inspection_image': self.inspection_image or '',
            'inspection_images': images,
            'status': self.status
        }

class RunningRecord(db.Model):
    __tablename__ = 'running_record'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    code = db.Column(db.String(50), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    spec = db.Column(db.String(50), nullable=False)
    machine_no = db.Column(db.String(20))
    responsible_person = db.Column(db.String(50))
    start_time = db.Column(db.DateTime, nullable=False)
    theoretical_end_time = db.Column(db.DateTime)
    actual_end_time = db.Column(db.DateTime)
    original_hardness = db.Column(db.String(50))
    original_runout = db.Column(db.String(50))
    original_straightness = db.Column(db.String(50))
    original_roughness = db.Column(db.String(50))
    original_thickness = db.Column(db.String(50))
    original_surface_quality = db.Column(db.String(100))
    original_is_qualified = db.Column(db.String(20))
    original_grind_count = db.Column(db.Integer)
    original_remark1 = db.Column(db.String(100))
    original_remark2 = db.Column(db.String(200))
    original_inspection_image = db.Column(db.Text)

    def to_dict(self):
        now = now_cn()
        run_days = (now - self.start_time).days if self.start_time else 0
        overdue_days = (now - self.start_time).days - 30
        overdue_display = '' if overdue_days <= 0 else str(overdue_days)
        return {
            'id': self.id,
            'code': self.code,
            'name': self.name,
            'spec': self.spec,
            'machine_no': self.machine_no or '',
            'responsible_person': self.responsible_person or '',
            'start_time': self.start_time.strftime('%Y-%m-%d %H:%M:%S') if self.start_time else '',
            'theoretical_end_time': self.theoretical_end_time.strftime('%Y-%m-%d') if self.theoretical_end_time else '',
            'actual_end_time': self.actual_end_time.strftime('%Y-%m-%d') if self.actual_end_time else '',
            'run_days': run_days,
            'overdue_days': overdue_display
        }

class GrindingDetail(db.Model):
    __tablename__ = 'grinding_detail'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    code = db.Column(db.String(50), nullable=False, unique=True)
    name = db.Column(db.String(100), nullable=False)
    spec = db.Column(db.String(50), nullable=False)
    send_date = db.Column(db.Date, nullable=False)
    grind_count = db.Column(db.Integer, default=0)
    original_hardness = db.Column(db.String(50))
    original_runout = db.Column(db.String(50))
    original_straightness = db.Column(db.String(50))
    original_roughness = db.Column(db.String(50))
    original_thickness = db.Column(db.String(50))
    original_surface_quality = db.Column(db.String(100))
    original_is_qualified = db.Column(db.String(20))
    original_remark1 = db.Column(db.String(100))
    original_remark2 = db.Column(db.String(200))
    original_inspection_image = db.Column(db.Text)

    def to_dict(self):
        grinding_days = (today_cn() - self.send_date).days
        return {
            'id': self.id,
            'code': self.code,
            'name': self.name,
            'spec': self.spec,
            'send_date': self.send_date.strftime('%Y-%m-%d') if self.send_date else '',
            'grinding_days': grinding_days,
            'grind_count': self.grind_count
        }

class WorkSchedule(db.Model):
    """人员排班表"""
    __tablename__ = 'work_schedules'
    id = db.Column(db.Integer, primary_key=True)
    schedule_date = db.Column(db.Date, nullable=False, index=True)
    shift = db.Column(db.String(20), default='')  # 班次：白班/夜班
    worker_name = db.Column(db.String(50), nullable=False)
    department = db.Column(db.String(50), default='')
    remark = db.Column(db.String(200), default='')
    created_at = db.Column(db.DateTime, default=now_cn)
