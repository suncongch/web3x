import base64
import hmac
import http.cookiejar
import json
import logging
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import quote, urlsplit

logger = logging.getLogger(__name__)


class PanelError(Exception):
    pass


class DuplicateClientError(PanelError):
    pass


class PanelRequestError(PanelError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request_label(path):
    fixed_paths = {
        '/csrf-token': 'csrf_token',
        '/login': 'login',
        '/panel/api/inbounds/list': 'inbounds_list',
        '/panel/api/clients/list': 'clients_list',
        '/panel/api/clients/add': 'clients_add',
        '/panel/api/clients/update': 'clients_update',
        '/panel/api/clients/del': 'clients_delete',
    }
    if path in fixed_paths:
        return fixed_paths[path]
    if path.startswith('/panel/api/clients/get/subId/'):
        return 'client_by_sub_id'
    if path.startswith('/panel/api/clients/get/'):
        return 'client_by_email'
    if path.startswith('/panel/api/clients/traffic/'):
        return 'client_traffic'
    return 'other'


class ThreeXUI:
    def __init__(self):
        self.base_url = os.environ.get('XUI_BASE_URL', '').rstrip('/')
        self.username = os.environ.get('XUI_USERNAME', '')
        self.password = os.environ.get('XUI_PASSWORD', '')
        parts = urlsplit(self.base_url)
        if (not self.username or not self.password or not parts.hostname
                or parts.username or parts.password or parts.query or parts.fragment
                or (parts.scheme != 'https' and not (
                    parts.scheme == 'http' and parts.hostname in ('localhost', '127.0.0.1', '::1')
                ))):
            raise PanelError('3x-ui 配置缺失或地址不安全，请检查服务器配置')
        self.origin = f'{parts.scheme}://{parts.netloc}'
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
            NoRedirect(),
        )
        self.csrf = ''
        self.failed_inbounds = []

    def request(self, path, payload=None):
        started = time.perf_counter()
        outcome = 'error'
        try:
            headers = {'Accept': 'application/json', 'Origin': self.origin}
            data = None
            if payload is not None:
                data = json.dumps(payload).encode('utf-8')
                headers.update({'Content-Type': 'application/json', 'X-CSRF-Token': self.csrf})
            request = urllib.request.Request(self.base_url + path, data=data, headers=headers)
            try:
                with self.opener.open(request, timeout=10) as response:
                    body = json.load(response)
            except (urllib.error.URLError, OSError, ValueError) as exc:
                raise PanelRequestError('无法连接 3x-ui 面板或面板响应无效') from exc
            if not isinstance(body, dict) or body.get('success') is not True:
                raise PanelRequestError('3x-ui 面板拒绝请求')
            outcome = 'ok'
            return body.get('obj')
        finally:
            logger.info('3xui_request_timing endpoint=%s elapsed_ms=%.1f outcome=%s',
                        _request_label(path), (time.perf_counter() - started) * 1000, outcome)

    def login(self):
        token = self.request('/csrf-token')
        if not isinstance(token, str) or not token:
            raise PanelRequestError('3x-ui 面板未返回有效的 CSRF 令牌')
        self.csrf = token
        self.request('/login', {'username': self.username, 'password': self.password})
        token = self.request('/csrf-token')
        if not isinstance(token, str) or not token:
            raise PanelRequestError('3x-ui 面板未返回有效的 CSRF 令牌')
        self.csrf = token

    def list_inbounds(self):
        inbounds = self.request('/panel/api/inbounds/list')
        if not isinstance(inbounds, list) or any(
            not isinstance(inbound, dict)
            or type(inbound.get('id')) is not int or inbound['id'] <= 0
            or not isinstance(inbound.get('enable'), bool)
            for inbound in inbounds
        ) or len({inbound['id'] for inbound in inbounds}) != len(inbounds):
            raise PanelRequestError('3x-ui 入站列表格式无效')
        return inbounds

    def list_clients(self):
        clients = self.request('/panel/api/clients/list')
        if not isinstance(clients, list) or any(
            not isinstance(client, dict) or not isinstance(client.get('email'), str)
            for client in clients
        ):
            raise PanelRequestError('3x-ui 客户端列表格式无效')
        return clients

    def find_client(self, username, email):
        clients = self.list_clients()
        matches = [client for client in clients if client['email'].casefold() == email.casefold()]
        if not matches:
            return None
        if len(matches) != 1 or matches[0]['email'] != email or matches[0].get('comment') != username:
            raise PanelError('3x-ui 客户端与网站用户不匹配')
        self.client_inbound_ids(matches[0])
        return matches[0]

    @staticmethod
    def client_inbound_ids(client):
        inbound_ids = client.get('inboundIds')
        if not isinstance(inbound_ids, list) or any(type(item) is not int or item <= 0 for item in inbound_ids):
            raise PanelRequestError('3x-ui 客户端入站信息无效')
        return set(inbound_ids)

    def set_client_inbounds(self, username, email, selected):
        client = self.find_client(username, email)
        if client is None:
            raise PanelError('3x-ui 客户端已不存在')
        current = self.client_inbound_ids(client)
        if current == selected:
            return
        path = '/panel/api/clients/' + quote(email, safe='')
        additions = selected - current
        if additions:
            try:
                self.request(path + '/attach', {'inboundIds': sorted(additions)})
            except PanelRequestError:
                logger.exception('3x-ui 添加入站请求失败，正在核实结果')
            updated = self.find_client(username, email)
            if updated is None:
                raise PanelError('3x-ui 客户端已不存在')
            missing = additions - self.client_inbound_ids(updated)
            if missing and os.environ.get('XUI_LOCAL_REPAIR_INBOUND_LINKS') == '1':
                try:
                    subprocess.run(
                        ['/usr/bin/sudo', '-n', '--', '/usr/local/sbin/web3x-repair-xui-inbounds'],
                        input=json.dumps([username, email, sorted(missing)]),
                        text=True, capture_output=True, timeout=10, check=True,
                    )
                except (OSError, subprocess.SubprocessError):
                    logger.warning('无法补齐 3x-ui 缺失的远程入站关联')
                updated = self.find_client(username, email)
            if updated is None or not additions <= self.client_inbound_ids(updated):
                raise PanelError('3x-ui 未添加全部所选入站')
        try:
            if current - selected:
                self.request(path + '/detach', {'inboundIds': sorted(current - selected)})
        except PanelRequestError:
            logger.exception('3x-ui 移除入站请求失败，正在核实结果')
        updated = self.find_client(username, email)
        if updated is None or self.client_inbound_ids(updated) != selected:
            raise PanelError('面板未完成全部入站变更，请核对当前入站后重试')

    def create_client(self, username, email, generated_email=False, *, expiry_time=None, total_gb=None,
                      allowed_inbound_ids=None, traffic_reset_day=None):
        self.login()
        inbound_ids = [inbound['id'] for inbound in self.list_inbounds()
                       if inbound['enable'] and (allowed_inbound_ids is None or inbound['id'] in allowed_inbound_ids)]
        if not inbound_ids:
            raise PanelError('没有可用于开通的已启用入站')
        clients = self.request('/panel/api/clients/list')
        if not isinstance(clients, list) or any(
            not isinstance(client, dict) or not isinstance(client.get('comment'), str)
            or not isinstance(client.get('email'), str)
            for client in clients
        ):
            raise PanelRequestError('3x-ui 客户端列表格式无效')
        if any(client['comment'] == username for client in clients):
            raise DuplicateClientError('3x-ui 已存在同名客户端，无法注册')
        if any(client['email'].casefold() == email.casefold() for client in clients):
            if generated_email:
                raise DuplicateClientError('生成的客户端邮箱已存在，请重新注册')
            raise DuplicateClientError('3x-ui 客户端邮箱已存在，无法注册')
        client_id = str(uuid.uuid4())
        sub_id = str(uuid.uuid4())
        client = {
            'id': client_id,
            'subId': sub_id,
            'email': email,
            'comment': username,
            'enable': True,
            'security': 'auto',
            'totalGB': 0 * 1024 ** 3 if total_gb is None else total_gb,
            'expiryTime': int((time.time() + 30 * 24 * 60 * 60) * 1000) if expiry_time is None else expiry_time,
        }
        if traffic_reset_day is not None:
            client.update(trafficReset='monthly', trafficResetDay=traffic_reset_day)
        successful = 0
        for inbound_id in inbound_ids:
            try:
                self.request('/panel/api/clients/add', {
                    'client': client, 'inboundIds': [inbound_id],
                })
                successful += 1
            except PanelRequestError:
                logger.exception('3x-ui 入站 %s 创建客户端失败，正在核实结果', inbound_id)
                clients = self.request('/panel/api/clients/list')
                if not isinstance(clients, list) or any(
                    not isinstance(item, dict) or not isinstance(item.get('email'), str)
                    for item in clients
                ):
                    raise PanelRequestError('无法核实 3x-ui 客户端创建结果')
                matches = [item for item in clients if item['email'].casefold() == email.casefold()]
                if matches:
                    if (len(matches) != 1 or matches[0].get('subId') != sub_id
                            or not isinstance(matches[0].get('inboundIds'), list)
                            or any(type(value) is not int for value in matches[0]['inboundIds'])):
                        raise PanelRequestError('无法核实 3x-ui 客户端归属或入站')
                    if inbound_id in matches[0]['inboundIds']:
                        successful += 1
                        continue
                self.failed_inbounds.append(inbound_id)
        if not successful:
            raise PanelError('所有已启用的入站均添加失败')
        return email

    def delete_client(self, email):
        self.login()
        self.request('/panel/api/clients/del/' + quote(email, safe=''), {})

    def get_client(self, email):
        self.login()
        result = self.request('/panel/api/clients/get/' + quote(email, safe=''))
        if not isinstance(result, dict) or not isinstance(result.get('client'), dict):
            raise PanelRequestError('3x-ui 客户端信息格式无效')
        if result['client'].get('email') != email:
            raise PanelRequestError('3x-ui 客户端信息不匹配')
        sub_id = result['client'].get('subId')
        if not isinstance(sub_id, str) or not sub_id:
            raise PanelRequestError('3x-ui 客户端订阅 ID 无效')
        owners = self.request('/panel/api/clients/get/subId/' + quote(sub_id, safe=''))
        if (not isinstance(owners, list) or len(owners) != 1
                or not isinstance(owners[0], dict)
                or not isinstance(owners[0].get('client'), dict)
                or owners[0]['client'].get('email') != email
                or owners[0]['client'].get('subId') != sub_id):
            raise PanelRequestError('3x-ui 订阅 ID 不属于唯一客户端')
        return result

    def get_client_traffic(self, email):
        result = self.request('/panel/api/clients/traffic/' + quote(email, safe=''))
        if (not isinstance(result, dict) or result.get('email') != email
                or any(type(result.get(key)) is not int or result[key] < 0
                       for key in ('up', 'down'))):
            raise PanelRequestError('3x-ui 客户端流量信息无效')
        return result

    def prepare_credential_rotation(self, username, email, seed):
        self.login()
        client = self.find_client(username, email)
        if client is None:
            raise PanelError('未找到当前订阅对应的 3x-ui 客户端')
        inbound_ids = self.client_inbound_ids(client)
        inbounds = [item for item in self.list_inbounds() if item['id'] in inbound_ids]
        if not inbound_ids or len(inbounds) != len(inbound_ids):
            raise PanelError('当前订阅的入站信息不完整')

        fields = {
            'vmess': ('id',), 'vless': ('id',), 'trojan': ('password',),
            'shadowsocks': ('password',), 'hysteria': ('auth',),
            'hysteria2': ('auth',), 'tuic': ('id', 'password'),
        }
        required = {'subId'}
        ss_key_sizes = set()
        for inbound in inbounds:
            protocol = inbound.get('protocol')
            if protocol not in fields:
                raise PanelError('当前订阅包含不支持自动重置凭据的入站，请联系管理员')
            required.update(fields[protocol])
            if protocol == 'shadowsocks':
                try:
                    method = json.loads(inbound['settings'])['method']
                    if not isinstance(method, str) or not method:
                        raise ValueError
                except (KeyError, TypeError, ValueError) as exc:
                    raise PanelRequestError('Shadowsocks 入站加密方式无效') from exc
                if method.startswith('2022-blake3-'):
                    ss_key_sizes.add(16 if method == '2022-blake3-aes-128-gcm' else 32)
        if len(ss_key_sizes) > 1:
            raise PanelError('当前订阅的 Shadowsocks 入站需要不同长度的密钥，请联系管理员')

        # The same pending reset uses the same credentials on retries, including after a partial update.
        credentials = {}
        for field in sorted(required):
            value = hmac.digest(seed.encode('ascii'), field.encode('ascii'), 'sha256')
            if field in ('id', 'subId'):
                credentials[field] = str(uuid.UUID(bytes=value[:16], version=4))
            elif field == 'password' and ss_key_sizes:
                credentials[field] = base64.b64encode(value[:next(iter(ss_key_sizes))]).decode('ascii')
            else:
                credentials[field] = value.hex()
        return credentials, inbound_ids

    def apply_credential_rotation(self, username, email, credentials, inbound_ids):
        result = self.request('/panel/api/clients/update/' + quote(email, safe=''), credentials)
        if isinstance(result, dict) and result.get('nodePending'):
            raise PanelError('部分节点尚未同步新凭据，请稍后重试')
        updated = self.get_client(email)
        client = updated['client']
        expected = {('uuid' if field == 'id' and 'uuid' in client else field): value
                    for field, value in credentials.items()}
        if (client.get('comment') != username
                or self.client_inbound_ids(updated) != inbound_ids
                or any(client.get(field) != value for field, value in expected.items())):
            raise PanelRequestError('无法确认 3x-ui 节点凭据已全部更新')

    def cancel_client_plan(self, username, email):
        self.login()
        client = self.find_client(username, email)
        if client is None:
            return

        now_ms = int(time.time() * 1000)
        expiry = client.get('expiryTime')
        if type(expiry) is not int:
            raise PanelRequestError('3x-ui 客户端到期时间无效')
        if client.get('enable') is False and 0 < expiry <= now_ms:
            return

        try:
            self.request('/panel/api/clients/update/' + quote(email, safe=''),
                         {'enable': False, 'expiryTime': min(expiry, now_ms) if expiry > 0 else now_ms})
        except PanelRequestError:
            updated = self.find_client(username, email)
            if updated is not None and not (
                updated.get('enable') is False
                and type(updated.get('expiryTime')) is int and 0 < updated['expiryTime'] <= now_ms
            ):
                raise

    def ensure_client_plan(self, username, email, *, activate_total_gb, extend_days, traffic_reset_day,
                           allowed_inbound_ids=None):
        if type(activate_total_gb) is not int or activate_total_gb <= 0:
            raise ValueError('activate_total_gb 必须为正整数')
        if type(extend_days) is not int or extend_days <= 0:
            raise ValueError('extend_days 必须为正整数')
        if type(traffic_reset_day) is not int or not 1 <= traffic_reset_day <= 31:
            raise ValueError('traffic_reset_day 必须在 1 至 31 之间')

        self.login()
        target = self.find_client(username, email)
        now_ms = int(time.time() * 1000)
        duration_ms = extend_days * 24 * 60 * 60 * 1000
        new_quota = activate_total_gb * 1024 ** 3
        if target is None:
            self.create_client(username, email, False, expiry_time=now_ms + duration_ms, total_gb=new_quota,
                               allowed_inbound_ids=allowed_inbound_ids, traffic_reset_day=traffic_reset_day)
            return
        if not self.client_inbound_ids(target):
            raise PanelError('当前客户端没有可用入站，请联系管理员')

        expiry, quota = target.get('expiryTime'), target.get('totalGB')
        if type(expiry) is not int or type(quota) is not int or quota < 0:
            raise PanelRequestError('3x-ui 客户端套餐信息无效')
        traffic = self.get_client_traffic(email)
        used = traffic['up'] + traffic['down']
        current_plan_active = (expiry == 0 or expiry > now_ms) and (quota == 0 or used < quota)
        if current_plan_active:
            renewal = {'expiryTime': expiry + duration_ms if expiry else 0,
                       'totalGB': max(quota, new_quota) if quota else 0, 'enable': True}
        else:
            renewal = {'expiryTime': now_ms + duration_ms, 'totalGB': new_quota, 'enable': True}

        renewal.update(trafficReset='monthly', trafficResetDay=traffic_reset_day)

        encoded_email = quote(email, safe='')
        reset_usage = not current_plan_active and used > 0
        if reset_usage:
            try:
                self.request('/panel/api/clients/resetTraffic/' + encoded_email, {})
            except PanelRequestError:
                remaining_counters = self.get_client_traffic(email)
                if remaining_counters['up'] or remaining_counters['down']:
                    raise

        try:
            self.request('/panel/api/clients/update/' + encoded_email,
                         {'email': email, 'comment': username, **renewal})
        except PanelRequestError:
            confirmed = self.find_client(username, email)
            if confirmed is not None and all(confirmed.get(key) == value for key, value in renewal.items()):
                return
            if (reset_usage and confirmed is not None and confirmed.get('expiryTime') == expiry
                    and confirmed.get('totalGB') == quota):
                self.request('/panel/api/clients/updateTraffic/' + encoded_email,
                             {'upload': traffic['up'], 'download': traffic['down']})
            raise
