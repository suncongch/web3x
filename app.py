from markupsafe import Markup
from flask import (Flask, Response, abort, current_app, g, render_template, request,
                   redirect, url_for, session, jsonify, flash, get_flashed_messages, send_file)
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import gzip
import json
import logging
import os
import re
import secrets
import smtplib
import ssl
import string
import tempfile
import hashlib
import hmac
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.errors import MessageError
from email.headerregistry import Address
from email.message import EmailMessage
from pathlib import Path
from dotenv import dotenv_values, load_dotenv
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import selectinload
from clash_config import INCLUDE_PATTERN, node_order_rank
from three_xui import PanelError, ThreeXUI
from subscription import (REMAINING_DAYS_NODE_NAME, USAGE_NODE_NAME, SubscriptionError,
                          SubscriptionUnavailable, build_subscription, cached_rule_config, clash_attachment_filename,
                          extra_urls, inventory_nodes, node_identity, panel_subscription_base, public_url)
from urllib.parse import quote

import click
import requests
import stripe
from alipay_checkout import PAYMENT_TTL, alipay_settings, payment_fields, precreate_qr, valid_notification
from stripe_checkout import (cancel_wechat_intent, checkout_qr, checkout_url, create_checkout,
                             payment_qr, stripe_alipay_intent, stripe_alipay_url, wechat_intent, wechat_qr)

env_path = Path(__file__).resolve().parent / '.env'
load_dotenv(env_path)
public_base_url = dotenv_values(env_path).get('PUBLIC_BASE_URL')
if public_base_url is not None:
    os.environ['PUBLIC_BASE_URL'] = public_base_url

app = Flask(__name__)
app.logger.setLevel(logging.INFO)
for logger_name in ('subscription', 'three_xui'):
    timing_logger = logging.getLogger(logger_name)
    timing_logger.setLevel(logging.INFO)
    for handler in app.logger.handlers:
        if handler not in timing_logger.handlers:
            timing_logger.addHandler(handler)
    timing_logger.propagate = False

app.config['SECRET_KEY'] = os.environ.get('FLASK_SECRET_KEY') or 'your-secret-key-change-this'
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///users.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    can_use_external_nodes = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    can_purchase_without_payment = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    show_flclash_usage = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    stripe_sandbox = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    subscription_price_percent = db.Column(db.Integer, nullable=False, default=100, server_default='100')
    expiry_email_enabled = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    expiry_email_sent_for = db.Column(db.BigInteger, nullable=False, default=0, server_default='0')
    deleted_at = db.Column(db.DateTime, nullable=True)
    session_version = db.Column(db.Integer, nullable=False, default=0, server_default='0')

    def set_password(self, password):
        self.password = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password, password)

class Order(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    product_name = db.Column(db.String(120), nullable=False)
    price = db.Column(db.Float, nullable=False)
    status = db.Column(db.String(20), default='completed')
    direct_purchase_key = db.Column(db.String(36))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class StripePayment(db.Model):
    id = db.Column(db.String(32), primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=False, unique=True)
    checkout_session_id = db.Column(db.String(255), unique=True)
    checkout_url = db.Column(db.Text)
    livemode = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    expires_at = db.Column(db.Integer, nullable=False)
    order = db.relationship('Order')


class StripeIntentPayment(db.Model):
    __tablename__ = 'wechat_payment'

    id = db.Column(db.String(32), primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=False, unique=True)
    provider_transaction_id = db.Column(db.String(255), unique=True)
    payment_method = db.Column(db.String(16), nullable=False, default='wechat_pay', server_default='wechat_pay')
    livemode = db.Column(db.Boolean, nullable=False)
    expires_at = db.Column(db.Integer, nullable=False)
    order = db.relationship('Order')


class AlipayPayment(db.Model):
    id = db.Column(db.String(32), primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=False, unique=True)
    provider_transaction_id = db.Column(db.String(64), unique=True)
    mode = db.Column(db.String(8), nullable=False)
    app_id = db.Column(db.String(32), nullable=False)
    seller_id = db.Column(db.String(32), nullable=False)
    mobile = db.Column(db.Boolean, nullable=False)
    qr_url = db.Column(db.Text)
    expires_at = db.Column(db.Integer, nullable=False)
    order = db.relationship('Order')


TICKET_CATEGORIES = ('技术问题', '账户问题', '计费问题', '功能请求', '其他')
TICKET_STATUSES = ('open', 'in_progress', 'resolved', 'closed')
TICKET_IMAGE_MIME_TYPES = ('image/png', 'image/jpeg', 'image/webp', 'image/gif')
DEFAULT_TICKET_CATEGORY = '其他'
DEFAULT_TICKET_SUBJECT = '在线客服会话'
TICKET_STATUS_LABELS = {
    'open': '待处理',
    'in_progress': '处理中',
    'resolved': '已解决',
    'closed': '已关闭',
}

PURCHASE_PLANS = {
    'web 试用套件': {
        'allow_repeat': False,
        'activate_total_gb': 35,
        'extend_days': 30,
    },
    'Web 入门套件': {
        'billing_period': '每月',
        'icon': '📱',
        'price_cents': 1200,
        'activate_total_gb': 100,
        'extend_days': 31,
    },
    'web 高级套件': {
        'billing_period': '每季度',
        'icon': '🚀',
        'price_cents': 3000,
        'registration_discount_eligible': True,
        'activate_total_gb': 100,
        'extend_days': 92,
    },
    'Web 半年套件': {
        'billing_period': '每半年',
        'icon': '📅',
        'price_cents': 6000,
        'registration_discount_eligible': True,
        'activate_total_gb': 100,
        'extend_days': 183,
    },
    'Web 年度套件': {
        'billing_period': '每年',
        'icon': '🗓️',
        'price_cents': 12000,
        'registration_discount_eligible': True,
        'activate_total_gb': 100,
        'extend_days': 365,
    },
}


class Ticket(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    subject = db.Column(db.String(120), nullable=False)
    category = db.Column(db.String(20), nullable=False)
    content = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='open')
    admin_reply = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    closed_at = db.Column(db.DateTime, nullable=True)
    user = db.relationship('User')
    attachments = db.relationship('TicketAttachment', backref='ticket', lazy='select',
                                  cascade='all, delete-orphan')
    messages = db.relationship('TicketMessage', backref='ticket', lazy='select',
                               cascade='all, delete-orphan')


class TicketAttachment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    ticket_id = db.Column(db.Integer, db.ForeignKey('ticket.id'), nullable=False, index=True)
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(80), unique=True, nullable=False)
    mime_type = db.Column(db.String(50), nullable=False)
    size = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class TicketMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    ticket_id = db.Column(db.Integer, db.ForeignKey('ticket.id'), nullable=False, index=True)
    sender_role = db.Column(db.String(20), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    images = db.relationship('TicketMessageImage', backref='message', lazy='select',
                             cascade='all, delete-orphan')


class TicketMessageImage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey('ticket_message.id'), nullable=False, index=True)
    original_name = db.Column(db.String(255), nullable=False)
    stored_name = db.Column(db.String(80), unique=True, nullable=False)
    mime_type = db.Column(db.String(50), nullable=False)
    size = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


SUBSCRIPTION_RESET_PREFIX = '!'


class SubscriptionToken(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    token = db.Column(db.String(64), unique=True, nullable=False)


class PasswordReset(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    code_hash = db.Column(db.String(64), nullable=False, default='')
    expires_at = db.Column(db.Integer, nullable=False, default=0)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    sent_at = db.Column(db.Integer, nullable=False, default=0)
    window_started_at = db.Column(db.Integer, nullable=False, default=0)
    send_count = db.Column(db.Integer, nullable=False, default=0)


class AppSetting(db.Model):
    key = db.Column(db.String(80), primary_key=True)
    value = db.Column(db.Text, nullable=False)


with app.app_context(), db.engine.begin() as connection:
    # Serialize schema checks across Gunicorn workers opening the same SQLite database.
    connection.exec_driver_sql('BEGIN IMMEDIATE')
    db.metadata.create_all(bind=connection)
    user_columns = {column['name'] for column in inspect(connection).get_columns('user')}
    if 'can_use_external_nodes' not in user_columns:
        connection.exec_driver_sql(
            'ALTER TABLE user ADD COLUMN can_use_external_nodes BOOLEAN NOT NULL DEFAULT 0')
    if 'deleted_at' not in user_columns:
        connection.exec_driver_sql('ALTER TABLE user ADD COLUMN deleted_at DATETIME')
    if 'session_version' not in user_columns:
        connection.exec_driver_sql('ALTER TABLE user ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0')

    if 'can_purchase_without_payment' not in user_columns:
        connection.exec_driver_sql(
            'ALTER TABLE user ADD COLUMN can_purchase_without_payment BOOLEAN NOT NULL DEFAULT 0')
    if 'show_flclash_usage' not in user_columns:
        connection.exec_driver_sql(
            'ALTER TABLE user ADD COLUMN show_flclash_usage BOOLEAN NOT NULL DEFAULT 0')
    if 'stripe_sandbox' not in user_columns:
        connection.exec_driver_sql('ALTER TABLE user ADD COLUMN stripe_sandbox BOOLEAN NOT NULL DEFAULT 0')
    if 'subscription_price_percent' not in user_columns:
        connection.exec_driver_sql('ALTER TABLE user ADD COLUMN subscription_price_percent INTEGER NOT NULL DEFAULT 100')
        if 'has_registration_discount' in user_columns:
            connection.exec_driver_sql('UPDATE user SET subscription_price_percent = 80 WHERE has_registration_discount = 1')
    if 'expiry_email_enabled' not in user_columns:
        connection.exec_driver_sql('ALTER TABLE user ADD COLUMN expiry_email_enabled BOOLEAN NOT NULL DEFAULT 1')
    if 'expiry_email_sent_for' not in user_columns:
        connection.exec_driver_sql('ALTER TABLE user ADD COLUMN expiry_email_sent_for BIGINT NOT NULL DEFAULT 0')
    stripe_columns = {column['name'] for column in inspect(connection).get_columns('stripe_payment')}
    if 'livemode' not in stripe_columns:
        connection.exec_driver_sql('ALTER TABLE stripe_payment ADD COLUMN livemode BOOLEAN NOT NULL DEFAULT 0')
        connection.exec_driver_sql("UPDATE stripe_payment SET livemode=1 WHERE checkout_session_id GLOB 'cs_live_*'")
    intent_columns = {column['name'] for column in inspect(connection).get_columns('wechat_payment')}
    if 'payment_method' not in intent_columns:
        connection.exec_driver_sql(
            "ALTER TABLE wechat_payment ADD COLUMN payment_method VARCHAR(16) NOT NULL DEFAULT 'wechat_pay'")
    order_columns = {column['name'] for column in inspect(connection).get_columns('order')}
    if 'direct_purchase_key' not in order_columns:
        connection.exec_driver_sql('ALTER TABLE "order" ADD COLUMN direct_purchase_key VARCHAR(36)')
    connection.exec_driver_sql(
        'CREATE UNIQUE INDEX IF NOT EXISTS order_direct_purchase_key_idx ON "order" (direct_purchase_key)')


def current_product(user_id):
    latest = (Order.query.filter(Order.user_id == user_id, Order.status.in_(('completed', 'cancelled')))
              .order_by(Order.created_at.desc(), Order.id.desc()).first())
    return latest if latest is not None and latest.status == 'completed' else None


DEFAULT_INBOUNDS_KEY = 'default_inbounds'


def configured_inbounds(key):
    setting = db.session.get(AppSetting, key)
    return set(json.loads(setting.value)) if setting else None


def store_inbounds(key, ids):
    setting = db.session.get(AppSetting, key)
    value = json.dumps(sorted(ids))
    if setting is None:
        db.session.add(AppSetting(key=key, value=value))
    else:
        setting.value = value


def apply_purchase_plan(user, product_name, purchased_at):
    plan = PURCHASE_PLANS[product_name]
    panel = ThreeXUI()
    allowed = configured_inbounds(f'user_inbounds_{user.id}')
    if allowed is None:
        allowed = configured_inbounds(DEFAULT_INBOUNDS_KEY)
    first_purchase = (Order.query.filter(Order.user_id == user.id, Order.status.in_(('completed', 'cancelled')))
                      .order_by(Order.created_at, Order.id).first())
    first_purchase_at = min(purchased_at, first_purchase.created_at) if first_purchase else purchased_at
    purchase_day = first_purchase_at.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=8))).day
    panel.ensure_client_plan(
        user.username,
        user.email,
        activate_total_gb=plan['activate_total_gb'],
        extend_days=plan['extend_days'],
        traffic_reset_day=min(purchase_day, 28),
        allowed_inbound_ids=allowed,
    )


def random_client_email():
    return ''.join(secrets.choice(string.ascii_letters + string.digits)
                   for _ in range(8))


def start_user_session(user):
    session.clear()
    session['user_id'] = user.id
    session['username'] = user.username
    session['user_session_version'] = user.session_version


def admin_configuration():
    username = os.environ.get('ADMIN_USERNAME', '').strip()
    password_hash = os.environ.get('ADMIN_PASSWORD_HASH', '').strip()
    secret = current_app.config.get('SECRET_KEY')
    valid_hash = re.fullmatch(r'pbkdf2:sha256:[1-9]\d*\$[A-Za-z0-9]+\$[0-9a-f]{64}', password_hash)
    if not username or not valid_hash or not secret or secret == 'your-secret-key-change-this':
        current_app.logger.error('管理员服务需要配置 ADMIN_USERNAME、ADMIN_PASSWORD_HASH 和独立的 FLASK_SECRET_KEY')
        abort(503, '管理员服务尚未安全配置，请联系管理员')
    return username, password_hash


def admin_fingerprint(username, password_hash):
    key = current_app.config['SECRET_KEY'].encode('utf-8')
    credentials = (username + '\0' + password_hash).encode('utf-8')
    return hmac.new(key, credentials, hashlib.sha256).hexdigest()


def admin_authenticated(username, password_hash):
    fingerprint = session.get('admin_fingerprint', '')
    expires = session.get('admin_expires', 0)
    return (isinstance(fingerprint, str) and isinstance(expires, (int, float))
            and time.time() < expires
            and secrets.compare_digest(fingerprint, admin_fingerprint(username, password_hash)))


def admin_csrf_token():
    if 'admin_csrf' not in session:
        session['admin_csrf'] = secrets.token_urlsafe(32)
    return session['admin_csrf']


def verify_admin_csrf():
    expected = session.get('admin_csrf')
    supplied = request.form.get('csrf_token', '')
    if not isinstance(expected, str) or not secrets.compare_digest(expected.encode('utf-8'), supplied.encode('utf-8')):
        abort(400, '请求验证失败，请刷新页面重试')


def admin_page_number():
    value = request.args.get('page', '1')
    if not value.isascii() or not value.isdecimal() or len(value) > 9 or int(value) < 1:
        abort(400, '页码无效')
    return int(value)


def current_node_filter_pattern():
    setting = db.session.get(AppSetting, 'node_include_pattern')
    pattern = setting.value if setting is not None else INCLUDE_PATTERN.pattern
    try:
        return re.compile(pattern)
    except re.error as exc:
        current_app.logger.error('节点筛选条件无效：%s', exc)
        raise SubscriptionError('节点筛选条件无效，请联系管理员') from exc


def saved_node_order():
    setting = db.session.get(AppSetting, 'subscription_node_order')
    return setting.value if setting else ''


def current_node_order():
    return tuple(line.strip().casefold() for line in saved_node_order().splitlines() if line.strip())


def render_admin_dashboard(filter_pattern=None, filter_error=None):
    if filter_pattern is None:
        setting = db.session.get(AppSetting, 'node_include_pattern')
        filter_pattern = setting.value if setting is not None else INCLUDE_PATTERN.pattern
    return render_template('admin_dashboard.html', csrf_token=admin_csrf_token(),
                           filter_pattern=filter_pattern, filter_error=filter_error)


def render_admin_users():
    users = (User.query.filter(User.deleted_at.is_(None)).with_entities(User.id, User.username, User.email,
                                      User.can_use_external_nodes, User.can_purchase_without_payment,
                                      User.show_flclash_usage, User.stripe_sandbox, User.subscription_price_percent)
             .order_by(User.id).paginate(page=admin_page_number(), per_page=10, error_out=False))
    return render_template('admin_users.html', users=users, csrf_token=admin_csrf_token(),
                           usage=admin_user_usage(users.items))


def admin_user_usage(users):
    if not users:
        return {}
    try:
        panel = ThreeXUI()
        panel.login()
        clients = panel.list_clients()
    except PanelError:
        current_app.logger.warning('无法读取管理员用户列表的 3x-ui 流量信息')
        return dict.fromkeys((user.id for user in users), {'traffic': '获取失败', 'expiry': '获取失败'})

    users_by_identity = {(user.email, user.username): user.id for user in users}
    usage = {}
    china_time = timezone(timedelta(hours=8))
    for client in clients:
        key = (client['email'], client.get('comment'))
        if not isinstance(key[1], str) or key not in users_by_identity:
            continue
        traffic = client.get('traffic')
        total = client.get('totalGB')
        counters = [traffic.get(key) for key in ('up', 'down')] if isinstance(traffic, dict) else []
        traffic_label = '获取失败'
        if type(total) is int and total >= 0:
            if len(counters) == 2 and all(type(amount) is int and amount >= 0 for amount in counters):
                used = sum(counters)
                remaining = format_bytes(max(0, total - used)) if total else '不限'
                quota = format_bytes(total) if total else '不限'
                traffic_label = f'{remaining} / {quota}'
            elif total == 0:
                traffic_label = '不限'
        expiry = client.get('expiryTime')
        expiry_label = '获取失败'
        if type(expiry) is int:
            if expiry > 0:
                try:
                    expiry_label = datetime.fromtimestamp(expiry / 1000, china_time).strftime('%Y-%m-%d %H:%M')
                except (OverflowError, OSError, ValueError):
                    pass
            elif expiry == 0:
                expiry_label = '长期有效'
            else:
                expiry_label = '暂无到期时间'
        usage[users_by_identity[key]] = {'traffic': traffic_label, 'expiry': expiry_label}
    return usage


def ticket_upload_dir():
    directory = Path(current_app.instance_path) / 'ticket_uploads'
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def validate_ticket_images(files):
    specs = []
    for upload in files:
        if upload.mimetype not in TICKET_IMAGE_MIME_TYPES:
            return None, '仅支持 PNG/JPEG/WebP/GIF 图片。'
        upload.stream.seek(0, os.SEEK_END)
        size = upload.stream.tell()
        upload.stream.seek(0)
        if size <= 0:
            return None, '上传图片为空，请重新选择。'
        if size > 5 * 1024 * 1024:
            return None, '单张图片不能超过 5 MB。'
        extension = Path(secure_filename(upload.filename)).suffix.lower() or '.img'
        specs.append((upload, size, extension))
    return specs, None


def save_ticket_message_images(message_id, image_specs):
    saved_paths = []
    for upload, size, extension in image_specs:
        stored_name = secrets.token_hex(24) + extension
        path = ticket_upload_dir() / stored_name
        upload.save(path)
        saved_paths.append(path)
        db.session.add(TicketMessageImage(
            message_id=message_id,
            original_name=secure_filename(upload.filename) or 'image',
            stored_name=stored_name,
            mime_type=upload.mimetype,
            size=size,
        ))
    return saved_paths


def admin_session_active():
    username = os.environ.get('ADMIN_USERNAME', '').strip()
    password_hash = os.environ.get('ADMIN_PASSWORD_HASH', '').strip()
    valid_hash = re.fullmatch(r'pbkdf2:sha256:[1-9]\d*\$[A-Za-z0-9]+\$[0-9a-f]{64}', password_hash)
    if not username or not valid_hash:
        return False
    return admin_authenticated(username, password_hash)


def support_status_label(status):
    return TICKET_STATUS_LABELS.get(status, status)


def current_user_ticket(user_id):
    return (Ticket.query.options(selectinload(Ticket.messages).selectinload(TicketMessage.images),
                                 selectinload(Ticket.attachments))
            .filter_by(user_id=user_id).order_by(Ticket.id.desc()).first())


def render_support_page(status_code=200):
    ticket = current_user_ticket(session['user_id'])
    return render_template(
        'support.html',
        username=session.get('username'),
        ticket=ticket,
        status_labels=TICKET_STATUS_LABELS,
        image_mime_types=TICKET_IMAGE_MIME_TYPES,
    ), status_code


@app.before_request
def start_subscription_timing():
    if request.endpoint in ('subscription_links', 'subscription_content'):
        g.subscription_request_started = time.perf_counter()


@app.before_request
def clear_invalid_user_session():
    user_id = session.get('user_id')
    if user_id is not None:
        user = db.session.get(User, user_id)
        if (user is None or user.deleted_at is not None
                or session.get('user_session_version', 0) != user.session_version):
            session.pop('user_id', None)
            session.pop('username', None)
            session.pop('user_session_version', None)
            session.pop('subscription_csrf', None)


@app.after_request
def protect_admin_responses(response):
    if (request.path == '/admin' or request.path.startswith('/admin/')
            or request.endpoint in ('forgot_password', 'reset_password')):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
    started = getattr(g, 'subscription_request_started', None)
    if started is not None:
        app.logger.info('subscription_timing endpoint=%s stage=request_total elapsed_ms=%.1f status=%s',
                        request.endpoint, (time.perf_counter() - started) * 1000,
                        response.status_code)
    return response


@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    username, password_hash = admin_configuration()
    ticket_id = request.args.get('ticket_id', '')
    destination = (url_for('admin_tickets', ticket_id=ticket_id)
                   if re.fullmatch(r'[0-9]{1,19}', ticket_id) else url_for('admin_dashboard'))
    if request.method == 'POST':
        verify_admin_csrf()
        supplied_username = request.form.get('username', '')
        supplied_password = request.form.get('password', '')
        if len(supplied_username) > 128 or len(supplied_password) > 1024:
            abort(400, '用户名或密码过长')
        try:
            password_matches = check_password_hash(password_hash, supplied_password)
        except (ValueError, TypeError):
            current_app.logger.error('ADMIN_PASSWORD_HASH 配置无效')
            abort(503, '管理员服务尚未安全配置，请联系管理员')
        username_matches = secrets.compare_digest(username.encode('utf-8'), supplied_username.encode('utf-8'))
        if username_matches and password_matches:
            session.clear()
            session['admin_fingerprint'] = admin_fingerprint(username, password_hash)
            session['admin_expires'] = time.time() + 1800
            return redirect(destination)
        return render_template('admin_login.html', csrf_token=admin_csrf_token(),
                               error='用户名或密码错误'), 401
    if admin_authenticated(username, password_hash):
        return redirect(destination)
    return render_template('admin_login.html', csrf_token=admin_csrf_token())


@app.route('/admin')
def admin_dashboard():
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    if 'page' in request.args:
        return redirect(url_for('admin_users', page=admin_page_number()))
    return render_admin_dashboard()


@app.route('/admin/users')
def admin_users():
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    return render_admin_users()


@app.route('/admin/inbounds', defaults={'user_id': None}, methods=['GET', 'POST'])
@app.route('/admin/users/<int:user_id>/inbounds', methods=['GET', 'POST'])
def admin_inbounds(user_id):
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    if request.method == 'POST':
        verify_admin_csrf()

    user = User.query.filter_by(id=user_id, deleted_at=None).first_or_404() if user_id is not None else None
    return_page = admin_page_number() if user else None
    defaults = configured_inbounds(DEFAULT_INBOUNDS_KEY)
    key = f'user_inbounds_{user.id}' if user else DEFAULT_INBOUNDS_KEY
    inbounds, selected, client = [], set(), None
    error, status = None, 200
    try:
        if user and request.method == 'POST' and not lock_active_user(user.id):
            abort(404)
        panel = ThreeXUI()
        panel.login()
        inbounds = panel.list_inbounds()
        enabled = {item['id'] for item in inbounds if item['enable']}
        default_ids = enabled if defaults is None else defaults
        if user:
            client = panel.find_client(user.username, user.email)
        if client is not None:
            selected = panel.client_inbound_ids(client)
        elif user:
            saved = configured_inbounds(key)
            selected = default_ids if saved is None else saved
        else:
            selected = default_ids
        if request.method == 'POST':
            submitted = request.form.getlist('inbound_id')
            allowed = enabled | (selected & {item['id'] for item in inbounds} if client is not None else set())
            if any(value not in {str(inbound_id) for inbound_id in allowed} for value in submitted):
                error, status = '选项已变更，请重新选择可用入站。', 400
            elif not submitted and client is None:
                error, status = '请至少选择一个已启用的入站。', 400
            else:
                requested = {int(value) for value in submitted}
                if user and client is not None:
                    panel.set_client_inbounds(user.username, user.email, requested)
                store_inbounds(key, requested)
                db.session.commit()
                flash('入站设置已保存。', 'success')
                return redirect(url_for('admin_inbounds', user_id=user_id, page=return_page))
    except PanelError as exc:
        current_app.logger.warning('入站管理失败：%s', exc)
        error, status = f'{exc}。请刷新后核对面板中的当前设置。', 502
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('保存入站设置失败')
        error, status = '保存失败，请刷新后核对当前设置。', 500

    return render_template('admin_inbounds.html', user=user, inbounds=inbounds, selected=selected,
                           default_ids=defaults, client=client, error=error, return_page=return_page,
                           csrf_token=admin_csrf_token()), status


@app.route('/admin/node-filter', methods=['POST'])
def admin_update_node_filter():
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    verify_admin_csrf()
    pattern = request.form.get('include_pattern', '')
    if not pattern.strip():
        return render_admin_dashboard(pattern, '筛选条件不能为空。'), 400
    if len(pattern) > 2000:
        return render_admin_dashboard(pattern, '筛选条件不能超过 2000 个字符。'), 400
    try:
        re.compile(pattern)
    except re.error as exc:
        return render_admin_dashboard(pattern, f'正则表达式无效：{exc}'), 400
    setting = db.session.get(AppSetting, 'node_include_pattern')
    if setting is None:
        setting = AppSetting(key='node_include_pattern', value=pattern)
        db.session.add(setting)
    else:
        setting.value = pattern
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('保存节点筛选条件失败')
        return render_admin_dashboard(pattern, '筛选条件保存失败，请稍后重试。'), 500
    flash('节点筛选条件已更新。', 'success')
    return redirect(url_for('admin_dashboard'))


def node_lists():
    setting = db.session.get(AppSetting, 'subscription_node_lists')
    if setting is None:
        return (), frozenset()
    data = json.loads(setting.value)
    blocked = frozenset(map(node_identity, data['blocked']))
    ranked = tuple(dict.fromkeys(node_identity(name) for name in data['ranked']))
    return tuple(name for name in ranked if name not in blocked), blocked


NODE_DESCRIPTIONS_KEY = 'subscription_node_descriptions'
NODE_DESCRIPTION_LIMIT = 280


def node_descriptions():
    setting = db.session.get(AppSetting, NODE_DESCRIPTIONS_KEY)
    return json.loads(setting.value) if setting else {}


@app.route('/admin/node-order', methods=['GET', 'POST'])
def admin_update_node_order():
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))

    is_post = request.method == 'POST'
    refresh = is_post and request.form.get('action') == 'refresh'
    if is_post:
        verify_admin_csrf()
    if is_post and not refresh:
        value = request.form.get('node_lists', '')
        if len(value) > 512_000:
            abort(400, '节点列表过长')
        try:
            data = json.loads(value)
        except ValueError:
            abort(400, '节点列表格式无效')
        if not isinstance(data, dict) or set(data) != {'ranked', 'blocked'} or not all(
                isinstance(group, list) for group in data.values()):
            abort(400, '节点列表格式无效')
        nodes = data['ranked'] + data['blocked']
        if any(not isinstance(name, str) or not name.strip() or name != name.strip() or len(name) > 1024
               for name in nodes) or len(set(nodes)) != len(nodes):
            abort(400, '节点名称无效或重复')
        previous_ranked, previous_blocked = node_lists()
        submitted = set(nodes)
        raw_descriptions = request.form.get('node_descriptions')
        descriptions = None
        if raw_descriptions is not None:
            if len(raw_descriptions) > 512_000:
                abort(400, '节点描述过长')
            try:
                updates = json.loads(raw_descriptions)
            except ValueError:
                abort(400, '节点描述格式无效')
            if not isinstance(updates, dict) or not updates.keys() <= submitted or any(
                    not isinstance(description, str) or len(description) > NODE_DESCRIPTION_LIMIT
                    for description in updates.values()):
                abort(400, '节点描述无效')
            descriptions = node_descriptions()
            for name, description in updates.items():
                if description.strip():
                    descriptions[name] = description.strip()
                else:
                    descriptions.pop(name, None)
        # The editor shows live inventory only. Keep preferences for temporarily unavailable nodes.
        data['ranked'].extend(name for name in previous_ranked if name not in submitted)
        data['blocked'].extend(sorted(previous_blocked - submitted))
        try:
            db.session.merge(AppSetting(key='subscription_node_lists', value=json.dumps(data, ensure_ascii=False)))
            if descriptions is not None:
                db.session.merge(AppSetting(key=NODE_DESCRIPTIONS_KEY,
                                            value=json.dumps(descriptions, ensure_ascii=False)))
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception('保存订阅节点列表失败')
            flash('订阅节点列表保存失败，请稍后重试。', 'error')
        else:
            flash('订阅节点列表已保存。', 'success')
        return redirect(url_for('admin_update_node_order'))

    ranked, blocked = node_lists()
    keywords = current_node_order()
    try:
        nodes, warnings = inventory_nodes(ThreeXUI(), force=refresh)
    except PanelError:
        nodes, warnings = [], ['无法连接 3x-ui 面板。']
        nodes, extra_warnings = inventory_nodes(None, force=refresh)
        warnings.extend(extra_warnings)
    available = set(nodes)
    ranked = [name for name in ranked if name in available]
    blocked = blocked & available
    configured = set(ranked) | blocked
    remaining = [name for name in nodes if name not in configured]
    if not ranked and keywords:
        remaining.sort(key=lambda name: node_order_rank(keywords, name))
    return render_template('admin_node_order.html', ranked=[*ranked, *remaining], blocked=sorted(blocked),
                           descriptions=node_descriptions(), description_limit=NODE_DESCRIPTION_LIMIT,
                           warnings=warnings, refreshed=refresh, csrf_token=admin_csrf_token())


@app.route('/admin/users/<int:user_id>/external-nodes', methods=['POST'])
def admin_update_external_nodes(user_id):
    return update_admin_user_permission(user_id, 'can_use_external_nodes', '外部节点权限')


@app.route('/admin/users/<int:user_id>/free-purchase', methods=['POST'])
def admin_update_free_purchase(user_id):
    return update_admin_user_permission(user_id, 'can_purchase_without_payment', '免付款购买权限')


@app.route('/admin/users/<int:user_id>/flclash-usage', methods=['POST'])
def admin_update_flclash_usage(user_id):
    return update_admin_user_permission(user_id, 'show_flclash_usage', 'FlClash 信息显示')


@app.route('/admin/users/<int:user_id>/stripe-sandbox', methods=['POST'])
def admin_update_stripe_sandbox(user_id):
    return update_admin_user_permission(user_id, 'stripe_sandbox', 'Stripe 测试模式')


@app.post('/admin/users/<int:user_id>/subscription-discount')
def admin_update_subscription_discount(user_id):
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    verify_admin_csrf()
    page = admin_page_number()
    is_ajax = request.accept_mimetypes.best == 'application/json'
    value = request.form.get('price_percent', '').strip()
    if not re.fullmatch(r'[1-9][0-9]?|100', value):
        message = '套餐折扣请输入 1 到 100 之间的整数百分比。'
        if is_ajax:
            return jsonify(success=False, message=message), 400
        flash(message, 'error')
        return redirect(url_for('admin_users', page=page))
    try:
        updated = User.query.filter_by(id=user_id, deleted_at=None).update(
            {User.subscription_price_percent: int(value)}, synchronize_session=False)
        if updated != 1:
            db.session.rollback()
            abort(404)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('更新用户套餐折扣失败')
        message = '套餐折扣保存失败，请稍后重试。'
        if is_ajax:
            return jsonify(success=False, message=message), 500
        flash(message, 'error')
    else:
        if is_ajax:
            return jsonify(success=True, price_percent=int(value))
        flash('季度及以上套餐的折扣已更新。', 'success')
    return redirect(url_for('admin_users', page=page))


def update_admin_user_permission(user_id, field, label):
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    verify_admin_csrf()
    is_ajax = request.accept_mimetypes.best == 'application/json'
    enabled = request.form.get('enabled')
    if enabled not in (None, 'true'):
        abort(400, f'{label}值无效')
    user = User.query.filter_by(id=user_id, deleted_at=None).first_or_404()
    setattr(user, field, enabled == 'true')
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('更新用户%s失败', label)
        if is_ajax:
            return jsonify(success=False, message=f'{label}保存失败，请稍后重试。'), 500
        flash(f'{label}保存失败，请稍后重试。', 'error')
    else:
        if is_ajax:
            return jsonify(success=True, enabled=getattr(user, field))
        flash(f'{label}已更新。', 'success')
    return redirect(url_for('admin_users'))


def lock_active_user(user_id):
    # Keep purchase and panel access changes serialized with account deletion.
    return User.query.filter_by(id=user_id, deleted_at=None).update(
        {'deleted_at': None}, synchronize_session=False) == 1


def delete_ticket_records(ticket):
    filenames = {attachment.stored_name for attachment in ticket.attachments}
    filenames.update(image.stored_name for message in ticket.messages for image in message.images)
    db.session.delete(ticket)
    return filenames


def cleanup_ticket_uploads(filenames):
    upload_dir = Path(current_app.instance_path) / 'ticket_uploads'
    cleanup_failed = False
    for filename in filenames:
        try:
            if filename in ('', '.', '..') or Path(filename).name != filename:
                raise ValueError('工单附件文件名无效')
            (upload_dir / filename).unlink(missing_ok=True)
        except (OSError, ValueError):
            cleanup_failed = True
            current_app.logger.exception('清理已删除工单的附件失败')
    return not cleanup_failed


def erase_user_records(user):
    tickets = (Ticket.query.options(selectinload(Ticket.attachments),
                                    selectinload(Ticket.messages).selectinload(TicketMessage.images))
               .filter_by(user_id=user.id).all())
    filenames = set()
    for ticket in tickets:
        filenames.update(delete_ticket_records(ticket))

    user_orders = db.select(Order.id).where(Order.user_id == user.id)
    StripePayment.query.filter(StripePayment.order_id.in_(user_orders)).delete(synchronize_session=False)
    AlipayPayment.query.filter(AlipayPayment.order_id.in_(user_orders)).delete(synchronize_session=False)
    StripeIntentPayment.query.filter(StripeIntentPayment.order_id.in_(user_orders)).delete(synchronize_session=False)
    Order.query.filter_by(user_id=user.id).delete()
    SubscriptionToken.query.filter_by(user_id=user.id).delete()
    PasswordReset.query.filter_by(user_id=user.id).delete()
    AppSetting.query.filter_by(key=f'user_inbounds_{user.id}').delete()

    # Keep the retired primary key so an old session can never refer to a new account.
    retired_identity = 'deleted-' + secrets.token_hex(16)
    user.username = retired_identity
    user.email = retired_identity
    user.password = ''
    user.can_use_external_nodes = False
    user.can_purchase_without_payment = False
    user.show_flclash_usage = False
    user.stripe_sandbox = False
    user.expiry_email_enabled = False
    user.subscription_price_percent = 100
    user.expiry_email_sent_for = 0
    user.session_version = 0
    user.deleted_at = user.deleted_at or datetime.utcnow()
    return filenames


@app.route('/admin/users/<int:user_id>/delete', methods=['GET', 'POST'])
def admin_delete_user(user_id):
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    user = User.query.filter_by(id=user_id, deleted_at=None).first_or_404()
    if request.method == 'POST':
        verify_admin_csrf()
        try:
            if not lock_active_user(user_id):
                abort(404)
            panel = ThreeXUI()
            panel.login()
            if panel.find_client(user.username, user.email) is not None:
                try:
                    panel.delete_client(user.email)
                except PanelError:
                    current_app.logger.warning('3x-ui 删除请求失败，正在核实结果：user_id=%s', user_id)
                if panel.find_client(user.username, user.email) is not None:
                    raise PanelError('3x-ui 客户端仍存在')
            removed_username = user.username
            filenames = erase_user_records(user)
            db.session.commit()
        except PanelError:
            db.session.rollback()
            current_app.logger.exception('删除用户时无法确认 3x-ui 客户端已移除：user_id=%s', user_id)
            return render_template('admin_delete_user.html', user=user, csrf_token=admin_csrf_token(),
                                   error='无法确认 3x-ui 客户端已移除，请稍后重试。'), 502
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception('删除用户失败：user_id=%s', user_id)
            return render_template('admin_delete_user.html', user=user, csrf_token=admin_csrf_token(),
                                   error='保存删除状态失败，请重试。'), 500
        if cleanup_ticket_uploads(filenames):
            flash(f'已删除用户 {removed_username} 及其记录。', 'success')
        else:
            flash(f'用户 {removed_username} 已删除，部分工单附件文件未能清理。', 'error')
        return redirect(url_for('admin_users'))
    return render_template('admin_delete_user.html', user=user, csrf_token=admin_csrf_token())


@app.route('/admin/users/<int:user_id>/orders')
def admin_user_orders(user_id):
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    user = (User.query.with_entities(User.id, User.username, User.email)
            .filter_by(id=user_id, deleted_at=None).first_or_404())
    orders = (Order.query.with_entities(Order.id, Order.product_name, Order.price, Order.status, Order.created_at)
              .filter_by(user_id=user_id).order_by(Order.id.desc())
              .paginate(page=admin_page_number(), per_page=25, error_out=False))
    return render_template('admin_orders.html', user=user, orders=orders, csrf_token=admin_csrf_token())


@app.route('/admin/logout', methods=['POST'])
def admin_logout():
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    verify_admin_csrf()
    session.clear()
    return redirect(url_for('admin_login'))


@app.route('/admin/refresh-rules', methods=['POST'])
def admin_refresh_rules():
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    verify_admin_csrf()
    try:
        cached_rule_config(force=True)
    except SubscriptionError as exc:
        current_app.logger.error('管理员刷新分流规则缓存失败：%s', exc)
        flash('分流规则缓存刷新失败，原缓存未改变。请检查服务器日志。', 'error')
    else:
        flash('分流规则缓存刷新成功。', 'success')
    return redirect(url_for('admin_dashboard'))


@app.route('/admin/tickets')
def admin_tickets():
    username, password_hash = admin_configuration()
    ticket_id = request.args.get('ticket_id', '')
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login', ticket_id=ticket_id or None))
    tickets = (Ticket.query.options(selectinload(Ticket.user), selectinload(Ticket.attachments),
                                    selectinload(Ticket.messages).selectinload(TicketMessage.images))
               .order_by(Ticket.updated_at.desc(), Ticket.id.desc()).all())
    selected = None
    if re.fullmatch(r'[0-9]{1,19}', ticket_id):
        selected = next((ticket for ticket in tickets if ticket.id == int(ticket_id)), None)
    if selected is None and tickets:
        selected = tickets[0]
    return render_template('admin_tickets.html', tickets=tickets, selected_ticket=selected,
                           csrf_token=admin_csrf_token(), status_labels=TICKET_STATUS_LABELS,
                           status_options=TICKET_STATUSES, staff_recipient=support_staff_recipient())


SUPPORT_STAFF_RECIPIENT_KEY = 'support_staff_recipient'


def support_staff_recipient():
    setting = db.session.get(AppSetting, SUPPORT_STAFF_RECIPIENT_KEY)
    if setting is not None:
        return setting.value
    return os.environ.get('GMAIL_SMTP_ADMIN_RECIPIENT', '').strip()


@app.route('/admin/tickets/notification-settings', methods=['POST'])
def admin_update_ticket_notification_settings():
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    verify_admin_csrf()
    recipient = request.form.get('recipient', '').strip()
    if recipient:
        try:
            if len(recipient) > 254 or '@' not in recipient:
                raise ValueError
            Address(addr_spec=recipient)
        except (ValueError, MessageError):
            flash('请输入有效的提醒邮箱地址。', 'error')
            return redirect(url_for('admin_tickets'))

    setting = db.session.get(AppSetting, SUPPORT_STAFF_RECIPIENT_KEY)
    if setting is None:
        db.session.add(AppSetting(key=SUPPORT_STAFF_RECIPIENT_KEY, value=recipient))
    else:
        setting.value = recipient
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('保存工单提醒邮箱失败')
        flash('工单提醒邮箱保存失败，请重试。', 'error')
    else:
        flash('工单提醒邮箱已更新。' if recipient else '工单邮件提醒已关闭。', 'success')
    return redirect(url_for('admin_tickets'))


@app.route('/admin/tickets/<int:ticket_id>/delete', methods=['POST'])
def admin_delete_ticket(ticket_id):
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    verify_admin_csrf()
    try:
        # Serialize the cascade with replies so a message cannot arrive during deletion.
        Ticket.query.filter_by(id=ticket_id).update({'updated_at': Ticket.updated_at}, synchronize_session=False)
        ticket = (Ticket.query.options(selectinload(Ticket.attachments),
                                       selectinload(Ticket.messages).selectinload(TicketMessage.images))
                  .filter_by(id=ticket_id).first_or_404())
        filenames = delete_ticket_records(ticket)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('删除工单失败：ticket_id=%s', ticket_id)
        flash('删除工单失败，请重试。', 'error')
        return redirect(url_for('admin_tickets', ticket_id=ticket_id))

    if not cleanup_ticket_uploads(filenames):
        flash(f'工单 #{ticket_id} 已删除，部分附件文件未能清理。', 'error')
    else:
        flash(f'已删除工单 #{ticket_id}。', 'success')
    return redirect(url_for('admin_tickets'))


@app.route('/admin/tickets/<int:ticket_id>', methods=['POST'])
def admin_update_ticket(ticket_id):
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    verify_admin_csrf()
    status = request.form.get('status', '').strip()
    if status not in TICKET_STATUSES:
        abort(400, '工单状态无效')
    ticket = Ticket.query.filter_by(id=ticket_id).first_or_404()
    ticket.status = status
    ticket.updated_at = datetime.utcnow()
    if status in ('resolved', 'closed'):
        ticket.closed_at = datetime.utcnow()
    else:
        ticket.closed_at = None
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('更新工单失败')
        flash('工单更新失败，请稍后重试。', 'error')
    else:
        flash(f'工单 #{ticket.id} 已更新为“{support_status_label(status)}”。', 'success')
    return redirect(url_for('admin_tickets', ticket_id=ticket.id))


def gmail_credentials():
    sender = os.environ.get('GMAIL_SMTP_USERNAME', '').strip()
    password = ''.join(os.environ.get('GMAIL_SMTP_APP_PASSWORD', '').split())
    return sender, password


def send_gmail_message(recipient, subject, body, *, sender_name='Web3X'):
    sender, password = gmail_credentials()
    if not sender or not password or '@' not in recipient:
        return False
    try:
        email = EmailMessage()
        email['From'] = Address(display_name=sender_name, addr_spec=sender)
        email['To'] = Address(addr_spec=recipient)
        email['Subject'] = subject
        email.set_content(body)
        with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=5, context=ssl.create_default_context()) as smtp:
            smtp.login(sender, password)
            smtp.send_message(email)
        return True
    except (OSError, ValueError, MessageError) as exc:
        current_app.logger.warning('Gmail 发送失败：error_type=%s', type(exc).__name__)
        return False


EXPIRY_NOTICE_DAYS = 3


@app.cli.command('send-expiry-reminders')
def send_expiry_reminders():
    """Send one email per subscription expiration in the reminder window."""
    if not all(gmail_credentials()):
        raise click.ClickException('Gmail SMTP 尚未配置')

    now = datetime.now(timezone.utc)
    start_ms = int(now.timestamp() * 1000)
    end_ms = int((now + timedelta(days=EXPIRY_NOTICE_DAYS)).timestamp() * 1000)
    try:
        panel = ThreeXUI()
        panel.login()
        clients = {
            (client['email'], client.get('comment')): client['expiryTime']
            for client in panel.list_clients()
            if client.get('enable') is True and isinstance(client.get('comment'), str)
            and type(client.get('expiryTime')) is int and start_ms < client['expiryTime'] <= end_ms
        }
    except PanelError as exc:
        raise click.ClickException('无法读取 3x-ui 到期信息') from exc

    users = db.session.execute(db.select(User.id, User.username, User.email).where(
        User.deleted_at.is_(None), User.expiry_email_enabled.is_(True), User.email.contains('@')
    )).all()
    db.session.rollback()
    sent = failed = 0
    for user_id, username, email in users:
        expiry = clients.get((email, username))
        if expiry is None:
            continue
        if not lock_active_user(user_id):
            db.session.rollback()
            continue
        user = db.session.get(User, user_id)
        if (user.email != email or user.username != username or not user.expiry_email_enabled
                or user.expiry_email_sent_for == expiry or current_product(user_id) is None):
            db.session.rollback()
            continue
        previous = user.expiry_email_sent_for
        user.expiry_email_sent_for = expiry
        db.session.commit()

        expires_at = datetime.fromtimestamp(expiry / 1000, timezone(timedelta(hours=8)))
        body = f'你的 Web3X 订阅将于 {expires_at:%Y-%m-%d %H:%M}（北京时间）到期。如需继续使用，请登录网站续订。'
        if send_gmail_message(email, 'Web3X 订阅即将到期', body):
            sent += 1
        else:
            # Retry a failed delivery during the reminder window without overwriting a newer claim.
            User.query.filter_by(id=user_id, expiry_email_sent_for=expiry, deleted_at=None).update(
                {'expiry_email_sent_for': previous}, synchronize_session=False)
            db.session.commit()
            failed += 1
    click.echo(f'已发送 {sent} 封到期提醒。')
    if failed:
        raise click.ClickException(f'{failed} 封提醒发送失败，将在下次运行时重试。')


def send_support_notification(recipient, subject, body, path, ticket_id):
    if not recipient or not all(gmail_credentials()):
        return False
    try:
        body += f"\n\n{public_url()}{path}"
    except SubscriptionError:
        pass
    if send_gmail_message(recipient, subject, body, sender_name='Web3X 客服'):
        return True
    current_app.logger.warning('客服邮件提醒未发送：ticket_id=%s', ticket_id)
    return False


def notify_support_reply(ticket):
    user = ticket.user
    if user is None or user.deleted_at is not None:
        return False
    recipient = os.environ.get('GMAIL_SMTP_RECIPIENT', '').strip() or user.email
    return send_support_notification(
        recipient, 'Web3X 有新的客服回复',
        '你收到了一条新的 Web3X 客服回复。请登录网站，在「客服」页面查看消息。',
        url_for('support'), ticket.id,
    )


def notify_support_staff(ticket):
    recipient = support_staff_recipient()
    return send_support_notification(
        recipient, 'Web3X 有新的工单消息',
        '有用户发送了新的工单消息。请登录管理员后台查看工单。',
        url_for('admin_tickets', ticket_id=ticket.id), ticket.id,
    )


@app.route('/admin/tickets/<int:ticket_id>/messages', methods=['POST'])
def admin_add_ticket_message(ticket_id):
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    verify_admin_csrf()
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    def fail(message, status_code=400):
        if is_ajax:
            return jsonify(success=False, error=message), status_code
        flash(message, 'error')
        return redirect(url_for('admin_tickets', ticket_id=ticket_id))

    content = request.form.get('content', '').strip()
    files = [item for item in request.files.getlist('images') if item and item.filename]
    if not content and not files:
        return fail('回复内容不能为空')
    if len(content) > 5000:
        return fail('回复内容不能超过 5000 个字符')
    image_specs, image_error = validate_ticket_images(files)
    if image_error:
        return fail(image_error)
    try:
        Ticket.query.filter_by(id=ticket_id).update({'updated_at': Ticket.updated_at}, synchronize_session=False)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('保存回复前无法锁定工单')
        return fail('发送失败，请稍后重试。', 500)
    ticket = Ticket.query.filter_by(id=ticket_id).first_or_404()
    message_text = content or ''
    saved_paths = []
    message = TicketMessage(sender_role='admin', content=message_text)
    ticket.messages.append(message)
    ticket.updated_at = datetime.utcnow()
    if ticket.status == 'open':
        ticket.status = 'in_progress'
    if ticket.status in ('resolved', 'closed'):
        ticket.closed_at = datetime.utcnow()
    try:
        db.session.flush()
        saved_paths = save_ticket_message_images(message.id, image_specs)
        db.session.commit()
    except OSError:
        db.session.rollback()
        for path in saved_paths:
            if path.exists():
                path.unlink()
        current_app.logger.exception('保存管理员工单图片失败')
        return fail('图片发送失败，请稍后重试。', 500)
    except SQLAlchemyError:
        db.session.rollback()
        for path in saved_paths:
            if path.exists():
                path.unlink()
        current_app.logger.exception('保存工单回复失败')
        return fail('工单回复失败，请稍后重试。', 500)
    else:
        notify_support_reply(ticket)
        if is_ajax:
            return jsonify(
                success=True,
                message={
                    'id': message.id,
                    'sender_role': message.sender_role,
                    'content': message.content,
                    'created_at': message.created_at.strftime('%Y-%m-%d %H:%M:%S') if message.created_at else '',
                    'images': [url_for('ticket_message_image', image_id=image.id) for image in message.images],
                },
                status=support_status_label(ticket.status),
            )
        flash(f'已回复工单 #{ticket.id}。', 'success')
    return redirect(url_for('admin_tickets', ticket_id=ticket.id))


@app.route('/admin/tickets/<int:ticket_id>/messages/poll')
def admin_poll_ticket_messages(ticket_id):
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return jsonify(success=False, error='请先登录管理员账户'), 401
    after_id_text = request.args.get('after_id', '0')
    if not after_id_text.isdecimal():
        return jsonify(success=False, error='after_id 无效'), 400
    after_id = int(after_id_text)
    ticket = Ticket.query.filter_by(id=ticket_id).first_or_404()
    messages = (TicketMessage.query.options(selectinload(TicketMessage.images))
                .filter(TicketMessage.ticket_id == ticket.id, TicketMessage.id > after_id)
                .order_by(TicketMessage.id.asc()).all())
    return jsonify(
        success=True,
        status=support_status_label(ticket.status),
        messages=[{
            'id': message.id,
            'sender_role': message.sender_role,
            'content': message.content,
            'created_at': message.created_at.strftime('%Y-%m-%d %H:%M:%S') if message.created_at else '',
            'images': [url_for('ticket_message_image', image_id=image.id) for image in message.images],
        } for message in messages],
    )


@app.route('/ticket-attachments/<int:attachment_id>')
def ticket_attachment(attachment_id):
    attachment = TicketAttachment.query.filter_by(id=attachment_id).first_or_404()
    user_id = session.get('user_id')
    allowed = isinstance(user_id, int) and user_id == attachment.ticket.user_id
    if not allowed:
        allowed = admin_session_active()
    if not allowed:
        abort(403, '无权访问该附件')
    path = ticket_upload_dir() / attachment.stored_name
    if not path.is_file():
        current_app.logger.error('工单附件不存在：id=%s stored_name=%s', attachment.id, attachment.stored_name)
        abort(404, '附件不存在')
    return send_file(path, mimetype=attachment.mime_type, as_attachment=False,
                     download_name=attachment.original_name)


@app.route('/ticket-message-images/<int:image_id>')
def ticket_message_image(image_id):
    image = TicketMessageImage.query.filter_by(id=image_id).first_or_404()
    user_id = session.get('user_id')
    allowed = isinstance(user_id, int) and user_id == image.message.ticket.user_id
    if not allowed:
        allowed = admin_session_active()
    if not allowed:
        abort(403, '无权访问该图片')
    path = ticket_upload_dir() / image.stored_name
    if not path.is_file():
        current_app.logger.error('工单消息图片不存在：id=%s stored_name=%s', image.id, image.stored_name)
        abort(404, '图片不存在')
    return send_file(path, mimetype=image.mime_type, as_attachment=False,
                     download_name=image.original_name)


@app.route('/')
def index():
    if 'user_id' in session:
        return redirect(url_for('home'))
    return redirect(url_for('login'))

@app.route('/register', methods=['GET', 'POST'])
def register():
    promo_code = os.environ.get('REGISTRATION_PROMO_CODE', 'quarter80').strip()
    codes = request.args.getlist('promo')
    has_discount = bool(promo_code and codes == [promo_code])

    def render_registration(error=None):
        return render_template('register.html', error=error, has_registration_discount=has_discount)

    if request.method == 'POST':
        username = request.form.get('username')
        email = request.form.get('email', '').strip()
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')

        if not username or not password:
            return render_registration(error='请填写用户名和密码')

        if password != confirm_password:
            return render_registration(error='密码不匹配')

        if email and (len(email) > 120 or not re.fullmatch(
                r'[^@\s/\\]+@[^@\s/\\]+', email)):
            return render_registration(error='请输入有效的邮箱地址')

        matching_users = User.query.filter(
            (User.username == username) | (User.email == email) if email else User.username == username)
        filenames = set()
        try:
            # Take the SQLite write lock before resolving which identifiers can be reused.
            matching_users.filter(User.deleted_at.is_not(None)).update(
                {'deleted_at': User.deleted_at}, synchronize_session=False)
            matches = matching_users.all()
            if any(user.deleted_at is None and user.username == username for user in matches):
                db.session.rollback()
                return render_registration(error='用户名已存在')
            if email and any(user.deleted_at is None and user.email == email for user in matches):
                db.session.rollback()
                return render_registration(error='邮箱已注册')

            if not email:
                for _ in range(10):
                    email = random_client_email()
                    if not User.query.filter_by(email=email).first():
                        break
                else:
                    db.session.rollback()
                    app.logger.error('生成客户端邮箱失败：随机值重复次数过多')
                    return render_registration(error='生成客户端邮箱失败，请稍后重试')

            for deleted_user in matches:
                if deleted_user.deleted_at is not None:
                    filenames.update(erase_user_records(deleted_user))
            db.session.flush()

            user = User(username=username, email=email, subscription_price_percent=80 if has_discount else 100)
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            return render_registration(error='注册保存失败，请联系管理员检查面板')

        cleanup_ticket_uploads(filenames)
        start_user_session(user)
        return redirect(url_for('home'))

    return render_registration()

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')

        if not username or not password:
            return render_template('login.html', error='请填写用户名和密码')

        user = User.query.filter_by(username=username).first()

        if not user or not user.check_password(password):
            return render_template('login.html', error='用户名或密码错误')

        start_user_session(user)
        return redirect(url_for('home'))

    return render_template('login.html')

PASSWORD_RESET_TTL = 10 * 60
PASSWORD_RESET_COOLDOWN = 60
PASSWORD_RESET_WINDOW = 60 * 60
PASSWORD_RESET_SEND_LIMIT = 5
PASSWORD_RESET_ATTEMPT_LIMIT = 5


def password_reset_digest(user_id, code):
    return hmac.new(current_app.secret_key.encode(), f'password-reset:{user_id}:{code}'.encode(),
                    hashlib.sha256).hexdigest()


def render_password_reset(step, email='', error=None, status=200):
    return render_template(
        'password_reset.html', step=step, email=email, error=error,
        csrf_token=session.setdefault('password_reset_csrf', secrets.token_urlsafe(32)),
    ), status


def verify_password_reset_csrf():
    supplied = request.form.get('csrf_token', '')
    expected = session.get('password_reset_csrf')
    if not isinstance(expected, str) or not secrets.compare_digest(expected.encode(), supplied.encode()):
        abort(400, '请求验证失败，请刷新页面后重试')


@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'GET':
        return render_password_reset('request', session.get('password_reset_email', ''))
    verify_password_reset_csrf()
    email = request.form.get('email', '').strip()
    try:
        if len(email) > 120 or '@' not in email:
            raise ValueError
        Address(addr_spec=email)
    except (ValueError, MessageError):
        return render_password_reset('request', email[:120], '请输入有效的注册邮箱。', 400)
    if (not current_app.secret_key or current_app.secret_key == 'your-secret-key-change-this'
            or not all(gmail_credentials())):
        return render_password_reset('request', email, '密码重置服务暂不可用，请联系管理员。', 503)

    user = User.query.filter_by(email=email, deleted_at=None).first()
    if user is not None:
        try:
            if lock_active_user(user.id):
                now = int(time.time())
                reset = db.session.get(PasswordReset, user.id)
                if reset is None:
                    reset = PasswordReset(user_id=user.id, attempts=0, expires_at=0, sent_at=0,
                                          window_started_at=0, send_count=0)
                    db.session.add(reset)
                if now - reset.window_started_at >= PASSWORD_RESET_WINDOW:
                    reset.window_started_at = now
                    reset.send_count = 0
                if now - reset.sent_at >= PASSWORD_RESET_COOLDOWN and reset.send_count < PASSWORD_RESET_SEND_LIMIT:
                    code = f'{secrets.randbelow(1_000_000):06d}'
                    reset.code_hash = password_reset_digest(user.id, code)
                    reset.expires_at = now + PASSWORD_RESET_TTL
                    reset.attempts = 0
                    reset.sent_at = now
                    reset.send_count += 1
                    db.session.commit()
                    send_gmail_message(
                        email, 'Web3X 密码重置验证码',
                        f'你的密码重置验证码为 {code}，有效期 10 分钟。请在 Web3X 密码重置页面输入验证码。',
                    )
                else:
                    db.session.rollback()
            else:
                db.session.rollback()
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception('保存密码重置验证码失败')
    session['password_reset_email'] = email
    flash('如果该邮箱已注册，验证码将发送至该邮箱。请检查收件箱或垃圾邮件。', 'password-reset')
    return redirect(url_for('reset_password'))


@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    if request.method == 'GET':
        return render_password_reset('verify', session.get('password_reset_email', ''))
    verify_password_reset_csrf()
    email = request.form.get('email', '').strip()
    code = request.form.get('code', '').strip()
    password = request.form.get('password', '')
    confirmation = request.form.get('confirm_password', '')
    if len(email) > 120 or '@' not in email or not re.fullmatch(r'[0-9]{6}', code):
        return render_password_reset('verify', email[:120], '请输入注册邮箱和 6 位验证码。', 400)
    if len(password) not in range(8, 129) or confirmation != password:
        return render_password_reset('verify', email, '新密码须为 8–128 个字符，两次输入须一致。', 400)
    if not current_app.secret_key or current_app.secret_key == 'your-secret-key-change-this':
        return render_password_reset('verify', email, '密码重置服务暂不可用，请联系管理员。', 503)

    user = User.query.filter_by(email=email, deleted_at=None).first()
    invalid_code = '验证码不正确、已过期或尝试次数已用完。请核对后重试，或重新获取验证码。'
    if user is None:
        return render_password_reset('verify', email, invalid_code, 400)
    try:
        if not lock_active_user(user.id):
            db.session.rollback()
            return render_password_reset('verify', email, invalid_code, 400)
        reset = db.session.get(PasswordReset, user.id)
        if reset is None or reset.expires_at <= time.time() or reset.attempts >= PASSWORD_RESET_ATTEMPT_LIMIT:
            db.session.rollback()
            return render_password_reset('verify', email, invalid_code, 400)
        if not secrets.compare_digest(reset.code_hash, password_reset_digest(user.id, code)):
            reset.attempts += 1
            db.session.commit()
            return render_password_reset('verify', email, invalid_code, 400)
        user.set_password(password)
        user.session_version = User.session_version + 1
        reset.code_hash = ''
        reset.expires_at = 0
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('保存新密码失败')
        return render_password_reset('verify', email, '无法完成密码重置，请稍后重试。', 500)

    session.clear()
    flash('密码已重置，请使用新密码登录。', 'password-reset')
    return redirect(url_for('login'))


def home_page_data():
    user = db.session.get(User, session['user_id'])
    order = current_product(user.id)
    return {
        'current_order': order,
        'usage_info': current_usage_info(user) if order else None,
        'subscription_csrf': session.setdefault('subscription_csrf', secrets.token_urlsafe(32)),
        'expiry_email_enabled': user.expiry_email_enabled,
        'expiry_email_available': '@' in user.email,
    }


@app.route('/home')
def home():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    static = cached_member_page(
        'home', '', ['templates/home.html'],
        lambda: render_template('home.html', username='会员', static_page=True,
                                current_order=None, subscription_csrf=None),
    )
    if static is not None:
        return static
    return render_template('home.html', username=session.get('username'), **home_page_data())


@app.get('/nodes')
def user_nodes():
    user_id = session.get('user_id')
    if user_id is None:
        return redirect(url_for('login'))
    user = db.session.get(User, user_id)
    kind = request.args.get('client', 'clash')
    if kind not in ('clash', 'shadowrocket'):
        abort(404)

    rows = {}
    message = None
    status = 200
    if current_product(user.id) is None:
        message = '当前没有可用订阅，请先购买套餐。'
    else:
        try:
            ranked, blocked = node_lists()
            labels = build_subscription(
                ThreeXUI(), user.email, user.username, kind,
                include_external_nodes=user.can_use_external_nodes,
                include_pattern=current_node_filter_pattern(), node_order=current_node_order(),
                ranked_nodes=ranked, blocked_nodes=blocked | {USAGE_NODE_NAME, REMAINING_DAYS_NODE_NAME},
                include_node_labels=True,
            ).nodes
            descriptions = node_descriptions()
            for name, identity in labels:
                if name:
                    rows.setdefault(name, descriptions.get(identity))
        except SubscriptionUnavailable:
            message = '订阅已停用、过期或流量已用完。'
        except (SubscriptionError, PanelError, SQLAlchemyError) as exc:
            db.session.rollback()
            current_app.logger.warning('读取可用节点失败：user_id=%s error_type=%s', user_id, type(exc).__name__)
            message = '暂时无法读取可用节点。请确认订阅有效，或稍后重试。'
            status = 503
    return Response(render_template('nodes.html', username=user.username, kind=kind, nodes=rows,
                                    message=message),
                    status=status, mimetype='text/html', headers={'Cache-Control': 'private, no-store'})


@app.get('/api/page-data/home')
def home_page_state():
    if 'user_id' not in session:
        return jsonify(error='请先登录'), 401
    data = home_page_data()
    order = data['current_order']
    return jsonify(
        username=session.get('username'), order_id=order.id if order else None,
        subscription_csrf=data['subscription_csrf'],
        expiry_email_enabled=data['expiry_email_enabled'],
        expiry_email_available=data['expiry_email_available'],
        current_product_html=render_template('_current_product.html', **data),
        message=' '.join(get_flashed_messages(category_filter=['subscription-status'])),
    )


@app.post('/api/subscription/expiry-email')
def update_expiry_email():
    user_id = session.get('user_id')
    if user_id is None:
        return jsonify(error='请先登录'), 401
    expected = session.get('subscription_csrf')
    supplied = request.headers.get('X-CSRF-Token', '')
    if not isinstance(expected, str) or not expected or not secrets.compare_digest(expected.encode(), supplied.encode()):
        return jsonify(error='请求验证失败，请刷新页面后重试'), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or type(payload.get('enabled')) is not bool:
        return jsonify(error='提醒设置无效'), 400
    try:
        if not lock_active_user(user_id):
            db.session.rollback()
            return jsonify(error='请先登录'), 401
        user = db.session.get(User, user_id)
        if '@' not in user.email:
            db.session.rollback()
            return jsonify(error='未填写邮箱，无法接收到期提醒'), 409
        user.expiry_email_enabled = payload['enabled']
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('保存到期提醒设置失败')
        return jsonify(error='无法保存到期提醒设置，请稍后重试'), 500
    return jsonify(enabled=payload['enabled'])


@app.route('/api/subscription-links', methods=['POST'])
def subscription_links():
    if 'user_id' not in session:
        return jsonify(error='请先登录'), 401
    if current_app.config['SECRET_KEY'] == 'your-secret-key-change-this':
        current_app.logger.error('订阅链接需要配置独立的 FLASK_SECRET_KEY')
        return jsonify(error='订阅服务安全配置未完成，请联系管理员'), 503
    user = db.session.get(User, session['user_id'])
    if user is None:
        return jsonify(error='用户不存在，请重新登录'), 401
    try:
        base = public_url()
    except SubscriptionError:
        app.logger.error('订阅链接配置无效：PUBLIC_BASE_URL')
        return jsonify(error='订阅服务尚未配置，请联系管理员'), 503
    try:
        panel_subscription_base('clash')
        panel_subscription_base('shadowrocket')
        if user.can_use_external_nodes:
            extra_urls()
    except SubscriptionError as exc:
        app.logger.error('订阅源配置无效：%s', exc)
        return jsonify(error='订阅服务配置无效，请联系管理员'), 503
    try:
        if not lock_active_user(user.id):
            return jsonify(error='用户不存在，请重新登录'), 401
        if current_product(user.id) is None:
            db.session.rollback()
            return jsonify(error='当前没有可用订阅，请先购买套餐'), 409
        token = db.session.get(SubscriptionToken, user.id)
        if token is not None and token.token.startswith(SUBSCRIPTION_RESET_PREFIX):
            db.session.rollback()
            return jsonify(error='订阅正在重置，请完成重置后再获取新链接'), 409
        if token is None:
            token = SubscriptionToken(user_id=user.id, token=secrets.token_urlsafe(32))
            db.session.add(token)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('创建订阅链接失败')
        return jsonify(error='创建订阅链接失败，请稍后重试'), 500
    clash = base + url_for('subscription_content', kind='clash', token=token.token)
    shadow = base + url_for('subscription_content', kind='shadowrocket', token=token.token)
    response = jsonify(clash=clash, shadowrocket=shadow,
                       shadowrocket_import='shadowrocket://add/' + quote(shadow, safe=''),
                       flclash_import='clash://install-config?url=' + quote(clash, safe=''))
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/subscription/<any(cancel,reset):action>', methods=['POST'])
def change_subscription(action):
    user_id = session.get('user_id')
    if user_id is None:
        return jsonify(error='请先登录'), 401
    if not current_app.secret_key or current_app.secret_key == 'your-secret-key-change-this':
        return jsonify(error='订阅服务安全配置未完成，请联系管理员'), 503
    expected = session.get('subscription_csrf')
    supplied = request.headers.get('X-CSRF-Token', '')
    if not isinstance(expected, str) or not expected or not secrets.compare_digest(expected.encode(), supplied.encode()):
        return jsonify(error='请求验证失败，请刷新页面后重试'), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or type(payload.get('order_id')) is not int:
        return jsonify(error='订单信息无效，请刷新页面后重试'), 400

    reset_pending = False
    try:
        if not lock_active_user(user_id):
            return jsonify(error='用户不存在，请重新登录'), 401
        order = current_product(user_id)
        if order is None or order.id != payload['order_id']:
            db.session.rollback()
            return jsonify(error='当前订阅已变更，请刷新页面后重试'), 409
        token = db.session.get(SubscriptionToken, user_id)
        user = db.session.get(User, user_id)
        username, email = user.username, user.email
        panel = ThreeXUI()
        if action == 'cancel':
            panel.cancel_client_plan(username, email)
            order.status = 'cancelled'
            if token is not None:
                db.session.delete(token)
        else:
            reset_pending = token is not None and token.token.startswith(SUBSCRIPTION_RESET_PREFIX)
            pending = token.token if reset_pending else SUBSCRIPTION_RESET_PREFIX + secrets.token_urlsafe(32)
            credentials, inbound_ids = panel.prepare_credential_rotation(username, email, pending)

            # Revoke the old URL before the panel can serve any new credentials.
            if token is None:
                token = SubscriptionToken(user_id=user_id)
                db.session.add(token)
            token.token = pending
            db.session.commit()
            reset_pending = True

            if not lock_active_user(user_id):
                db.session.rollback()
                return jsonify(error='用户不存在，请重新登录'), 401
            order = current_product(user_id)
            token = db.session.get(SubscriptionToken, user_id, populate_existing=True)
            if order is None or order.id != payload['order_id'] or token is None or token.token != pending:
                db.session.rollback()
                return jsonify(error='当前订阅已变更，请刷新页面后重试'), 409
            panel.apply_credential_rotation(username, email, credentials, inbound_ids)
            token.token = secrets.token_urlsafe(32)
        db.session.commit()
    except PanelError as exc:
        db.session.rollback()
        current_app.logger.warning('订阅变更失败：user_id=%s action=%s error=%s', user_id, action, exc)
        if action == 'reset':
            return jsonify(error=f'未能确认重置完成：{exc}。请稍后重试或联系管理员。',
                           reset_pending=reset_pending), 502
        return jsonify(error='无法确认订阅已取消，请稍后重试或联系管理员'), 502
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('保存订阅变更失败：user_id=%s', user_id)
        return jsonify(error='未能保存订阅变更，请稍后重试', reset_pending=reset_pending), 500
    if action == 'cancel':
        flash('订阅已取消。', 'subscription-status')
    return jsonify(success=True)


@app.route('/subscription/<kind>/<token>')
def subscription_content(kind, token):
    if kind not in ('clash', 'shadowrocket'):
        return Response('未知订阅类型', status=404)
    if token.startswith(SUBSCRIPTION_RESET_PREFIX):
        return Response('订阅链接无效', status=404, headers={'Cache-Control': 'no-store'})
    entry = SubscriptionToken.query.filter_by(token=token).first()
    user = db.session.get(User, entry.user_id) if entry else None
    if user is None or user.deleted_at is not None:
        return Response('订阅链接无效', status=404, headers={'Cache-Control': 'no-store'})
    try:
        filename = quote(clash_attachment_filename(), safe='') if kind == 'clash' else ''
        include_pattern = current_node_filter_pattern()
        ranked_nodes, blocked_nodes = node_lists()
        show_usage = kind == 'clash' and user.show_flclash_usage
        if kind == 'clash' and not show_usage:
            blocked_nodes |= {USAGE_NODE_NAME}
        result = build_subscription(ThreeXUI(), user.email, user.username, kind,
                                    include_external_nodes=user.can_use_external_nodes,
                                    include_pattern=include_pattern,
                                    node_order=current_node_order(), ranked_nodes=ranked_nodes,
                                    blocked_nodes=blocked_nodes)
    except (SubscriptionError, PanelError, SQLAlchemyError) as exc:
        db.session.rollback()
        app.logger.error('生成订阅失败：%s', exc)
        return Response('订阅生成失败，请联系管理员', status=503,
                        headers={'Cache-Control': 'no-store'})
    # A request that started before revocation must not return the rotated credentials.
    db.session.rollback()
    if SubscriptionToken.query.filter_by(token=token).first() is None:
        return Response('订阅链接无效', status=404, headers={'Cache-Control': 'no-store'})
    if kind == 'clash':
        data = result.content.encode('utf-8')
        chunks = (data[offset:offset + 8192] for offset in range(0, len(data), 8192))
        response = Response(chunks, content_type='text/plain; charset=utf-8')
        response.headers['Content-Disposition'] = "attachment; filename*=UTF-8''" + filename
        if show_usage:
            userinfo = (f'upload={result.upload}; download={result.download}; total={result.total}; '
                        'update=' + datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
            if result.expiry_ms > 0:
                userinfo += f'; expire={result.expiry_ms // 1000}'
            response.headers['subscription-userinfo'] = userinfo
    else:
        response = Response(result.content, content_type='text/plain; charset=utf-8')
    response.vary.add('Accept-Encoding')
    if request.accept_encodings.best_match(['gzip']) == 'gzip':
        response.set_data(gzip.compress(response.get_data(), mtime=0))
        response.headers['Content-Encoding'] = 'gzip'
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


def purchase_price_cents(plan, price_percent):
    amount = plan['price_cents']
    if plan.get('registration_discount_eligible'):
        return (amount * price_percent + 50) // 100
    return amount


def purchase_display_prices(*, price_percent=100, direct_purchase=False):
    return {
        name: format(Decimal(0 if direct_purchase else purchase_price_cents(plan, price_percent)) / 100, 'f')
        for name, plan in PURCHASE_PLANS.items() if 'price_cents' in plan
    }


def purchase_page_data(user):
    direct_purchase = user.can_purchase_without_payment and not user.stripe_sandbox
    return {
        'direct_purchase': direct_purchase,
        'discount_price_percent': user.subscription_price_percent if not direct_purchase else 100,
        'purchase_prices': purchase_display_prices(price_percent=user.subscription_price_percent,
                                                   direct_purchase=direct_purchase),
        'stripe_test_mode': user.stripe_sandbox,
        'purchase_user_id': user.id,
        'purchase_csrf': session.setdefault('purchase_csrf', secrets.token_urlsafe(32)),
    }


@app.route('/purchase')
def purchase():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user = db.session.get(User, session['user_id'])
    if user is None or user.deleted_at is not None:
        return redirect(url_for('login'))
    static = cached_member_page(
        'purchase', repr(PURCHASE_PLANS), ['templates/purchase.html'],
        lambda: render_template('purchase.html', username='会员', static_page=True,
                                purchase_plans=PURCHASE_PLANS, purchase_prices=purchase_display_prices(),
                                purchase_user_id=None,
                                purchase_csrf=None),
    )
    if static is not None:
        return static
    return render_template('purchase.html', username=session.get('username'),
                           purchase_plans=PURCHASE_PLANS, **purchase_page_data(user))


@app.get('/api/page-data/purchase')
def purchase_page_state():
    if 'user_id' not in session:
        return jsonify(error='请先登录'), 401
    user = db.session.get(User, session['user_id'])
    return jsonify(username=session.get('username'), **purchase_page_data(user))


@app.after_request
def protect_member_page_data(response):
    if request.endpoint in ('home_page_state', 'purchase_page_state', 'update_expiry_email'):
        response.headers['Cache-Control'] = 'private, no-store'
        response.vary.add('Cookie')
    return response


SOFTWARE_DOWNLOAD_EXTENSIONS = (
    '.apk', '.appimage', '.deb', '.dmg', '.exe', '.ipa', '.msi', '.msix',
    '.pkg', '.rpm', '.zip', '.7z', '.rar', '.tar.gz', '.tar.xz',
)


def is_software_download(path):
    return (
        not path.name.startswith('.')
        and path.name.lower().endswith(SOFTWARE_DOWNLOAD_EXTENSIONS)
        and not path.is_symlink()
        and path.is_file()
    )


SOFTWARE_DOWNLOAD_PLATFORMS = {
    'android': 'Android',
    'pc': 'PC（Windows）',
    'mac-intel': 'Mac（Intel 芯片）',
    'mac-apple-silicon': 'Mac（Apple 芯片，M 系列）',
}


def list_software_downloads(directory):
    if directory.is_symlink() or not directory.is_dir():
        return []
    return sorted(
        (path.name for path in directory.iterdir() if is_software_download(path)),
        key=str.casefold,
    )


@app.route('/downloads')
def software_downloads():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    directory = Path(app.root_path) / 'downloads'
    groups = [
        (platform, label, list_software_downloads(directory / platform))
        for platform, label in SOFTWARE_DOWNLOAD_PLATFORMS.items()
    ]
    legacy_files = list_software_downloads(directory)
    if legacy_files:
        groups.append((None, '其他软件', legacy_files))
    static = cached_member_page(
        'downloads', json.dumps(groups, ensure_ascii=False), ['templates/downloads.html'],
        lambda: render_template('downloads.html', username='会员', groups=groups),
    )
    if static is not None:
        return static
    return render_template('downloads.html', username=session.get('username'), groups=groups)


@app.route('/downloads/<filename>', defaults={'platform': None})
@app.route('/downloads/<platform>/<filename>')
def download_software(filename, platform):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    if Path(filename).name != filename:
        abort(404)
    directory = Path(app.root_path) / 'downloads'
    if platform is not None:
        if platform not in SOFTWARE_DOWNLOAD_PLATFORMS:
            abort(404)
        directory /= platform
    path = directory / filename
    if directory.is_symlink() or not is_software_download(path):
        abort(404)
    return send_file(path, as_attachment=True)


@app.route('/tutorial')
def tutorial():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    return tutorial_page()

TUTORIAL_TITLES = {
    'mac': 'FlClash macOS 使用教程',
    'android': 'FlClash 安卓使用教程',
    'pc': 'FlClash Windows 使用教程',
    'ios': 'Shadowrocket iOS 使用教程',
}


def render_platform_tutorial(platform, edits, fields=None, *, shared=False):
    sizes_path = Path(app.root_path) / 'data' / 'tutorial_image_sizes.json'
    with sizes_path.open(encoding='utf-8') as source:
        image_sizes = json.load(source)[platform]

    def tutorial_text(key, default, label=None):
        if fields is not None and label is not None:
            fields[key] = (label, default.striptags() if isinstance(default, Markup) else default)
        return edits.get(key, default)

    return render_template(f'tutorials/{platform}.html',
                           username='会员' if shared else session.get('username'),
                           image_sizes=image_sizes, platform=platform, guide_title=TUTORIAL_TITLES[platform],
                           tutorial_text=tutorial_text)


def tutorial_page(platform=None, stored=''):
    def render(shared=False):
        if platform:
            return render_platform_tutorial(platform, json.loads(stored) if stored else {}, shared=shared)
        return render_template('tutorial.html', username='会员' if shared else session.get('username'))

    templates = ['templates/tutorial.html']
    if platform:
        templates = ['templates/tutorials/guide.html', f'templates/tutorials/{platform}.html',
                     'data/tutorial_image_sizes.json']
    static = cached_member_page(platform or 'index', stored, templates, lambda: render(shared=True))
    if static is not None:
        return static
    return Response(render(), headers={'Cache-Control': 'private, no-store'}, mimetype='text/html')


def cached_member_page(page, content_revision, sources, render):
    if request.headers.get('X-Web3x-Tutorial-Static') != '1':
        return None

    directory = Path('/var/cache/web3x/tutorials')
    root = Path(app.root_path)
    try:
        revision = hashlib.sha256(content_revision.encode('utf-8'))
        for name in ['templates/base.html', 'app.py', *sources]:
            metadata = (root / name).stat()
            revision.update(repr((name, metadata.st_mtime_ns, metadata.st_size)).encode())
        filename = f'{page}-{revision.hexdigest()}.html'
        target = directory / filename
        if not target.is_file():
            html = render()
            with tempfile.NamedTemporaryFile(dir=directory, mode='w', encoding='utf-8', delete=False) as temp:
                staging = Path(temp.name)
                try:
                    temp.write(html)
                    temp.flush()
                    os.fchmod(temp.fileno(), 0o640)
                    staging.replace(target)
                finally:
                    staging.unlink(missing_ok=True)
        return Response(headers={'X-Accel-Redirect': f'/_tutorial-pages/{filename}'})
    except OSError:
        app.logger.exception('无法写入静态页面，改为动态渲染')
        return None


@app.route('/tutorial/mac', defaults={'platform': 'mac'})
@app.route('/tutorial/<any(android,pc,ios):platform>')
def platform_tutorial(platform):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    setting = db.session.get(AppSetting, f'tutorial_{platform}')
    return tutorial_page(platform, setting.value if setting else '')


@app.route('/admin/tutorials', defaults={'platform': 'mac'}, methods=['GET', 'POST'])
@app.route('/admin/tutorials/<any(mac,android,pc,ios):platform>', methods=['GET', 'POST'])
def admin_tutorials(platform):
    username, password_hash = admin_configuration()
    if not admin_authenticated(username, password_hash):
        return redirect(url_for('admin_login'))
    if request.method == 'POST':
        verify_admin_csrf()

    key = f'tutorial_{platform}'
    setting = db.session.get(AppSetting, key)
    stored = setting.value if setting else ''
    edits = json.loads(stored) if stored else {}
    revision = hashlib.sha256(stored.encode('utf-8')).hexdigest()
    fields = {}
    render_platform_tutorial(platform, {}, fields)
    error = None
    status = 200
    if request.method == 'POST':
        submitted = {field: request.form.get(field, default).strip()
                     for field, (_, default) in fields.items()}
        if request.form.get('revision') != revision:
            error, status = '教程已被更新，请刷新后重新编辑。', 409
        elif any(len(value) > 2000 for value in submitted.values()):
            error, status = '每个字段最多 2000 个字符。', 400
            edits = submitted
        else:
            changes = {field: value for field, value in submitted.items()
                       if value and value != fields[field][1]}
            packed = json.dumps(changes, ensure_ascii=False)
            try:
                if setting is None:
                    db.session.add(AppSetting(key=key, value=packed))
                else:
                    result = db.session.query(AppSetting).filter_by(key=key, value=stored).update({'value': packed})
                    if result != 1:
                        db.session.rollback()
                        abort(409, '教程已被更新，请刷新后重新编辑')
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                abort(409, '教程已被更新，请刷新后重新编辑')
            except SQLAlchemyError:
                db.session.rollback()
                current_app.logger.exception('保存教程失败')
                error, status = '保存失败，请稍后重试。', 500
                edits = submitted
            else:
                return redirect(url_for('admin_tutorials', platform=platform, saved=1))
    return render_template('admin_tutorials.html', platform=platform, titles=TUTORIAL_TITLES,
                           csrf_token=admin_csrf_token(), fields=fields, edits=edits,
                           revision=revision, error=error), status


@app.route('/support')
def support():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    return render_support_page()


@app.route('/support/messages', methods=['POST'])
def support_add_ticket_message():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    def fail(message, status_code=400):
        if is_ajax:
            return jsonify(success=False, error=message), status_code
        flash(message, 'error')
        return redirect(url_for('support'))

    content = request.form.get('content', '').strip()
    files = [item for item in request.files.getlist('images') if item and item.filename]
    if not content and not files:
        return fail('消息内容不能为空。')
    if len(content) > 5000:
        return fail('消息内容不能超过 5000 个字符。')
    image_specs, image_error = validate_ticket_images(files)
    if image_error:
        return fail(image_error)
    try:
        if not lock_active_user(session['user_id']):
            db.session.rollback()
            return fail('账号已失效，请重新登录。', 401)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('保存回复前无法锁定工单')
        return fail('发送失败，请稍后重试。', 500)
    ticket = current_user_ticket(session['user_id'])
    if ticket is None:
        initial_content = content or '用户发送了图片'
        ticket = Ticket(user_id=session['user_id'], subject=DEFAULT_TICKET_SUBJECT,
                        category=DEFAULT_TICKET_CATEGORY, content=initial_content)
        db.session.add(ticket)
    message_text = content or ''
    saved_paths = []
    ticket.updated_at = datetime.utcnow()
    if ticket.status in ('resolved', 'closed'):
        ticket.status = 'open'
        ticket.closed_at = None
    try:
        db.session.flush()
        message = TicketMessage(ticket_id=ticket.id, sender_role='user', content=message_text)
        db.session.add(message)
        db.session.flush()
        saved_paths = save_ticket_message_images(message.id, image_specs)
        db.session.commit()
    except OSError:
        db.session.rollback()
        for path in saved_paths:
            if path.exists():
                path.unlink()
        current_app.logger.exception('保存工单消息图片失败')
        return fail('图片发送失败，请稍后重试。', 500)
    except SQLAlchemyError:
        db.session.rollback()
        for path in saved_paths:
            if path.exists():
                path.unlink()
        current_app.logger.exception('追加工单消息失败')
        return fail('发送失败，请稍后重试。', 500)
    else:
        notify_support_staff(ticket)
        if is_ajax:
            return jsonify(
                success=True,
                message={
                    'sender_role': message.sender_role,
                    'content': message.content,
                    'created_at': message.created_at.strftime('%Y-%m-%d %H:%M:%S') if message.created_at else '',
                    'images': [url_for('ticket_message_image', image_id=image.id) for image in message.images],
                },
                status=support_status_label(ticket.status),
            )
        flash('消息已发送。', 'success')
    return redirect(url_for('support'))

@app.route('/support/messages/poll')
def support_poll_ticket_messages():
    if 'user_id' not in session:
        return jsonify(success=False, error='请先登录'), 401
    after_id_text = request.args.get('after_id', '0')
    if not after_id_text.isdecimal():
        return jsonify(success=False, error='after_id 无效'), 400
    after_id = int(after_id_text)
    ticket = current_user_ticket(session['user_id'])
    if ticket is None:
        return jsonify(success=True, status='未开始', messages=[])
    messages = (TicketMessage.query.options(selectinload(TicketMessage.images))
                .filter(TicketMessage.ticket_id == ticket.id, TicketMessage.id > after_id)
                .order_by(TicketMessage.id.asc()).all())
    return jsonify(
        success=True,
        status=support_status_label(ticket.status),
        messages=[{
            'id': message.id,
            'sender_role': message.sender_role,
            'content': message.content,
            'created_at': message.created_at.strftime('%Y-%m-%d %H:%M:%S') if message.created_at else '',
            'images': [url_for('ticket_message_image', image_id=image.id) for image in message.images],
        } for message in messages],
    )

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

STRIPE_TEST_KEY_PREFIXES = ('sk_test_', 'rk_test_')
STRIPE_LIVE_KEY_PREFIXES = ('sk_live_', 'rk_live_')


def stripe_settings(*, sandbox=False):
    prefix = 'STRIPE_SANDBOX_' if sandbox else 'STRIPE_'
    key = os.environ.get(prefix + 'SECRET_KEY', '').strip()
    webhook_secret = os.environ.get(prefix + 'WEBHOOK_SECRET', '').strip()
    expected = STRIPE_TEST_KEY_PREFIXES if sandbox else STRIPE_LIVE_KEY_PREFIXES
    return (key, webhook_secret) if key.startswith(expected) and webhook_secret.startswith('whsec_') else ('', '')


@app.route('/api/purchase', methods=['POST'])
def api_purchase():
    return start_purchase()


@app.route('/api/purchase/alipay', methods=['POST'])
def api_purchase_alipay():
    return start_purchase(provider='alipay')


@app.route('/api/purchase/wechat', methods=['POST'])
def api_purchase_wechat():
    return start_purchase(provider='wechat')


@app.route('/api/purchase/direct', methods=['POST'])
def api_purchase_direct():
    return start_purchase(provider='direct')


@app.route('/api/purchase/stripe-alipay', methods=['POST'])
def api_purchase_stripe_alipay():
    return start_purchase(provider='stripe_alipay')


def start_purchase(*, provider='stripe'):
    user_id = session.get('user_id')
    if user_id is None:
        return jsonify(message='请先登录'), 401
    expected = session.get('purchase_csrf')
    supplied = request.headers.get('X-CSRF-Token', '')
    if not isinstance(expected, str) or not secrets.compare_digest(expected.encode(), supplied.encode()):
        return jsonify(message='请求验证失败，请刷新页面后重试'), 400

    data = request.get_json(silent=True)
    name = data.get('product_name') if isinstance(data, dict) else None
    plan = PURCHASE_PLANS.get(name) if isinstance(name, str) else None
    if not plan or 'price_cents' not in plan:
        return jsonify(message='产品不存在或暂不支持购买'), 400
    user = db.session.get(User, user_id)
    if user is None or user.deleted_at is not None:
        return jsonify(message='请先登录'), 401
    sandbox = user.stripe_sandbox
    if sandbox and provider in ('direct', 'alipay'):
        return jsonify(message='该账号正在使用 Stripe 测试模式，请刷新购买页'), 409
    if provider == 'direct':
        purchase_key = data.get('purchase_key')
        if not isinstance(purchase_key, str) or not re.fullmatch(
                r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', purchase_key):
            return jsonify(message='订单请求无效，请刷新页面后重试'), 400
        return start_direct_purchase(user_id, name, purchase_key)
    amount = purchase_price_cents(plan, user.subscription_price_percent)
    if provider == 'alipay':
        settings = alipay_settings()
        mobile = data.get('mobile')
        if type(mobile) is not bool:
            return jsonify(message='设备类型无效'), 400
        if settings is None or current_app.secret_key in (None, 'your-secret-key-change-this'):
            return jsonify(message='支付宝尚未配置，请联系管理员'), 503
        return start_alipay_purchase(settings, user_id, name, amount, mobile)

    key, _ = stripe_settings(sandbox=sandbox)
    if not key or current_app.secret_key in (None, 'your-secret-key-change-this'):
        return jsonify(message='Stripe 测试付款尚未配置，请联系管理员' if sandbox else
                               'Stripe 付款尚未配置，请联系管理员'), 503
    if provider in ('wechat', 'stripe_alipay'):
        return start_stripe_wallet_purchase(key, user_id, name, amount, provider)

    try:
        base = public_url()
        if not lock_active_user(user_id):
            db.session.rollback()
            return jsonify(message='请先登录'), 401
        now = int(time.time())
        payment = (StripePayment.query.join(Order)
                   .filter(Order.user_id == user_id, Order.product_name == name,
                           Order.status == 'awaiting_payment', Order.price == amount / 100,
                           StripePayment.expires_at > now, StripePayment.livemode == (not sandbox))
                   .order_by(Order.id.desc()).first())
        if payment is None:
            order = Order(user_id=user_id, product_name=name, price=amount / 100, status='awaiting_payment')
            db.session.add(order)
            db.session.flush()
            payment = StripePayment(id=secrets.token_hex(16), order_id=order.id, expires_at=now + 86400,
                                    livemode=not sandbox)
            db.session.add(payment)
        reference, url = payment.id, payment.checkout_url
        db.session.commit()

        if url is None:
            checkout = create_checkout(
                key, reference=reference, name=name, amount=amount,
                success_url=base + url_for('purchase', payment=reference),
                cancel_url=base + url_for('purchase'),
            )
            url = checkout_url(checkout.get('url'))
            if (not isinstance(checkout.get('id'), str) or type(checkout.get('expires_at')) is not int
                    or checkout.get('livemode') is not (not sandbox)):
                raise ValueError('Stripe Checkout 响应无效')
            if not lock_active_user(user_id):
                db.session.rollback()
                return jsonify(message='请先登录'), 401
            payment = db.session.get(StripePayment, reference)
            if payment is None:
                db.session.rollback()
                return jsonify(message='订单已失效'), 409
            payment.checkout_session_id = checkout['id']
            payment.checkout_url = url
            payment.expires_at = checkout['expires_at']
            db.session.commit()
        response = jsonify(payment_id=reference, checkout_url=url, qr=checkout_qr(url))
        response.headers['Cache-Control'] = 'no-store'
        return response
    except (stripe.StripeError, SQLAlchemyError, SubscriptionError, ValueError) as exc:
        db.session.rollback()
        current_app.logger.warning('创建 Stripe 付款失败：error_type=%s', type(exc).__name__)
        return jsonify(message='暂时无法创建付款二维码，请稍后重试'), 502


def start_direct_purchase(user_id, name, purchase_key):
    try:
        if not lock_active_user(user_id):
            db.session.rollback()
            return jsonify(message='请先登录'), 401
        user = db.session.get(User, user_id, populate_existing=True)
        if not user.can_purchase_without_payment:
            db.session.rollback()
            return jsonify(message='免付款购买权限未开启，请刷新页面后使用普通付款'), 403

        order = Order.query.filter_by(direct_purchase_key=purchase_key).one_or_none()
        if order is not None:
            if order.user_id != user_id or order.product_name != name:
                db.session.rollback()
                return jsonify(message='订单请求无效'), 409
            status = order.status
            if status == 'payment_processing' and (datetime.utcnow() - order.created_at).total_seconds() > 120:
                status = 'payment_review'
            db.session.rollback()
            return jsonify(status=status)

        order = Order(user_id=user_id, product_name=name, price=0, status='payment_processing',
                      direct_purchase_key=purchase_key)
        db.session.add(order)
        db.session.flush()
        order_id = order.id
        db.session.commit()
        activate_claimed_order(user_id, order_id, name)
        order = db.session.get(Order, order_id)
        if order is None:
            return jsonify(message='订单已失效'), 409
        return jsonify(status=order.status)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('处理免付款订单失败')
        return jsonify(message='订单处理失败，请重试以核对订单状态'), 503


def start_stripe_wallet_purchase(key, user_id, name, amount, provider):
    alipay = provider == 'stripe_alipay'
    method, metadata_key, label = (('alipay', 'web3x_alipay_order', '支付宝') if alipay else
                                   ('wechat_pay', 'web3x_wechat_order', '微信'))

    def get_intent(reference, intent_id):
        kwargs = {'reference': reference, 'name': name, 'amount': amount, 'intent_id': intent_id}
        if alipay:
            return_url = url_for('purchase', payment=reference, provider='alipay', _external=True, _scheme='https')
            return stripe_alipay_intent(key, return_url=return_url, **kwargs)
        return wechat_intent(key, **kwargs)

    livemode = key.startswith(STRIPE_LIVE_KEY_PREFIXES)
    try:
        if not lock_active_user(user_id):
            db.session.rollback()
            return jsonify(message='请先登录'), 401
        now = int(time.time())
        payment = (StripeIntentPayment.query.join(Order)
                   .filter(Order.user_id == user_id, Order.product_name == name,
                           Order.status == 'awaiting_payment', Order.price == amount / 100,
                           StripeIntentPayment.livemode == livemode, StripeIntentPayment.payment_method == method)
                   .order_by(Order.id.desc()).first())
        if payment is not None and payment.expires_at <= now and payment.provider_transaction_id:
            intent = get_intent(payment.id, payment.provider_transaction_id)
            if intent.status in ('requires_action', 'requires_payment_method', 'requires_confirmation'):
                intent = cancel_wechat_intent(key, intent.id)
            if intent.status == 'canceled':
                payment.order.status = 'payment_expired'
                payment = None
        if payment is None:
            order = Order(user_id=user_id, product_name=name, price=amount / 100, status='awaiting_payment')
            db.session.add(order)
            db.session.flush()
            payment = StripeIntentPayment(id=secrets.token_hex(16), order_id=order.id,
                                    livemode=livemode, payment_method=method, expires_at=now + 1800)
            db.session.add(payment)
        reference, intent_id = payment.id, payment.provider_transaction_id
        db.session.commit()

        intent = get_intent(reference, intent_id)
        if (not isinstance(intent.get('id'), str) or not intent['id'].startswith('pi_')
                or intent.get('livemode') is not livemode or intent.get('payment_method_types') != [method]
                or intent.get('currency') != 'cny' or intent.get('amount') != amount
                or (intent.get('metadata') or {}).get(metadata_key) != reference
                or (intent_id and intent['id'] != intent_id)):
            raise ValueError(f'{label}付款订单响应无效')
        if not lock_active_user(user_id):
            db.session.rollback()
            return jsonify(message='请先登录'), 401
        payment = db.session.get(StripeIntentPayment, reference)
        if payment is None:
            db.session.rollback()
            return jsonify(message='订单已失效'), 409
        payment.provider_transaction_id = intent['id']
        if not intent_id:
            payment.expires_at = now + 1800
        if intent.get('status') in ('canceled', 'requires_payment_method') and payment.order.status == 'awaiting_payment':
            payment.expires_at = now
        db.session.commit()

        status = intent.get('status')
        if status == 'requires_action':
            action = {'redirect_url': stripe_alipay_url(intent)} if alipay else {'qr': wechat_qr(intent)}
        elif status in ('processing', 'succeeded'):
            action = {}
        else:
            return jsonify(message=f'{label}付款订单已失效，请重新选择套餐'), 409
        response = jsonify(payment_id=reference, **action)
        response.headers['Cache-Control'] = 'no-store'
        return response
    except (stripe.StripeError, SQLAlchemyError, ValueError) as exc:
        db.session.rollback()
        current_app.logger.warning('创建 Stripe 钱包付款失败：method=%s error_type=%s code=%s',
                                   method, type(exc).__name__, getattr(exc, 'code', None))
        return jsonify(message=f'暂时无法发起{label}付款，请稍后重试'), 502


def start_alipay_purchase(settings, user_id, name, amount, mobile):
    try:
        base = public_url()
        if not base.startswith('https://'):
            raise ValueError('Alipay requires an HTTPS callback URL')
        if not lock_active_user(user_id):
            db.session.rollback()
            return jsonify(message='请先登录'), 401
        now = int(time.time())
        payment = (AlipayPayment.query.join(Order)
                   .filter(Order.user_id == user_id, Order.product_name == name,
                           Order.status == 'awaiting_payment', Order.price == amount / 100,
                           AlipayPayment.mode == settings.mode, AlipayPayment.app_id == settings.app_id,
                           AlipayPayment.seller_id == settings.seller_id, AlipayPayment.expires_at > now)
                   .order_by(Order.id.desc()).first())
        if payment is None:
            order = Order(user_id=user_id, product_name=name, price=amount / 100, status='awaiting_payment')
            db.session.add(order)
            db.session.flush()
            payment = AlipayPayment(id=secrets.token_hex(16), order_id=order.id, mobile=mobile,
                                    mode=settings.mode, app_id=settings.app_id, seller_id=settings.seller_id,
                                    expires_at=now + PAYMENT_TTL)
            db.session.add(payment)
        if payment.mobile != mobile:
            db.session.rollback()
            return jsonify(message='该套餐已有待付款的支付宝订单，请在原设备完成付款，或等订单过期后重试。'), 409
        reference, expires_at, qr_url = payment.id, payment.expires_at, payment.qr_url
        db.session.commit()

        if mobile or qr_url is None:
            fields = payment_fields(
                settings, mobile=mobile, reference=reference, name=name, cents=amount, expires_at=expires_at,
                notify_url=base + url_for('alipay_notify'),
                return_url=base + url_for('purchase', payment=reference, provider='alipay'),
            )
        if mobile:
            response = jsonify(payment_id=reference, action=settings.gateway, fields=fields)
        else:
            if qr_url is None:
                qr_url = precreate_qr(settings, fields, reference)
                if not lock_active_user(user_id):
                    db.session.rollback()
                    return jsonify(message='请先登录'), 401
                payment = db.session.get(AlipayPayment, reference)
                if payment is None:
                    db.session.rollback()
                    return jsonify(message='订单已失效'), 409
                payment.qr_url = qr_url
                db.session.commit()
            response = jsonify(payment_id=reference, qr=payment_qr(qr_url))
        response.headers['Cache-Control'] = 'no-store'
        return response
    except (OSError, TypeError, ValueError, requests.RequestException, SQLAlchemyError, SubscriptionError) as exc:
        db.session.rollback()
        current_app.logger.warning('创建支付宝付款失败：error_type=%s', type(exc).__name__)
        return jsonify(message='暂时无法发起支付宝付款，请稍后重试'), 502


@app.route('/api/purchase/status/<payment_id>')
def purchase_status(payment_id):
    user_id = session.get('user_id')
    if user_id is None:
        return jsonify(message='请先登录'), 401
    payment = db.session.get(StripePayment, payment_id)
    if payment is None:
        payment = db.session.get(AlipayPayment, payment_id) or db.session.get(StripeIntentPayment, payment_id)
    if payment is None or payment.order.user_id != user_id:
        return jsonify(message='付款订单不存在'), 404
    status = payment.order.status
    if status == 'payment_expired' or (status == 'awaiting_payment' and payment.expires_at <= time.time()):
        status = 'expired'
    elif status == 'payment_processing' and (datetime.utcnow() - payment.order.created_at).total_seconds() > 120:
        status = 'payment_review'
    response = jsonify(status=status)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/api/stripe/webhook', methods=['POST'])
def stripe_webhook():
    event = None
    configured = False
    data = request.get_data()
    signature = request.headers.get('Stripe-Signature', '')
    for sandbox in (False, True):
        _, secret = stripe_settings(sandbox=sandbox)
        if not secret:
            continue
        configured = True
        try:
            candidate = stripe.Webhook.construct_event(data, signature, secret)
        except (ValueError, stripe.SignatureVerificationError):
            continue
        if candidate.get('livemode') is (not sandbox):
            event = candidate
            break
    if event is None:
        return '', 400 if configured else 503
    livemode = not sandbox
    if event['type'] == 'payment_intent.succeeded':
        intent = event['data']['object']
        metadata = intent.get('metadata') or {}
        method = 'alipay' if 'web3x_alipay_order' in metadata else 'wechat_pay'
        reference = metadata.get('web3x_alipay_order' if method == 'alipay' else 'web3x_wechat_order')
        if not isinstance(reference, str) or not re.fullmatch(r'[0-9a-f]{32}', reference):
            return '', 200
        if (intent.get('livemode') is not livemode
                or intent.get('status') != 'succeeded' or intent.get('currency') != 'cny'
                or intent.get('payment_method_types') != [method]
                or not isinstance(intent.get('id'), str) or not intent['id'].startswith('pi_')
                or intent.get('amount_received') != intent.get('amount')):
            return '', 400
        return '', fulfill_paid_order(StripeIntentPayment, reference, intent['id'], intent.get('amount_received'),
                                      stripe_livemode=livemode, stripe_method=method)
    if event['type'] not in ('checkout.session.completed', 'checkout.session.async_payment_succeeded'):
        return '', 200
    checkout = event['data']['object']
    reference = checkout.get('client_reference_id')
    if checkout.get('payment_status') != 'paid':
        return '', 200
    if not isinstance(reference, str) or not re.fullmatch(r'[0-9a-f]{32}', reference):
        return '', 200
    if (checkout.get('mode') != 'payment' or checkout.get('currency') != 'cny'
            or not isinstance(checkout.get('id'), str)):
        return '', 400

    return '', fulfill_paid_order(StripePayment, reference, checkout['id'], checkout.get('amount_total'),
                                  stripe_livemode=livemode)


@app.route('/api/alipay/notify', methods=['POST'])
def alipay_notify():
    settings = alipay_settings()
    if settings is None:
        return 'failure', 503
    fields = request.form.to_dict()
    if len(fields) != len(list(request.form.items(multi=True))):
        return 'failure', 400
    try:
        if not valid_notification(settings, fields):
            return 'failure', 400
    except OSError:
        return 'failure', 503

    reference = fields.get('out_trade_no', '')
    transaction_id = fields.get('trade_no', '')
    amount_text = fields.get('total_amount', '')
    if (fields.get('app_id') != settings.app_id or fields.get('seller_id') != settings.seller_id
            or not re.fullmatch(r'[0-9a-f]{32}', reference)
            or not re.fullmatch(r'[0-9]{1,64}', transaction_id)
            or not re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,2})?', amount_text)):
        return 'failure', 400
    if fields.get('trade_status') not in ('TRADE_SUCCESS', 'TRADE_FINISHED'):
        return 'success'
    amount = int(Decimal(amount_text) * 100)
    result = fulfill_paid_order(AlipayPayment, reference, transaction_id, amount, alipay=settings)
    return ('success' if result == 200 else 'failure'), result


def fulfill_paid_order(model, reference, transaction_id, amount, *, alipay=None, stripe_livemode=None, stripe_method=None):
    try:
        payment = db.session.get(model, reference)
        if payment is None:
            current_app.logger.warning('找不到已付款的 支付订单：reference=%s', reference)
            return 200
        user_id = payment.order.user_id
        if not lock_active_user(user_id):
            db.session.rollback()
            current_app.logger.warning('已付款的 支付订单账号已删除：reference=%s', reference)
            return 200
        # Reload after the lock so duplicate webhook deliveries cannot both claim this order.
        db.session.expire_all()
        payment = db.session.get(model, reference)
        if payment is None:
            db.session.rollback()
            return 200
        order = payment.order
        if alipay and (payment.mode, payment.app_id, payment.seller_id) != (
                alipay.mode, alipay.app_id, alipay.seller_id):
            db.session.rollback()
            return 400
        if stripe_livemode is not None and payment.livemode is not stripe_livemode:
            db.session.rollback()
            return 400
        if stripe_method is not None and payment.payment_method != stripe_method:
            db.session.rollback()
            return 400
        transaction_attr = 'checkout_session_id' if model is StripePayment else 'provider_transaction_id'
        recorded_transaction = getattr(payment, transaction_attr)
        if (type(amount) is not int or amount != round(order.price * 100)
                or (recorded_transaction and recorded_transaction != transaction_id)):
            db.session.rollback()
            return 400
        if order.status != 'awaiting_payment':
            db.session.rollback()
            return 200
        setattr(payment, transaction_attr, transaction_id)
        if alipay and alipay.mode == 'sandbox':
            order.status = 'test_completed'
            db.session.commit()
            return 200
        order_id, name = order.id, order.product_name
        order.status = 'payment_processing'
        order.created_at = datetime.utcnow()
        db.session.commit()

        activate_claimed_order(user_id, order_id, name, stripe_sandbox=stripe_livemode is False)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('处理 支付订单失败：reference=%s', reference)
        return 500
    return 200


def activate_claimed_order(user_id, order_id, name, *, stripe_sandbox=False):
    # The durable claim prevents retrying an ambiguous panel update.
    if not lock_active_user(user_id):
        db.session.rollback()
        current_app.logger.warning('套餐开通前账号已删除：order_id=%s', order_id)
        return
    user = db.session.get(User, user_id)
    order = db.session.get(Order, order_id)
    if stripe_sandbox and not user.stripe_sandbox:
        order.status = 'test_completed'
        db.session.commit()
        return
    try:
        apply_purchase_plan(user, name, order.created_at)
    except PanelError as exc:
        current_app.logger.error('套餐开通待核对：order_id=%s error_type=%s', order_id, type(exc).__name__)
        order.status = 'payment_review'
    else:
        order.status = 'completed'
    db.session.commit()


def format_bytes(size_bytes):
    if size_bytes <= 0:
        return '0 B'
    units = ('B', 'KB', 'MB', 'GB', 'TB')
    idx = 0
    value = float(size_bytes)
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    return f'{value:.2f} {units[idx]}'


def current_usage_info(user):
    """获取用户的到期日期与剩余流量"""
    if user is None:
        return None
    try:
        ranked_nodes, blocked_nodes = node_lists()
        result = build_subscription(
            ThreeXUI(),
            user.email,
            user.username,
            'clash',
            include_external_nodes=user.can_use_external_nodes,
            include_pattern=current_node_filter_pattern(),
            node_order=current_node_order(), ranked_nodes=ranked_nodes, blocked_nodes=blocked_nodes,
        )
        # 计算到期时间
        if result.expiry_ms and result.expiry_ms > 0:
            expiry_str = datetime.fromtimestamp(result.expiry_ms / 1000).strftime('%Y-%m-%d %H:%M:%S')
        else:
            expiry_str = '长期有效'

        # 计算剩余流量
        if result.total and result.total > 0:
            used = (result.upload or 0) + (result.download or 0)
            remaining = max(0, result.total - used)
            remaining_str = f'{format_bytes(remaining)} / {format_bytes(result.total)}'
        else:
            remaining_str = '无限流量'

        return {
            'expiry_date': expiry_str,
            'remaining_traffic': remaining_str,
        }
    except Exception as exc:
        current_app.logger.warning('获取用户流量与到期时间失败：%s', exc)
        return {
            'expiry_date': '获取失败',
            'remaining_traffic': '获取失败',
        }

if __name__ == '__main__':
    app.run(host='192.168.2.17', debug=False, port=8000)
