"""Anycubic's cloud OTA check: ask Anycubic's MQTT server for the newest
firmware for this printer.

Shared by the Rinkhals UI's firmware check (ui/check_updates.py), which
imports it from /opt/rinkhals/lib, and by the 60-firmware-collector app,
which puts that folder on its sys.path. paho is 2.x in both.

The cloud2lan-bridge app keeps the Anycubic session open in LAN mode, under
the device id. The broker allows one session per client id and refuses any
other id, so a check of our own would kick the bridge off. The bridge relays
this printer's reports up to Anycubic and the answers back down through the
printer's local broker, so while it runs the check goes through that broker
instead (OtaRoute.LOCAL_BROKER).
"""

from __future__ import annotations

import base64
import configparser
import hashlib
import json
import logging
import os
import ssl
import subprocess
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Optional

import paho.mqtt.client as mqtt

import local_mqtt
from local_mqtt import Broker, MqttTarget

DEVICE_INI_PATH = '/userdata/app/gk/config/device.ini'
API_CFG_PATH = '/userdata/app/gk/config/api.cfg'
VERSION_PATH = '/useremain/dev/version'
PROC_PATH = '/proc'
BRIDGE_SCRIPT = 'cloud2lan-bridge.py'
LAN_DEVICE_ID_PATH = '/useremain/dev/device_id'

# How long to wait for Anycubic's answer to the version report. A broker that
# accepts the connection but never replies would otherwise hang the check
MQTT_TIMEOUT_SECONDS = 20
MQTT_STOP_GRACE_SECONDS = 1


class OtaRoute(StrEnum):
    CLOUD = 'cloud'
    LOCAL_BROKER = 'local_broker'


class OtaPurpose(StrEnum):
    """Who runs the check, in its client id on the local broker."""
    UI = 'ota'
    COLLECTOR = 'firmware-collector'


@dataclass(frozen=True)
class CloudConfig:
    """This printer's Anycubic cloud section of device.ini."""
    zone: str
    device_id: str  # deviceUnionId
    mqtt_broker: str  # URL, ssl:// for TLS
    device_key: str
    cert_path: str  # folder with caCrt, deviceCrt and devicePk


@dataclass(frozen=True)
class OtaAnswer:
    """Anycubic's answer to the version report: its `data`, or an error."""
    data: Any = None  # None or empty when Anycubic has no update
    error: Optional[str] = None


def read_cloud_config() -> CloudConfig:
    """The cloud section of device.ini for this printer's zone and env.

    CERTS_DEVICE_INI, when set, replaces the file (to check from off the
    printer). Raises OSError when neither is there.
    """
    content = os.environ.get('CERTS_DEVICE_INI')
    if content is None:
        with open(DEVICE_INI_PATH, 'r') as f:
            content = f.read()

    config = configparser.ConfigParser()
    config.read_string(content)
    environment = config['device']['env']
    zone = config['device']['zone']
    section = config[f'cloud_{environment}' if zone == 'cn' else f'cloud_{zone}_{environment}']
    return CloudConfig(zone, section['deviceUnionId'], section['mqttBroker'], section['deviceKey'], section['certPath'])


def read_model_id() -> Optional[str]:
    """Anycubic's model id for this printer, None without api.cfg."""
    if not os.path.exists(API_CFG_PATH):
        return None
    with open(API_CFG_PATH, 'r') as f:
        return json.load(f)['cloud']['modelId']


def read_firmware_version() -> Optional[str]:
    """The installed Anycubic firmware version, None without the version file."""
    if not os.path.exists(VERSION_PATH):
        return None
    with open(VERSION_PATH, 'r') as f:
        return f.read().strip()


def read_lan_device_id() -> str:
    """The device id the printer uses on its local broker."""
    with open(LAN_DEVICE_ID_PATH, 'r') as f:
        return f.read().strip()


def cloud_ssl_context(cert_path: str) -> ssl.SSLContext:
    """TLS with the printer's device certificate, without checking the server."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.set_ciphers('ALL:@SECLEVEL=0')
    context.load_cert_chain(f'{cert_path}/deviceCrt', f'{cert_path}/devicePk', None)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.load_verify_locations(f'{cert_path}/caCrt')
    return context


def cloud_broker(cloud: CloudConfig, model_id: Optional[str]) -> Broker:
    """Anycubic's MQTT server and the login the printer's firmware uses on it:
    the device key encrypted with the CA certificate, and a username built
    from it. The client id is the device id."""
    # Rinkhals' own libraries in /tmp break the printer's openssl
    env = dict(os.environ)
    env['LD_LIBRARY_PATH'] = ':'.join(p for p in env.get('LD_LIBRARY_PATH', '').split(':') if not p.startswith('/tmp'))
    # Raises CalledProcessError when openssl fails, instead of logging in
    # with a broken password
    encrypted = subprocess.check_output(
        ['openssl', 'rsautl', '-encrypt', '-inkey', f'{cloud.cert_path}/caCrt', '-certin', '-pkcs'],
        input=cloud.device_key.encode(), env=env)
    password = base64.b64encode(encrypted).decode()

    taco = f'{cloud.device_id}{password}{cloud.device_id}'
    username = f'dev|fdm|{model_id}|{hashlib.md5(taco.encode("utf-8")).hexdigest()}'

    endpoint = urllib.parse.urlparse(cloud.mqtt_broker)
    return Broker('Anycubic MQTT server', endpoint.hostname, endpoint.port or 1883, endpoint.scheme == 'ssl',
                  username, password, cloud.device_id)


def is_bridge_running() -> bool:
    """True when cloud2lan-bridge holds the Anycubic session: the printer is
    in LAN mode and the bridge's process is alive."""
    if local_mqtt.read_remote_mode() != local_mqtt.RemoteMode.LAN:
        return False

    for pid in os.listdir(PROC_PATH):
        if not pid.isdigit():
            continue
        try:
            with open(f'{PROC_PATH}/{pid}/cmdline', 'rb') as f:
                argv = f.read().split(b'\0')
        except OSError:
            continue
        if any(os.path.basename(arg.decode('utf-8', 'replace')) == BRIDGE_SCRIPT for arg in argv):
            return True
    return False


def pick_route(own_identity: bool) -> OtaRoute:
    """The local broker while the bridge runs, else Anycubic's server. The
    bridge only relays this printer's own topics, so a check under another
    identity always goes to Anycubic."""
    return OtaRoute.LOCAL_BROKER if own_identity and is_bridge_running() else OtaRoute.CLOUD


def ota_target(route: OtaRoute, cloud: CloudConfig, model_id: Optional[str], purpose: OtaPurpose) -> MqttTarget:
    """Where to send the version report. On the local broker the client id is
    our own for `purpose` and this one check, so it kicks neither the bridge
    nor another check running at the same time."""
    if route == OtaRoute.LOCAL_BROKER:
        lan_device_id = read_lan_device_id()
        username, password = local_mqtt.read_broker_login()
        client_id = local_mqtt.own_client_id(lan_device_id, f'{purpose}-{uuid.uuid4().hex[:8]}')
        broker = local_mqtt.local_broker(username, password, tls=True, client_id=client_id)
        return MqttTarget(model_id, lan_device_id, broker)
    return MqttTarget(model_id, cloud.device_id, cloud_broker(cloud, model_id))


def query_ota(target: MqttTarget, cloud: CloudConfig, firmware_version: Optional[str]) -> OtaAnswer:
    """Report the firmware version to Anycubic and wait for its OTA answer.

    Broker trouble (refused, dropped, no answer within MQTT_TIMEOUT_SECONDS,
    an answer that isn't JSON) comes back as OtaAnswer.error. TLS, on either
    route, uses the device certificate in cloud.cert_path.
    """
    answer: Optional[OtaAnswer] = None
    closing = False

    def on_connect(client: Any, userdata: Any, connect_flags: Any, reason_code: Any, properties: Any) -> None:
        nonlocal answer
        if reason_code.is_failure:
            answer = OtaAnswer(error=f'{target.broker.name} refused the connection: {reason_code}')
            client.disconnect()
            return

        client.subscribe(f'anycubic/anycubicCloud/v1/+/printer/{target.model_id}/{target.device_id}/ota')
        payload = {
            'type': 'ota',
            'action': 'reportVersion',
            'timestamp': round(time.time() * 1000),
            'msgid': str(uuid.uuid4()),
            'state': 'done',
            'code': 200,
            'msg': 'done',
            'data': {
                'device_unionid': cloud.device_id,
                'machine_version': '1.1.0',
                'peripheral_version': '',
                'firmware_version': firmware_version,
                'model_id': target.model_id
            }
        }
        client.publish(f'anycubic/anycubicCloud/v1/printer/public/{target.model_id}/{target.device_id}/ota/report', json.dumps(payload))

    def on_connect_fail(client: Any, userdata: Any) -> None:
        nonlocal answer
        answer = OtaAnswer(error=f'Failed to connect to {target.broker.name}')
        client.disconnect()

    def on_disconnect(client: Any, userdata: Any, disconnect_flags: Any, reason_code: Any, properties: Any) -> None:
        nonlocal answer
        # paho would reconnect on its own and take the session back from
        # whoever kicked us, so a drop before the answer ends the check
        if not closing and answer is None:
            answer = OtaAnswer(error=f'{target.broker.name} closed the connection: {reason_code}')

    def on_message(client: Any, userdata: Any, msg: Any) -> None:
        nonlocal answer
        # An exception here would kill paho's loop thread and turn into a
        # timeout, so report it instead
        try:
            ota = json.loads(msg.payload.decode('utf-8'))
            answer = OtaAnswer(data=ota.get('data') if ota else None)
        except Exception as e:
            answer = OtaAnswer(error=f'Invalid Anycubic OTA response: {e}')
        client.disconnect()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv5, client_id=target.broker.client_id)
    if target.broker.tls:
        client.tls_set_context(cloud_ssl_context(cloud.cert_path))
        client.tls_insecure_set(True)
    client.on_connect = on_connect
    client.on_connect_fail = on_connect_fail
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.username_pw_set(target.broker.username, target.broker.password)
    # Connect on the loop thread, so a DNS lookup or handshake that hangs
    # is covered by the timeout too
    client.connect_async(target.broker.host, target.broker.port)

    deadline = time.monotonic() + MQTT_TIMEOUT_SECONDS
    client.loop_start()
    try:
        while answer is None and time.monotonic() < deadline:
            time.sleep(0.1)
    finally:
        closing = True
        try:
            client.disconnect()
        except Exception:
            pass
        # loop_stop() joins paho's loop thread with no timeout, and a DNS
        # lookup on that thread can hang. Stop it from a side thread and
        # wait only briefly: the loop thread is a daemon
        stopper = threading.Thread(target=client.loop_stop, daemon=True)
        stopper.start()
        stopper.join(MQTT_STOP_GRACE_SECONDS)
        if stopper.is_alive():
            logging.warning('Anycubic MQTT loop still busy (DNS?), left to finish in the background')

    return answer or OtaAnswer(error='Timed out waiting for Anycubic OTA response')
