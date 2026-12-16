"""The Anycubic OTA check shared by the UI and the firmware collector
(lib/anycubic_cloud.py): the MQTT exchange and the bridge detection."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from anycubic_cloud_fakes import LIB_PATH, FakeMqttClient, OtaCheckTestCase, load_module

anycubic_cloud = load_module('testsupport.anycubic_cloud', LIB_PATH / 'anycubic_cloud.py')


class QueryOtaTests(OtaCheckTestCase):
    def setUp(self):
        super().setUp()
        self.cloud = self.fake_printer(anycubic_cloud)
        self.target = anycubic_cloud.ota_target(anycubic_cloud.OtaRoute.CLOUD, self.cloud, '20025', anycubic_cloud.OtaPurpose.UI)

    def query(self):
        return self.run_check(lambda: anycubic_cloud.query_ota(self.target, self.cloud, '2.5.3.5'))

    def test_returns_the_brokers_answer(self):
        FakeMqttClient.reply = {'data': {'firmware_version': '2.5.4.0'}}

        answer = self.query()

        self.assertEqual(answer, anycubic_cloud.OtaAnswer(data={'firmware_version': '2.5.4.0'}))

    def test_silent_broker_times_out_and_closes_the_client(self):
        answer = self.query()

        self.assertEqual(answer.error, 'Timed out waiting for Anycubic OTA response')
        client = FakeMqttClient.instances[-1]
        self.assertFalse(client.loop_running)
        self.assertTrue(client.disconnected)

    def test_broker_trouble_reports_an_error(self):
        # (fake broker setting, value, expected error)
        cases = {
            'refused login': ('refuse', True, 'Anycubic MQTT server refused the connection: Not authorized'),
            # paho would reconnect on its own, kicking the session holder again
            'dropped connection': ('drop', True, 'Anycubic MQTT server closed the connection: Not authorized'),
            'invalid answer': ('raw_reply', b'not json', 'Invalid Anycubic OTA response: Expecting value: line 1 column 1 (char 0)'),
        }
        for name, (setting, value, error) in cases.items():
            with self.subTest(name):
                FakeMqttClient.reset()
                setattr(FakeMqttClient, setting, value)

                answer = self.query()

                self.assertEqual(answer, anycubic_cloud.OtaAnswer(error=error))
                self.assertFalse(FakeMqttClient.instances[-1].loop_running)

    def test_checks_at_once_get_their_own_client_ids(self):
        # The broker kicks a session whose client id another client takes, so
        # the UI's OTA screen and its Manage screen must not share one
        ids = {anycubic_cloud.ota_target(anycubic_cloud.OtaRoute.LOCAL_BROKER, self.cloud, '20025',
                                         anycubic_cloud.OtaPurpose.UI).broker.client_id for _ in range(2)}

        self.assertEqual(len(ids), 2)

    def test_loop_that_wont_stop_still_ends_the_check(self):
        FakeMqttClient.hang_on_stop = True

        answer = self.query()

        self.assertEqual(answer.error, 'Timed out waiting for Anycubic OTA response')

    def test_connects_on_the_loop_thread(self):
        # A blocking connect() would hang before the timeout starts
        self.query()

        self.assertTrue(FakeMqttClient.instances[-1].connected_async)


class BridgeDetectionTests(unittest.TestCase):
    # (mode file content or None for no file, processes as argv lists, expected)
    CASES = {
        'lan mode with the bridge': ('lan\n', [['sh', 'supervisor.sh'], ['python3', './cloud2lan-bridge.py']], True),
        'lan mode without the bridge': ('lan', [['python3', './mode_watchdog.py']], False),
        # The bridge's watchdog stops it in cloud mode, and the local broker goes away
        'cloud mode': ('cloud', [['python3', './cloud2lan-bridge.py']], False),
        'no mode file': (None, [['python3', './cloud2lan-bridge.py']], False),
    }

    def make_printer(self, mode, processes):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        if mode is not None:
            (tmp / 'remote_ctrl_mode').write_text(mode)
        proc = tmp / 'proc'
        proc.mkdir()
        for pid, argv in enumerate(processes, start=10):
            (proc / str(pid)).mkdir()
            (proc / str(pid) / 'cmdline').write_bytes(b'\0'.join(a.encode() for a in argv) + b'\0')
        return tmp

    def is_bridge_running(self, tmp):
        with mock.patch.object(anycubic_cloud.local_mqtt, 'REMOTE_CTRL_MODE_PATH', str(tmp / 'remote_ctrl_mode')), \
                mock.patch.object(anycubic_cloud, 'PROC_PATH', str(tmp / 'proc')):
            return anycubic_cloud.is_bridge_running()

    def test_is_bridge_running(self):
        for name, (mode, processes, expected) in self.CASES.items():
            with self.subTest(name):
                self.assertEqual(self.is_bridge_running(self.make_printer(mode, processes)), expected)

        with self.subTest('unreadable process is skipped'):
            tmp = self.make_printer('lan', [])
            (tmp / 'proc' / '56').mkdir()
            (tmp / 'proc' / 'self').mkdir()
            (tmp / 'proc' / '57').mkdir()
            (tmp / 'proc' / '57' / 'cmdline').write_bytes(b'python3\0./cloud2lan-bridge.py\0')
            self.assertTrue(self.is_bridge_running(tmp))


if __name__ == '__main__':
    unittest.main()
