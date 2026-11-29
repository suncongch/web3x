import os
import unittest
from unittest.mock import patch

from flask import Flask

from app import PasswordReset, User, app, clear_invalid_user_session, db


class PasswordResetTest(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, template_folder=f'{app.root_path}/templates')
        self.app.config.update(
            TESTING=True, SECRET_KEY='password-reset-test', SQLALCHEMY_DATABASE_URI='sqlite:///:memory:'
        )
        db.init_app(self.app)
        self.app.before_request(clear_invalid_user_session)
        for rule in app.url_map.iter_rules():
            if rule.endpoint != 'static':
                self.app.add_url_rule(rule.rule, rule.endpoint, app.view_functions[rule.endpoint],
                                      defaults=rule.defaults, methods=rule.methods)
        self.context = self.app.app_context()
        self.context.push()
        self.addCleanup(self.context.pop)
        db.create_all()
        user = User(username='alice', email='alice@example.test')
        user.set_password('original-password')
        db.session.add(user)
        db.session.commit()
        self.user_id = user.id
        self.client = self.app.test_client()
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {
            'GMAIL_SMTP_USERNAME': 'sender@gmail.com', 'GMAIL_SMTP_APP_PASSWORD': 'test password',
            'GMAIL_SMTP_RECIPIENT': 'other@example.test',
        }).start()
        self.mail = patch('app.send_gmail_message', return_value=True).start()
        patch('app.secrets.randbelow', return_value=123456).start()
        self.now = patch('app.time.time', return_value=2_000_000_000).start()
        self.client.get('/forgot-password')
        with self.client.session_transaction() as session:
            self.token = session['password_reset_csrf']

    def request_code(self, email='alice@example.test'):
        return self.client.post('/forgot-password', data={'csrf_token': self.token, 'email': email})

    def change_password(self, code):
        return self.client.post('/reset-password', data={
            'csrf_token': self.token, 'email': 'alice@example.test', 'code': code,
            'password': 'new-password', 'confirm_password': 'new-password',
        })

    def test_reset_sends_to_account_email_and_revokes_old_sessions(self):
        old_client = self.app.test_client()
        self.assertEqual(old_client.post('/login', data={
            'username': 'alice', 'password': 'original-password',
        }).status_code, 302)
        self.assertEqual(self.request_code().status_code, 302)
        self.mail.assert_called_once()
        self.assertEqual(self.mail.call_args.args[0], 'alice@example.test')
        self.assertIn('123456', self.mail.call_args.args[2])
        self.assertNotIn('123456', db.session.get(PasswordReset, self.user_id).code_hash)
        self.assertEqual(self.change_password('123456').location, '/login')
        self.assertEqual(old_client.get('/home').location, '/login')
        self.assertTrue(db.session.get(User, self.user_id).check_password('new-password'))
        self.assertEqual(db.session.get(PasswordReset, self.user_id).code_hash, '')
        self.client.get('/reset-password')
        with self.client.session_transaction() as session:
            self.token = session['password_reset_csrf']
        self.assertEqual(self.change_password('123456').status_code, 400)
        self.assertEqual(self.client.post('/login', data={
            'username': 'alice', 'password': 'new-password',
        }).location, '/home')

    def test_cooldown_expiry_and_attempt_limit(self):
        self.request_code()
        self.request_code()
        self.mail.assert_called_once()
        for _ in range(5):
            self.assertEqual(self.change_password('000000').status_code, 400)
        self.assertEqual(self.change_password('123456').status_code, 400)
        self.now.return_value += 60
        self.request_code()
        self.assertEqual(self.mail.call_count, 2)
        self.now.return_value += 600
        self.assertEqual(self.change_password('123456').status_code, 400)
        self.assertTrue(db.session.get(User, self.user_id).check_password('original-password'))

    def test_email_send_limit_resets_after_window(self):
        for _ in range(6):
            self.request_code()
            self.now.return_value += 60
        self.assertEqual(self.mail.call_count, 5)
        self.now.return_value += 3600
        self.request_code()
        self.assertEqual(self.mail.call_count, 6)

    def test_unknown_email_response_and_csrf(self):
        response = self.request_code('missing@example.test')
        self.assertEqual(response.location, '/reset-password')
        self.mail.assert_not_called()
        self.assertEqual(self.client.post('/forgot-password', data={
            'email': 'alice@example.test',
        }).status_code, 400)
