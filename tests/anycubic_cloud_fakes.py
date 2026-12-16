"""Fakes for tests of the Anycubic OTA check (lib/anycubic_cloud.py) and its
callers.

paho-mqtt isn't installed off the printer, so it's replaced with a fake
client. The fake broker either answers the version report or stays silent,
which is what a broker that accepts the connection but never replies does.
"""
import importlib.util
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
LIB_PATH = REPO / 'files/3-rinkhals/opt/rinkhals/lib'

WAIT = 5  # Upper bound for anything a test waits on, so a regression fails instead of hanging


class FakeReasonCode:
    def __init__(self, failure):
        self.is_failure = failure

    def __str__(self):
        return 'Not authorized' if self.is_failure else 'Success'


class FakeMqttClient:
    """Fake paho client. With a `reply`, the broker answers once the loop runs.
    `raw_reply` sends those bytes as is; `refuse` rejects the login; `drop`
    closes the connection before answering, like a broker that kicks the
    session because another client took the same id."""

    reply = None
    raw_reply = None
    refuse = False
    hang_on_stop = False
    drop = False
    instances = []

    def __init__(self, *args, client_id=None, **kwargs):
        self.client_id = client_id
        self.on_connect = None
        self.on_connect_fail = None
        self.on_disconnect = None
        self.on_message = None
        self.loop_running = False
        self.disconnected = False
        self.tls = False
        self.subscribed = []
        self.published = []
        self.stop_forever = threading.Event()
        self.dns_answered = threading.Event()
        FakeMqttClient.instances.append(self)

    @classmethod
    def reset(cls):
        cls.reply = None
        cls.raw_reply = None
        cls.refuse = False
        cls.hang_on_stop = False
        cls.drop = False
        cls.instances = []

    def tls_set_context(self, context):
        self.tls = True

    def tls_insecure_set(self, value):
        pass

    def username_pw_set(self, username, password):
        self.credentials = (username, password)

    def connect_async(self, host, port):
        self.connected_async = True
        self.address = (host, port)

    def subscribe(self, topic):
        self.subscribed.append(topic)

    def publish(self, topic, payload):
        self.published.append((topic, json.loads(payload)))

    def disconnect(self):
        # paho reports its own disconnect to on_disconnect too, once
        if self.loop_running and not self.disconnected and self.on_disconnect is not None:
            self.on_disconnect(self, None, None, FakeReasonCode(False), None)
        self.disconnected = True
        self.stop_forever.set()

    def _run_broker(self):
        self.on_connect(self, None, None, FakeReasonCode(self.refuse), None)
        if self.refuse:
            return
        if self.drop:
            self.on_disconnect(self, None, None, FakeReasonCode(True), None)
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


def load_module(name, path, *search_paths):
    """Load a module with the fake paho and lib/ (plus search_paths) on
    sys.path. Modules it imports, anycubic_cloud included, are its own
    copies: reach them through its attributes."""
    stubs = {'paho': paho, 'paho.mqtt': paho.mqtt, 'paho.mqtt.client': paho.mqtt.client}
    paths = [str(LIB_PATH), *map(str, search_paths)]
    with mock.patch.dict(sys.modules, stubs), mock.patch.object(sys, 'path', paths + sys.path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module  # dataclasses look their module up
        spec.loader.exec_module(module)
    return module


class OtaCheckTestCase(unittest.TestCase):
    """A printer whose files are replaced: model 20025 on firmware 2.5.3.5,
    cloud device id device-1 on broker.invalid, LAN device id lan-1. The
    bridge runs when self.bridge_running is set."""

    def setUp(self):
        FakeMqttClient.reset()
        self.bridge_running = False

    def fake_printer(self, ac):
        """Patch the printer's files in this copy of anycubic_cloud."""
        config = ac.CloudConfig('us', 'device-1', 'tcp://broker.invalid:1883', 'key', '/certs')
        for patcher in (
            mock.patch.object(ac, 'read_cloud_config', lambda: config),
            mock.patch.object(ac, 'read_model_id', lambda: '20025'),
            mock.patch.object(ac, 'read_firmware_version', lambda: '2.5.3.5'),
            mock.patch.object(ac, 'is_bridge_running', lambda: self.bridge_running),
            mock.patch.object(ac, 'read_lan_device_id', lambda: 'lan-1'),
            mock.patch.object(ac.local_mqtt, 'read_broker_login', lambda: ('lan-user', 'lan-password')),
            mock.patch.object(ac, 'cloud_ssl_context', lambda cert_path: object()),
            # openssl encrypts the device key it reads on stdin
            mock.patch.object(ac.subprocess, 'check_output',
                              lambda args, input=None, **kwargs: b'\x01\x02' if input == b'key' else b''),
            mock.patch.object(ac, 'MQTT_TIMEOUT_SECONDS', 0.3),
            mock.patch.object(ac, 'MQTT_STOP_GRACE_SECONDS', 0.1),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return config

    def run_check(self, check):
        """Run the check on a thread, so a hang fails the test instead of the suite."""
        outcome = {}

        def run():
            try:
                outcome['result'] = check()
            except Exception as e:
                outcome['error'] = e

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(2)
        for client in FakeMqttClient.instances:
            self.addCleanup(client.stop_forever.set)
            self.addCleanup(client.dns_answered.set)
        self.assertFalse(thread.is_alive(), 'check still waiting on the broker')
        if 'error' in outcome:
            raise outcome['error']
        return outcome['result']
