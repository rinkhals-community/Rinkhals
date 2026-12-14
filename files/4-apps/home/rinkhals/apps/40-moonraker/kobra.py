import os
import uuid
import json
import re
import time
import asyncio
import socket
import logging
import subprocess
import shlex
import ast
import random
import paho.mqtt.client as paho

from ..utils import Sentinel
from .power import PowerDevice
from ..common import WebRequest

from typing import (
    TYPE_CHECKING,
    Any,
    Union,
    Optional,
    Dict,
    List,
    TypeVar,
    Mapping,
    Callable,
    Coroutine
)
FlexCallback = Callable[..., Optional[Coroutine]]


def shell(command, log_result: bool = False):
    """Execute shell command. Set log_result=True for debugging only."""
    result = subprocess.check_output(['sh', '-c', command])
    result = result.decode('utf-8').strip()
    if log_result:
        logging.info(f'Shell "{command}" => "{result}"')
    return result


def _read_env_from_tools() -> dict:
    """
    Read environment variables by sourcing tools.sh directly.
    More efficient than spawning a Python subprocess.
    """
    try:
        # Source tools.sh and print only the vars we need
        cmd = '. /useremain/rinkhals/.current/tools.sh && echo "$KOBRA_MODEL_ID|$KOBRA_MODEL_CODE|$KOBRA_VERSION|$KOBRA_DEVICE_ID"'
        result = subprocess.check_output(['sh', '-c', cmd], stderr=subprocess.DEVNULL)
        parts = result.decode('utf-8').strip().split('|')
        if len(parts) == 4:
            return {
                'KOBRA_MODEL_ID': parts[0],
                'KOBRA_MODEL_CODE': parts[1],
                'KOBRA_VERSION': parts[2],
                'KOBRA_DEVICE_ID': parts[3]
            }
    except:
        pass
    return {}


def _find_pid_by_name(process_name: str) -> int:
    """
    Find PID by process name using /proc instead of subprocess.
    Much more efficient than 'ps | grep'.
    """
    try:
        for pid_dir in os.listdir('/proc'):
            if not pid_dir.isdigit():
                continue
            try:
                cmdline_path = f'/proc/{pid_dir}/cmdline'
                with open(cmdline_path, 'r') as f:
                    cmdline = f.read()
                if process_name in cmdline:
                    return int(pid_dir)
            except (IOError, OSError):
                continue
    except:
        pass
    return None


STOCK_PRINTER_CFG = "/userdata/app/gk/printer.cfg"


def read_led_gpio(path=STOCK_PRINTER_CFG):
    """Linux GPIO number of the printer's light, from [led_pin] in the stock config.

    The light hangs off the Linux board, not the MCU. Returns None when the
    config has no such section.
    """
    try:
        with open(path, 'r') as f:
            in_section = False
            for line in f:
                line = line.split('#', 1)[0].strip()
                if line.startswith('['):
                    in_section = line == '[led_pin]'
                elif in_section:
                    match = re.match(r'gpio\s*[:=]\s*(\d+)$', line)
                    if match:
                        return int(match.group(1))
    except OSError:
        pass
    return None


def led_power_command(state, gpio):
    """Shell command that switches the printer's light on (1) or off (0).

    GoKlipper switches it through its led/set_led request. Nothing else
    answers that request, so when gklib isn't running (Vanilla Klipper,
    Tunneled Klipper) the Moonraker light device did nothing. In that case
    drive the GPIO from the stock config directly.
    """
    gklib = ("printf '{\"method\":\"led/set_led\",\"params\":{\"S\":%d},\"id\":37}\x03'"
             " | socat -t0 -,ignoreeof UNIX-CONNECT:/tmp/unix_uds1,escape=0x03" % state)
    if gpio is None:
        return gklib
    pin = f'/sys/class/gpio/gpio{gpio}'
    return (f"if ps | grep -q '[.]/gklib'; then {gklib}; "
            f"else [ -d {pin} ] || {{ echo {gpio} > /sys/class/gpio/export; echo out > {pin}/direction; }}; "
            f"echo {state} > {pin}/value; fi")


PRINTER_MUTABLE_CFG = "/userdata/app/gk/printer_data/config/printer_mutable.cfg"
BED_MESH_PROFILE_ALIASES = ('bed_mesh default', 'bed_mesh "default"')


def read_saved_bed_mesh(path=PRINTER_MUTABLE_CFG):
    """Return (bed_mesh status, 'bed_mesh default' status) for the mesh saved
    in printer_mutable.cfg, or ({}, {}) when there is none."""
    if not os.path.isfile(path):
        return {}, {}
    with open(path, 'r') as f:
        config = json.load(f)
    mesh = config.get('bed_mesh default')
    if mesh is None:
        return {}, {}
    points = json.loads("[[" + mesh.get('points').replace("\n", "], [") + "]]")
    bed_mesh = {
        "profile_name": "default",
        "mesh_min": (float(mesh.get("min_x")), float(mesh.get("min_y"))),
        "mesh_max": (float(mesh.get("max_x")), float(mesh.get("max_y"))),
        "probed_matrix": points,
        "mesh_matrix": points
    }
    profile = {
        "points": points,
        "mesh_params": {
            "min_x": float(mesh["min_x"]),
            "max_x": float(mesh["max_x"]),
            "min_y": float(mesh["min_y"]),
            "max_y": float(mesh["max_y"]),
            "x_count": int(mesh["x_count"]),
            "y_count": int(mesh["y_count"]),
            "mesh_x_pps": int(mesh["mesh_x_pps"]),
            "mesh_y_pps": int(mesh["mesh_y_pps"]),
            "tension": float(mesh["tension"]),
            "algo": mesh["algo"]
        }
    }
    return bed_mesh, profile


_BED_MESH_PROFILE_QUOTED = re.compile(r'\b(LOAD|SAVE|REMOVE)=(["\'])([^\s"\']+)\2', re.IGNORECASE)


def normalize_bed_mesh_profile_script(script):
    """Remove quotes around BED_MESH_PROFILE LOAD/SAVE/REMOVE names.

    Mainsail and Fluidd send BED_MESH_PROFILE LOAD="name". Klipper strips the
    quotes, but GoKlipper takes the value literally, looks for a profile named
    "name" including the quotes, finds none and silently does nothing.
    Verified on a KS1 (fw 2.7.2.7): LOAD="adaptive" is ignored, LOAD=adaptive
    loads the profile. Names containing whitespace are left untouched.
    """
    if not script or not script.strip().upper().startswith('BED_MESH_PROFILE'):
        return script
    return _BED_MESH_PROFILE_QUOTED.sub(lambda m: f'{m.group(1)}={m.group(3)}', script)


def is_live_bed_mesh(status):
    """True when gklib's own bed_mesh status holds a probed mesh.

    GoKlipper keeps a Klipper-style bed_mesh status (profile_name, mesh_min,
    mesh_max, probed_matrix, mesh_matrix, profiles), rebuilt by
    BedMesh.Set_mesh -> Update_status whenever a mesh is calibrated, loaded or
    cleared (KS1 fw 2.7.2.7: Update_status 0x4c5ee0, Get_status 0x4c5ed0).
    Adaptive meshes (BED_MESH_CALIBRATE ADAPTIVE=1) are never written to
    printer_mutable.cfg, so this is the only place they show up.
    """
    if not isinstance(status, dict):
        return False
    matrix = status.get('probed_matrix')
    if not isinstance(matrix, (list, tuple)) or not matrix:
        return False
    if not all(isinstance(row, (list, tuple)) and row for row in matrix):
        return False
    return status.get('mesh_min') is not None and status.get('mesh_max') is not None


# Model and firmware combinations where querying gklib's own bed_mesh object
# has been verified on a printer. GoKlipper can panic on objects it does not
# support (KS1M crashes on motion_report rather than returning an error), so
# every other combination keeps answering bed_mesh from printer_mutable.cfg.
# Add entries one at a time once confirmed on that model and firmware.
LIVE_BED_MESH_VERIFIED = (
    ('KS1', '2.7.2.7'),
)


# Happy Hare settings macro Mainsail's Tool Mapping dialog reads with no
# fallback (#239). Listed and kept away from GoKlipper here; mmu_ace.py fills it
# in under the same name (tests check both match).
MMU_SOFTWARE_VARS_OBJECT = "gcode_macro _MMU_SOFTWARE_VARS"


class Kobra:
    # Environment
    KOBRA_MODEL_ID = None
    KOBRA_MODEL_CODE = None
    KOBRA_VERSION = None
    KOBRA_DEVICE_ID = None
    MQTT_USERNAME = None
    MQTT_PASSWORD = None

    # MQTT states
    mqtt_print_report = False
    mqtt_print_error = None
    mqtt_print_error_code = None

    # Cache
    _goklipper_next_check = 0
    _goklipper_pid = None
    _remote_mode_next_check = 0
    _remote_mode = None
    _total_layer = 0
    _states_cache = []
    _last_sdcard_progress = 0.0
    _end_of_print_hold_task = None
    END_OF_PRINT_HOLD_TIMEOUT = 90  # seconds, safety margin. End routine takes ~25 s on the S1, not measured on other printers
    _exclude_object_current_file = None
    _exclude_object_objects = None
    _exclude_object_force_end_task = None
    _exclude_object_last_force_end_key = None
    EXCLUDE_OBJECT_SCAN_MAX_LINES = 50000  # backstop for slicers with no layer markers. Headers seen are under 300 lines, plus thumbnails

    # GCode handlers
    gcode_handlers: dict[str, FlexCallback] = {}
    status_patchers: List[Callable[..., dict]] = []
    print_data_patchers: List[Callable[[dict], dict]] = []

    def __init__(self, config):
        self.server = config.get_server()
        self.power = self.server.load_component(self.server.config, 'power')

        # Extract environment values from the printer
        # Optimized: Use direct shell echo instead of spawning Python subprocess
        try:
            environment = _read_env_from_tools()

            self.KOBRA_MODEL_ID = environment.get('KOBRA_MODEL_ID')
            self.KOBRA_MODEL_CODE = environment.get('KOBRA_MODEL_CODE')
            self.KOBRA_VERSION = environment.get('KOBRA_VERSION')
            self.KOBRA_DEVICE_ID = environment.get('KOBRA_DEVICE_ID')
            
            def load_tool_function(function_name):
                def tool_function(*args):
                    return shell(f'. /useremain/rinkhals/.current/tools.sh && {function_name} ' + ' '.join([ str(a) for a in args ]))
                return tool_function
            
            self.get_app_property = load_tool_function('get_app_property')
        except:
            pass

        if os.path.isfile('/userdata/app/gk/config/device_account.json'):
            with open('/userdata/app/gk/config/device_account.json', 'r') as f:
                json_data = f.read()
                data = json.loads(json_data)
                self.MQTT_USERNAME = data['username']
                self.MQTT_PASSWORD = data['password']
        
        # Monkey patch Moonraker for Kobra
        logging.info('Starting Kobra patching...')

        self.patch_status_updates()
        self.patch_gcode_handler()
        self.patch_network_interfaces()
        self.patch_machine_power_actions()
        self.patch_spoolman()
        self.patch_simplyprint()
        self.patch_mqtt_print()
        self.patch_exclude_object()
        self.patch_bed_mesh()
        self.patch_objects_list()
        self.patch_mainsail()
        self.patch_ks1m_motion_report()
        self.patch_k2p_bug()
        self.patch_klipper_restart()
        self.patch_ace_flush_control()
        # Must stay last: it has to wrap every other request patch so it sees
        # the client's objects before any of them edit the request.
        self.patch_requested_objects()

        logging.info('Completed Kobra patching! Yay!')

        # Trigger LAN mode warning if needed
        self.get_remote_mode()

    async def component_init(self):
        led_gpio = read_led_gpio()

        if self.KOBRA_MODEL_CODE in ('K3', 'K3M', 'K3V2'):
            # Add camera and head lights power devices for K3, K3 Max and K3 V2
            config = self.server.config.read_supplemental_dict({
                'power camera_light': {
                    'type': 'shell',
                    'power_on_command': "v4l2-ctl -d /dev/video10 -c gain=1 2>/dev/null || printf '{\"method\":\"Led/SetCameraLed\",\"params\":{\"enable\":1},\"id\":37}\x03' | socat -t0 -,ignoreeof UNIX-CONNECT:/tmp/unix_uds1,escape=0x03",
                    'power_off_command': "v4l2-ctl -d /dev/video10 -c gain=0 2>/dev/null || printf '{\"method\":\"Led/SetCameraLed\",\"params\":{\"enable\":0},\"id\":37}\x03' | socat -t0 -,ignoreeof UNIX-CONNECT:/tmp/unix_uds1,escape=0x03",
                    'get_state_command': "v4l2-ctl -d /dev/video10 -C gain | awk '{print $2}'",
                    'default_state': 'on'
                },
                'power head_light': {
                    'type': 'shell',
                    'power_on_command': led_power_command(1, led_gpio),
                    'power_off_command': led_power_command(0, led_gpio),
                    'default_state': 'on'
                }
            })

            await self.power.add_device('camera_light', ShellPowerDevice(config.getsection('power camera_light')))
            await self.power.add_device('head_light', ShellPowerDevice(config.getsection('power head_light')))

        elif self.KOBRA_MODEL_CODE == 'KS1' or self.KOBRA_MODEL_CODE == 'KS1M':
            # Add camera and head lights power devices
            config = self.server.config.read_supplemental_dict({
                'power chamber_light': {
                    'type': 'shell',
                    'power_on_command': led_power_command(1, led_gpio),
                    'power_off_command': led_power_command(0, led_gpio),
                    'default_state': 'on'
                }
            })

            await self.power.add_device('chamber_light', ShellPowerDevice(config.getsection('power chamber_light')))


    def live_bed_mesh_supported(self):
        return (self.KOBRA_MODEL_CODE, self.KOBRA_VERSION) in LIVE_BED_MESH_VERIFIED

    def is_goklipper_running(self):
        if time.time() < self._goklipper_next_check:
            return self._goklipper_pid is not None

        if self._goklipper_pid is not None:
            try:
                os.kill(self._goklipper_pid, 0)
            except:
                logging.info(f'[Kobra] GoKlipper (PID: {self._goklipper_pid}) died')
                self._goklipper_pid = None

        if not self._goklipper_pid:
            # Optimized: Use /proc directly instead of subprocess 'ps | grep'
            self._goklipper_pid = _find_pid_by_name('gklib')
            if self._goklipper_pid:
                logging.info(f'[Kobra] Found GoKlipper process (PID: {self._goklipper_pid})')

        self._goklipper_next_check = time.time() + 5
        return self._goklipper_pid is not None

    def get_remote_mode(self):
        if time.time() < self._remote_mode_next_check:
            return self._remote_mode

        if os.path.isfile('/useremain/dev/remote_ctrl_mode'):
            with open('/useremain/dev/remote_ctrl_mode', 'r') as f:
                remote_mode = f.read().strip()
            if remote_mode != self._remote_mode:
                # Log the mode we just read, not the one we are replacing - logging
                # the old value made debug bundles report the wrong mode (e.g. "cloud"
                # while /useremain/dev/remote_ctrl_mode said "lan"), which sends issue
                # triage down the wrong print path.
                logging.info(f'[Kobra] Remote control mode is: {remote_mode}')
                if remote_mode != 'lan':
                    self.server.add_warning(f'Your Kobra printer is not in LAN mode, prints won\'t be shown on the printer screen', warn_id='kobra_lan_mode')
                else:
                    self.server.remove_warning('kobra_lan_mode')
            self._remote_mode = remote_mode

        self._remote_mode_next_check = time.time() + 5
        return self._remote_mode

    def is_using_mqtt(self):
        if not self.KOBRA_MODEL_ID or not self.KOBRA_DEVICE_ID or not self.MQTT_USERNAME or not self.MQTT_PASSWORD:
            return False
        return self.get_remote_mode() == 'lan'

    def mqtt_print_file(self, file):
        logging.info(f'Trying to print {file} using MQTT...')

        auto_leveling = self.get_app_property('40-moonraker', 'mqtt_print_auto_leveling').lower() == 'true'
        vibration_compensation = self.get_app_property('40-moonraker', 'mqtt_print_vibration_compensation').lower() == 'true'
        flow_calibration = self.get_app_property('40-moonraker', 'mqtt_print_flow_calibration').lower() == 'true'

        max_attempts = 2
        
        # payload = f"""{{
        #     "type": "print",
        #     "action": "start",
        #     "msgid": "{uuid.uuid4()}",
        #     "timestamp": {round(time.time() * 1000)},
        #     "data": {{
        #         "taskid": "-1",
        #         "filename": "{file}",
        #         "filetype": 1,
        #         "task_settings": {{
        #             "auto_leveling": {'1' if auto_leveling else '0'},
        #             "vibration_compensation": {'1' if vibration_compensation else '0'},
        #             "flow_calibration": {'1' if flow_calibration else '0'}
        #         }}
        #     }}
        # }}"""

        for attempt in range(1, max_attempts + 1):
            print_request = {
                'type': 'print',
                'action': 'start',
                'msgid': str(uuid.uuid4()),
                'timestamp': int(time.time() * 1000),
                'data': {
                    'filename': file,
                    'filepath': '/',
                    'taskid': str(random.randint(0, 1000000)),
                    'task_mode': 1,
                    'filetype': 1,
                    'task_settings': {
                        'auto_leveling': 1 if auto_leveling else 0,
                        'vibration_compensation': 1 if vibration_compensation else 0,
                        'flow_calibration': 1 if flow_calibration else 0
                    }
                }
            }

            print_data = print_request["data"]

            for patcher in self.print_data_patchers:
                print_data = patcher(print_data)

            print_request["data"] = print_data

            logging.info(f'[Kobra] print data : {json.dumps(print_data)}')

            payload = json.dumps(print_request)

            self.mqtt_print_report = False
            self.mqtt_print_error = None
            self.mqtt_print_error_code = None

            def mqtt_on_connect(client, userdata, flags, reason_code, properties):
                client.subscribe(f'anycubic/anycubicCloud/v1/printer/public/{self.KOBRA_MODEL_ID}/{self.KOBRA_DEVICE_ID}/print/report')
                client.publish(f'anycubic/anycubicCloud/v1/slicer/printer/{self.KOBRA_MODEL_ID}/{self.KOBRA_DEVICE_ID}/print', payload=payload, qos=1)

            def mqtt_on_message(client, userdata, msg):
                logging.debug(f'Received MQTT print report: {str(msg.payload)}')

                payload = json.loads(msg.payload)
                state = str(payload['state'])
                logging.info(f'Received MQTT print state: {state}')

                if state == 'failed' or state == 'stoped': # not 'heating', not 'printing', not 'leveling'
                    code = payload.get('code')
                    try:
                        code = int(code)
                    except:
                        pass

                    self.mqtt_print_error_code = code
                    if code and code == 10107:
                        message = 'Filament broken. Please load new filament. (code 10107)'
                    else:
                        message = str(payload['msg']) + (f' (code {code})' if code else '')
                    self.mqtt_print_error = message

                self.mqtt_print_report = True

            client = paho.Client(protocol = paho.MQTTv5)
            client.on_connect = mqtt_on_connect
            client.on_message = mqtt_on_message

            client.username_pw_set(self.MQTT_USERNAME, self.MQTT_PASSWORD)
            client.connect('127.0.0.1', 2883)

            timeout = time.time() + 30
            while not self.mqtt_print_report:
                if time.time() > timeout:
                    self.mqtt_print_error = f'Timeout while trying to print {file}'
                    break
                client.loop(timeout = 0.25)

            client.disconnect()

            if self.mqtt_print_error and self.mqtt_print_error_code == 10101 and attempt < max_attempts:
                logging.warning('[Kobra] Print start rejected with code 10101 (task still active). Retrying once...')
                time.sleep(1.5)
                continue

            if self.mqtt_print_error:
                message = f'Error while trying to print: {str(self.mqtt_print_error)}'
                logging.error(message)
                raise self.server.error(message)

            return

    def mqtt_stop_print(self):
        logging.info('Trying to cancel current print using MQTT...')

        payload = json.dumps({
            'type': 'print',
            'action': 'stop',
            'msgid': str(uuid.uuid4()),
            'timestamp': int(time.time() * 1000),
            'data': {
                'taskid': '-1'
            }
        })

        mqtt_publish_done = False

        def mqtt_on_connect(client, userdata, flags, reason_code, properties):
            nonlocal mqtt_publish_done
            client.publish(
                f'anycubic/anycubicCloud/v1/slicer/printer/{self.KOBRA_MODEL_ID}/{self.KOBRA_DEVICE_ID}/print',
                payload=payload,
                qos=1
            )
            mqtt_publish_done = True

        client = paho.Client(protocol = paho.MQTTv5)
        client.on_connect = mqtt_on_connect

        client.username_pw_set(self.MQTT_USERNAME, self.MQTT_PASSWORD)
        client.connect('127.0.0.1', 2883)

        timeout = time.time() + 5
        while not mqtt_publish_done:
            if time.time() > timeout:
                break
            client.loop(timeout = 0.25)

        client.disconnect()

        if not mqtt_publish_done:
            raise self.server.error('Timeout while trying to cancel print over MQTT')

    def _set_exclude_object_file(self, file_path: Optional[str]):
        if not file_path:
            return

        prefix = '/useremain/app/gk/gcodes/'
        if file_path.startswith(prefix):
            file_path = file_path.replace(prefix, '', 1)
        elif file_path == prefix.rstrip('/'):
            # GoKlipper sends the directory without the trailing slash
            file_path = ''

        # After a print, virtual_sdcard.file_path can be just the gcodes directory
        # while print_stats.filename still names the file. Switching to '' and back
        # threw away the cached objects and re-read the file on every Mainsail
        # reconnect (#111)
        if not file_path:
            return

        if file_path != self._exclude_object_current_file:
            logging.info(f'[Kobra] Tracking exclude_object file: {file_path}')
            self._exclude_object_current_file = file_path
            self._exclude_object_objects = None

    def _get_exclude_object_objects(self, source_info: Optional[dict] = None) -> List[dict]:
        if self._exclude_object_objects is not None:
            return self._exclude_object_objects

        objects: List[dict] = []
        file_path = self._exclude_object_current_file

        if file_path:
            absolute_path = os.path.join('/userdata/app/gk/printer_data/gcodes', file_path.lstrip('/'))
            if os.path.isfile(absolute_path):
                try:
                    # Slicers write the definitions in the header, before the first
                    # layer. Stop there: this runs on Moonraker's event loop, and
                    # reading a whole unlabeled 15h file blocked it for ~20s (#111)
                    with open(absolute_path, 'r', encoding='utf-8', errors='replace') as f:
                        for line_number, line in enumerate(f):
                            if line_number >= self.EXCLUDE_OBJECT_SCAN_MAX_LINES:
                                break

                            line = line.strip()
                            if not line:
                                continue

                            if line.startswith(('EXCLUDE_OBJECT_START', ';LAYER_CHANGE', ';LAYER:')):
                                break

                            if not line.startswith('EXCLUDE_OBJECT_DEFINE '):
                                continue

                            name_match = re.search(r'NAME=("[^"]+"|\S+)', line)
                            if not name_match:
                                continue

                            name = name_match.group(1)
                            if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
                                name = name[1:-1]

                            obj = { 'name': name }

                            center_match = re.search(r'CENTER=([0-9.+\-]+(?:,[0-9.+\-]+)+)', line)
                            if center_match:
                                try:
                                    obj['center'] = [float(v) for v in center_match.group(1).split(',')]
                                except:
                                    pass

                            polygon_match = re.search(r'POLYGON=(\[\[.*\]\])', line)
                            if polygon_match:
                                try:
                                    obj['polygon'] = json.loads(polygon_match.group(1))
                                except:
                                    pass

                            objects.append(obj)
                except:
                    logging.exception(f'[Kobra] Failed to parse exclude_object definitions from {absolute_path}')

        if not objects and source_info and isinstance(source_info, dict):
            models = source_info.get('models')
            if isinstance(models, list):
                for model in models:
                    if isinstance(model, dict) and model.get('name'):
                        objects.append({ 'name': str(model['name']) })

        if objects:
            logging.info(f'[Kobra] Injected {len(objects)} exclude_object definitions')

        self._exclude_object_objects = objects
        return objects

    def _normalize_exclude_object_name(self, name: str, objects: Optional[List[dict]] = None) -> str:
        if not name:
            return name

        if objects is None:
            objects = self._get_exclude_object_objects()

        object_names = {
            str(obj.get('name')).lower(): str(obj.get('name'))
            for obj in objects
            if isinstance(obj, dict) and obj.get('name')
        }

        return object_names.get(name.lower(), name)

    def _normalize_exclude_object_script(self, script: str) -> str:
        if not script:
            return script

        script_stripped = script.strip()
        if not script_stripped.upper().startswith('EXCLUDE_OBJECT'):
            return script

        name_match = re.search(r'NAME=("[^"]+"|\S+)', script_stripped, re.IGNORECASE)
        if not name_match:
            return script

        name_raw = name_match.group(1)
        name = name_raw[1:-1] if len(name_raw) >= 2 and name_raw[0] == '"' and name_raw[-1] == '"' else name_raw

        normalized = self._normalize_exclude_object_name(name)
        if normalized == name:
            return script

        replacement = f'NAME={normalized}'
        script_new = re.sub(r'NAME=("[^"]+"|\S+)', replacement, script_stripped, count=1, flags=re.IGNORECASE)
        logging.info(f'[Kobra] Normalized EXCLUDE_OBJECT name: {name} -> {normalized}')
        return script_new

    def _normalize_print_file_script(self, script: str) -> str:
        if not script:
            return script

        script_stripped = script.strip()
        if not script_stripped.upper().startswith('SDCARD_PRINT_FILE'):
            return script

        # SDCARD_PRINT_FILE only takes FILENAME, so capture the rest of the
        # line as the value (filenames may contain spaces).
        match = re.match(r'(SDCARD_PRINT_FILE)\s+FILENAME=(.*)$', script_stripped, re.IGNORECASE | re.DOTALL)
        if not match:
            return script

        cmd = match.group(1)
        value = match.group(2).strip()

        # Strip any number of balanced surrounding double-quote pairs. Some
        # slicers (seen with OrcaSlicer 2.4.2) send the filename already
        # wrapped in quotes, which Moonraker then wraps again, so GoKlipper
        # receives FILENAME=""name"" and reads the leading "" as an empty
        # value ("missing FILENAME"). A genuine escaped quote inside the name
        # is left alone because the backslash breaks the pair test.
        normalized = value
        while len(normalized) >= 2 and normalized[0] == '"' and normalized[-1] == '"':
            normalized = normalized[1:-1]

        if normalized == value:
            return script

        script_new = f'{cmd} FILENAME="{normalized}"'
        logging.info(f'[Kobra] Normalized SDCARD_PRINT_FILE filename quoting: {value} -> {normalized}')
        return script_new

    def _normalize_exclude_object_status(self, exclude_status: dict, objects: List[dict]):
        if not isinstance(exclude_status, dict):
            return

        object_names = {
            str(obj.get('name')).lower(): str(obj.get('name'))
            for obj in objects
            if isinstance(obj, dict) and obj.get('name')
        }

        current_object = exclude_status.get('current_object')
        if isinstance(current_object, str) and current_object:
            exclude_status['current_object'] = object_names.get(current_object.lower(), current_object)

        excluded_objects = exclude_status.get('excluded_objects')
        if isinstance(excluded_objects, list):
            normalized = []
            seen = set()
            for name in excluded_objects:
                if not isinstance(name, str):
                    continue
                canonical = object_names.get(name.lower(), name)
                if canonical in seen:
                    continue
                seen.add(canonical)
                normalized.append(canonical)
            exclude_status['excluded_objects'] = normalized

    def _exclude_object_socket_request(self, method: str, params: Optional[dict] = None) -> Optional[dict]:
        if params is None:
            params = {}

        request_id = random.randint(1, 1000000)
        payload = {
            'method': method,
            'params': params,
            'id': request_id
        }

        sock = None
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(1.0)
            sock.connect('/tmp/unix_uds1')
            sock.sendall((json.dumps(payload) + '\x03').encode('utf-8'))

            chunks: List[bytes] = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
                if b'\x03' in data:
                    break

            if not chunks:
                return None

            raw = b''.join(chunks).split(b'\x03', 1)[0].decode('utf-8', errors='replace')
            response = json.loads(raw)
            if isinstance(response, dict) and response.get('id') == request_id:
                return response
        except Exception:
            logging.exception(f'[Kobra] Native exclude_object request failed: {method}')
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

        return None

    def _native_get_excluded_objects(self) -> List[str]:
        response = self._exclude_object_socket_request('exclude_object/get_objects', {})
        if not isinstance(response, dict):
            return []

        result = response.get('result')
        if not isinstance(result, dict):
            return []

        excluded = result.get('exclude_objects')
        if not isinstance(excluded, list):
            return []

        return [name for name in excluded if isinstance(name, str) and name]

    def _native_set_excluded_objects(self, excluded_objects: List[str]) -> bool:
        sanitized: List[str] = []
        seen = set()
        for name in excluded_objects:
            if not isinstance(name, str):
                continue
            name = name.strip()
            if not name or name in seen:
                continue
            seen.add(name)
            sanitized.append(name)

        response = self._exclude_object_socket_request(
            'exclude_object/set_objects',
            { 'exclude_objects': sanitized }
        )

        return isinstance(response, dict) and 'result' in response

    async def _force_end_excluded_object(self, object_name: str, trigger_key: tuple):
        try:
            klippy_apis = self.server.lookup_component('klippy_apis')

            try:
                await klippy_apis.run_gcode('EXCLUDE_OBJECT_END_NO_OBJ')
                logging.warning(f'[Kobra] Forced end of excluded object segment: {object_name}')
            except Exception:
                logging.exception(f'[Kobra] Failed EXCLUDE_OBJECT_END_NO_OBJ for excluded object: {object_name}')
        finally:
            if self._exclude_object_last_force_end_key != trigger_key:
                self._exclude_object_last_force_end_key = trigger_key
            self._exclude_object_force_end_task = None

    def _cancel_end_of_print_hold(self):
        task = self._end_of_print_hold_task
        self._end_of_print_hold_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _end_of_print_hold_timeout(self):
        await asyncio.sleep(self.END_OF_PRINT_HOLD_TIMEOUT)
        self._release_end_of_print_hold()

    def _release_end_of_print_hold(self):
        self._end_of_print_hold_task = None
        if getattr(self, '_last_tracked_state', None) != 'printing':
            return
        logging.warning('[Kobra] GoKlipper did not report complete after the file was fully consumed, reporting complete now')
        self._last_tracked_state = 'complete'
        klippy_conn = self.server.lookup_component("klippy_connection", None)
        if klippy_conn:
            klippy_conn._process_status_update(time.time(), {'print_stats': {'state': 'complete'}})

    def _maybe_force_end_excluded_object(self, status: dict):
        if not isinstance(status, dict):
            return

        exclude_status = status.get('exclude_object')
        if not isinstance(exclude_status, dict):
            return

        current_object = exclude_status.get('current_object')
        excluded_objects = exclude_status.get('excluded_objects')

        if not isinstance(current_object, str) or not current_object:
            return

        if not isinstance(excluded_objects, list) or current_object not in excluded_objects:
            return

        print_stats = status.get('print_stats')
        if not isinstance(print_stats, dict) or str(print_stats.get('state', '')).lower() != 'printing':
            return

        layer = None
        info = print_stats.get('info')
        if isinstance(info, dict):
            layer = info.get('current_layer')

        file_path = self._exclude_object_current_file or print_stats.get('filename')
        trigger_key = (file_path, layer, current_object)

        if self._exclude_object_last_force_end_key == trigger_key:
            return

        if self._exclude_object_force_end_task is not None and not self._exclude_object_force_end_task.done():
            return

        logging.warning(f'[Kobra] Excluded object still active, forcing segment end: {current_object} (layer={layer})')
        self._exclude_object_force_end_task = self.server.get_event_loop().create_task(
            self._force_end_excluded_object(current_object, trigger_key)
        )


    def patch_status(self, status, is_subscription_update=False, requested=None):
        if self.is_goklipper_running():
            # Remember last reported file progress (#184)
            sdcard_status = status.get('virtual_sdcard')
            if isinstance(sdcard_status, dict):
                progress = sdcard_status.get('progress')
                if isinstance(progress, (int, float)):
                    self._last_sdcard_progress = progress
                    if progress < 1.0:
                        self._cancel_end_of_print_hold()

            if 'print_stats' in status:
                if 'state' in status['print_stats']: 
                    # Convert Kobra state
                    state = status['print_stats']['state']
                    # Every status update carries the state; log only changes (#304)
                    if state != getattr(self, '_last_logged_kobra_state', None):
                        self._last_logged_kobra_state = state
                        logging.info(f'[Kobra] Converted Kobra state {state}')

                    if state.lower() == 'heating':
                        state = 'printing'
                    if state.lower() == 'leveling':
                        state = 'printing'
                    if state.lower() == 'resonance':
                        state = 'printing'
                    if state.lower() == 'onpause':
                        state = 'paused'
                    if state.lower() in ['complete', 'completed', 'print_complete', 'finished', 'finish', 'done']:
                        state = 'complete'

                    # GoKlipper left standby on its own (complete, cancelled, error...): the hold is over.
                    # Excludes "printing" because a second patch_status pass sees the rewritten state
                    if state.lower() not in ('standby', 'printing'):
                        self._cancel_end_of_print_hold()

                    # Recognize as new print when the printer moves to printing from anything other than "printing" or "paused"
                    # and forget progress of the previous print
                    previous_print_state = getattr(self, '_last_tracked_state', None)
                    if state.lower() == 'printing' and previous_print_state not in ('printing', 'paused'):
                        self._last_sdcard_progress = 0.0

                    # GoKlipper reports "standby" the moment the gcode file is fully consumed, while its end-of-print
                    # routine is still running. Moonraker history records any printing -> standby transition as cancelled
                    # and listeners act on complete immediately. So we need to keep reporting printing until GoKlipper sends its own complete (#184).
                    # A standby before the file is consumed is a cancel - we keep the short debounce for that (#445).
                    if state.lower() == 'standby' and getattr(self, '_last_tracked_state', None) == 'printing':
                        state = 'printing'

                        if self._last_sdcard_progress >= 1.0:
                            # Safety net in case GoKlipper never reports complete
                            if self._end_of_print_hold_task is None:
                                self._end_of_print_hold_task = self.server.get_event_loop().create_task(self._end_of_print_hold_timeout())
                        
                        async def _apply_delayed_standby():
                            import asyncio
                            await asyncio.sleep(2.5)
                            if getattr(self, '_last_tracked_state', None) == 'printing':
                                setattr(self, '_last_tracked_state', 'standby')
                                import time
                                klippy_conn = self.server.lookup_component("klippy_connection", None)
                                if klippy_conn:
                                    klippy_conn._process_status_update(time.time(), {'print_stats': {'state': 'standby'}})

                        if self._last_sdcard_progress < 1.0 and (not getattr(self, '_delayed_standby_task', None) or getattr(self, '_delayed_standby_task').done()):
                            # Run the debouncer
                            setattr(self, '_delayed_standby_task', self.server.get_event_loop().create_task(_apply_delayed_standby()))

                    setattr(self, '_last_tracked_state', state)

                    # Ensures same string memory location for Moonraker job_state check (https://github.com/rinkhals-community/Rinkhals/issues/118#issuecomment-2980916709)
                    if state not in self._states_cache:
                        self._states_cache.append(state)
                    state = [ s for s in self._states_cache if s == state ][0]

                    status['print_stats']['state'] = state

                    # Inject in 'idle_timeout' for Fluidd
                    if 'idle_timeout' not in status:
                        status['idle_timeout'] = {}

                    status['idle_timeout']['state'] = state

                if 'filename' in status['print_stats']:
                    self._set_exclude_object_file(status['print_stats']['filename'])
                    # Remove path prefix from filename
                    status['print_stats']['filename'] = status['print_stats']['filename'].replace('/useremain/app/gk/gcodes/', '')

            if 'virtual_sdcard' in status:
                if 'total_layer' in status['virtual_sdcard']:
                    # Save layer count for later
                    self._total_layer = status['virtual_sdcard']['total_layer']
                
                if 'current_layer' in status['virtual_sdcard']:
                    current_layer = status['virtual_sdcard']['current_layer']

                    # Inject current and total layer count in 'info' for Mainsail / Fluidd
                    if 'print_stats' not in status:
                        status['print_stats'] = {}
                    if 'info' not in status['print_stats']:
                        status['print_stats']['info'] = {}

                    status['print_stats']['info']['current_layer'] = current_layer
                    status['print_stats']['info']['total_layer'] = self._total_layer
                
                if 'file_path' in status['virtual_sdcard']:
                    self._set_exclude_object_file(status['virtual_sdcard']['file_path'])
                    # Remove path prefix from file path
                    status['virtual_sdcard']['file_path'] = status['virtual_sdcard']['file_path'].replace('/useremain/app/gk/gcodes/', '')

                if 'exclude_object' in status:
                    objects = self._get_exclude_object_objects(status['virtual_sdcard'].get('source_info'))
                    if objects and ('objects' not in status['exclude_object'] or not status['exclude_object']['objects']):
                        status['exclude_object']['objects'] = objects
                    if objects:
                        self._normalize_exclude_object_status(status['exclude_object'], objects)

            elif 'exclude_object' in status:
                objects = self._get_exclude_object_objects()
                if objects and ('objects' not in status['exclude_object'] or not status['exclude_object']['objects']):
                    status['exclude_object']['objects'] = objects
                if objects:
                    self._normalize_exclude_object_status(status['exclude_object'], objects)

        for patcher in self.status_patchers:
            status = patcher(status, is_subscription_update, requested)

        if self.is_goklipper_running():
            self._maybe_force_end_excluded_object(status)

        return status

    # patcher(status: dict, is_subscription_update: bool, requested: Optional[set]) -> dict
    # requested is None when the caller cannot know what the client asked for
    # (add everything), or the set of requested object names (add only those).
    def register_status_patcher(self, patcher: Callable[..., dict]):
        self.status_patchers.append(patcher)

    def _heater_names_added_by_patchers(self) -> list:
        """Heater and sensor names our status patchers add to the heaters object
        (e.g. mmu_ace's heater_generic mmuN), for the objects/list response.

        The patchers run on an empty heaters object, so everything in it is
        theirs: names GoKlipper itself reports are never offered unverified
        (subscribing to an absent object can panic it). The printer's own
        heaters answer cannot be diffed, because patch_status_updates' wrapper
        has already patched it by the time objects/list sees it.
        """
        keys = ('available_heaters', 'available_sensors')
        status = {'heaters': {key: [] for key in keys}}
        for patcher in self.status_patchers:
            status = patcher(status, False, {'heaters'})
        heaters = status.get('heaters') if isinstance(status, dict) else None
        names = []
        for key in keys:
            listed = heaters.get(key) if isinstance(heaters, dict) else None
            for name in listed if isinstance(listed, list) else []:
                if name not in names:
                    names.append(name)
        return names

    def register_print_data_patcher(self, patcher: Callable[[dict], dict]):
        self.print_data_patchers.append(patcher)

    def patch_status_updates(self):
        from .klippy_apis import KlippyAPI
        from .klippy_connection import KlippyConnection, KlippyRequest

        logging.info('> Hooking status change...')

        def wrap__send_klippy_request(original__send_klippy_request):
            async def _send_klippy_request(me, method, params, default = Sentinel.MISSING, transport = None):
                result = await original__send_klippy_request(me, method, params, default, transport)
                if result and isinstance(result, dict) and 'status' in result:
                    # Patcher objects (mmu) are added by patch_requested_objects(),
                    # which is the only layer that knows what the caller asked for.
                    result['status'] = self.patch_status(result['status'], requested=())
                return result
            return _send_klippy_request

        def wrap_send_status(original_send_status):
            def send_status(me, status, eventtime):
                status = self.patch_status(status, is_subscription_update=True)
                return original_send_status(me, status, eventtime)
            return send_status

        logging.debug(f'  Before: {KlippyAPI._send_klippy_request}')
        setattr(KlippyAPI, '_send_klippy_request', wrap__send_klippy_request(KlippyAPI._send_klippy_request))
        logging.debug(f'  After: {KlippyAPI._send_klippy_request}')

        logging.debug(f'  Before: {KlippyAPI.send_status}')
        setattr(KlippyAPI, 'send_status', wrap_send_status(KlippyAPI.send_status))
        logging.debug(f'  After: {KlippyAPI.send_status}')

        # NOTE: ordering invariant for MMU status diffing (MmuAcePatcher.patch_status).
        # patch_status() runs TWICE per GoKlipper status push: once here in
        # the outer wrapper below, before delegating to the original
        # handler, and again inside wrap_send_status's KlippyAPI.send_status
        # above, since KlippyAPI is the host Subscribable that
        # original__process_status_update fans the update out to for each
        # connected client.
        #
        # The call in the outer wrapper below MUST run BEFORE delegating to
        # original__process_status_update. That first call folds only the
        # changed MMU keys into the shared `status` dict AND syncs the diff
        # cache, so every subsequent send_status() call for each fanned-out
        # subscriber sees an up-to-date cache (and correctly contributes no
        # further changes), while still handing every subscriber the same
        # already-patched `status` object. If this call were moved to run
        # only inside send_status, or moved to after delegating here, only
        # the first subscriber's send_status call would observe the diff
        # and sync the cache -- every other subscriber in the same fan-out
        # would silently receive a status frame with the MMU keys missing.
        #
        # A patcher whose objects change without GoKlipper pushing anything
        # (MmuAcePatcher._push_mmu_status) folds in its changed keys and syncs
        # the cache first, then calls
        # klippy_connection._process_status_update(eventtime, changed). This
        # wrapper patches again and adds nothing, so every subscriber gets the
        # same frame and that push keeps this invariant too.
        def wrap__process_status_update(original__process_status_update):
            def _process_status_update(me, eventtime, status):
                status = self.patch_status(status, is_subscription_update=True)
                return original__process_status_update(me, eventtime, status)
            return _process_status_update

        logging.debug(f'  Before: {KlippyConnection._process_status_update}')
        setattr(KlippyConnection, '_process_status_update', wrap__process_status_update(KlippyConnection._process_status_update))
        logging.debug(f'  After: {KlippyConnection._process_status_update}')

        klippy_connection = self.server.lookup_component("klippy_connection")
        klippy_connection.unregister_method('process_status_update')
        klippy_connection.register_remote_method('process_status_update', klippy_connection._process_status_update, need_klippy_reg=False)

        def wrap_set_result(original_set_result):
            def set_result(me, result):
                if isinstance(result, dict) and 'status' in result:
                    # See patch_requested_objects(): patcher objects are added there.
                    result['status'] = self.patch_status(result['status'], requested=())
                original_set_result(me, result)
            return set_result

        logging.debug(f'  Before: {KlippyRequest.set_result}')
        setattr(KlippyRequest, 'set_result', wrap_set_result(KlippyRequest.set_result))
        logging.debug(f'  After: {KlippyRequest.set_result}')
        
        def wrap_request(original_request):
            async def request(me, web_request: WebRequest) -> Any:
                rpc_method = web_request.get_endpoint()
                logging.debug(f'Wrap request method: {rpc_method}')
                result = await original_request(me, web_request)
                logging.debug(f'Wrap request method {rpc_method} result type: {type(result)}')
                if result and isinstance(result, dict):
                    logging.debug(f'Wrap request method {rpc_method} result: {json.dumps(result)}')
                if result and isinstance(result, dict) and 'status' in result:
                    # See patch_requested_objects(): patcher objects are added there.
                    result['status'] = self.patch_status(result['status'], requested=())
                    logging.debug(f'Wrap request method {rpc_method} result status: {json.dumps(result)}')
                return result
            return request

        logging.debug(f'  Before: {KlippyConnection.request}')
        setattr(KlippyConnection, 'request', wrap_request(KlippyConnection.request))
        logging.debug(f'  After: {KlippyConnection.request}')

    def patch_network_interfaces(self):
        from .machine import Machine

        async def _parse_network_interfaces(me, sequence: int, notify: bool = True):
            logging.debug('[Kobra] Skipping call')
            return

        logging.info('> Disable network interfaces parsing...')

        logging.debug(f'  Before: {Machine._parse_network_interfaces}')
        setattr(Machine, '_parse_network_interfaces', _parse_network_interfaces)
        logging.debug(f'  After: {Machine._parse_network_interfaces}')

    async def _run_native_machine_action(self, action: str):
        await asyncio.sleep(0.1)

        try:
            subprocess.Popen(
                ['sh', '-c', f'sync && /sbin/{action}'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            logging.exception(f'[Kobra] Failed to launch native host {action}')

    def _schedule_native_machine_action(self, action: str):
        logging.info(f'[Kobra] Scheduling native host {action}')
        self.server.get_event_loop().create_task(self._run_native_machine_action(action))

    def patch_machine_power_actions(self):
        from .machine import Machine

        logging.info('> Patching machine exec_sudo_command handling...')

        original_exec_sudo_command = Machine.exec_sudo_command

        async def wrap_exec_sudo_command(me, command: str, tries: int = 1, timeout=2.):
            if command in ("systemctl reboot", "reboot", "/sbin/reboot"):
                logging.info('[Kobra] Intercepting sudo command for reboot')
                self._schedule_native_machine_action("reboot")
                return ""
            elif command in ("systemctl poweroff", "systemctl halt", "poweroff", "halt", "/sbin/poweroff", "/sbin/halt"):
                logging.info('[Kobra] Intercepting sudo command for shutdown')
                self._schedule_native_machine_action("poweroff")
                return ""
            
            return await original_exec_sudo_command(me, command, tries, timeout)
            
        Machine.exec_sudo_command = wrap_exec_sudo_command
        logging.info('> Patched Machine.exec_sudo_command')

    def patch_spoolman(self):
        from .spoolman import SpoolManager

        def wrap_set_active_spool(original_set_active_spool):
            def set_active_spool(me, spool_id = None, SPOOL_ID = None):
                # Only substitute when the caller actually passed SPOOL_ID (the
                # SET_ACTIVE_SPOOL SPOOL_ID=n remote method this wrapper exists for).
                # set_active_spool(None) is a legitimate deactivate that Moonraker
                # itself issues when the active spool 404s; the previous
                # unconditional int(SPOOL_ID) turned that into a TypeError.
                if spool_id is None and SPOOL_ID is not None:
                    logging.info('[Kobra] Injected SPOOL_ID')
                    # Strip leading = in case macro passed SPOOL_ID with syntax S=5 vs S5
                    spool_id = int(str(SPOOL_ID).lstrip('='))
                return original_set_active_spool(me, spool_id)
            return set_active_spool

        logging.info('> Allowing SPOOL_ID parameter...')

        logging.debug(f'  Before: {SpoolManager.set_active_spool}')
        setattr(SpoolManager, 'set_active_spool', wrap_set_active_spool(SpoolManager.set_active_spool))
        logging.debug(f'  After: {SpoolManager.set_active_spool}')

    def patch_simplyprint(self):
        from ..server import Server

        def wrap_get_klippy_info(original_get_klippy_info):
            def get_klippy_info(me):
                result = original_get_klippy_info(me)
                if self.is_goklipper_running():
                    result['klipper_path'] = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))
                    result['config_file'] = '/userdata/app/gk/printer_data/config/printer.generated.cfg'
                    logging.info('[Kobra] Injected klipper_path and config_file')
                return result
            return get_klippy_info

        logging.info('> Fix Simplyprint crash...')

        logging.debug(f'  Before: {Server.get_klippy_info}')
        setattr(Server, 'get_klippy_info', wrap_get_klippy_info(Server.get_klippy_info))
        logging.debug(f'  After: {Server.get_klippy_info}')

    def register_gcode_handler(self, cmd, callback: FlexCallback):
        logging.info(f'> Registering gcode handler for {cmd}...')
        self.gcode_handlers[cmd.upper()] = callback

    def patch_requested_objects(self):
        """Answer objects/query with only the objects the client asked for.

        Several patches add objects to status responses: patch_status()
        injects idle_timeout whenever print_stats.state is present, and the MMU
        patcher merged mmu and mmu_machine into every query. Upstream Moonraker
        returns exactly what was requested. Some clients cannot cope with the
        extra data: BIQU Panda Breath silently ignores responses over roughly
        1.5 KB, so in Auto mode it never saw the bed target and never turned
        its heater on (issue #140). A 316 byte reply became 2765 bytes.

        This wrapper is installed after every other request patch, so it is the
        outermost layer and sees the client's object list before inner patches
        edit it (patch_bed_mesh, for example, deletes bed_mesh from the request
        before it reaches gklib and adds it back to the result).

        For objects/query and objects/subscribe it adds patcher objects (mmu)
        only if they were requested, which also keeps the MMU diff cache from
        advancing for clients that never asked for MMU. For objects/query it
        then drops anything that was not requested. Subscribe responses are
        already pruned by Moonraker itself, and are otherwise left as they were.
        """
        from .klippy_connection import KlippyConnection

        logging.info('> Patching object queries to return only requested objects...')

        def wrap_request(original_request):
            async def request(me, web_request: WebRequest) -> Any:
                rpc_method = web_request.get_endpoint()

                requested = None
                if rpc_method in ('objects/query', 'objects/subscribe'):
                    args = web_request.get_args()
                    objects = args.get('objects') if isinstance(args, dict) else None
                    if isinstance(objects, dict):
                        # Copy the names now; inner patches mutate this dict.
                        requested = set(objects.keys())

                result = await original_request(me, web_request)

                if (requested is not None and isinstance(result, dict) and
                        isinstance(result.get('status'), dict)):
                    status = result['status']
                    for patcher in self.status_patchers:
                        status = patcher(status, False, requested)
                    if rpc_method == 'objects/query':
                        status = {name: value for name, value in status.items() if name in requested}
                    result['status'] = status

                return result
            return request

        logging.debug(f'  Before: {KlippyConnection.request}')
        setattr(KlippyConnection, 'request', wrap_request(KlippyConnection.request))
        logging.debug(f'  After: {KlippyConnection.request}')

    def patch_gcode_handler(self):
        from .klippy_apis import KlippyAPI
        from .klippy_connection import KlippyConnection

        async def handle_gcode(me, script, delegate_run_gcode: Callable[[], Coroutine]):
            parts = [s.strip() for s in shlex.split(script.strip()) if s.strip()]
            logging.debug(f"hook on gcode received: {json.dumps(parts)}")

            # Split multi-command lines (e.g., "CMD1 ARG1=X CMD2 ARG2=Y")
            # Find indices where a part is a registered handler (indicates new command)
            handler_indices = [0]  # First part is always a command
            for i, part in enumerate(parts[1:], 1):
                if part in self.gcode_handlers and '=' not in part:
                    handler_indices.append(i)

            # If multiple commands detected, execute them sequentially
            if len(handler_indices) > 1:
                logging.debug(f"Multiple commands detected in one line: {handler_indices}")
                last_result = None
                for idx, start_idx in enumerate(handler_indices):
                    end_idx = handler_indices[idx + 1] if idx + 1 < len(handler_indices) else len(parts)
                    sub_parts = parts[start_idx:end_idx]
                    sub_script = ' '.join(sub_parts)
                    logging.debug(f"Executing sub-command: {sub_script}")
                    last_result = await handle_gcode(me, sub_script, delegate_run_gcode)
                return last_result

            cmd = parts[0]

            logging.debug(f"hook on gcode cmd: {cmd}")
            handlers = self.gcode_handlers.keys()
            # join handlers
            handlers = ', '.join(handlers)
            logging.debug(f"hook on gcode handlers: {handlers}")

            if cmd in self.gcode_handlers:
                logging.debug(f"hook on gcode cmd found: {cmd}")
                args = {}
                for part in parts[1:]:
                    if '=' in part:
                        key, value = part.split('=', 1)
                        args[key] = value
                    else:
                        args[part] = None

                logging.debug(f"hook on gcode args: {json.dumps(args)}")
                result = await self.gcode_handlers[cmd](args, delegate_run_gcode)
                result_str = "None" if result is None else "Any"
                logging.debug(f"hook on gcode result: {result_str}")

                if result is None:
                    return None

                return result
            else:
                logging.debug(f"hook on gcode cmd not found: {cmd}")
                return await delegate_run_gcode()

        def wrap_request(original_request: KlippyConnection.request):
            async def request(me: KlippyConnection, web_request: WebRequest):
                logging.debug(f"hook on request")

                rpc_method = web_request.get_endpoint()
                if rpc_method == "gcode/script":

                    script = web_request.get_str('script', "")
                    if script:
                        normalized_script = self._normalize_exclude_object_script(script)
                        normalized_script = self._normalize_print_file_script(normalized_script)
                        if normalized_script != script:
                            web_request.get_args()['script'] = normalized_script
                            script = normalized_script

                        async def delegate_run_gcode():
                            return await original_request(me, web_request)

                        return await handle_gcode(me, script, delegate_run_gcode)

                return await original_request(me, web_request)

            return request

        def wrap_run_gcode(original_run_gcode: KlippyAPI.run_gcode):
            async def run_gcode(me: KlippyAPI, script: str, default: Any = Sentinel.MISSING):
                logging.debug(f"hook on run gcode: {script}")

                # Normalize here (before delegate captures script and before
                # handle_gcode parses it) so both the delegated non-MQTT
                # forward and the shlex-based FILENAME parse see a clean name.
                script = self._normalize_print_file_script(script)

                async def delegate_run_gcode():
                    return await original_run_gcode(me, script, default)

                return await handle_gcode(me, script, delegate_run_gcode)

            return run_gcode

        logging.info('> Adding gcode handler...')

        logging.debug(f'  Before: {KlippyConnection.request}')
        setattr(KlippyConnection, 'request', wrap_request(KlippyConnection.request))
        logging.debug(f'  After: {KlippyConnection.request}')

        logging.debug(f'  Before: {KlippyAPI.run_gcode}')
        setattr(KlippyAPI, 'run_gcode', wrap_run_gcode(KlippyAPI.run_gcode))
        logging.debug(f'  After: {KlippyAPI.run_gcode}')

    def patch_mqtt_print(self):
        async def handle_gcode_print_file(args: dict, delegate_run_gcode):
            logging.info(f'[Kobra] Print file: {args}')
            filename = args["FILENAME"] if "FILENAME" in args else None
            if self.is_goklipper_running():
                self._total_layer = 0
                logging.info(f'[Kobra] Print file: {filename}')
                
                if filename and self.is_using_mqtt():
                    logging.info(f'[Kobra] MQTT print file: {filename}')
                    self.mqtt_print_file(filename)
                    return None
            
            if filename:
                logging.info(f'[Kobra] Not MQTT print file: {filename}')
            else:
                logging.info(f'[Kobra] No filename provided for not MQTT print')

            return await delegate_run_gcode()

        async def handle_gcode_cancel_print(args: dict, delegate_run_gcode):
            logging.info(f'[Kobra] Cancel print requested: {args}')
            if self.is_goklipper_running() and self.is_using_mqtt():
                logging.info('[Kobra] MQTT cancel print')
                self.mqtt_stop_print()
                return None

            return await delegate_run_gcode()

        logging.info('> Send prints to MQTT...')
        self.register_gcode_handler('SDCARD_PRINT_FILE', handle_gcode_print_file)
        self.register_gcode_handler('CANCEL_PRINT', handle_gcode_cancel_print)

    def patch_exclude_object(self):
        async def handle_gcode_exclude_object(args: dict, delegate_run_gcode):
            if not self.is_goklipper_running():
                return await delegate_run_gcode()

            reset_requested = 'RESET' in args or 'CLEAR' in args
            if reset_requested:
                if self._native_set_excluded_objects([]):
                    logging.warning('[Kobra] Cleared excluded objects via native endpoint')
                    return None
                return await delegate_run_gcode()

            name = args.get('NAME')
            if not name:
                return await delegate_run_gcode()

            normalized_name = self._normalize_exclude_object_name(str(name))
            excluded_objects = self._native_get_excluded_objects()
            if normalized_name not in excluded_objects:
                excluded_objects.append(normalized_name)

            if self._native_set_excluded_objects(excluded_objects):
                logging.warning(f'[Kobra] Excluded object via native endpoint: {normalized_name}')
                return None

            return await delegate_run_gcode()

        logging.info('> Routing EXCLUDE_OBJECT to native endpoint...')
        self.register_gcode_handler('EXCLUDE_OBJECT', handle_gcode_exclude_object)

    # Models where re-homing Z once the bed is hot has been checked: Felixoid on a
    # K3 running 2.4.6.7 (#127), and our KS1 on 2.7.3.5. Z homes on the nozzle
    # probe, so homing cold and probing at 140/55 put the KS1 mesh about 0.3 mm
    # high; homing hot brought it back in line with 2.7.2.7. G28 Z on the KS1
    # moves to safe_z_home (125,125) first from any position. Add the S1 Max once
    # the same has been checked on one.
    HOT_Z_REHOME_MODELS = ('K3', 'KS1')

    # Models that still get the calibration script from before #190. On an S1 Max
    # (fw 2.7.1.4, 20261027_01_test) the new sequence never finished: four runs
    # in one debug bundle each left gcode/script pending for 7-8 minutes without
    # saving the mesh, while the same sequence completes in under 4 minutes on a
    # KS1. The S1 Max has no WIPE_EXIT, so it went from WIPE_STOP straight into
    # BED_MESH_CALIBRATE; the logs don't show which command blocked. The old
    # script ran on the S1 Max for months without hang reports. Drop the model
    # from here once a new sequence has been tested on one.
    LEGACY_CALIBRATE_MODELS = ('KS1M',)

    def build_calibrate_script(self, commands, bed_temp, extru_temp, extru_end_temp):
        """Build the bed mesh calibration sequence for this printer.

        commands is the set of command names the printer reports through
        gcode/help, or None if that could not be read. When it is None, or the
        model is in LEGACY_CALIBRATE_MODELS, the sequence is exactly what we sent
        before, so a printer that can't answer gcode/help is no worse off.

        When it is known:
        - nothing is sent that the printer does not have. MOVE_HEAT_POS only
          exists on the K3 family; the S1 family uses TO_THROW_POSITION, and the
          S1 Max has no WIPE_EXIT (#101).
        - on the S1 family the nozzle cools down parked on the silicone pad
          (WIPE_STOP) instead of at the wiper exit, so it can't ooze (#101).
        - the per-model choices otherwise match what we sent before, so the K3
          family and the Kobra 2 Pro only lose commands they never had, plus a
          hot Z re-home on HOT_Z_REHOME_MODELS (#127).
        - on the S1 family the head parks over the purge chute once the mesh is
          saved (#205).
        """
        s1_family = self.KOBRA_MODEL_CODE in ('KS1', 'KS1M')

        if commands is None or self.KOBRA_MODEL_CODE in self.LEGACY_CALIBRATE_MODELS:
            script = [
                'G28', 'MOVE_HEAT_POS',
                f'M140 S{bed_temp}', f'M109 S{extru_temp}', f'M190 S{bed_temp}',
                'WIPE_ENTER', 'WIPE_NOZZLE', 'WIPE_EXIT',
                f'M109 S{extru_end_temp}',
                'BED_MESH_CALIBRATE', 'TURN_OFF_HEATERS', 'M106 S0', 'SAVE_CONFIG',
            ]
            if not s1_family:
                script.remove('WIPE_ENTER')
                script.remove('WIPE_EXIT')
            return script

        def available(*names):
            return [name for name in names if name in commands]

        # Home first. Without this the printer can reach BED_MESH_CALIBRATE
        # un-homed, and GoKlipper then blocks forever at the first probe point
        # instead of raising "Must home axis first" the way mainline Klipper
        # does - Moonraker forwards gcode with no timeout, so the UI just sits
        # there with no error (issue #85). Verified on a KS1 (fw 2.7.2.7).
        script = ['G28']

        # Heating position: the K3 family has MOVE_HEAT_POS, the S1 family has
        # TO_THROW_POSITION (the purge chute) instead.
        if 'MOVE_HEAT_POS' in commands:
            script.append('MOVE_HEAT_POS')
        elif s1_family and 'TO_THROW_POSITION' in commands:
            script.append('TO_THROW_POSITION')

        script += [f'M140 S{bed_temp}', f'M109 S{extru_temp}', f'M190 S{bed_temp}']

        if s1_family:
            # Wipe, then park on the silicone pad for the cooldown wait, then
            # leave the wiper. WIPE_STOP ends at X75 Y273 on the S1 (X125.5 Y370
            # on the S1 Max); WIPE_EXIT used to leave the nozzle at X83 Y250
            # through the cooldown, where it oozed (#101). The S1 Max doesn't
            # get here yet, see LEGACY_CALIBRATE_MODELS.
            script += available('WIPE_ENTER', 'WIPE_NOZZLE', 'WIPE_STOP')
            script.append(f'M109 S{extru_end_temp}')
            script += available('WIPE_EXIT')
        else:
            script += available('WIPE_NOZZLE')
            script.append(f'M109 S{extru_end_temp}')

        # Re-home Z against the hot bed so the mesh is probed on the geometry it
        # will print on (#127, Felixoid). Only where it has been checked.
        if self.KOBRA_MODEL_CODE in self.HOT_Z_REHOME_MODELS:
            script.append('G28 Z')

        script += ['BED_MESH_CALIBRATE', 'TURN_OFF_HEATERS', 'M106 S0', 'SAVE_CONFIG']

        # Park over the purge chute instead of leaving the head over the last
        # probe point (#205). After SAVE_CONFIG, so a failed move can't cost the
        # save. S1 only for now, since that's the one it was tested on.
        if s1_family and 'TO_THROW_POSITION' in commands:
            script.append('TO_THROW_POSITION')

        return script

    def patch_bed_mesh(self):
        from .klippy_connection import KlippyConnection

        def wrap_request(original_request):
            async def request(me, web_request):
                rpc_method = web_request.get_endpoint()
                if self.is_goklipper_running() and rpc_method == "gcode/script":
                    script = web_request.get_str('script', "")

                    if script.lower() == "bed_mesh_map" and os.path.isfile("/userdata/app/gk/printer_data/config/printer_mutable.cfg"):
                        logging.info('[Kobra] Injected bed mesh')
                        with open("/userdata/app/gk/printer_data/config/printer_mutable.cfg", "r") as f:
                            config = json.load(f)
                            mesh = config.get("bed_mesh default")
                            if not mesh is None:
                                points = json.loads("[[" + mesh.get('points').replace("\n", "], [") + "]]")
                                return "mesh_map_output " + json.dumps({
                                    "mesh_min": (float(mesh.get('min_x')), float(mesh.get('min_y'))),
                                    "mesh_max": (float(mesh.get('max_x')), float(mesh.get('max_y'))),
                                    "z_positions": points
                                })
                            else:
                                raise self.server.error("Failed to open mesh")
                    elif script.lower().startswith("bed_mesh_calibrate"):
                        logging.info('[Kobra] Injected bed mesh calibration script')

                        bed_temp = 60
                        extru_temp = 170
                        extru_end_temp = 140

                        if os.path.isfile('/userdata/app/gk/printer_data/config/printer.generated.cfg'):
                            with open('/userdata/app/gk/printer_data/config/printer.generated.cfg', 'r') as f:
                                printer_config = f.read()

                            leviQ3_match = re.search(r'(?:^|\n)\[leviQ3\]((?:.|\n)*?)(?=\n\[|$)', printer_config)
                            if leviQ3_match:
                                leviQ3_config = leviQ3_match[0]

                                bed_temp_match = re.search(r'bed_temp\s*:\s*(\d+(?:\.\d+)?)', leviQ3_config)
                                if bed_temp_match:
                                    bed_temp = int(bed_temp_match[1])
                                    logging.info(f'[Kobra] Using leviQ3 bed_temp: {bed_temp}')
                                extru_temp_match = re.search(r'extru_temp\s*:\s*(\d+(?:\.\d+)?)', leviQ3_config)
                                if extru_temp_match:
                                    extru_temp = int(extru_temp_match[1])
                                    logging.info(f'[Kobra] Using leviQ3 extru_temp: {extru_temp}')
                                extru_end_temp_match = re.search(r'extru_end_temp\s*:\s*(\d+(?:\.\d+)?)', leviQ3_config)
                                if extru_end_temp_match:
                                    extru_end_temp = int(extru_end_temp_match[1])
                                    logging.info(f'[Kobra] Using leviQ3 extru_end_temp: {extru_end_temp}')

                        # Ask the printer which commands it has, so the script never
                        # sends one it lacks. GoKlipper answers an unknown command
                        # with "ok" and only a log warning, which is how
                        # MOVE_HEAT_POS went unnoticed on the S1 family (#101).
                        commands = None
                        try:
                            web_request.endpoint = 'gcode/help'
                            help_result = await original_request(me, web_request)
                            if isinstance(help_result, dict) and help_result:
                                commands = {str(name).upper() for name in help_result}
                        except Exception as e:
                            logging.warning(f'[Kobra] Could not list printer commands for bed mesh calibration: {e!r}')
                        finally:
                            web_request.endpoint = 'gcode/script'

                        calibrate_script = self.build_calibrate_script(commands, bed_temp, extru_temp, extru_end_temp)
                        logging.info(f'[Kobra] Bed mesh calibration script: {calibrate_script}')

                        web_request.get_args()["script"] = '\n'.join(calibrate_script)
                    elif script.lower().startswith('bed_mesh_profile'):
                        normalized_script = normalize_bed_mesh_profile_script(script)
                        if normalized_script != script:
                            logging.info(f'[Kobra] Normalized bed mesh profile quoting: {script} -> {normalized_script}')
                            web_request.get_args()['script'] = normalized_script
                            script = normalized_script
                        name = re.search(r'save=("(?:[^"]+)"|(?:[^\s]+))', script.lower())
                        if name and name[1] != 'default':
                            message = 'GoKlipper only support one default bed mesh'
                            logging.error(message)
                            raise self.server.error(message)
                
                    if script.lower() == 'help':
                        web_request.endpoint = 'gcode/help'
                        result = await original_request(me, web_request)
                        result = '\n'.join([ f'// {g}: {result[g]}' for g in result ])
                        self.server.send_event("server:gcode_response", result)
                        return None

                return await original_request(me, web_request)
            return request

        def wrap__request_standard(original__request_standard):
            async def _request_standard(me, web_request, timeout = None):
                args = web_request.get_args()

                # GoKlipper has no "bed_mesh default" style profile objects,
                # so those are answered here from printer_mutable.cfg. The
                # plain "bed_mesh" object is passed through to gklib, which
                # reports the mesh actually in use, including adaptive meshes
                # that are never saved, but only on the model and firmware
                # combinations in LIVE_BED_MESH_VERIFIED; everywhere else
                # gklib never sees bed_mesh. If gklib has no mesh loaded, or
                # the query fails, fall back to the saved mesh as before.
                want_bed_mesh = False
                ask_live = False
                if self.is_goklipper_running():
                    objects = args.get('objects') if isinstance(args, dict) else None
                    if isinstance(objects, dict) and any(k in objects for k in ('bed_mesh',) + BED_MESH_PROFILE_ALIASES):
                        want_bed_mesh = True
                        ask_live = ('bed_mesh' in objects and
                                    self.live_bed_mesh_supported() and
                                    getattr(self, 'live_bed_mesh', True))
                        for alias in BED_MESH_PROFILE_ALIASES:
                            objects.pop(alias, None)
                        if not ask_live:
                            objects.pop('bed_mesh', None)

                try:
                    result = await original__request_standard(me, web_request, timeout)
                except Exception:
                    if not ask_live:
                        raise
                    logging.exception('[Kobra] gklib rejected the bed_mesh query, using the saved mesh only')
                    self.live_bed_mesh = False
                    args['objects'].pop('bed_mesh', None)
                    result = await original__request_standard(me, web_request, timeout)

                # Add bed_mesh, so mainsail will recognize it
                if want_bed_mesh:
                    if 'status' not in result:
                        result['status'] = {}
                    status = result['status']

                    try:
                        saved_mesh, saved_profile = read_saved_bed_mesh()
                    except Exception:
                        logging.exception('[Kobra] Could not read the saved bed mesh')
                        saved_mesh, saved_profile = {}, {}

                    live_mesh = status.get('bed_mesh')
                    if is_live_bed_mesh(live_mesh):
                        bed_mesh = dict(live_mesh)
                        if not bed_mesh.get('profile_name'):
                            bed_mesh['profile_name'] = 'adaptive'
                    else:
                        bed_mesh = saved_mesh

                    status['bed_mesh'] = bed_mesh
                    status['bed_mesh default'] = saved_profile
                    status['bed_mesh "default"'] = {}
                return result
            return _request_standard

        logging.info('> Adding Kobra bed mesh support...')

        logging.debug(f'  Before: {KlippyConnection.request}')
        setattr(KlippyConnection, 'request', wrap_request(KlippyConnection.request))
        logging.debug(f'  After: {KlippyConnection.request}')

        logging.debug(f'  Before: {KlippyConnection._request_standard}')
        setattr(KlippyConnection, '_request_standard', wrap__request_standard(KlippyConnection._request_standard))
        logging.debug(f'  After: {KlippyConnection._request_standard}')

    def patch_objects_list(self):
        from .klippy_connection import KlippyConnection

        def wrap_request(original_request):
            async def request(me, web_request):
                rpc_method = web_request.get_endpoint()
                if self.is_goklipper_running() and rpc_method == "objects/list":
                    logging.info('[Kobra] Injected objects list')
                    
                    objects = [
                        "gcode_macro t0",
                        "gcode_macro t1",
                        "gcode_macro t2",
                        "gcode_macro t3",
                        "configfile",
                        "heaters",
                        "respond",
                        "display_status",
                        "exclude_object",
                        "extruder",
                        "fan",
                        "gcode_move",
                        "heater_bed",
                        "mcu",
                        "mcu nozzle_mcu",
                        "ota_filament_hub",
                        "pause_resume",
                        "pause_resume/cancel",
                        "print_stats",
                        "toolhead",
                        "verify_heater extrude",
                        "verify_heater heater_bed",
                        "virtual_sdcard",
                        "webhooks",
                        "bed_mesh",
                        "bed_mesh default",
                        "bed_mesh \"default\"",
                        "idle_timeout",
                        "mmu",
                        "mmu_machine",
                        MMU_SOFTWARE_VARS_OBJECT
                    ]
                    # For KS1M: Do not expose motion_report to avoid GoKlipper panic:
                    # "interface conversion: interface {} is chelper._Ctype_struct_pull_move, not *chelper._Ctype_struct_pull_movegoroutine"
                    # For other models, insert motion_report at same position as before to avoid any regression
                    if self.KOBRA_MODEL_CODE != 'KS1M':
                        objects.insert(0, "motion_report")
                    
                    web_request.endpoint = 'gcode/help'
                    result = await original_request(me, web_request)
                    for gcode in result:
                        if f"gcode_macro {gcode}" not in objects:
                            objects.append(f"gcode_macro {gcode}")
                    
                    if self.KOBRA_MODEL_CODE == 'KS1' or self.KOBRA_MODEL_CODE == 'KS1M':
                        objects.append("fan_generic air_filter_fan")
                        objects.append("fan_generic box_fan")

                    # Asking for the existing heaters object is safe and lets the printer tell us
                    # whether chamber_temp exists on this exact model and firmware. Do not infer
                    # it from a model family: KS1 2.7.2.7, for example, reports no chamber heater,
                    # and subscribing to an absent object can panic GoKlipper.
                    try:
                        web_request.endpoint = 'objects/query'
                        args = web_request.get_args()
                        args.clear()
                        args['objects'] = { 'heaters': ['available_heaters'] }
                        heater_result = await original_request(me, web_request)
                        available_heaters = heater_result.get('status', {}).get(
                            'heaters', {}
                        ).get('available_heaters', [])
                        if (isinstance(available_heaters, list) and
                                'chamber_temp' in available_heaters):
                            objects.append("chamber_temp")
                    except Exception as e:
                        # Fail closed. A missing chamber tile is preferable to advertising an
                        # unverified object that a client will immediately subscribe to.
                        logging.warning(
                            f'[Kobra] Could not discover available heaters: {e!r}'
                        )

                    # Heaters our status patchers add (e.g. mmu_ace's heater_generic mmuN).
                    try:
                        for name in self._heater_names_added_by_patchers():
                            if name not in objects:
                                objects.append(name)
                    except Exception as e:
                        logging.warning(f'[Kobra] Could not list patcher heaters: {e!r}')

                    if (self.KOBRA_MODEL_CODE == 'KS1M' and
                            self.KOBRA_VERSION == '2.7.1.4'):
                        # These three fans are verified on KS1M 2.7.1.4 only. In particular,
                        # exhaust_fan was introduced in that firmware; exposing it on older
                        # releases risks a fatal subscription to an object GoKlipper lacks.
                        objects.append("fan_generic chamber_fan")
                        objects.append("fan_generic exhaust_fan")
                        objects.append("controller_fan controller_fan")

                    return { "objects": objects }
                return await original_request(me, web_request)
            return request

        logging.info('> Patching objects/list call...')

        logging.debug(f'  Before: {KlippyConnection.request}')
        setattr(KlippyConnection, 'request', wrap_request(KlippyConnection.request))
        logging.debug(f'  After: {KlippyConnection.request}')

        def wrap__request_standard(original__request_standard):
            async def _request_standard(me, web_request, timeout=None):
                args = web_request.get_args()

                # gklib doesn't implement these, so never forward them.
                # Unlike bed_mesh above, no synthesise-back is needed:
                # patch_status merges mmu/mmu_machine onto every status.
                if (self.is_goklipper_running() and
                        isinstance(args, dict) and
                        isinstance(args.get('objects'), dict) and
                        web_request.get_endpoint() in ('objects/query', 'objects/subscribe')):
                    args['objects'].pop('mmu', None)
                    args['objects'].pop('mmu_machine', None)
                    args['objects'].pop(MMU_SOFTWARE_VARS_OBJECT, None)
                    # Same for the heaters our status patchers add (mmu_ace's
                    # heater_generic mmuN): patch_status adds them back
                    if any(name.startswith(('heater_generic ', 'temperature_sensor '))
                           for name in args['objects']):
                        try:
                            for name in self._heater_names_added_by_patchers():
                                args['objects'].pop(name, None)
                        except Exception as e:
                            logging.warning(f'[Kobra] Could not list patcher heaters: {e!r}')

                return await original__request_standard(me, web_request, timeout)
            return _request_standard

        logging.debug(f'  Before: {KlippyConnection._request_standard}')
        setattr(KlippyConnection, '_request_standard', wrap__request_standard(KlippyConnection._request_standard))
        logging.debug(f'  After: {KlippyConnection._request_standard}')

    def patch_mainsail(self):
        from .klippy_connection import KlippyConnection

        def wrap__request_standard(original__request_standard):
            async def _request_standard(me, web_request, timeout = None):
                result = await original__request_standard(me, web_request, timeout)

                if self.is_goklipper_running() and isinstance(result, dict) and 'status' in result:
                    status = result['status']

                    # Normalise heaters.available_monitors / .available_sensors
                    # to lists. GoKlipper returns these as JSON null when the
                    # respective collection is empty, rather than as []. Upstream
                    # Moonraker's data_store._init_sensors does:
                    #   self.temp_monitors = heaters.get("available_monitors", [])
                    #   sensors.extend(self.temp_monitors)
                    # dict.get(key, default) only substitutes the default when
                    # the key is ABSENT; an explicit null returns None, and
                    # sensors.extend(None) raises
                    #   TypeError: 'NoneType' object is not iterable
                    # The exception aborts _init_sensors before it issues the
                    # heater subscription, which leaves the data store with no
                    # source of temperature deltas. Every subsequent client
                    # that subscribes to status updates then waits indefinitely
                    # for status pushes that never come, which surfaces as
                    # Mainsail/Fluidd hanging permanently after a RESTART or
                    # FIRMWARE_RESTART (issue #32). Upstream Klipper either
                    # omits the key or returns [], so this latent bug never
                    # fires on real Klipper - normalising here keeps the
                    # response shape consistent with what upstream expects.
                    if 'heaters' in status and isinstance(status['heaters'], dict):
                        heaters = status['heaters']
                        for k in ('available_monitors', 'available_sensors', 'available_heaters'):
                            if k in heaters and heaters[k] is None:
                                heaters[k] = []

                if self.is_goklipper_running() and 'status' in result and 'configfile' in result['status']:
                    configfile = result['status']['configfile']

                    # Inject the pause/resume/cancel_print macros into configfile.config
                    # so Mainsail's Print Status panel renders the corresponding buttons.
                    if 'config' in configfile:
                        logging.info('[Kobra] Injected Mainsail macros')
                        configfile['config']['gcode_macro pause'] = {}
                        configfile['config']['gcode_macro resume'] = {}
                        configfile['config']['gcode_macro cancel_print'] = {}

                    # Inject stepper_z.endstop_pin into configfile.settings so the
                    # Mainsail Z-offset control renders during a print. GoKlipper's
                    # configfile.settings.stepper_z does not include endstop_pin;
                    # Mainsail's ZoffsetMixin.isEndstopProbe calls
                    #   this.endstop_pin.replaceAll(' ', '')
                    # which throws TypeError on null. Vue silently drops the entire
                    # ZoffsetControl when the throw happens, so the Z-offset section
                    # disappears the moment z_gcode_offset becomes non-zero (which
                    # happens after LeviQ3 leveling completes).
                    # Declaring "probe:z_virtual_endstop" makes Mainsail use the
                    # Z_OFFSET_APPLY_PROBE save path, which GoKlipper does expose.
                    settings = configfile.get('settings')
                    if isinstance(settings, dict):
                        stepper_z = settings.get('stepper_z')
                        if isinstance(stepper_z, dict) and not stepper_z.get('endstop_pin'):
                            stepper_z['endstop_pin'] = 'probe:z_virtual_endstop'
                            logging.info(
                                '[Kobra] Injected stepper_z.endstop_pin for Mainsail '
                                'Z-offset control'
                            )
                return result
            return _request_standard

        logging.info('> Patching Mainsail macros...')

        logging.debug(f'  Before: {KlippyConnection._request_standard}')
        setattr(KlippyConnection, '_request_standard', wrap__request_standard(KlippyConnection._request_standard))
        logging.debug(f'  After: {KlippyConnection._request_standard}')

    def patch_ks1m_motion_report(self):
        """
        KS1M-only: keep Mainsail's live-position display working while
        avoiding the GoKlipper chelper panic on motion_report.

        GoKlipper on KS1M panics inside chelper whenever motion_report's
        get_status path runs after a motion (issue #34):

            QueryStatusHelper._do_query
              PrinterMotionReport.Get_status
                DumpTrapQ.get_trapq_position
                  chelper.Get_pull_move_move_t
            -> panic: interface conversion: interface {} is
               chelper._Ctype_struct_pull_move, not *chelper._Ctype_struct_pull_move

        Commit a038374 keeps motion_report out of our objects/list response
        on KS1M, which is enough for clients that build their subscription
        list from objects/list (Fluidd's auto-discovery). Mainsail doesn't:
        its toolhead panel hardcodes a subscription to motion_report as a
        known Klipper object and sends objects/subscribe?motion_report=...
        regardless of what objects/list returned. GoKlipper serves it,
        hits the chelper panic on the next motion, and Mainsail hangs
        until the printer is power-cycled.

        Mainsail's toolhead panel reads four fields off motion_report:
        live_position, live_velocity, live_extruder_velocity, and the
        steppers / trapq lists. All of that is derivable from toolhead's
        position field, which GoKlipper does serve safely. So instead of
        suppressing motion_report and leaving the display frozen at zero,
        we synthesise it from toolhead:

          - On objects/query and objects/subscribe: drop motion_report
            from args before forwarding (so gklib never tries to compute
            it), and add toolhead to args if the client didn't ask for it
            (so the initial response carries position we can use).
          - On the response, build a motion_report block from toolhead.
            position and our running per-object delta tracker, then strip
            toolhead back out of the response if the client didn't
            originally subscribe to it.
          - On every incoming status update from gklib: if the delta
            includes toolhead.position, synthesise a motion_report from
            it and add it to the update so subscribed clients get pushed
            updates at the same cadence they would have from gklib.

        Velocity is computed from the delta between successive position
        samples and the eventtime difference. live_velocity is the XYZ
        speed, live_extruder_velocity is the E-axis speed. The first
        update after a long pause or printer restart resets to zero so
        we don't emit a spike when the prev sample is stale.

        On every other model this whole method is a no-op: GoKlipper's
        motion_report works fine outside KS1M.
        """
        if self.KOBRA_MODEL_CODE != 'KS1M':
            return

        from .klippy_connection import KlippyConnection
        import math

        # Per-printer state for the delta-based velocity tracker. We
        # only need one set of state because there's a single toolhead
        # and a single GoKlipper update stream feeding all subscribers.
        self._mr_prev_position = None  # tuple (x, y, z, e)
        self._mr_prev_eventtime = None  # float seconds (GoKlipper eventtime)

        def synthesize(toolhead, eventtime):
            """
            Build a motion_report-shaped dict from a toolhead status
            dict and a GoKlipper eventtime. Returns None when the input
            doesn't carry enough to derive position, in which case the
            caller should skip the synthesis for this status frame.
            """
            if not isinstance(toolhead, dict):
                return None
            position = toolhead.get('position')
            if not isinstance(position, (list, tuple)) or len(position) < 4:
                return None

            try:
                live_position = [float(position[i]) for i in range(4)]
            except (TypeError, ValueError):
                return None

            live_velocity = 0.0
            live_extruder_velocity = 0.0

            prev_pos = self._mr_prev_position
            prev_t = self._mr_prev_eventtime
            if prev_pos is not None and prev_t is not None and eventtime is not None:
                try:
                    dt = float(eventtime) - prev_t
                except (TypeError, ValueError):
                    dt = 0.0
                # Reasonable bounds. Reject dt <= 0 (clock jumps backwards or
                # duplicate samples), and reject dt > 2s (stale prev sample
                # across a long idle gap; reporting the resulting "instant
                # jump" velocity would just produce a confusing spike in the
                # UI). In either case we keep velocity at zero.
                if 0.001 < dt < 2.0:
                    dx = live_position[0] - prev_pos[0]
                    dy = live_position[1] - prev_pos[1]
                    dz = live_position[2] - prev_pos[2]
                    de = live_position[3] - prev_pos[3]
                    live_velocity = math.sqrt(dx * dx + dy * dy + dz * dz) / dt
                    live_extruder_velocity = de / dt

            self._mr_prev_position = tuple(live_position)
            if eventtime is not None:
                try:
                    self._mr_prev_eventtime = float(eventtime)
                except (TypeError, ValueError):
                    pass

            return {
                'live_position': live_position,
                'live_velocity': live_velocity,
                'live_extruder_velocity': live_extruder_velocity,
                # Static lists. Mainsail uses these only for display
                # labels in the toolhead panel; their actual contents
                # don't influence the live-position animation.
                'steppers': ['stepper_x', 'stepper_y', 'stepper_z'],
                'trapq': ['toolhead'],
            }

        def wrap__request_standard(original__request_standard):
            async def _request_standard(me, web_request, timeout=None):
                args = web_request.get_args()

                client_wanted_motion_report = False
                we_added_toolhead = False

                if (self.KOBRA_MODEL_CODE == 'KS1M' and
                        self.is_goklipper_running() and
                        isinstance(args, dict) and
                        isinstance(args.get('objects'), dict) and
                        web_request.get_endpoint() in ('objects/query', 'objects/subscribe')):
                    if 'motion_report' in args['objects']:
                        client_wanted_motion_report = True
                        # Don't let gklib see motion_report at all.
                        del args['objects']['motion_report']
                        # Make sure we'll have toolhead in the response so
                        # synthesise() has position to work with. None as
                        # the field filter means "all fields".
                        if 'toolhead' not in args['objects']:
                            args['objects']['toolhead'] = None
                            we_added_toolhead = True

                result = await original__request_standard(me, web_request, timeout)

                if client_wanted_motion_report and isinstance(result, dict):
                    if not isinstance(result.get('status'), dict):
                        result['status'] = {}
                    status = result['status']
                    eventtime = result.get('eventtime')

                    synthesised = synthesize(status.get('toolhead'), eventtime)
                    if synthesised is not None:
                        status['motion_report'] = synthesised
                    else:
                        # Couldn't synthesise (no position in this snapshot).
                        # Leave an empty stub so the client's subscription
                        # is recognised as valid; the next status update
                        # carrying toolhead.position will fill it in.
                        status.setdefault('motion_report', {})

                    # If we injected toolhead just to grab position, hide
                    # it from the response so the client doesn't see a
                    # field it didn't ask for.
                    if we_added_toolhead and 'toolhead' in status:
                        del status['toolhead']

                return result
            return _request_standard

        def wrap__process_status_update(original__process_status_update):
            def _process_status_update(me, eventtime, status):
                # Inject motion_report into pushed status updates so
                # subscriptions receive ongoing live-position deltas at
                # the same cadence GoKlipper would have given them.
                if (self.KOBRA_MODEL_CODE == 'KS1M' and
                        self.is_goklipper_running() and
                        isinstance(status, dict) and
                        isinstance(status.get('toolhead'), dict) and
                        'position' in status['toolhead']):
                    synthesised = synthesize(status['toolhead'], eventtime)
                    if synthesised is not None:
                        status['motion_report'] = synthesised
                return original__process_status_update(me, eventtime, status)
            return _process_status_update

        logging.info('> Patching KS1M motion_report (issue #34)...')

        logging.debug(f'  Before: {KlippyConnection._request_standard}')
        setattr(KlippyConnection, '_request_standard',
                wrap__request_standard(KlippyConnection._request_standard))
        logging.debug(f'  After: {KlippyConnection._request_standard}')

        logging.debug(f'  Before: {KlippyConnection._process_status_update}')
        setattr(KlippyConnection, '_process_status_update',
                wrap__process_status_update(KlippyConnection._process_status_update))
        logging.debug(f'  After: {KlippyConnection._process_status_update}')

    def patch_klipper_restart(self):
        """
        Intercept FIRMWARE_RESTART and RESTART.

        GoKlipper's implementation of both gcodes deadlocks gklib internally:
        the command is accepted, gklib logs `web hook do script: FIRMWARE_RESTART`,
        and then gklib stops processing entirely. There are no further log
        entries, no MCU reconnection, nothing. Moonraker's klippy_state stays
        on `startup` indefinitely. Every klippy-touching RPC returns
        "Method not found" until the printer is power-cycled (issue #32).

        Because the deadlock is inside gklib itself - not in Moonraker, not in
        our patches - there is no client-side recovery short of a full restart
        of gklib. Killing gklib would let appCheck.sh respawn it but with the
        stock printer.cfg (Rinkhals lives in rinkhals_gklib.cfg), which would
        silently disable the Rinkhals layer until the next reboot.

        The safest thing we can do is to refuse the command entirely so we
        don't trigger the deadlock in the first place. Mainsail/Fluidd users
        get an explanatory line in their console; the printer stays usable.

        If they need to apply printer.cfg changes, a power-cycle is the
        documented workaround. (`SHUTDOWN_MACHINE` or
        `REBOOT_MACHINE` via the touch panel / power button still work.)

        When stock Klipper is running we forward normally - this only fires
        on GoKlipper.
        """
        async def handle_klipper_restart(args, delegate_run_gcode):
            if not self.is_goklipper_running():
                return await delegate_run_gcode()

            message = (
                '!! RESTART / FIRMWARE_RESTART is not supported on GoKlipper. '
                'The command deadlocks gklib until the printer is power-cycled '
                '(Rinkhals issue #32). To apply printer.cfg changes, reboot the '
                'printer from the touch panel or power-cycle it.'
            )
            logging.warning('[Kobra] Refused RESTART/FIRMWARE_RESTART: %s', message)

            # Surface the explanation in the Mainsail / Fluidd console.
            # gcode_response is the standard channel for this kind of message;
            # the leading '!!' makes Mainsail render it as a warning line.
            try:
                self.server.send_event(
                    'server:gcode_response',
                    message
                )
            except Exception as e:
                logging.warning(f'[Kobra] Could not emit gcode_response: {e!r}')

            return None

        logging.info('> Patching FIRMWARE_RESTART / RESTART...')
        self.register_gcode_handler('FIRMWARE_RESTART', handle_klipper_restart)
        self.register_gcode_handler('RESTART', handle_klipper_restart)

    def patch_k2p_bug(self):
        from .klippy_apis import KlippyAPI

        def wrap_get_klippy_info(original_get_klippy_info):
            async def get_klippy_info(me, send_id, default = Sentinel.MISSING):
                result = await original_get_klippy_info(me)
                if self.is_goklipper_running():
                    result['klipper_path'] = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))
                    result['python_path'] = ''
                    result['config_file'] = '/userdata/app/gk/printer_data/config/printer.generated.cfg'
                    logging.info('[Kobra] Injected missing paths and config_file')
                return result
            return get_klippy_info

        logging.info('> Fix K2P startup bug...')

        logging.debug(f'  Before: {KlippyAPI.get_klippy_info}')
        setattr(KlippyAPI, 'get_klippy_info', wrap_get_klippy_info(KlippyAPI.get_klippy_info))
        logging.debug(f'  After: {KlippyAPI.get_klippy_info}')

    def patch_ace_flush_control(self):
        from .klippy_connection import KlippyConnection
        import asyncio

        async def handle_ace_flush_command(script_upper, script):
            """Handle ACE flush control commands. Returns (handled, result)."""

            if script_upper.startswith('SET_ACE_FLUSH_MULTIPLIER'):
                import re
                value_match = re.search(r'VALUE=([0-9.]+)', script, re.IGNORECASE)
                if not value_match:
                    logging.error('[ACE Flush] Missing VALUE parameter')
                    return (True, None)

                value = float(value_match.group(1))

                # Validate range
                if value < 0.0 or value > 3.0:
                    logging.error(f'[ACE Flush] Invalid value {value}, must be 0.0-3.0')
                    return (True, None)

                # Call GoKlipper's filament_hub API via HTTP client
                try:
                    http_client = self.server.lookup_component('http_client')
                    url = 'http://localhost:7125/printer/filament_hub/set_config'
                    data = {'flush_multiplier': value}

                    response = await http_client.post(url, body=json.dumps(data),
                                                    headers={'Content-Type': 'application/json'})

                    logging.info(f'[ACE Flush] Set flush_multiplier to {value} via HTTP API')
                    self.server.send_event("server:gcode_response", f"// ACE flush_multiplier set to {value}")
                    return (True, "ok")
                except Exception as e:
                    logging.error(f'[ACE Flush] Failed to call API: {e}')
                    return (True, None)

            elif script_upper == 'ACE_FLUSH_MINIMAL':
                return await handle_ace_flush_command('SET_ACE_FLUSH_MULTIPLIER', 'SET_ACE_FLUSH_MULTIPLIER VALUE=0.1')

            elif script_upper == 'ACE_FLUSH_NORMAL':
                return await handle_ace_flush_command('SET_ACE_FLUSH_MULTIPLIER', 'SET_ACE_FLUSH_MULTIPLIER VALUE=1.0')

            elif script_upper == 'ACE_FLUSH_MAXIMUM':
                return await handle_ace_flush_command('SET_ACE_FLUSH_MULTIPLIER', 'SET_ACE_FLUSH_MULTIPLIER VALUE=3.0')

            elif script_upper == 'GET_ACE_FLUSH_MULTIPLIER':
                try:
                    http_client = self.server.lookup_component('http_client')
                    url = 'http://localhost:7125/printer/filament_hub/get_config'

                    response = await http_client.get(url)
                    data = response.json()
                    value = data['result']['flush_multiplier']

                    self.server.send_event("server:gcode_response", f"// ACE flush_multiplier: {value}")
                    logging.info(f'[ACE Flush] Current flush_multiplier: {value}')
                    return (True, "ok")
                except Exception as e:
                    logging.error(f'[ACE Flush] Failed to read config: {e}')
                    return (True, None)

            return (False, None)

        def wrap_request(original_request):
            async def request(me, web_request):
                rpc_method = web_request.get_endpoint()
                if self.is_goklipper_running() and rpc_method == "gcode/script":
                    script = web_request.get_str('script', "")
                    script_upper = script.strip().upper()

                    # Check if it's an ACE flush control command
                    handled, result = await handle_ace_flush_command(script_upper, script)
                    if handled:
                        return result

                return await original_request(me, web_request)
            return request

        logging.info('> Adding ACE flush control macros...')
        setattr(KlippyConnection, 'request', wrap_request(KlippyConnection.request))


# A shell power command that hangs must not hang Moonraker with it
SHELL_POWER_TIMEOUT = 10


def run_shell_power_command(command: str, timeout: float = SHELL_POWER_TIMEOUT) -> str:
    # Raises subprocess.TimeoutExpired when the command runs longer than timeout seconds
    result = subprocess.check_output(['sh', '-c', command], timeout=timeout)
    return result.decode('utf-8').strip()


class ShellPowerDevice(PowerDevice):
    def __init__(self, config):
        super().__init__(config)
        self.power_on_command = config.get('power_on_command', None)
        if not self.power_on_command:
            raise config.error(f"Option 'power_on_command' in section [{config.get_name()}] must be set")
        self.power_off_command = config.get('power_off_command', None)
        if not self.power_off_command:
            raise config.error(f"Option 'power_off_command' in section [{config.get_name()}] must be set")
        self.get_state_command = config.get('get_state_command', None)
        self.state = config.get('default_state', None)

    async def init_state(self):
        await self.refresh_status()

    async def refresh_status(self):
        if not self.get_state_command:
            return

        try:
            command = self.get_state_command
            result = run_shell_power_command(command)
            logging.debug(f'ShellPowerDevice "{command}" => "{result}"')

            previous_state = self.state

            if result and (result == '1' or str(result).lower() == 'true' or str(result).lower() == 'on'):
                self.state = 'on'
            else:
                self.state = 'off'

            if previous_state != self.state:
                logging.info(f'ShellPowerDevice {self.name} is now {self.state}')
                self.notify_power_changed()
        except:
            logging.exception(f"ShellPowerDevice error: {self.name}")

    async def set_power(self, state):
        if not self.get_state_command:
            self.state = state

        state = int(state == "on")

        try:
            command = self.power_on_command if state else self.power_off_command
            result = run_shell_power_command(command)
            logging.debug(f'ShellPowerDevice "{command}" => "{result}"')
        except:
            logging.exception(f"ShellPowerDevice error: {self.name}")

        await self.refresh_status()



def load_component(config):
    return Kobra(config)
