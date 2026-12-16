"""60-firmware-collector: its Anycubic OTA query (firmware_query.py)."""
import unittest

from anycubic_cloud_fakes import FakeMqttClient, OtaCheckTestCase, REPO, load_module

APP_PATH = REPO / 'files/4-apps/home/rinkhals/apps/60-firmware-collector'
firmware_query = load_module('testsupport.firmware_query', APP_PATH / 'firmware_query.py')


class QueryAnycubicOtaTests(OtaCheckTestCase):
    def setUp(self):
        super().setUp()
        self.fake_printer(firmware_query.anycubic_cloud)

    def query(self):
        return self.run_check(firmware_query.query_anycubic_ota)

    def test_with_the_bridge_asks_through_the_local_broker(self):
        # The daily check used to connect as the device id and kick the
        # bridge's Anycubic session off the broker
        self.bridge_running = True
        FakeMqttClient.reply = {'data': {'firmware_version': '2.5.4.0', 'firmware_url': 'https://cdn.invalid/fw.swu',
                                         'firmware_md5': 'abc', 'firmware_size': 123}}

        result = self.query()

        client = FakeMqttClient.instances[-1]
        self.assertEqual(client.address, ('127.0.0.1', 9883))
        self.assertTrue(client.tls)
        # Its own id: not the bridge's, nor the UI check's
        self.assertRegex(client.client_id, r'^lan-1-rinkhals-firmware-collector-[0-9a-f]{8}$')
        self.assertEqual(client.credentials, ('lan-user', 'lan-password'))
        self.assertEqual(client.published[0][0], 'anycubic/anycubicCloud/v1/printer/public/20025/lan-1/ota/report')
        self.assertEqual(result, {
            'current_version': '2.5.3.5',
            'next_version': '2.5.4.0',
            'package_url': 'https://cdn.invalid/fw.swu',
            'package_md5': 'abc',
            'package_size': 123,
            'model_id': '20025',
            'zone': 'us',
            'raw': FakeMqttClient.reply['data'],
        })

    def test_no_update_is_not_an_error(self):
        # Anycubic answers "data": null when the printer is up to date
        FakeMqttClient.reply = {'data': None}

        result = self.query()

        self.assertIsNone(result['next_version'])
        self.assertEqual(result['raw'], {})

    def test_broker_trouble_raises(self):
        FakeMqttClient.refuse = True

        with self.assertRaisesRegex(RuntimeError, '^Anycubic MQTT server refused the connection: Not authorized$'):
            self.query()


if __name__ == '__main__':
    unittest.main()
