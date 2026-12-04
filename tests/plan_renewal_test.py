import unittest
from unittest.mock import Mock, call, patch

from three_xui import PanelRequestError, ThreeXUI


GIB = 1024 ** 3
DAY_MS = 24 * 60 * 60 * 1000
NOW = 1_800_000_000_000
EMAIL = 'alice@example.test'
UPDATE = '/panel/api/clients/update/alice%40example.test'
RESET = '/panel/api/clients/resetTraffic/alice%40example.test'
UPDATE_TRAFFIC = '/panel/api/clients/updateTraffic/alice%40example.test'


class PlanRenewalTest(unittest.TestCase):
    def setUp(self):
        self.panel = ThreeXUI.__new__(ThreeXUI)
        self.panel.login = Mock()
        self.panel.find_client = Mock()
        self.panel.get_client_traffic = Mock()
        self.panel.create_client = Mock()
        self.panel.request = Mock()
        clock = patch('three_xui.time.time', return_value=NOW / 1000)
        clock.start()
        self.addCleanup(clock.stop)

    def set_plan(self, expiry, quota, used):
        self.panel.find_client.return_value = {
            'expiryTime': expiry, 'totalGB': quota, 'inboundIds': [1], 'enable': True,
        }
        self.panel.get_client_traffic.return_value = {'up': used, 'down': 0}

    def renew(self):
        self.panel.ensure_client_plan('alice', EMAIL, activate_total_gb=100, extend_days=31, traffic_reset_day=31,
                                      allowed_inbound_ids={2})

    def test_first_purchase_uses_new_quota_and_selected_inbound(self):
        self.panel.find_client.return_value = None
        self.renew()
        self.panel.create_client.assert_called_once_with(
            'alice', EMAIL, False, expiry_time=NOW + 31 * DAY_MS,
            total_gb=100 * GIB, allowed_inbound_ids={2}, traffic_reset_day=31,
        )

    def test_active_plan_accumulates_time_and_uses_larger_total_without_reset(self):
        for old_quota in (35, 100, 200):
            with self.subTest(old_quota=old_quota):
                self.panel.request.reset_mock()
                self.set_plan(NOW + 10 * DAY_MS, old_quota * GIB, 20 * GIB)
                self.renew()
                self.panel.request.assert_called_once_with(UPDATE, {
                    'email': EMAIL, 'comment': 'alice',
                    'expiryTime': NOW + 41 * DAY_MS,
                    'totalGB': max(old_quota, 100) * GIB,
                    'enable': True, 'trafficReset': 'monthly', 'trafficResetDay': 31,
                })

    def test_expired_and_exhausted_plans_start_new_period_with_fresh_quota(self):
        for expiry, used in ((NOW - DAY_MS, 20 * GIB), (NOW + DAY_MS, 35 * GIB)):
            with self.subTest(expiry=expiry, used=used):
                self.panel.request.reset_mock()
                self.set_plan(expiry, 35 * GIB, used)
                self.renew()
                self.assertEqual(self.panel.request.call_args_list, [
                    call(RESET, {}),
                    call(UPDATE, {'email': EMAIL, 'comment': 'alice', 'expiryTime': NOW + 31 * DAY_MS, 'totalGB': 100 * GIB, 'enable': True,
                                  'trafficReset': 'monthly', 'trafficResetDay': 31}),
                ])

    def test_failed_plan_update_restores_usage_when_old_plan_is_confirmed(self):
        self.set_plan(NOW + DAY_MS, 35 * GIB, 35 * GIB)
        self.panel.request.side_effect = [None, PanelRequestError('update failed'), None]
        with self.assertRaises(PanelRequestError):
            self.renew()
        self.panel.request.assert_called_with(UPDATE_TRAFFIC, {'upload': 35 * GIB, 'download': 0})

    def test_timeout_after_applying_update_does_not_extend_expiry_again(self):
        expiry = NOW + 10 * DAY_MS
        self.set_plan(expiry, 35 * GIB, 20 * GIB)
        old_plan = self.panel.find_client.return_value
        self.panel.find_client.side_effect = [
            old_plan,
            dict(old_plan, expiryTime=expiry + 31 * DAY_MS, totalGB=100 * GIB,
                 trafficReset='monthly', trafficResetDay=31),
        ]
        self.panel.request.side_effect = PanelRequestError('response lost')
        self.renew()
        self.assertEqual(self.panel.request.call_count, 1)
