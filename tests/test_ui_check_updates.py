"""Rinkhals UI: the Anycubic latest firmware check (check_updates.py).

paho-mqtt isn't installed off the printer, so it's replaced with a fake
client. The fake broker either answers the version report or stays silent,
which is what a broker that accepts the connection but never replies does.
"""
import importlib.util
import json
import sys
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / 'files/3-rinkhals/opt/rinkhals/ui/check_updates.py'

WAIT = 5  # Upper bound for anything a test waits on, so a regression fails instead of hanging


class FakeReasonCode:
    def __init__(self, failure):
        self.is_failure = failure

    def __str__(self):
        return 'Not authorized' if self.is_failure else 'Success'


class FakeMqttClient:
    """Fake paho client. With a `reply`, the broker answers once the loop runs.
    `raw_reply` sends those bytes as is; `refuse` rejects the login."""

    reply = None
    raw_reply = None
    refuse = False
    hang_on_stop = False
    instances = []

    def __init__(self, *args, **kwargs):
        self.on_connect = None
        self.on_connect_fail = None
        self.on_message = None
        self.loop_running = False
        self.disconnected = False
        self.stop_forever = threading.Event()
        self.dns_answered = threading.Event()
        FakeMqttClient.instances.append(self)

    def username_pw_set(self, username, password):
        pass

    def connect_async(self, host, port):
        self.connected_async = True

    def subscribe(self, topic):
        pass

    def publish(self, topic, payload):
        pass

    def disconnect(self):
        self.disconnected = True
        self.stop_forever.set()

    def _run_broker(self):
        self.on_connect(self, None, None, FakeReasonCode(self.refuse), None)
        if self.refuse:
            return
        payload = self.raw_reply
        if payload is None and self.reply is not None:
            payload = json.dumps(self.reply).encode('utf-8')
        if payload is not None:
            self.on_message(self, None, mock.Mock(payload=payload))

    def loop_start(self):
        self.loop_running = True
        threading.Thread(target=self._run_broker, daemon=True).start()

    def loop_stop(self):
        # paho joins its loop thread with no timeout: a loop stuck in a DNS
        # lookup holds loop_stop() until the lookup gives up, and
        # disconnect() doesn't end the lookup
        if self.hang_on_stop:
            self.dns_answered.wait(WAIT)
        self.loop_running = False


paho = mock.MagicMock(name='paho')
paho.mqtt.client.Client = FakeMqttClient


def _load_check_updates():
    stubs = {'paho': paho, 'paho.mqtt': paho.mqtt, 'paho.mqtt.client': paho.mqtt.client}
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location('testsupport.check_updates', MODULE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


check_updates = _load_check_updates()


class LatestUpdateTests(unittest.TestCase):
    def setUp(self):
        FakeMqttClient.reply = None
        FakeMqttClient.raw_reply = None
        FakeMqttClient.refuse = False
        FakeMqttClient.hang_on_stop = False
        FakeMqttClient.instances = []

        # No config files off the printer: skip __init__ and give it what it reads
        self.program = object.__new__(check_updates.CheckUpdateProgram)
        self.program.cloud_config = {'deviceUnionId': 'device-1', 'mqttBroker': 'tcp://broker.invalid:1883'}
        self.program.api_config = {'cloud': {'modelId': '20025'}}

        for patcher in (
            mock.patch.object(self.program, 'get_firmware_version', lambda: '2.5.3.5', create=True),
            mock.patch.object(self.program, 'get_cloud_mqtt_credentials', lambda: ('user', 'password'), create=True),
            mock.patch.object(check_updates, 'MQTT_TIMEOUT_SECONDS', 0.3, create=True),
            mock.patch.object(check_updates, 'MQTT_STOP_GRACE_SECONDS', 0.1, create=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get_latest_update(self):
        """Run the check on a thread, so a hang fails the test instead of the suite."""
        outcome = {}
        thread = threading.Thread(target=lambda: outcome.update(result=self.program.get_latest_update()), daemon=True)
        thread.start()
        thread.join(2)
        for client in FakeMqttClient.instances:
            self.addCleanup(client.stop_forever.set)
            self.addCleanup(client.dns_answered.set)
        self.assertFalse(thread.is_alive(), 'check still waiting on the broker')
        return outcome['result']

    def test_returns_the_brokers_answer(self):
        FakeMqttClient.reply = {'data': {'firmware_version': '2.5.4.0'}}

        result, error = self.get_latest_update()

        self.assertIsNone(error)
        self.assertEqual(json.loads(result), {'firmware_version': '2.5.4.0'})

    def test_silent_broker_times_out_and_closes_the_client(self):
        result, error = self.get_latest_update()

        self.assertIsNone(result)
        self.assertEqual(error, 'Timed out waiting for Anycubic OTA response')
        client = FakeMqttClient.instances[-1]
        self.assertFalse(client.loop_running)
        self.assertTrue(client.disconnected)

    def test_refused_login_reports_the_refusal(self):
        FakeMqttClient.refuse = True

        result, error = self.get_latest_update()

        self.assertIsNone(result)
        self.assertEqual(error, 'Anycubic MQTT server refused the connection: Not authorized')

    def test_invalid_answer_reports_an_error(self):
        FakeMqttClient.raw_reply = b'not json'

        result, error = self.get_latest_update()

        self.assertIsNone(result)
        self.assertTrue(error.startswith('Invalid Anycubic OTA response'), error)

    def test_loop_that_wont_stop_still_ends_the_check(self):
        FakeMqttClient.hang_on_stop = True

        result, error = self.get_latest_update()

        self.assertIsNone(result)
        self.assertEqual(error, 'Timed out waiting for Anycubic OTA response')

    def test_connects_on_the_loop_thread(self):
        # A blocking connect() would hang before the timeout starts
        self.get_latest_update()

        self.assertTrue(FakeMqttClient.instances[-1].connected_async)

if __name__ == '__main__':
    unittest.main()
