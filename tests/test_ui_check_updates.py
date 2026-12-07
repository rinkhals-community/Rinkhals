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
import urllib.parse  # The real paho imports it; check_updates.py relies on that
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / 'files/3-rinkhals/opt/rinkhals/ui/check_updates.py'

WAIT = 5  # Upper bound for anything a test waits on, so a regression fails instead of hanging


class FakeMqttClient:
    """Fake paho client. With a `reply`, the broker answers once the loop runs."""

    reply = None
    instances = []

    def __init__(self, *args, **kwargs):
        self.on_connect = None
        self.on_connect_fail = None
        self.on_message = None
        self.loop_running = False
        self.disconnected = False
        self.stop_forever = threading.Event()
        FakeMqttClient.instances.append(self)

    def username_pw_set(self, username, password):
        pass

    def connect(self, host, port):
        pass

    def subscribe(self, topic):
        pass

    def publish(self, topic, payload):
        pass

    def disconnect(self):
        self.disconnected = True
        self.stop_forever.set()

    def _run_broker(self):
        self.on_connect(self, None, None, 0, None)
        if self.reply is not None:
            message = mock.Mock(payload=json.dumps(self.reply).encode('utf-8'))
            self.on_message(self, None, message)

    def loop_forever(self):
        self._run_broker()
        # Like paho: only returns once disconnected
        self.stop_forever.wait(WAIT)

    def loop_start(self):
        self.loop_running = True
        threading.Thread(target=self._run_broker, daemon=True).start()

    def loop_stop(self):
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
        FakeMqttClient.instances = []

        # No config files off the printer: skip __init__ and give it what it reads
        self.program = object.__new__(check_updates.CheckUpdateProgram)
        self.program.cloud_config = {'deviceUnionId': 'device-1', 'mqttBroker': 'tcp://broker.invalid:1883'}
        self.program.api_config = {'cloud': {'modelId': '20025'}}

        for patcher in (
            mock.patch.object(self.program, 'get_firmware_version', lambda: '2.5.3.5', create=True),
            mock.patch.object(self.program, 'get_cloud_mqtt_credentials', lambda: ('user', 'password'), create=True),
            mock.patch.object(check_updates, 'MQTT_TIMEOUT_SECONDS', 0.3, create=True),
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
        self.assertFalse(thread.is_alive(), 'check still waiting on the broker')
        return outcome['result']

    def test_returns_the_brokers_answer(self):
        FakeMqttClient.reply = {'data': {'firmware_version': '2.5.4.0'}}

        result, error = self.get_latest_update()

        self.assertIsNone(error)
        self.assertEqual(json.loads(result), {'firmware_version': '2.5.4.0'})

    def test_silent_broker_times_out_with_an_error(self):
        result, error = self.get_latest_update()

        self.assertIsNone(result)
        self.assertEqual(error, 'Timed out waiting for Anycubic OTA response')

    def test_stops_the_mqtt_loop_and_disconnects_on_timeout(self):
        self.get_latest_update()

        client = FakeMqttClient.instances[-1]
        self.assertFalse(client.loop_running)
        self.assertTrue(client.disconnected)


if __name__ == '__main__':
    unittest.main()
