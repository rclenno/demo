# -*- coding: utf-8 -*-
"""
每日数据库备份邮件发送模块。

复用 wechat_notify 的邮件通道配置（SMTP 或 Resend/SendGrid HTTPS API），
把 SQLite 在线备份文件 gzip 压缩后作为附件发到指定邮箱。

配置优先级：环境变量 > 后台 app_settings 表。
  BACKUP_EMAIL_ENABLED   是否随备份自动发邮件（默认 1）
  BACKUP_EMAIL_TO        备份收件人（多个用逗号/分号分隔；留空则回退到邮件通道收件人）
  BACKUP_EMAIL_SUBJECT   邮件主题
  BACKUP_EMAIL_COMPRESS  是否 gzip 压缩（默认 1）
"""
import gzip
import os
import shutil
import tempfile
from pathlib import Path

import wechat_notify
from timeutil import now_cn

DEFAULT_SUBJECT = '【仓库管理系统】每日数据库备份'
_LAST_SENT_MARKER_NAME = '.last_backup_email_date'


def get_backup_email_config(backup_dir=None):
    """读取备份邮件配置"""
    return {
        'enabled': wechat_notify._env_or_setting(
            'BACKUP_EMAIL_ENABLED', 'backup_email_enabled', '1'
        ).strip().lower() not in ('0', 'false', 'no', 'off'),
        'to': wechat_notify._env_or_setting('BACKUP_EMAIL_TO', 'backup_email_to', ''),
        'subject': wechat_notify._env_or_setting(
            'BACKUP_EMAIL_SUBJECT', 'backup_email_subject', DEFAULT_SUBJECT
        ),
        'compress': wechat_notify._env_or_setting(
            'BACKUP_EMAIL_COMPRESS', 'backup_email_compress', '1'
        ).strip().lower() not in ('0', 'false', 'no', 'off'),
        'marker': Path(backup_dir) / _LAST_SENT_MARKER_NAME if backup_dir else None,
    }


def _already_sent_today(marker):
    if not marker or not marker.exists():
        return False
    try:
        return marker.read_text(encoding='utf-8').strip() == now_cn().strftime('%Y-%m-%d')
    except Exception:
        return False


def _mark_sent_today(marker):
    if not marker:
        return
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(now_cn().strftime('%Y-%m-%d'), encoding='utf-8')
    except Exception:
        pass


def compress_file(src_path, dst_path=None):
    """gzip 压缩备份文件，返回压缩后路径"""
    src = Path(src_path)
    if dst_path:
        dst = Path(dst_path)
    else:
        fd, tmp_name = tempfile.mkstemp(prefix='warehouse_mail_', suffix=src.name + '.gz')
        os.close(fd)
        dst = Path(tmp_name)
    with open(src, 'rb') as f_in, gzip.open(dst, 'wb', compresslevel=6) as f_out:
        shutil.copyfileobj(f_in, f_out)
    return dst


def send_backup_email(backup_path, backup_dir=None, force=False, test=False):
    """
    发送数据库备份邮件。

    :param backup_path: 备份 .db 文件路径
    :param backup_dir: 用于读写「今日已发送」标记的目录（默认取 backup_path 父目录）
    :param force: 为 True 时忽略「今日已发送」去重（手动测试/补发）
    :param test: 测试模式，主题加【测试】前缀
    :return: (success, message)
    """
    cfg = get_backup_email_config(backup_dir or (Path(backup_path).parent if backup_path else None))
    if not cfg['enabled'] and not test:
        return False, '备份邮件已关闭（BACKUP_EMAIL_ENABLED=0）'

    mail_cfg = wechat_notify.get_email_config()
    recipients = cfg['to'] or mail_cfg.get('recipients') or ''
    if not recipients:
        return False, '未配置备份收件邮箱：请设置 BACKUP_EMAIL_TO 或邮件通道收件人'
    if cfg['marker'] and not force and not test and _already_sent_today(cfg['marker']):
        return True, '今日已发送过备份邮件，跳过重复发送'

    subject = cfg['subject'] or DEFAULT_SUBJECT
    if test:
        subject = '【测试】' + subject

    backup_file = Path(backup_path) if backup_path else None
    attachment = None
    temp_path = None
    try:
        if backup_file and backup_file.exists():
            size_mb = backup_file.stat().st_size / (1024 * 1024)
            if cfg['compress']:
                temp_path = compress_file(backup_file)
                attach_name = backup_file.name + '.gz'
                attachment = [{'path': str(temp_path), 'filename': attach_name}]
            else:
                attachment = [{'path': str(backup_file), 'filename': backup_file.name}]
            attach_info = '附件：{}（原库 {:.2f}MB{}）'.format(
                attachment[0]['filename'], size_mb, '，已 gzip 压缩' if cfg['compress'] else ''
            )
        else:
            attach_info = '本次无可用备份文件，仅发送连通性测试邮件'

        content = (
            '仓库管理系统数据库备份通知\n'
            '----------------------------\n'
            '备份时间：{}\n'
            '备份主机：{}\n'
            '{}\n'
            '说明：备份由 SQLite 在线备份 API 生成，附件为完整数据库压缩档，'
            '解压后可直接替换 instance/warehouse.db 使用。\n'
        ).format(
            now_cn().strftime('%Y-%m-%d %H:%M:%S'),
            os.environ.get('PYTHONANYWHERE_DOMAIN') or os.uname().nodename,
            attach_info,
        )
        ok, message = wechat_notify.send_email(
            content, subject=subject, config=mail_cfg,
            attachments=attachment, recipients_override=recipients
        )
        if ok and not test:
            _mark_sent_today(cfg['marker'])
        return ok, message
    finally:
        if temp_path and Path(temp_path).exists():
            try:
                Path(temp_path).unlink()
            except Exception:
                pass
