"""Rinkhals UI: the Anycubic latest firmware check (check_updates.py), its
route to Anycubic and its (result, error) answer."""
import json
import os
import unittest
from unittest import mock

from anycubic_cloud_fakes import FakeMqttClient, OtaCheckTestCase, REPO, load_module

check_updates = load_module('testsupport.check_updates', REPO / 'files/3-rinkhals/opt/rinkhals/ui/check_updates.py')


class LatestUpdateTests(OtaCheckTestCase):
    def setUp(self):
        super().setUp()
        self.fake_printer(check_updates.anycubic_cloud)
        self.program = check_updates.CheckUpdateProgram()

    def get_latest_update(self, *args):
        return self.run_check(lambda: self.program.get_latest_update(*args))

    def test_returns_the_brokers_answer_or_error(self):
        with self.subTest('answer'):
            FakeMqttClient.reply = {'data': {'firmware_version': '2.5.4.0'}}
            result, error = self.get_latest_update()
            self.assertIsNone(error)
            self.assertEqual(json.loads(result), {'firmware_version': '2.5.4.0'})

        with self.subTest('no answer'):
            FakeMqttClient.reset()
            self.assertEqual(self.get_latest_update(), (None, 'Timed out waiting for Anycubic OTA response'))

    def test_without_the_bridge_asks_anycubic_directly(self):
        FakeMqttClient.reply = {'data': {'firmware_version': '2.5.4.0'}}

        result, error = self.get_latest_update()

        self.assertIsNone(error)
        client = FakeMqttClient.instances[-1]
        self.assertEqual(client.address, ('broker.invalid', 1883))
        self.assertFalse(client.tls)
        self.assertEqual(client.client_id, 'device-1')
        # The device key encrypted by openssl, and md5(device id + it + device id)
        self.assertEqual(client.credentials, ('dev|fdm|20025|5c0b1e7faf21b5f15bd7052bd7d92306', 'AQI='))
        self.assertEqual(client.subscribed, ['anycubic/anycubicCloud/v1/+/printer/20025/device-1/ota'])
        self.assertEqual(client.published[0][0], 'anycubic/anycubicCloud/v1/printer/public/20025/device-1/ota/report')

    def test_with_the_bridge_asks_through_the_local_broker(self):
        # The bridge holds the Anycubic session under the device id, and the
        # broker drops the older session when a second client uses the same
        # id. Going through the local broker leaves the bridge connected
        self.bridge_running = True
        FakeMqttClient.reply = {'data': {'firmware_version': '2.5.4.0'}}

        result, error = self.get_latest_update()

        self.assertIsNone(error)
        self.assertEqual(json.loads(result), {'firmware_version': '2.5.4.0'})
        client = FakeMqttClient.instances[-1]
        self.assertEqual(client.address, ('127.0.0.1', 9883))
        self.assertTrue(client.tls)
        self.assertRegex(client.client_id, r'^lan-1-rinkhals-ota-[0-9a-f]{8}$')
        self.assertEqual(client.credentials, ('lan-user', 'lan-password'))
        self.assertEqual(client.subscribed, ['anycubic/anycubicCloud/v1/+/printer/20025/lan-1/ota'])
        topic, payload = client.published[0]
        self.assertEqual(topic, 'anycubic/anycubicCloud/v1/printer/public/20025/lan-1/ota/report')
        self.assertEqual(payload['data']['device_unionid'], 'device-1')
        self.assertEqual(payload['data']['firmware_version'], '2.5.3.5')

    def test_route_follows_the_identity_with_the_bridge(self):
        # The bridge only relays this printer's own topics. Certificates are
        # swapped only when all three CERTS_* are set, so one alone is still
        # this printer
        cases = {
            'other model': ('K3', {}, ('broker.invalid', 1883), '20024'),
            'CERTS_CACRT alone': (None, {'CERTS_CACRT': 'x'}, ('127.0.0.1', 9883), '20025'),
        }
        for name, (model_code, env, address, model_id) in cases.items():
            with self.subTest(name), mock.patch.dict(os.environ, env):
                FakeMqttClient.reset()
                self.bridge_running = True
                FakeMqttClient.reply = {'data': {}}

                self.assertEqual(self.get_latest_update(model_code), ('', None))

                client = FakeMqttClient.instances[-1]
                self.assertEqual(client.address, address)
                self.assertEqual(client.published[0][1]['data']['model_id'], model_id)


if __name__ == '__main__':
    unittest.main()
