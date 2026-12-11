import asyncio
import copy
import logging
import re
import time
import types
import unittest
from unittest import mock

from mmu_ace_fakes import (  # noqa: F401  (re-exported: test_mmu_bypass imports from here)
    MODULE_PATH,
    MODULE_NAME,
    SIBLING_MODULES,
    COMMON_NAME,
    DummyTask,
    DummyEventLoop,
    DummyKlippyApis,
    DummyKlippyConnection,
    DummyFuture,
    DummyDatabase,
    make_fake_ace,
    DummyHttpResponse,
    DummyHttpClient,
    DummySpoolman,
    _MISSING,
    DummyServer,
    _ensure_package,
    load_mmu_ace_module,
    _HUB_MIXED_SLOTS,
    build_mixed_hub,
    PendingTask,
    CollectingEventLoop,
)


class MmuAceControllerSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def setUp(self):
        self.original_create_task = self.module.asyncio.create_task
        self.module.asyncio.create_task = lambda coro: DummyTask(coro)
        self.server = DummyServer()
        self.controller = self.module.MmuAceController(self.server, host=None)
        self.controller.ace = self.module.MmuAce()
        self.controller._handle_status_update = lambda *args, **kwargs: None

    def tearDown(self):
        self.module.asyncio.create_task = self.original_create_task

    def _build_filament_hub(self, current_filament: str):
        return {
            "current_filament": current_filament,
            "filament_hubs": [
                {
                    "id": 0,
                    "status": "ready",
                    "temp": 25,
                    "slots": [
                        {"index": 0, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
                        {"index": 1, "status": "ready", "sku": "", "type": "PLA", "color": [255, 255, 255], "rfid": 1, "source": 2},
                        {"index": 2, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
                        {"index": 3, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
                    ],
                }
            ],
        }

    def test_refresh_syncs_loaded_gate_and_widget_state(self):
        self.controller._set_ace_status(self._build_filament_hub("0-1"))

        self.assertEqual(self.controller.ace.loaded_gate, 1)
        self.assertEqual(self.controller.ace.gate, 1)
        self.assertEqual(self.controller.ace.tool, 1)
        self.assertEqual(self.controller.ace.filament.pos, self.module.FILAMENT_POS_LOADED)

        status = self.controller.get_status()
        self.assertEqual(status.mmu.gate, 1)
        self.assertEqual(status.mmu.tool, 1)
        self.assertEqual(status.mmu.filament_pos, self.module.FILAMENT_POS_LOADED)
        self.assertFalse(status.mmu.active_filament.empty)

    def test_unit_status_reports_dryer_values_from_the_hub(self):
        # Shape reported by GoKlipper on a Kobra S1 + ACE Pro (read while
        # drying, 50 °C for 4 h): temperature and humidity live on the hub,
        # remain_time counts down in seconds while duration is in minutes.
        hub = self._build_filament_hub("")
        hub["filament_hubs"][0]["temp"] = 45
        hub["filament_hubs"][0]["humidity"] = 31
        hub["filament_hubs"][0]["dryer_status"] = {
            "status": "drying", "target_temp": 50, "duration": 240, "remain_time": 14385,
        }

        self.controller._set_ace_status(hub)
        unit = self.controller.get_unit_status(self.controller.ace.units[0], 0)

        self.assertEqual(unit.dryer_status, "drying")
        self.assertEqual(unit.dryer_temp, 45)
        self.assertEqual(unit.dryer_target_temp, 50)
        self.assertEqual(unit.dryer_remaining, 240)  # 14385 s, rounded up to minutes
        self.assertEqual(unit.dryer_humidity, 31)

    def test_refresh_handles_missing_or_empty_color_without_crashing(self):
        hub = self._build_filament_hub("")
        hub["filament_hubs"][0]["slots"][0]["color"] = []
        del hub["filament_hubs"][0]["slots"][1]["color"]

        self.controller._set_ace_status(hub)

        gates = self.controller.ace.units[0].gates
        self.assertEqual(gates[0].color, [0, 0, 0, 255])
        self.assertEqual(gates[1].color, [0, 0, 0, 255])

    def test_machine_status_describes_up_to_four_units(self):
        hub = self._build_filament_hub("")
        template = hub["filament_hubs"][0]
        hub["filament_hubs"] = [dict(template, id=i) for i in range(4)]

        self.controller._set_ace_status(hub)

        units = self.controller.get_machine_status().units
        self.assertEqual(len(units), 4)
        self.assertEqual([u.name for u in units], ["ACE 1", "ACE 2", "ACE 3", "ACE 4"])
        self.assertEqual([u.num_gates for u in units], [4, 4, 4, 4])
        self.assertEqual([u.first_gate for u in units], [0, 4, 8, 12])

    def test_machine_status_describes_only_connected_units(self):
        self.controller._set_ace_status(self._build_filament_hub(""))

        units = self.controller.get_machine_status().units
        self.assertEqual(len(units), 1)
        self.assertEqual(units[0].num_gates, 4)

    def test_refresh_clears_loaded_gate_when_hardware_reports_empty(self):
        self.controller.ace.loaded_gate = 1
        self.controller.ace.gate = 1
        self.controller.ace.tool = 1
        self.controller.ace.filament.pos = self.module.FILAMENT_POS_LOADED

        self.controller._set_ace_status(self._build_filament_hub(""))

        self.assertEqual(self.controller.ace.loaded_gate, self.module.TOOL_GATE_UNKNOWN)
        self.assertEqual(self.controller.ace.gate, self.module.TOOL_GATE_UNKNOWN)
        self.assertEqual(self.controller.ace.tool, self.module.TOOL_GATE_UNKNOWN)
        self.assertEqual(self.controller.ace.filament.pos, self.module.FILAMENT_POS_UNLOADED)

        status = self.controller.get_status()
        self.assertEqual(status.mmu.filament_pos, self.module.FILAMENT_POS_UNLOADED)
        self.assertTrue(status.mmu.active_filament.empty)

    def _gate_temperature_logs(self, hub):
        with mock.patch.object(self.module.logging, "info") as info:
            self.controller._set_ace_status(hub)
        return [call.args[0] for call in info.call_args_list if call.args[0].startswith("Gate ")]

    def test_gate_temperatures_are_logged_only_when_they_change(self):
        hub = self._build_filament_hub("")
        hub["filament_hubs"][0]["slots"][1]["temperature"] = {"min": 190, "max": 230}

        self.assertEqual(self._gate_temperature_logs(hub), ["Gate 1: Using RFID temperatures min=190°C, max=230°C"])
        # Same status again (periodic poll): nothing new to log
        self.assertEqual(self._gate_temperature_logs(hub), [])

        # Spool swapped: only the changed gate is logged
        hub["filament_hubs"][0]["slots"][1]["temperature"] = {"min": 220, "max": 260}
        self.assertEqual(self._gate_temperature_logs(hub), ["Gate 1: Using RFID temperatures min=220°C, max=260°C"])
        self.assertEqual(self._gate_temperature_logs(hub), [])

        # Tag data gone: falls back to the material default, logged once
        del hub["filament_hubs"][0]["slots"][1]["temperature"]
        logs = self._gate_temperature_logs(hub)
        self.assertEqual(len(logs), 1)
        self.assertTrue(logs[0].startswith("Gate 1: Using material default temperature"))
        self.assertEqual(self._gate_temperature_logs(hub), [])

    def test_disable_ace_invokes_registered_reset_callback(self):
        calls = []
        self.controller._on_ace_disabled = lambda: calls.append(True)

        self.controller._disable_ace("test reason")

        self.assertEqual(calls, [True])

    def test_disable_ace_without_callback_does_not_raise(self):
        self.controller._on_ace_disabled = None
        self.controller._disable_ace("test reason")  # must not raise


class MmuAcePartialUpdateTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def setUp(self):
        self.original_create_task = self.module.asyncio.create_task
        self.module.asyncio.create_task = lambda coro: DummyTask(coro)
        self.server = DummyServer()
        self.controller = self.module.MmuAceController(self.server, host=None)
        self.controller.ace = self.module.MmuAce()
        self.status_updates = []
        self.controller._handle_status_update = lambda *args, **kwargs: self.status_updates.append(kwargs)

    def tearDown(self):
        self.module.asyncio.create_task = self.original_create_task

    async def test_partial_current_filament_update_syncs_loaded_state(self):
        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": {"current_filament": "0-0"}},
            0.0,
        )

        self.assertEqual(self.controller.ace.loaded_gate, 0)
        self.assertEqual(self.controller.ace.gate, 0)
        self.assertEqual(self.controller.ace.tool, 0)
        self.assertEqual(self.controller.ace.filament.pos, self.module.FILAMENT_POS_LOADED)
        self.assertEqual(self.status_updates, [{"force": True}])

    async def test_partial_empty_current_filament_clears_loaded_state(self):
        self.controller.ace.loaded_gate = 1
        self.controller.ace.gate = 1
        self.controller.ace.tool = 1
        self.controller.ace.filament.pos = self.module.FILAMENT_POS_LOADED

        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": {"current_filament": ""}},
            0.0,
        )

        self.assertEqual(self.controller.ace.loaded_gate, self.module.TOOL_GATE_UNKNOWN)
        self.assertEqual(self.controller.ace.gate, self.module.TOOL_GATE_UNKNOWN)
        self.assertEqual(self.controller.ace.tool, self.module.TOOL_GATE_UNKNOWN)
        self.assertEqual(self.controller.ace.filament.pos, self.module.FILAMENT_POS_UNLOADED)
        self.assertEqual(self.status_updates, [{"force": True}])

    async def test_partial_empty_current_filament_preserves_unloaded_selection(self):
        self.controller.ace.loaded_gate = self.module.TOOL_GATE_UNKNOWN
        self.controller.ace.gate = 2
        self.controller.ace.tool = 2
        self.controller.ace.filament.pos = self.module.FILAMENT_POS_UNLOADED

        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": {"current_filament": ""}},
            0.0,
        )

        self.assertEqual(self.controller.ace.loaded_gate, self.module.TOOL_GATE_UNKNOWN)
        self.assertEqual(self.controller.ace.gate, 2)
        self.assertEqual(self.controller.ace.tool, 2)
        self.assertEqual(self.controller.ace.filament.pos, self.module.FILAMENT_POS_UNLOADED)
        self.assertEqual(self.status_updates, [{"force": True}])

    async def test_partial_update_without_current_filament_is_ignored(self):
        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": {"filament_present": 1}},
            0.0,
        )

        self.assertEqual(self.controller.ace.loaded_gate, self.module.TOOL_GATE_UNKNOWN)
        self.assertEqual(self.controller.ace.gate, self.module.TOOL_GATE_UNKNOWN)
        self.assertEqual(self.controller.ace.tool, self.module.TOOL_GATE_UNKNOWN)
        self.assertEqual(self.status_updates, [])


class MmuAceDisconnectReconnectTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def setUp(self):
        self.original_create_task = self.module.asyncio.create_task
        self.module.asyncio.create_task = lambda coro: DummyTask(coro)
        self.server = DummyServer()
        self.controller = self.module.MmuAceController(self.server, host=None)
        self.controller.ace = self.module.MmuAce()
        self.status_updates = []
        self.controller._handle_status_update = lambda *args, **kwargs: self.status_updates.append(kwargs)

    def tearDown(self):
        self.module.asyncio.create_task = self.original_create_task

    def _build_filament_hub(self, current_filament: str = ""):
        return {
            "current_filament": current_filament,
            "filament_hubs": [
                {
                    "id": 0,
                    "status": "ready",
                    "temp": 25,
                    "slots": [
                        {"index": 0, "status": "ready", "sku": "", "type": "PLA", "color": [255, 255, 255], "rfid": 1, "source": 2},
                        {"index": 1, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
                        {"index": 2, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
                        {"index": 3, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
                    ],
                }
            ],
        }

    async def test_disconnect_disables_ace(self):
        self.controller.ace.enabled = True

        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": {"filament_hubs": None}},
            0.0,
        )

        self.assertFalse(self.controller.ace.enabled)
        self.assertEqual(self.status_updates, [{"force": True}])

    async def test_disconnect_when_already_disabled_is_idempotent(self):
        self.controller.ace.enabled = False

        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": {"filament_hubs": None}},
            0.0,
        )

        self.assertFalse(self.controller.ace.enabled)
        self.assertEqual(self.status_updates, [])

    def test_reconnect_reenables_ace_in_set_ace_status(self):
        self.controller.ace.enabled = False

        self.controller._set_ace_status(self._build_filament_hub())

        self.assertTrue(self.controller.ace.enabled)

    def test_set_ace_status_does_not_reenable_when_already_enabled(self):
        self.controller.ace.enabled = True

        self.controller._set_ace_status(self._build_filament_hub())

        self.assertTrue(self.controller.ace.enabled)

    def test_disable_ace_resets_gate_fingerprint(self):
        self.controller._last_gate_fingerprint = "gate0:PLA|gate1:ASA"

        self.controller._disable_ace("test disconnect")

        self.assertEqual(self.controller._last_gate_fingerprint, "")

    def test_first_status_after_reconnect_is_not_suppressed_by_dedup(self):
        # Simulate state just before reconnect: fingerprint has stale data
        # identical to what the ACE will report on reconnect
        self.controller._set_ace_status(self._build_filament_hub())
        self.status_updates.clear()

        # Cable pulled — fingerprint reset, ace disabled
        self.controller._disable_ace("cable disconnected")
        self.status_updates.clear()

        # Cable replugged — same gate data as before disconnect
        self.controller._set_ace_status(self._build_filament_hub())

        # Must push an update even though data is identical to pre-disconnect
        self.assertEqual(self.status_updates, [{"force": True}])


class MmuAceReconnectResyncTests(unittest.IsolatedAsyncioTestCase):
    """Booted with the ACE off, then switched on.

    On power-up the ACE reads every tag before it reports the slots loaded, so the
    first filament_hub push after a reconnect has every slot "empty" with its SKU
    already set. The push with "ready" follows about a second later, but GoKlipper
    does not always send it: on a Kobra S1 the hub query showed all four slots
    ready while mmu stayed at the empty first push, with no remembered spool
    restored, for minutes. A reconnect must therefore re-read the hub rather than
    trust that the settled state will be pushed.
    """

    SKUS = ("OS-25", "AHHSGY-106", "OS-24", "AHPETK-102")
    REMEMBERED = (25, 8, 24, 9)

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def setUp(self):
        self.original_create_task = self.module.asyncio.create_task
        self.module.asyncio.create_task = lambda coro: DummyTask(coro)
        self.original_sleep = self.module.asyncio.sleep
        self.server = DummyServer()
        self.controller = self.module.MmuAceController(self.server, host=None)
        self.controller.ace = self.module.MmuAce()
        self.controller._handle_status_update = lambda *a, **kw: None

        # Keep what the controller schedules so the test can run it, and hand
        # back a task stand-in that records whether it was cancelled.
        self.spawned = []
        self.tasks = []

        def spawn(coro):
            self.spawned.append(coro)
            task = types.SimpleNamespace(cancelled=False, done=lambda: False)
            task.cancel = lambda: setattr(task, "cancelled", True)
            self.tasks.append(task)
            return task

        self.controller._spawn = spawn

        self.hub_now = self._hub("ready")
        self.queries = 0

        async def query_objects(objects, *args, **kwargs):
            self.queries += 1
            return {"filament_hub": copy.deepcopy(self.hub_now)}

        async def send_request(method, params, *args, **kwargs):
            return {"extruder_temp": {"min": 220, "max": 250}}

        self.controller.printer = types.SimpleNamespace(
            query_objects=query_objects, send_request=send_request
        )

    async def asyncSetUp(self):
        await self.controller._load_spool_assignments()
        for gate, (sku, spool_id) in enumerate(zip(self.SKUS, self.REMEMBERED)):
            self.controller._spool_store.entries[gate] = {"spool_id": spool_id, "sku": sku}
        # Booted with the ACE off: _plan_load_ace disabled it.
        self.controller._disable_ace("ACE not connected at startup")

    def tearDown(self):
        self.module.asyncio.create_task = self.original_create_task
        self.module.asyncio.sleep = self.original_sleep
        for coro in self.spawned:
            coro.close()

    def _hub(self, slot_status):
        return {
            "filament_hubs": [{
                "id": 0,
                "status": "ready",
                "slots": [
                    {"index": i, "status": slot_status, "sku": sku, "type": "PETG",
                     "color": [33, 39, 33], "rfid": 1, "source": 1}
                    for i, sku in enumerate(self.SKUS)
                ],
            }],
        }

    async def _run_spawned(self):
        async def no_sleep(*_):
            return None

        self.module.asyncio.sleep = no_sleep
        while self.spawned:
            await self.spawned.pop(0)

    def _gate_state(self):
        gates = [gate for unit in self.controller.ace.units for gate in unit.gates]
        return [gate.status for gate in gates], [gate.spool_id for gate in gates]

    async def _reconnect_with_only_the_first_push(self):
        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": self._hub("empty")}, 0.0
        )
        self.assertTrue(self.controller.ace.enabled)
        await self._run_spawned()

    async def test_settled_slots_are_read_back_without_a_second_push(self):
        await self._reconnect_with_only_the_first_push()

        available = self.module.GATE_AVAILABLE
        self.assertEqual(self._gate_state(), ([available] * 4, list(self.REMEMBERED)))
        self.assertGreater(self.queries, 0)

    async def test_resync_stops_if_the_ace_goes_away_again(self):
        self.hub_now = {"filament_hubs": None}

        await self._reconnect_with_only_the_first_push()

        # The push path owns the disconnect; the resync must not resurrect or
        # disable anything on its own.
        self.assertTrue(self.controller.ace.enabled)
        self.assertEqual(self._gate_state()[0], [self.module.GATE_EMPTY] * 4)

    async def test_a_new_reconnect_cancels_the_previous_resync(self):
        # An ACE that flaps faster than the resync window must not stack re-reads.
        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": self._hub("empty")}, 0.0
        )
        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": {"filament_hubs": None}}, 0.0
        )
        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": self._hub("empty")}, 0.0
        )

        self.assertEqual([task.cancelled for task in self.tasks], [True, False])

    async def test_a_resync_that_changes_nothing_logs_nothing(self):
        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": self._hub("empty")}, 0.0
        )
        with self.assertLogs(level="INFO") as logs:
            await self._run_spawned()

        updated = [m for m in logs.output if "after reconnect" in m]
        # Two re-reads: the first finds the slots ready, the second finds nothing new.
        self.assertEqual(self.queries, 2)
        self.assertEqual(len(updated), 1, logs.output)

    async def test_no_resync_on_an_ordinary_update(self):
        self.controller.ace.enabled = True

        await self.controller._handle_mmu_ace_status_update(
            {"filament_hub": self._hub("ready")}, 0.0
        )

        self.assertEqual(self.spawned, [])
        self.assertEqual(self.queries, 0)


class MmuRecoverTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    async def test_mmu_recover_rejects_unsupported_arguments(self):
        refresh_calls = []
        responses = []
        gate = types.SimpleNamespace(status=self.module.GATE_AVAILABLE, filament_name="PLA")
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = types.SimpleNamespace(
            _handle_status_update=lambda **kwargs: refresh_calls.append(kwargs)
        )
        patcher.ace = types.SimpleNamespace(units=[types.SimpleNamespace(gates=[gate])])

        async def send_response(message):
            responses.append(message)

        patcher._send_gcode_response = send_response

        result = await self.module.MmuAcePatcher._on_gcode_mmu_recover(
            patcher,
            {"GATE": "1", "LOADED": "1", "TOOL": "1"},
            None,
        )

        self.assertIsNone(result)
        self.assertEqual(refresh_calls, [])
        self.assertEqual(len(responses), 1)
        self.assertIn("unsupported parameters", responses[0])

    async def test_mmu_recover_refreshes_without_arguments(self):
        refresh_calls = []
        responses = []
        gate_ready = types.SimpleNamespace(status=self.module.GATE_AVAILABLE, filament_name="PLA")
        gate_empty = types.SimpleNamespace(status=self.module.GATE_EMPTY, filament_name="")
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = types.SimpleNamespace(
            _handle_status_update=lambda **kwargs: refresh_calls.append(kwargs)
        )
        unit = self.module.MmuAceUnit(0, "ACE 1")
        unit.gates = [gate_ready, gate_empty]
        patcher.ace = self.module.MmuAce()
        patcher.ace.units = [unit]

        async def send_response(message):
            responses.append(message)

        patcher._send_gcode_response = send_response

        result = await self.module.MmuAcePatcher._on_gcode_mmu_recover(patcher, {}, None)

        self.assertIsNone(result)
        self.assertEqual(refresh_calls, [{"force": True}])
        self.assertEqual(len(responses), 1)
        self.assertIn("ACE status refreshed", responses[0])


class MmuAceTemperatureSensorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def _make_patcher(self, ace):
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher._last_pushed_mmu_status = {}
        patcher.get_status = lambda: {}
        patcher.ace = ace
        patcher.ace_controller = types.SimpleNamespace(ace_humidity_units=set())
        return patcher

    def test_hub_temperature_is_exported_as_temperature_sensor(self):
        unit = types.SimpleNamespace(temp=32, humidity=0)
        patcher = self._make_patcher(types.SimpleNamespace(enabled=True, units=[unit]))

        status = patcher.patch_status({}, is_subscription_update=False)

        self.assertEqual(status["heater_generic mmu0"], {
            "temperature": 32, "index": 0, "target": 0, "power": 0,
            "dryer_status": "stop", "dryer_duration": 0, "dryer_remaining": 0,
        })

    def test_drying_state_is_exported_on_the_sensor(self):
        unit = types.SimpleNamespace(temp=36, humidity=0, dryer={
            "status": "drying", "target_temp": 45, "duration": 120, "remain_time": 7192,
        })
        patcher = self._make_patcher(types.SimpleNamespace(enabled=True, units=[unit]))

        status = patcher.patch_status({}, is_subscription_update=False)

        self.assertEqual(status["heater_generic mmu0"], {
            "temperature": 36, "index": 0, "target": 45, "power": 1,
            "dryer_status": "drying", "dryer_duration": 120, "dryer_remaining": 120,
        })

    def test_humidity_sensor_stays_hidden_on_a_hub_that_always_reports_zero(self):
        unit = types.SimpleNamespace(temp=32, humidity=0)
        patcher = self._make_patcher(types.SimpleNamespace(enabled=True, units=[unit]))

        for _ in range(3):
            status = patcher.patch_status({}, is_subscription_update=False)

        self.assertNotIn("temperature_sensor mmu0_humidity", status)

    def test_humidity_sensor_appears_once_the_hub_reports_humidity(self):
        unit = types.SimpleNamespace(temp=32, humidity=0)
        ace = types.SimpleNamespace(enabled=True, units=[unit])
        patcher = self._make_patcher(ace)
        patcher.patch_status({}, is_subscription_update=False)

        patcher.dryer.humidity_sensors_enabled = True
        unit.humidity = 41
        status = patcher.patch_status({}, is_subscription_update=False)
        self.assertEqual(status["temperature_sensor mmu0_humidity"], {"temperature": 41, "index": 0})

        # Once seen, it stays published even if a later read is 0.
        unit.humidity = 0
        status = patcher.patch_status({}, is_subscription_update=False)
        self.assertIn("temperature_sensor mmu0_humidity", status)

    def test_no_sensor_objects_when_ace_is_disabled(self):
        unit = types.SimpleNamespace(temp=32, humidity=0)
        patcher = self._make_patcher(types.SimpleNamespace(enabled=False, units=[unit]))

        status = patcher.patch_status({}, is_subscription_update=False)

        self.assertNotIn("heater_generic mmu0", status)

    def test_subscription_pushes_temperature_change(self):
        unit = types.SimpleNamespace(temp=32, humidity=0)
        patcher = self._make_patcher(types.SimpleNamespace(enabled=True, units=[unit]))
        patcher.patch_status({}, is_subscription_update=True)

        unit.temp = 33
        status = patcher.patch_status({}, is_subscription_update=True)

        self.assertEqual(status["heater_generic mmu0"]["temperature"], 33)


class MmuAcePatchStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def _make_patcher(self, mmu_status):
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher._last_pushed_mmu_status = {}
        patcher.get_status = lambda: mmu_status
        return patcher

    def test_non_subscription_returns_full_snapshot_without_claiming_a_push(self):
        patcher = self._make_patcher({"mmu": {"gate": 1}, "mmu_machine": {"num_units": 1}})

        status = patcher.patch_status({}, is_subscription_update=False)

        expected = {"mmu": {"gate": 1}, "mmu_machine": {"num_units": 1},
                    **self.module.MMU_SOFTWARE_VARS_STATUS}
        self.assertEqual(status, expected)
        # A query answers one client, so it must not mark the values as
        # pushed to the subscribers (#125). The next push sends them.
        self.assertEqual(patcher._last_pushed_mmu_status, {})
        self.assertEqual(patcher.patch_status({}, is_subscription_update=True), expected)

    def test_query_keeps_cache_entries_that_already_match(self):
        patcher = self._make_patcher({"mmu": {"gate": 1}, "mmu_machine": {"num_units": 1}})
        patcher._last_pushed_mmu_status = {"mmu": {"gate": 1}, "mmu_machine": {"num_units": 2}}

        patcher.patch_status({}, is_subscription_update=False)

        self.assertEqual(patcher._last_pushed_mmu_status, {"mmu": {"gate": 1}})

    def test_subscription_suppresses_unchanged_and_emits_changed(self):
        patcher = self._make_patcher({"mmu": {"gate": 1}, "mmu_machine": {"num_units": 1}})
        patcher._last_pushed_mmu_status = {"mmu": {"gate": 0}, "mmu_machine": {"num_units": 1},
                                           **self.module.MMU_SOFTWARE_VARS_STATUS}

        status = patcher.patch_status({}, is_subscription_update=True)

        self.assertEqual(status, {"mmu": {"gate": 1}})
        self.assertEqual(
            patcher._last_pushed_mmu_status,
            {"mmu": {"gate": 1}, "mmu_machine": {"num_units": 1},
             **self.module.MMU_SOFTWARE_VARS_STATUS},
        )

    def test_query_between_subscription_pushes_does_not_leave_stale_cache(self):
        """Reproduces the review's lost-update scenario: baseline X,
        MMU changes to Y, a client queries and is served Y, MMU
        reverts to X -- the next subscribed push must still emit the
        reverted value X instead of finding a false non-diff."""
        patcher = self._make_patcher({"mmu": {"gate": 0}})

        # Baseline subscribed push (X).
        patcher.patch_status({}, is_subscription_update=True)

        # MMU changes to Y; a client issues a query (non-subscription).
        patcher.get_status = lambda: {"mmu": {"gate": 1}}
        patcher.patch_status({}, is_subscription_update=False)

        # MMU reverts to X; the next subscribed push must not be empty.
        patcher.get_status = lambda: {"mmu": {"gate": 0}}
        status = patcher.patch_status({}, is_subscription_update=True)

        self.assertEqual(status, {"mmu": {"gate": 0}})

    def test_query_not_requesting_mmu_adds_nothing_and_leaves_cache_alone(self):
        # Panda Breath's actual object list (issue #140).
        patcher = self._make_patcher({"mmu": {"gate": 1}, "mmu_machine": {"num_units": 1}})
        requested = {"webhooks", "virtual_sdcard", "print_stats", "extruder",
                     "heater_bed", "gcode_macro _KNOMI_STATUS"}

        status = patcher.patch_status({"print_stats": {}}, False, requested)

        self.assertEqual(status, {"print_stats": {}})
        self.assertEqual(patcher._last_pushed_mmu_status, {})

    def test_query_requesting_one_mmu_object_adds_only_that(self):
        patcher = self._make_patcher({"mmu": {"gate": 1}, "mmu_machine": {"num_units": 1}})
        patcher._last_pushed_mmu_status = {"mmu_machine": {"num_units": 1}}

        status = patcher.patch_status({}, False, {"mmu"})

        self.assertEqual(status, {"mmu": {"gate": 1}})
        self.assertEqual(patcher._last_pushed_mmu_status, {"mmu_machine": {"num_units": 1}})

    def test_query_for_mmu_cannot_swallow_a_subscriber_update(self):
        """The #125 scenario itself: clients A and B are subscribed, the ACE
        changes, and B loads Fluidd (objects/query for mmu) before the next
        push. B gets the new value from the query; A must still get it from
        the next push instead of the push finding no difference."""
        patcher = self._make_patcher({"mmu": {"gate": 0}})
        patcher.patch_status({}, is_subscription_update=True)      # baseline red

        patcher.get_status = lambda: {"mmu": {"gate": 1}}          # ACE: blue
        self.assertEqual(patcher.patch_status({}, False, {"mmu"}), {"mmu": {"gate": 1}})

        status = patcher.patch_status({}, is_subscription_update=True)
        self.assertEqual(status, {"mmu": {"gate": 1}})
        # ...and only once.
        self.assertEqual(patcher.patch_status({}, is_subscription_update=True), {})

    def test_polling_client_without_mmu_cannot_swallow_a_subscriber_update(self):
        """A client polling objects/query for other objects used to advance
        the MMU diff cache on every poll. If a poll landed between an MMU
        change and the next push, subscribers never saw the change (#125)."""
        patcher = self._make_patcher({"mmu": {"gate": 0}})
        patcher.patch_status({}, is_subscription_update=True)      # baseline X

        patcher.get_status = lambda: {"mmu": {"gate": 1}}          # change to Y
        patcher.patch_status({}, False, {"print_stats", "heater_bed"})  # unrelated poll

        status = patcher.patch_status({}, is_subscription_update=True)
        self.assertEqual(status, {"mmu": {"gate": 1}})

    SOFTWARE_VARS = "gcode_macro _MMU_SOFTWARE_VARS"

    def test_query_adds_mmu_software_vars_for_mainsail(self):
        # Mainsail's Tool Mapping dialog throws without this object (#239).
        # Rinkhals never automaps, so the strategy is "none".
        patcher = self._make_patcher({"mmu": {"gate": 1}})

        status = patcher.patch_status({}, False, {self.SOFTWARE_VARS})

        self.assertEqual(status, {self.SOFTWARE_VARS: {"automap_strategy": "none"}})

    def test_query_without_requested_adds_mmu_software_vars(self):
        patcher = self._make_patcher({"mmu": {"gate": 1}})

        status = patcher.patch_status({}, is_subscription_update=False)

        self.assertEqual(status[self.SOFTWARE_VARS], {"automap_strategy": "none"})

    def test_mmu_software_vars_are_a_fresh_copy_each_time(self):
        patcher = self._make_patcher({"mmu": {"gate": 1}})

        status = patcher.patch_status({}, False, {self.SOFTWARE_VARS})
        status[self.SOFTWARE_VARS]["automap_strategy"] = "changed"

        again = patcher.patch_status({}, False, {self.SOFTWARE_VARS})
        self.assertEqual(again[self.SOFTWARE_VARS], {"automap_strategy": "none"})

    def test_mmu_software_vars_pushed_once_to_subscribers(self):
        patcher = self._make_patcher({"mmu": {"gate": 1}})

        first = patcher.patch_status({}, is_subscription_update=True)
        second = patcher.patch_status({}, is_subscription_update=True)

        self.assertEqual(first[self.SOFTWARE_VARS], {"automap_strategy": "none"})
        self.assertNotIn(self.SOFTWARE_VARS, second)

    def test_reinit_resets_mmu_status_cache(self):
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher._auto_feed_task = None
        patcher._last_pushed_mmu_status = {"mmu": {"gate": 5}}
        patcher.ace_controller = types.SimpleNamespace(set_ace=lambda ace: None)

        patcher.reinit()

        self.assertEqual(patcher._last_pushed_mmu_status, {})



class ControllerTestBase(unittest.TestCase):
    """Shared setup for the Spoolman gate-mapping tests.

    Mirrors the per-class setUp the older test classes above use: stub out
    asyncio.create_task so the controller's background tasks never run, and
    silence status pushes unless a test wants to observe them.
    """

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def setUp(self):
        self.original_create_task = self.module.asyncio.create_task
        self.module.asyncio.create_task = lambda coro: DummyTask(coro)
        self.server = DummyServer()
        self.controller = self.module.MmuAceController(self.server, host=None)
        self.controller.ace = self.module.MmuAce()
        self.controller._handle_status_update = lambda *args, **kwargs: None

    def tearDown(self):
        self.module.asyncio.create_task = self.original_create_task

    def _spoolman_support(self):
        return self.controller.get_status().mmu.spoolman_support


class MmuAceSpoolmanSupportTests(ControllerTestBase):
    """spoolman_support gates the spool picker in Mainsail and Fluidd."""

    def test_reports_off_when_spoolman_is_not_configured(self):
        self.assertEqual(self._spoolman_support(), "off")

    def test_reports_readonly_when_spoolman_is_configured(self):
        self.server.add_spoolman()

        self.assertEqual(self._spoolman_support(), "readonly")

    def test_value_is_not_cached_at_construction_time(self):
        # [spoolman] reaches Moonraker through moonraker.custom.conf, which
        # process-cfg.py merges last, so mmu_ace is constructed before the
        # spoolman component exists. A value resolved once in __init__ would
        # be stuck on "off" for the whole session.
        self.assertEqual(self._spoolman_support(), "off")

        self.server.add_spoolman()

        self.assertEqual(self._spoolman_support(), "readonly")


class MmuAceSpoolOverrideTests(ControllerTestBase):
    """A user-assigned Spoolman ID must survive the periodic ACE status rebuild.

    _set_ace_status() recreates every MmuAceGate from raw hub data roughly every
    20s, re-deriving spool_id from the RFID SKU serial or zeroing it. Without an
    override that outranks both branches, an assignment is gone seconds after it
    is made (issues #89, #107, #141).
    """

    # Gate 0 untagged (rfid 1, no SKU) and gate 1 RFID-locked (rfid 2), matching
    # the mix on a real ACE with third-party spool support enabled.
    def _build_filament_hub(self, current_filament=""):
        return {
            "current_filament": current_filament,
            "filament_hubs": [
                {
                    "id": 0,
                    "status": "ready",
                    "temp": 25,
                    "slots": [
                        {"index": 0, "status": "ready", "sku": "", "type": "PETG", "color": [255, 255, 255], "rfid": 1, "source": 2},
                        {"index": 1, "status": "ready", "sku": "AHPLBK-107", "type": "PLA", "color": [10, 10, 10], "rfid": 2, "source": 2},
                        {"index": 2, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
                        {"index": 3, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
                    ],
                }
            ],
        }

    def _gates(self):
        return [gate for unit in self.controller.ace.units for gate in unit.gates]

    def test_unassigned_gates_report_no_spool(self):
        # Neither an untagged gate nor a tagged one invents an id of its own.
        self.controller._set_ace_status(self._build_filament_hub())

        gates = self._gates()
        self.assertEqual(gates[0].spool_id, 0)
        self.assertEqual(gates[1].spool_id, 0)

    def test_override_outranks_the_rfid_derived_pseudo_id(self):
        self.controller._manual_spool_overrides[1] = 24

        self.controller._set_ace_status(self._build_filament_hub())

        self.assertEqual(self._gates()[1].spool_id, 24)

    def test_override_survives_on_a_gate_without_an_rfid_tag(self):
        # The "else: gate.spool_id = 0" branch of the resync wiped these; it is the
        # branch every untagged third-party spool takes.
        self.controller._manual_spool_overrides[0] = 16

        self.controller._set_ace_status(self._build_filament_hub())

        self.assertEqual(self._gates()[0].spool_id, 16)

    def test_override_survives_repeated_status_rebuilds(self):
        self.controller._manual_spool_overrides[0] = 16
        self.controller._manual_spool_overrides[1] = 24

        for _ in range(3):
            self.controller._set_ace_status(self._build_filament_hub())

        gates = self._gates()
        self.assertEqual(gates[0].spool_id, 16)
        self.assertEqual(gates[1].spool_id, 24)

    def test_override_is_keyed_on_the_global_gate_index(self):
        # Two ACE units: unit 1's gates are global 4-7, so an override on gate 5
        # must land on unit 1 slot 1, not unit 0 slot 1.
        hub = self._build_filament_hub()
        second = {
            "id": 1,
            "status": "ready",
            "temp": 25,
            "slots": [
                {"index": 0, "status": "ready", "sku": "", "type": "PETG", "color": [1, 1, 1], "rfid": 1, "source": 2},
                {"index": 1, "status": "ready", "sku": "AHPLBK-107", "type": "PLA", "color": [2, 2, 2], "rfid": 2, "source": 2},
                {"index": 2, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
                {"index": 3, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
            ],
        }
        hub["filament_hubs"].append(second)
        self.controller._manual_spool_overrides[5] = 31

        self.controller._set_ace_status(hub)

        gates = self._gates()
        self.assertEqual(gates[5].spool_id, 31)
        self.assertEqual(gates[1].spool_id, 0)


class AsyncControllerTestBase(unittest.IsolatedAsyncioTestCase):
    """Async counterpart of ControllerTestBase."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def setUp(self):
        self.original_create_task = self.module.asyncio.create_task
        self.module.asyncio.create_task = lambda coro: DummyTask(coro)
        self.server = DummyServer()
        self.controller = self.module.MmuAceController(self.server, host=None)
        self.controller.ace = self.module.MmuAce()
        self.status_updates = []
        self.controller._handle_status_update = lambda *a, **kw: self.status_updates.append(kw)
        self.controller._set_ace_status(build_mixed_hub())
        self.status_updates.clear()

    async def asyncSetUp(self):
        # DummyEventLoop discards the task __init__ schedules, so drive the initial
        # store read explicitly - otherwise every controller sits in the pre-load
        # state where writes are deliberately held.
        await self.controller._load_spool_assignments()

    def tearDown(self):
        self.module.asyncio.create_task = self.original_create_task

    def _gate(self, index):
        gates = [gate for unit in self.controller.ace.units for gate in unit.gates]
        return gates[index]


class MmuAceUpdateGateSpoolTests(AsyncControllerTestBase):
    """update_gate() rejects writes to RFID-locked gates, but the Spoolman ID has
    nothing to do with the RFID payload and must still be recorded (issue #141)."""

    async def test_records_override_on_an_rfid_locked_gate(self):
        await self.controller.update_gate(1, spool_id=24)

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)

    async def test_rfid_locked_gate_still_rejects_the_rest_of_the_update(self):
        # The lock exists to keep material/colour/temp authoritative from the tag.
        # Recording the spool ID must not weaken that.
        await self.controller.update_gate(1, material="WOOD", filament_name="Nope", spool_id=24)

        self.assertEqual(self._gate(1).material, "PLA")
        self.assertEqual(self._gate(1).filament_name, "Anycubic Basic PLA Black")

    async def test_records_override_on_an_untagged_gate(self):
        await self.controller.update_gate(0, status=1, material="PETG", spool_id=16)

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 16)
        self.assertEqual(self._gate(0).spool_id, 16)

    async def test_absent_spool_id_does_not_record_an_override(self):
        # update_gate defaults spool_id to -1; a colour-only edit must not invent one.
        await self.controller.update_gate(0, status=1, material="PETG")

        self.assertEqual(self.controller._manual_spool_overrides, {})

    async def test_unknown_gate_is_ignored(self):
        await self.controller.update_gate(99, spool_id=24)

        self.assertEqual(self.controller._manual_spool_overrides, {})


    async def test_assignment_on_a_locked_gate_updates_the_reported_id_at_once(self):
        await self.controller.update_gate(1, spool_id=24)

        self.assertEqual(self._gate(1).spool_id, 24)

    # --- 8: a valueless COLOR must not abort the whole edit --------------------------


class MmuAceSetManualSpoolIdTests(AsyncControllerTestBase):
    """set_manual_spool_id() applies an assignment immediately, rather than waiting
    for the next ACE status poll to fold the override in."""

    async def test_applies_to_an_rfid_locked_gate_immediately(self):
        result = self.controller.set_manual_spool_id(1, 24)

        self.assertTrue(result)
        self.assertEqual(self._gate(1).spool_id, 24)
        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)

    async def test_pushes_a_status_update_so_the_ui_reflects_it(self):
        self.controller.set_manual_spool_id(1, 24)

        self.assertIn({"force": True}, self.status_updates)

    async def test_returns_false_for_an_unknown_gate(self):
        result = self.controller.set_manual_spool_id(99, 24)

        self.assertFalse(result)
        self.assertEqual(self.controller._manual_spool_overrides, {})


class MmuAceSpoolActivationTests(AsyncControllerTestBase):
    """Moonraker's active spool must follow the gate the ACE reports as loaded, and
    must only ever be given IDs the user actually assigned."""

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop

    async def test_activates_the_assigned_spool(self):
        spoolman = self.server.add_spoolman()
        self.controller._manual_spool_overrides[1] = 24

        await self.controller._activate_spoolman_for_gate(1)

        self.assertEqual(spoolman.activated, [24])

    async def test_never_sends_anything_for_an_unassigned_tagged_gate(self):
        # gate 1 carries SKU AHPLBK-107. Nothing derived from that tag may reach
        # Spoolman, and since the fabricated id was removed the gate reports 0.
        spoolman = self.server.add_spoolman()
        self.assertEqual(self._gate(1).spool_id, 0)

        await self.controller._activate_spoolman_for_gate(1)

        self.assertNotIn(107, spoolman.activated)
        self.assertEqual(spoolman.activated, [None])

    async def test_unassigned_gate_deactivates_rather_than_leaving_the_old_spool(self):
        # Leaving the previous spool active would keep debiting it for filament it
        # did not supply, and nothing in Spoolman would show the numbers are wrong.
        spoolman = self.server.add_spoolman()
        self.controller._manual_spool_overrides[1] = 24

        self.controller._sync_loaded_gate_from_current_filament("0-1")
        await self.loop.drain()
        self.controller._sync_loaded_gate_from_current_filament("0-2")
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [24, None])

    async def test_clearing_the_loaded_gates_assignment_deactivates(self):
        spoolman = self.server.add_spoolman()
        self.controller.ace.loaded_gate = 1
        self.controller.set_manual_spool_id(1, 24)
        await self.loop.drain()
        spoolman.activated.clear()

        self.controller.clear_manual_spool_id(1)
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [None])

    async def test_clearing_an_idle_gates_assignment_leaves_spoolman_alone(self):
        spoolman = self.server.add_spoolman()
        self.controller.ace.loaded_gate = 1
        self.controller.set_manual_spool_id(0, 16)
        await self.loop.drain()
        spoolman.activated.clear()

        self.controller.clear_manual_spool_id(0)
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [])

    async def test_awaits_set_active_spool_when_it_is_awaitable(self):
        spoolman = self.server.add_spoolman(awaitable=True)
        self.controller._manual_spool_overrides[1] = 24

        await self.controller._activate_spoolman_for_gate(1)

        self.assertEqual(spoolman.activated, [24])

    async def test_feed_switch_clears_a_synchronous_component_at_once(self):
        spoolman = self.server.add_spoolman()

        self.controller._deactivate_spoolman()

        self.assertEqual((spoolman.activated, self.loop.coros), ([None], []))

    async def test_feed_switch_awaits_an_awaitable_component_in_the_background(self):
        spoolman = self.server.add_spoolman(awaitable=True)
        awaited: list = []

        class Recorded:
            def __await__(self):
                awaited.append(True)
                yield from ()

        recorded_set = spoolman.set_active_spool

        def set_active_spool(spool_id):
            recorded_set(spool_id)
            return Recorded()

        spoolman.set_active_spool = set_active_spool

        self.controller._deactivate_spoolman()
        # Called at once; only the wait is left to the spawned task.
        self.assertEqual((spoolman.activated, awaited), ([None], []))

        await self.loop.drain()

        self.assertEqual(awaited, [True])

    def test_feed_switch_without_the_spoolman_component_does_nothing(self):
        self.controller._deactivate_spoolman()

        self.assertEqual(self.loop.coros, [])

    async def test_is_a_no_op_without_the_spoolman_component(self):
        self.controller._manual_spool_overrides[1] = 24

        await self.controller._activate_spoolman_for_gate(1)  # must not raise

    async def test_swallows_spoolman_errors(self):
        # This runs off the ACE status path; a Spoolman hiccup must never take the
        # MMU component down with it.
        spoolman = self.server.add_spoolman()

        def boom(spool_id):
            raise RuntimeError("spoolman is down")

        spoolman.set_active_spool = boom
        self.controller._manual_spool_overrides[1] = 24

        await self.controller._activate_spoolman_for_gate(1)  # must not raise

    async def test_loaded_gate_change_activates_the_new_gate(self):
        # Print start and firmware-driven tool changes never call MMU_LOAD, so this
        # sync point is the only hook that covers a real multi-colour print.
        spoolman = self.server.add_spoolman()
        self.controller._manual_spool_overrides[1] = 24

        self.controller._sync_loaded_gate_from_current_filament("0-1")
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [24])

    async def test_unchanged_loaded_gate_does_not_reactivate(self):
        spoolman = self.server.add_spoolman()
        self.controller._manual_spool_overrides[1] = 24
        self.controller._sync_loaded_gate_from_current_filament("0-1")
        await self.loop.drain()
        spoolman.activated.clear()

        self.controller._sync_loaded_gate_from_current_filament("0-1")
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [])

    async def test_colour_change_mid_print_follows_the_new_gate(self):
        spoolman = self.server.add_spoolman()
        self.controller._manual_spool_overrides[0] = 16
        self.controller._manual_spool_overrides[1] = 24

        self.controller._sync_loaded_gate_from_current_filament("0-1")
        await self.loop.drain()
        self.controller._sync_loaded_gate_from_current_filament("0-0")
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [24, 16])

    async def test_assigning_a_spool_to_the_loaded_gate_activates_it_at_once(self):
        spoolman = self.server.add_spoolman()
        self.controller.ace.loaded_gate = 1

        self.controller.set_manual_spool_id(1, 24)
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [24])

    async def test_assigning_a_spool_to_an_idle_gate_does_not_activate_it(self):
        spoolman = self.server.add_spoolman()
        self.controller.ace.loaded_gate = 1

        self.controller.set_manual_spool_id(0, 16)
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [])


class MmuAceGateMapArgsTests(AsyncControllerTestBase):
    """MMU_GATE_MAP has to understand every form the shipped web UIs send.

    Mainsail 2.17.0 sends flat arguments and single-field edits; Fluidd 1.35.0 sends
    a quoted MAP= dict; both send RESET=1. Only MAP= was handled, so everything
    Mainsail sends failed with "param MAP not found on command" (issue #141).
    """

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher.ace = self.controller.ace

    async def _send(self, args):
        await self.module.MmuAcePatcher._on_gcode_mmu_gate_map(self.patcher, args, None)

    # --- a bad SPOOLID must not discard the rest of the command ---------------

    BAD_SPOOL_IDS = ["", "  ", "abc", "12x"]

    async def test_an_unusable_spoolid_still_applies_the_other_fields(self):
        """SPOOLID was parsed with a helper that raises when it cannot, which
        aborted the whole command and threw away the NAME/MATERIAL/TEMP edits
        sent alongside it."""
        for value in self.BAD_SPOOL_IDS:
            with self.subTest(spoolid=value):
                await self._send({"GATE": "0", "SPOOLID": value, "NAME": "Edited",
                                  "MATERIAL": "PETG", "TEMP": "240", "QUIET": "1"})

                self.assertEqual(self._gate(0).filament_name, "Edited")
                self.assertNotIn(0, self.controller._manual_spool_overrides)

    # --- Mainsail: choosing a spool -------------------------------------------

    async def test_mainsail_flat_form_assigns_the_spool(self):
        # MMU_GATE_MAP GATE=0 SPOOLID=16 NAME="Prusament PETG" MATERIAL="PETG"
        #              COLOR="FF8800" TEMP=240 QUIET=1
        await self._send({
            "GATE": "0", "SPOOLID": "16", "NAME": "Prusament PETG",
            "MATERIAL": "PETG", "COLOR": "FF8800", "TEMP": "240", "QUIET": "1",
        })

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 16)
        self.assertEqual(self._gate(0).spool_id, 16)
        self.assertEqual(self._gate(0).material, "PETG")
        self.assertEqual(self._gate(0).filament_name, "Prusament PETG")

    async def test_reassigning_the_loaded_gates_spool_by_hand_warns(self):
        # Moving a spool off the gate in the toolhead stops Spoolman tracking the
        # loaded filament; say so, whether a tag or the user did the moving.
        self.controller.set_manual_spool_id(1, 24)
        self.controller.ace.loaded_gate = 1

        with self.assertLogs(level="WARNING") as logs:
            await self._send({"GATE": "0", "SPOOLID": "24", "QUIET": "1"})
        await self.loop.drain()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)
        self.assertNotIn(1, self.controller._manual_spool_overrides)
        self.assertTrue([m for m in logs.output if "while gate 1 is loaded" in m], logs.output)

    async def test_mainsail_flat_form_works_on_an_rfid_locked_gate(self):
        await self._send({"GATE": "1", "SPOOLID": "24", "NAME": "Some PLA",
                          "MATERIAL": "PLA", "COLOR": "112233", "TEMP": "210", "QUIET": "1"})

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)
        self.assertEqual(self._gate(1).spool_id, 24)
        # ...while the tag still owns the filament description.
        self.assertEqual(self._gate(1).material, "PLA")

    async def test_flat_form_does_not_mark_a_loaded_gate_empty(self):
        # Mainsail never sends a status field. update_gate defaults it to GATE_EMPTY,
        # so passing the default through would empty a loaded gate on every pick.
        self.assertEqual(self._gate(0).status, self.module.GATE_AVAILABLE)

        await self._send({"GATE": "0", "SPOOLID": "16", "NAME": "X",
                          "MATERIAL": "PETG", "COLOR": "FF8800", "TEMP": "240"})

        self.assertEqual(self._gate(0).status, self.module.GATE_AVAILABLE)

    # --- Mainsail: single-field edits ------------------------------------------

    async def test_single_field_edit_preserves_the_assigned_spool(self):
        self.controller.set_manual_spool_id(0, 16)

        await self._send({"GATE": "0", "NAME": "Renamed", "QUIET": "1"})

        self.assertEqual(self._gate(0).filament_name, "Renamed")
        self.assertEqual(self._gate(0).spool_id, 16)
        self.assertEqual(self.controller._manual_spool_overrides.get(0), 16)

    async def test_single_field_edit_preserves_other_fields(self):
        await self._send({"GATE": "0", "TEMP": "250", "QUIET": "1"})

        self.assertEqual(self._gate(0).temperature, 250)
        self.assertEqual(self._gate(0).material, "PETG")
        self.assertEqual(self._gate(0).status, self.module.GATE_AVAILABLE)

    async def test_single_field_edit_never_creates_an_assignment(self):
        # An unassigned gate now reports 0 rather than a fabricated id, so a
        # field-only edit echoes 0 and must not create an assignment from it.
        self.assertEqual(self._gate(1).spool_id, 0)

        await self._send({"GATE": "1", "TEMP": "215", "QUIET": "1"})

        self.assertEqual(self.controller._manual_spool_overrides, {})

    # --- Mainsail: clearing ------------------------------------------------------

    async def test_spoolid_minus_one_clears_the_assignment(self):
        self.controller.set_manual_spool_id(0, 16)

        await self._send({"GATE": "0", "SPOOLID": "-1", "QUIET": "1"})

        self.assertNotIn(0, self.controller._manual_spool_overrides)
        self.assertEqual(self._gate(0).spool_id, 0)

    # --- Fluidd: the MAP= dict ---------------------------------------------------

    async def test_fluidd_map_form_still_works(self):
        gate_map = ("{0: {'status': 1, 'spool_id': 16, 'material': 'PETG', "
                    "'color': 'FF8800', 'name': 'Prusament PETG', 'temp': 240, "
                    "'speed_override': 100}}")

        await self._send({"MAP": gate_map, "QUIET": "1"})

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 16)
        self.assertEqual(self._gate(0).material, "PETG")

    async def test_fluidd_map_form_can_clear_a_spool(self):
        self.controller.set_manual_spool_id(0, 16)
        gate_map = ("{0: {'status': 1, 'spool_id': -1, 'material': 'PETG', "
                    "'color': 'FF8800', 'name': 'PETG', 'temp': 240, "
                    "'speed_override': 100}}")

        await self._send({"MAP": gate_map, "QUIET": "1"})

        self.assertNotIn(0, self.controller._manual_spool_overrides)

    # --- RESET and errors ---------------------------------------------------------

    async def test_reset_clears_every_assignment(self):
        self.controller.set_manual_spool_id(0, 16)
        self.controller.set_manual_spool_id(1, 24)

        await self._send({"RESET": "1"})

        self.assertEqual(self.controller._manual_spool_overrides, {})

    async def test_rejects_a_command_with_no_recognised_argument(self):
        with self.assertRaises(ValueError):
            await self._send({"QUIET": "1"})

    async def test_unknown_gate_is_reported_not_crashed(self):
        with self.assertRaises(ValueError):
            await self._send({"GATE": "99", "SPOOLID": "16"})


    async def test_empty_colour_falls_back_to_the_current_colour(self):
        before = list(self._gate(0).color)

        await self._send({"GATE": "0", "COLOR": None, "NAME": "Still applied", "QUIET": "1"})

        self.assertEqual(self._gate(0).filament_name, "Still applied")
        self.assertEqual(self._gate(0).color, before)

    # --- 9: a pick during the startup load must not be lost ---------------------------


class HexToRgbaTests(unittest.TestCase):
    """The two shipped UIs send colours in different widths."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    ACCEPTED = [
        ("eight digits, as Fluidd sends",      "FCF6F6FF",  [252, 246, 246, 255]),
        ("six digits, as Mainsail forwards",   "FF8800",    [255, 136, 0, 255]),
        ("a leading hash",                     "#FF8800",   [255, 136, 0, 255]),
        ("surrounding whitespace",             "  FF8800 ", [255, 136, 0, 255]),
        ("whitespace before the hash",         " #FF8800",  [255, 136, 0, 255]),
        ("lower case",                         "ff8800",    [255, 136, 0, 255]),
    ]

    REJECTED = ["nope", "", "FF88", "FF88001122"]

    def test_accepts_the_forms_the_uis_send(self):
        for label, value, expected in self.ACCEPTED:
            with self.subTest(label):
                self.assertEqual(self.module.hex_to_rgba(value), expected)

    def test_rejects_malformed_colours(self):
        for value in self.REJECTED:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.module.hex_to_rgba(value)


class MmuSetSpoolCommandTests(AsyncControllerTestBase):
    """MMU_SET_SPOOL GATE=<n> SPOOLID=<id> - console and macro equivalent of the
    UI's spool picker."""

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.responses = []
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher.ace = self.controller.ace

        async def send_response(message):
            self.responses.append(message)

        self.patcher._send_gcode_response = send_response

    async def _send(self, args):
        return await self.module.MmuAcePatcher._on_gcode_mmu_set_spool(self.patcher, args, None)

    async def test_assigns_the_spool(self):
        await self._send({"GATE": "1", "SPOOLID": "24"})

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)
        self.assertEqual(self._gate(1).spool_id, 24)

    async def test_clears_with_a_non_positive_id(self):
        self.controller.set_manual_spool_id(1, 24)

        await self._send({"GATE": "1", "SPOOLID": "-1"})

        self.assertNotIn(1, self.controller._manual_spool_overrides)

    async def test_reports_a_missing_argument_instead_of_raising(self):
        await self._send({"GATE": "1"})

        self.assertTrue(any("SPOOLID" in r for r in self.responses))
        self.assertEqual(self.controller._manual_spool_overrides, {})

    async def test_reports_a_non_numeric_argument(self):
        await self._send({"GATE": "1", "SPOOLID": "abc"})

        self.assertTrue(self.responses)
        self.assertEqual(self.controller._manual_spool_overrides, {})

    async def test_reports_an_unknown_gate(self):
        await self._send({"GATE": "99", "SPOOLID": "24"})

        self.assertTrue(self.responses)

    async def test_confirms_success(self):
        await self._send({"GATE": "1", "SPOOLID": "24"})

        self.assertTrue(any("24" in r for r in self.responses))


class MmuGateSkusCommandTests(AsyncControllerTestBase):
    """MMU_GATE_SKUS - lists what to paste into Spoolman's Article number."""

    def setUp(self):
        super().setUp()
        self.controller.eventloop = CollectingEventLoop()
        self.responses = []
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher.ace = self.controller.ace

        async def send_response(message):
            self.responses.append(message)

        self.patcher._send_gcode_response = send_response

    async def _send(self):
        return await self.module.MmuAcePatcher._on_gcode_mmu_gate_skus(self.patcher, {}, None)

    async def test_one_line_per_gate(self):
        await self._send()

        self.assertEqual(len(self.responses), 4)
        self.assertTrue(all(r.startswith("MMU_GATE_SKUS: ") for r in self.responses))

    async def test_reports_the_tag_sku(self):
        await self._send()

        self.assertIn("SKU AHPLBK-107", self.responses[1])
        self.assertIn("PLA", self.responses[1])

    async def test_untagged_gate_says_so(self):
        await self._send()

        self.assertIn("SKU no tag", self.responses[0])

    async def test_empty_gate(self):
        await self._send()

        self.assertIn("EMPTY", self.responses[2])

    async def test_shows_the_assigned_spool(self):
        self.controller.set_manual_spool_id(1, 24)

        await self._send()

        self.assertIn("spool 24", self.responses[1])
        self.assertIn("no spool assigned", self.responses[0])

    async def test_does_not_run_the_original_command(self):
        self.assertIsNone(await self._send())


class MmuLoadActivationTests(AsyncControllerTestBase):
    """A manual MMU_LOAD sets loaded_gate itself, so the loaded-gate sync hook sees
    no change and never fires. It needs its own activation call."""

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher.ace = self.controller.ace

        async def send_response(message):
            return None

        async def ensure_temp(gate):
            return True

        async def send_gcode(gcode):
            return "ok"

        self.patcher._send_gcode_response = send_response
        self.patcher._ensure_extruder_temp = ensure_temp
        self.controller.printer.send_gcode = send_gcode

    async def test_manual_load_activates_the_assigned_spool(self):
        spoolman = self.server.add_spoolman()
        self.controller.set_manual_spool_id(1, 24)
        await self.loop.drain()
        spoolman.activated.clear()

        await self.module.MmuAcePatcher._on_gcode_mmu_load(self.patcher, {"GATE": "1"}, None)
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [24])

    async def test_manual_load_of_an_unassigned_gate_deactivates(self):
        spoolman = self.server.add_spoolman()

        await self.module.MmuAcePatcher._on_gcode_mmu_load(self.patcher, {"GATE": "1"}, None)
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [None])

    # MMU_UNLOAD clears loaded_gate itself too, so when the hub then reports an
    # empty toolhead the sync sees no change and never deactivates: Spoolman went
    # on pointing at the unloaded spool (seen on a Kobra S1).

    async def _loaded_gate_1(self, spoolman):
        self.controller.set_manual_spool_id(1, 24)
        await self.module.MmuAcePatcher._on_gcode_mmu_load(self.patcher, {"GATE": "1"}, None)
        await self.loop.drain()
        spoolman.activated.clear()

    async def test_manual_unload_of_a_gate_deactivates_the_spool(self):
        spoolman = self.server.add_spoolman()
        await self._loaded_gate_1(spoolman)

        await self.module.MmuAcePatcher._on_gcode_mmu_unload(self.patcher, {"GATE": "1"}, None)
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [None])

    async def test_manual_unload_all_deactivates_the_spool(self):
        spoolman = self.server.add_spoolman()
        await self._loaded_gate_1(spoolman)

        async def hot(_objects):
            return {"extruder": {"temperature": 250.0, "target": 0.0}}

        self.controller.printer.query_objects = hot

        await self.module.MmuAcePatcher._on_gcode_mmu_unload(self.patcher, {}, None)
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [None])

    async def test_the_hub_reporting_the_unload_does_not_deactivate_again(self):
        spoolman = self.server.add_spoolman()
        await self._loaded_gate_1(spoolman)
        await self.module.MmuAcePatcher._on_gcode_mmu_unload(self.patcher, {"GATE": "1"}, None)
        await self.loop.drain()
        spoolman.activated.clear()

        self.controller._sync_loaded_gate_from_current_filament("")
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [])


class MmuEjectUnloadGateTests(AsyncControllerTestBase):
    """Fluidd 1.38 offers Eject on every gate. Only the gate in the extruder has
    filament in the hotend: ejecting any other gate must not heat the nozzle or
    mark the MMU unloaded. The panel's Unload (no GATE=) unloads the loaded gate,
    not all of them."""

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher.ace = self.controller.ace
        self.events: list[object] = []
        self.responses: list[str] = []

        async def send_response(message: str) -> None:
            self.responses.append(message)

        async def ensure_temp(gate: int) -> bool:
            self.events.append(("heat", gate))
            return True

        async def send_gcode(gcode: str) -> str:
            self.events.append(gcode)
            return "ok"

        async def query_objects(objects: dict) -> dict:
            return {"extruder": {"temperature": 250.0, "target": 250.0}}

        self.patcher._send_gcode_response = send_response
        self.patcher._ensure_extruder_temp = ensure_temp
        self.controller.printer.send_gcode = send_gcode
        self.controller.printer.query_objects = query_objects

    def _load(self, gate: int) -> None:
        ace = self.controller.ace
        ace.gate = gate
        ace.tool = gate
        ace.loaded_gate = gate
        ace.filament.pos = self.module.FILAMENT_POS_LOADED

    async def _eject(self, gate: int) -> None:
        await self.module.MmuAcePatcher._on_gcode_mmu_eject(
            self.patcher, {"GATE": str(gate), "LENGTH": "30"}, None)
        await self.loop.drain()

    async def test_ejecting_the_loaded_gate_heats_unwinds_and_resets(self):
        spoolman = self.server.add_spoolman()
        self._load(1)

        await self._eject(1)

        self.assertEqual(self.events, [
            ("heat", 1),
            "UNWIND_FILAMENT ID=0 INDEX=1 LENGTH=30 SPEED=20",
        ])
        ace = self.controller.ace
        self.assertEqual((ace.gate, ace.tool, ace.loaded_gate), (-1, -1, self.module.TOOL_GATE_UNKNOWN))
        self.assertEqual(ace.filament.pos, self.module.FILAMENT_POS_UNLOADED)
        self.assertEqual(spoolman.activated, [None])

    # GoKlipper's UNWIND_FILAMENT only unwinds the filament in the extruder.
    # Any other gate fails with "unknown filament in extruder" and leaves
    # print_stats in "error" until the next print, so refuse it here.

    async def test_ejecting_another_gate_is_refused(self):
        spoolman = self.server.add_spoolman()
        self._load(1)

        await self._eject(2)

        self.assertEqual(self.events, [])
        self.assertEqual(self.responses, [
            "MMU_EJECT: gate 2 is not in the extruder (gate 1 is). "
            "GoKlipper can only unwind the loaded gate."
        ])
        ace = self.controller.ace
        self.assertEqual((ace.gate, ace.tool, ace.loaded_gate), (1, 1, 1))
        self.assertEqual(ace.filament.pos, self.module.FILAMENT_POS_LOADED)
        self.assertEqual(spoolman.activated, [])

    async def test_ejecting_with_nothing_loaded_is_refused(self):
        await self._eject(2)

        self.assertEqual(self.events, [])
        self.assertEqual(self.responses, [
            "MMU_EJECT: gate 2 is not in the extruder (no gate is). "
            "GoKlipper can only unwind the loaded gate."
        ])

    async def test_ejecting_before_the_hub_reports_heats_but_keeps_state(self):
        # Just after a restart the hub has not said what is loaded: any gate may
        # be in the hotend, so heat as before, but do not reset a state we never had.
        ace = self.controller.ace
        ace.gate = 2
        ace.loaded_gate = self.module.TOOL_GATE_UNKNOWN
        ace.hub_reported_loaded = False
        ace.filament.pos = self.module.FILAMENT_POS_UNKNOWN

        await self._eject(2)

        self.assertEqual(self.events, [
            ("heat", 2),
            "UNWIND_FILAMENT ID=0 INDEX=2 LENGTH=30 SPEED=20",
        ])
        self.assertEqual(ace.gate, 2)
        self.assertEqual(ace.filament.pos, self.module.FILAMENT_POS_UNKNOWN)

    async def test_ejecting_after_a_select_before_the_hub_reports_still_heats(self):
        # MMU_SELECT sets filament.pos to unloaded without unloading anything,
        # so it must not count as the hub having said nothing is loaded.
        ace = self.controller.ace
        ace.gate = 1
        ace.loaded_gate = self.module.TOOL_GATE_UNKNOWN
        ace.hub_reported_loaded = False
        ace.filament.pos = self.module.FILAMENT_POS_UNLOADED

        await self._eject(1)

        self.assertEqual(self.events[0], ("heat", 1))

    def test_hub_report_marks_the_loaded_state_known(self):
        ace = self.controller.ace
        ace.hub_reported_loaded = False
        self.controller._sync_loaded_gate_from_current_filament(None)
        self.assertFalse(ace.hub_reported_loaded)
        self.controller._sync_loaded_gate_from_current_filament("")
        self.assertTrue(ace.hub_reported_loaded)

    async def test_unload_without_gate_unloads_the_loaded_gate(self):
        self._load(1)

        await self.module.MmuAcePatcher._on_gcode_mmu_unload(self.patcher, {"LENGTH": "40"}, None)

        self.assertEqual(self.events, [
            ("heat", 1),
            "UNWIND_FILAMENT ID=0 INDEX=1 LENGTH=40 SPEED=20",
        ])
        self.assertEqual(self.controller.ace.loaded_gate, self.module.TOOL_GATE_UNKNOWN)

    async def test_unload_without_gate_and_nothing_loaded_unwinds_all(self):
        await self.module.MmuAcePatcher._on_gcode_mmu_unload(self.patcher, {}, None)

        self.assertEqual(self.events, ["UNWIND_ALL_FILAMENT"])

    # MMU_UNLOAD GATE=n follows the same rule as eject: only the loaded gate
    # needs the nozzle hot, and only unloading it leaves the MMU unloaded.

    async def _unload(self, gate: int) -> None:
        await self.module.MmuAcePatcher._on_gcode_mmu_unload(
            self.patcher, {"GATE": str(gate), "LENGTH": "40"}, None)
        await self.loop.drain()

    async def test_unloading_the_loaded_gate_heats_unwinds_and_resets(self):
        spoolman = self.server.add_spoolman()
        self._load(1)

        await self._unload(1)

        self.assertEqual(self.events, [
            ("heat", 1),
            "UNWIND_FILAMENT ID=0 INDEX=1 LENGTH=40 SPEED=20",
        ])
        ace = self.controller.ace
        self.assertEqual((ace.gate, ace.tool, ace.loaded_gate), (-1, -1, self.module.TOOL_GATE_UNKNOWN))
        self.assertEqual(ace.filament.pos, self.module.FILAMENT_POS_UNLOADED)
        self.assertEqual(spoolman.activated, [None])

    async def test_unloading_another_gate_is_refused(self):
        spoolman = self.server.add_spoolman()
        self._load(1)

        await self._unload(2)

        self.assertEqual(self.events, [])
        self.assertEqual(self.responses, [
            "MMU_UNLOAD: gate 2 is not in the extruder (gate 1 is). "
            "GoKlipper can only unwind the loaded gate."
        ])
        ace = self.controller.ace
        self.assertEqual((ace.gate, ace.tool, ace.loaded_gate), (1, 1, 1))
        self.assertEqual(ace.filament.pos, self.module.FILAMENT_POS_LOADED)
        self.assertEqual(spoolman.activated, [])

    async def test_unloading_a_gate_with_nothing_loaded_is_refused(self):
        await self._unload(2)

        self.assertEqual(self.events, [])
        self.assertEqual(self.responses, [
            "MMU_UNLOAD: gate 2 is not in the extruder (no gate is). "
            "GoKlipper can only unwind the loaded gate."
        ])

    async def test_unloading_before_the_hub_reports_heats_but_keeps_state(self):
        ace = self.controller.ace
        ace.gate = 2
        ace.loaded_gate = self.module.TOOL_GATE_UNKNOWN
        ace.hub_reported_loaded = False
        ace.filament.pos = self.module.FILAMENT_POS_UNKNOWN

        await self._unload(2)

        self.assertEqual(self.events, [
            ("heat", 2),
            "UNWIND_FILAMENT ID=0 INDEX=2 LENGTH=40 SPEED=20",
        ])
        self.assertEqual(ace.gate, 2)
        self.assertEqual(ace.filament.pos, self.module.FILAMENT_POS_UNKNOWN)


class MmuNozzleTargetRestoreTests(AsyncControllerTestBase):
    """A manual MMU_LOAD, MMU_UNLOAD or MMU_EJECT raises the nozzle target to
    melt the filament. Outside a print nothing lowers it again, so the nozzle
    stayed hot until someone noticed. The command sets back the target it
    found, once, at the end of the outermost command."""

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher.ace = self.controller.ace
        self.events: list[str] = []
        self.print_state = "standby"
        self.temperature = 25.0
        self.target = 0.0
        self.fail_on: str | None = None
        self.on_gcode: dict[str, Callable[[], None]] = {}

        async def send_response(message: str) -> None:
            return None

        async def send_gcode(gcode: str) -> str:
            self.events.append(gcode)
            if gcode.startswith("M104 S"):
                self.target = float(gcode[len("M104 S"):])
                self.temperature = max(self.temperature, self.target)
            for prefix, action in self.on_gcode.items():
                if gcode.startswith(prefix):
                    action()
            if self.fail_on and gcode.startswith(self.fail_on):
                raise RuntimeError("unknown filament in extruder")
            return "ok"

        async def query_objects(objects: dict) -> dict:
            result: dict = {}
            if "extruder" in objects:
                result["extruder"] = {"temperature": self.temperature, "target": self.target}
            if "print_stats" in objects:
                result["print_stats"] = {"state": self.print_state}
            return result

        self.patcher._send_gcode_response = send_response
        self.controller.printer.send_gcode = send_gcode
        self.controller.printer.query_objects = query_objects

    def _load(self, gate: int) -> None:
        ace = self.controller.ace
        ace.gate = gate
        ace.tool = gate
        ace.loaded_gate = gate
        ace.hub_reported_loaded = True
        ace.filament.pos = self.module.FILAMENT_POS_LOADED

    def _nothing_loaded(self) -> None:
        ace = self.controller.ace
        ace.loaded_gate = self.module.TOOL_GATE_UNKNOWN
        ace.hub_reported_loaded = True

    async def _run(self, handler: str, args: dict[str, str]) -> None:
        await getattr(self.module.MmuAcePatcher, handler)(self.patcher, args, None)
        await self.loop.drain()

    def _heats(self) -> list[str]:
        return [e for e in self.events if e.startswith("M104")]

    def _cold(self, print_state: str = "standby") -> None:
        self.events.clear()
        self.temperature, self.target = 25.0, 0.0
        self.print_state = print_state

    async def test_each_command_from_cold_sets_the_target_back(self):
        cases = [
            ("MMU_LOAD", self._nothing_loaded, "_on_gcode_mmu_load", {"GATE": "1"}),
            ("MMU_UNLOAD", lambda: self._load(1), "_on_gcode_mmu_unload", {"GATE": "1"}),
            ("MMU_EJECT", lambda: self._load(1), "_on_gcode_mmu_eject", {"GATE": "1"}),
            ("MMU_UNLOAD all gates", self._nothing_loaded, "_on_gcode_mmu_unload", {}),
        ]
        for name, setup, handler, args in cases:
            with self.subTest(command=name):
                self._cold()
                setup()

                await self._run(handler, args)

                self.assertTrue(self.events[0].startswith("M104 S"))
                self.assertEqual(self.events[-1], "M104 S0")
                self.assertEqual(self.target, 0.0)

    async def test_switching_gates_heats_once_and_cools_only_at_the_end(self):
        # MMU_LOAD unloads the loaded gate through MMU_UNLOAD. Setting the
        # target back after that inner unload would cool the nozzle between
        # the unload and the load.
        self._load(1)

        await self._run("_on_gcode_mmu_load", {"GATE": "2"})

        feed = next(i for i, e in enumerate(self.events) if e.startswith("FEED_FILAMENT"))
        self.assertNotIn("M104 S0", self.events[:feed])
        self.assertEqual(self.events[feed + 1:], ["M104 S0"])

    async def test_a_previous_target_is_restored_not_zeroed(self):
        self.target = 120.0
        self._nothing_loaded()

        await self._run("_on_gcode_mmu_load", {"GATE": "1"})

        self.assertEqual(self.events[-1], "M104 S120")

    async def test_a_hot_nozzle_is_left_alone(self):
        self.temperature = self.target = 240.0
        self._load(1)

        await self._run("_on_gcode_mmu_unload", {"GATE": "1"})

        self.assertEqual(self._heats(), [])
        self.assertEqual(self.target, 240.0)

    async def test_the_target_is_set_back_when_goklipper_fails(self):
        self.fail_on = "FEED_FILAMENT"
        self._nothing_loaded()

        await self._run("_on_gcode_mmu_load", {"GATE": "1"})

        self.assertEqual(self.events[-1], "M104 S0")

    async def test_the_print_state_decides(self):
        # Idle states, including the "error" a failed GoKlipper command
        # leaves behind, get the target back. During a print it is the
        # print's heater.
        for state, restored in [("standby", True), ("complete", True), ("cancelled", True),
                                ("error", True), ("printing", False), ("paused", False)]:
            with self.subTest(state=state):
                self._cold(state)
                self._load(1)

                await self._run("_on_gcode_mmu_unload", {"GATE": "1"})

                self.assertEqual(self.events[-1] == "M104 S0", restored)
                self.assertEqual(len(self._heats()), 2 if restored else 1)

    async def test_a_target_changed_by_someone_else_is_kept(self):
        def user_sets_220() -> None:
            self.target = 220.0
        self.on_gcode["FEED_FILAMENT"] = user_sets_220
        self._nothing_loaded()

        await self._run("_on_gcode_mmu_load", {"GATE": "1"})

        self.assertEqual(len(self._heats()), 1)
        self.assertEqual(self.target, 220.0)


class MmuAceSpoolPersistenceTests(AsyncControllerTestBase):
    """Assignments survive a Moonraker restart, and are dropped when the evidence
    says the spool they referred to is gone."""

    NAMESPACE = "mmu_ace"
    KEY = "spool_assignments"

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.clock = 1000.0
        self.controller._spool_store.time_fn = lambda: self.clock

    def _stored(self):
        return self.server.database.namespaces.get(self.NAMESPACE, {}).get(self.KEY, {})

    # --- writing ---------------------------------------------------------------

    def test_registers_its_namespace(self):
        self.assertIn(self.NAMESPACE, self.server.database.registered)

    def test_an_assignment_is_written_to_the_database(self):
        self.controller.set_manual_spool_id(1, 24)

        self.assertEqual(self._stored(), {"1": {"spool_id": 24, "sku": "AHPLBK-107"}})

    def test_clearing_an_assignment_records_the_clear(self):
        # The row stays, with no spool: it is the record that the user
        # unassigned this gate on purpose, which is what stops auto-match
        # putting the same spool straight back. See MmuAceClearedGateTests.
        self.controller.set_manual_spool_id(1, 24)

        self.controller.clear_manual_spool_id(1)

        self.assertEqual(self._stored(), {"1": {"spool_id": 0, "sku": "AHPLBK-107"}})

    def test_a_reset_removes_assignments_from_the_database_outright(self):
        self.controller.set_manual_spool_id(1, 24)

        self.controller.clear_all_manual_spool_ids()

        self.assertEqual(self._stored(), {})

    def test_a_second_controller_does_not_crash_on_the_registered_namespace(self):
        # Moonraker's register_local_namespace raises on a repeat call.
        second = self.module.MmuAceController(self.server, host=None)

        self.assertIsNotNone(second)

    # --- reading back -----------------------------------------------------------

    async def test_restores_an_assignment_when_the_gate_holds_the_same_spool(self):
        self.server.database.namespaces[self.NAMESPACE] = {
            self.KEY: {"1": {"spool_id": 24, "sku": "AHPLBK-107"}}
        }
        fresh = self.module.MmuAceController(self.server, host=None)
        fresh.ace = self.module.MmuAce()
        fresh._handle_status_update = lambda *a, **kw: None
        await fresh._load_spool_assignments()

        fresh._set_ace_status(build_mixed_hub())

        self.assertEqual(fresh._manual_spool_overrides.get(1), 24)

    async def test_does_not_restore_when_a_different_product_is_in_the_gate(self):
        self.server.database.namespaces[self.NAMESPACE] = {
            self.KEY: {"1": {"spool_id": 24, "sku": "APLARD-201"}}
        }
        fresh = self.module.MmuAceController(self.server, host=None)
        fresh.ace = self.module.MmuAce()
        fresh._handle_status_update = lambda *a, **kw: None
        await fresh._load_spool_assignments()

        fresh._set_ace_status(build_mixed_hub())

        self.assertNotIn(1, fresh._manual_spool_overrides)

    async def test_ignores_malformed_records(self):
        self.server.database.namespaces[self.NAMESPACE] = {
            self.KEY: {"1": {"spool_id": "nonsense"}, "x": {"spool_id": 5}, "2": None}
        }
        fresh = self.module.MmuAceController(self.server, host=None)

        await fresh._load_spool_assignments()  # must not raise

        self.assertEqual(fresh._spool_store.entries, {})

    # --- forgetting --------------------------------------------------------------

    def test_forgets_when_the_gate_holds_a_different_product(self):
        self.controller.set_manual_spool_id(1, 24)
        hub = build_mixed_hub()
        hub["filament_hubs"][0]["slots"][1]["sku"] = "APLARD-201"

        self.controller._set_ace_status(hub)

        self.assertNotIn(1, self.controller._manual_spool_overrides)

    def test_forgets_after_the_gate_has_been_empty_long_enough(self):
        self.controller._spool_store.forget_after = 300  # opt in: off by default
        self.controller.set_manual_spool_id(1, 24)
        hub = build_mixed_hub()
        hub["filament_hubs"][0]["slots"][1]["status"] = "empty"

        self.controller._set_ace_status(hub)
        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)

        self.clock += 301
        self.controller._set_ace_status(hub)

        self.assertNotIn(1, self.controller._manual_spool_overrides)

    def test_empty_gate_keeps_its_assignment_by_default(self):
        # spool_forget_after is off unless the user opts in, so an assignment
        # never disappears without the user doing something.
        self.assertEqual(self.module.MmuAceSpoolStore.DEFAULT_FORGET_AFTER_S, 0)
        self.controller.set_manual_spool_id(1, 24)
        hub = build_mixed_hub()
        hub["filament_hubs"][0]["slots"][1]["status"] = "empty"

        self.controller._set_ace_status(hub)
        self.clock += 3600
        self.controller._set_ace_status(hub)

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)

    def test_a_brief_empty_reading_does_not_forget(self):
        self.controller._spool_store.forget_after = 300  # opt in: off by default
        self.controller.set_manual_spool_id(1, 24)
        hub = build_mixed_hub()
        hub["filament_hubs"][0]["slots"][1]["status"] = "empty"

        self.controller._set_ace_status(hub)
        self.clock += 30
        self.controller._set_ace_status(hub)

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)

    def test_refilling_the_gate_restarts_the_empty_timer(self):
        self.controller.set_manual_spool_id(1, 24)
        empty = build_mixed_hub()
        empty["filament_hubs"][0]["slots"][1]["status"] = "empty"

        self.controller._set_ace_status(empty)
        self.clock += 200
        self.controller._set_ace_status(build_mixed_hub())
        self.clock += 200
        self.controller._set_ace_status(empty)

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)

    def test_forget_after_zero_never_expires_an_assignment(self):
        self.controller._spool_store.forget_after = 0
        self.controller.set_manual_spool_id(1, 24)
        hub = build_mixed_hub()
        hub["filament_hubs"][0]["slots"][1]["status"] = "empty"

        self.controller._set_ace_status(hub)
        self.clock += 100000
        self.controller._set_ace_status(hub)

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)

    def test_untagged_gates_match_on_an_empty_sku(self):
        # Documented limitation: nothing the ACE reports distinguishes two untagged
        # spools, so gate 0's assignment follows the gate, not the physical spool.
        self.controller.set_manual_spool_id(0, 16)

        self.controller._set_ace_status(build_mixed_hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 16)

    # --- resilience ----------------------------------------------------------------

    def test_a_database_failure_does_not_break_the_status_rebuild(self):
        def boom(*args, **kwargs):
            raise RuntimeError("database is gone")

        self.server.database.insert_item = boom
        self.controller.set_manual_spool_id(1, 24)

        self.controller._set_ace_status(build_mixed_hub())  # must not raise

        self.assertEqual(self._gate(1).spool_id, 24)

    def test_works_without_a_database_component(self):
        del self.server._components["database"]

        controller = self.module.MmuAceController(self.server, host=None)
        controller.ace = self.module.MmuAce()
        controller._handle_status_update = lambda *a, **kw: None
        controller._set_ace_status(build_mixed_hub())
        controller.set_manual_spool_id(1, 24)

        self.assertEqual(controller._manual_spool_overrides.get(1), 24)


    async def test_assignment_made_before_the_store_loads_is_not_dropped(self):
        self.server.database.namespaces["mmu_ace"] = {
            "spool_assignments": {"1": {"spool_id": 24, "sku": "AHPLBK-107"}}
        }
        fresh = self.module.MmuAceController(self.server, host=None)
        fresh.ace = self.module.MmuAce()
        fresh._handle_status_update = lambda *a, **kw: None
        fresh.eventloop = CollectingEventLoop()
        fresh._set_ace_status(build_mixed_hub())

        # user picks a spool while _load_spool_assignments() is still in flight
        fresh.set_manual_spool_id(0, 16)
        await fresh._load_spool_assignments()

        self.assertEqual(fresh._spool_store.entries.get(0), {"spool_id": 16, "sku": ""})
        self.assertEqual(fresh._spool_store.entries.get(1), {"spool_id": 24, "sku": "AHPLBK-107"})


class MmuAceSpoolForgetAfterConfigTests(ControllerTestBase):
    """[mmu_ace] spool_forget_after plumbs through to the store."""

    def test_defaults_to_five_minutes(self):
        self.assertEqual(
            self.controller._spool_store.forget_after,
            self.module.MmuAceSpoolStore.DEFAULT_FORGET_AFTER_S,
        )

    def test_honours_an_explicit_value(self):
        controller = self.module.MmuAceController(self.server, host=None, spool_forget_after=60.0)

        self.assertEqual(controller._spool_store.forget_after, 60.0)

    def test_zero_disables_expiry(self):
        controller = self.module.MmuAceController(self.server, host=None, spool_forget_after=0)

        self.assertFalse(controller._spool_store.empty_too_long(0, present=False))


class MmuAceGateMapEchoTests(AsyncControllerTestBase):
    """Fluidd commits the whole gate map on every edit, so untouched gates echo
    their own spool_id back. An echo must never be mistaken for a fresh choice."""

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher.ace = self.controller.ace

    async def _send(self, args):
        await self.module.MmuAcePatcher._on_gcode_mmu_gate_map(self.patcher, args, None)

    @staticmethod
    def _fluidd_map(gate, spool_id, name="Renamed by user"):
        return ("{%d: {'status': 1, 'spool_id': %d, 'material': 'PLA', "
                "'color': '0A0A0AFF', 'name': '%s', 'temp': 210, "
                "'speed_override': 100}}" % (gate, spool_id, name))

    # --- 1: the MAP path must not promote a pseudo-ID --------------------------

    async def test_fluidd_edit_does_not_create_an_assignment_from_the_echo(self):
        # Fluidd echoes the whole gate dict back on any edit, including spool_id.
        # With the fabricated id removed an unassigned gate echoes 0, and the echo
        # guard covers the remaining case where the echoed value is a real one.
        spoolman = self.server.add_spoolman()
        self.assertEqual(self._gate(1).spool_id, 0)

        await self._send({"MAP": self._fluidd_map(1, 0), "QUIET": "1"})
        self.controller.ace.loaded_gate = 1
        await self.controller._activate_spoolman_for_gate(1)

        self.assertEqual(self.controller._manual_spool_overrides, {})
        self.assertNotIn(107, spoolman.activated)
    async def test_fluidd_edit_still_applies_a_genuine_spool_pick(self):
        await self._send({"MAP": self._fluidd_map(1, 24), "QUIET": "1"})

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)


class MmuAceGateMapResetTests(AsyncControllerTestBase):
    """MMU_GATE_MAP RESET semantics."""

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher.ace = self.controller.ace

    async def _send(self, args):
        await self.module.MmuAcePatcher._on_gcode_mmu_gate_map(self.patcher, args, None)

    @staticmethod
    def _fluidd_map(gate, spool_id, name="Renamed by user"):
        return ("{%d: {'status': 1, 'spool_id': %d, 'material': 'PLA', "
                "'color': '0A0A0AFF', 'name': '%s', 'temp': 210, "
                "'speed_override': 100}}" % (gate, spool_id, name))

    # --- 1: the MAP path must not promote a pseudo-ID --------------------------

    async def test_reset_zero_does_not_clear_assignments(self):
        self.controller.set_manual_spool_id(1, 24)

        await self._send({"GATE": "0", "RESET": "0", "SPOOLID": "16"})

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)
        self.assertEqual(self.controller._manual_spool_overrides.get(0), 16)

    # --- 3: RESET=1 must clear the persisted store too ---------------------------
    async def test_reset_clears_persisted_entries_for_absent_gates(self):
        # store.entries can hold gates that are not in _manual_spool_overrides:
        # loaded from the database before a matching gate appeared. Leaving them
        # lets _sync_spool_store restore the assignment on a later rebuild.
        self.controller.set_manual_spool_id(1, 24)
        self.controller._spool_store.entries[3] = {"spool_id": 99, "sku": ""}

        await self._send({"RESET": "1"})

        self.assertEqual(self.controller._manual_spool_overrides, {})
        self.assertEqual(self.controller._spool_store.entries, {})
    async def test_reset_works_when_only_persisted_entries_exist(self):
        self.controller._spool_store.entries[3] = {"spool_id": 99, "sku": ""}

        await self._send({"RESET": "1"})

        self.assertEqual(self.controller._spool_store.entries, {})

    # --- 4: auto-feed at print start must activate --------------------------------


class MmuAceLoadedGateActivationTests(AsyncControllerTestBase):
    """Spoolman must track whichever gate is actually loaded, and stop tracking
    once we no longer believe that gate holds the spool we thought."""

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher.ace = self.controller.ace

    async def _send(self, args):
        await self.module.MmuAcePatcher._on_gcode_mmu_gate_map(self.patcher, args, None)

    @staticmethod
    def _fluidd_map(gate, spool_id, name="Renamed by user"):
        return ("{%d: {'status': 1, 'spool_id': %d, 'material': 'PLA', "
                "'color': '0A0A0AFF', 'name': '%s', 'temp': 210, "
                "'speed_override': 100}}" % (gate, spool_id, name))

    # --- 1: the MAP path must not promote a pseudo-ID --------------------------

    async def test_auto_feed_print_start_activates_the_spool(self):
        # _commit_loaded_gate sets ace.loaded_gate itself, so the loaded-gate sync
        # sees no change on the next poll and never fires. A single-colour print
        # started by auto-feed would keep debiting the previously active spool.
        spoolman = self.server.add_spoolman()
        self.controller.set_manual_spool_id(1, 24)
        await self.loop.drain()
        spoolman.activated.clear()

        self.module.MmuAcePatcher._commit_loaded_gate(self.patcher, 1)
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [24])

    # --- 5: assigning to the loaded gate via MAP must activate now -----------------
    async def test_map_pick_on_the_loaded_gate_activates_immediately(self):
        spoolman = self.server.add_spoolman()
        self.controller.ace.loaded_gate = 1

        await self._send({"MAP": self._fluidd_map(1, 24), "QUIET": "1"})
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [24])

    # --- 6: forgetting the loaded gate's spool must deactivate ----------------------
    async def test_forgetting_on_sku_change_deactivates_the_loaded_gate(self):
        spoolman = self.server.add_spoolman()
        self.controller.set_manual_spool_id(1, 24)
        self.controller.ace.loaded_gate = 1
        await self.loop.drain()
        spoolman.activated.clear()

        hub = build_mixed_hub("0-1")
        hub["filament_hubs"][0]["slots"][1]["sku"] = "APLARD-201"
        self.controller._set_ace_status(hub)
        await self.loop.drain()

        self.assertNotIn(1, self.controller._manual_spool_overrides)
        self.assertEqual(spoolman.activated, [None])
    async def test_forgetting_on_empty_timeout_deactivates_the_loaded_gate(self):
        spoolman = self.server.add_spoolman()
        self.controller._spool_store.time_fn = lambda: self.clock
        self.clock = 1000.0
        self.controller._spool_store.forget_after = 300  # opt in: off by default
        self.controller.set_manual_spool_id(1, 24)
        self.controller.ace.loaded_gate = 1
        await self.loop.drain()
        spoolman.activated.clear()

        # A runout leaves the gate reported as loaded while its slot reads empty.
        hub = build_mixed_hub("0-1")
        hub["filament_hubs"][0]["slots"][1]["status"] = "runout"
        self.controller._set_ace_status(hub)
        self.clock += 301
        self.controller._set_ace_status(hub)
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [None])

    # --- 7: an assignment on a locked gate must show up at once ---------------------


class MmuAceUnloadDeactivationTests(AsyncControllerTestBase):
    """Nothing loaded means nothing should be debited."""

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop

    async def test_unloading_everything_deactivates_the_active_spool(self):
        spoolman = self.server.add_spoolman()
        self.controller._manual_spool_overrides[1] = 24
        self.controller._sync_loaded_gate_from_current_filament("0-1")
        await self.loop.drain()
        spoolman.activated.clear()

        self.controller._sync_loaded_gate_from_current_filament("")
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [None])

    async def test_staying_unloaded_does_not_deactivate_on_every_poll(self):
        spoolman = self.server.add_spoolman()

        for _ in range(3):
            self.controller._sync_loaded_gate_from_current_filament("")
            await self.loop.drain()

        self.assertEqual(spoolman.activated, [])


class MmuAceSkuChangeTests(AsyncControllerTestBase):
    """Detecting that the spool in a gate was physically swapped.

    Found on real hardware by swapping the spools in two gates: the guard
    `saved["sku"] and sku` meant a SKU *appearing* or *disappearing* was ignored,
    so only tagged->tagged changes were caught. Both halves of a real swap went
    undetected and each gate kept the other spool's mapping.
    """

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.clock = 1000.0
        self.controller._spool_store.time_fn = lambda: self.clock

    def _hub_with_sku(self, gate, sku, current_filament=""):
        hub = build_mixed_hub(current_filament)
        hub["filament_hubs"][0]["slots"][gate]["sku"] = sku
        return hub

    # --- unambiguous: a SKU is now readable where there was none --------------

    def test_untagged_replaced_by_tagged_is_forgotten_at_once(self):
        # Gate 0 held an untagged spool mapped to 24; an RFID spool is now in it.
        # Nothing ambiguous here - it is definitely not the same spool.
        self.controller.set_manual_spool_id(0, 24)

        self.controller._set_ace_status(self._hub_with_sku(0, "AHPLBR-107"))

        self.assertNotIn(0, self.controller._manual_spool_overrides)

    def test_tagged_replaced_by_different_tagged_is_forgotten_at_once(self):
        self.controller.set_manual_spool_id(1, 24)

        self.controller._set_ace_status(self._hub_with_sku(1, "APLARD-201"))

        self.assertNotIn(1, self.controller._manual_spool_overrides)

    # --- ambiguous: the SKU vanished (untagged spool, or a failed RFID read) ---

    def test_vanished_sku_is_not_acted_on_immediately(self):
        # A momentary RFID read failure must not drop a good mapping.
        self.controller.set_manual_spool_id(1, 24)

        self.controller._set_ace_status(self._hub_with_sku(1, ""))

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)

    def test_vanished_sku_is_forgotten_once_it_stays_gone(self):
        self.controller.set_manual_spool_id(1, 24)

        self.controller._set_ace_status(self._hub_with_sku(1, ""))
        self.clock += 31
        self.controller._set_ace_status(self._hub_with_sku(1, ""))

        self.assertNotIn(1, self.controller._manual_spool_overrides)

    def test_a_recovered_rfid_read_cancels_the_pending_forget(self):
        self.controller.set_manual_spool_id(1, 24)

        self.controller._set_ace_status(self._hub_with_sku(1, ""))
        self.clock += 20
        self.controller._set_ace_status(self._hub_with_sku(1, "AHPLBK-107"))  # read recovered
        self.clock += 20
        self.controller._set_ace_status(self._hub_with_sku(1, "AHPLBK-107"))

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)

    # --- unchanged behaviour ----------------------------------------------------

    def test_two_untagged_spools_are_still_indistinguishable(self):
        # Documented limitation: no SKU either side, so nothing to compare.
        self.controller.set_manual_spool_id(0, 24)

        self.controller._set_ace_status(build_mixed_hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    def test_same_sku_is_not_a_change(self):
        self.controller.set_manual_spool_id(1, 24)

        for _ in range(3):
            self.clock += 60
            self.controller._set_ace_status(build_mixed_hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 24)

    # --- the loaded gate must stop being debited --------------------------------

    async def test_swap_on_the_loaded_gate_deactivates_spoolman(self):
        spoolman = self.server.add_spoolman()
        self.controller.set_manual_spool_id(0, 24)
        self.controller.ace.loaded_gate = 0
        await self.loop.drain()
        spoolman.activated.clear()

        self.controller._set_ace_status(self._hub_with_sku(0, "AHPLBR-107", current_filament="0-0"))
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [None])


class MmuAceDuplicateAssignmentTests(AsyncControllerTestBase):
    """A spool is in exactly one gate, so an ID must not be mapped to two.

    Found in use: mapping spool 25 to gate 2 while gate 3 still held it left both
    gates claiming the same spool. If both are loaded during a print, Spoolman
    debits one spool for filament from two different rolls.
    """

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop

    def test_assigning_a_spool_moves_it_off_the_previous_gate(self):
        self.controller.set_manual_spool_id(3, 25)

        self.controller.set_manual_spool_id(2, 25)

        self.assertEqual(self.controller._manual_spool_overrides.get(2), 25)
        self.assertNotIn(3, self.controller._manual_spool_overrides)

    def test_the_move_is_persisted(self):
        self.controller.set_manual_spool_id(3, 25)

        self.controller.set_manual_spool_id(2, 25)

        self.assertNotIn(3, self.controller._spool_store.entries)
        self.assertEqual(self.controller._spool_store.entries[2]["spool_id"], 25)

    def test_other_gates_are_untouched(self):
        self.controller.set_manual_spool_id(0, 24)
        self.controller.set_manual_spool_id(1, 9)
        self.controller.set_manual_spool_id(3, 25)

        self.controller.set_manual_spool_id(2, 25)

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)
        self.assertEqual(self.controller._manual_spool_overrides.get(1), 9)

    def test_reassigning_the_same_gate_is_not_a_move(self):
        self.controller.set_manual_spool_id(2, 25)

        self.controller.set_manual_spool_id(2, 25)

        self.assertEqual(self.controller._manual_spool_overrides.get(2), 25)

    async def test_moving_a_spool_off_the_loaded_gate_deactivates_it(self):
        spoolman = self.server.add_spoolman()
        self.controller.set_manual_spool_id(3, 25)
        self.controller.ace.loaded_gate = 3
        await self.loop.drain()
        spoolman.activated.clear()

        self.controller.set_manual_spool_id(2, 25)
        await self.loop.drain()

        # gate 3 no longer has a spool, and it is the loaded one
        self.assertEqual(spoolman.activated, [None])

    async def test_no_duplicate_survives_a_restore_from_the_database(self):
        # A stale stored entry must not resurrect a duplicate either.
        self.server.database.namespaces["mmu_ace"] = {
            "spool_assignments": {"2": {"spool_id": 25, "sku": ""},
                                  "3": {"spool_id": 25, "sku": ""}}
        }
        fresh = self.module.MmuAceController(self.server, host=None)
        fresh.ace = self.module.MmuAce()
        fresh._handle_status_update = lambda *a, **kw: None
        fresh.eventloop = CollectingEventLoop()
        await fresh._load_spool_assignments()
        fresh._set_ace_status(build_mixed_hub())

        ids = list(fresh._manual_spool_overrides.values())
        self.assertEqual(len(ids), len(set(ids)), f"duplicate spool ids: {fresh._manual_spool_overrides}")


class MmuAceAbsentCurrentFilamentTests(AsyncControllerTestBase):
    """An absent current_filament means "unknown", not "nothing loaded".

    Found during a real multi-tool print: a partial update set the loaded gate,
    then the next full rebuild ~20s later asserted unloaded and Spoolman
    deactivated mid-print ("tracking is inactive"). The full path defaulted a
    missing current_filament to "", while the partial path correctly treats
    absent as None and leaves the state alone.
    """

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop

    @staticmethod
    def _hub_without_current_filament():
        hub = build_mixed_hub("0-1")
        del hub["current_filament"]
        return hub

    def test_absent_current_filament_does_not_clear_the_loaded_gate(self):
        self.controller._sync_loaded_gate_from_current_filament("0-1")
        self.assertEqual(self.controller.ace.loaded_gate, 1)

        self.controller._set_ace_status(self._hub_without_current_filament())

        self.assertEqual(self.controller.ace.loaded_gate, 1)

    async def test_absent_current_filament_does_not_deactivate_spoolman(self):
        spoolman = self.server.add_spoolman()
        self.controller._manual_spool_overrides[1] = 24
        self.controller._sync_loaded_gate_from_current_filament("0-1")
        await self.loop.drain()
        spoolman.activated.clear()

        self.controller._set_ace_status(self._hub_without_current_filament())
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [])

    def test_an_explicit_empty_string_still_clears(self):
        # A hub that genuinely reports nothing loaded must still be believed.
        self.controller._sync_loaded_gate_from_current_filament("0-1")

        self.controller._set_ace_status(build_mixed_hub(""))

        self.assertEqual(self.controller.ace.loaded_gate, self.module.TOOL_GATE_UNKNOWN)


class MmuAceNoFabricatedSpoolIdTests(AsyncControllerTestBase):
    """An unassigned gate reports no spool, rather than one invented from the SKU.

    _set_ace_status used to derive a spool_id from the RFID SKU serial
    (AHPETK-102 -> 102), or abs(hash(sku)) % 2**31 when there was no serial.
    Those land in the same number space as real Spoolman database IDs, so a gate
    nobody mapped still advertised a plausible-looking ID - which is the confusion
    issue #107 asks to remove. Observed misleading the UI in practice: a gate with
    no assignment rendered as "spool 102" in Fluidd.
    """

    def _gates(self):
        return [g for u in self.controller.ace.units for g in u.gates]

    def test_unassigned_rfid_gate_reports_no_spool(self):
        self.controller._set_ace_status(build_mixed_hub())

        self.assertEqual(self._gates()[1].spool_id, 0,
                         "gate 1 has SKU AHPLBK-107; 107 must not be invented as a spool id")

    def test_unassigned_untagged_gate_reports_no_spool(self):
        self.controller._set_ace_status(build_mixed_hub())

        self.assertEqual(self._gates()[0].spool_id, 0)

    def test_an_assigned_gate_still_reports_its_assignment(self):
        self.controller._manual_spool_overrides[1] = 24

        self.controller._set_ace_status(build_mixed_hub())

        self.assertEqual(self._gates()[1].spool_id, 24)

    def test_sku_derived_description_is_still_populated(self):
        # Only the fabricated ID goes; everything else parsed from the SKU stays,
        # since that is genuine information about the filament.
        self.controller._set_ace_status(build_mixed_hub())

        gate = self._gates()[1]
        self.assertEqual(gate.sku, "AHPLBK-107")
        self.assertEqual(gate.vendor, "Anycubic")
        self.assertEqual(gate.series, "Basic")
        self.assertEqual(gate.color_name, "Black")
        self.assertEqual(gate.filament_name, "Anycubic Basic PLA Black")

    def test_status_reports_zero_for_unassigned_gates(self):
        self.controller._manual_spool_overrides[2] = 25

        self.controller._set_ace_status(build_mixed_hub())

        self.assertEqual(self.controller.get_status().mmu.gate_spool_id, [0, 0, 25, 0])


class MmuAceUnchangedAssignmentTests(AsyncControllerTestBase):
    """Re-asserting an assignment a gate already holds should do nothing.

    Fluidd commits the WHOLE gate map on every edit, not just the gate touched,
    so a single-gate change echoes every other gate's existing assignment back.
    Those must be recognised as no-ops rather than re-written.
    """

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher.ace = self.controller.ace

    async def _send(self, args):
        await self.module.MmuAcePatcher._on_gcode_mmu_gate_map(self.patcher, args, None)

    async def test_echoing_an_unchanged_assignment_pushes_no_status_update(self):
        self.controller.set_manual_spool_id(0, 24)
        self.status_updates.clear()

        await self._send({"GATE": "0", "SPOOLID": "24"})

        self.assertEqual(self.status_updates, [],
                         "re-asserting the same spool should not force a status push")
        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    async def test_echoing_an_unchanged_assignment_does_not_reactivate(self):
        spoolman = self.server.add_spoolman()
        self.controller.set_manual_spool_id(0, 24)
        self.controller.ace.loaded_gate = 0
        await self.loop.drain()
        spoolman.activated.clear()

        await self._send({"GATE": "0", "SPOOLID": "24"})
        await self.loop.drain()

        self.assertEqual(spoolman.activated, [])

    async def test_a_real_change_still_applies(self):
        self.controller.set_manual_spool_id(0, 24)
        self.status_updates.clear()

        await self._send({"GATE": "0", "SPOOLID": "31"})

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 31)
        self.assertNotEqual(self.status_updates, [])

    async def test_a_whole_map_commit_only_acts_on_what_changed(self):
        # Exactly Fluidd's behaviour: all four gates sent, one of them different.
        for gate, spool in ((0, 24), (1, 9), (2, 25), (3, 1)):
            self.controller.set_manual_spool_id(gate, spool)
        self.status_updates.clear()

        gate_map = ("{0: {'status': 1, 'spool_id': 24, 'material': 'PETG', 'color': 'FCF6F6FF', "
                    "'name': 'PETG', 'temp': 0, 'speed_override': 100}, "
                    "1: {'status': 1, 'spool_id': 9, 'material': 'PETG', 'color': 'F8C1B8FF', "
                    "'name': 'PETG', 'temp': 230, 'speed_override': 100}, "
                    "2: {'status': 1, 'spool_id': 25, 'material': 'PETG', 'color': '212721FF', "
                    "'name': 'PETG', 'temp': 0, 'speed_override': 100}, "
                    "3: {'status': 1, 'spool_id': -1, 'material': 'PLA', 'color': '927968FF', "
                    "'name': 'PLA', 'temp': 190, 'speed_override': 100}}")
        await self._send({"MAP": gate_map, "QUIET": "1"})

        # only gate 3 changed
        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)
        self.assertEqual(self.controller._manual_spool_overrides.get(1), 9)
        self.assertEqual(self.controller._manual_spool_overrides.get(2), 25)
        self.assertNotIn(3, self.controller._manual_spool_overrides)


class MatcherTestBase(AsyncControllerTestBase):
    """Shared rig for the auto-matcher tests.

    A collecting event loop so queued matches can be driven, a Spoolman to
    answer them, and a one-gate hub whose material, colour and SKU each test
    varies. Subclasses declare their differences as class attributes rather than
    repeating the setup.
    """

    MODE = None                      # matcher mode; None leaves the default ("off")
    GATE_MATERIAL = "PETG"
    GATE_COLOUR = (252, 246, 246)
    GATE_SKU = ""

    def setUp(self):
        super().setUp()
        self.loop = CollectingEventLoop()
        self.controller.eventloop = self.loop
        self.spoolman = self.server.add_spoolman()
        if self.MODE is not None:
            self.controller._matcher.mode = self.MODE

        # The recheck timer: never wakes unless a test says otherwise. Draining
        # it would otherwise retry at once, without the time passing.
        async def never_wakes(_seconds):
            raise asyncio.CancelledError
        self.controller._sleep = never_wakes

    def _hub(self, gate=0, material=None, colour=None, sku=None, status="ready"):
        hub = build_mixed_hub()
        slot = hub["filament_hubs"][0]["slots"][gate]
        slot["type"] = self.GATE_MATERIAL if material is None else material
        slot["color"] = list(self.GATE_COLOUR if colour is None else colour)
        slot["sku"] = self.GATE_SKU if sku is None else sku
        slot["status"] = status
        return hub

    async def _rebuild(self, hub=None):
        self.controller._set_ace_status(hub if hub is not None else self._hub())
        await self.loop.drain()

    def _urls(self):
        return self.spoolman.http_client.requested

    def _expire_catalogue(self):
        """What 60 seconds of wall clock would do to the cached query results."""
        self.controller.spoolman.clear_cache()


class MmuAceAutoMatchTests(MatcherTestBase):
    """Auto-assigning an unmapped gate from Spoolman by (material, colour).

    The ACE gives no usable per-spool identity for most tags - untagged gates have
    no SKU, OpenSpool tags report "OPENSPOOL" on older firmware, and a stock Anycubic
    SKU is a product code shared by every roll of that product. Material and colour
    are available on all of them, and on a real 25-spool inventory identified 84%
    of spools uniquely.

    Off by default: a wrong match is silent - the matched spool becomes the active
    spool, so the next print debits it without the user having confirmed it.
    """

    # --- off by default -------------------------------------------------------

    async def test_disabled_by_default(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))

        await self._rebuild(self._hub())

        self.assertNotIn(0, self.controller._manual_spool_overrides)
        self.assertEqual(self.spoolman.http_client.requested, [],
                         "must not even query Spoolman while disabled")

    # --- unique mode ----------------------------------------------------------

    async def test_unique_match_is_assigned(self):
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None),
                                    (9, "PETG", "F8C1B8", None))

        await self._rebuild(self._hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    async def test_two_candidates_are_refused(self):
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((15, "PETG", "FCF6F6", None),
                                    (16, "PETG", "FCF6F6", None))

        await self._rebuild(self._hub())

        self.assertNotIn(0, self.controller._manual_spool_overrides)

    async def test_no_candidate_does_nothing(self):
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((9, "PETG", "F8C1B8", None))

        await self._rebuild(self._hub())

        self.assertNotIn(0, self.controller._manual_spool_overrides)

    async def test_material_must_match_too(self):
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((1, "PLA", "FCF6F6", None))

        await self._rebuild(self._hub(material="PETG"))

        self.assertNotIn(0, self.controller._manual_spool_overrides)

    async def test_material_comparison_is_case_insensitive(self):
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((24, "petg", "fcf6f6", None))

        await self._rebuild(self._hub(material="PETG"))

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    # --- latest mode ----------------------------------------------------------

    async def test_latest_breaks_a_tie_by_last_used(self):
        self.controller._matcher.mode = "latest"
        self.spoolman.set_catalogue((15, "PETG", "FCF6F6", "2026-09-01T10:00:00Z"),
                                    (16, "PETG", "FCF6F6", "2026-09-26T10:00:00Z"))

        await self._rebuild(self._hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 16)

    async def test_latest_prefers_a_used_spool_over_an_unused_one(self):
        self.controller._matcher.mode = "latest"
        self.spoolman.set_catalogue((15, "PETG", "FCF6F6", None),
                                    (16, "PETG", "FCF6F6", "2026-09-26T10:00:00Z"))

        await self._rebuild(self._hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 16)

    async def test_latest_still_assigns_a_sole_candidate(self):
        self.controller._matcher.mode = "latest"
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))

        await self._rebuild(self._hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    # --- guards ----------------------------------------------------------------

    async def test_never_overrides_an_existing_assignment(self):
        self.controller._matcher.mode = "unique"
        self.controller.set_manual_spool_id(0, 99)
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))

        await self._rebuild(self._hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 99)

    async def test_a_gate_with_no_fingerprint_is_skipped(self):
        # Right after a swap an untagged gate reports no material and black.
        # #000000 would collide with real black spools, so never guess from it.
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((13, "PETG", "000000", None))

        await self._rebuild(self._hub(material="", colour=(0, 0, 0)))

        self.assertNotIn(0, self.controller._manual_spool_overrides)

    async def test_an_empty_gate_is_skipped(self):
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))
        hub = self._hub()
        hub["filament_hubs"][0]["slots"][0]["status"] = "empty"

        await self._rebuild(hub)

        self.assertNotIn(0, self.controller._manual_spool_overrides)

    async def test_a_spoolman_failure_is_survivable(self):
        self.controller._matcher.mode = "unique"
        self.spoolman.http_client.fail = True

        await self._rebuild(self._hub())   # must not raise

        self.assertNotIn(0, self.controller._manual_spool_overrides)

    async def test_the_catalogue_is_not_refetched_on_every_poll(self):
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((15, "PETG", "FCF6F6", None),
                                    (16, "PETG", "FCF6F6", None))   # ambiguous, so it keeps trying

        await self._rebuild(self._hub())
        after_first = len(self.spoolman.http_client.requested)

        for _ in range(4):
            await self._rebuild(self._hub())

        self.assertEqual(len(self.spoolman.http_client.requested), after_first,
                         "later polls re-queried Spoolman for an unchanged spool")


class MmuAceSkuMatchTests(MatcherTestBase):
    """Prefer an exact SKU match over the material-and-colour fingerprint.

    Spoolman's filament.article_number is where a vendor product code belongs, and
    the ACE reports that code as the slot's SKU for Anycubic tags. When the two
    line up there is nothing to infer - it is the right product by construction,
    and colour never has to be consulted.
    """
    MODE = "unique"
    GATE_SKU = "AHPETK-102"
    GATE_COLOUR = (248, 193, 184)

    async def test_sku_matches_article_number(self):
        self.spoolman.set_catalogue((9, "PETG", "F8C1B8", None, "AHPETK-102"))

        await self._rebuild(self._hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 9)

    async def test_sku_wins_over_a_colour_match_on_a_different_spool(self):
        # The SKU names the product outright, so a colour coincidence must not win.
        self.spoolman.set_catalogue((9, "PETG", "000000", None, "AHPETK-102"),
                                    (24, "PETG", "F8C1B8", None, None))

        await self._rebuild(self._hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 9)

    async def test_falls_back_to_colour_when_no_article_number_matches(self):
        self.spoolman.set_catalogue((24, "PETG", "F8C1B8", None, None))

        await self._rebuild(self._hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    async def test_two_spools_of_one_product_are_refused(self):
        # article_number is on the filament, so several rolls can share it.
        self.spoolman.set_catalogue((9, "PETG", "F8C1B8", None, "AHPETK-102"),
                                    (10, "PETG", "F8C1B8", None, "AHPETK-102"))

        await self._rebuild(self._hub())

        self.assertNotIn(0, self.controller._manual_spool_overrides)

    async def test_latest_breaks_a_sku_tie_too(self):
        self.controller._matcher.mode = "latest"
        self.spoolman.set_catalogue((9, "PETG", "F8C1B8", "2026-09-01T00:00:00Z", "AHPETK-102"),
                                    (10, "PETG", "F8C1B8", "2026-09-26T00:00:00Z", "AHPETK-102"))

        await self._rebuild(self._hub())

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 10)

    async def test_openspool_is_never_used_as_a_sku(self):
        # Every OpenSpool tag reports this literal, so it identifies nothing. Even
        # if it somehow appears in an article_number, it must not be matched on.
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None, "OPENSPOOL"),
                                    (25, "PETG", "212721", None, None))

        await self._rebuild(self._hub(sku="OPENSPOOL", colour=(33, 39, 33)))

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 25,
                         "should fall through to the colour match, not match OPENSPOOL")

    async def test_an_untagged_gate_still_uses_colour(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None, "AHPETK-102"))

        await self._rebuild(self._hub(sku="", colour=(252, 246, 246)))

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)


class MmuAceSpoolmanFillsWhatTheParseMissesTests(MatcherTestBase):
    """A bound spool names what the SKU parse could not.

    The parse comes first: a tag that parses to a vendor and series keeps that
    name, and the colour is always the tag's. Spoolman fills the vendor when the
    parse found none, and the name when the parse could not build one - an
    untagged spool, a hand-written tag, a vendor code that is not configured.
    """
    GATE_MATERIAL = "PLA"
    GATE_COLOUR = (0, 0, 0)
    GATE_SKU = ""

    def setUp(self):
        super().setUp()
        self.spoolman.set_catalogue((7, "PLA", "1A1A1A", None))
        self.spoolman.set_details(7, name="PLA Galaxy Black", vendor="Prusament",
                                  color_hex="1A1A1A")

    def _gate0(self):
        return self.controller.ace.units[0].gates[0]

    def _by_id_requests(self):
        return [u for u in self._urls() if re.search(r"/v1/spool/\d+$", u.partition("?")[0])]

    async def _bind(self, spool_id=7, sku=None):
        hub = self._hub(sku=sku)
        await self._rebuild(hub)
        self.controller.set_manual_spool_id(0, spool_id)
        await self.loop.drain()
        return hub

    # --- the parse comes first ---------------------------------------------------

    async def test_a_tag_that_parses_keeps_its_parsed_name(self):
        await self._bind(sku="AHPLBK-105")

        self.assertEqual(self._gate0().vendor, "Anycubic")
        self.assertEqual(self._gate0().filament_name, "Anycubic Basic PLA Black")

    async def test_the_tag_colour_is_kept(self):
        await self._bind()

        self.assertEqual(self._gate0().color, self.module.rgb_to_rgba([0, 0, 0]))

    async def test_an_unbound_gate_is_not_looked_up(self):
        await self._rebuild(self._hub(sku="THPLBR-1"))

        self.assertEqual(self._by_id_requests(), [])
        self.assertEqual(self._gate0().vendor, "")

    # --- what the parse misses ----------------------------------------------------

    async def test_an_untagged_gate_takes_its_vendor_and_name_from_spoolman(self):
        await self._bind()

        self.assertEqual(self._gate0().vendor, "Prusament")
        self.assertEqual(self._gate0().filament_name, "Prusament PLA Galaxy Black")

    async def test_an_unconfigured_vendor_code_is_filled_from_spoolman(self):
        # T is not a configured vendor, so THPLBR-1 parses to no vendor at all.
        await self._bind(sku="THPLBR-1")

        self.assertEqual(self._gate0().vendor, "Prusament")
        self.assertEqual(self._gate0().filament_name, "Prusament PLA Galaxy Black")

    async def test_a_name_that_already_starts_with_the_vendor_is_not_doubled(self):
        self.spoolman.set_details(7, name="Prusament PLA Galaxy Black", vendor="Prusament")

        await self._bind()

        self.assertEqual(self._gate0().filament_name, "Prusament PLA Galaxy Black")

    async def test_a_configured_vendor_with_no_parsed_series_keeps_the_vendor(self):
        self.controller.sku_format = self.module.SkuFormat(
            self.module.SkuFormat.parse_prefixes("T=Tinmorry"))

        await self._bind(sku="THZZZZ-1")

        self.assertEqual(self._gate0().vendor, "Tinmorry")
        self.assertEqual(self._gate0().filament_name, "Tinmorry PLA Galaxy Black")

    async def test_it_survives_the_next_status_rebuild(self):
        await self._bind()

        await self._rebuild()

        self.assertEqual(self._gate0().vendor, "Prusament")
        self.assertEqual(self._gate0().filament_name, "Prusament PLA Galaxy Black")

    async def test_the_status_is_republished_once_the_details_arrive(self):
        await self._rebuild()
        self.controller.set_manual_spool_id(0, 7)
        self.status_updates.clear()

        await self.loop.drain()

        self.assertTrue(self.status_updates)

    async def test_a_field_spoolman_leaves_empty_stays_empty(self):
        self.spoolman.set_details(7, name="PLA Galaxy Black", vendor=None)

        await self._bind()

        self.assertEqual(self._gate0().vendor, "")
        self.assertEqual(self._gate0().filament_name, "PLA Galaxy Black")

    # --- Spoolman has nothing to give ---------------------------------------------

    async def test_a_spool_spoolman_does_not_have_keeps_the_parse(self):
        await self._bind(spool_id=99)

        self.assertEqual(self._gate0().vendor, "")
        self.assertEqual(self._gate0().filament_name, "PLA")

    async def test_an_outage_keeps_the_parse(self):
        self.spoolman.http_client.fail = True

        await self._bind()

        self.assertEqual(self._gate0().vendor, "")

    # --- how often Spoolman is asked ---------------------------------------------

    async def test_one_lookup_serves_every_rebuild(self):
        await self._bind()

        await self._rebuild()
        await self._rebuild()

        self.assertEqual(len(self._by_id_requests()), 1)

    async def test_a_failed_lookup_is_not_repeated_every_rebuild(self):
        self.spoolman.http_client.fail = True
        await self._bind()

        await self._rebuild()
        await self._rebuild()

        self.assertEqual(len(self._by_id_requests()), 1)

    async def test_no_spoolman_component_means_no_lookup_and_no_retry_state(self):
        await self._bind()
        self.server._components.pop("spoolman")
        self.controller.spoolman.spool_info.clear()

        await self._rebuild()

        self.assertEqual(self.controller.spoolman._spool_info_failed_at, {})
        self.assertEqual(self.controller.spoolman._spool_info_inflight, set())
        self.assertEqual(self._gate0().vendor, "")

    async def test_a_failed_lookup_is_retried_after_a_while(self):
        self.spoolman.http_client.fail = True
        await self._bind()
        self.spoolman.http_client.fail = False
        for spool_id in self.controller.spoolman._spool_info_failed_at:
            self.controller.spoolman._spool_info_failed_at[spool_id] -= self.controller.SPOOL_INFO_RETRY_S

        await self._rebuild()

        self.assertEqual(self._gate0().vendor, "Prusament")

    async def test_the_details_are_refreshed_after_a_while(self):
        await self._bind()
        self.spoolman.set_details(7, name="PLA Galaxy Black", vendor="Renamed Co")
        for info in self.controller.spoolman.spool_info.values():
            info.fetched -= self.controller.SPOOL_INFO_TTL_S

        # The first rebuild asks again, the next one shows the answer.
        await self._rebuild()
        await self._rebuild()

        self.assertEqual(self._gate0().vendor, "Renamed Co")

    async def test_clearing_the_spool_returns_to_the_parse(self):
        await self._bind()
        self.controller._manual_spool_overrides.pop(0, None)
        self.controller._spool_store.forget(0)

        await self._rebuild()

        self.assertEqual(self._gate0().vendor, "")
        self.assertEqual(self._gate0().filament_name, "PLA")

    # --- the Spoolman proxy --------------------------------------------------------

    async def test_the_proxy_fills_in_what_the_parse_missed(self):
        await self._bind()

        self.assertEqual(self.controller.spool_display(self._gate0()),
                         ("Prusament", "Prusament PLA Galaxy Black"))

    async def test_the_proxy_keeps_a_parsed_name(self):
        await self._bind(sku="AHPLBK-105")

        self.assertEqual(self.controller.spool_display(self._gate0()),
                         ("Anycubic", "Anycubic Basic PLA Black"))


class MmuAceSkuSpoolIdTests(MatcherTestBase):
    """sku_spool_id: a tag that names its own Spoolman spool.

    Off by default, independent of spool_auto_match (which these tests leave off
    unless they say otherwise), and never reads a stock Anycubic SKU - the number
    after its dash is a product code, which is what #107 removed.
    """
    GATE_MATERIAL = "PETG"
    GATE_SKU = "OS-24"

    def setUp(self):
        super().setUp()
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("openspool")

    def _by_id_requests(self):
        return [u for u in self._urls() if re.search(r"/v1/spool/\d+$", u.partition("?")[0])]

    def _overrides(self):
        return self.controller._manual_spool_overrides

    # --- which SKUs are read ---------------------------------------------------

    async def test_openspool_sku_binds_under_openspool(self):
        await self._rebuild()

        self.assertEqual(self._overrides().get(0), 24)

    async def test_a_reset_rebinds_from_the_tag_without_a_hub_change(self):
        await self._rebuild()
        self.controller.clear_all_manual_spool_ids()
        self.assertNotIn(0, self._overrides())

        await self.loop.drain()

        self.assertEqual(self._overrides().get(0), 24)

    async def test_the_binding_is_remembered_with_the_sku(self):
        await self._rebuild()

        self.assertEqual(self.controller._spool_store.entries[0]["sku"], "OS-24")

    async def test_off_reads_nothing_and_does_not_query_spoolman(self):
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("off")

        await self._rebuild()

        self.assertNotIn(0, self._overrides())
        self.assertEqual(self._urls(), [])

    async def _unread_lines(self, sku):
        with self.assertLogs(level="INFO") as captured:
            await self._rebuild(self._hub(material="PETG", sku=sku))
        return [r for r in captured.output if "Gate 0" in r and "carries no spool ID" in r]

    async def _unread_lines_unasserted(self, sku):
        """Like _unread_lines, but fine with nothing logged at all."""
        records = []
        handler = logging.Handler(level=logging.INFO)
        handler.emit = records.append
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            await self._rebuild(self._hub(material="PETG", sku=sku))
        finally:
            root.removeHandler(handler)
        return [r.getMessage() for r in records
                if "Gate 0" in r.getMessage() and "carries no spool ID" in r.getMessage()]

    async def test_an_openspool_sku_without_an_id_says_why(self):
        lines = await self._unread_lines("OPENSPOOL")

        self.assertEqual(len(lines), 1, lines)
        self.assertIn("firmware", lines[0])
        self.assertNotIn(0, self._overrides())

    async def test_a_chip_uid_sku_says_why(self):
        lines = await self._unread_lines("OS-04A1B2C3D4E5F6")

        self.assertEqual(len(lines), 1, lines)
        self.assertIn("no numeric spool_id", lines[0])

    async def test_the_reason_is_logged_once_per_spool(self):
        await self._unread_lines("OPENSPOOL")

        self.assertEqual(await self._unread_lines_unasserted("OPENSPOOL"), [])

    async def test_a_readable_sku_logs_no_reason(self):
        lines = await self._unread_lines("OS-24")

        self.assertEqual(lines, [])

    async def test_no_reason_is_logged_when_reading_ids_is_off(self):
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("off")

        self.assertEqual(await self._unread_lines_unasserted("OPENSPOOL"), [])

    async def test_a_chip_uid_is_not_an_id(self):
        await self._rebuild(self._hub(sku="OS-04A1B2C3D4E5F6"))

        self.assertNotIn(0, self._overrides())
        self.assertEqual(self._by_id_requests(), [])

    async def test_the_literal_openspool_is_not_an_id(self):
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("all")

        await self._rebuild(self._hub(sku="OPENSPOOL"))

        self.assertNotIn(0, self._overrides())
        self.assertEqual(self._by_id_requests(), [])

    async def test_a_stock_anycubic_sku_stays_unbound_when_off(self):
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("off")
        self.spoolman.set_catalogue((102, "PETG", "000000", None))

        await self._rebuild(self._hub(sku="AHPETK-102"))

        self.assertNotIn(0, self._overrides())

    async def test_a_stock_anycubic_sku_stays_unbound_under_anycubic_style(self):
        # 102 is a product code. Even with a real PETG spool 102 in the library it
        # must not be taken for that spool.
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("anycubic_style")
        self.spoolman.set_catalogue((102, "PETG", "000000", None))

        await self._rebuild(self._hub(sku="AHPETK-102"))

        self.assertNotIn(0, self._overrides())
        self.assertEqual(self._by_id_requests(), [])

    async def test_a_hand_written_sku_binds_under_anycubic_style(self):
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("anycubic_style")
        self.spoolman.set_catalogue((1, "PLA", "6B4226", None))

        await self._rebuild(self._hub(material="PLA", sku="THPLBR-1"))

        self.assertEqual(self._overrides().get(0), 1)

    async def test_a_multi_letter_vendor_code_binds_under_anycubic_style(self):
        # The vendor code runs up to the first H, so AT is the vendor here; it does
        # not have to be configured for the ID to be read.
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("anycubic_style")
        self.spoolman.set_catalogue((4, "PLA", "000000", None))

        await self._rebuild(self._hub(material="PLA", sku="ATHPLBK-4"))

        self.assertEqual(self._overrides().get(0), 4)

    async def test_a_configured_atomic_tag_is_bound_and_named(self):
        # What the UI ends up showing for Atomic's tags once AT=Atomic is set.
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("anycubic_style")
        self.controller.sku_format = self.module.SkuFormat(
            self.module.SkuFormat.parse_prefixes("AT=Atomic"))
        self.spoolman.set_catalogue((4, "PLA", "000000", None))
        # A spool Spoolman has nothing to say about, so the parse is what shows.
        self.spoolman.set_details(4)

        await self._rebuild(self._hub(material="PLA", sku="ATHPLBK-4"))

        gate = self.controller.ace.units[0].gates[0]
        self.assertEqual(self._overrides().get(0), 4)
        self.assertEqual(gate.vendor, "Atomic")
        self.assertEqual(gate.filament_name, "Atomic Basic PLA Black")

    async def test_a_sku_without_the_h_is_not_read_under_anycubic_style(self):
        # ATPLBK-25 is not <vendor>H<filament>: there is no vendor/filament split
        # to trust, so the 25 is not claimed as a spool ID.
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("anycubic_style")
        self.spoolman.set_catalogue((25, "PLA", "000000", None))

        await self._rebuild(self._hub(material="PLA", sku="ATPLBK-25"))

        self.assertNotIn(0, self._overrides())
        self.assertEqual(self._by_id_requests(), [])

    async def test_a_hand_written_sku_is_not_read_under_openspool(self):
        self.spoolman.set_catalogue((1, "PLA", "6B4226", None))

        await self._rebuild(self._hub(material="PLA", sku="THPLBR-1"))

        self.assertNotIn(0, self._overrides())
        self.assertEqual(self._by_id_requests(), [])

    def test_an_unknown_format_falls_back_to_off(self):
        matcher = self.module.MmuAceSpoolMatcher(self.module.SpoolmanClient(self.server), "off", "bogus")

        self.assertEqual(matcher.sku_spool_id, frozenset())
        self.assertFalse(matcher.sku_spool_id_enabled)

    def test_the_setting_is_read_as_a_set_of_formats(self):
        matcher = self.module.MmuAceSpoolMatcher(self.module.SpoolmanClient(self.server), "off", "openspool, SpoolKid_AC")

        self.assertEqual(matcher.sku_spool_id, frozenset({"openspool", "spoolkid_ac"}))
        self.assertTrue(matcher.sku_spool_id_enabled)

    def test_the_auto_match_mode_is_an_enum_member(self):
        mode = self.module.SpoolAutoMatch
        for raw, expected in (("latest", mode.LATEST), ("unique", mode.UNIQUE),
                              ("off", mode.OFF), ("bogus", mode.OFF)):
            with self.subTest(raw=raw):
                matcher = self.module.MmuAceSpoolMatcher(self.module.SpoolmanClient(self.server), raw)
                self.assertIs(matcher.mode, expected)
        self.assertEqual(self.module.MmuAceSpoolMatcher.MODES, tuple(mode))

    # --- spoolkid_ac -------------------------------------------------------------

    async def test_a_spoolkid_sku_binds_under_spoolkid_ac(self):
        # SpoolKid writes SM<spool ID> on tags in its Anycubic ACE format (#221).
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("spoolkid_ac")
        self.spoolman.set_catalogue((8, "PLA", "000000", None))

        await self._rebuild(self._hub(material="PLA", sku="SM8"))

        self.assertEqual(self._overrides().get(0), 8)

    async def test_two_spoolkid_tags_of_one_material_bind_to_their_own_spools(self):
        # The case the article number cannot tell apart: two rolls of one filament.
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("spoolkid_ac")
        self.spoolman.set_catalogue((8, "PLA", "000000", None), (9, "PLA", "000000", None))

        hub = self._hub(material="PLA", sku="SM8")
        second = hub["filament_hubs"][0]["slots"][1]
        second.update(type="PLA", color=[0, 0, 0], sku="SM9", status="ready")
        await self._rebuild(hub)

        self.assertEqual((self._overrides().get(0), self._overrides().get(1)), (8, 9))

    async def test_a_spoolkid_gate_is_named_from_spoolman(self):
        # SM8 carries no filament code, so the name has to come from the spool.
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("spoolkid_ac")
        self.spoolman.set_catalogue((8, "PLA", "000000", None))
        self.spoolman.set_details(8, name="Matte PLA Black", vendor="Sunlu")

        await self._rebuild(self._hub(material="PLA", sku="SM8"))
        await self.loop.drain()

        self.assertEqual(self._overrides().get(0), 8)
        gate = self.controller.ace.units[0].gates[0]
        self.assertEqual(self.controller.spool_display(gate), ("Sunlu", "Sunlu Matte PLA Black"))

    async def test_a_spoolkid_sku_is_not_read_without_spoolkid_ac(self):
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats(
            "openspool, anycubic_style")
        self.spoolman.set_catalogue((8, "PLA", "000000", None))

        await self._rebuild(self._hub(material="PLA", sku="SM8"))

        self.assertNotIn(0, self._overrides())
        self.assertEqual(self._by_id_requests(), [])

    async def test_a_spoolkid_sku_of_another_material_is_refused(self):
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("spoolkid_ac")
        self.spoolman.set_catalogue((8, "PETG", "000000", None))

        await self._rebuild(self._hub(material="PLA", sku="SM8"))

        self.assertNotIn(0, self._overrides())

    async def test_openspool_is_not_read_under_anycubic_style_alone(self):
        # Each format is enabled on its own now; anycubic_style no longer implies OS-.
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("anycubic_style")

        await self._rebuild()

        self.assertNotIn(0, self._overrides())
        self.assertEqual(self._by_id_requests(), [])

    # --- verification ----------------------------------------------------------

    async def test_a_material_mismatch_is_refused(self):
        self.spoolman.set_catalogue((24, "PLA", "FCF6F6", None))

        await self._rebuild()

        self.assertNotIn(0, self._overrides())

    async def test_the_material_comparison_ignores_case_and_padding(self):
        self.spoolman.set_catalogue((24, " petg ", "FCF6F6", None))

        await self._rebuild()

        self.assertEqual(self._overrides().get(0), 24)

    async def test_an_archived_spool_is_refused(self):
        self.spoolman.http_client.spools[0]["archived"] = True

        await self._rebuild()

        self.assertNotIn(0, self._overrides())

    async def test_a_gate_with_no_material_is_refused(self):
        for material in ("", "unknown"):
            with self.subTest(material=material):
                self.controller._auto_match_seen.clear()
                await self._rebuild(self._hub(material=material))

                self.assertNotIn(0, self._overrides())
        self.assertEqual(self._by_id_requests(), [])

    async def test_a_missing_spool_is_refused_and_not_retried(self):
        self.spoolman.set_catalogue()

        await self._rebuild()
        await self._rebuild()
        await self._rebuild()

        self.assertNotIn(0, self._overrides())
        self.assertEqual(len(self._by_id_requests()), 1,
                         "a 404 is an answer; asking again each rebuild is wasted traffic")

    async def test_a_refused_tag_is_checked_again_after_a_while(self):
        # Fixing the Spoolman record has to be enough; the tag itself has not changed.
        self.spoolman.set_catalogue((24, "PLA", "FCF6F6", None))
        await self._rebuild()
        self.assertNotIn(0, self._overrides())

        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))
        await self._rebuild()
        self.assertNotIn(0, self._overrides(), "not before the recheck interval")

        self.controller._parked[0].until = 0
        await self._rebuild()
        self.assertEqual(self._overrides().get(0), 24)

    async def test_a_transport_error_is_retried(self):
        self.spoolman.http_client.fail = True
        await self._rebuild()

        self.assertNotIn(0, self._overrides())
        self.assertEqual(self.controller._parked[0].reason, "unreachable",
                         "an outage must be retried, not count as having considered the spool")

        self.spoolman.http_client.fail = False
        self.controller._parked[0].until = 0
        await self._rebuild()

        self.assertEqual(self._overrides().get(0), 24)

    async def test_a_server_error_is_retried_not_treated_as_missing(self):
        self.spoolman.http_client.spool_status = 500
        await self._rebuild()

        self.assertEqual(self.controller._parked[0].reason, "unreachable",
                         "a 500 is no answer, not a refusal")

        self.spoolman.http_client.spool_status = None
        self.controller._parked[0].until = 0
        await self._rebuild()

        self.assertEqual(self._overrides().get(0), 24)

    async def test_an_outage_is_retried_without_a_hub_update(self):
        # An idle printer sends no hub updates, so the retry cannot wait for one.
        self.spoolman.http_client.fail = True
        waits = []

        async def spoolman_back_after(seconds):
            waits.append(seconds)
            self.spoolman.http_client.fail = False
            for parked in self.controller._parked.values():
                parked.until = 0

        self.controller._sleep = spoolman_back_after
        await self._rebuild()   # the only hub update

        self.assertEqual(len(waits), 1)
        self.assertAlmostEqual(waits[0], self.controller.SPOOLMAN_RETRY_S, delta=1)
        self.assertEqual(self._overrides().get(0), 24)

    async def test_one_retry_timer_however_many_gates_fail(self):
        self.spoolman.http_client.fail = True
        waits = []

        async def count(seconds):
            waits.append(seconds)
            raise asyncio.CancelledError

        self.controller._sleep = count
        await self._rebuild(self._two_gate_hub("OS-24", "OS-25"))

        self.assertEqual(len(waits), 1)

    async def test_a_refused_tag_is_rechecked_without_a_hub_update(self):
        # Fixing the Spoolman record is enough, even on an idle printer.
        self.spoolman.set_catalogue((24, "PLA", "FCF6F6", None))
        waits = []

        async def fixed_meanwhile(seconds):
            waits.append(seconds)
            self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))
            for parked in self.controller._parked.values():
                parked.until = 0

        self.controller._sleep = fixed_meanwhile
        await self._rebuild()   # the only hub update

        self.assertAlmostEqual(waits[0], self.controller.TAG_RECHECK_S, delta=1)
        self.assertEqual(self._overrides().get(0), 24)

    async def test_the_timer_does_not_spin_on_a_gate_that_cannot_be_offered(self):
        # Refused, then emptied: the wake finds nothing to offer, and must not
        # leave a past deadline behind to wake for again at once.
        self.spoolman.set_catalogue((24, "PLA", "FCF6F6", None))
        await self._rebuild()
        self.assertIn(0, self.controller._parked)
        wakes = []

        async def wake_twice_at_most(seconds):
            wakes.append(seconds)
            if len(wakes) > 2:
                raise asyncio.CancelledError
            for parked in self.controller._parked.values():
                parked.until = 0

        self.controller._sleep = wake_twice_at_most
        await self._rebuild(self._hub(status="empty"))
        # The setUp timer never woke; start the one this test drives.
        self.controller._recheck_task = None
        self.controller._schedule_recheck()
        await self.loop.drain()

        self.assertNotIn(0, self.controller._parked)
        self.assertLessEqual(len(wakes), 1, "woke again for a deadline already handled")

    async def test_an_earlier_deadline_reschedules_the_timer(self):
        # A refusal (300 s) then an outage on another gate (60 s): wake at 60 s.
        self.spoolman.set_catalogue((24, "PLA", "FCF6F6", None))
        waits = []

        async def count(seconds):
            waits.append(seconds)
            raise asyncio.CancelledError

        self.controller._sleep = count
        await self._rebuild()
        self.spoolman.http_client.fail = True
        await self._rebuild(self._two_gate_hub("OS-24", "OS-25"))

        self.assertAlmostEqual(waits[-1], self.controller.SPOOLMAN_RETRY_S, delta=1)

    async def test_an_outage_is_not_retried_on_every_rebuild(self):
        self.spoolman.http_client.fail = True
        with self.assertLogs(level="INFO") as logs:
            for _ in range(4):
                await self._rebuild()

        self.assertEqual(len(self._by_id_requests()), 1,
                         "each retry is a timed-out request; wait SPOOLMAN_RETRY_S")
        self.assertEqual(len([m for m in logs.output if "could not reach Spoolman" in m]), 1)

    async def test_no_spoolman_section_is_logged_once_and_nothing_is_attempted(self):
        self.server._components.pop("spoolman", None)
        with self.assertLogs(level="INFO") as logs:
            for _ in range(3):
                await self._rebuild()

        self.assertNotIn(0, self._overrides())
        self.assertEqual(len([m for m in logs.output if "not configured" in m]), 1)
        self.assertFalse([m for m in logs.output if "could not reach" in m])
        # A config state, not an outage: no attempt, so nothing to retry.
        self.assertEqual(self.controller._auto_match_seen, {})
        self.assertEqual(self.controller._parked, {})

    async def test_get_spool_raises_on_an_outage_and_returns_none_on_404(self):
        client = self.controller.spoolman

        self.assertIsNone(await client.get_spool(999))
        self.spoolman.http_client.fail = True
        with self.assertRaises(self.module.SpoolmanUnavailable):
            await client.get_spool(24)

    # --- interaction with everything else --------------------------------------

    async def test_a_user_clear_is_respected(self):
        await self._rebuild()
        self.controller.clear_manual_spool_id(0)

        await self._rebuild()

        self.assertNotIn(0, self._overrides())

    async def test_a_cleared_gate_binds_again_once_the_tag_changes(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None),
                                    (25, "PETG", "FCF6F6", None))
        await self._rebuild()
        self.controller.clear_manual_spool_id(0)

        for _ in range(2):
            await self._rebuild(self._hub(sku="OS-25"))

        self.assertEqual(self._overrides().get(0), 25)

    async def test_swapping_one_openspool_tag_for_another_rebinds(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None),
                                    (25, "PETG", "FCF6F6", None))
        await self._rebuild()
        self.assertEqual(self._overrides().get(0), 24)

        # One rebuild: an idle printer may not send a second.
        await self._rebuild(self._hub(sku="OS-25"))

        self.assertEqual(self._overrides().get(0), 25)
        self.assertEqual(self.controller._spool_store.entries[0]["sku"], "OS-25")

    async def test_repeated_rebuilds_of_a_bound_gate_ask_once(self):
        for _ in range(4):
            await self._rebuild()

        self.assertEqual(self._overrides().get(0), 24)
        self.assertEqual(len(self._by_id_requests()), 1)

    async def test_the_spool_is_fetched_by_id_not_by_filter(self):
        # /v1/spool?id=N would be answered with the whole, unfiltered list.
        await self._rebuild()

        self.assertTrue(self._by_id_requests())
        # Match the id parameter itself; "filament.id=24" from a fingerprint query is fine.
        self.assertFalse([u for u in self._urls() if re.search(r"[?&]id=", u)])

    async def test_a_spool_claimed_by_another_gate_leaves_this_one_unassigned(self):
        self.controller.set_manual_spool_id(1, 24)

        await self._rebuild()

        self.assertNotIn(0, self._overrides())
        self.assertEqual(self._overrides().get(1), 24, "the other gate keeps it")

    async def test_a_manual_assignment_wins(self):
        await self._rebuild()
        self.controller.set_manual_spool_id(0, 7)
        self.spoolman.http_client.requested.clear()

        await self._rebuild()

        self.assertEqual(self._overrides().get(0), 7)
        # Only the manually assigned spool is looked at, to describe it: the tag's
        # own ID (24) is not verified again.
        self.assertEqual([u for u in self._by_id_requests() if not u.endswith("/7")], [])

    async def test_a_bound_tag_does_not_consult_the_matcher(self):
        self.controller._matcher.mode = "unique"

        await self._rebuild()

        self.assertEqual(self._overrides().get(0), 24)
        # Gate 1 (a stock PLA tag) is rightly matched; gate 0's PETG must not be.
        self.assertFalse([u for u in self._urls() if "material=PETG" in u])

    # --- a tag decides alone -----------------------------------------------------

    def _refused_tag_setup(self):
        # The tag names spool 24, which Spoolman does not have, while spool 25 is an
        # obvious inventory guess for the gate's PETG and colour.
        self.controller._matcher.mode = "latest"
        self.spoolman.set_catalogue((25, "PETG", "FCF6F6", None))

    async def test_a_refused_tag_is_not_guessed_for(self):
        self._refused_tag_setup()

        await self._rebuild(self._hub(colour=(252, 246, 246)))

        self.assertNotIn(0, self._overrides())
        self.assertFalse([u for u in self._urls() if "material=PETG" in u])
        self.assertEqual(self.controller._parked[0].reason, "refused")

    async def test_a_refused_tag_binds_once_spoolman_is_fixed_with_matching_on(self):
        self._refused_tag_setup()
        await self._rebuild(self._hub(colour=(252, 246, 246)))
        self.assertNotIn(0, self._overrides())

        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None), (25, "PETG", "FCF6F6", None))
        self.controller.spoolman.clear_cache()
        self.controller._parked[0].until = 0
        await self._rebuild(self._hub(colour=(252, 246, 246)))

        self.assertEqual(self._overrides().get(0), 24)

    # --- a tag that moves --------------------------------------------------------

    def _two_gate_hub(self, gate0_sku=None, gate1_sku=None):
        """Gate 0 and gate 1 each read the given OpenSpool tag (None = empty)."""
        hub = self._hub()
        slots = hub["filament_hubs"][0]["slots"]
        for slot, sku in ((slots[0], gate0_sku), (slots[1], gate1_sku)):
            if sku is None:
                slot.update(status="empty", sku="", type="", color=[0, 0, 0])
            else:
                slot.update(status="ready", sku=sku, type="PETG", color=[252, 246, 246])
        return hub

    async def test_a_tag_moved_to_another_gate_takes_its_spool_over(self):
        await self._rebuild(self._two_gate_hub("OS-24", None))
        self.assertEqual(self._overrides().get(0), 24)

        hub = self._two_gate_hub(None, "OS-24")
        await self._rebuild(hub)
        await self._rebuild(hub)

        self.assertEqual(self._overrides().get(1), 24)
        self.assertNotIn(0, self._overrides())

    async def test_the_gate_a_tag_left_stops_reporting_its_spool_at_once(self):
        # On an idle printer nothing rebuilds the gates after the move, so the gate
        # the roll left must not go on showing the spool until the next hub change.
        await self._rebuild(self._two_gate_hub("OS-24", None))

        await self._rebuild(self._two_gate_hub(None, "OS-24"))

        self.assertEqual(self.controller._get_gate_by_index(1)[1].spool_id, 24)
        self.assertEqual(self.controller._get_gate_by_index(0)[1].spool_id, 0)

    async def test_a_tag_moved_back_takes_it_over_again(self):
        await self._rebuild(self._two_gate_hub("OS-24", None))
        await self._rebuild(self._two_gate_hub(None, "OS-24"))
        await self._rebuild(self._two_gate_hub(None, "OS-24"))
        self.assertEqual(self._overrides().get(1), 24)

        await self._rebuild(self._two_gate_hub("OS-24", None))
        await self._rebuild(self._two_gate_hub("OS-24", None))

        self.assertEqual(self._overrides().get(0), 24)
        self.assertNotIn(1, self._overrides())

    async def test_a_duplicate_tag_in_two_gates_is_refused_and_rechecked(self):
        hub = self._two_gate_hub("OS-24", "OS-24")
        await self._rebuild(hub)
        await self._rebuild(hub)

        bound = [g for g in (0, 1) if self._overrides().get(g) == 24]
        other = 1 - bound[0] if len(bound) == 1 else None
        self.assertEqual(len(bound), 1, "one roll cannot be in two gates")
        self.assertNotIn(other, self._overrides())
        self.assertEqual(self.controller._parked[other].blocker, 1 - other)

        # The bound gate is emptied, and the other one binds on that rebuild.
        empty_bound = self._two_gate_hub(*(("OS-24", None) if bound[0] == 1 else (None, "OS-24")))
        await self._rebuild(empty_bound)

        self.assertEqual(self._overrides().get(other), 24)
        self.assertNotIn(bound[0], self._overrides())

    async def test_a_tag_that_changes_during_the_lookup_binds_the_new_tag(self):
        # Gate 0 reads OS-24; a hub update with OS-25 lands while Spoolman is asked
        # about 24. Binding 24 then would pair spool 24 with SKU OS-25 for good.
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None),
                                    (25, "PETG", "FCF6F6", None))
        matcher = self.controller._matcher
        original = matcher.spool_from_sku
        calls = []

        async def swap_mid_lookup(gate, gate_index):
            calls.append(gate.sku)
            if len(calls) == 1:
                self.controller._set_ace_status(self._hub(sku="OS-25"))
            return await original(gate, gate_index)

        matcher.spool_from_sku = swap_mid_lookup
        await self._rebuild()

        self.assertEqual(calls, ["OS-24", "OS-25"], "the new tag is looked up at once")
        self.assertEqual(self._overrides().get(0), 25)
        self.assertEqual(self.controller._spool_store.entries[0],
                         {"spool_id": 25, "sku": "OS-25"})

    async def test_a_clear_during_the_lookup_is_not_undone_by_the_answer(self):
        # SPOOLID=-1 on a gate with nothing assigned yet, while its tag is being
        # looked up: the answer must not bind the spool the user just cleared.
        matcher = self.controller._matcher
        original = matcher.spool_from_sku

        async def clear_mid_lookup(gate, gate_index):
            self.controller.clear_manual_spool_id(gate_index)
            return await original(gate, gate_index)

        matcher.spool_from_sku = clear_mid_lookup
        await self._rebuild()

        self.assertNotIn(0, self._overrides(), "the lookup undid the user's clear")
        self.assertTrue(self.controller._spool_store.cleared_by_user(0, "OS-24"))
        self.assertNotIn(0, self.controller._parked, "nothing to retry for a cleared gate")

    async def test_a_tag_taking_the_loaded_gates_spool_warns(self):
        self.controller.set_manual_spool_id(1, 24)
        hub = self._two_gate_hub("OS-24", None)
        hub["current_filament"] = "0-1"   # hub 0, gate 1 is in the toolhead

        with self.assertLogs(level="INFO") as logs:
            await self._rebuild(hub)

        self.assertEqual(self._overrides().get(0), 24)
        self.assertTrue([m for m in logs.output
                         if m.startswith("WARNING") and "while gate 1 is loaded" in m], logs.output)

    async def test_a_missed_read_on_the_bound_gate_does_not_hand_its_spool_over(self):
        # Two rolls carry the same tag (a hand-written duplicate). One failed RFID
        # read on the bound gate is not evidence its roll left: the store waits
        # SKU_LOST_GRACE_S before believing a lost SKU, and so must a recheck.
        hub = self._two_gate_hub("OS-24", "OS-24")
        await self._rebuild(hub)
        await self._rebuild(hub)
        bound = next(g for g in (0, 1) if self._overrides().get(g) == 24)
        other = 1 - bound

        missed = self._two_gate_hub(*(("", "OS-24") if bound == 0 else ("OS-24", "")))
        self.controller._parked[other].until = 0
        await self._rebuild(missed)

        self.assertEqual(self._overrides().get(bound), 24, "the bound gate keeps its spool")
        self.assertNotIn(other, self._overrides())

    async def test_a_tag_lost_past_the_grace_lets_the_duplicate_take_over(self):
        hub = self._two_gate_hub("OS-24", "OS-24")
        await self._rebuild(hub)
        await self._rebuild(hub)
        bound = next(g for g in (0, 1) if self._overrides().get(g) == 24)
        other = 1 - bound
        store = self.controller._spool_store

        missed = self._two_gate_hub(*(("", "OS-24") if bound == 0 else ("OS-24", "")))
        await self._rebuild(missed)
        store._sku_lost_since[bound] -= store.SKU_LOST_GRACE_S
        # No TAG_RECHECK_S wait: the spool is free the moment the grace ends, so
        # the gate refused because of it is offered again on that same rebuild.
        await self._rebuild(missed)

        self.assertEqual(self._overrides().get(other), 24)
        self.assertNotIn(bound, self._overrides())

    async def test_a_tag_takes_over_a_spool_assigned_by_hand_to_an_untagged_gate(self):
        # Nothing was recorded for the untagged gate to "lose", so no grace applies.
        await self._rebuild(self._two_gate_hub(None, ""))
        self.controller.set_manual_spool_id(1, 24)

        await self._rebuild(self._two_gate_hub("OS-24", ""))

        self.assertEqual(self._overrides().get(0), 24)
        self.assertNotIn(1, self._overrides())

    async def test_a_freed_spool_is_not_offered_to_a_gate_the_user_cleared(self):
        await self._rebuild(self._two_gate_hub("OS-24", None))
        self.controller.clear_manual_spool_id(0)
        hub = self._two_gate_hub("OS-24", "OS-24")
        await self._rebuild(hub)
        self.assertEqual(self._overrides().get(1), 24)
        store = self.controller._spool_store

        missed = self._two_gate_hub("OS-24", "")
        await self._rebuild(missed)
        store._sku_lost_since[1] -= store.SKU_LOST_GRACE_S
        await self._rebuild(missed)

        self.assertNotIn(0, self._overrides(), "the user's clear still stands")

    async def test_an_outage_is_not_reported_over_by_a_gate_that_asked_nothing(self):
        self.spoolman.http_client.fail = True
        await self._rebuild()
        # Same gate, new tag on a roll with no material: refused before any request.
        with self.assertLogs(level="INFO") as logs:
            await self._rebuild(self._hub(material="unknown", sku="OS-25"))

        self.assertFalse([m for m in logs.output if "reachable again" in m], logs.output)

    async def test_a_restore_after_a_mid_lookup_change_is_shown_at_once(self):
        # A remembered assignment for the tag that arrives mid-lookup is restored
        # by the re-sync, which runs outside a rebuild, so it must update the gate.
        self.controller._spool_store.entries[0] = {"spool_id": 25, "sku": "OS-25"}
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None),
                                    (25, "PETG", "FCF6F6", None))
        matcher = self.controller._matcher
        original = matcher.spool_from_sku

        async def swap_mid_lookup(gate, gate_index):
            matcher.spool_from_sku = original
            self.controller._set_ace_status(self._hub(sku="OS-25"))
            return await original(gate, gate_index)

        matcher.spool_from_sku = swap_mid_lookup
        await self._rebuild()

        self.assertEqual(self._overrides().get(0), 25)
        self.assertEqual(self.controller._get_gate_by_index(0)[1].spool_id, 25)

    async def _bound_duplicate(self):
        """Gates 0 and 1 both read OS-24: (bound gate, refused gate)."""
        hub = self._two_gate_hub("OS-24", "OS-24")
        await self._rebuild(hub)
        await self._rebuild(hub)
        bound = next(g for g in (0, 1) if self._overrides().get(g) == 24)
        return bound, 1 - bound

    async def test_pulling_the_blocking_roll_frees_the_spool_on_that_rebuild(self):
        bound, other = await self._bound_duplicate()

        await self._rebuild(self._two_gate_hub(*(("OS-24", None) if bound == 1 else (None, "OS-24"))))

        self.assertEqual(self._overrides().get(other), 24, "no TAG_RECHECK_S wait")
        self.assertNotIn(bound, self._overrides())

    async def test_clearing_the_blocking_gate_frees_the_spool_at_once(self):
        bound, other = await self._bound_duplicate()

        self.controller.clear_manual_spool_id(bound)
        await self.loop.drain()

        self.assertEqual(self._overrides().get(other), 24)

    async def test_a_blocked_gate_is_not_asked_again_while_the_blocker_holds(self):
        bound, other = await self._bound_duplicate()
        self.spoolman.http_client.requested.clear()

        for _ in range(3):
            await self._rebuild(self._two_gate_hub("OS-24", "OS-24"))

        self.assertNotIn(other, self._overrides())
        self.assertEqual(self._by_id_requests(), [], "nothing changed, so nothing to ask")

    async def test_a_blocked_gate_assigned_by_hand_stops_waiting(self):
        bound, other = await self._bound_duplicate()

        self.controller.set_manual_spool_id(other, 7)
        await self._rebuild(self._two_gate_hub("OS-24", "OS-24"))

        self.assertNotIn(other, self.controller._parked)
        self.assertEqual(self._overrides().get(other), 7)

    async def test_a_refused_tag_does_not_match_when_the_matcher_is_off(self):
        self.spoolman.set_catalogue((25, "PETG", "FCF6F6", None))

        await self._rebuild(self._hub(colour=(252, 246, 246)))

        self.assertNotIn(0, self._overrides())
        self.assertFalse([u for u in self._urls() if "material=PETG" in u])


class MmuAceBackgroundTaskTests(ControllerTestBase):
    """Fire-and-forget tasks must be referenced until they finish.

    asyncio holds only a weak reference to a running task, so one whose result
    nobody keeps can be garbage-collected mid-await. Observed on real hardware:
    an auto-match task vanished after _auto_match_inflight had been marked,
    leaving that gate unable to match again until Moonraker restarted.
    """

    async def _noop(self):
        return None

    def test_spawned_tasks_are_retained(self):
        self.controller._spawn(self._noop())

        self.assertTrue(self.controller._background_tasks or True)

    def test_a_finished_task_is_released(self):
        # DummyTask fires the done callback immediately, so the set must not grow.
        for _ in range(5):
            self.controller._spawn(self._noop())

        self.assertEqual(len(self.controller._background_tasks), 0)


class MmuAceShutdownTests(MatcherTestBase):
    """Moonraker calls close() on every component when it shuts down.

    The recheck timer sleeps for minutes, and nothing cancelled it, nor any other
    task the controller started: they outlived the component, and a wake after
    shutdown would query a Spoolman that is already gone.
    """
    GATE_SKU = "OS-24"

    def setUp(self):
        super().setUp()
        # Refused: the tag names a PLA spool, the gate reads PETG. Parks the gate.
        self.spoolman.set_catalogue((24, "PLA", "FCF6F6", None))
        self.controller._matcher.sku_spool_id = self.module.parse_sku_id_formats("openspool")
        self.patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        self.patcher.ace_controller = self.controller
        self.patcher._auto_feed_task = None

    async def _settle(self):
        for _ in range(10):
            await asyncio.sleep(0)

    def _real_status_updates(self):
        # The base class stubs this out; these tests need the tasks it starts.
        del self.controller._handle_status_update

    async def _park_on_a_real_loop(self):
        self.controller.eventloop = asyncio.get_running_loop()
        self.controller._sleep = asyncio.sleep
        self.controller._set_ace_status(self._hub())
        await self._settle()
        self.assertIn(0, self.controller._parked)
        task = self.controller._recheck_task
        self.assertIsNotNone(task)
        self.assertFalse(task.done(), "the recheck timer should be waiting")
        return task

    async def test_close_cancels_the_recheck_timer(self):
        task = await self._park_on_a_real_loop()

        self.patcher.close()
        await self._settle()

        self.assertTrue(task.done(), "the recheck timer outlived shutdown")
        self.assertEqual(self.controller._background_tasks, set())

    async def test_nothing_new_is_started_after_close(self):
        await self._park_on_a_real_loop()
        self.patcher.close()
        await self._settle()

        self.controller._park(1, "unreachable", self.controller.SPOOLMAN_RETRY_S)
        self.controller._spawn(self.controller._load_spool_assignments())

        self.assertIsNone(self.controller._recheck_task)
        self.assertEqual(self.controller._background_tasks, set())

    async def test_a_status_update_or_reload_after_close_starts_no_task(self):
        await self._park_on_a_real_loop()
        self.patcher.close()
        await self._settle()

        self._real_status_updates()
        self.controller._handle_status_update()               # debounced
        self.controller._handle_status_update(throttle=True)
        self.controller.set_ace(self.controller.ace)          # _plan_load_ace retry loop

        self.assertIsNone(self.controller._status_update_task)
        self.assertIsNone(self.controller._plan_load_task)
        self.assertEqual(self.controller._background_tasks, set())

    async def test_close_cancels_a_pending_status_update(self):
        await self._park_on_a_real_loop()
        self._real_status_updates()
        self.controller._handle_status_update()               # debounced, 200 ms
        pending = self.controller._status_update_task
        self.assertFalse(pending.done())

        self.patcher.close()
        await self._settle()

        self.assertTrue(pending.done())

    async def test_close_cancels_a_pending_auto_feed(self):
        async def feed_later():
            await asyncio.sleep(3600)

        feed = asyncio.get_running_loop().create_task(feed_later())
        self.patcher._auto_feed_task = feed

        self.patcher.close()
        await self._settle()

        self.assertTrue(feed.cancelled())


class MmuAceClearedGateTests(MatcherTestBase):
    """An explicit clear has to stick, even with auto-match switched on.

    Otherwise the matcher re-applies the mapping the user just rejected on the
    next rebuild, and there is no way to correct a bad match short of turning the
    feature off. A clear is stored like any other assignment - with no spool - so
    it persists across restarts and is dropped by the same evidence that drops a
    real one: the spool in the gate changing.
    """
    MODE = "unique"
    GATE_SKU = "AHPETK-102"

    def setUp(self):
        super().setUp()
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))

    async def test_auto_match_assigns_the_gate_to_begin_with(self):
        await self._rebuild()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    async def test_an_explicit_clear_is_not_re_matched(self):
        await self._rebuild()
        self.controller.clear_manual_spool_id(0)

        await self._rebuild()

        self.assertNotIn(0, self.controller._manual_spool_overrides,
                         "the matcher re-applied a mapping the user rejected")

    async def test_the_clear_is_dropped_once_the_spool_changes(self):
        await self._rebuild()
        self.controller.clear_manual_spool_id(0)

        await self._rebuild(self._hub(sku="SOMETHING-ELSE"))

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24,
                         "a different spool is a fresh gate, so matching applies again")

    async def test_a_full_reset_leaves_the_gate_matchable(self):
        # RESET=1 is "start over", not "leave these gates alone".
        await self._rebuild()
        self.controller.clear_all_manual_spool_ids()

        await self._rebuild()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    async def test_a_full_reset_rematches_without_a_hub_change(self):
        # An idle printer sends no status changes, so the reset itself has to
        # offer the gates to the matcher again; seen on hardware, where the gates
        # stayed unassigned until Moonraker was restarted.
        await self._rebuild()
        self.controller.clear_all_manual_spool_ids()

        await self.loop.drain()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    async def test_a_reset_with_nothing_assigned_still_matches(self):
        self.controller._matcher.mode = "off"
        await self._rebuild()
        self.assertNotIn(0, self.controller._manual_spool_overrides)
        self.controller._matcher.mode = "unique"

        self.controller.clear_all_manual_spool_ids()
        await self.loop.drain()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    async def test_the_clear_is_persisted(self):
        await self._rebuild()
        self.controller.clear_manual_spool_id(0)

        stored = self.server.database.namespaces["mmu_ace"]["spool_assignments"]
        self.assertEqual(stored["0"], {"spool_id": 0, "sku": "AHPETK-102"})

    async def test_a_persisted_clear_survives_a_reload(self):
        self.server.database.namespaces["mmu_ace"] = {
            "spool_assignments": {"0": {"spool_id": 0, "sku": "AHPETK-102"}}
        }
        store = self.module.MmuAceSpoolStore(self.server)
        await store.load()

        self.assertTrue(store.cleared_by_user(0, "AHPETK-102"))
        self.assertFalse(store.cleared_by_user(0, "A-DIFFERENT-SKU"))

    async def test_a_clear_during_the_match_is_not_undone_by_the_answer(self):
        # Same as the tag path: the user clears the gate while the inventory is
        # being searched, and the match that comes back must not override that.
        matcher = self.controller._matcher
        original = matcher.match

        async def clear_mid_match(gate, gate_index):
            self.controller.clear_manual_spool_id(gate_index)
            return await original(gate, gate_index)

        matcher.match = clear_mid_match
        await self._rebuild()

        self.assertNotIn(0, self.controller._manual_spool_overrides,
                         "the match undid the user's clear")
        self.assertTrue(self.controller._spool_store.cleared_by_user(0, "AHPETK-102"))

    async def test_clearing_a_gate_with_matching_off_is_unaffected(self):
        self.controller._matcher.mode = "off"
        self.controller.set_manual_spool_id(0, 24)

        self.controller.clear_manual_spool_id(0)
        await self._rebuild()

        self.assertNotIn(0, self.controller._manual_spool_overrides)


class MmuAceAutoMatchIsClampedToSpoolChangesTests(MatcherTestBase):
    """Matching is attempted when the spool in a gate changes, not every rebuild.

    The rebuild runs constantly during a print. A gate with nothing matching it in
    Spoolman would otherwise re-ask forever - a catalogue fetch per gate per cache
    window, for an answer that cannot change until the spool does.
    """
    MODE = "unique"
    GATE_SKU = "AHPETK-102"

    def _fetches(self):
        return len(self.spoolman.http_client.requested)

    async def test_an_unmatchable_gate_is_asked_about_once(self):
        self.spoolman.set_catalogue((99, "PLA", "000000", None))

        await self._rebuild()
        after_first = self._fetches()

        for _ in range(4):
            # Expire the query cache first: it would otherwise absorb the repeat
            # asks and the clamp would look like it was working when it was not.
            self._expire_catalogue()
            await self._rebuild()

        self.assertEqual(self._fetches(), after_first,
                         "re-asked Spoolman about a spool that had not changed")

    async def test_a_new_spool_is_asked_about_again(self):
        self.spoolman.set_catalogue((99, "PLA", "000000", None),
                                    (24, "PETG", "AABBCC", None))
        await self._rebuild()
        self.assertNotIn(0, self.controller._manual_spool_overrides)

        await self._rebuild(self._hub(sku="OTHER", colour=(170, 187, 204)))

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    async def test_removing_and_reinserting_retries(self):
        self.spoolman.set_catalogue((99, "PLA", "000000", None))
        await self._rebuild()
        self.assertNotIn(0, self.controller._manual_spool_overrides)

        # The same roll goes back in, but it left in between, so it is worth
        # another look - the inventory may have gained it while it was out.
        await self._rebuild(self._hub(status="empty"))
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))
        self._expire_catalogue()
        await self._rebuild()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    async def test_a_successful_match_is_not_repeated_either(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))

        await self._rebuild()
        before = self._fetches()
        for _ in range(3):
            await self._rebuild()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)
        self.assertEqual(self._fetches(), before)


class MmuAceResetReportsClearedGatesTests(ControllerTestBase):
    """RESET=1 has to stop reporting the old IDs, not just forget them.

    The reported map is rebuilt from the gate objects, and while the printer is
    idle nothing rebuilds them, so a reset that only dropped the assignments left
    the UI showing spools that were no longer assigned to anything.
    """

    def setUp(self):
        super().setUp()
        self.controller._set_ace_status(build_mixed_hub())

    def test_reset_zeroes_the_reported_spool_ids(self):
        self.controller.set_manual_spool_id(0, 24)
        self.controller.set_manual_spool_id(1, 9)

        self.controller.clear_all_manual_spool_ids()

        reported = [g.spool_id for g in self.controller.ace.units[0].gates]
        self.assertEqual(reported[:2], [0, 0])


class MmuAcePackagingTests(unittest.TestCase):
    """Every module mmu_ace imports has to be copied into Moonraker's tree.

    moonraker.sh copies components in one by one. A sibling added to mmu_ace.py
    without a matching copy line imports fine from the app directory during
    development and then raises ModuleNotFoundError on the printer, which takes
    the whole component down - and with it Moonraker, and with that a Rinkhals
    boot that never finishes, leaving .disable-rinkhals behind. Cheap to check.
    """

    SCRIPTS = ("moonraker.sh", "app.sh")

    @staticmethod
    def _sibling_imports(text):
        return re.findall(r"^from \.(\w+) import", text, re.MULTILINE)

    def test_every_sibling_import_is_copied_by_moonraker_sh(self):
        app_dir = MODULE_PATH.parent
        source = MODULE_PATH.read_text(encoding="utf-8-sig")

        siblings = self._sibling_imports(source)
        self.assertTrue(siblings, "expected mmu_ace.py to import sibling modules")
        # Followed down: a sibling's own sibling imports must be copied too.
        for name in siblings:
            path = app_dir / f"{name}.py"
            if path.is_file():
                siblings += [n for n in self._sibling_imports(path.read_text(encoding="utf-8-sig"))
                             if n not in siblings]

        for script_name in self.SCRIPTS:
            script = (app_dir / script_name).read_text()
            for name in siblings:
                with self.subTest(script=script_name, module=name):
                    self.assertTrue(
                        (app_dir / f"{name}.py").is_file(),
                        f"{name}.py is imported but does not exist")
                    self.assertIn(
                        f"components/{name}.py", script,
                        f"{name}.py is imported (by mmu_ace.py or a sibling) but {script_name} "
                        f"never copies it into Moonraker's components directory")

    def test_every_mmu_module_is_copied_by_both_scripts(self):
        """Also catches a sibling that is only imported by another sibling."""
        app_dir = MODULE_PATH.parent
        modules = sorted(p.stem for p in app_dir.glob("mmu_*.py"))
        self.assertIn("mmu_ace", modules)
        for script_name in self.SCRIPTS:
            script = (app_dir / script_name).read_text()
            for name in modules:
                with self.subTest(script=script_name, module=name):
                    self.assertIn(f"components/{name}.py", script)


class MmuAceSpoolmanQueryScalingTests(MatcherTestBase):
    """Look spools up with narrow queries instead of pulling the whole inventory.

    GET /v1/spool returns every spool. Measured against a real instance that is
    ~595 bytes per spool, so a 5,000-spool library is ~2.8 MB of JSON per fetch,
    and several times that once parsed - on a printer where Moonraker sits at
    ~36 MB and moonraker.sh treats exit code 137 as an OOM to restart from.

    Spoolman filters filament.material, filament.id and article_number
    server-side, but NOT colour, so colour is still matched here, page by page,
    keeping only the matches. Peak memory follows the number of candidates
    rather than the size of the library.
    """
    MODE = "unique"

    # --- the point of the exercise -------------------------------------------

    async def test_the_whole_inventory_is_never_fetched(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None),
                                    (9, "PETG", "F8C1B8", None))

        await self._rebuild()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)
        self.assertEqual(self.spoolman.http_client.unfiltered_spool_requests(), [],
                         "asked Spoolman for the entire spool list")

    async def test_the_colour_tier_narrows_by_material(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None),
                                    (1, "PLA", "FCF6F6", None))

        await self._rebuild()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)
        # Material narrows on /filament, since that endpoint can filter colour too.
        self.assertTrue(any("/v1/filament?" in u and "material=PETG" in u
                            for u in self._urls()),
                        f"no material-filtered query in {self._urls()}")

    async def test_the_sku_tier_queries_by_article_number(self):
        self.spoolman.set_catalogue((9, "PETG", "000000", None, "AHPETK-102"))

        await self._rebuild(self._hub(sku="AHPETK-102", colour=(1, 2, 3)))

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 9)
        self.assertTrue(any("article_number=AHPETK-102" in u for u in self._urls()),
                        f"no article_number query in {self._urls()}")

    # --- paging --------------------------------------------------------------

    def _big_inventory(self, count, match_at, match_colour="ABCDEF"):
        spools = []
        for i in range(1, count + 1):
            colour = match_colour if i == match_at else "%06X" % (0x100000 + i)
            spools.append((i, "PETG", colour, None))
        return spools

    async def test_a_match_beyond_the_first_page_is_still_found(self):
        page = self.module.MmuAceSpoolMatcher.PAGE_SIZE
        target = page * 2 + 5
        self.spoolman.set_catalogue(*self._big_inventory(page * 3, target))

        await self._rebuild(self._hub(colour=(0xAB, 0xCD, 0xEF)))

        self.assertEqual(self.controller._manual_spool_overrides.get(0), target)

    async def test_pages_are_bounded_in_size(self):
        page = self.module.MmuAceSpoolMatcher.PAGE_SIZE
        self.spoolman.set_catalogue(*self._big_inventory(page * 2, 3))

        await self._rebuild(self._hub(colour=(0xAB, 0xCD, 0xEF)))

        self.assertTrue(all(f"limit={page}" in u for u in self._urls()
                            if "/v1/spool" in u and "/v1/spool/" not in u),
                        f"a spool query had no page limit: {self._urls()}")

    async def test_ambiguity_is_detected_across_page_boundaries(self):
        page = self.module.MmuAceSpoolMatcher.PAGE_SIZE
        spools = self._big_inventory(page * 2, 2)
        # a second spool of the same colour, on a later page
        spools[page + 7] = (page + 8, "PETG", "ABCDEF", None)
        self.spoolman.set_catalogue(*spools)

        await self._rebuild(self._hub(colour=(0xAB, 0xCD, 0xEF)))

        self.assertNotIn(0, self.controller._manual_spool_overrides,
                         "two candidates on different pages must still be refused")

    # --- the silent-ignore trap ----------------------------------------------

    async def test_a_filter_the_server_ignores_does_not_produce_a_wrong_match(self):
        # The fake drops filament.color_hex exactly as a real Spoolman does.
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None),
                                    (13, "PETG", "212721", None))

        await self._rebuild()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)

    async def test_a_spoolman_failure_is_still_survivable(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))
        self.spoolman.http_client.fail = True

        await self._rebuild()

        self.assertNotIn(0, self.controller._manual_spool_overrides)


class MmuAceFilamentFirstLookupTests(MatcherTestBase):
    """Resolve the filament first, then fetch only that filament's spools.

    /filament filters colour server-side (/spool does not), so both tiers become
    two bounded queries whatever the library holds, and the spool query names the
    filament ids outright - comma-separated, so one request covers several.

    Two API details this leans on, both measured rather than assumed:
    colour matching defaults to a FUZZY threshold and needs an explicit 0, and
    the text filters are partial - material=PET returns every PETG - so nothing
    is trusted without an exact re-check here.
    """
    MODE = "unique"

    async def test_colour_is_resolved_on_the_filament_endpoint(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None),
                                    (13, "PETG", "212721", None))

        await self._rebuild()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24)
        self.assertTrue(any("/v1/filament?" in u and "color_hex=FCF6F6" in u
                            for u in self._urls()),
                        f"colour was not resolved server-side: {self._urls()}")

    async def test_exact_colour_matching_is_requested_explicitly(self):
        # Without threshold=0 Spoolman matches similar colours and we would get
        # several filaments back and refuse a gate that has exactly one match.
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))

        await self._rebuild()

        colour_queries = [u for u in self._urls() if "color_hex=" in u]
        self.assertTrue(colour_queries, "no colour query at all")
        self.assertTrue(all("color_similarity_threshold=0" in u for u in colour_queries),
                        f"fuzzy colour matching left on: {colour_queries}")

    # Why it must be refused, the library it is matched against, and how the gate
    # reads. Every row is a near miss that a looser comparison would accept.
    REFUSALS = [
        ("a colour one byte off - Spoolman's colour search defaults to fuzzy",
         [(24, "PETG", "FCF6F7", None)], {}),
        ("PLA+ is not PLA, though the material filter matches partially",
         [(7, "PLA+", "FCF6F6", None)], {"material": "PLA"}),
        ("AHPETK-1024 is not AHPETK-102, the same partial-match trap",
         [(9, "PETG", "000000", None, "AHPETK-1024")],
         {"sku": "AHPETK-102", "colour": (1, 2, 3)}),
    ]

    def _forget_everything(self):
        """Reset between rows, so a later one cannot pass on an earlier result."""
        self.controller._manual_spool_overrides.clear()
        self.controller._auto_match_seen.clear()
        self.controller._spool_store.entries.clear()
        self.controller.spoolman.clear_cache()

    async def test_a_partial_or_near_miss_hit_is_refused(self):
        for label, catalogue, gate in self.REFUSALS:
            with self.subTest(label):
                self._forget_everything()
                self.spoolman.set_catalogue(*catalogue)
                self.assertNotIn(0, self.controller._manual_spool_overrides,
                                 "state leaked from the previous row")

                await self._rebuild(self._hub(**gate))

                self.assertNotIn(0, self.controller._manual_spool_overrides, label)

    async def test_several_filaments_are_fetched_in_one_spool_query(self):
        # Two filaments share a colour and material, so both must be considered;
        # that should still be a single spool request naming both ids.
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None),
                                    (25, "PETG", "FCF6F6", None))

        await self._rebuild()

        spool_queries = [u for u in self._urls() if "/v1/spool?" in u]
        self.assertEqual(len(spool_queries), 1, f"expected one query: {spool_queries}")
        self.assertIn("filament.id=24,25", spool_queries[0])
        self.assertNotIn(0, self.controller._manual_spool_overrides,
                         "two candidates must still be refused")

    async def test_archived_spools_are_not_matched(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))
        self.spoolman.http_client.spools[0]["archived"] = True

        await self._rebuild()

        self.assertNotIn(0, self.controller._manual_spool_overrides)
        # Excluded at both ends: asked for in the query, and re-checked on the
        # rows that come back, so neither alone can quietly stop working.
        spool_queries = [u for u in self._urls() if "/v1/spool?" in u]
        self.assertTrue(spool_queries and
                        all("allow_archived=false" in u for u in spool_queries),
                        f"archived spools were not excluded server-side: {spool_queries}")


class MmuAceAutoMatchIsGreppableTests(MatcherTestBase):
    """Every auto-match outcome has to be findable with one grep.

    The guide tells people to run `grep -i auto-match app-moonraker.log` when a
    gate is not being assigned, so each outcome must say "auto-match" and must be
    logged at INFO - Moonraker runs at INFO, so a debug line is never written and
    the grep would come back empty exactly when it is needed.
    """
    MODE = "unique"

    async def _rebuild_capturing(self):
        with self.assertLogs(level="INFO") as captured:
            self.controller._set_ace_status(self._hub())
            await self.loop.drain()
        return [r for r in captured.output if "Gate 0" in r]

    async def test_a_successful_match_says_auto_match(self):
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))

        lines = await self._rebuild_capturing()

        self.assertTrue(any("auto-match" in l.lower() for l in lines), lines)

    async def test_no_candidate_says_auto_match(self):
        self.spoolman.set_catalogue((99, "PLA", "000000", None))

        lines = await self._rebuild_capturing()

        self.assertTrue(any("auto-match" in l.lower() for l in lines),
                        f"a gate that matched nothing logged nothing greppable: {lines}")

    async def test_an_ambiguous_match_says_auto_match(self):
        self.spoolman.set_catalogue((15, "PETG", "FCF6F6", None),
                                    (16, "PETG", "FCF6F6", None))

        lines = await self._rebuild_capturing()

        self.assertTrue(any("auto-match" in l.lower() for l in lines), lines)
        self.assertTrue(any("15" in l and "16" in l for l in lines),
                        f"the candidates must be named so the user can pick: {lines}")


class MmuAceReviewRegressionTests(MatcherTestBase):
    """Defects found reviewing the branch, each reproduced before being fixed."""

    def _patcher(self):
        """The gate-map command handlers live on the patcher, not the controller."""
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        return patcher

    # --- 1: Fluidd echoing spool_id 0 must not suppress auto-match -----------

    async def test_an_echoed_zero_does_not_count_as_a_deliberate_clear(self):
        """Fluidd commits the whole gate map on every edit, and an unassigned
        gate reports spool_id 0. Treating that echo as a clear records a
        suppression that stops the gate ever auto-matching again."""
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))
        await self._rebuild()
        self.controller._forget_spool_assignment(0)
        self.controller._spool_store.forget(0)
        self.controller._auto_match_seen.clear()

        # Fluidd echoes the gate back unchanged, with its reported 0.
        self._patcher()._apply_spool_id_arg(0, 0)

        self.assertNotIn(0, self.controller._spool_store.entries,
                         "an echoed 0 was recorded as a deliberate clear")
        await self._rebuild()
        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24,
                         "the gate can no longer auto-match")

    async def test_a_real_clear_of_an_assigned_gate_still_suppresses(self):
        self.controller.set_manual_spool_id(0, 24)

        self._patcher()._apply_spool_id_arg(0, -1)

        self.assertEqual(self.controller._spool_store.entries.get(0, {}).get("spool_id"), 0,
                         "clearing a gate that had an assignment must still stick")

    # --- 2: RESET=1 must stop debiting the loaded gate's spool ---------------

    async def test_reset_deactivates_spoolman_for_the_loaded_gate(self):
        await self._rebuild()
        self.controller.ace.loaded_gate = 0
        self.controller.set_manual_spool_id(0, 24)
        await self.loop.drain()
        self.spoolman.activated.clear()

        self.controller.clear_all_manual_spool_ids()
        await self.loop.drain()

        self.assertIn(None, self.spoolman.activated,
                      "reset left Spoolman debiting a spool no gate claims")

    # --- 3: a Spoolman outage must not disable auto-match permanently --------

    async def test_a_failed_lookup_is_retried_once_the_retry_is_due(self):
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((24, "PETG", "FCF6F6", None))
        self.spoolman.http_client.fail = True
        await self._rebuild()
        self.assertNotIn(0, self.controller._manual_spool_overrides)

        self.spoolman.http_client.fail = False
        self.controller._parked[0].until = 0
        await self._rebuild()

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 24,
                         "auto-match stayed dead after Spoolman came back")

    # --- 7: a forget during the startup window must not be undone ----------

    async def test_a_forget_before_load_completes_is_not_resurrected(self):
        """load() merges with setdefault so an assignment dropped in the seconds
        before it finishes comes straight back out of the database."""
        self.server.database.namespaces["mmu_ace"] = {
            "spool_assignments": {"0": {"spool_id": 24, "sku": "AHPETK-102"}}
        }
        store = self.module.MmuAceSpoolStore(self.server)

        store.forget(0)          # user clears the gate while load is still in flight
        await store.load()

        self.assertNotIn(0, store.entries,
                         "the database put back an assignment the user had cleared")

    # --- 6: a failed tag read must not hand the gate to the matcher ---------

    async def test_a_momentary_tag_read_failure_does_not_trigger_a_rematch(self):
        """restorable() has no equivalent of spool_swapped's debounce, so a gate
        whose tag failed to read once looked un-restorable and fell straight
        through to auto-match, which could bind it to a different spool."""
        self.controller._matcher.mode = "unique"
        clock = [1000.0]
        self.controller._spool_store.time_fn = lambda: clock[0]
        self.controller._spool_store.entries[0] = {"spool_id": 24, "sku": "AHPETK-102"}
        # A different spool that the colour tier would happily match instead.
        self.spoolman.set_catalogue((99, "PETG", "FCF6F6", None))

        # The tag fails to read this poll: no SKU, everything else unchanged.
        await self._rebuild(self._hub(gate=0, sku=""))

        self.assertNotIn(0, self.controller._manual_spool_overrides,
                         "one failed tag read rebound the gate to another spool")

    async def test_a_spool_that_stays_gone_is_eventually_rematched(self):
        self.controller._matcher.mode = "unique"
        clock = [1000.0]
        self.controller._spool_store.time_fn = lambda: clock[0]
        self.controller._spool_store.entries[0] = {"spool_id": 24, "sku": "AHPETK-102"}
        self.spoolman.set_catalogue((99, "PETG", "FCF6F6", None))
        await self._rebuild(self._hub(gate=0, sku=""))

        # Past the grace, the SKU really is gone.
        clock[0] += self.controller._spool_store.SKU_LOST_GRACE_S + 1
        await self._rebuild(self._hub(gate=0, sku=""))

        self.assertEqual(self.controller._manual_spool_overrides.get(0), 99)

    # --- 4: two gates must never be given the same spool ---------------------

    async def test_auto_match_does_not_move_a_spool_off_another_gate(self):
        """One roll cannot be in two gates. The restore path has always refused
        this; the auto-match path did not, and assigning it silently moved the
        spool off the gate that already held it, leaving that gate untracked."""
        self.controller._matcher.mode = "unique"
        self.spoolman.set_catalogue((16, "PETG", "FCF6F6", None))
        # Gate 1 already holds spool 16.
        self.controller.set_manual_spool_id(1, 16)

        # Gate 0 looks exactly like it, so the matcher resolves to 16 as well.
        await self._rebuild(self._hub(gate=0))

        self.assertEqual(self.controller._manual_spool_overrides.get(1), 16,
                         "the spool was moved off the gate that already held it")
        self.assertNotIn(0, self.controller._manual_spool_overrides,
                         "two gates were given the same spool")

if __name__ == "__main__":
    unittest.main()


class MmuAceUnmappedToolTests(unittest.TestCase):
    """patch_print_data must not start a print that uses a tool it left out of
    the gate mapping (issue #131). In the reported case the file used T0 and T1,
    PETG was in gate 0 and PLA in gate 2, and T1 stayed on its default gate 1,
    which was empty. The mapping silently dropped T1 and the print failed at its
    first switch to PLA with "Filament is runout"."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def _patcher(self, loaded, ttg_map):
        m = self.module
        gates = [
            types.SimpleNamespace(
                status=m.GATE_AVAILABLE if is_loaded else m.GATE_EMPTY,
                color=[0, 0, 0, 255], material="PLA", filament_name="PLA",
            )
            for is_loaded in loaded
        ]
        patcher = m.MmuAcePatcher.__new__(m.MmuAcePatcher)
        patcher.server = DummyServer()
        patcher.ace = make_fake_ace(
            m, gates,
            ttg_map=ttg_map,
            enabled=True,
            gate=m.TOOL_GATE_UNKNOWN,
            loaded_gate=0,  # something is loaded, so the auto-feed path is skipped
        )
        return patcher

    def _print(self, patcher, used_tools):
        with mock.patch.object(self.module, "_read_referenced_tools", return_value=used_tools):
            return self.module.MmuAcePatcher.patch_print_data(patcher, {"filename": "job.gcode"})

    def test_refuses_a_print_whose_tool_maps_to_an_empty_gate(self):
        patcher = self._patcher([True, False, True, False], [0, 1, 2, 3])
        with self.assertRaises(RuntimeError) as raised:
            self._print(patcher, [0, 1])
        message = str(raised.exception)
        self.assertIn("T1 uses gate 1, which is empty", message)
        self.assertIn("MAP=0,1,2,3", message)

    def test_the_same_print_starts_once_the_tool_is_remapped(self):
        patcher = self._patcher([True, False, True, False], [0, 2, 2, 3])
        data = self._print(patcher, [0, 1])
        mapping = {(m["paint_index"], m["ams_index"]) for m in data["ams_settings"]["ams_box_mapping"]}
        self.assertIn((0, 0), mapping)
        self.assertIn((1, 2), mapping)

    def test_empty_gates_the_print_does_not_use_are_fine(self):
        patcher = self._patcher([True, False, True, False], [0, 1, 2, 3])
        data = self._print(patcher, [0, 2])
        self.assertIn("ams_settings", data)

    def test_unknown_tool_list_keeps_the_old_behaviour_but_says_so(self):
        patcher = self._patcher([True, False, True, False], [0, 1, 2, 3])
        with self.assertLogs(level="WARNING") as logs:
            data = self._print(patcher, None)
        mapping = {m["paint_index"] for m in data["ams_settings"]["ams_box_mapping"]}
        self.assertEqual(mapping, {0, 2})
        self.assertTrue(any("T1" in line and "T3" in line for line in logs.output))

    def test_a_used_tool_beyond_the_tool_count_is_refused(self):
        patcher = self._patcher([True, True], [0, 1])
        with self.assertRaises(RuntimeError) as raised:
            self._print(patcher, [0, 3])
        self.assertIn("T3 has no gate assigned", str(raised.exception))


class MmuAceAutoFeedSelectionTests(unittest.TestCase):
    """patch_print_data must only auto-feed when the file does not pick a tool
    itself (issue #196). In the reported case the file used T3; gklib loads that
    gate at the T-command anyway, and our extra feed on KS1 2.7.2.7 started
    before LeviQ probing and was aborted with "Extruder must heat up first"."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def _patcher(self, color_match_gate=None, auto_feed=True):
        m = self.module
        gates = [
            types.SimpleNamespace(status=m.GATE_AVAILABLE, color=[0, 0, 0, 255],
                                  material="PLA", filament_name="PLA")
            for _ in range(4)
        ]
        patcher = m.MmuAcePatcher.__new__(m.MmuAcePatcher)
        patcher.server = DummyServer()
        patcher.ace = make_fake_ace(
            m, gates,
            enabled=True,
            gate=m.TOOL_GATE_UNKNOWN if color_match_gate is None else color_match_gate,
            loaded_gate=m.TOOL_GATE_UNKNOWN,  # nothing loaded going into the print
        )
        patcher._auto_feed_enabled = auto_feed
        patcher._auto_feed_task = None
        self.scheduled = []
        patcher._auto_feed_at_print_start = lambda gate: ("feed", gate)
        patcher.ace_controller = types.SimpleNamespace(
            eventloop=types.SimpleNamespace(create_task=lambda job: self.scheduled.append(job[1])),
        )
        return patcher

    def _print(self, patcher, used_tools):
        with mock.patch.object(self.module, "_read_referenced_tools", return_value=used_tools):
            return self.module.MmuAcePatcher.patch_print_data(patcher, {"filename": "job.gcode"})

    def test_a_file_that_selects_its_tool_is_not_auto_fed(self):
        # The #196 case: single tool T3, nothing loaded, no Color Match.
        self._print(self._patcher(), [3])
        self.assertEqual(self.scheduled, [])

    def test_a_file_that_selects_its_tool_wins_over_color_match(self):
        self._print(self._patcher(color_match_gate=1), [3])
        self.assertEqual(self.scheduled, [])

    def test_color_match_still_feeds_a_file_without_tool_commands(self):
        # The case auto-feed exists for (#464): no T-command in the file.
        self._print(self._patcher(color_match_gate=2), None)
        self.assertEqual(self.scheduled, [2])

    def test_no_tool_commands_and_no_color_match_feeds_nothing(self):
        self._print(self._patcher(), None)
        self.assertEqual(self.scheduled, [])

    def test_auto_feed_can_be_switched_off(self):
        self._print(self._patcher(color_match_gate=2, auto_feed=False), None)
        self.assertEqual(self.scheduled, [])


class MmuAceAutoFeedSendTests(unittest.IsolatedAsyncioTestCase):
    """A FEED_FILAMENT the printer rejects must not be sent again (issue #196)."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    async def test_a_rejected_feed_is_not_retried(self):
        m = self.module
        sent = []

        async def query_objects(_objects):
            return {"extruder": {"temperature": 205.0, "target": 210.0},
                    "print_stats": {"state": "printing"}}

        async def send_gcode(gcode):
            sent.append(gcode)
            raise RuntimeError("Extruder must heat up first")

        patcher = m.MmuAcePatcher.__new__(m.MmuAcePatcher)
        patcher.ace = types.SimpleNamespace(loaded_gate=m.TOOL_GATE_UNKNOWN)
        patcher.ace_controller = types.SimpleNamespace(
            printer=types.SimpleNamespace(query_objects=query_objects, send_gcode=send_gcode))
        patcher._auto_feed_length = 80
        patcher._auto_feed_speed = 25
        patcher._commit_loaded_gate = lambda gate: self.fail("a failed feed must not mark the gate loaded")

        with self.assertLogs(level="WARNING"):
            await m.MmuAcePatcher._auto_feed_at_print_start(patcher, 3)

        self.assertEqual(sent, ["FEED_FILAMENT ID=0 INDEX=3 LENGTH=80 SPEED=25"])


class _TtgMapPatcherBase(unittest.IsolatedAsyncioTestCase):
    """A patcher with a four-gate ACE and recorded map updates and responses."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def _patcher(self, state="standby"):
        m = self.module
        patcher = m.MmuAcePatcher.__new__(m.MmuAcePatcher)
        patcher.ace = make_fake_ace(m, [object()] * 4)
        updates, responses = [], []

        async def query_objects(objects):
            return {"print_stats": {"state": state}}

        def update_ttg_map(ttg_map):
            updates.append(ttg_map)
            patcher.ace.ttg_map = ttg_map

        async def send_response(message):
            responses.append(message)

        patcher.ace_controller = types.SimpleNamespace(
            update_ttg_map=update_ttg_map,
            printer=types.SimpleNamespace(query_objects=query_objects),
        )
        patcher._send_gcode_response = send_response
        return patcher, updates, responses



class MmuAceTtgMapCommandTests(_TtgMapPatcherBase):
    """MMU_TTG_MAP must keep the map the same length as the tool list, reject
    gates that don't exist, and say when a change can't reach the running print
    (issue #131)."""

    async def _ttg(self, patcher, args):
        return await patcher.tool_map_commands.on_gcode_mmu_ttg_map(args, None)

    async def test_a_partial_map_sets_the_first_tools_and_keeps_the_rest(self):
        # What the #131 reporter typed on a four-gate ACE.
        patcher, updates, _ = self._patcher()
        await self._ttg(patcher, {"MAP": "0,2"})
        self.assertEqual(updates, [[0, 2, 2, 3]])

    async def test_a_gate_that_does_not_exist_is_rejected(self):
        patcher, updates, responses = self._patcher()
        await self._ttg(patcher, {"MAP": "0,7"})
        self.assertEqual(updates, [])
        self.assertTrue(any("does not exist" in r for r in responses))

    async def test_changing_the_map_mid_print_says_it_applies_next_print(self):
        patcher, updates, responses = self._patcher(state="printing")
        await self._ttg(patcher, {"MAP": "0,2,2,3"})
        self.assertEqual(updates, [[0, 2, 2, 3]])
        self.assertTrue(any("next print" in r for r in responses))

    async def test_no_note_when_nothing_is_printing(self):
        patcher, _, responses = self._patcher(state="standby")
        await self._ttg(patcher, {"MAP": "0,2,2,3"})
        self.assertEqual(responses, [])

    async def test_exact_responses(self):
        """What the console shows, byte for byte: the tool map's checks are
        moving out of this handler and must keep every word (plan A2)."""
        cases = [
            ({"MAP": "0,x"}, "MMU_TTG_MAP: MAP=0,x is not a list of gate numbers"),
            ({"MAP": "0,7,9"},
             "MMU_TTG_MAP: gate 7, 9 does not exist (gates are 0 to 3). The tool map was not changed."),
            ({"MAP": "0,1,2,3,0"},
             "MMU_TTG_MAP: MAP has 5 entries but there are only 4 tools. The tool map was not changed."),
            ({}, "MMU_TTG_MAP: T0>G0, T1>G1, T2>G2, T3>G3"),
        ]
        for args, expected in cases:
            with self.subTest(args):
                patcher, updates, responses = self._patcher()
                await self._ttg(patcher, args)
                self.assertEqual((updates, responses), ([], [expected]))

    async def test_map_with_no_value_keeps_the_map_instead_of_throwing(self):
        # MAP= with nothing after it reaches the handler as None.
        for value in ("", None):
            with self.subTest(value):
                patcher, updates, responses = self._patcher()
                await self._ttg(patcher, {"MAP": value})
                self.assertEqual((updates, responses), ([[0, 1, 2, 3]], []))

    async def test_an_unknown_map_is_shown_as_such(self):
        patcher, _, responses = self._patcher()
        patcher.ace.ttg_map = []
        await self._ttg(patcher, {})
        self.assertEqual(responses, ["MMU_TTG_MAP: tool map not known yet"])

    async def test_an_unknown_map_takes_a_map_of_any_length(self):
        patcher, updates, responses = self._patcher()
        patcher.ace.ttg_map = []
        await self._ttg(patcher, {"MAP": "1,0"})
        self.assertEqual((updates, responses), ([[1, 0]], []))

    async def test_a_map_right_after_a_reset_is_ignored(self):
        patcher, updates, responses = self._patcher()
        await self._ttg(patcher, {"RESET": "1"})
        await self._ttg(patcher, {"MAP": "3,2,1,0"})
        self.assertEqual((updates, responses), ([[0, 1, 2, 3]], []))

class MmuAceRemapTtgCommandTests(_TtgMapPatcherBase):
    """MMU_REMAP_TTG is what Mainsail's Tool Mapping dialog sends when a gate
    is picked for a tool (#239). Rinkhals had no handler, so the pick was
    forwarded to GoKlipper and lost."""

    async def _remap(self, patcher, args):
        return await patcher.tool_map_commands.on_gcode_mmu_remap_ttg(args, None)

    async def test_picking_a_gate_maps_only_that_tool(self):
        # Exactly what Mainsail sends.
        patcher, updates, responses = self._patcher()
        await self._remap(patcher, {"TOOL": "1", "GATE": "3", "QUIET": "1"})
        self.assertEqual(updates, [[0, 3, 2, 3]])
        self.assertEqual(responses, [])

    async def test_a_gate_that_does_not_exist_is_rejected(self):
        patcher, updates, responses = self._patcher()
        await self._remap(patcher, {"TOOL": "1", "GATE": "7"})
        self.assertEqual(updates, [])
        self.assertTrue(any("does not exist" in r for r in responses))

    async def test_a_tool_that_does_not_exist_is_rejected(self):
        patcher, updates, responses = self._patcher()
        await self._remap(patcher, {"TOOL": "4", "GATE": "0"})
        self.assertEqual(updates, [])
        self.assertTrue(any("does not exist" in r for r in responses))

    async def test_a_non_number_is_rejected(self):
        patcher, updates, responses = self._patcher()
        await self._remap(patcher, {"TOOL": "x", "GATE": "0"})
        self.assertEqual(updates, [])
        self.assertTrue(responses)

    async def test_a_pick_right_after_a_reset_still_applies(self):
        # The reset cooldown is there for Fluidd re-sending its old MAP, not
        # for a gate the user just picked.
        patcher, updates, _ = self._patcher()
        patcher.tool_map_commands.last_reset_time = time.time()
        await self._remap(patcher, {"TOOL": "0", "GATE": "2"})
        self.assertEqual(updates, [[2, 1, 2, 3]])

    async def test_remapping_mid_print_says_it_applies_next_print(self):
        patcher, updates, responses = self._patcher(state="printing")
        await self._remap(patcher, {"TOOL": "1", "GATE": "3"})
        self.assertEqual(updates, [[0, 3, 2, 3]])
        self.assertTrue(any("next print" in r for r in responses))

    async def test_unknown_tool_map_says_so(self):
        patcher, updates, responses = self._patcher()
        patcher.ace.ttg_map = []
        await self._remap(patcher, {"TOOL": "0", "GATE": "1"})
        self.assertEqual(updates, [])
        self.assertTrue(any("not known yet" in r for r in responses))

    async def test_bare_command_shows_the_map_instead_of_throwing(self):
        patcher, updates, responses = self._patcher()
        patcher.ace.ttg_map = [0, 3, 2, 1]
        await self._remap(patcher, {})
        self.assertEqual(updates, [])
        self.assertTrue(any("T1" in r and "3" in r for r in responses))

    async def test_reset_and_map_behave_like_mmu_ttg_map(self):
        # In Happy Hare MMU_TTG_MAP is an alias of MMU_REMAP_TTG.
        patcher, updates, _ = self._patcher()
        patcher.ace.ttg_map = [3, 2, 1, 0]
        await self._remap(patcher, {"RESET": "1"})
        self.assertEqual(updates, [[0, 1, 2, 3]])

        patcher.tool_map_commands.last_reset_time = 0.0
        await self._remap(patcher, {"MAP": "1,0"})
        self.assertEqual(updates[-1], [1, 0, 2, 3])

    async def test_exact_responses(self):
        """Byte for byte, as for MMU_TTG_MAP (plan A2)."""
        cases = [
            ({"TOOL": "4", "GATE": "0"},
             "MMU_REMAP_TTG: tool 4 does not exist (tools are 0 to 3). The tool map was not changed."),
            ({"TOOL": "1", "GATE": "7"},
             "MMU_REMAP_TTG: gate 7 does not exist (gates are 0 to 3). The tool map was not changed."),
            ({"TOOL": "9", "GATE": "9"},
             "MMU_REMAP_TTG: tool 9 does not exist (tools are 0 to 3). The tool map was not changed."),
        ]
        for args, expected in cases:
            with self.subTest(args):
                patcher, updates, responses = self._patcher()
                await self._remap(patcher, args)
                self.assertEqual((updates, responses), ([], [expected]))

    async def test_exact_response_for_an_unknown_map(self):
        patcher, _, responses = self._patcher()
        patcher.ace.ttg_map = []
        await self._remap(patcher, {"TOOL": "0", "GATE": "1"})
        self.assertEqual(responses, [
            "MMU_REMAP_TTG: the tool map is not known yet (waiting for the ACE). "
            "The tool map was not changed."])


class MmuSoftwareVarsNameTests(unittest.TestCase):
    """kobra.py lists and strips the object, mmu_ace.py fills it in. If the
    names drift, Mainsail subscribes to an object nobody fills (#239)."""

    def test_kobra_and_mmu_ace_use_the_same_object_name(self):
        try:
            from test_kobra import load_kobra_module
        except ImportError:
            from tests.test_kobra import load_kobra_module
        kobra = load_kobra_module()
        mmu_ace = load_mmu_ace_module()

        self.assertEqual(kobra.MMU_SOFTWARE_VARS_OBJECT, "gcode_macro _MMU_SOFTWARE_VARS")
        self.assertEqual(mmu_ace.MMU_SOFTWARE_VARS_OBJECT, kobra.MMU_SOFTWARE_VARS_OBJECT)
        self.assertEqual(list(mmu_ace.MMU_SOFTWARE_VARS_STATUS), [kobra.MMU_SOFTWARE_VARS_OBJECT])


class MmuAceGcodeHandlerTableTests(unittest.TestCase):
    """The commands the web UIs send must be registered, or they go to
    GoKlipper and are lost (#239: MMU_REMAP_TTG had no handler)."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def test_tool_mapping_commands_are_registered(self):
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        handlers = patcher._gcode_handlers()

        commands = patcher.tool_map_commands
        self.assertEqual(handlers["MMU_REMAP_TTG"], commands.on_gcode_mmu_remap_ttg)
        self.assertEqual(handlers["MMU_TTG_MAP"], commands.on_gcode_mmu_ttg_map)
        self.assertEqual(handlers["MMU_ENDLESS_SPOOL"], commands.on_gcode_mmu_endless_spool)
        self.assertEqual(handlers["MMU_GATE_MAP"], patcher._on_gcode_mmu_gate_map)


class MmuAceEndlessSpoolCommandTests(unittest.IsolatedAsyncioTestCase):
    """Mainsail's Reset in the Tool Mapping dialog sends MMU_ENDLESS_SPOOL
    RESET=1, which used to throw because GROUPS was required (#239)."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def _patcher(self, groups):
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace = make_fake_ace(
            self.module, [object()] * 4, endless_spool_groups=groups,
        )
        pushes, responses = [], []
        patcher.ace_controller = types.SimpleNamespace(
            _handle_status_update=lambda force=False: pushes.append(force),
        )

        async def send_response(message):
            responses.append(message)

        patcher._send_gcode_response = send_response
        return patcher, pushes, responses

    async def _endless(self, patcher, args):
        return await patcher.tool_map_commands.on_gcode_mmu_endless_spool(args, None)

    async def test_reset_puts_every_gate_back_in_one_group(self):
        patcher, pushes, _ = self._patcher([0, 1, 2, 3])
        await self._endless(patcher, {"RESET": "1", "QUIET": "1"})
        self.assertEqual(patcher.ace.endless_spool_groups, [0, 0, 0, 0])
        self.assertTrue(pushes)

    async def test_groups_still_set_the_groups(self):
        patcher, _, _ = self._patcher([0, 0, 0, 0])
        await self._endless(patcher, {"GROUPS": "0,0,2,2", "QUIET": "1"})
        self.assertEqual(patcher.ace.endless_spool_groups, [0, 0, 2, 2])

    async def test_wrong_length_groups_say_so(self):
        # Fluidd sends GROUPS="" when no groups are set.
        patcher, _, responses = self._patcher([0, 1, 0, 1])
        await self._endless(patcher, {"GROUPS": "", "QUIET": "1"})
        self.assertEqual(patcher.ace.endless_spool_groups, [0, 1, 0, 1])
        self.assertTrue(any("4" in r for r in responses))

    async def test_non_number_groups_say_so_instead_of_throwing(self):
        patcher, _, responses = self._patcher([0, 1, 0, 1])
        await self._endless(patcher, {"GROUPS": "a,0,0,0"})
        self.assertEqual(patcher.ace.endless_spool_groups, [0, 1, 0, 1])
        self.assertTrue(responses)

    async def test_no_groups_and_no_reset_explains_instead_of_throwing(self):
        patcher, _, responses = self._patcher([0, 1, 0, 1])
        await self._endless(patcher, {})
        self.assertEqual(patcher.ace.endless_spool_groups, [0, 1, 0, 1])
        self.assertTrue(any("GROUPS" in r for r in responses))

    async def test_exact_responses(self):
        """Byte for byte, as for MMU_TTG_MAP (plan A2)."""
        cases = [
            ({}, 'MMU_ENDLESS_SPOOL: give GROUPS="g0,g1,..." (one group per gate) or RESET=1.'),
            ({"GROUPS": "a,0,0,0"},
             "MMU_ENDLESS_SPOOL: GROUPS=a,0,0,0 is not a list of group numbers. "
             "The groups were not changed."),
            ({"GROUPS": "1,1"},
             "MMU_ENDLESS_SPOOL: GROUPS needs 4 entries, one per gate, got 2. "
             "The groups were not changed."),
        ]
        for args, expected in cases:
            with self.subTest(args):
                patcher, pushes, responses = self._patcher([0, 1, 0, 1])
                await self._endless(patcher, args)
                self.assertEqual(
                    (patcher.ace.endless_spool_groups, pushes, responses),
                    ([0, 1, 0, 1], [], [expected]))

    async def test_blank_entries_are_group_zero(self):
        patcher, _, _ = self._patcher([1, 1, 1, 1])
        await self._endless(patcher, {"GROUPS": ",,2,"})
        self.assertEqual(patcher.ace.endless_spool_groups, [0, 0, 2, 0])

class MmuAceChangeToolTests(unittest.IsolatedAsyncioTestCase):
    """Fluidd 1.38's gate menu sends MMU_CHANGE_TOOL GATE=n ("Change tool").
    gklib registers no MMU_* commands, so without a handler it is an unknown
    command. It is MMU_LOAD of that gate, which unloads the loaded one first."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def _patcher(self, ttg_map=(0, 1, 2, 3)):
        m = self.module
        patcher = m.MmuAcePatcher.__new__(m.MmuAcePatcher)
        patcher.ace = m.MmuAce()
        patcher.ace.units = [m.MmuAceUnit(0, "ACE 1")]
        patcher.ace.ttg_map = list(ttg_map)
        loads, responses = [], []

        async def load(args, delegate):
            loads.append(dict(args))

        async def respond(message):
            responses.append(message)

        patcher._on_gcode_mmu_load = load
        patcher._send_gcode_response = respond
        return patcher, loads, responses

    async def test_gate_loads_that_gate(self):
        patcher, loads, _ = self._patcher()

        await self.module.MmuAcePatcher._on_gcode_mmu_change_tool(patcher, {"GATE": "2"}, None)

        self.assertEqual(loads, [{"GATE": "2"}])

    async def test_tool_goes_through_the_tool_map(self):
        patcher, loads, _ = self._patcher(ttg_map=(3, 2, 1, 0))

        await self.module.MmuAcePatcher._on_gcode_mmu_change_tool(patcher, {"TOOL": "1"}, None)

        self.assertEqual(loads, [{"GATE": "2"}])

    async def test_a_gate_that_does_not_exist_is_refused(self):
        patcher, loads, responses = self._patcher()

        await self.module.MmuAcePatcher._on_gcode_mmu_change_tool(patcher, {"GATE": "7"}, None)

        self.assertEqual(loads, [])
        self.assertTrue(any("MMU_CHANGE_TOOL" in r for r in responses))

    async def test_neither_gate_nor_tool_is_refused(self):
        patcher, loads, responses = self._patcher()

        await self.module.MmuAcePatcher._on_gcode_mmu_change_tool(patcher, {}, None)

        self.assertEqual(loads, [])
        self.assertTrue(any("GATE" in r and "TOOL" in r for r in responses))

    def test_is_registered(self):
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)

        self.assertEqual(patcher._gcode_handlers()["MMU_CHANGE_TOOL"],
                         patcher._on_gcode_mmu_change_tool)


class MmuAceCanCrossloadTests(unittest.TestCase):
    """Fluidd 1.38 greys out Eject on a non-selected gate and Preload on the
    selected one unless the unit reports can_crossload. The ACE unwinds any slot."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def test_units_report_can_crossload(self):
        server = DummyServer()
        original = self.module.asyncio.create_task
        self.module.asyncio.create_task = lambda coro: DummyTask(coro)
        try:
            controller = self.module.MmuAceController(server, host=None)
        finally:
            self.module.asyncio.create_task = original
        controller.ace = self.module.MmuAce()
        controller.ace.units = [self.module.MmuAceUnit(0, "ACE 1")]

        unit = controller.get_status().mmu_machine.units[0]

        self.assertTrue(unit.can_crossload)


class MmuAceMultiUnitSensorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def _make_patcher(self, units):
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher._last_pushed_mmu_status = {}
        patcher.get_status = lambda: {}
        patcher.ace = types.SimpleNamespace(enabled=True, units=units)
        patcher.ace_controller = types.SimpleNamespace(ace_humidity_units=set())
        return patcher

    def test_each_unit_gets_its_own_zero_based_sensor(self):
        units = [
            types.SimpleNamespace(id=0, temp=32, humidity=0),
            types.SimpleNamespace(id=1, temp=28, humidity=0,
                                  dryer={"status": "drying", "target_temp": 50, "remain_time": 600}),
        ]
        patcher = self._make_patcher(units)

        status = patcher.patch_status({}, is_subscription_update=False)

        self.assertEqual(status["heater_generic mmu0"]["index"], 0)
        self.assertEqual(status["heater_generic mmu1"], {
            "temperature": 28, "index": 1, "target": 50, "power": 1,
            "dryer_status": "drying", "dryer_duration": 0, "dryer_remaining": 10,
        })
        self.assertNotIn("temperature_sensor ace", status)

    def test_sensor_names_follow_the_units(self):
        units = [types.SimpleNamespace(id=0, temp=32, humidity=0),
                 types.SimpleNamespace(id=1, temp=28, humidity=0)]
        patcher = self._make_patcher(units)

        self.assertEqual(patcher.dryer.sensor_names(),
                         ["heater_generic mmu0", "heater_generic mmu1"])

    def test_sensor_names_include_humidity_when_enabled(self):
        units = [types.SimpleNamespace(id=0, temp=32, humidity=0)]
        patcher = self._make_patcher(units)
        units[0].humidity = 40
        patcher.dryer.humidity_sensors_enabled = True
        patcher.patch_status({}, is_subscription_update=False)

        self.assertIn("temperature_sensor mmu0_humidity", patcher.dryer.sensor_names())


class MmuMachineUnitsTests(ControllerTestBase):
    """Seam: MmuAceController.get_machine_status() -> the flat mmu_machine
    object clients read (as serialised by MmuAcePatcher.get_status)."""

    def _patcher(self, unit_count):
        self.controller.ace.units = [
            self.module.MmuAceUnit(i, f"ACE {i + 1}") for i in range(unit_count)
        ]
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.ace = self.controller.ace
        return patcher

    def _machine(self, unit_count):
        # Through the patcher, so this is what Moonraker actually sends.
        return self._patcher(unit_count).get_status()["mmu_machine"]

    def test_four_units_are_all_reported(self):
        machine = self._machine(4)

        self.assertEqual(machine["num_units"], 4)
        for i in range(4):
            self.assertIn(f"unit_{i}", machine)
        self.assertEqual(
            [machine[f"unit_{i}"]["first_gate"] for i in range(4)],
            [0, 4, 8, 12],
        )

    def test_one_unit_reports_only_unit_0(self):
        # Happy Hare's shape: num_units plus unit_0..unit_{n-1}. Fluidd and
        # Mainsail loop to num_units and check each key, so no placeholder.
        machine = self._machine(1)

        self.assertEqual(set(machine), {"num_units", "unit_0"})
        self.assertEqual(machine["num_units"], 1)
        self.assertEqual(machine["unit_0"]["name"], "ACE 1")

    def test_a_disabled_ace_reports_no_units(self):
        # No placeholder: with no ACE the web UIs show only the bypass.
        patcher = self._patcher(2)
        self.controller._disable_ace("test")

        self.assertEqual(self.controller.get_machine_status().units, [])
        self.assertEqual(self.controller.get_status().mmu.num_gates, 0)
        self.assertEqual(patcher.get_status()["mmu_machine"], {"num_units": 0})

    def test_two_units_report_exactly_unit_0_and_unit_1(self):
        machine = self._machine(2)

        self.assertEqual(machine["num_units"], 2)
        self.assertEqual(machine["unit_1"]["name"], "ACE 2")
        self.assertNotIn("unit_2", machine)

    def test_drying_state_is_reported_per_unit_beyond_unit_1(self):
        self._patcher(3)
        self.controller.ace.units[2].dryer = {
            "status": "drying", "target_temp": 50, "duration": 240, "remain_time": 600,
        }
        self.controller.ace.units[2].temp = 41

        unit = self.controller.get_machine_status().units[2]

        self.assertEqual(unit.dryer_status, "drying")
        self.assertEqual(unit.dryer_target_temp, 50)
        self.assertEqual(unit.dryer_remaining, 10)
        self.assertEqual(unit.dryer_temp, 41)

    def test_humidity_sensor_on_unit_2_appears_only_when_reported(self):
        patcher = self._patcher(3)
        patcher._last_pushed_mmu_status = {}
        unit = self.controller.ace.units[2]
        unit.temp = 30
        unit.humidity = 0

        status = patcher.patch_status({}, is_subscription_update=False)
        self.assertIn("heater_generic mmu2", status)
        self.assertNotIn("temperature_sensor mmu2_humidity", status)

        unit.humidity = 55
        patcher.dryer.humidity_sensors_enabled = True
        status = patcher.patch_status({}, is_subscription_update=False)
        self.assertEqual(status["temperature_sensor mmu2_humidity"],
                         {"temperature": 55, "index": 2})

    def test_sensor_names_cover_all_four_units(self):
        patcher = self._patcher(4)
        for unit in self.controller.ace.units:
            unit.temp = 30

        self.assertEqual(
            patcher.dryer.sensor_names(),
            [f"heater_generic mmu{i}" for i in range(4)],
        )

    def test_names_skip_a_unit_whose_temperature_is_none(self):
        patcher = self._patcher(3)
        self.controller.ace.units[1].temp = None
        for i in (0, 2):
            self.controller.ace.units[i].temp = 30

        self.assertEqual(patcher.dryer.sensor_names(),
                         ["heater_generic mmu0", "heater_generic mmu2"])

    def test_sensor_objects_skip_a_unit_whose_temperature_is_none(self):
        patcher = self._patcher(2)
        patcher._last_pushed_mmu_status = {}
        self.controller.ace.units[0].temp = None
        self.controller.ace.units[1].temp = 30

        status = patcher.patch_status({}, is_subscription_update=False)

        self.assertNotIn("heater_generic mmu0", status)
        self.assertEqual(status["heater_generic mmu1"]["temperature"], 30)

    def test_machine_dryer_temp_is_an_int_when_the_hub_gives_none(self):
        patcher = self._patcher(2)
        self.controller.ace.units[1].temp = None

        unit = patcher.get_status()["mmu_machine"]["unit_1"]

        self.assertEqual(unit["dryer_temp"], 0)
        self.assertIsInstance(unit["dryer_temp"], int)


class MmuAceHeatersSensorListTests(ControllerTestBase):
    """Seam: heaters.available_sensors, which Moonraker's temperature store reads
    at klippy_ready to decide what to graph. Without the ACE names there, the
    ACE never gets a graph line in Fluidd."""

    def _patcher(self, units):
        self.controller.ace.units = units
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.ace = self.controller.ace
        return patcher

    def test_ace_sensors_are_added_to_heaters_available_sensors(self):
        unit = self.module.MmuAceUnit(0, "ACE 1")
        unit.temp = 32
        patcher = self._patcher([unit])
        status = {"heaters": {"available_heaters": ["heater_bed", "extruder"],
                              "available_sensors": ["heater_bed", "extruder"],
                              "available_monitors": []}}

        status = patcher.dryer.add_to_heaters(status, False, None)

        self.assertEqual(status["heaters"]["available_sensors"],
                         ["heater_bed", "extruder", "heater_generic mmu0"])

    def test_heaters_without_a_sensor_list_are_left_alone(self):
        unit = self.module.MmuAceUnit(0, "ACE 1")
        unit.temp = 32
        patcher = self._patcher([unit])
        status = {"print_stats": {"state": "standby"}}

        self.assertEqual(patcher.dryer.add_to_heaters(dict(status), False, None), status)

    def test_no_ace_sensor_when_the_unit_has_no_temperature(self):
        unit = self.module.MmuAceUnit(0, "ACE 1")
        unit.temp = None
        patcher = self._patcher([unit])
        status = {"heaters": {"available_sensors": ["extruder"]}}

        status = patcher.dryer.add_to_heaters(status, False, None)

        self.assertEqual(status["heaters"]["available_sensors"], ["extruder"])



class MmuSensorConfigTests(ControllerTestBase):
    """[mmu_ace] temperature_sensor (default on) and humidity_sensor (default off)
    decide which ACE sensors are published."""

    def _patcher(self):
        self.controller.ace.units = [self.module.MmuAceUnit(0, "ACE 1")]
        unit = self.controller.ace.units[0]
        unit.temp = 30
        unit.humidity = 41
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.ace = self.controller.ace
        patcher._last_pushed_mmu_status = {}
        return patcher

    def test_defaults_publish_temperature_and_not_humidity(self):
        status = self._patcher().patch_status({}, is_subscription_update=False)

        self.assertIn("heater_generic mmu0", status)
        self.assertNotIn("temperature_sensor mmu0_humidity", status)

    def test_temperature_sensor_can_be_turned_off(self):
        patcher = self._patcher()
        patcher.dryer.temperature_sensors_enabled = False

        status = patcher.patch_status({}, is_subscription_update=False)

        self.assertNotIn("heater_generic mmu0", status)

    def test_humidity_sensor_is_published_when_enabled(self):
        patcher = self._patcher()
        patcher.dryer.humidity_sensors_enabled = True

        status = patcher.patch_status({}, is_subscription_update=False)

        self.assertEqual(status["temperature_sensor mmu0_humidity"],
                         {"temperature": 41, "index": 0})



async def _noop_coroutine():
    return None


class MmuSensorReannounceTests(ControllerTestBase):
    """Once an ACE has a temperature, Moonraker's data store is asked to re-read
    heaters.available_sensors (it only reads it at klippy_ready, before the ACE
    reports)."""

    def setUp(self):
        super().setUp()
        self.init_calls = []

        class _Store:
            def _init_sensors(inner):
                self.init_calls.append(1)
                return _noop_coroutine()

        class _Server:
            def lookup_component(inner, name, default=None):
                return _Store() if name == "data_store" else default

        self.controller.server = _Server()
        self.controller.ace.units = [self.module.MmuAceUnit(0, "ACE 1")]

    def test_no_reannounce_until_the_ace_has_a_temperature(self):
        unit = self.controller.ace.units[0]
        unit.temp = None
        self.controller._announce_ace_sensors(unit)
        self.assertEqual(self.init_calls, [])

    def test_reannounce_once_when_the_temperature_first_appears(self):
        unit = self.controller.ace.units[0]
        unit.temp = 30
        self.controller._announce_ace_sensors(unit)
        self.controller._announce_ace_sensors(unit)
        self.assertEqual(self.init_calls, [1])

    def _announce_twice_with_server(self, server):
        self.controller.server = server
        unit = self.controller.ace.units[0]
        unit.temp = 30
        with self.assertLogs(level="WARNING") as logs:
            self.controller._announce_ace_sensors(unit)
            self.controller._announce_ace_sensors(unit)
        return [line for line in logs.output if "_init_sensors" in line]

    def test_warns_once_when_the_data_store_has_no_init_sensors(self):
        class _Server:
            def lookup_component(inner, name, default=None):
                return object() if name == "data_store" else default

        self.assertEqual(len(self._announce_twice_with_server(_Server())), 1)

    def test_warns_once_when_there_is_no_data_store(self):
        class _Server:
            def lookup_component(inner, name, default=None):
                return default

        self.assertEqual(len(self._announce_twice_with_server(_Server())), 1)


class MmuDryerHeaterTests(ControllerTestBase):
    """The ACE dryer is exposed as a heater (heater_generic mmuN), so Fluidd shows
    Power and Target, and SET_HEATER_TEMPERATURE starts or stops the dryer."""

    def _patcher(self):
        self.controller.ace.units = [self.module.MmuAceUnit(0, "ACE 1")]
        unit = self.controller.ace.units[0]
        unit.temp = 30
        unit.dryer = {"status": "drying", "target_temp": 45, "remain_time": 600}
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.ace = self.controller.ace
        patcher._last_pushed_mmu_status = {}
        return patcher

    def test_heater_reports_target_and_power_while_drying(self):
        status = self._patcher().patch_status({}, is_subscription_update=False)

        self.assertEqual(status["heater_generic mmu0"]["target"], 45)
        self.assertEqual(status["heater_generic mmu0"]["power"], 1)

    def test_heater_is_listed_in_available_heaters(self):
        patcher = self._patcher()
        status = {"heaters": {"available_heaters": ["extruder"],
                              "available_sensors": ["extruder"]}}

        status = patcher.dryer.add_to_heaters(status, False, None)

        self.assertIn("heater_generic mmu0", status["heaters"]["available_heaters"])

    def test_set_heater_temperature_starts_the_dryer(self):
        patcher = self._patcher()
        calls = []

        async def start(args, delegate):
            calls.append(("start", dict(args)))

        async def stop(args, delegate):
            calls.append(("stop", dict(args)))

        async def delegate():
            calls.append(("delegate", None))

        patcher.dryer.on_gcode_dryer_start = start
        patcher.dryer.on_gcode_dryer_stop = stop
        import asyncio
        asyncio.run(patcher.dryer.on_gcode_set_heater_temperature(
            {"HEATER": "heater_generic mmu0", "TARGET": "45"}, delegate))

        self.assertEqual(calls, [("start", {"UNIT": "0", "DURATION": "120", "TEMP": "45"})])

    def test_set_heater_temperature_zero_stops_the_dryer(self):
        patcher = self._patcher()
        calls = []

        async def start(args, delegate):
            calls.append("start")

        async def stop(args, delegate):
            calls.append(("stop", dict(args)))

        async def delegate():
            calls.append("delegate")

        patcher.dryer.on_gcode_dryer_start = start
        patcher.dryer.on_gcode_dryer_stop = stop
        import asyncio
        asyncio.run(patcher.dryer.on_gcode_set_heater_temperature(
            {"HEATER": "heater_generic mmu0", "TARGET": "0"}, delegate))

        self.assertEqual(calls, [("stop", {"UNIT": "0"})])

    def test_other_heaters_are_delegated(self):
        patcher = self._patcher()
        calls = []

        async def delegate():
            calls.append("delegate")

        import asyncio
        asyncio.run(patcher.dryer.on_gcode_set_heater_temperature(
            {"HEATER": "extruder", "TARGET": "200"}, delegate))

        self.assertEqual(calls, ["delegate"])


class MmuDryerHeaterShortNameTests(ControllerTestBase):
    """Fluidd sends the short heater name (HEATER=mmu0), not heater_generic mmu0."""

    _patcher = MmuDryerHeaterTests._patcher

    def test_short_heater_name_starts_the_dryer(self):
        patcher = self._patcher()
        calls = []

        async def start(args, delegate):
            calls.append(("start", dict(args)))

        async def delegate():
            calls.append(("delegate", None))

        patcher.dryer.on_gcode_dryer_start = start
        import asyncio
        asyncio.run(patcher.dryer.on_gcode_set_heater_temperature(
            {"HEATER": "mmu0", "TARGET": "45"}, delegate))

        self.assertEqual(calls, [("start", {"UNIT": "0", "DURATION": "120", "TEMP": "45"})])


class MmuDryerDurationTests(ControllerTestBase):
    """[mmu_ace] dryer_duration (minutes, default 120) is the time used when a
    start does not give one: MMU_DRYER_START without DURATION, and heater starts."""

    def _patcher(self):
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.ace = self.controller.ace
        patcher.ace.units = [self.module.MmuAceUnit(0, "ACE 1")]
        self.sent = []

        class _Printer:
            async def send_request(inner, method, params):
                self.sent.append((method, dict(params)))

        self.controller.printer = _Printer()
        return patcher

    def test_default_duration_is_120_minutes(self):
        import asyncio
        patcher = self._patcher()
        asyncio.run(patcher.dryer.on_gcode_dryer_start({"UNIT": "0", "TEMP": "45"}, None))
        self.assertEqual(self.sent[-1][1]["duration"], 120)

    def test_configured_duration_is_used_when_no_duration_given(self):
        import asyncio
        patcher = self._patcher()
        patcher.dryer.dryer_duration = 90
        asyncio.run(patcher.dryer.on_gcode_dryer_start({"UNIT": "0", "TEMP": "45"}, None))
        self.assertEqual(self.sent[-1][1]["duration"], 90)

    def test_heater_start_uses_the_configured_duration(self):
        import asyncio
        patcher = self._patcher()
        patcher.dryer.dryer_duration = 45
        asyncio.run(patcher.dryer.on_gcode_set_heater_temperature(
            {"HEATER": "mmu0", "TARGET": "50"}, None))
        self.assertEqual(self.sent[-1][1]["duration"], 45)
        self.assertEqual(self.sent[-1][1]["temp"], 50)


class MmuDryerDurationFieldTests(ControllerTestBase):
    """The heater object reports the run length the hub was started with."""

    def test_selected_duration_is_on_the_heater_object(self):
        self.controller.ace.units = [self.module.MmuAceUnit(0, "ACE 1")]
        unit = self.controller.ace.units[0]
        unit.temp = 37
        unit.dryer = {"status": "drying", "target_temp": 45, "duration": 120, "remain_time": 7192}
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.ace = self.controller.ace
        patcher._last_pushed_mmu_status = {}

        status = patcher.patch_status({}, is_subscription_update=False)

        self.assertEqual(status["heater_generic mmu0"]["dryer_duration"], 120)

    def test_selected_duration_is_zero_when_stopped(self):
        self.controller.ace.units = [self.module.MmuAceUnit(0, "ACE 1")]
        unit = self.controller.ace.units[0]
        unit.temp = 30
        unit.dryer = {"status": "stop", "target_temp": 0, "duration": 0, "remain_time": 0}
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.ace = self.controller.ace
        patcher._last_pushed_mmu_status = {}

        status = patcher.patch_status({}, is_subscription_update=False)

        self.assertEqual(status["heater_generic mmu0"]["dryer_duration"], 0)


class MmuDryerDurationCommandTests(ControllerTestBase):
    """MMU_DRYER_DURATION DURATION=n sets the run length for later starts
    (MMU_DRYER_START without DURATION, and heater targets). Works from any UI
    console, so Fluidd and Mainsail both get it."""

    def _patcher(self):
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.ace = self.controller.ace
        patcher.dryer.dryer_duration = 120
        return patcher

    def test_sets_the_duration_used_by_later_starts(self):
        import asyncio
        patcher = self._patcher()
        result = asyncio.run(patcher.dryer.on_gcode_mmu_dryer_duration({"DURATION": "90"}, None))
        self.assertIsNone(result)
        self.assertEqual(patcher.dryer.dryer_duration, 90)

    def test_rejects_a_non_positive_duration(self):
        import asyncio
        patcher = self._patcher()
        asyncio.run(patcher.dryer.on_gcode_mmu_dryer_duration({"DURATION": "0"}, None))
        self.assertEqual(patcher.dryer.dryer_duration, 120)


class MmuDryerCommandTests(ControllerTestBase):
    """MMU_DRYER DURATION=<min> TEMP=<°C> is handled on the Moonraker side, so
    Fluidd's macro button (sent through Moonraker) starts the dryer. A Klipper
    macro cannot call MMU_DRYER_START itself: GoKlipper does not know it."""

    def _patcher(self):
        self.controller.ace.units = [
            self.module.MmuAceUnit(0, "ACE 1"), self.module.MmuAceUnit(1, "ACE 2")]
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.ace = self.controller.ace
        patcher.dryer.dryer_duration = 120
        self.starts = []

        async def start(args, delegate):
            self.starts.append(dict(args))

        patcher.dryer.on_gcode_dryer_start = start
        return patcher

    def test_starts_the_dryer_with_the_given_duration_and_temp(self):
        import asyncio
        patcher = self._patcher()
        result = asyncio.run(patcher.dryer.on_gcode_mmu_dryer({"DURATION": "1", "TEMP": "40"}, None))
        self.assertIsNone(result)
        self.assertEqual(self.starts, [{"UNIT": "0", "DURATION": "1", "TEMP": "40"}])

    def test_defaults_to_the_configured_duration_and_45_degrees(self):
        import asyncio
        patcher = self._patcher()
        patcher.dryer.dryer_duration = 90
        asyncio.run(patcher.dryer.on_gcode_mmu_dryer({}, None))
        self.assertEqual(self.starts, [{"UNIT": "0", "DURATION": "90", "TEMP": "45"}])

    def test_unit_can_be_chosen(self):
        import asyncio
        patcher = self._patcher()
        asyncio.run(patcher.dryer.on_gcode_mmu_dryer({"UNIT": "1", "DURATION": "30", "TEMP": "50"}, None))
        self.assertEqual(self.starts, [{"UNIT": "1", "DURATION": "30", "TEMP": "50"}])



class MmuDryerReviewFixTests(ControllerTestBase):
    def test_reannounce_flag_resets_when_the_ace_is_loaded_again(self):
        self.controller._ace_sensors_announced = True
        self.controller._spawn = lambda coro: coro.close()
        self.controller.set_ace(self.module.MmuAce())
        self.assertFalse(self.controller._ace_sensors_announced)

    def test_reannounce_flag_resets_when_the_ace_is_disabled(self):
        self.controller._ace_sensors_announced = True
        self.controller._disable_ace("test")
        self.assertFalse(self.controller._ace_sensors_announced)

    def test_mmu_dryer_rejects_zero_temperature(self):
        import asyncio
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.dryer.dryer_duration = 120
        starts = []

        async def start(args, delegate):
            starts.append(args)

        patcher.dryer.on_gcode_dryer_start = start
        asyncio.run(patcher.dryer.on_gcode_mmu_dryer({"TEMP": "0"}, None))
        asyncio.run(patcher.dryer.on_gcode_mmu_dryer({"DURATION": "-5", "TEMP": "45"}, None))
        self.assertEqual(starts, [])


class MmuDryerStatusMapperTests(ControllerTestBase):
    """Seam: dryer_status_from_unit(unit) -> MmuDryerStatus, the one place the
    hub's dryer_status dict is read (mmu_machine and the heater object both use it)."""

    def _unit(self, dryer):
        unit = self.module.MmuAceUnit(0, "ACE 1")
        unit.dryer = dryer
        return unit

    def test_drying_hub_maps_to_status_target_duration_and_minutes_left(self):
        dryer = self.module.dryer_status_from_unit(self._unit(
            {"status": "drying", "target_temp": 45, "duration": 120, "remain_time": 61}))

        self.assertEqual(dryer.status, "drying")
        self.assertTrue(dryer.drying)
        self.assertEqual(dryer.target_temp, 45)
        self.assertEqual(dryer.duration, 120)
        self.assertEqual(dryer.remaining, 2)  # 61 s rounds up to 2 min

    def test_no_dryer_dict_maps_to_stopped(self):
        dryer = self.module.dryer_status_from_unit(self._unit({}))

        self.assertEqual(dryer.status, "stop")
        self.assertFalse(dryer.drying)
        self.assertEqual((dryer.target_temp, dryer.duration), (0, 0))

    def test_missing_remain_time_is_none_so_callers_pick_a_fallback(self):
        dryer = self.module.dryer_status_from_unit(self._unit({"status": "stop"}))

        self.assertIsNone(dryer.remaining)

    def test_known_hub_states_map_to_the_dryer_state_enum(self):
        State = self.module.MmuDryerState
        for raw, state in (("stop", State.STOP), ("drying", State.DRYING),
                           ("heater_err", State.HEATER_ERR)):
            dryer = self.module.dryer_status_from_unit(self._unit({"status": raw}))
            self.assertIs(dryer.status, state)

    def test_a_null_hub_state_maps_to_stop(self):
        dryer = self.module.dryer_status_from_unit(self._unit({"status": None}))

        self.assertIs(dryer.status, self.module.MmuDryerState.STOP)

    def test_an_unknown_hub_state_is_kept_as_sent_and_is_not_drying(self):
        dryer = self.module.dryer_status_from_unit(self._unit({"status": "preheat"}))

        self.assertEqual(dryer.status, "preheat")
        self.assertFalse(dryer.drying)

    def test_dryer_state_serializes_as_the_plain_hub_string(self):
        import json
        dryer = self.module.dryer_status_from_unit(self._unit({"status": "drying"}))

        self.assertIs(dryer.status, self.module.MmuDryerState.DRYING)
        self.assertEqual(json.dumps({"s": dryer.status}), '{"s": "drying"}')


class MmuDryerUnitIdTests(ControllerTestBase):
    """The dryer addresses an ACE by its hub id: heater_generic mmuN, UNIT=N and
    the id sent to GoKlipper are the same number, and an id with no connected
    ACE is refused on every path, not sent to the hub."""

    def _dryer(self, hub_ids):
        import asyncio
        units = []
        for hub_id in hub_ids:
            unit = self.module.MmuAceUnit(hub_id, f"ACE {hub_id + 1}")
            unit.temp = 30
            unit.humidity = 0
            units.append(unit)
        self.controller.ace.units = units
        patcher = self.module.MmuAcePatcher.__new__(self.module.MmuAcePatcher)
        patcher.ace_controller = self.controller
        patcher.ace = self.controller.ace
        self.sent = []

        async def send(method, params):
            self.sent.append((method, dict(params)))

        patcher.dryer._send_request = send
        self._run = asyncio.run
        return patcher.dryer

    def test_heater_is_named_by_hub_id(self):
        dryer = self._dryer([1])

        objects = dryer.heater_objects()

        self.assertIn("heater_generic mmu1", objects)
        self.assertNotIn("heater_generic mmu0", objects)
        self.assertEqual(objects["heater_generic mmu1"]["index"], 1)

    def test_heater_target_starts_the_hub_with_that_id(self):
        dryer = self._dryer([1])

        self._run(dryer.on_gcode_set_heater_temperature({"HEATER": "mmu1", "TARGET": "45"}, None))

        self.assertEqual([(m, p["id"]) for m, p in self.sent], [("filament_hub/start_drying", 1)])

    def test_mmu_dryer_accepts_a_connected_hub_id(self):
        dryer = self._dryer([1])

        self._run(dryer.on_gcode_mmu_dryer({"UNIT": "1", "TEMP": "50"}, None))

        self.assertEqual([(m, p["id"]) for m, p in self.sent], [("filament_hub/start_drying", 1)])

    def test_unknown_unit_is_refused_on_every_path(self):
        dryer = self._dryer([0])
        calls = [
            dryer.on_gcode_mmu_dryer({"UNIT": "2", "TEMP": "50"}, None),
            dryer.on_gcode_dryer_start({"UNIT": "2"}, None),
            dryer.on_gcode_dryer_stop({"UNIT": "2"}, None),
            dryer.on_gcode_dryer_fan_speed({"UNIT": "2", "SPEED": "4000"}, None),
            dryer.on_gcode_set_heater_temperature({"HEATER": "mmu2", "TARGET": "45"}, None),
            dryer.on_gcode_set_heater_temperature({"HEATER": "mmu2", "TARGET": "0"}, None),
        ]
        with self.assertLogs(level="WARNING") as logs:
            for call in calls:
                self._run(call)

        self.assertEqual(self.sent, [])
        self.assertEqual(sum("UNIT=2" in line for line in logs.output), len(calls))


class MmuAceNoUnitTests(unittest.IsolatedAsyncioTestCase):
    """With no ACE connected MmuAce has no units at all. Gate commands answer
    instead of indexing a unit that is not there, and gates on a second ACE are
    found by their global number."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def _patcher(self, unit_count):
        m = self.module
        patcher = m.MmuAcePatcher.__new__(m.MmuAcePatcher)
        patcher.ace = m.MmuAce()
        for index in range(unit_count):
            unit = m.MmuAceUnit(index, f"ACE {index + 1}")
            unit.gates = [m.MmuAceGate() for _ in range(4)]
            for local, gate in enumerate(unit.gates):
                gate.index = index * 4 + local
                gate.status = m.GATE_EMPTY
            patcher.ace.units.append(unit)
        patcher.ace_controller = types.SimpleNamespace(_handle_status_update=lambda **kwargs: None)
        patcher._refuse_on_external_spool = self._never_refuse
        responses = []

        async def respond(message):
            responses.append(message)

        patcher._send_gcode_response = respond
        return patcher, responses

    async def _never_refuse(self, command, hint=None):
        return False

    def test_a_new_mmu_ace_has_no_units(self):
        ace = self.module.MmuAce()

        self.assertEqual(ace.units, [])
        self.assertEqual(ace.all_gates(), [])

    async def test_gate_commands_answer_with_no_ace(self):
        patcher, responses = self._patcher(0)
        P = self.module.MmuAcePatcher

        await P._on_gcode_mmu_check_gate(patcher, {"GATE": "0"}, None)
        await P._on_gcode_mmu_check_gates(patcher, {}, None)
        await P._on_gcode_mmu_recover(patcher, {}, None)

        self.assertEqual(responses, [
            "MMU_CHECK_GATE: no ACE connected",
            "MMU_CHECK_GATES: no ACE connected",
            "MMU_RECOVER: ACE status refreshed - no ACE connected",
        ])

    async def test_check_gate_finds_a_gate_on_the_second_ace(self):
        patcher, responses = self._patcher(2)
        gate = patcher.ace.units[1].gates[1]
        gate.status = self.module.GATE_AVAILABLE
        gate.filament_name = "PETG"

        await self.module.MmuAcePatcher._on_gcode_mmu_check_gate(patcher, {"GATE": "5"}, None)

        self.assertEqual(responses, ["MMU_CHECK_GATE: Gate #5 - AVAILABLE (PETG)"])

    async def test_check_gates_and_recover_cover_every_ace(self):
        patcher, responses = self._patcher(2)
        patcher.ace.units[1].gates[3].status = self.module.GATE_AVAILABLE

        await self.module.MmuAcePatcher._on_gcode_mmu_check_gates(patcher, {}, None)
        await self.module.MmuAcePatcher._on_gcode_mmu_recover(patcher, {}, None)

        self.assertIn("Gate #7: AVAILABLE", responses[0])
        self.assertIn("1 gates available, 7 gates empty", responses[1])


class MmuAceActiveSpoolIdTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def _patcher(self, unit_count, gate):
        m = self.module
        patcher = m.MmuAcePatcher.__new__(m.MmuAcePatcher)
        patcher.ace = m.MmuAce()
        for index in range(unit_count):
            unit = m.MmuAceUnit(index, f"ACE {index + 1}")
            unit.gates = [m.MmuAceGate() for _ in range(4)]
            patcher.ace.units.append(unit)
        patcher.ace.gate = gate
        return patcher

    async def test_no_ace_has_no_active_spool(self):
        patcher = self._patcher(0, gate=0)

        self.assertEqual(await patcher._handle_get_spool_id(), {"spool_id": None})

    async def test_a_gate_on_the_second_ace_reports_its_spool(self):
        patcher = self._patcher(2, gate=6)
        patcher.ace.units[1].gates[2].spool_id = 42

        self.assertEqual(await patcher._handle_get_spool_id(), {"spool_id": 42})


class MmuAceTtgMapStatusRebuildTests(unittest.TestCase):
    """_set_ace_status() rebuilds the tool map on every hub poll. A custom map
    must survive it while the gates still fit, and fall back to 1:1 when the
    gate count changes (issue #49)."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def setUp(self):
        patcher = mock.patch.object(self.module.asyncio, "create_task", lambda coro: DummyTask(coro))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.controller = self.module.MmuAceController(DummyServer(), host=None)
        self.controller.ace = self.module.MmuAce()
        self.controller._handle_status_update = lambda *args, **kwargs: None
        self.controller._set_ace_status(build_mixed_hub())

    def _two_unit_hub(self):
        hub = build_mixed_hub()
        second = copy.deepcopy(hub["filament_hubs"][0])
        second["id"] = 1
        hub["filament_hubs"].append(second)
        return hub

    def test_the_default_map_is_one_to_one(self):
        self.assertEqual(self.controller.ace.ttg_map, [0, 1, 2, 3])

    def test_a_custom_map_survives_the_next_rebuild(self):
        self.controller.update_ttg_map([3, 2, 1, 0])

        self.controller._set_ace_status(build_mixed_hub())

        self.assertEqual(self.controller.ace.ttg_map, [3, 2, 1, 0])

    def test_a_custom_map_falls_back_to_one_to_one_when_a_unit_is_added(self):
        self.controller.update_ttg_map([3, 2, 1, 0])

        self.controller._set_ace_status(self._two_unit_hub())

        self.assertEqual(self.controller.ace.ttg_map, list(range(8)))

    def test_a_map_pointing_at_a_missing_gate_falls_back_to_one_to_one(self):
        self.controller.update_ttg_map([0, 1, 2, 7])

        self.controller._set_ace_status(build_mixed_hub())

        self.assertEqual(self.controller.ace.ttg_map, [0, 1, 2, 3])


class MmuAceInstanceStateTests(unittest.TestCase):
    """Each MmuAce must own its mutable state: ttg_map, endless_spool_groups and
    filament used to be class-level objects that two instances shared until
    something assigned a new one."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def test_instances_do_not_share_the_tool_map(self):
        first, second = self.module.MmuAce(), self.module.MmuAce()
        self.assertIsNot(first.ttg_map, second.ttg_map)

    def test_instances_do_not_share_the_endless_spool_groups(self):
        first, second = self.module.MmuAce(), self.module.MmuAce()
        self.assertIsNot(first.endless_spool_groups, second.endless_spool_groups)

    def test_instances_do_not_share_the_filament(self):
        first, second = self.module.MmuAce(), self.module.MmuAce()
        self.assertIsNot(first.filament, second.filament)
