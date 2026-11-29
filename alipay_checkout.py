"""RSA2 requests and notifications for Alipay website payments."""

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import requests


GATEWAYS = {
    'sandbox': 'https://openapi-sandbox.dl.alipaydev.com/gateway.do',
    'live': 'https://openapi.alipay.com/gateway.do',
}
PAYMENT_TTL = 30 * 60


def signing_content(fields):
    return '&'.join(f'{key}={value}' for key, value in sorted(fields.items()) if value).encode('utf-8')


@dataclass(frozen=True)
class AlipaySettings:
    mode: str
    app_id: str
    seller_id: str
    private_key_file: str
    public_key_file: str

    @property
    def gateway(self):
        return GATEWAYS[self.mode]


def alipay_settings():
    settings = AlipaySettings(*(os.getenv(f'ALIPAY_{name}', '').strip() for name in (
        'MODE', 'APP_ID', 'SELLER_ID', 'PRIVATE_KEY_FILE', 'PUBLIC_KEY_FILE',
    )))
    if (settings.mode in GATEWAYS and settings.app_id.isascii() and settings.app_id.isdigit()
            and settings.seller_id.isascii() and settings.seller_id.isdigit()
            and settings.private_key_file and settings.public_key_file):
        return settings
    return None


def payment_fields(settings, *, mobile, reference, name, cents, notify_url, return_url, expires_at):
    china_time = timezone(timedelta(hours=8))
    fields = {
        'app_id': settings.app_id,
        'method': 'alipay.trade.wap.pay' if mobile else 'alipay.trade.precreate',
        'charset': 'utf-8',
        'format': 'JSON',
        'sign_type': 'RSA2',
        'timestamp': datetime.now(china_time).strftime('%Y-%m-%d %H:%M:%S'),
        'version': '1.0',
        'notify_url': notify_url,
        'biz_content': json.dumps({
            'out_trade_no': reference,
            'subject': name,
            'total_amount': f'{cents // 100}.{cents % 100:02d}',
            'time_expire': datetime.fromtimestamp(expires_at, china_time).strftime('%Y-%m-%d %H:%M:%S'),
            **({'product_code': 'QUICK_WAP_WAY', 'quit_url': return_url} if mobile else {}),
        }, ensure_ascii=False, separators=(',', ':')),
    }
    if mobile:
        fields['return_url'] = return_url
    with open(settings.private_key_file, 'rb') as key_file:
        key = serialization.load_pem_private_key(key_file.read(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise ValueError('Invalid Alipay RSA2 private key')
    fields['sign'] = base64.b64encode(key.sign(signing_content(fields), padding.PKCS1v15(), hashes.SHA256())).decode('ascii')
    return fields


def precreate_qr(settings, fields, reference):
    response = requests.post(settings.gateway, data=fields, timeout=(4, 8), allow_redirects=False)
    response.raise_for_status()
    payload = response.json()
    result = payload.get('alipay_trade_precreate_response') if isinstance(payload, dict) else None
    if not isinstance(result, dict) or result.get('code') != '10000' or result.get('out_trade_no') != reference:
        raise ValueError('Alipay rejected precreate')
    url = result.get('qr_code')
    if not isinstance(url, str):
        raise ValueError('Alipay did not return a QR URL')
    parts = urlsplit(url)
    if parts.scheme not in ('https', 'http') or parts.netloc not in ('qr.alipay.com', 'qr.alipaydev.com') or not parts.path.strip('/'):
        raise ValueError('Invalid Alipay QR URL')
    return url


def valid_notification(settings, fields):
    if fields.get('sign_type') != 'RSA2' or not fields.get('sign'):
        return False
    try:
        with open(settings.public_key_file, 'rb') as key_file:
            key = serialization.load_pem_public_key(key_file.read())
        if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 2048:
            return False
        signature = base64.b64decode(fields['sign'], validate=True)
        signed = {key: value for key, value in fields.items() if key not in ('sign', 'sign_type')}
        key.verify(signature, signing_content(signed), padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError):
        return False
    return True
