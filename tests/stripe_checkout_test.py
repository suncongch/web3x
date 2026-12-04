import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
import time
from datetime import datetime
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from flask import Flask

from alipay_checkout import signing_content

from app import Order, User, app, apply_purchase_plan, db
from three_xui import PanelError


SECRET = 'whsec_local_live_fixture'
SANDBOX_SECRET = 'whsec_local_test_fixture'
CHECKOUT_URL = 'https://checkout.stripe.com/g/pay/cs_live_checkout'


class StripeCheckoutTest(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, template_folder=f'{app.root_path}/templates')
        self.app.config.update(TESTING=True, SECRET_KEY='stripe-test', SQLALCHEMY_DATABASE_URI='sqlite:///:memory:')
        db.init_app(self.app)
        for rule in app.url_map.iter_rules():
            if rule.endpoint != 'static':
                self.app.add_url_rule(rule.rule, rule.endpoint, app.view_functions[rule.endpoint],
                                      defaults=rule.defaults, methods=rule.methods)
        self.enterContext(self.app.app_context())
        self.enterContext(patch.dict(os.environ, {
            'STRIPE_SECRET_KEY': 'sk_live_fixture', 'STRIPE_WEBHOOK_SECRET': SECRET,
            'STRIPE_SANDBOX_SECRET_KEY': 'sk_test_fixture', 'STRIPE_SANDBOX_WEBHOOK_SECRET': SANDBOX_SECRET,
            'PUBLIC_BASE_URL': 'https://example.test',
        }))
        db.create_all()
        alice = User(username='alice', email='alice@example.test', password='test')
        bob = User(username='bob', email='bob@example.test', password='test')
        db.session.add_all([alice, bob])
        db.session.commit()
        self.user_id, self.other_id = alice.id, bob.id
        self.client = self.client_for(self.user_id)
        self.checkout = self.enterContext(patch('app.create_checkout', return_value={
            'id': 'cs_live_checkout', 'url': CHECKOUT_URL, 'expires_at': int(time.time()) + 3600, 'livemode': True,
        }))
        self.activate = self.enterContext(patch('app.apply_purchase_plan'))

    def client_for(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=user_id, purchase_csrf='test-csrf')
        return client

    def make_payment(self):
        response = self.client.post('/api/purchase', headers={'X-CSRF-Token': 'test-csrf'},
                                    json={'product_name': 'Web 入门套件', 'price': 0.01})
        self.assertEqual(response.status_code, 200)
        return response.json

    def webhook(self, reference, *, amount=1200, paid=True, signed=True, livemode=True):
        body = json.dumps({
            'id': 'evt_test', 'object': 'event', 'type': 'checkout.session.completed',
            'livemode': livemode,
            'data': {'object': {'id': 'cs_live_checkout', 'object': 'checkout.session',
                                'client_reference_id': reference, 'mode': 'payment', 'currency': 'cny',
                                'amount_total': amount, 'payment_status': 'paid' if paid else 'unpaid'}},
        })
        timestamp = int(time.time())
        signature = hmac.new(SECRET.encode(), f'{timestamp}.{body}'.encode(), hashlib.sha256).hexdigest()
        return self.client.post('/api/stripe/webhook', data=body, content_type='application/json',
                                headers={'Stripe-Signature': f't={timestamp},v1={signature if signed else "bad"}'})

    def test_server_prices_and_reuses_pending_checkout(self):
        first = self.make_payment()
        self.assertEqual(first, self.make_payment())
        self.checkout.assert_called_once()
        self.assertEqual(self.checkout.call_args.kwargs['amount'], 1200)
        self.assertEqual(first['checkout_url'], CHECKOUT_URL)
        self.assertTrue(first['qr'].startswith('data:image/svg+xml;base64,'))
        self.activate.assert_not_called()
        self.assertEqual(Order.query.one().status, 'awaiting_payment')
        url = f'/api/purchase/status/{first["payment_id"]}'
        self.assertEqual(self.client.get(url).json['status'], 'awaiting_payment')
        self.assertEqual(self.client_for(self.other_id).get(url).status_code, 404)
        self.assertEqual(self.client.post('/api/purchase', json={'product_name': 'Web 入门套件'}).status_code, 400)

    def test_only_matching_paid_webhook_activates_once(self):
        reference = self.make_payment()['payment_id']
        self.assertEqual(self.webhook(reference, signed=False).status_code, 400)
        self.assertEqual(self.webhook(reference, amount=1).status_code, 400)
        self.assertEqual(self.webhook(reference, livemode=False).status_code, 400)
        self.assertEqual(self.webhook(reference, paid=False).status_code, 200)
        self.activate.assert_not_called()
        self.assertEqual(self.webhook(reference).status_code, 200)
        self.assertEqual(self.webhook(reference).status_code, 200)
        self.activate.assert_called_once()
        self.assertEqual(Order.query.one().status, 'completed')

    def test_ambiguous_activation_error_is_flagged_without_double_renewal(self):
        reference = self.make_payment()['payment_id']
        self.activate.side_effect = PanelError('unknown')
        self.assertEqual(self.webhook(reference).status_code, 200)
        self.assertEqual(self.webhook(reference).status_code, 200)
        self.activate.assert_called_once()
        self.assertEqual(Order.query.one().status, 'payment_review')


    def test_alipay_device_flows_and_signed_sandbox_completion(self):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        keys = Path(self.enterContext(tempfile.TemporaryDirectory()))
        private_path = keys / 'app.pem'
        public_path = keys / 'alipay.pem'
        private_path.write_bytes(private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        public_path.write_bytes(private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
        self.enterContext(patch.dict(os.environ, {
            'ALIPAY_MODE': 'sandbox', 'ALIPAY_APP_ID': '12345', 'ALIPAY_SELLER_ID': '67890',
            'ALIPAY_PRIVATE_KEY_FILE': str(private_path), 'ALIPAY_PUBLIC_KEY_FILE': str(public_path),
        }))
        precreate = self.enterContext(patch('app.precreate_qr', return_value='https://qr.alipay.com/test'))

        def purchase(mobile, name):
            return self.client.post('/api/purchase/alipay', headers={'X-CSRF-Token': 'test-csrf'},
                                    json={'product_name': name, 'mobile': mobile, 'price': 0.01})

        desktop = purchase(False, 'Web 入门套件')
        self.assertEqual(desktop.status_code, 200)
        self.assertTrue(desktop.json['qr'].startswith('data:image/svg+xml;base64,'))
        self.assertEqual(desktop.json, purchase(False, 'Web 入门套件').json)
        precreate.assert_called_once()
        self.assertEqual(precreate.call_args.args[1]['method'], 'alipay.trade.precreate')
        self.assertEqual(purchase(True, 'Web 入门套件').status_code, 409)

        mobile = purchase(True, 'web 高级套件')
        self.assertEqual(mobile.status_code, 200)
        self.assertEqual(mobile.json['fields']['method'], 'alipay.trade.wap.pay')
        self.assertEqual(json.loads(mobile.json['fields']['biz_content'])['total_amount'], '30.00')
        self.assertIn('alipaydev.com', mobile.json['action'])
        self.assertIn('provider=alipay', mobile.json['fields']['return_url'])
        reference = desktop.json['payment_id']
        status_url = f'/api/purchase/status/{reference}'
        self.assertEqual(self.client_for(self.other_id).get(status_url).status_code, 404)

        def notify(amount='12.00', valid=True):
            fields = {
                'app_id': '12345', 'seller_id': '67890', 'out_trade_no': reference,
                'trade_no': '2026113000000001', 'trade_status': 'TRADE_SUCCESS', 'total_amount': amount,
            }
            signature = private_key.sign(signing_content(fields), padding.PKCS1v15(), hashes.SHA256())
            fields['sign_type'] = 'RSA2'
            fields['sign'] = base64.b64encode(signature).decode() if valid else 'invalid'
            return self.client.post('/api/alipay/notify', data=fields)

        self.assertEqual(notify(valid=False).status_code, 400)
        self.assertEqual(notify('0.01').status_code, 400)
        self.assertEqual(self.client.get(status_url).json['status'], 'awaiting_payment')
        self.assertEqual(notify().data, b'success')
        self.assertEqual(notify().data, b'success')
        self.assertEqual(self.client.get(status_url).json['status'], 'test_completed')
        self.activate.assert_not_called()

    def test_wechat_qr_and_signed_test_payment(self):
        db.session.get(User, self.user_id).stripe_sandbox = True
        db.session.commit()
        intent_id = 'pi_wechat_fixture'
        intent = self.enterContext(patch('app.wechat_intent'))

        def stripe_intent(key, *, reference, name, amount, intent_id=None):
            return {
                'id': 'pi_wechat_fixture', 'livemode': False, 'amount': amount, 'currency': 'cny',
                'status': 'requires_action', 'payment_method_types': ['wechat_pay'],
                'metadata': {'web3x_wechat_order': reference},
                'next_action': {
                    'type': 'wechat_pay_display_qr_code',
                    'wechat_pay_display_qr_code': {'data': 'weixin://wxpay/bizpayurl?pr=test'},
                },
            }

        intent.side_effect = stripe_intent

        def start():
            return self.client.post('/api/purchase/wechat', headers={'X-CSRF-Token': 'test-csrf'},
                                    json={'product_name': 'Web 入门套件', 'price': 0.01})

        first = start()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json, start().json)
        self.assertTrue(first.json['qr'].startswith('data:image/svg+xml;base64,'))
        self.assertNotIn('checkout_url', first.json)
        self.assertEqual(intent.call_args.args[0], 'sk_test_fixture')
        self.assertEqual(intent.call_args.kwargs['amount'], 1200)
        self.assertEqual(intent.call_args.kwargs['intent_id'], intent_id)
        self.checkout.assert_not_called()
        reference = first.json['payment_id']

        def notify(received, transaction_id=intent_id, signing_secret=SANDBOX_SECRET):
            body = json.dumps({
                'id': 'evt_wechat_fixture', 'object': 'event', 'type': 'payment_intent.succeeded',
                'livemode': False,
                'data': {'object': {'id': transaction_id, 'object': 'payment_intent',
                                    'metadata': {'web3x_wechat_order': reference},
                                    'status': 'succeeded', 'currency': 'cny', 'livemode': False,
                                    'payment_method_types': ['wechat_pay'],
                                    'amount': received, 'amount_received': received}},
            })
            timestamp = int(time.time())
            sig = hmac.new(signing_secret.encode(), f'{timestamp}.{body}'.encode(), hashlib.sha256).hexdigest()
            return self.client.post('/api/stripe/webhook', data=body, content_type='application/json',
                                    headers={'Stripe-Signature': f't={timestamp},v1={sig}'})

        self.assertEqual(notify(1200, signing_secret=SECRET).status_code, 400)
        self.assertEqual(notify(1).status_code, 400)
        self.assertEqual(notify(1200, 'pi_wrong').status_code, 400)
        self.assertEqual(notify(1200).status_code, 200)
        self.assertEqual(notify(1200).status_code, 200)
        self.assertEqual(self.client.get(f'/api/purchase/status/{reference}').json['status'], 'completed')
        self.activate.assert_called_once()

    def test_direct_purchase_requires_permission_and_is_idempotent(self):
        body = {'product_name': 'Web 入门套件', 'purchase_key': '3ed879d7-9665-4ac3-974e-46c7784d97bd'}
        headers = {'X-CSRF-Token': 'test-csrf'}

        def purchase(client):
            return client.post('/api/purchase/direct', json=body, headers=headers)

        self.assertEqual(purchase(self.client).status_code, 403)
        user = db.session.get(User, self.user_id)
        user.can_purchase_without_payment = True
        db.session.commit()
        self.assertEqual(self.client.post('/api/purchase/direct', json=body).status_code, 400)
        self.assertIn('直接购买', self.client.get('/purchase').get_data(as_text=True))
        self.assertEqual(purchase(self.client).json['status'], 'completed')
        self.assertEqual(purchase(self.client).json['status'], 'completed')
        self.assertEqual(purchase(self.client_for(self.other_id)).status_code, 403)
        self.activate.assert_called_once()
        self.checkout.assert_not_called()
        order = Order.query.one()
        self.assertEqual((order.user_id, order.price, order.status), (self.user_id, 0, 'completed'))
        user.can_purchase_without_payment = False
        db.session.commit()
        self.assertEqual(purchase(self.client).status_code, 403)

    def test_traffic_reset_uses_first_purchase_beijing_date_on_renewal(self):
        user = db.session.get(User, self.user_id)
        with patch('app.ThreeXUI') as panel:
            first_purchase = datetime(2026, 12, 4, 16, 30)
            product = 'Web 入门套件'
            apply_purchase_plan(user, product, first_purchase)
            self.assertEqual(panel.return_value.ensure_client_plan.call_args.kwargs['traffic_reset_day'], 5)
            db.session.add(Order(user_id=user.id, product_name=product, price=12, status='cancelled',
                                 created_at=first_purchase))
            db.session.commit()
            apply_purchase_plan(user, product, datetime(2027, 1, 12, 1, 0))
            self.assertEqual(panel.return_value.ensure_client_plan.call_args.kwargs['traffic_reset_day'], 5)

    def test_traffic_reset_day_is_capped_at_28(self):
        user = db.session.get(User, self.user_id)
        with patch('app.ThreeXUI') as panel:
            for day in (28, 29, 30, 31):
                with self.subTest(day=day):
                    apply_purchase_plan(user, 'Web 入门套件', datetime(2026, 12, day, 1))
                    self.assertEqual(panel.return_value.ensure_client_plan.call_args.kwargs['traffic_reset_day'], 28)

    def test_stripe_alipay_redirect_and_verified_fulfillment(self):
        redirect = 'https://pm-redirects.stripe.com/example'
        intent_id = 'pi_alipay_fixture'

        def stripe_intent(key, *, reference, name, amount, intent_id=None, return_url):
            self.assertEqual(key, 'sk_live_fixture')
            self.assertIn('provider=alipay', return_url)
            return {
                'id': 'pi_alipay_fixture', 'livemode': True, 'amount': amount, 'currency': 'cny',
                'status': 'requires_action', 'payment_method_types': ['alipay'],
                'metadata': {'web3x_alipay_order': reference},
                'next_action': {
                    'type': 'alipay_handle_redirect',
                    'alipay_handle_redirect': {'url': redirect},
                },
            }

        with patch('app.stripe_alipay_intent', side_effect=stripe_intent):
            response = self.client.post('/api/purchase/stripe-alipay',
                                        headers={'X-CSRF-Token': 'test-csrf'},
                                        json={'product_name': 'Web 入门套件'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['redirect_url'], redirect)
        self.assertNotIn('qr', response.json)
        reference = response.json['payment_id']

        def notify(method):
            body = json.dumps({
                'id': 'evt_alipay_fixture', 'object': 'event', 'type': 'payment_intent.succeeded',
                'livemode': True,
                'data': {'object': {'id': intent_id, 'object': 'payment_intent',
                                    'metadata': {'web3x_alipay_order': reference},
                                    'status': 'succeeded', 'currency': 'cny', 'livemode': True,
                                    'payment_method_types': [method],
                                    'amount': 1200, 'amount_received': 1200}},
            })
            timestamp = int(time.time())
            signature = hmac.new(SECRET.encode(), f'{timestamp}.{body}'.encode(), hashlib.sha256).hexdigest()
            return self.client.post('/api/stripe/webhook', data=body, content_type='application/json',
                                    headers={'Stripe-Signature': f't={timestamp},v1={signature}'})

        self.assertEqual(notify('wechat_pay').status_code, 400)
        self.assertEqual(notify('alipay').status_code, 200)
        self.assertEqual(notify('alipay').status_code, 200)
        self.assertEqual(Order.query.one().status, 'completed')
        self.activate.assert_called_once()
