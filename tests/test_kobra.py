import copy
import importlib.util
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "files/4-apps/home/rinkhals/apps/40-moonraker/kobra.py"
)
MODULE_NAME = "testsupport.moonraker.components.kobra"
COMMON_NAME = "testsupport.moonraker.common"
UTILS_NAME = "testsupport.moonraker.utils"
POWER_NAME = "testsupport.moonraker.components.power"
MACHINE_NAME = "testsupport.moonraker.components.machine"
KLIPPY_CONNECTION_NAME = "testsupport.moonraker.components.klippy_connection"


class DummyTask:
    def __init__(self, coro):
        self._coro = coro
        coro.close()

    def cancel(self):
        return None

    def done(self):
        return True


class DummyEventLoop:
    def create_task(self, coro):
        return DummyTask(coro)


class DummyServer:
    error = RuntimeError

    def __init__(self):
        self._eventloop = DummyEventLoop()
        self.config = object()

    def get_event_loop(self):
        return self._eventloop

    def load_component(self, *args, **kwargs):
        return None


class DummyWebRequest:
    def __init__(self, endpoint: str, args=None):
        self.endpoint = endpoint
        self._args = args or {}

    def get_endpoint(self):
        return self.endpoint

    def get_args(self):
        return self._args


def _ensure_package(name: str):
    if name not in sys.modules:
        package = types.ModuleType(name)
        package.__path__ = []
        sys.modules[name] = package
    return sys.modules[name]


def _build_machine_module():
    machine_module = types.ModuleType(MACHINE_NAME)

    class Machine:
        def __init__(self):
            self.inside_container = False
            self.system_info = {"virtualization": {"virt_identifier": "none"}}
            self.server = DummyServer()
            self.original_calls = []

        async def exec_sudo_command(self, command: str):
            self.original_calls.append(command)
            return f"original:{command}"

        async def _handle_machine_request(self, web_request):
            endpoint = web_request.get_endpoint()
            virt_id = self.system_info.get("virtualization", {}).get("virt_identifier", "none")
            if endpoint == "/machine/reboot":
                if self.inside_container:
                    raise self.server.error(f"Cannot reboot from within a {virt_id} container")
                await self.exec_sudo_command("systemctl reboot")
                return "ok"
            elif endpoint == "/machine/shutdown":
                if self.inside_container:
                    raise self.server.error(f"Cannot shutdown from within a {virt_id} container")
                await self.exec_sudo_command("systemctl poweroff")
                return "ok"
            else:
                self.original_calls.append(endpoint)
                return f"original:{endpoint}"

    machine_module.Machine = Machine
    sys.modules[MACHINE_NAME] = machine_module
    return machine_module


def _build_klippy_connection_module():
    klippy_connection_module = types.ModuleType(KLIPPY_CONNECTION_NAME)

    class KlippyConnection:
        def __init__(self, available_heaters=None, heater_error=None, help_commands=None,
                     available_sensors=None):
            self.available_heaters = available_heaters or []
            self.available_sensors = available_sensors or []
            self.heater_error = heater_error
            self.help_commands = help_commands or {"TEST_MACRO": "test"}
            self.requests = []

        async def request(self, web_request):
            endpoint = web_request.get_endpoint()
            self.requests.append((endpoint, copy.deepcopy(web_request.get_args())))

            if endpoint == "gcode/help":
                return dict(self.help_commands)
            if endpoint == "objects/query":
                if self.heater_error is not None:
                    raise self.heater_error
                return {
                    "status": {
                        "heaters": {
                            "available_heaters": self.available_heaters,
                            "available_sensors": self.available_sensors,
                        }
                    }
                }
            return {"original": endpoint}

        # patch_objects_list wraps _request_standard too (MMU stripping), so the
        # fake must expose it even for tests that only exercise objects/list.
        @staticmethod
        async def _request_standard(me, web_request, timeout=None):
            return {"status": {}}

    class KlippyRequest:
        @staticmethod
        def set_result(me, result):
            pass

    klippy_connection_module.KlippyConnection = KlippyConnection
    klippy_connection_module.KlippyRequest = KlippyRequest
    sys.modules[KLIPPY_CONNECTION_NAME] = klippy_connection_module
    return klippy_connection_module


class FakeObjectsWebRequest:
    def __init__(self, endpoint: str, args: dict):
        self._endpoint = endpoint
        self._args = args

    def get_endpoint(self):
        return self._endpoint

    def get_args(self):
        return self._args


def load_kobra_module():
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME]

    _ensure_package("testsupport")
    _ensure_package("testsupport.moonraker")
    _ensure_package("testsupport.moonraker.components")
    _ensure_package("paho")
    _ensure_package("paho.mqtt")

    client_module = types.ModuleType("paho.mqtt.client")
    client_module.Client = type("Client", (), {})
    sys.modules["paho.mqtt.client"] = client_module

    common_module = types.ModuleType(COMMON_NAME)
    common_module.WebRequest = DummyWebRequest
    sys.modules[COMMON_NAME] = common_module

    utils_module = types.ModuleType(UTILS_NAME)
    utils_module.Sentinel = types.SimpleNamespace(MISSING=object())
    sys.modules[UTILS_NAME] = utils_module

    power_module = types.ModuleType(POWER_NAME)
    power_module.PowerDevice = type("PowerDevice", (), {})
    sys.modules[POWER_NAME] = power_module

    _build_machine_module()

    # kobra imports local_mqtt as a package sibling: the app copies it from
    # /opt/rinkhals/lib into Moonraker's components at start.
    sibling_name = "testsupport.moonraker.components.local_mqtt"
    sibling_spec = importlib.util.spec_from_file_location(
        sibling_name, MODULE_PATH.parents[5] / "3-rinkhals/opt/rinkhals/lib/local_mqtt.py")
    sibling_module = importlib.util.module_from_spec(sibling_spec)
    sys.modules[sibling_name] = sibling_module
    assert sibling_spec.loader is not None
    sibling_spec.loader.exec_module(sibling_module)

    spec = importlib.util.spec_from_file_location(MODULE_NAME, MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class KobraMachineRebootPatchTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_kobra_module()

    def setUp(self):
        self.machine_module = _build_machine_module()
        self.kobra = self.module.Kobra.__new__(self.module.Kobra)
        self.kobra.server = DummyServer()
        self.kobra.patch_machine_power_actions()

    async def test_reboot_request_is_intercepted_and_scheduled(self):
        scheduled = []
        self.kobra._schedule_native_machine_action = lambda action: scheduled.append(action)

        machine = self.machine_module.Machine()
        result = await machine._handle_machine_request(DummyWebRequest("/machine/reboot"))

        self.assertEqual(result, "ok")
        self.assertEqual(scheduled, ["reboot"])
        self.assertEqual(machine.original_calls, [])

    async def test_shutdown_request_is_intercepted_and_scheduled(self):
        scheduled = []
        self.kobra._schedule_native_machine_action = lambda action: scheduled.append(action)

        machine = self.machine_module.Machine()
        result = await machine._handle_machine_request(DummyWebRequest("/machine/shutdown"))

        self.assertEqual(result, "ok")
        self.assertEqual(scheduled, ["poweroff"])
        self.assertEqual(machine.original_calls, [])

    async def test_non_power_request_falls_back_to_original_handler(self):
        scheduled = []
        self.kobra._schedule_native_machine_action = lambda action: scheduled.append(action)

        machine = self.machine_module.Machine()
        result = await machine._handle_machine_request(DummyWebRequest("/machine/restart"))

        self.assertEqual(result, "original:/machine/restart")
        self.assertEqual(scheduled, [])
        self.assertEqual(machine.original_calls, ["/machine/restart"])

    async def test_reboot_request_preserves_container_guard(self):
        scheduled = []
        self.kobra._schedule_native_machine_action = lambda action: scheduled.append(action)

        machine = self.machine_module.Machine()
        machine.inside_container = True
        machine.system_info["virtualization"]["virt_identifier"] = "docker"

        with self.assertRaisesRegex(RuntimeError, "Cannot reboot from within a docker container"):
            await machine._handle_machine_request(DummyWebRequest("/machine/reboot"))

        self.assertEqual(scheduled, [])
        self.assertEqual(machine.original_calls, [])


class KobraEnvironmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_kobra_module()

    @mock.patch.object(
        load_kobra_module().subprocess,
        "check_output",
        return_value=b"20029|KS1M|2.7.1.4|device-id\n",
    )
    def test_reads_firmware_version_from_tools(self, _check_output):
        self.assertEqual(
            self.module._read_env_from_tools(),
            {
                "KOBRA_MODEL_ID": "20029",
                "KOBRA_MODEL_CODE": "KS1M",
                "KOBRA_VERSION": "2.7.1.4",
                "KOBRA_DEVICE_ID": "device-id",
            },
        )


class KobraObjectsListPatchTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_kobra_module()

    def setUp(self):
        self.klippy_connection_module = _build_klippy_connection_module()
        self.kobra = self.module.Kobra.__new__(self.module.Kobra)
        self.kobra.is_goklipper_running = lambda: True
        # Kobra.status_patchers is a class-level list; give this instance its own.
        self.kobra.status_patchers = []

    async def _objects_for(self, model, version, available_heaters=None, heater_error=None,
                           help_commands=None, available_sensors=None):
        self.kobra.KOBRA_MODEL_CODE = model
        self.kobra.KOBRA_VERSION = version
        self.kobra.patch_objects_list()
        connection = self.klippy_connection_module.KlippyConnection(
            available_heaters=available_heaters,
            heater_error=heater_error,
            help_commands=help_commands,
            available_sensors=available_sensors,
        )
        result = await connection.request(DummyWebRequest("objects/list"))
        return result["objects"], connection.requests

    async def test_ks1_without_reported_chamber_does_not_expose_it(self):
        objects, requests = await self._objects_for(
            "KS1",
            "2.7.2.7",
            available_heaters=["heater_bed", "extruder"],
        )

        self.assertNotIn("chamber_temp", objects)
        self.assertNotIn("controller_fan controller_fan", objects)
        self.assertEqual(
            requests[-1],
            (
                "objects/query",
                {"objects": {"heaters": ["available_heaters"]}},
            ),
        )

    async def test_other_model_exposes_chamber_when_reported(self):
        objects, _requests = await self._objects_for(
            "K3",
            "2.4.6.7",
            available_heaters=["heater_bed", "chamber_temp", "extruder"],
        )

        self.assertIn("chamber_temp", objects)

    async def test_verified_ks1m_exposes_reported_chamber_and_fans(self):
        objects, _requests = await self._objects_for(
            "KS1M",
            "2.7.1.4",
            available_heaters=["heater_bed", "chamber_temp", "extruder"],
        )

        self.assertIn("chamber_temp", objects)
        self.assertIn("fan_generic chamber_fan", objects)
        self.assertIn("fan_generic exhaust_fan", objects)
        self.assertIn("controller_fan controller_fan", objects)

    async def test_older_ks1m_exposes_reported_chamber_but_not_unverified_fans(self):
        objects, _requests = await self._objects_for(
            "KS1M",
            "2.6.9.3",
            available_heaters=["heater_bed", "chamber_temp", "extruder"],
        )

        self.assertIn("chamber_temp", objects)
        self.assertNotIn("fan_generic chamber_fan", objects)
        self.assertNotIn("fan_generic exhaust_fan", objects)
        self.assertNotIn("controller_fan controller_fan", objects)

    async def test_names_a_status_patcher_adds_to_heaters_are_listed(self):
        # mmu_ace adds the ACE dryer (heater_generic mmuN) and humidity sensor to
        # the heaters lists; objects/list must offer them so clients subscribe.
        def add_ace(status, is_subscription_update=False, requested=None):
            heaters = status["heaters"]
            heaters["available_heaters"] = heaters["available_heaters"] + ["heater_generic mmu0"]
            heaters["available_sensors"] = heaters["available_sensors"] + [
                "heater_generic mmu0", "temperature_sensor mmu0_humidity"]
            return status
        self.kobra.status_patchers = [add_ace]

        objects, _requests = await self._objects_for(
            "KS1", "2.7.2.7",
            available_heaters=["heater_bed", "extruder"],
            available_sensors=["heater_bed", "extruder"],
        )

        self.assertEqual(objects.count("heater_generic mmu0"), 1)
        self.assertIn("temperature_sensor mmu0_humidity", objects)

    async def test_patcher_names_are_listed_when_the_heaters_answer_is_already_patched(self):
        # On the printer, patch_status_updates' wrapper patches the heaters
        # answer before objects/list sees it, so the ACE names arrive in the
        # reported lists already.
        def add_ace(status, is_subscription_update=False, requested=None):
            heaters = status["heaters"]
            for key in ("available_heaters", "available_sensors"):
                if "heater_generic mmu0" not in heaters[key]:
                    heaters[key] = heaters[key] + ["heater_generic mmu0"]
            return status
        self.kobra.status_patchers = [add_ace]

        objects, _requests = await self._objects_for(
            "KS1", "2.7.2.7",
            available_heaters=["heater_bed", "extruder", "heater_generic mmu0"],
            available_sensors=["heater_bed", "extruder", "heater_generic mmu0"],
        )

        self.assertEqual(objects.count("heater_generic mmu0"), 1)

    async def test_reported_sensors_no_patcher_added_are_not_listed(self):
        # Only names our patchers add are offered: subscribing to an object
        # GoKlipper does not really serve can panic it.
        objects, _requests = await self._objects_for(
            "KS1", "2.7.2.7",
            available_heaters=["heater_bed", "extruder"],
            available_sensors=["heater_bed", "extruder", "temperature_sensor box"],
        )

        self.assertNotIn("temperature_sensor box", objects)

    async def test_mmu_software_vars_is_listed_for_mainsail(self):
        # Mainsail's Tool Mapping dialog reads automap_strategy from this
        # object with no fallback, and only subscribes to listed objects (#239).
        objects, _requests = await self._objects_for("KS1", "2.7.2.7")

        self.assertIn("gcode_macro _MMU_SOFTWARE_VARS", objects)
        self.assertEqual(objects.count("gcode_macro _MMU_SOFTWARE_VARS"), 1)

    async def test_macro_matching_a_listed_name_is_not_listed_twice(self):
        # A user config could define the real Happy Hare macro; gcode/help
        # then reports it too, and Mainsail would see the object twice.
        objects, _requests = await self._objects_for(
            "KS1", "2.7.2.7",
            help_commands={"_MMU_SOFTWARE_VARS": "", "TEST_MACRO": "test"},
        )

        self.assertEqual(objects.count("gcode_macro _MMU_SOFTWARE_VARS"), 1)
        self.assertIn("gcode_macro TEST_MACRO", objects)


        objects, _requests = await self._objects_for(
            "KS1M",
            "2.7.1.4",
            heater_error=RuntimeError("query failed"),
        )

        self.assertNotIn("chamber_temp", objects)


class KobraMmuObjectStrippingTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_kobra_module()

    def setUp(self):
        self.klippy_connection_module = _build_klippy_connection_module()
        self.kobra = self.module.Kobra.__new__(self.module.Kobra)
        # Cache is valid for the next 100s, so is_goklipper_running()
        # short-circuits on the cached PID without scanning /proc.
        self.kobra._goklipper_next_check = time.time() + 100

    async def _install_fake_and_patch(self, goklipper_pid):
        self.kobra._goklipper_pid = goklipper_pid

        captured = {}

        async def fake_request_standard(me, web_request, timeout=None):
            captured['objects'] = dict(web_request.get_args()['objects'])
            return {"status": {}}

        self.klippy_connection_module.KlippyConnection._request_standard = fake_request_standard
        self.kobra.patch_objects_list()
        return captured

    async def test_mmu_and_mmu_machine_stripped_when_goklipper_running(self):
        captured = await self._install_fake_and_patch(goklipper_pid=12345)

        web_request = FakeObjectsWebRequest(
            "objects/subscribe",
            {"objects": {"mmu": None, "mmu_machine": None, "toolhead": None}},
        )
        result = await self.klippy_connection_module.KlippyConnection._request_standard(
            None, web_request
        )

        self.assertNotIn('mmu', captured['objects'])
        self.assertNotIn('mmu_machine', captured['objects'])
        self.assertIn('toolhead', captured['objects'])
        self.assertEqual(result, {"status": {}})

    async def test_mmu_software_vars_stripped_when_goklipper_running(self):
        captured = await self._install_fake_and_patch(goklipper_pid=12345)

        web_request = FakeObjectsWebRequest(
            "objects/subscribe",
            {"objects": {"gcode_macro _MMU_SOFTWARE_VARS": None, "toolhead": None}},
        )
        await self.klippy_connection_module.KlippyConnection._request_standard(None, web_request)

        self.assertNotIn('gcode_macro _MMU_SOFTWARE_VARS', captured['objects'])
        self.assertIn('toolhead', captured['objects'])

    async def test_patcher_heaters_stripped_when_goklipper_running(self):
        def patcher(status, is_subscription_update=False, requested=None):
            heaters = status["heaters"]
            heaters["available_heaters"].append("heater_generic mmu0")
            heaters["available_sensors"].extend(["heater_generic mmu0", "temperature_sensor mmu0_humidity"])
            return status
        self.kobra.status_patchers = [patcher]
        captured = await self._install_fake_and_patch(goklipper_pid=12345)

        web_request = FakeObjectsWebRequest(
            "objects/subscribe",
            {"objects": {"heater_generic mmu0": None, "temperature_sensor mmu0_humidity": None,
                         "heater_generic chamber": None, "extruder": None}},
        )
        await self.klippy_connection_module.KlippyConnection._request_standard(None, web_request)

        self.assertNotIn('heater_generic mmu0', captured['objects'])
        self.assertNotIn('temperature_sensor mmu0_humidity', captured['objects'])
        self.assertIn('heater_generic chamber', captured['objects'])
        self.assertIn('extruder', captured['objects'])

    async def test_mmu_objects_not_stripped_when_goklipper_not_running(self):
        captured = await self._install_fake_and_patch(goklipper_pid=None)

        web_request = FakeObjectsWebRequest(
            "objects/subscribe",
            {"objects": {"mmu": None, "mmu_machine": None}},
        )
        await self.klippy_connection_module.KlippyConnection._request_standard(None, web_request)

        self.assertIn('mmu', captured['objects'])
        self.assertIn('mmu_machine', captured['objects'])

    async def test_mmu_objects_not_stripped_for_unrelated_endpoint(self):
        captured = await self._install_fake_and_patch(goklipper_pid=12345)

        web_request = FakeObjectsWebRequest(
            "some/other/endpoint",
            {"objects": {"mmu": None}},
        )
        await self.klippy_connection_module.KlippyConnection._request_standard(None, web_request)

        self.assertIn('mmu', captured['objects'])


class GcodeScriptWebRequest:
    def __init__(self, script: str):
        self._args = {"script": script}

    def get_endpoint(self):
        return "gcode/script"

    def get_args(self):
        return self._args

    def get_str(self, name, default=None):
        return self._args.get(name, default)


class KobraGcodeHandlerSplitTests(unittest.IsolatedAsyncioTestCase):
    """Mainsail sends several commands as one gcode/script. kobra.py has to
    split them so each registered handler runs; otherwise only the first
    command is handled and the rest are lost (#239)."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_kobra_module()

    def setUp(self):
        self.klippy_connection_module = _build_klippy_connection_module()
        self.forwarded = []

        async def original_request(me, web_request):
            self.forwarded.append(web_request.get_args().get("script"))
            return "forwarded"

        self.klippy_connection_module.KlippyConnection.request = original_request

        apis_name = "testsupport.moonraker.components.klippy_apis"
        apis_module = types.ModuleType(apis_name)

        class KlippyAPI:
            async def run_gcode(me, script, default=None):
                return "forwarded"

        apis_module.KlippyAPI = KlippyAPI
        sys.modules[apis_name] = apis_module

        self.kobra = self.module.Kobra.__new__(self.module.Kobra)
        self.kobra.gcode_handlers = {}
        self.kobra._normalize_exclude_object_script = lambda script: script
        self.kobra._normalize_print_file_script = lambda script: script
        self.kobra.patch_gcode_handler()

        self.calls = []

        def recorder(name):
            async def handler(args, delegate):
                self.calls.append((name, dict(args)))
                return None
            return handler

        for name in ("MMU_TTG_MAP", "MMU_ENDLESS_SPOOL", "MMU_REMAP_TTG"):
            self.kobra.register_gcode_handler(name, recorder(name))

    async def _send(self, script):
        connection = self.klippy_connection_module.KlippyConnection()
        return await connection.request(GcodeScriptWebRequest(script))

    async def test_mainsail_tool_map_reset_runs_both_commands(self):
        # Exactly what Mainsail 2.17.0's Tool Mapping Reset sends.
        await self._send("MMU_TTG_MAP RESET=1\nMMU_ENDLESS_SPOOL RESET=1")

        self.assertEqual(self.calls, [
            ("MMU_TTG_MAP", {"RESET": "1"}),
            ("MMU_ENDLESS_SPOOL", {"RESET": "1"}),
        ])
        self.assertEqual(self.forwarded, [])

    async def test_mainsail_gate_pick_reaches_the_remap_handler(self):
        await self._send("MMU_REMAP_TTG TOOL=1 GATE=3 QUIET=1")

        self.assertEqual(self.calls, [
            ("MMU_REMAP_TTG", {"TOOL": "1", "GATE": "3", "QUIET": "1"}),
        ])
        self.assertEqual(self.forwarded, [])


class KobraStatusPatcherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_kobra_module()

    def setUp(self):
        self.kobra = self.module.Kobra.__new__(self.module.Kobra)
        # Kobra.status_patchers is a mutable CLASS-level default list;
        # shadow it with a fresh instance list so this test doesn't
        # leak patchers into other tests/instances.
        self.kobra.status_patchers = []

    def test_registered_patcher_receives_status_and_is_subscription_update(self):
        received = []

        def patcher(status, is_subscription_update, requested):
            received.append((status, is_subscription_update, requested))
            return status

        self.kobra.register_status_patcher(patcher)
        self.kobra.patch_status({"foo": "bar"}, is_subscription_update=True)

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][0], {"foo": "bar"})
        self.assertIs(received[0][1], True)
        # No request context: None means "caller does not know".
        self.assertIsNone(received[0][2])

    def test_patch_status_forwards_requested_objects(self):
        received = []
        self.kobra.register_status_patcher(
            lambda status, is_sub, requested: (received.append(requested), status)[1]
        )

        self.kobra.patch_status({}, requested={"print_stats"})
        self.kobra.patch_status({}, requested=())

        self.assertEqual(received, [{"print_stats"}, ()])

    def test_patch_status_defaults_is_subscription_update_to_false(self):
        received = []
        self.kobra.register_status_patcher(
            lambda status, is_sub, requested: (received.append(is_sub), status)[1]
        )

        self.kobra.patch_status({})

        self.assertEqual(received, [False])


class CountingGcodeFile:
    """Stands in for an open gcode file and counts how many lines were read."""

    def __init__(self, lines):
        self.lines = lines
        self.lines_read = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for line in self.lines:
            self.lines_read += 1
            yield line


class KobraExcludeObjectScanTests(unittest.TestCase):
    """Looking up exclude_object definitions must not read a whole gcode file (#111)."""

    FILE = 'Head+v4+plate_PETG_0.2_15h0m.gcode'
    HEADER = ['; generated by OrcaSlicer 2.4.0\n', '; HEADER_BLOCK_END\n', 'M190 S60\n']
    BODY = ['G1 X10 Y10 E0.5\n'] * 1000

    @classmethod
    def setUpClass(cls):
        cls.module = load_kobra_module()

    def setUp(self):
        self.kobra = self.module.Kobra.__new__(self.module.Kobra)
        self.kobra.status_patchers = []
        self.kobra.is_goklipper_running = lambda: True
        self.kobra._maybe_force_end_excluded_object = lambda status: None
        self.opened = []

    def _scan(self, lines):
        self.gcode = CountingGcodeFile(lines)

        def fake_open(path, *args, **kwargs):
            self.opened.append(path)
            return self.gcode

        isfile = mock.patch.object(self.module.os.path, 'isfile', return_value=True)
        opener = mock.patch('builtins.open', fake_open)
        return isfile, opener

    def _objects(self, lines):
        isfile, opener = self._scan(lines)
        with isfile, opener:
            self.kobra._set_exclude_object_file(self.FILE)
            return self.kobra._get_exclude_object_objects()

    def test_unlabeled_file_is_read_only_up_to_the_first_layer(self):
        lines = self.HEADER + [';LAYER_CHANGE\n', ';Z:0.2\n'] + self.BODY

        self.assertEqual(self._objects(lines), [])
        self.assertEqual(self.gcode.lines_read, len(self.HEADER) + 1)

    def test_cura_layer_marker_also_stops_the_scan(self):
        lines = self.HEADER + [';LAYER:0\n'] + self.BODY

        self.assertEqual(self._objects(lines), [])
        self.assertEqual(self.gcode.lines_read, len(self.HEADER) + 1)

    def test_file_without_layer_markers_stops_at_the_line_cap(self):
        cap = self.module.Kobra.EXCLUDE_OBJECT_SCAN_MAX_LINES
        lines = self.HEADER + ['G1 X10 Y10 E0.5\n'] * (cap + 1000)

        self.assertEqual(self._objects(lines), [])
        self.assertEqual(self.gcode.lines_read, cap + 1)

    def test_definitions_in_the_header_are_still_found(self):
        lines = self.HEADER + [
            'EXCLUDE_OBJECT_DEFINE NAME=cube_id_0_copy_0 CENTER=128,128 POLYGON=[[118,118],[138,118],[138,138],[118,138]]\n',
            'EXCLUDE_OBJECT_DEFINE NAME="spinner 2" CENTER=60.5,70\n',
            ';LAYER_CHANGE\n',
            'EXCLUDE_OBJECT_START NAME=cube_id_0_copy_0\n',
        ] + self.BODY

        objects = self._objects(lines)

        self.assertEqual(objects, [
            {'name': 'cube_id_0_copy_0', 'center': [128.0, 128.0],
             'polygon': [[118, 118], [138, 118], [138, 138], [118, 138]]},
            {'name': 'spinner 2', 'center': [60.5, 70.0]},
        ])
        self.assertEqual(self.gcode.lines_read, len(self.HEADER) + 3)

    def test_gcodes_directory_alone_does_not_replace_the_tracked_file(self):
        self._objects(self.HEADER + [';LAYER_CHANGE\n'])

        self.kobra._set_exclude_object_file('/useremain/app/gk/gcodes/')

        self.assertEqual(self.kobra._exclude_object_current_file, self.FILE)
        self.assertEqual(self.kobra._exclude_object_objects, [])

    def test_gcodes_directory_without_trailing_slash_does_not_replace_the_tracked_file(self):
        # GoKlipper reports virtual_sdcard.file_path as the bare directory, with
        # no trailing slash, once a print ends or is cancelled
        self._objects(self.HEADER + [';LAYER_CHANGE\n'])

        self.kobra._set_exclude_object_file('/useremain/app/gk/gcodes')

        self.assertEqual(self.kobra._exclude_object_current_file, self.FILE)
        self.assertEqual(self.kobra._exclude_object_objects, [])

    def test_status_updates_after_a_print_without_trailing_slash_read_the_file_once(self):
        # Same as the #111 reconnect loop, with the path exactly as GoKlipper
        # sends it. Without the fix the tracked file flips between the gcode and
        # the directory on every update and the header is re-read each time
        updates = [
            {
                'print_stats': {'filename': self.FILE},
                'virtual_sdcard': {'file_path': '/useremain/app/gk/gcodes'},
                'exclude_object': {'objects': [], 'excluded_objects': [], 'current_object': None},
            },
            {
                'print_stats': {'filename': self.FILE},
                'exclude_object': {'objects': [], 'excluded_objects': [], 'current_object': None},
            },
        ]

        isfile, opener = self._scan(self.HEADER + [';LAYER_CHANGE\n'] + self.BODY)
        with isfile, opener:
            for _ in range(5):
                for status in copy.deepcopy(updates):
                    self.kobra.patch_status(status, is_subscription_update=True)

        self.assertEqual(len(self.opened), 1)

    def test_mainsail_reconnects_after_a_print_read_the_file_once(self):
        # Every reconnect in the #111 log: print_stats still names the last file
        # while virtual_sdcard.file_path is just the gcodes directory
        reconnect = [
            {
                'print_stats': {'filename': self.FILE},
                'virtual_sdcard': {'file_path': '/useremain/app/gk/gcodes/'},
                'exclude_object': {'objects': [], 'excluded_objects': [], 'current_object': None},
            },
            {
                'print_stats': {'filename': self.FILE},
                'exclude_object': {'objects': [], 'excluded_objects': [], 'current_object': None},
            },
        ]

        isfile, opener = self._scan(self.HEADER + [';LAYER_CHANGE\n'] + self.BODY)
        with isfile, opener:
            for _ in range(5):
                for status in copy.deepcopy(reconnect):
                    self.kobra.patch_status(status, is_subscription_update=True)

        self.assertEqual(len(self.opened), 1)


class KobraRequestedObjectsTests(unittest.IsolatedAsyncioTestCase):
    """objects/query must return only what was asked for (issue #140)."""

    PANDA = {"webhooks": None, "virtual_sdcard": None, "print_stats": None,
             "extruder": None, "heater_bed": None, "gcode_macro _KNOMI_STATUS": None}

    @classmethod
    def setUpClass(cls):
        cls.module = load_kobra_module()

    def setUp(self):
        self.connection_module = _build_klippy_connection_module()
        self.kobra = self.module.Kobra.__new__(self.module.Kobra)
        self.kobra.status_patchers = []

        # Behaves like MmuAcePatcher: adds mmu objects only when asked.
        def mmu_patcher(status, is_sub, requested):
            for name in ("mmu", "mmu_machine"):
                if requested is None or name in requested:
                    status[name] = {"from": "patcher"}
            return status
        self.kobra.register_status_patcher(mmu_patcher)

    async def _call(self, endpoint, objects, inner):
        self.connection_module.KlippyConnection.request = inner
        self.kobra.patch_requested_objects()
        conn = self.connection_module.KlippyConnection()
        request = FakeObjectsWebRequest(endpoint, {"objects": dict(objects)})
        return await self.connection_module.KlippyConnection.request(conn, request)

    @staticmethod
    def _inner_returning(extra):
        async def inner(me, web_request):
            names = list(web_request.get_args().get("objects", {}))
            status = {name: {} for name in names}
            status.update(extra)
            return {"status": status, "eventtime": 1.0}
        return inner

    async def test_query_drops_objects_the_client_did_not_ask_for(self):
        inner = self._inner_returning({"idle_timeout": {"state": "printing"}})
        result = await self._call("objects/query", self.PANDA, inner)

        self.assertEqual(set(result["status"]), set(self.PANDA))
        self.assertNotIn("idle_timeout", result["status"])
        self.assertNotIn("mmu", result["status"])
        self.assertNotIn("mmu_machine", result["status"])

    async def test_query_still_returns_mmu_when_requested(self):
        inner = self._inner_returning({})
        result = await self._call("objects/query", {"mmu": None, "print_stats": None}, inner)

        self.assertEqual(result["status"]["mmu"], {"from": "patcher"})
        self.assertNotIn("mmu_machine", result["status"])

    async def test_requested_names_are_captured_before_inner_patches_edit_them(self):
        # patch_bed_mesh deletes bed_mesh from the request before gklib sees
        # it and adds it back to the result. Pruning against the edited list
        # would throw the heightmap away.
        async def inner(me, web_request):
            del web_request.get_args()["objects"]["bed_mesh"]
            return {"status": {"bed_mesh": {"profile_name": "default"}, "print_stats": {}}}

        result = await self._call("objects/query", {"bed_mesh": None, "print_stats": None}, inner)
        self.assertEqual(result["status"]["bed_mesh"], {"profile_name": "default"})

    async def test_subscribe_is_not_pruned_but_mmu_still_needs_requesting(self):
        inner = self._inner_returning({"idle_timeout": {"state": "printing"}})

        plain = await self._call("objects/subscribe", {"print_stats": None}, inner)
        self.assertIn("idle_timeout", plain["status"])
        self.assertNotIn("mmu", plain["status"])

        with_mmu = await self._call("objects/subscribe", {"print_stats": None, "mmu": None}, inner)
        self.assertEqual(with_mmu["status"]["mmu"], {"from": "patcher"})

    async def test_other_endpoints_are_left_untouched(self):
        async def inner(me, web_request):
            return {"status": {"anything": 1}}
        self.connection_module.KlippyConnection.request = inner
        self.kobra.patch_requested_objects()
        conn = self.connection_module.KlippyConnection()
        request = FakeObjectsWebRequest("gcode/script", {"script": "G28"})
        result = await self.connection_module.KlippyConnection.request(conn, request)
        self.assertEqual(result, {"status": {"anything": 1}})

class FakeMqttClient:
    """paho client stand-in: the first loop() runs on_connect, with a refusal
    when `refuse` is set (135, Not authorized). With `lost`, the broker has
    closed the socket: loop() returns MQTT_ERR_CONN_LOST at once, like paho."""
    instances: list = []
    refuse = False
    lost = False

    def __init__(self, protocol=None):
        self.protocol = protocol
        self.on_connect = None
        self.on_message = None
        self.subscribed = []
        self.login = None
        self.address = None
        self.published = []
        self.connected = False
        self.loops = 0
        FakeMqttClient.instances.append(self)

    def username_pw_set(self, username, password):
        self.login = (username, password)

    def connect(self, host, port):
        self.address = (host, port)

    def subscribe(self, topic):
        self.subscribed.append(topic)

    def publish(self, topic, payload=None, qos=0):
        self.published.append((topic, qos))

    def loop(self, timeout=None):
        self.loops += 1
        if self.lost:
            return 7
        if not self.connected:
            self.connected = True
            if self.on_connect is not None:
                self.on_connect(self, None, None, 135 if self.refuse else 0, None)
        elif self.on_message is not None:
            self.on_message(self, None, types.SimpleNamespace(payload=b'{"state": "printing"}'))
        return 0

    def disconnect(self):
        pass


def fake_paho():
    # kobra binds the paho stub module at import; local_mqtt imports it lazily.
    return mock.patch.multiple(sys.modules["paho.mqtt.client"], create=True,
                               Client=FakeMqttClient, MQTTv5=5, MQTT_ERR_SUCCESS=0)


class KobraLocalMqttTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_kobra_module()

    def _kobra(self, remote_mode="lan", username="user"):
        kobra = self.module.Kobra.__new__(self.module.Kobra)
        kobra.server = DummyServer()
        kobra.KOBRA_MODEL_ID = "20025"
        kobra.KOBRA_DEVICE_ID = "dev1"
        kobra.MQTT_USERNAME = username
        kobra.MQTT_PASSWORD = "pass"
        kobra.get_remote_mode = lambda: remote_mode
        kobra.get_app_property = lambda app, prop: "false"
        return kobra

    def test_mqtt_target(self):
        local_mqtt = sys.modules["testsupport.moonraker.components.local_mqtt"]
        MqttTarget = local_mqtt.MqttTarget
        cases = {
            "lan": (self._kobra(), MqttTarget("20025", "dev1", local_mqtt.local_broker("user", "pass"))),
            "cloud": (self._kobra(remote_mode="cloud"), None),
            "no login": (self._kobra(username=None), None),
        }
        for name, (kobra, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(kobra.mqtt_target(), expected)

    def test_commands_go_to_local_broker(self):
        print_topic = "anycubic/anycubicCloud/v1/slicer/printer/20025/dev1/print"
        cases = {
            "print": (lambda kobra, target: kobra.mqtt_print_file("a.gcode", target),
                      ["anycubic/anycubicCloud/v1/printer/public/20025/dev1/print/report"]),
            "stop": (lambda kobra, target: kobra.mqtt_stop_print(target), []),
        }
        for name, (send, subscribed) in cases.items():
            with self.subTest(name):
                kobra = self._kobra()
                FakeMqttClient.instances = []
                with fake_paho():
                    send(kobra, kobra.mqtt_target())

                client, = FakeMqttClient.instances
                self.assertEqual(client.address, ("127.0.0.1", 2883))
                self.assertEqual(client.login, ("user", "pass"))
                self.assertEqual(client.subscribed, subscribed)
                self.assertEqual(client.published, [(print_topic, 1)])

    def test_broker_trouble_fails_the_command_at_once(self):
        # A refused login must not pass for a sent cancel (the print would go
        # on), and a closed socket must not spin paho's loop until the timeout
        commands = {
            "print": lambda kobra, target: kobra.mqtt_print_file("a.gcode", target),
            "stop": lambda kobra, target: kobra.mqtt_stop_print(target),
        }
        for trouble in ("refuse", "lost"):
            for name, send in commands.items():
                with self.subTest(trouble=trouble, command=name):
                    kobra = self._kobra()
                    FakeMqttClient.instances = []
                    with fake_paho(), mock.patch.object(FakeMqttClient, trouble, True):
                        with self.assertRaises(RuntimeError):
                            send(kobra, kobra.mqtt_target())

                    client, = FakeMqttClient.instances
                    self.assertEqual(client.published, [])
                    self.assertLessEqual(client.loops, 2)


if __name__ == "__main__":
    unittest.main()
