# -*- coding: utf-8 -*-
"""
消息中心外发调度。

能力：
  1. 选择指定消息或触发所有待外发消息（pending / failed / partial），调用外发入口；
  2. 外发入口支持现有通道（email / wecom_app / webhook）以及可配置自定义 Webhook；
  3. 逐条记录发送结果与失败原因到 notification_dispatches 表，并更新消息外发状态；
  4. 所有密钥/凭据仅从环境变量或管理员配置的数据库设置读取，日志与接口返回一律脱敏，
     代码中不硬编码任何敏感信息。

环境变量（优先级高于数据库设置）：
  OUTBOUND_ENABLED           是否允许外发，默认 1
  OUTBOUND_CHANNELS          外发通道列表（逗号或 JSON），例如 email,custom_webhook
  OUTBOUND_WEBHOOK_URL       自定义外发入口 URL（HTTPS 推荐）
  OUTBOUND_WEBHOOK_SECRET    自定义外发入口签名密钥（可选，HMAC-SHA256）
  OUTBOUND_AUTO_DISPATCH     新建管理员消息后是否自动外发，默认 0
"""
import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from models import db, AppSetting, Notification, NotificationDispatch
from timeutil import now_cn
import wechat_notify

OUTBOUND_CHANNELS = [
    ('email', '邮件推送（现有通道）'),
    ('wecom_app', '企业微信应用消息（现有通道）'),
    ('webhook', '企业微信群机器人（现有通道）'),
    ('custom_webhook', '自定义 Webhook 外发入口'),
]
VALID_OUTBOUND_CHANNELS = {key for key, _ in OUTBOUND_CHANNELS}
PENDING_STATUSES = ('pending', 'failed', 'partial')
RESULT_TEXT_LIMIT = 2000
EMAIL_RE = re.compile(r'([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})')


def get_setting(key, default=''):
    """读取数据库设置（与 wechat_notify 共用 app_settings 表）"""
    try:
        row = db.session.get(AppSetting, key)
        if row and row.value is not None:
            return row.value
    except Exception:
        pass
    return default


def set_setting(key, value):
    row = db.session.get(AppSetting, key)
    if row is None:
        db.session.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    db.session.commit()


def _env_or_setting(env_key, setting_key, default=''):
    env_val = (os.environ.get(env_key) or '').strip()
    if env_val:
        return env_val
    return (get_setting(setting_key, default) or '').strip()


def _flag(value, default=True):
    raw = str(value if value is not None else '').strip().lower()
    if not raw:
        return default
    return raw not in ('0', 'false', 'no', 'off')


def _parse_channels(raw):
    if not raw:
        return []
    if isinstance(raw, (list, tuple, set)):
        return [c for c in raw if c in VALID_OUTBOUND_CHANNELS]
    text = str(raw).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [c for c in parsed if c in VALID_OUTBOUND_CHANNELS]
    except (ValueError, TypeError):
        pass
    return [c.strip() for c in text.replace('，', ',').split(',')
            if c.strip() in VALID_OUTBOUND_CHANNELS]


def mask_url(url):
    """隐藏 URL 中的查询参数、片段与用户信息，避免 Webhook Key 泄漏到日志或页面"""
    if not url:
        return ''
    try:
        parsed = urllib.parse.urlparse(str(url).strip())
        host = parsed.hostname or ''
        if parsed.username:
            host = '***@' + host
        netloc = host + (':{}'.format(parsed.port) if parsed.port else '')
        path = parsed.path or '/'
        return '{}://{}{}'.format(parsed.scheme or 'https', netloc, path)
    except Exception:
        return '<无效地址>'


def mask_recipients(value):
    """脱敏收件人：邮箱隐藏本地名、URL 隐藏 query、其余文本限长"""
    text = str(value or '').strip()
    if not text:
        return ''
    text = EMAIL_RE.sub(lambda m: '{}***@{}'.format(m.group(1)[:1], m.group(2)), text)
    if '://' in text:
        text = mask_url(text)
    return text[:480]


def get_outbound_config():
    """读取外发配置；返回中不包含任何密钥明文，只给出是否已配置标记"""
    enabled = _flag(_env_or_setting('OUTBOUND_ENABLED', 'outbound_enabled', '1'), True)
    auto_dispatch = _flag(_env_or_setting('OUTBOUND_AUTO_DISPATCH', 'outbound_auto_dispatch', '0'), False)
    raw_channels = _env_or_setting('OUTBOUND_CHANNELS', 'outbound_channels', '')
    if raw_channels:
        channels = _parse_channels(raw_channels)
    else:
        # 未显式配置时沿用消息推送已启用的外部通道
        channels = [c for c in wechat_notify.get_channels() if c in VALID_OUTBOUND_CHANNELS]
    webhook_url = _env_or_setting('OUTBOUND_WEBHOOK_URL', 'outbound_webhook_url', '')
    is_env = bool((os.environ.get('OUTBOUND_WEBHOOK_URL') or '').strip() or
                  (os.environ.get('OUTBOUND_CHANNELS') or '').strip())
    return {
        'enabled': enabled,
        'auto_dispatch': auto_dispatch,
        'channels': channels,
        'webhook_url': webhook_url,
        'webhook_url_masked': mask_url(webhook_url),
        'webhook_secret_configured': bool((os.environ.get('OUTBOUND_WEBHOOK_SECRET') or '').strip()),
        'channel_status': wechat_notify.channel_status(),
        'uses_env_config': is_env,
        'channel_options': OUTBOUND_CHANNELS,
    }


def save_outbound_settings(data):
    """保存管理员在外发设置中可修改的项；密钥仅接受环境变量，不从表单持久化"""
    channels = _parse_channels(data.get('channels') or [])
    webhook_url = (data.get('webhook_url') or '').strip()
    if webhook_url and not webhook_url.startswith(('http://', 'https://')):
        return False, '自定义外发地址必须以 http:// 或 https:// 开头'
    set_setting('outbound_enabled', '1' if data.get('enabled', True) else '0')
    set_setting('outbound_auto_dispatch', '1' if data.get('auto_dispatch') else '0')
    set_setting('outbound_channels', json.dumps(channels))
    set_setting('outbound_webhook_url', webhook_url)
    return True, '外发设置已保存（签名密钥请通过环境变量 OUTBOUND_WEBHOOK_SECRET 配置）'


def _channel_recipients(channel, config, recipients_override=None):
    if channel == 'email':
        mail = wechat_notify.get_email_config()
        return mask_recipients(recipients_override or mail.get('recipients') or '默认邮件收件人')
    if channel == 'wecom_app':
        wecom = wechat_notify.get_wecom_config()
        return mask_recipients(wecom.get('touser') or '@all')
    if channel == 'webhook':
        return mask_url(wechat_notify.get_webhook_url()) or '群机器人'
    if channel == 'custom_webhook':
        return mask_url(config.get('webhook_url')) or '自定义入口'
    return ''


def send_custom_webhook(notification, config):
    """调用可配置的自定义外发入口；支持 HMAC-SHA256 请求签名"""
    url = (config.get('webhook_url') or '').strip()
    if not url:
        return False, '未配置自定义外发地址（OUTBOUND_WEBHOOK_URL 或后台设置）'
    if not url.startswith(('http://', 'https://')):
        return False, '自定义外发地址必须以 http:// 或 https:// 开头'
    payload = {
        'event': 'notification.dispatch',
        'notification_id': notification.id,
        'title': notification.title or '',
        'content': notification.content or '',
        'level': notification.level or 'info',
        'created_at': notification.created_at.isoformat() if notification.created_at else '',
    }
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    headers = {
        'Content-Type': 'application/json; charset=utf-8',
        'User-Agent': 'Warehouse-Notification-Dispatch/1.0',
    }
    secret = (os.environ.get('OUTBOUND_WEBHOOK_SECRET') or '').strip()
    if secret:
        signature = hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()
        headers['X-Warehouse-Signature'] = 'sha256=' + signature
    req = urllib.request.Request(url, data=body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
            status = resp.status
    except urllib.error.HTTPError as e:
        detail = ''
        try:
            detail = e.read().decode('utf-8', errors='replace')
        except Exception:
            pass
        return False, '自定义外发入口返回 HTTP {}：{}'.format(e.code, detail[:500])
    except Exception as e:
        return False, '自定义外发入口请求失败：{}'.format(e)

    # 兼容返回 JSON 业务错误码的外发服务
    if raw.strip().startswith(('{', '[')):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for code_key in ('errcode', 'code', 'status_code'):
                    code = parsed.get(code_key)
                    if isinstance(code, int) and code not in (0, 200):
                        return False, '自定义外发入口返回错误 {}={}：{}'.format(
                            code_key, code, parsed.get('errmsg') or parsed.get('message') or '')[:500]
        except ValueError:
            pass
    if 200 <= status < 300:
        return True, '发送成功（自定义入口 HTTP {}）'.format(status)
    return False, '自定义外发入口返回异常状态 HTTP {}'.format(status)


def _call_channel(channel, notification, config, recipients_override=None):
    title = notification.title or '仓库管理系统通知'
    content = notification.content or ''
    if channel == 'email':
        return wechat_notify.send_email(content, subject=title,
                                        recipients_override=recipients_override)
    if channel == 'wecom_app':
        return wechat_notify.send_wecom_app('【{}】\n{}'.format(title, content))
    if channel == 'webhook':
        return wechat_notify.send_text('【{}】\n{}'.format(title, content))
    if channel == 'custom_webhook':
        return send_custom_webhook(notification, config)
    return False, '未知外发通道：{}'.format(channel)


def _save_dispatch_record(notification_id, channel, ok, info, recipients, operator):
    row = NotificationDispatch(
        notification_id=notification_id,
        channel=channel,
        status='success' if ok else 'failed',
        result=(info or '')[:RESULT_TEXT_LIMIT],
        recipients=(recipients or '')[:480],
        sent_by=(operator or 'system')[:80],
        created_at=now_cn(),
    )
    db.session.add(row)
    db.session.commit()
    return row


def _update_notification_status(notification, results, operator=None):
    """根据通道结果汇总更新消息外发状态与失败摘要"""
    total = len(results)
    ok_count = sum(1 for r in results if r['success'])
    if total == 0:
        return 'none'
    if ok_count == total:
        status = 'sent'
    elif ok_count > 0:
        status = 'partial'
    else:
        status = 'failed'
    errors = ['{}: {}'.format(r['channel'], r['message']) for r in results if not r['success']]
    notification.dispatch_status = status
    notification.dispatched_at = now_cn()
    notification.last_dispatch_error = '；'.join(errors)[:RESULT_TEXT_LIMIT] if errors else None
    db.session.commit()
    return status


def dispatch_notification(notification, channels=None, force=False, operator='admin',
                          recipients_override=None, config=None):
    """外发单条消息，逐通道记录发送结果与失败原因"""
    config = config or get_outbound_config()
    if not config['enabled']:
        return {'notification_id': notification.id, 'status': 'skipped',
                'reason': '消息外发已关闭', 'results': []}
    target_channels = _parse_channels(channels) if channels else list(config['channels'])
    if not target_channels:
        return {'notification_id': notification.id, 'status': 'skipped',
                'reason': '未配置任何外发通道', 'results': []}
    if not force and notification.dispatch_status == 'sent' and NotificationDispatch.query.filter_by(
            notification_id=notification.id, status='success').first():
        return {'notification_id': notification.id, 'status': 'skipped',
                'reason': '该消息已外发成功（force=true 可重发）', 'results': []}

    results = []
    for channel in target_channels:
        recipients = _channel_recipients(channel, config, recipients_override)
        try:
            ok, info = _call_channel(channel, notification, config, recipients_override)
        except Exception as e:
            ok, info = False, '外发异常：{}'.format(e)
        info = str(info or '')[:RESULT_TEXT_LIMIT]
        try:
            _save_dispatch_record(notification.id, channel, ok, info, recipients, operator)
        except Exception as e:
            db.session.rollback()
            info = '{}；发送结果记录失败：{}'.format(info, e)
            ok = False if not ok else ok
        results.append({'channel': channel, 'success': bool(ok),
                        'message': info, 'recipients': recipients})
    status = _update_notification_status(notification, results, operator)
    return {'notification_id': notification.id, 'title': notification.title or '',
            'status': status, 'results': results,
            'error': notification.last_dispatch_error or ''}


def dispatch_messages(ids=None, all_pending=False, limit=100, channels=None, force=False,
                      operator='admin', recipients_override=None, config=None):
    """批量外发：按 ID 选择，或触发全部待外发消息"""
    config = config or get_outbound_config()
    query = Notification.query
    if all_pending:
        items = query.filter(Notification.dispatch_status.in_(PENDING_STATUSES)) \
            .order_by(Notification.created_at.asc()).limit(max(1, min(int(limit), 500))).all()
    elif ids:
        clean_ids = []
        for value in ids:
            try:
                clean_ids.append(int(value))
            except (TypeError, ValueError):
                continue
        if not clean_ids:
            return {'success': False, 'message': '消息 ID 格式错误', 'total': 0, 'items': []}
        items = query.filter(Notification.id.in_(clean_ids)).order_by(Notification.id.asc()).all()
    else:
        return {'success': False, 'message': '请选择消息或指定 all_pending=true', 'total': 0, 'items': []}

    if not items:
        return {'success': True, 'message': '没有需要外发的消息', 'total': 0, 'items': [],
                'sent': 0, 'partial': 0, 'failed': 0, 'skipped': 0}
    summary = {'total': len(items), 'sent': 0, 'partial': 0, 'failed': 0, 'skipped': 0}
    results = []
    for item in items:
        outcome = dispatch_notification(item, channels=channels, force=force, operator=operator,
                                        recipients_override=recipients_override, config=config)
        status = outcome.get('status', 'skipped')
        if status in summary:
            summary[status] += 1
        results.append(outcome)
    summary.update({'success': True, 'items': results})
    return summary


def pending_count():
    try:
        return Notification.query.filter(Notification.dispatch_status.in_(PENDING_STATUSES)).count()
    except Exception:
        return 0


def get_dispatch_logs(limit=50):
    """查询最近外发日志（含消息标题、脱敏收件人与失败原因）"""
    try:
        rows = db.session.query(NotificationDispatch, Notification.title) \
            .outerjoin(Notification, Notification.id == NotificationDispatch.notification_id) \
            .order_by(NotificationDispatch.created_at.desc(), NotificationDispatch.id.desc()) \
            .limit(max(1, min(int(limit), 200))).all()
        return [{
            'id': row.id,
            'notification_id': row.notification_id,
            'title': title or '',
            'channel': row.channel,
            'status': row.status,
            'result': row.result or '',
            'recipients': row.recipients or '',
            'sent_by': row.sent_by or '',
            'created_at': row.created_at.strftime('%Y-%m-%d %H:%M:%S') if row.created_at else '',
        } for row, title in rows]
    except Exception:
        return []


def record_external_results(notification_ids, channel, ok, info, recipients='', operator='system'):
    """供库存提醒等既有推送流程复用：只写外发日志，不把自动提醒重新放入待发队列"""
    ids = [int(i) for i in (notification_ids or []) if i is not None]
    if not ids:
        return
    masked = mask_recipients(recipients)
    for nid in ids:
        try:
            _save_dispatch_record(nid, channel, ok, info, masked, operator)
        except Exception:
            db.session.rollback()
