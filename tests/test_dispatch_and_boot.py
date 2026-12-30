# -*- coding: utf-8 -*-
"""CI/部署冒烟与消息中心外发功能测试（全部使用临时库与 mock，不访问真实外部服务）"""
import hashlib
import hmac
import http.server
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

_TMP = tempfile.TemporaryDirectory(prefix='warehouse-test-')
_TMP_DIR = Path(_TMP.name)
os.environ['WAREHOUSE_DB_PATH'] = str(_TMP_DIR / 'warehouse.db')
os.environ['SECRET_KEY_FILE'] = str(_TMP_DIR / '.secret_key')
os.environ['BACKUP_DIR'] = str(_TMP_DIR / 'backups')
os.environ['UPLOAD_FOLDER'] = str(_TMP_DIR / 'uploads')
os.environ['SECRET_KEY'] = secrets.token_hex(32)
os.environ['INIT_ADMIN_PASSWORD'] = 'test-only-admin-pass-' + secrets.token_hex(6)
os.environ['NOTIFY_CHANNELS'] = '["inbox","email"]'
os.environ['MAIL_TRANSPORT'] = 'api'
os.environ['MAIL_API_PROVIDER'] = 'resend'
os.environ['MAIL_API_KEY'] = 'test-only-mail-api-key'
os.environ['MAIL_FROM_EMAIL'] = 'noreply@example.com'
os.environ['MAIL_RECIPIENTS'] = 'ops@example.com'
os.environ['OUTBOUND_ENABLED'] = '1'
os.environ['OUTBOUND_CHANNELS'] = '["email"]'
os.environ['OUTBOUND_AUTO_DISPATCH'] = '0'
os.environ['OUTBOUND_WEBHOOK_URL'] = 'http://127.0.0.1:9/hooks/warehouse?key=super-secret-token'
os.environ['OUTBOUND_WEBHOOK_SECRET'] = 'test-only-hmac-secret'
os.environ['CRON_SECRET'] = 'test-only-cron-secret'
os.environ['BACKUP_EMAIL_ENABLED'] = '0'

import app as app_module  # noqa: E402
import notification_dispatch  # noqa: E402
from models import Notification  # noqa: E402


class _WebhookHandler(http.server.BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length)
        _WebhookHandler.received.append({
            'body': body,
            'signature': self.headers.get('X-Warehouse-Signature') or '',
            'path': self.path,
        })
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *args):
        pass


class DispatchAndBootTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = app_module.app.test_client()
        resp = cls.client.post('/login', data={
            'username': 'admin', 'password': os.environ['INIT_ADMIN_PASSWORD']
        }, follow_redirects=False)
        assert resp.status_code == 302, 'admin login should succeed in test setup'

    def _create_notification(self, title='测试消息', content='这是一条测试外发内容'):
        resp = self.client.post('/api/notifications/create', json={
            'title': title, 'content': content, 'level': 'info'
        })
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()['id']

    def test_boot_ping_and_no_hardcoded_secrets(self):
        resp = self.client.get('/api/ping')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['status'], 'ok')
        self.assertNotEqual(app_module.app.secret_key, 'your-secret-key-change-in-production')
        # 调试登录后门在非调试环境必须关闭
        self.assertEqual(self.client.get('/_debug/login-as/admin').status_code, 404)
        # 未登录访问外发接口返回 JSON 401
        anon = app_module.app.test_client()
        r = anon.post('/api/notifications/dispatch', json={'all_pending': True})
        self.assertEqual(r.status_code, 401)
        self.assertIn('application/json', r.headers['Content-Type'])

    def test_dispatch_selected_records_success_and_failure_reason(self):
        nid = self._create_notification('外发结果测试', '内容：低库存提醒')
        detail = self.client.get('/api/notifications/{}'.format(nid)).get_json()
        self.assertEqual(detail['title'], '外发结果测试')

        with patch('wechat_notify.send_email', return_value=(True, 'mock email ok')), \
                patch('notification_dispatch.send_custom_webhook',
                      return_value=(False, '自定义外发入口返回 HTTP 500：mock server error')):
            resp = self.client.post('/api/notifications/dispatch', json={
                'ids': [nid], 'channels': ['email', 'custom_webhook']
            })
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        data = resp.get_json()
        self.assertEqual(data['status'] if 'status' in data else data['items'][0]['status'], 'partial')
        item = data['items'][0]
        self.assertEqual(item['status'], 'partial')
        by_channel = {r['channel']: r for r in item['results']}
        self.assertTrue(by_channel['email']['success'])
        self.assertFalse(by_channel['custom_webhook']['success'])
        self.assertIn('HTTP 500', by_channel['custom_webhook']['message'])
        # 地址脱敏：query 中的密钥不得出现在结果或日志中
        self.assertNotIn('super-secret-token', json.dumps(data, ensure_ascii=False))
        self.assertNotIn(os.environ['OUTBOUND_WEBHOOK_SECRET'], json.dumps(data, ensure_ascii=False))

        logs = self.client.get('/api/notifications/dispatch-logs').get_json()['logs']
        matched = [l for l in logs if l['notification_id'] == nid]
        self.assertEqual(len(matched), 2)
        self.assertTrue(any(l['status'] == 'failed' and 'HTTP 500' in l['result'] for l in matched))
        with app_module.app.app_context():
            record = app_module.db.session.get(Notification, nid)
            self.assertEqual(record.dispatch_status, 'partial')
            self.assertIn('HTTP 500', record.last_dispatch_error)

    def test_dispatch_all_pending_and_cron_auth(self):
        nid1 = self._create_notification('待发消息 1', '内容 1')
        nid2 = self._create_notification('待发消息 2', '内容 2')
        pending = self.client.get('/api/notifications/pending').get_json()
        self.assertIn(nid1, [i['id'] for i in pending['items']])
        self.assertIn(nid2, [i['id'] for i in pending['items']])

        with patch('wechat_notify.send_email', return_value=(True, 'mock ok')):
            resp = self.client.post('/api/notifications/dispatch', json={'all_pending': True})
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertGreaterEqual(data['sent'], 2)
            # 已成功外发的消息不会重复推送
            again = self.client.post('/api/notifications/dispatch', json={'all_pending': True}).get_json()
            self.assertEqual(again.get('total', 0), 0)

        cron = app_module.app.test_client()
        self.assertEqual(cron.post('/api/cron/dispatch-notifications').status_code, 403)
        self.assertEqual(cron.post('/api/cron/dispatch-notifications',
                                   headers={'Authorization': 'Bearer wrong'}).status_code, 403)
        ok = cron.post('/api/cron/dispatch-notifications',
                       headers={'Authorization': 'Bearer ' + os.environ['CRON_SECRET']})
        self.assertEqual(ok.status_code, 200)

    def test_custom_webhook_hmac_signature_and_masked_log(self):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _WebhookHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        _WebhookHandler.received.clear()
        try:
            custom_url = 'http://127.0.0.1:{}/hooks/warehouse?key=secret-query'.format(port)
            cfg = dict(notification_dispatch.get_outbound_config())
            cfg['webhook_url'] = custom_url
            nid = self._create_notification('自定义入口测试', 'Webhook 内容')
            with app_module.app.app_context():
                item = app_module.db.session.get(Notification, nid)
                outcome = notification_dispatch.dispatch_notification(
                    item, channels=['custom_webhook'], operator='unittest', config=cfg)
            self.assertEqual(outcome['status'], 'sent', outcome)
            self.assertEqual(len(_WebhookHandler.received), 1)
            req = _WebhookHandler.received[0]
            expected = 'sha256=' + hmac.new(
                os.environ['OUTBOUND_WEBHOOK_SECRET'].encode('utf-8'),
                req['body'], hashlib.sha256).hexdigest()
            self.assertEqual(req['signature'], expected)
            body = json.loads(req['body'].decode('utf-8'))
            self.assertEqual(body['notification_id'], nid)
            self.assertEqual(body['title'], '自定义入口测试')
            # 日志中 URL query 被隐藏
            self.assertNotIn('secret-query', outcome['results'][0]['recipients'])
            self.assertIn('127.0.0.1:{}'.format(port), outcome['results'][0]['recipients'])
        finally:
            server.shutdown()
            server.server_close()

    def test_dispatch_settings_api_and_masking(self):
        cfg = self.client.get('/api/notifications/dispatch-settings').get_json()
        self.assertTrue(cfg['success'])
        self.assertTrue(cfg['webhook_secret_configured'])
        self.assertNotIn('super-secret-token', cfg['webhook_url'])
        # 环境变量优先于数据库设置；清除环境变量以验证后台设置保存与脱敏
        with patch.dict(os.environ, {'OUTBOUND_WEBHOOK_URL': '', 'OUTBOUND_CHANNELS': ''}):
            resp = self.client.post('/api/notifications/dispatch-settings', json={
                'enabled': True, 'auto_dispatch': False,
                'channels': ['email'],
                'webhook_url': 'https://hooks.example.com/warehouse?key=should-not-appear'
            })
            self.assertEqual(resp.status_code, 200)
            after = self.client.get('/api/notifications/dispatch-settings').get_json()
            self.assertNotIn('should-not-appear', after['webhook_url'])
            self.assertTrue(after['webhook_url'].startswith('https://hooks.example.com/warehouse'))
            self.assertNotIn('should-not-appear', resp.get_json()['message'])

    def test_cli_entrypoint_runs_in_app_context(self):
        proc = subprocess.run([sys.executable, str(BASE_DIR / 'dispatch_notifications.py'), '--limit', '5'],
                              cwd=str(BASE_DIR), env=os.environ, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload.get('success'), payload)
        self.assertIn('total', payload)

    def test_legacy_database_migration(self):
        """模拟旧库（无外发列与外发记录表），验证启动自愈迁移不会重发历史消息"""
        legacy_db = _TMP_DIR / 'legacy.db'
        conn = sqlite3.connect(str(legacy_db))
        conn.execute('CREATE TABLE notifications (id INTEGER PRIMARY KEY, title VARCHAR(200), '
                     'content TEXT, level VARCHAR(20), material_id INTEGER, is_read BOOLEAN, '
                     'created_at DATETIME, read_at DATETIME)')
        conn.execute("INSERT INTO notifications (id,title,content,level,is_read) "
                     "VALUES (1,'历史消息','旧内容','info',0)")
        conn.commit()
        conn.close()

        env = dict(os.environ)
        env['WAREHOUSE_DB_PATH'] = str(legacy_db)
        env['BACKUP_DIR'] = str(_TMP_DIR / 'legacy_backups')
        env['UPLOAD_FOLDER'] = str(_TMP_DIR / 'legacy_uploads')
        code = (
            'import app; '
            "import sqlite3; "
            "c=sqlite3.connect('{}'); "
            "cols=[r[1] for r in c.execute('PRAGMA table_info(notifications)')]; "
            "assert 'dispatch_status' in cols; "
            "assert c.execute(\"SELECT dispatch_status FROM notifications WHERE id=1\").fetchone()[0]=='none'; "
            "assert c.execute(\"SELECT name FROM sqlite_master WHERE type='table' AND "
            "name='notification_dispatches'\").fetchone(); "
            "print('LEGACY_MIGRATION_OK')"
        ).format(legacy_db)
        proc = subprocess.run([sys.executable, '-c', code], cwd=str(BASE_DIR),
                              env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('LEGACY_MIGRATION_OK', proc.stdout)


if __name__ == '__main__':
    unittest.main()
