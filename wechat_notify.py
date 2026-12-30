# -*- coding: utf-8 -*-
"""
多通道低库存消息推送（不再依赖企业微信群机器人）。

支持通道：
  1. inbox      站内消息中心（写 notifications 表，导航栏铃铛提示）
  2. wecom_app  企业微信自建应用消息（corpid + secret + agentid 推送给指定成员/部门）
  3. email      邮件推送（SMTP 或 HTTPS API，支持多收件人；免费版 PythonAnywhere 走 API）
  4. webhook    企业微信群机器人（旧通道，保留兼容，默认不启用）

推送规则（以物料「总库存 total_qty」为准）：
  - 库存变为 0         -> 「物料编码 物料名称 规格  物料已用完，请及时补充」
  - 库存降到 0~10 之间 -> 「物料编码 物料名称 规格  物料库存不足10pcs，请关注物料采购」

只在库存档位发生变化时推送（normal/low/empty），避免每次操作都刷屏；
档位恢复到 normal 后再次跌落会重新提醒。

配置优先级：环境变量 > 后台设置页保存的数据库配置。

PythonAnywhere 说明：
  免费账户只允许 HTTP(S) 出站到官方 allowlist，通用 SMTP 主机会被拒绝连接。
  因此提供 mail_transport=api 模式，通过 HTTPS 调用 Resend / SendGrid 发信
  （api.resend.com / api.sendgrid.com 均在免费账户 allowlist 中）。
  付费账户不受出站限制，可继续使用默认的 smtp 模式。
"""
import os
import json
import time
import base64
import mimetypes
import smtplib
import ssl
import threading
import urllib.request
import urllib.error
import urllib.parse
from email import encoders
from email.mime.base import MIMEBase
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import Header

from models import db, Material, AppSetting, StockAlertState, Notification
from timeutil import now_cn

LOW_STOCK_THRESHOLD = 10
STATUS_NORMAL = 'normal'
STATUS_LOW = 'low'
STATUS_EMPTY = 'empty'

CHANNEL_INBOX = 'inbox'
CHANNEL_WECOM_APP = 'wecom_app'
CHANNEL_EMAIL = 'email'
CHANNEL_WEBHOOK = 'webhook'
CHANNELS = [
    (CHANNEL_INBOX, '站内消息中心'),
    (CHANNEL_WECOM_APP, '企业微信应用消息'),
    (CHANNEL_EMAIL, '邮件推送'),
    (CHANNEL_WEBHOOK, '企业微信群机器人（旧）'),
]
VALID_CHANNELS = {key for key, _ in CHANNELS}
# 默认开启站内消息 + 邮件外发（Cloudflare / PythonAnywhere 部署场景）
DEFAULT_CHANNELS = [CHANNEL_INBOX, CHANNEL_EMAIL]

MAIL_TRANSPORT_SMTP = 'smtp'
MAIL_TRANSPORT_API = 'api'
MAIL_API_PROVIDERS = {
    'resend': {
        'label': 'Resend',
        'endpoint': 'https://api.resend.com/emails',
        'check_url': 'https://api.resend.com/domains',
    },
    'sendgrid': {
        'label': 'SendGrid',
        'endpoint': 'https://api.sendgrid.com/v3/mail/send',
        'check_url': 'https://api.sendgrid.com/v3/user/profile',
    },
}

WECOM_TOKEN_URL = 'https://qyapi.weixin.qq.com/cgi-bin/gettoken'
WECOM_SEND_URL = 'https://qyapi.weixin.qq.com/cgi-bin/message/send'
DEFAULT_WEBHOOK_PREFIX = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key='

_token_cache = {'token': None, 'expires_at': 0}
_token_lock = threading.Lock()


# ==================== 配置读写 ====================
def get_setting(key, default=''):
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


def get_channels():
    raw = (os.environ.get('NOTIFY_CHANNELS') or '').strip()
    if not raw:
        raw = get_setting('notify_channels', '') or ''
    if not raw:
        return list(DEFAULT_CHANNELS)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            channels = [c for c in parsed if c in VALID_CHANNELS]
            return channels if channels else list(DEFAULT_CHANNELS)
    except (ValueError, TypeError):
        pass
    channels = [c.strip() for c in raw.replace('，', ',').split(',') if c.strip() in VALID_CHANNELS]
    return channels if channels else list(DEFAULT_CHANNELS)


def set_channels(channels):
    clean = [c for c in channels if c in VALID_CHANNELS]
    set_setting('notify_channels', json.dumps(clean))


def is_enabled():
    env_val = os.environ.get('WECHAT_NOTIFY_ENABLED')
    if env_val is not None:
        return env_val.strip().lower() not in ('0', 'false', 'no', 'off')
    return (get_setting('wechat_notify_enabled', '1') or '1').strip().lower() not in ('0', 'false', 'no', 'off')


def uses_env_config():
    keys = ('NOTIFY_CHANNELS', 'WECOM_CORPID', 'WECOM_SECRET', 'WECOM_AGENTID',
            'WECOM_TOUSER', 'WECHAT_WEBHOOK_URL', 'WECHAT_WEBHOOK_KEY',
            'MAIL_SMTP_HOST', 'MAIL_USERNAME', 'MAIL_PASSWORD', 'MAIL_RECIPIENTS',
            'MAIL_TRANSPORT', 'MAIL_API_PROVIDER', 'MAIL_API_KEY', 'MAIL_FROM_EMAIL',
            'BACKUP_EMAIL_ENABLED', 'BACKUP_EMAIL_TO', 'BACKUP_EMAIL_SUBJECT')
    return any((os.environ.get(k) or '').strip() for k in keys)


def is_pythonanywhere():
    """是否运行在 PythonAnywhere（Web 应用环境会注入 PYTHONANYWHERE_DOMAIN）"""
    return bool((os.environ.get('PYTHONANYWHERE_DOMAIN') or '').strip() or
                (os.environ.get('PYTHONANYWHERE_SITE') or '').strip())


# 企业微信自建应用配置
def get_wecom_config():
    return {
        'corpid': _env_or_setting('WECOM_CORPID', 'wecom_corpid'),
        'secret': _env_or_setting('WECOM_SECRET', 'wecom_secret'),
        'agentid': _env_or_setting('WECOM_AGENTID', 'wecom_agentid'),
        'touser': _env_or_setting('WECOM_TOUSER', 'wecom_touser', '@all'),
        'toparty': _env_or_setting('WECOM_TOPARTY', 'wecom_toparty'),
    }


# 邮件推送配置
def get_email_config():
    default_transport = MAIL_TRANSPORT_API if is_pythonanywhere() else MAIL_TRANSPORT_SMTP
    return {
        'transport': _env_or_setting('MAIL_TRANSPORT', 'mail_transport', default_transport),
        'smtp_host': _env_or_setting('MAIL_SMTP_HOST', 'mail_smtp_host'),
        'smtp_port': _env_or_setting('MAIL_SMTP_PORT', 'mail_smtp_port', '465'),
        'use_ssl': _env_or_setting('MAIL_USE_SSL', 'mail_use_ssl', '1'),
        'username': _env_or_setting('MAIL_USERNAME', 'mail_username'),
        'password': _env_or_setting('MAIL_PASSWORD', 'mail_password'),
        'sender_name': _env_or_setting('MAIL_SENDER_NAME', 'mail_sender_name', '仓库管理系统'),
        'recipients': _env_or_setting('MAIL_RECIPIENTS', 'mail_recipients'),
        # HTTPS API 模式（PythonAnywhere 免费账户适用）
        'api_provider': _env_or_setting('MAIL_API_PROVIDER', 'mail_api_provider', 'resend'),
        'api_key': _env_or_setting('MAIL_API_KEY', 'mail_api_key'),
        'from_email': _env_or_setting('MAIL_FROM_EMAIL', 'mail_from_email'),
    }


# 旧群机器人配置（兼容）
def get_webhook_url():
    env_url = (os.environ.get('WECHAT_WEBHOOK_URL') or '').strip()
    if env_url:
        return env_url
    key = (os.environ.get('WECHAT_WEBHOOK_KEY') or '').strip()
    if key:
        return DEFAULT_WEBHOOK_PREFIX + key
    return (get_setting('wechat_webhook_url', '') or '').strip()


# ==================== HTTP 工具 ====================
def _post_json(url, payload):
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        url, data=data,
        headers={'Content-Type': 'application/json; charset=utf-8'},
        method='POST'
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode('utf-8', errors='replace'))


# ==================== 通道：站内消息中心 ====================
def send_inbox(content, title='库存提醒', level='info', material_id=None,
               dispatch_status='none', created_ids=None):
    """写入站内消息。dispatch_status 默认 none：库存提醒的外发由 send_messages 统一处理，
    避免待外发队列重复推送；管理员手工新建的消息默认 pending。"""
    try:
        item = Notification(
            title=title, content=content, level=level,
            material_id=material_id, is_read=False,
            dispatch_status=dispatch_status, created_at=now_cn()
        )
        db.session.add(item)
        db.session.commit()
        if created_ids is not None:
            created_ids.append(item.id)
        return True, '已写入站内消息中心'
    except Exception as e:
        db.session.rollback()
        return False, '站内消息写入失败：{}'.format(e)


def unread_count():
    try:
        return Notification.query.filter_by(is_read=False).count()
    except Exception:
        return 0


def recent_notifications(limit=20, include_read=False):
    """获取最新站内消息，供首页滚动展示。表不存在时安全返回空列表。"""
    try:
        query = Notification.query
        if not include_read:
            query = query.filter_by(is_read=False)
        return query.order_by(Notification.created_at.desc()).limit(limit).all()
    except Exception:
        return []


def mark_read(notification_id=None, all_unread=False):
    query = Notification.query.filter_by(is_read=False)
    if not all_unread:
        if not notification_id:
            return 0
        query = query.filter_by(id=notification_id)
    count = 0
    for item in query.all():
        item.is_read = True
        item.read_at = now_cn()
        count += 1
    db.session.commit()
    return count


# ==================== 通道：邮件推送 ====================
def _split_recipients(value):
    """收件人支持逗号、分号、竖线、中文分号分隔"""
    for sep in (';', '；', '|', '，', ','):
        value = value.replace(sep, ',')
    return [x.strip() for x in value.split(',') if x.strip()]


def _smtp_advice(host, port, use_ssl, exc):
    """根据异常类型和错误码给出针对性的中文排查建议"""
    text = '{}'.format(exc)
    lower = text.lower()
    if is_pythonanywhere() and any(k in lower for k in ('refused', 'timed out', 'timeout', 'errno 111', 'errno 101')):
        return ('PythonAnywhere 免费账户不允许连接外部 SMTP 服务器，请在推送设置中把邮件传输方式改为'
                '「HTTPS API（适合免费版）」并配置 Resend / SendGrid；付费账户可继续使用 SMTP。'
                '原始错误：' + text)
    # 腾讯企业邮箱（exmail）/ QQ 邮箱的常见认证坑
    is_tencent = 'exmail' in (host or '').lower() or 'qq.com' in (host or '').lower()
    if '535' in text or 'authentication' in lower or 'auth' in lower and 'fail' in lower:
        if is_tencent:
            return ('认证失败：腾讯企业邮箱/QQ邮箱不能用登录密码，需在邮箱设置里开启 SMTP 后使用'
                    '「授权码 / 客户端专用密码」；用户名必须填完整邮箱地址。原始错误：' + text)
        return '认证失败：请检查邮箱账号与授权码是否正确。原始错误：' + text
    if '550' in text or '553' in text or 'sender' in lower or 'from' in lower:
        return ('发件人被拒：发件邮箱必须与登录账号一致，且收件人地址需有效。原始错误：' + text)
    if use_ssl and port == 587:
        return '端口与加密方式不匹配：587 端口应选「STARTTLS」，465 端口才选「SSL/TLS」。原始错误：' + text
    if not use_ssl and port == 465:
        return '端口与加密方式不匹配：465 端口应选「SSL/TLS」。原始错误：' + text
    return text


def _api_email_advice(provider, code, detail):
    """把邮件 API 的常见错误码翻译成中文排查建议"""
    text = (detail or '')[:500]
    if code in (401, 403):
        return 'API Key 无效或权限不足，请核对 Key 是否正确（原始错误：{}）'.format(text)
    if code == 422:
        return ('请求被拒绝：请确认发件邮箱已在服务商处完成域名/身份验证，且收件人格式正确'
                '（原始错误：{}）'.format(text))
    if code == 429:
        return '触发服务商频率限制，请稍后重试（原始错误：{}）'.format(text)
    if is_pythonanywhere():
        return ('通过 {} API 发送失败（HTTP {}）。PythonAnywhere 免费账户仅能访问官方 allowlist，'
                '请确认服务商域名在允许列表中。原始错误：{}'.format(provider, code, text))
    return '邮件 API 返回 HTTP {}：{}'.format(code, text)


MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # Resend / SendGrid 单附件上限约 10MB


def _load_attachments(attachments):
    """统一附件格式为 [{'filename': str, 'data': bytes, 'type': str}]，超过大小上限直接报错"""
    if not attachments:
        return []
    if isinstance(attachments, (str, os.PathLike)) or isinstance(attachments, tuple):
        attachments = [attachments]
    result = []
    for item in attachments:
        if isinstance(item, dict):
            filename = item.get('filename') or ''
            if 'data' in item and item['data'] is not None:
                data = item['data'] if isinstance(item['data'], bytes) else str(item['data']).encode('utf-8')
            else:
                path = item.get('path')
                if not path:
                    continue
                with open(path, 'rb') as f:
                    data = f.read()
                filename = filename or os.path.basename(str(path))
        elif isinstance(item, (tuple, list)) and len(item) >= 1:
            path = item[0]
            with open(path, 'rb') as f:
                data = f.read()
            filename = str(item[1]) if len(item) > 1 and item[1] else os.path.basename(str(path))
        else:
            path = str(item)
            with open(path, 'rb') as f:
                data = f.read()
            filename = os.path.basename(path)
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError('附件 {} 超过 10MB 上限（{:.2f}MB）'.format(
                filename, len(data) / (1024 * 1024)))
        mime_type = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
        result.append({'filename': os.path.basename(filename), 'data': data, 'type': mime_type})
    return result


def send_email_api(content, subject='库存提醒', config=None, attachments=None, recipients_override=None):
    """通过 HTTPS 邮件 API 发送（适配 PythonAnywhere 免费账户），返回 (success, message)"""
    config = config or get_email_config()
    provider = (config.get('api_provider') or 'resend').strip().lower()
    if provider not in MAIL_API_PROVIDERS:
        return False, '不支持的邮件 API 服务商：{}'.format(provider)
    api_key = (config.get('api_key') or '').strip()
    if not api_key:
        return False, '未配置邮件 API Key'
    recipients = _split_recipients(recipients_override if recipients_override is not None
                                   else (config.get('recipients') or ''))
    if not recipients:
        return False, '未配置收件人邮箱'
    sender_email = (config.get('from_email') or '').strip()
    if '@' not in sender_email:
        return False, '发件邮箱必须填写完整地址（含 @ 及域名），当前为：' + (sender_email or '空')
    sender_name = (config.get('sender_name') or '仓库管理系统').strip()
    from_header = '{} <{}>'.format(sender_name, sender_email)
    try:
        files = _load_attachments(attachments)
    except Exception as e:
        return False, '附件读取失败：{}'.format(e)
    api_attachments = [
        {'filename': f['filename'], 'content': base64.b64encode(f['data']).decode('ascii'),
         'type': f['type']}
        for f in files
    ]

    if provider == 'resend':
        payload = {
            'from': from_header,
            'to': recipients,
            'subject': subject,
            'text': content,
        }
        if api_attachments:
            payload['attachments'] = api_attachments
    else:  # sendgrid
        payload = {
            'personalizations': [{'to': [{'email': addr} for addr in recipients]}],
            'from': {'email': sender_email, 'name': sender_name},
            'subject': subject,
            'content': [{'type': 'text/plain', 'value': content}],
        }
        if api_attachments:
            payload['attachments'] = api_attachments

    url = MAIL_API_PROVIDERS[provider]['endpoint']
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={
            'Authorization': 'Bearer {}'.format(api_key),
            'Content-Type': 'application/json; charset=utf-8',
        },
        method='POST'
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        return True, '发送成功（{} API）'.format(MAIL_API_PROVIDERS[provider]['label'])
    except urllib.error.HTTPError as e:
        detail = ''
        try:
            detail = e.read().decode('utf-8', errors='replace')
        except Exception:
            pass
        return False, _api_email_advice(provider, e.code, detail)
    except Exception as e:
        if is_pythonanywhere():
            return False, ('无法连接 {} API。PythonAnywhere 免费账户只允许访问 allowlist 中的站点，'
                           '请确认该域名已获允许；付费账户不受此限制。原始错误：{}'.format(provider, e))
        return False, '邮件 API 发送失败：{}'.format(e)


def send_email(content, subject='库存提醒', config=None, attachments=None, recipients_override=None):
    """发送邮件：SMTP（SSL/STARTTLS）或 HTTPS API，支持附件，返回 (success, message)"""
    config = config or get_email_config()
    transport = str(config.get('transport') or MAIL_TRANSPORT_SMTP).strip().lower()
    if transport in ('api', 'https', 'http'):
        return send_email_api(content, subject, config, attachments=attachments,
                              recipients_override=recipients_override)
    host = (config.get('smtp_host') or '').strip()
    if not host:
        return False, '未配置 SMTP 服务器地址'
    username = (config.get('username') or '').strip()
    password = (config.get('password') or '').strip()
    if not username or not password:
        return False, '未配置邮箱账号或授权码'
    recipients = _split_recipients(recipients_override if recipients_override is not None
                                   else (config.get('recipients') or ''))
    if not recipients:
        return False, '未配置收件人邮箱'
    # 用户名必须是完整邮箱地址（腾讯/企业邮箱的硬性要求）
    if '@' not in username:
        return False, '邮箱账号必须填写完整地址（含 @ 及域名），当前为：' + username
    try:
        port = int(config.get('smtp_port') or 465)
    except (ValueError, TypeError):
        port = 465
    use_ssl = str(config.get('use_ssl', '1')).strip().lower() not in ('0', 'false', 'no', 'off', 'starttls')

    sender = username
    server = None
    try:
        files = _load_attachments(attachments)
        msg = MIMEMultipart()
        msg['From'] = '{} <{}>'.format(
            Header(config.get('sender_name') or '仓库管理系统', 'utf-8'), sender)
        msg['To'] = ', '.join(recipients)
        msg['Subject'] = Header(subject, 'utf-8')
        msg.attach(MIMEText(content, 'plain', 'utf-8'))
        main_type, sub_type = 'application', 'octet-stream'
        for f in files:
            part = MIMEBase(main_type, sub_type)
            part.set_payload(f['data'])
            encoders.encode_base64(part)
            part.add_header('Content-Disposition', 'attachment', filename=f['filename'])
            part.set_type(f['type'])
            msg.attach(part)

        context = ssl.create_default_context()
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=10, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=10)
            server.ehlo()
            try:
                server.starttls(context=context)
                server.ehlo()
            except smtplib.SMTPNotSupportedError:
                pass  # 服务器未开启 STARTTLS，退回明文
        server.login(username, password)
        server.sendmail(sender, recipients, msg.as_string())
        return True, '发送成功'
    except smtplib.SMTPAuthenticationError as e:
        return False, _smtp_advice(host, port, use_ssl, e)
    except (smtplib.SMTPException, OSError) as e:
        return False, _smtp_advice(host, port, use_ssl, e)
    except Exception as e:
        return False, '邮件发送失败：{}'.format(e)
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass


# ==================== 通道：企业微信自建应用 ====================
def get_access_token(config=None, force_refresh=False):
    """获取并缓存 access_token（有效期 7200 秒，提前 60 秒刷新）"""
    config = config or get_wecom_config()
    if not config['corpid'] or not config['secret']:
        return None, '未配置企业微信 CorpID 或 Secret'
    now = time.time()
    if not force_refresh and _token_cache['token'] and now < _token_cache['expires_at'] - 60:
        return _token_cache['token'], None

    with _token_lock:
        now = time.time()
        if not force_refresh and _token_cache['token'] and now < _token_cache['expires_at'] - 60:
            return _token_cache['token'], None
        url = '{}?corpid={}&corpsecret={}'.format(
            WECOM_TOKEN_URL,
            urllib.parse.quote(config['corpid']),
            urllib.parse.quote(config['secret'])
        )
        try:
            with urllib.request.urlopen(url, timeout=8) as resp:
                result = json.loads(resp.read().decode('utf-8', errors='replace'))
        except Exception as e:
            return None, '获取 access_token 失败：{}'.format(e)
        if result.get('errcode') not in (0, None):
            return None, '获取 access_token 失败：{} {}'.format(result.get('errcode'), result.get('errmsg', ''))
        token = result.get('access_token')
        if not token:
            return None, '获取 access_token 失败：响应中无 access_token'
        _token_cache['token'] = token
        _token_cache['expires_at'] = now + int(result.get('expires_in') or 7200)
        return token, None


def send_wecom_app(content, config=None, retry=True):
    """通过企业微信自建应用发送消息给指定成员/部门"""
    config = config or get_wecom_config()
    if not config['agentid']:
        return False, '未配置企业微信 AgentID'
    token, err = get_access_token(config)
    if err:
        return False, err
    payload = {
        'touser': config['touser'] or '@all',
        'msgtype': 'text',
        'agentid': int(config['agentid']) if str(config['agentid']).isdigit() else config['agentid'],
        'text': {'content': content},
        'safe': 0
    }
    if config['toparty']:
        payload['toparty'] = config['toparty']
    try:
        result = _post_json('{}?access_token={}'.format(WECOM_SEND_URL, token), payload)
    except Exception as e:
        return False, '企业微信应用消息发送失败：{}'.format(e)
    if result.get('errcode') == 0:
        return True, '发送成功'
    # token 失效时刷新一次重试
    if retry and result.get('errcode') in (40014, 42001, 42007):
        token, err = get_access_token(config, force_refresh=True)
        if err:
            return False, err
        try:
            result = _post_json('{}?access_token={}'.format(WECOM_SEND_URL, token), payload)
        except Exception as e:
            return False, '企业微信应用消息发送失败：{}'.format(e)
        if result.get('errcode') == 0:
            return True, '发送成功'
    return False, '企业微信返回错误：{} {}'.format(result.get('errcode'), result.get('errmsg', ''))


# ==================== 通道：旧群机器人（兼容） ====================
def send_text(content, webhook=None):
    url = (webhook or get_webhook_url() or '').strip()
    if not url:
        return False, '未配置企业微信群机器人 Webhook 地址'
    if not url.startswith(('http://', 'https://')):
        return False, 'Webhook 地址必须以 http:// 或 https:// 开头'
    try:
        result = _post_json(url, {'msgtype': 'text', 'text': {'content': content}})
        if result.get('errcode') == 0:
            return True, '发送成功'
        return False, '企业微信返回错误：{} {}'.format(result.get('errcode'), result.get('errmsg', ''))
    except Exception as e:
        return False, '发送失败：{}'.format(e)


# ==================== 统一分发 ====================
def _chunk_items(items, limit=1800):
    """把多条提醒分组，按 UTF-8 字节数控制长度，保留原始 item 以便关联消息 ID"""
    chunks, current, size = [], [], 0
    for item in items:
        line = item['message']
        line_size = len(line.encode('utf-8')) + 1
        if current and size + line_size > limit:
            chunks.append(current)
            current, size = [], 0
        current.append(item)
        size += line_size
    if current:
        chunks.append(current)
    return chunks


def _chunk_messages(items, limit=1800):
    """兼容旧接口：返回合并后的文本列表"""
    return ['\n'.join(it['message'] for it in group) for group in _chunk_items(items, limit)]


def send_messages(items):
    """
    items: [{'message': str, 'title': str, 'level': str, 'material_id': int}]
    返回成功推送的通道数（用于日志）；外发结果与失败原因同步写入消息中心外发记录。
    """
    if not items or not is_enabled():
        return 0
    channels = get_channels()
    success = 0
    created_ids = []

    if CHANNEL_INBOX in channels:
        ok_total = 0
        for idx, item in enumerate(items):
            before = len(created_ids)
            ok, _ = send_inbox(
                item['message'],
                title=item.get('title') or '库存提醒',
                level=item.get('level') or 'info',
                material_id=item.get('material_id'),
                dispatch_status='none',
                created_ids=created_ids
            )
            if ok and len(created_ids) > before:
                item['_notification_id'] = created_ids[-1]
            ok_total += 1 if ok else 0
        if ok_total:
            success += 1

    external = [c for c in channels if c in (CHANNEL_WECOM_APP, CHANNEL_EMAIL, CHANNEL_WEBHOOK)]
    if external:
        from notification_dispatch import record_external_results, _channel_recipients, get_outbound_config
        cfg = get_outbound_config()
        chunks = _chunk_items(items)
        for channel in external:
            chunk_ok = 0
            recipients = _channel_recipients(channel, cfg)
            for group in chunks:
                chunk = '\n'.join(it['message'] for it in group)
                if channel == CHANNEL_WECOM_APP:
                    ok, info = send_wecom_app(chunk)
                elif channel == CHANNEL_EMAIL:
                    ok, info = send_email(chunk, subject='【仓库管理系统】库存提醒')
                else:
                    ok, info = send_text(chunk)
                if ok:
                    chunk_ok += 1
                else:
                    print('[notify] {} 推送失败: {}'.format(channel, info))
                # 将库存提醒的外发结果/失败原因记录到对应站内消息
                try:
                    ids = [it.get('_notification_id') for it in group if it.get('_notification_id')]
                    record_external_results(ids, channel, ok, info,
                                            recipients=recipients, operator='system')
                except Exception as e:
                    print('[notify] 外发结果记录失败: {}'.format(e))
            if chunk_ok:
                success += 1
    return success


def _email_ready(config):
    if str(config.get('transport') or MAIL_TRANSPORT_SMTP).strip().lower() in ('api', 'https', 'http'):
        return bool(config.get('api_key') and config.get('from_email') and config.get('recipients'))
    return bool(config.get('smtp_host') and config.get('username') and config.get('password')
                and config.get('recipients'))


def _email_hint(config):
    if str(config.get('transport') or MAIL_TRANSPORT_SMTP).strip().lower() in ('api', 'https', 'http'):
        return 'HTTPS API：需配置 API Key、已验证发件邮箱与收件人（适合 PythonAnywhere 免费版）'
    return 'SMTP：需配置服务器、邮箱账号、授权码与收件人（PythonAnywhere 免费版不适用）'


def channel_status():
    """返回各通道的配置就绪状态，供设置页展示"""
    config = get_wecom_config()
    mail = get_email_config()
    return {
        'inbox': {'enabled': CHANNEL_INBOX in get_channels(), 'ready': True,
                  'hint': '无需额外配置，登录系统即可查看'},
        'wecom_app': {
            'enabled': CHANNEL_WECOM_APP in get_channels(),
            'ready': bool(config['corpid'] and config['secret'] and config['agentid']),
            'hint': '需配置 CorpID / Secret / AgentID'
        },
        'email': {
            'enabled': CHANNEL_EMAIL in get_channels(),
            'ready': _email_ready(mail),
            'hint': _email_hint(mail),
        },
        'webhook': {
            'enabled': CHANNEL_WEBHOOK in get_channels(),
            'ready': bool(get_webhook_url()),
            'hint': '旧版群机器人通道，需 Webhook 地址'
        }
    }


def _diagnose_email_api(config):
    """诊断 HTTPS API 邮件配置：配置完整性 -> 域名连通性 -> Key 校验"""
    provider = (config.get('api_provider') or 'resend').strip().lower()
    if provider not in MAIL_API_PROVIDERS:
        return False, '不支持的邮件 API 服务商：{}'.format(provider)
    info = MAIL_API_PROVIDERS[provider]
    api_key = (config.get('api_key') or '').strip()
    from_email = (config.get('from_email') or '').strip()
    recipients = _split_recipients(config.get('recipients') or '')
    if not api_key:
        return False, '未配置邮件 API Key'
    if '@' not in from_email:
        return False, '发件邮箱必须填写完整地址，当前为：' + (from_email or '空')
    if not recipients:
        return False, '未配置收件人邮箱'
    lines = ['传输方式：HTTPS API（{}）'.format(info['label']),
             '发件人：{}'.format(from_email),
             '收件人：{}'.format(', '.join(recipients))]
    host = urllib.parse.urlparse(info['endpoint']).hostname
    import socket
    try:
        s = socket.create_connection((host, 443), timeout=8)
        s.close()
        lines.append('① 网络连接：成功（{}:443）'.format(host))
    except Exception as e:
        lines.append('① 网络连接：失败 - {}'.format(e))
        if is_pythonanywhere():
            lines.append('   提示：PythonAnywhere 免费账户仅能访问 allowlist 中的站点，')
            lines.append('   api.resend.com 与 api.sendgrid.com 均在允许列表中；付费账户无限制。')
        return False, '\n'.join(lines)

    req = urllib.request.Request(info['check_url'], headers={
        'Authorization': 'Bearer {}'.format(api_key)})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        lines.append('② API Key 校验：成功')
        lines.append('')
        lines.append('配置正确，可以发送邮件。若发件域名尚未验证，请先在服务商后台完成验证。')
        return True, '\n'.join(lines)
    except urllib.error.HTTPError as e:
        detail = ''
        try:
            detail = e.read().decode('utf-8', errors='replace')
        except Exception:
            pass
        lines.append('② API Key 校验：失败 - HTTP {} {}'.format(e.code, detail[:300]))
        lines.append('   建议：核对 API Key，并确认发件邮箱已完成域名/身份验证。')
        return False, '\n'.join(lines)
    except Exception as e:
        lines.append('② API Key 校验：失败 - {}'.format(e))
        return False, '\n'.join(lines)


def diagnose_email():
    """分步诊断邮件配置，返回 (success, 详细报告)，不真正发送邮件"""
    config = get_email_config()
    if str(config.get('transport') or MAIL_TRANSPORT_SMTP).strip().lower() in ('api', 'https', 'http'):
        return _diagnose_email_api(config)
    host = (config.get('smtp_host') or '').strip()
    username = (config.get('username') or '').strip()
    password = (config.get('password') or '').strip()
    lines = []
    if not host:
        return False, '未配置 SMTP 服务器地址'
    if not username or not password:
        return False, '未配置邮箱账号或授权码'
    if '@' not in username:
        return False, '邮箱账号必须填写完整地址（含 @ 及域名），当前为：' + username
    try:
        port = int(config.get('smtp_port') or 465)
    except (ValueError, TypeError):
        port = 465
    use_ssl = str(config.get('use_ssl', '1')).strip().lower() not in ('0', 'false', 'no', 'off', 'starttls')
    lines.append('服务器：{}:{}（{}）'.format(host, port, 'SSL/TLS' if use_ssl else 'STARTTLS/明文'))
    lines.append('账号：{}'.format(username))

    # 1) TCP 连通性
    import socket
    try:
        s = socket.create_connection((host, port), timeout=8)
        s.close()
        lines.append('① 网络连接：成功')
    except Exception as e:
        lines.append('① 网络连接：失败 - {}'.format(e))
        lines.append('   建议：检查服务器地址/端口是否正确，以及服务器出站网络是否放行该端口')
        return False, '\n'.join(lines)

    # 2) TLS 握手 + 登录
    server = None
    try:
        context = ssl.create_default_context()
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=10, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=10)
            server.ehlo()
            try:
                server.starttls(context=context)
                server.ehlo()
            except smtplib.SMTPNotSupportedError:
                lines.append('   提示：服务器不支持 STARTTLS，已按明文继续')
        lines.append('② 加密握手：成功')
    except Exception as e:
        lines.append('② 加密握手：失败 - {}'.format(e))
        lines.append('   建议：SSL/TLS 对应 465 端口，STARTTLS/明文对应 25 或 587 端口，请核对')
        return False, '\n'.join(lines)

    try:
        server.login(username, password)
        lines.append('③ 邮箱登录：成功')
        lines.append('')
        lines.append('配置正确，可以正常发送邮件。')
        return True, '\n'.join(lines)
    except Exception as e:
        lines.append('③ 邮箱登录：失败 - {}'.format(e))
        if 'exmail' in host.lower() or 'qq.com' in host.lower():
            lines.append('   建议：腾讯企业邮箱/QQ邮箱需在邮箱设置中开启 SMTP 服务，')
            lines.append('   并使用「授权码 / 客户端专用密码」代替登录密码；账号须为完整邮箱地址。')
        else:
            lines.append('   建议：核对账号密码，部分邮箱需要使用应用专用密码而非登录密码。')
        return False, '\n'.join(lines)
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass


def send_test():
    if not is_enabled():
        return False, '消息推送已关闭，请先启用'
    channels = get_channels()
    if not channels:
        return False, '未启用任何推送通道'
    content = '【仓库管理系统】消息推送测试：收到即表示配置成功。'
    results = []
    any_ok = False
    if CHANNEL_INBOX in channels:
        ok, info = send_inbox(content, title='推送测试', level='info')
        any_ok = any_ok or ok
        results.append('站内消息：' + ('成功' if ok else info))
    if CHANNEL_WECOM_APP in channels:
        ok, info = send_wecom_app(content)
        any_ok = any_ok or ok
        results.append('企业微信应用：' + ('成功' if ok else info))
    if CHANNEL_EMAIL in channels:
        ok, info = send_email(content, subject='【仓库管理系统】推送测试')
        any_ok = any_ok or ok
        results.append('邮件：' + ('成功' if ok else info))
    if CHANNEL_WEBHOOK in channels:
        ok, info = send_text(content)
        any_ok = any_ok or ok
        results.append('群机器人：' + ('成功' if ok else info))
    return any_ok, '；'.join(results)


# ==================== 库存提醒 ====================
def _status_of(qty):
    try:
        qty = float(qty or 0)
    except (TypeError, ValueError):
        qty = 0
    if qty <= 0:
        return STATUS_EMPTY
    if qty < LOW_STOCK_THRESHOLD:
        return STATUS_LOW
    return STATUS_NORMAL


def _message_of(material, status):
    parts = [str(material.material_code or ''), str(material.name or ''), str(material.specification or '')]
    prefix = ' '.join(p for p in parts if p)
    if status == STATUS_EMPTY:
        return '{}  物料已用完，请及时补充'.format(prefix)
    return '{}  物料库存不足{}pcs，请关注物料采购'.format(prefix, LOW_STOCK_THRESHOLD)


def _title_of(status):
    return '物料已用完' if status == STATUS_EMPTY else '物料库存不足10pcs'


def seed_all_materials():
    """初始化：为已有物料静默建立状态基线，避免首次部署时存量低库存物料集中刷屏"""
    added = 0
    for m in Material.query.all():
        if StockAlertState.query.filter_by(material_id=m.id).first():
            continue
        db.session.add(StockAlertState(
            material_id=m.id,
            status=_status_of(m.total_qty),
            last_notified_at=None
        ))
        added += 1
    db.session.commit()
    return added


def check_and_notify(material_ids):
    """检查发生变更的物料，档位落入低库存/用完时推送。返回推送的物料条数。"""
    if not material_ids or not is_enabled() or not get_channels():
        return 0
    try:
        ids = list({int(i) for i in material_ids if i})
    except (TypeError, ValueError):
        return 0
    if not ids:
        return 0

    materials = Material.query.filter(Material.id.in_(ids)).all()
    if not materials:
        return 0

    to_send = []
    try:
        for m in materials:
            status = _status_of(m.total_qty)
            state = StockAlertState.query.filter_by(material_id=m.id).first()
            if state is None:
                # 新物料首次被监测：只建立基线，不推送
                db.session.add(StockAlertState(material_id=m.id, status=status, last_notified_at=None))
                continue
            if state.status == status:
                continue
            state.status = status
            state.last_notified_at = now_cn()
            if status in (STATUS_LOW, STATUS_EMPTY):
                to_send.append({
                    'message': _message_of(m, status),
                    'title': _title_of(status),
                    'level': status,
                    'material_id': m.id
                })
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    if to_send:
        send_messages(to_send)
    return len(to_send)
