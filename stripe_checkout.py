"""Stripe Checkout and QR rendering for Web3X purchases."""

import base64
from io import BytesIO
from urllib.parse import urlsplit

import qrcode
from qrcode.image.svg import SvgPathImage
import stripe


def create_checkout(secret_key, *, reference, name, amount, success_url, cancel_url):
    client = stripe.StripeClient(secret_key, max_network_retries=1, http_client=stripe.RequestsClient(timeout=8))
    return client.v1.checkout.sessions.create(
        {
            'mode': 'payment',
            'payment_method_options': {'wechat_pay': {'client': 'web'}},
            'client_reference_id': reference,
            'success_url': success_url,
            'cancel_url': cancel_url,
            'line_items': [{
                'quantity': 1,
                'price_data': {
                    'currency': 'cny',
                    'unit_amount': amount,
                    'product_data': {'name': name},
                },
            }],
        },
        options={'idempotency_key': f'web3x-checkout-{reference}'},
    )


def checkout_url(value):
    if not isinstance(value, str):
        raise ValueError('Stripe Checkout 未返回支付地址')
    parts = urlsplit(value)
    if (parts.scheme != 'https' or parts.netloc != 'checkout.stripe.com'
            or not parts.path.startswith(('/c/pay/', '/g/pay/'))):
        raise ValueError('Stripe Checkout 支付地址无效')
    return value


def checkout_qr(url):
    return payment_qr(checkout_url(url))


def payment_qr(url):
    qr = qrcode.QRCode(box_size=4, border=4, image_factory=SvgPathImage)
    qr.add_data(url)
    output = BytesIO()
    qr.make_image().save(output)
    return 'data:image/svg+xml;base64,' + base64.b64encode(output.getvalue()).decode('ascii')


def wechat_intent(secret_key, *, reference, name, amount, intent_id=None):
    client = stripe.StripeClient(secret_key, max_network_retries=1, http_client=stripe.RequestsClient(timeout=8))
    if intent_id:
        return client.v1.payment_intents.retrieve(intent_id)
    return client.v1.payment_intents.create(
        {
            'amount': amount,
            'currency': 'cny',
            'description': name,
            'payment_method_types': ['wechat_pay'],
            'payment_method_data': {'type': 'wechat_pay'},
            'payment_method_options': {'wechat_pay': {'client': 'web'}},
            'metadata': {'web3x_wechat_order': reference},
            'confirm': True,
        },
        options={'idempotency_key': f'web3x-wechat-{reference}'},
    )


def cancel_wechat_intent(secret_key, intent_id):
    client = stripe.StripeClient(secret_key, max_network_retries=1, http_client=stripe.RequestsClient(timeout=8))
    return client.v1.payment_intents.cancel(intent_id)


def wechat_qr(intent):
    action = intent.get('next_action') or {}
    if action.get('type') != 'wechat_pay_display_qr_code':
        raise ValueError('Stripe 未返回微信订单付款码')
    code = (action.get('wechat_pay_display_qr_code') or {}).get('data')
    if not isinstance(code, str) or not code or len(code) > 2048:
        raise ValueError('Stripe 返回的微信订单付款码无效')
    return payment_qr(code)


def stripe_alipay_intent(secret_key, *, reference, name, amount, intent_id=None, return_url):
    client = stripe.StripeClient(secret_key, max_network_retries=1, http_client=stripe.RequestsClient(timeout=8))
    if intent_id:
        return client.v1.payment_intents.retrieve(intent_id)
    return client.v1.payment_intents.create(
        {
            'amount': amount,
            'currency': 'cny',
            'description': name,
            'payment_method_types': ['alipay'],
            'payment_method_data': {'type': 'alipay'},
            'metadata': {'web3x_alipay_order': reference},
            'return_url': return_url,
            'confirm': True,
        },
        options={'idempotency_key': f'web3x-alipay-{reference}'},
    )


def stripe_alipay_url(intent):
    action = intent.get('next_action') or {}
    kind = action.get('type')
    if kind not in ('alipay_handle_redirect', 'redirect_to_url'):
        raise ValueError('Stripe 未返回支付宝授权地址')
    url = (action.get(kind) or {}).get('url')
    if not isinstance(url, str):
        raise ValueError('Stripe 未返回支付宝授权地址')
    parts = urlsplit(url)
    if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
            or parts.port not in (None, 443)
            or not (parts.hostname in ('pm-redirects.stripe.com', 'hooks.stripe.com', 'alipay.com')
                    or parts.hostname.endswith('.alipay.com'))):
        raise ValueError('Stripe 支付宝授权地址无效')
    return url
