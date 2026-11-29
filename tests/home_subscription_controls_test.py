import unittest
from types import SimpleNamespace

from flask import render_template

from app import app


class HomeSubscriptionControlsTest(unittest.TestCase):
    def test_home_renders_live_subscription_actions(self):
        with app.test_request_context('/home'):
            page = render_template(
                'home.html', username='demo',
                current_order=SimpleNamespace(id=42, product_name='Web 入门套件', price=9),
                subscription_csrf='test-csrf',
            )
        self.assertIn('href="/purchase">续订</a>', page)
        self.assertIn('data-subscription-action="cancel"', page)
        self.assertIn('data-subscription-action="reset"', page)
        self.assertIn('id="subscription-confirm"', page)
        self.assertIn('/api/subscription/cancel', page)
        self.assertIn('/api/subscription/reset', page)
        self.assertNotIn('功能尚未开放', page)
