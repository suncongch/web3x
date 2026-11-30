import os
from datetime import datetime
from pathlib import Path
import re
import time
import unittest
import io
from unittest.mock import patch

from flask import Flask
from werkzeug.security import generate_password_hash

from app import (AppSetting, Order, PasswordReset, SubscriptionToken, Ticket, TicketAttachment, TicketMessage, TicketMessageImage,
                 User, app, clear_invalid_user_session, db, protect_admin_responses)


class AdminTest(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {
            'ADMIN_USERNAME': 'admin',
            'ADMIN_PASSWORD_HASH': generate_password_hash('admin-password', method='pbkdf2:sha256'),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.app = Flask(__name__, template_folder=os.path.join(app.root_path, 'templates'))
        self.app.config.update(TESTING=True, SECRET_KEY='test-secret',
                               SQLALCHEMY_DATABASE_URI='sqlite:///:memory:')
        db.init_app(self.app)
        for rule in app.url_map.iter_rules():
            if rule.endpoint != 'static':
                self.app.add_url_rule(rule.rule, endpoint=rule.endpoint,
                                      view_func=app.view_functions[rule.endpoint],
                                      methods=rule.methods - {'HEAD', 'OPTIONS'})
        self.app.after_request(protect_admin_responses)
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        user = User(username='<alice>', email='alice@example.com', password='private-password-hash')
        other = User(username='bob', email='bob@example.com', password='another-private-hash')
        db.session.add_all([user, other])
        db.session.flush()
        self.user_id = user.id
        self.other_id = other.id
        db.session.add(Order(user_id=user.id, product_name='plan-a', price=99, status='completed'))
        db.session.add(Order(user_id=other.id, product_name='plan-b', price=42, status='completed'))
        db.session.add(Ticket(user_id=user.id, subject='订阅故障', category='技术问题',
                              content='无法导入订阅链接'))
        db.session.flush()
        ticket = Ticket.query.one()
        self.attachment = TicketAttachment(
            ticket_id=ticket.id,
            original_name='issue.png',
            stored_name='admin-test-issue.png',
            mime_type='image/png',
            size=16,
        )
        self.message = TicketMessage(ticket_id=ticket.id, sender_role='user', content='日志截图见下方')
        db.session.add(self.message)
        db.session.flush()
        self.message_image = TicketMessageImage(
            message_id=self.message.id,
            original_name='chat.png',
            stored_name='admin-test-chat.png',
            mime_type='image/png',
            size=16,
        )
        db.session.add(self.message_image)
        db.session.add(self.attachment)
        db.session.commit()
        upload_dir = Path(self.app.instance_path) / 'ticket_uploads'
        upload_dir.mkdir(parents=True, exist_ok=True)
        (upload_dir / self.attachment.stored_name).write_bytes(b'\x89PNG\r\n\x1a\n')
        (upload_dir / self.message_image.stored_name).write_bytes(b'\x89PNG\r\n\x1a\n')
        self.client = self.app.test_client()

    def tearDown(self):
        upload_dir = Path(self.app.instance_path) / 'ticket_uploads'
        if upload_dir.is_dir():
            for item in upload_dir.iterdir():
                if item.is_file():
                    item.unlink()
        db.session.remove()
        db.drop_all()
        self.context.pop()

    def csrf(self, response):
        return re.search(r'name="csrf_token" value="([^"]+)"',
                         response.get_data(as_text=True)).group(1)

    def login(self, password='admin-password'):
        token = self.csrf(self.client.get('/admin/login'))
        return self.client.post('/admin/login', data={
            'csrf_token': token, 'username': 'admin', 'password': password,
        })

    def test_requires_configured_credentials_and_secret(self):
        with patch.dict(os.environ, {'ADMIN_PASSWORD_HASH': 'invalid'}):
            self.assertEqual(self.client.get('/admin/login').status_code, 503)
        with self.app.test_request_context():
            self.app.config['SECRET_KEY'] = 'your-secret-key-change-this'
            try:
                self.assertEqual(self.client.get('/admin').status_code, 503)
            finally:
                self.app.config['SECRET_KEY'] = 'test-secret'

    def test_authentication_and_csrf(self):
        self.assertEqual(self.client.get('/admin').status_code, 302)
        self.assertEqual(self.client.get(f'/admin/users/{self.user_id}/orders').status_code, 302)
        self.assertEqual(self.client.post('/admin/login', data={
            'username': 'admin', 'password': 'admin-password',
        }).status_code, 400)
        self.assertEqual(self.login('wrong').status_code, 401)
        self.assertEqual(self.client.get('/admin').status_code, 302)
        self.assertEqual(self.login().status_code, 302)
        self.assertEqual(self.client.post('/admin/logout').status_code, 400)
        page = self.client.get('/admin')
        self.assertEqual(page.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.client.post('/admin/logout', data={
            'csrf_token': self.csrf(page),
        }).status_code, 302)
        self.assertEqual(self.client.get('/admin').status_code, 302)

    def test_deleted_user_can_register_again_without_old_data(self):
        self.app.before_request(clear_invalid_user_session)
        old_client = self.app.test_client()
        with old_client.session_transaction() as session:
            session.update(user_id=self.user_id, username='<alice>')
        db.session.add_all([
            SubscriptionToken(user_id=self.user_id, token='old-token'),
            PasswordReset(user_id=self.user_id, code_hash='old-code'),
            AppSetting(key=f'user_inbounds_{self.user_id}', value='[2]'),
        ])
        db.session.commit()
        upload_dir = Path(self.app.instance_path) / 'ticket_uploads'
        filenames = [self.attachment.stored_name, self.message_image.stored_name]

        self.login()
        token = self.csrf(self.client.get('/admin'))
        with patch('app.ThreeXUI') as panel:
            panel.return_value.find_client.side_effect = [{'email': 'alice@example.com'}, None]
            response = self.client.post(f'/admin/users/{self.user_id}/delete', data={'csrf_token': token})
            self.assertEqual(response.status_code, 302)
            panel.return_value.delete_client.assert_called_once_with('alice@example.com')

        old = db.session.get(User, self.user_id)
        self.assertIsNotNone(old.deleted_at)
        self.assertNotEqual(old.username, '<alice>')
        self.assertNotEqual(old.email, 'alice@example.com')
        self.assertIsNone(db.session.get(SubscriptionToken, self.user_id))
        self.assertIsNone(db.session.get(PasswordReset, self.user_id))
        self.assertIsNone(db.session.get(AppSetting, f'user_inbounds_{self.user_id}'))
        self.assertEqual(Order.query.filter_by(user_id=self.user_id).count(), 0)
        self.assertEqual(Order.query.filter_by(user_id=self.other_id).count(), 1)
        self.assertEqual(Ticket.query.filter_by(user_id=self.user_id).count(), 0)
        self.assertEqual(TicketMessage.query.count(), 0)
        self.assertTrue(all(not (upload_dir / name).exists() for name in filenames))

        customer = self.app.test_client()
        self.assertEqual(customer.post('/register', data={
            'username': '<alice>', 'email': 'alice@example.com', 'password': 'new-password',
            'confirm_password': 'new-password',
        }).location, '/home')
        new = User.query.filter_by(username='<alice>').one()
        self.assertNotEqual(new.id, self.user_id)
        self.assertEqual(Order.query.filter_by(user_id=new.id).count(), 0)
        self.assertFalse(new.can_use_external_nodes)
        self.assertEqual(old_client.get('/home').location, '/login')
        self.assertEqual(customer.post('/login', data={
            'username': '<alice>', 'password': 'new-password',
        }).location, '/home')

    def test_re_registration_clears_a_legacy_soft_deleted_user(self):
        old = db.session.get(User, self.user_id)
        old.deleted_at = datetime.utcnow()
        old.password = ''
        db.session.commit()
        self.assertEqual(self.client.post('/register', data={
            'username': '<alice>', 'email': 'alice@example.com', 'password': 'new-password',
            'confirm_password': 'new-password',
        }).location, '/home')
        self.assertNotEqual(User.query.filter_by(username='<alice>').one().id, self.user_id)
        self.assertEqual(Order.query.filter_by(user_id=self.user_id).count(), 0)
        self.assertEqual(Ticket.query.filter_by(user_id=self.user_id).count(), 0)
        self.assertEqual(User.query.filter_by(email='alice@example.com').count(), 1)

    def test_user_and_order_data_are_scoped_and_escaped(self):
        self.login()
        dashboard = self.client.get('/admin').get_data(as_text=True)
        self.assertIn('href="/admin/users"', dashboard)
        self.assertNotIn('alice@example.com', dashboard)
        page = self.client.get('/admin/users')
        html = page.get_data(as_text=True)
        self.assertIn('&lt;alice&gt;', html)
        self.assertIn('alice@example.com', html)
        self.assertIn('name="enabled" value="true"', html)
        self.assertNotIn('checked>', html)
        self.assertNotIn('private-password-hash', html)
        orders = self.client.get(f'/admin/users/{self.user_id}/orders')
        html = orders.get_data(as_text=True)
        self.assertIn('plan-a', html)
        self.assertNotIn('plan-b', html)
        self.assertNotIn('private-password-hash', html)
        self.assertEqual(self.client.get('/admin/users/9999/orders').status_code, 404)
        self.assertEqual(self.client.get('/admin/users?page=0').status_code, 400)
        self.assertEqual(self.client.get(f'/admin/users/{self.user_id}/orders?page=bad').status_code, 400)

    def test_admin_can_toggle_external_node_access_with_csrf(self):
        user = db.session.get(User, self.user_id)
        self.assertFalse(user.can_use_external_nodes)
        path = f'/admin/users/{self.user_id}/external-nodes'
        self.assertEqual(self.client.post(path, data={'enabled': 'true'}).status_code, 302)
        self.login()
        page = self.client.get('/admin/users')
        csrf_token = self.csrf(page)
        self.assertEqual(self.client.post(path, data={
            'csrf_token': csrf_token, 'enabled': 'invalid',
        }).status_code, 400)
        enabled = self.client.post(path, data={
            'csrf_token': csrf_token, 'enabled': 'true',
        })
        self.assertEqual(enabled.status_code, 302)
        self.assertTrue(db.session.get(User, self.user_id).can_use_external_nodes)
        self.assertIn('checked>', self.client.get('/admin/users').get_data(as_text=True))
        disabled = self.client.post(path, data={'csrf_token': csrf_token})
        self.assertEqual(disabled.status_code, 302)
        self.assertFalse(db.session.get(User, self.user_id).can_use_external_nodes)

    def test_admin_can_toggle_free_purchase_access_with_csrf(self):
        path = f'/admin/users/{self.user_id}/free-purchase'
        self.assertEqual(self.client.post(path, data={'enabled': 'true'}).status_code, 302)
        self.login()
        page = self.client.get('/admin/users')
        self.assertIn(path, page.get_data(as_text=True))
        csrf = self.csrf(page)
        self.assertEqual(self.client.post(path, data={'enabled': 'true'}).status_code, 400)
        headers = {'Accept': 'application/json'}
        enabled = self.client.post(path, data={'csrf_token': csrf, 'enabled': 'true'}, headers=headers)
        self.assertEqual(enabled.json, {'success': True, 'enabled': True})
        self.assertTrue(db.session.get(User, self.user_id).can_purchase_without_payment)
        disabled = self.client.post(path, data={'csrf_token': csrf}, headers=headers)
        self.assertEqual(disabled.json, {'success': True, 'enabled': False})
        self.assertFalse(db.session.get(User, self.user_id).can_purchase_without_payment)

    def test_admin_can_save_drag_order_and_blocked_nodes(self):
        path = '/admin/node-order'
        self.assertEqual(self.client.get(path).status_code, 302)
        self.login()
        with patch('app.inventory_nodes', return_value=(['日本', '香港', '美国'], [])):
            page = self.client.get(path)
            self.assertIn('draggable="true"', page.get_data(as_text=True))
            state = '{"ranked":["香港","日本"],"blocked":["美国"]}'
            self.assertEqual(self.client.post(path, data={'node_lists': state}).status_code, 400)
            saved = self.client.post(path, data={'node_lists': state, 'csrf_token': self.csrf(page)})
            self.assertEqual(saved.status_code, 302)
            html = self.client.get(path).get_data(as_text=True)
            self.assertLess(html.index('<span>香港</span>'), html.index('<span>日本</span>'))
            self.assertLess(html.index('data-group="blocked"'), html.index('<span>美国</span>'))
            with patch('app.inventory_nodes', return_value=(['新加坡', '香港'], [])) as refresh:
                page = self.client.post(path, data={'action': 'refresh', 'csrf_token': self.csrf(page)})
            self.assertEqual(page.status_code, 200)
            self.assertTrue(refresh.call_args.kwargs['force'])
            html = page.get_data(as_text=True)
            self.assertIn('<span>新加坡</span>', html)
            self.assertIn('<span>香港</span>', html)
            self.assertNotIn('<span>日本</span>', html)
            self.assertNotIn('<span>美国</span>', html)
            state = '{"ranked":["新加坡","香港"],"blocked":[]}'
            saved = self.client.post(path, data={'node_lists': state, 'csrf_token': self.csrf(page)})
            self.assertEqual(saved.status_code, 302)
            html = self.client.get(path).get_data(as_text=True)
        self.assertLess(html.index('data-group="blocked"'), html.index('<span>美国</span>'))

    def test_admin_can_edit_node_filter_and_invalid_regex_is_rejected(self):
        self.login()
        page = self.client.get('/admin')
        self.assertIn('日本(?!\\s*3\\b)', page.get_data(as_text=True))
        path = '/admin/node-filter'
        self.assertEqual(self.client.post(path, data={
            'csrf_token': self.csrf(page), 'include_pattern': '香港',
        }).status_code, 302)
        self.assertEqual(db.session.get(AppSetting, 'node_include_pattern').value, '香港')
        self.assertIn('香港', self.client.get('/admin').get_data(as_text=True))

        page = self.client.get('/admin')
        invalid = self.client.post(path, data={
            'csrf_token': self.csrf(page), 'include_pattern': '(',
        })
        self.assertEqual(invalid.status_code, 400)
        self.assertIn('正则表达式无效', invalid.get_data(as_text=True))
        self.assertEqual(db.session.get(AppSetting, 'node_include_pattern').value, '香港')

    def test_expiry_and_credential_rotation_revoke_session(self):
        self.login()
        with self.client.session_transaction() as state:
            state['admin_expires'] = time.time() - 1
        self.assertEqual(self.client.get('/admin').status_code, 302)
        self.login()
        with patch.dict(os.environ, {'ADMIN_USERNAME': 'new-admin'}):
            self.assertEqual(self.client.get('/admin').status_code, 302)
        with patch.dict(os.environ, {
            'ADMIN_PASSWORD_HASH': generate_password_hash('new-password', method='pbkdf2:sha256'),
        }):
            self.assertEqual(self.client.get('/admin').status_code, 302)

    def test_admin_and_user_logins_replace_each_other(self):
        user = db.session.get(User, self.user_id)
        user.set_password('user-password')
        db.session.commit()
        with self.client.session_transaction() as state:
            state['user_id'] = self.user_id
            state['username'] = user.username
        self.login()
        with self.client.session_transaction() as state:
            self.assertNotIn('user_id', state)
            self.assertIn('admin_fingerprint', state)
        response = self.client.post('/login', data={
            'username': user.username, 'password': 'user-password',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get('/admin').status_code, 302)
        with self.client.session_transaction() as state:
            self.assertEqual(state['user_id'], self.user_id)
            self.assertNotIn('admin_fingerprint', state)

    def test_pagination(self):
        for number in range(25):
            db.session.add(User(username=f'user-{number}', email=f'u{number}@example.com', password='hash'))
            db.session.add(Order(user_id=self.user_id, product_name=f'item-{number}',
                                 price=1, status='completed'))
        db.session.commit()
        self.login()
        first = self.client.get('/admin/users').get_data(as_text=True)
        second = self.client.get('/admin/users?page=2').get_data(as_text=True)
        self.assertIn('下一页', first)
        self.assertIn('u7@example.com', first)
        self.assertNotIn('u8@example.com', first)
        self.assertIn('u8@example.com', second)
        self.assertIn('上一页', self.client.get('/admin/users?page=2').get_data(as_text=True))
        orders_url = f'/admin/users/{self.user_id}/orders'
        self.assertIn('下一页', self.client.get(orders_url).get_data(as_text=True))
        self.assertIn('上一页', self.client.get(orders_url + '?page=2').get_data(as_text=True))

    def test_refresh_rules_requires_admin_and_csrf_and_reports_result(self):
        with patch('app.cached_rule_config') as refresh:
            self.assertEqual(self.client.post('/admin/refresh-rules').status_code, 302)
            refresh.assert_not_called()
            self.login()
            self.assertEqual(self.client.post('/admin/refresh-rules').status_code, 400)
            refresh.assert_not_called()
            token = self.csrf(self.client.get('/admin'))
            response = self.client.post('/admin/refresh-rules',
                                        data={'csrf_token': token}, follow_redirects=True)
            refresh.assert_called_once_with(force=True)
            self.assertIn('分流规则缓存刷新成功', response.get_data(as_text=True))
            from subscription import SubscriptionError
            refresh.side_effect = SubscriptionError('offline')
            response = self.client.post('/admin/refresh-rules',
                                        data={'csrf_token': token}, follow_redirects=True)
            self.assertIn('分流规则缓存刷新失败', response.get_data(as_text=True))

    def test_admin_can_manage_tickets(self):
        ticket = Ticket.query.one()
        self.assertEqual(self.client.get('/admin/tickets').status_code, 302)
        self.login()
        page = self.client.get('/admin/tickets')
        html = page.get_data(as_text=True)
        self.assertIn('订阅故障', html)
        self.assertIn('无法导入订阅链接', html)
        self.assertIn('日志截图见下方', html)
        self.assertIn('&lt;alice&gt;', html)
        self.assertIn('图片1', html)
        token = self.csrf(page)
        invalid = self.client.post(f'/admin/tickets/{ticket.id}', data={
            'csrf_token': token, 'status': 'bad-status',
        })
        self.assertEqual(invalid.status_code, 400)
        updated = self.client.post(f'/admin/tickets/{ticket.id}', data={
            'csrf_token': token,
            'status': 'resolved',
        }, follow_redirects=True)
        self.assertIn('已更新为“已解决”', updated.get_data(as_text=True))
        ticket = db.session.get(Ticket, ticket.id)
        self.assertEqual(ticket.status, 'resolved')
        self.assertIsNotNone(ticket.closed_at)
        reply = self.client.post(f'/admin/tickets/{ticket.id}/messages', data={
            'csrf_token': token, 'content': '已修复，请重新获取订阅链接',
        }, follow_redirects=True)
        self.assertIn('已回复工单', reply.get_data(as_text=True))
        latest = TicketMessage.query.filter_by(ticket_id=ticket.id).order_by(TicketMessage.id.desc()).first()
        self.assertEqual(latest.sender_role, 'admin')
        self.assertEqual(latest.content, '已修复，请重新获取订阅链接')

    def test_admin_can_open_ticket_attachment(self):
        self.assertEqual(self.client.get(f'/ticket-attachments/{self.attachment.id}').status_code, 403)
        self.login()
        response = self.client.get(f'/ticket-attachments/{self.attachment.id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Content-Type'], 'image/png')

    def test_admin_can_open_ticket_message_image(self):
        self.assertEqual(self.client.get(f'/ticket-message-images/{self.message_image.id}').status_code, 403)
        self.login()
        response = self.client.get(f'/ticket-message-images/{self.message_image.id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Content-Type'], 'image/png')

    def test_admin_can_send_message_image(self):
        ticket = Ticket.query.one()
        self.login()
        token = self.csrf(self.client.get('/admin/tickets'))
        response = self.client.post(
            f'/admin/tickets/{ticket.id}/messages',
            data={
                'csrf_token': token,
                'content': '',
                'images': [(io.BytesIO(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01'), 'reply.png')],
            },
            content_type='multipart/form-data',
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('已回复工单'.encode(), response.data)
        latest = TicketMessage.query.filter_by(ticket_id=ticket.id).order_by(TicketMessage.id.desc()).first()
        self.assertEqual(latest.sender_role, 'admin')
        self.assertEqual(latest.content, '')
        self.assertEqual(TicketMessageImage.query.filter_by(message_id=latest.id).count(), 1)


if __name__ == '__main__':
    unittest.main()
