import hashlib
import hmac
import json
import os
import time
import unittest
from unittest.mock import patch

from flask import Flask

from app import Order, User, app, db
from three_xui import PanelError


SECRET = 'whsec_local_test'
CHECKOUT_URL = 'https://checkout.stripe.com/g/pay/cs_test_checkout'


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
            'STRIPE_SECRET_KEY': 'sk_test_fixture', 'STRIPE_WEBHOOK_SECRET': SECRET,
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
            'id': 'cs_test_checkout', 'url': CHECKOUT_URL, 'expires_at': int(time.time()) + 3600, 'livemode': False,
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

    def webhook(self, reference, *, amount=900, paid=True, signed=True, livemode=False):
        body = json.dumps({
            'id': 'evt_test', 'object': 'event', 'type': 'checkout.session.completed',
            'livemode': livemode,
            'data': {'object': {'id': 'cs_test_checkout', 'object': 'checkout.session',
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
        self.assertEqual(self.checkout.call_args.kwargs['amount'], 900)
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
        self.assertEqual(self.webhook(reference, livemode=True).status_code, 400)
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
