import base64
import json
import unittest
import uuid
from unittest.mock import Mock

from three_xui import PanelError, PanelRequestError, ThreeXUI


class CredentialRotationTest(unittest.TestCase):
    def setUp(self):
        self.panel = ThreeXUI.__new__(ThreeXUI)
        self.panel.login = Mock()
        self.panel.find_client = Mock(return_value={'inboundIds': [1, 2, 3]})
        self.panel.list_inbounds = Mock(return_value=[
            {'id': 1, 'protocol': 'vless'},
            {'id': 2, 'protocol': 'trojan'},
            {'id': 3, 'protocol': 'shadowsocks', 'settings': json.dumps({'method': '2022-blake3-aes-128-gcm'})},
            {'id': 4, 'protocol': 'wireguard'},
        ])
        self.panel.request = Mock(return_value=None)
        self.panel.get_client = Mock()

    def prepare(self, seed='!pending'):
        return self.panel.prepare_credential_rotation('alice', 'alice@example.test', seed)

    def test_same_reset_uses_same_new_credentials_on_retries(self):
        first, ids = self.prepare()
        self.assertEqual((first, ids), self.prepare())
        self.assertNotEqual(first, self.prepare('!another-reset')[0])
        self.assertEqual(ids, {1, 2, 3})
        self.assertEqual(set(first), {'id', 'password', 'subId'})
        self.assertEqual(uuid.UUID(first['id']).version, 4)
        self.assertEqual(uuid.UUID(first['subId']).version, 4)
        self.assertEqual(len(base64.b64decode(first['password'], validate=True)), 16)
        self.panel.request.assert_not_called()

    def test_rejects_unsupported_attached_protocol_before_changes(self):
        self.panel.find_client.return_value = {'inboundIds': [1, 4]}
        with self.assertRaises(PanelError):
            self.prepare()
        self.panel.request.assert_not_called()

    def test_panel_update_changes_only_credentials_and_verifies_them(self):
        credentials, ids = self.prepare()
        self.panel.get_client.return_value = {
            'client': {'comment': 'alice', 'uuid': credentials['id'],
                       'password': credentials['password'], 'subId': credentials['subId']},
            'inboundIds': list(ids),
        }
        self.panel.apply_credential_rotation('alice', 'alice@example.test', credentials, ids)
        self.panel.request.assert_called_once_with('/panel/api/clients/update/alice%40example.test', credentials)
        self.panel.get_client.return_value['client']['uuid'] = 'old-uuid'
        with self.assertRaises(PanelRequestError):
            self.panel.apply_credential_rotation('alice', 'alice@example.test', credentials, ids)

    def test_waits_for_remote_node_sync(self):
        self.panel.request.return_value = {'nodePending': True}
        credentials, ids = self.prepare()
        with self.assertRaises(PanelError):
            self.panel.apply_credential_rotation('alice', 'alice@example.test', credentials, ids)
        self.panel.get_client.assert_not_called()
