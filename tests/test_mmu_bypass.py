"""The external spool shown as the Happy Hare bypass gate (mmu_bypass.py).

mmu_bypass is driven through mmu_ace's controller and patcher, the way it runs
in Moonraker, so these tests load mmu_ace with the helpers in test_mmu_ace.py.
"""

import json
import os
import sys
import tempfile
import types
import unittest
from dataclasses import asdict
from unittest import mock

from test_mmu_ace import DummyServer, DummyTask, load_mmu_ace_module

COMPONENTS = "testsupport.moonraker.components"
MODULE = load_mmu_ace_module()
# The sibling modules mmu_ace was loaded with (see SIBLING_MODULES there).
BYPASS = sys.modules[f"{COMPONENTS}.mmu_bypass"]

TPU_SKY = ("TPU", [135, 206, 235])  # what the printer screen has set, in most tests


def _external_hub(current_filament="", **top_level):
    """A connected-ACE filament_hub report with one hub, gate 0 loaded."""
    hub = {
        "current_filament": current_filament,
        "filament_hubs": [{
            "id": 0,
            "status": "ready",
            "slots": [
                {"index": 0, "status": "ready", "sku": "", "type": "PLA",
                 "color": [255, 255, 255], "rfid": 1, "source": 2},
                {"index": 1, "status": "empty", "sku": "", "type": "",
                 "color": [0, 0, 0], "rfid": 1, "source": 3},
            ],
        }],
    }
    hub.update(top_level)
    return hub


def _spool(spool_id, vendor="Jayo", name="PLA Red", material="PLA",
           color_hex="ff0000", temp=210):
    """A Spoolman spool as its API returns it."""
    return {"id": spool_id, "filament": {
        "vendor": {"name": vendor}, "name": name, "material": material,
        "color_hex": color_hex, "settings_extruder_temp": temp}}


class ExternalSpoolControllerCase(unittest.IsolatedAsyncioTestCase):
    """Shared setup: a controller with no ACE connected, its status pushes,
    cache resets and background tasks recorded, Spoolman answered from
    self.spools, and EXT_FILAMENT_PATH pointed at a temp file. No tests."""

    def setUp(self):
        self.original_create_task = MODULE.asyncio.create_task
        MODULE.asyncio.create_task = lambda coro: DummyTask(coro)
        self.tmp = tempfile.TemporaryDirectory()
        self.ext_path = os.path.join(self.tmp.name, "ext_filament")
        self.original_ext_path = BYPASS.EXT_FILAMENT_PATH
        BYPASS.EXT_FILAMENT_PATH = self.ext_path
        self.spawned = []
        self._new_controller()

    def tearDown(self):
        MODULE.asyncio.create_task = self.original_create_task
        BYPASS.EXT_FILAMENT_PATH = self.original_ext_path
        self._close_spawned()
        self.tmp.cleanup()

    def _new_controller(self):
        """A fresh controller and Spoolman; also used to reset between subtests."""
        self._close_spawned()
        self.server = DummyServer()
        self.controller = MODULE.MmuAceController(self.server, host=None)
        self.controller.ace = MODULE.MmuAce()
        self.controller.ace.enabled = False
        self.status_updates = []
        self.controller._handle_status_update = lambda *a, **kw: self.status_updates.append(kw)
        self.cache_resets = []
        self.controller._on_ace_disabled = lambda: self.cache_resets.append(True)
        self.started = []  # names of the background tasks started, in order
        self.controller._spawn = self._record_spawn
        self.spools = {}

        async def get_spool(spool_id):
            return self.spools.get(spool_id)
        self.controller.spoolman.get_spool = get_spool

    def _record_spawn(self, coro):
        self.started.append(coro.__name__)
        self.spawned.append(coro)

    def _close_spawned(self):
        for coro in self.spawned:
            coro.close()
        self.spawned.clear()

    def _write_ext(self, material, rgb, mtime=1000):
        with open(self.ext_path, "w") as f:
            json.dump({"type": material, "color": rgb}, f)
        os.utime(self.ext_path, (mtime, mtime))

    async def _update(self, **filament_hub):
        await self.controller._handle_mmu_ace_status_update({"filament_hub": filament_hub}, 0.0)

    async def _run_spawned(self):
        while self.spawned:
            await self.spawned.pop(0)

    async def _pick(self, spool_id):
        """Pick a spool in Spoolman (sets its active spool, sends the event)."""
        self.spoolman.spool_id = spool_id
        self.controller.bypass.on_active_spool_set(spool_id)
        await self._run_spawned()

    def _mmu(self):
        return self.controller.get_status().mmu

    def _active(self):
        return self._mmu().active_filament


class MmuAceExternalSpoolStatusTests(ExternalSpoolControllerCase):
    """With no ACE connected, GoKlipper reports filament_hub.ext_spool=1 and the
    toolhead sensor as filament_present (decoded from gklib, checked on a KS1).
    mmu_ace reports that as the bypass gate so both web UIs show an enabled
    panel with Bypass selected instead of a greyed-out ACE."""

    async def test_ext_spool_partial_update_reports_the_bypass_gate(self):
        await self._update(ext_spool=1, filament_present=0)

        self.assertTrue(self.controller.bypass.in_use)
        self.assertEqual(self.status_updates, [{"force": True}])
        mmu = self._mmu()
        self.assertTrue(mmu.enabled)
        self.assertEqual(mmu.gate, MODULE.TOOL_GATE_BYPASS)
        self.assertEqual(mmu.tool, MODULE.TOOL_GATE_BYPASS)
        self.assertTrue(mmu.has_bypass)
        # No ACE means no units: Fluidd and Mainsail then draw a standalone bypass
        self.assertEqual(self.controller.get_status().mmu_machine.units, [])
        self.assertEqual(mmu.filament_pos, MODULE.FILAMENT_POS_UNLOADED)
        self.assertEqual(mmu.filament, "Unloaded")
        self.assertTrue(mmu.active_filament.empty)

    async def test_filament_present_change_alone_is_pushed(self):
        await self._update(ext_spool=1, filament_present=0)
        self.status_updates.clear()

        # Moonraker sends only the key that changed.
        await self._update(filament_present=1)

        self.assertEqual(self.status_updates, [{"force": True}])
        mmu = self._mmu()
        self.assertEqual(mmu.filament_pos, MODULE.FILAMENT_POS_LOADED)
        self.assertEqual(mmu.filament, "Loaded")
        self.assertFalse(mmu.active_filament.empty)

    async def test_no_external_mode(self):
        cases = [
            # A connected ACE wins over ext_spool.
            ("ace connected", True, 1),
            # ext_spool stays 0 when an ACE print lost its ACE: not an external print.
            ("ext_spool 0", False, 0),
        ]
        for label, ace_enabled, ext_spool in cases:
            with self.subTest(label):
                self._new_controller()
                self.controller.ace.enabled = ace_enabled

                await self._update(ext_spool=ext_spool, filament_present=1)

                self.assertFalse(self.controller.bypass.in_use)
                self.assertEqual(self.status_updates, [])
                self.assertFalse(self._mmu().has_bypass)
                self.assertEqual(self._mmu().enabled, ace_enabled)

    async def test_a_hub_without_ext_spool_never_turns_the_mode_on(self):
        # Only checked on the KS1: other models' filament_hub may not report
        # ext_spool at all. No ACE, filament in and out, still no bypass.
        await self._update(filament_hubs=None, filament_present=1)
        await self._update(filament_present=0)
        await self._update(filament_present=1)

        self.assertFalse(self.controller.bypass.in_use)
        self.assertEqual(self.status_updates, [])
        self.assertEqual(self.cache_resets, [])
        mmu = self._mmu()
        self.assertFalse(mmu.has_bypass)
        self.assertNotEqual(mmu.gate, MODULE.TOOL_GATE_BYPASS)

    async def test_cable_pull_reads_ext_spool_from_the_same_update(self):
        self.controller.ace.enabled = True

        await self._update(filament_hubs=None, ext_spool=1, filament_present=1)

        self.assertFalse(self.controller.ace.enabled)
        self.assertTrue(self.controller.bypass.in_use)
        self.assertIn({"force": True}, self.status_updates)
        self.assertEqual(self._mmu().filament_pos, MODULE.FILAMENT_POS_LOADED)

    async def test_reconnect_ends_external_mode(self):
        await self._update(ext_spool=1, filament_present=1)
        self.cache_resets.clear()
        self.status_updates.clear()

        # Even a stale ext_spool=1 in the reconnect report: a connected ACE wins.
        self.controller._set_ace_status(_external_hub(ext_spool=1))

        self.assertTrue(self.controller.ace.enabled)
        self.assertFalse(self.controller.bypass.in_use)
        self.assertTrue(self.cache_resets)
        self.assertIn({"force": True}, self.status_updates)
        mmu = self._mmu()
        self.assertNotEqual(mmu.gate, MODULE.TOOL_GATE_BYPASS)
        self.assertFalse(mmu.has_bypass)

    async def test_entering_and_leaving_external_mode_resets_the_diff_cache(self):
        await self._update(ext_spool=1)
        self.assertEqual(len(self.cache_resets), 1)

        await self._update(filament_present=1)  # same mode
        self.assertEqual(len(self.cache_resets), 1)

        await self._update(ext_spool=0)
        self.assertEqual(len(self.cache_resets), 2)
        self.assertFalse(self._mmu().enabled)

    def test_malformed_filament_hub_is_ignored(self):
        for hub in (None, [], "ext_spool"):
            with self.subTest(hub=hub):
                self.assertFalse(self.controller.bypass.update(hub, ace_connected=False))
                self.assertFalse(self.controller.bypass.in_use)

    async def test_active_filament_has_happy_hare_42_keys_in_ace_mode(self):
        # HH 4.2 keys are always present, with "unknown" values, so the field
        # keeps one shape whichever mode is reported.
        self.controller.ace.enabled = True

        active = asdict(self._active())

        self.assertEqual(
            {key: active[key] for key in ("filament_name", "spool_id", "temperature", "td")},
            {"filament_name": "", "spool_id": -1, "temperature": -1, "td": None})


    def test_active_filament_from_the_selected_ace_gate(self):
        # The same FilamentInfo shape as the bypass, filled from the gate.
        cases = [
            ("full gate",
             {"filament_name": "Jayo PLA Red", "vendor": "Jayo", "material": "PLA",
              "color": [255, 0, 0, 255], "spool_id": 23, "temperature": 210},
             {"filament_name": "Jayo PLA Red", "vendor": "Jayo", "manufacturer": "Jayo",
              "material": "PLA", "color": "FF0000FF","spool_id": 23, "temperature": 210}),
            # No name: the material; no colour: black; 0 means not known.
            ("unknowns",
             {"filament_name": "", "vendor": "", "material": "PETG",
              "color": None, "spool_id": 0, "temperature": 0},
             {"filament_name": "PETG", "vendor": "", "manufacturer": "",
              "material": "PETG", "color": "000000FF", "spool_id": -1, "temperature": -1}),
            ("empty gate", {"status": MODULE.GATE_EMPTY},
             {"filament_name": "", "vendor": "", "manufacturer": "",
              "material": "", "color": "", "spool_id": -1, "temperature": -1}),
        ]
        for label, gate_fields, expected in cases:
            with self.subTest(label):
                self._new_controller()
                self.controller._set_ace_status(_external_hub())
                self.controller.ace.gate = 0
                gate = self.controller.ace.units[0].gates[0]
                for name, value in gate_fields.items():
                    setattr(gate, name, value)

                active = asdict(self._active())

                self.assertEqual({key: active[key] for key in expected}, expected)


class MmuAceExternalSpoolCommandTests(unittest.IsolatedAsyncioTestCase):
    """In external spool mode no MMU command may heat the nozzle or send ACE
    commands to GoKlipper: Fluidd's Unload Ext sends MMU_UNLOAD without GATE,
    which would otherwise heat up and send UNWIND_ALL_FILAMENT."""

    def setUp(self):
        self.patcher = MODULE.MmuAcePatcher.__new__(MODULE.MmuAcePatcher)
        self.patcher.ace = MODULE.MmuAce()
        self.patcher.ace.enabled = False
        self.responses, self.gcodes, self.requests, self.heated, self.writes = [], [], [], [], []

        async def send_response(message):
            self.responses.append(message)

        async def ensure_temp(*args, **kwargs):
            self.heated.append(args)
            return True

        async def send_gcode(gcode):
            self.gcodes.append(gcode)

        async def send_request(method, params):
            self.requests.append(method)

        async def update_gate(**kwargs):
            self.writes.append(("gate", kwargs))

        self.patcher._send_gcode_response = send_response
        self.patcher._ensure_extruder_temp = ensure_temp
        self.patcher.ace_controller = types.SimpleNamespace(
            printer=types.SimpleNamespace(send_gcode=send_gcode, send_request=send_request),
            _handle_status_update=lambda *a, **k: None,
            set_manual_spool_id=lambda *a: self.writes.append(("set", a)),
            clear_manual_spool_id=lambda *a: self.writes.append(("clear", a)),
            update_ttg_map=lambda *a: self.writes.append(("ttg", a)),
            update_gate=update_gate,
            bypass=types.SimpleNamespace(in_use=True),
        )

    async def _forbidden_delegate(self):
        raise AssertionError("forwarded to GoKlipper")

    def _assert_answered_without_touching_anything(self):
        self.assertEqual(self.gcodes, [])
        self.assertEqual(self.requests, [])
        self.assertEqual(self.heated, [])
        self.assertEqual(self.writes, [])
        self.assertTrue(any("external spool" in r for r in self.responses), self.responses)

    async def test_commands_are_answered_without_touching_the_ace(self):
        p = self.patcher
        cases = [
            # Would heat the nozzle or drive the ACE.
            (p._on_gcode_mmu_unload, {}),
            (p._on_gcode_mmu_unload, {"GATE": "0"}),
            (p._on_gcode_mmu_load, {}),
            (p._on_gcode_mmu_load, {"GATE": "1"}),
            (p._on_gcode_mmu_eject, {"GATE": "0"}),
            (p._on_gcode_mmu_check_gate, {"GATE": "0"}),
            (p._on_gcode_mmu_check_gates, {}),
            (p._on_gcode_mmu_recover, {}),
            (p.dryer.on_gcode_dryer_start, {"DURATION": "60"}),
            (p.dryer.on_gcode_mmu_dryer, {"DURATION": "60", "TEMP": "45"}),
            (p.dryer.on_gcode_set_heater_temperature, {"HEATER": "mmu0", "TARGET": "45"}),
            (p.dryer.on_gcode_set_heater_temperature, {"HEATER": "mmu0", "TARGET": "0"}),
            (p.dryer.on_gcode_dryer_stop, {}),
            (p.dryer.on_gcode_dryer_fan_speed, {"SPEED": "4000"}),
            (p._on_gcode_mmu_select, {"GATE": "2"}),
            (p.bypass_commands.on_gcode_mmu_preload, {}),
            (p.bypass_commands.on_gcode_mmu_unlock, {}),
            # Gate and tool-map edits: the shown gates are placeholders; a spool
            # assigned to one would be remembered and could bind to another
            # roll when the ACE returns.
            (p._on_gcode_mmu_gate_map, {"GATE": "0", "SPOOLID": "5"}),
            (p._on_gcode_mmu_gate_map, {"MAP": "{0: {'spool_id': 5}}"}),
            (p._on_gcode_mmu_set_spool, {"GATE": "0", "SPOOLID": "5"}),
            (p.tool_map_commands.on_gcode_mmu_ttg_map, {"MAP": "1,0,2,3"}),
            (p.tool_map_commands.on_gcode_mmu_remap_ttg, {"TOOL": "0", "GATE": "1"}),
            (p.tool_map_commands.on_gcode_mmu_endless_spool, {"GROUPS": "0,0,1,1"}),
        ]
        for handler, args in cases:
            with self.subTest(handler=handler.__name__, args=args):
                self.responses.clear()

                self.assertIsNone(await handler(args, self._forbidden_delegate))

                self._assert_answered_without_touching_anything()
                self.assertEqual(self.patcher.ace.gate, MODULE.TOOL_GATE_UNKNOWN)

    async def test_only_load_and_edit_answers_carry_a_hint(self):
        p = self.patcher
        cases = [
            (p._on_gcode_mmu_load, {}, BYPASS.EXTRUDER_HINT),
            (p._on_gcode_mmu_set_spool, {"GATE": "0", "SPOOLID": "5"}, BYPASS.GATE_EDIT_HINT),
            (p.dryer.on_gcode_dryer_start, {"DURATION": "60"}, None),
            (p._on_gcode_mmu_check_gates, {}, None),
            (p._on_gcode_mmu_recover, {}, None),
            (p._on_gcode_mmu_select, {"GATE": "2"}, None),
        ]
        for handler, args, hint in cases:
            with self.subTest(handler=handler.__name__):
                self.responses.clear()

                await handler(args, self._forbidden_delegate)

                [response] = self.responses
                if hint is None:
                    self.assertTrue(response.endswith("the external spool is in use."), response)
                else:
                    self.assertTrue(response.endswith(hint), response)

    async def test_gate_map_reset_is_still_allowed(self):
        cleared = []
        self.patcher.ace_controller.clear_all_manual_spool_ids = lambda: cleared.append(True)

        await self.patcher._on_gcode_mmu_gate_map({"RESET": "1"}, None)

        self.assertEqual(cleared, [True])

    async def test_select_bypass_is_accepted(self):
        await self.patcher._on_gcode_mmu_select({"BYPASS": "1"}, None)
        self.assertTrue(any("bypass) is selected" in r for r in self.responses))

    async def test_preload_and_unlock_still_go_to_goklipper_with_an_ace(self):
        self.patcher.ace_controller.bypass.in_use = False
        self.patcher.ace.enabled = True
        commands = self.patcher.bypass_commands
        for handler in (commands.on_gcode_mmu_preload, commands.on_gcode_mmu_unlock):
            with self.subTest(handler=handler.__name__):
                forwarded = []

                async def delegate():
                    forwarded.append(True)
                    return "ok"

                self.assertEqual(await handler({}, delegate), "ok")
                self.assertEqual(forwarded, [True])
                self.assertEqual(self.responses, [])

    def test_preload_and_unlock_are_registered(self):
        handlers = self.patcher._gcode_handlers()
        for command, method in (("MMU_PRELOAD", BYPASS.MmuBypassCommands.on_gcode_mmu_preload),
                                ("MMU_UNLOCK", BYPASS.MmuBypassCommands.on_gcode_mmu_unlock)):
            with self.subTest(command):
                self.assertIs(handlers[command].__func__, method)


class MmuAceBypassFilamentTests(ExternalSpoolControllerCase):
    """Happy Hare 4.2 publishes the bypass filament in active_filament (frontends
    read it when gate == -2). With the external spool in use it comes from
    Spoolman's active spool, else from the printer's own ext_filament setting."""

    async def test_printer_setting_fills_the_bypass_without_spoolman(self):
        self._write_ext(*TPU_SKY)

        await self._update(ext_spool=1, filament_present=1)

        active = self._active()
        self.assertEqual(active.filament_name, "TPU")
        self.assertEqual(active.material, "TPU")
        self.assertEqual(active.color, "87CEEBFF")
        self.assertEqual(active.spool_id, -1)
        self.assertFalse(active.empty)

    async def test_screen_change_is_picked_up_and_pushed(self):
        self._write_ext(*TPU_SKY)
        await self._update(ext_spool=1, filament_present=0)
        self.status_updates.clear()

        self._write_ext("PLA", [255, 0, 0], mtime=2000)
        await self._update(filament_present=0, tracker_filament_present=1)

        self.assertEqual(self.status_updates, [{"force": True}])
        self.assertEqual(self._active().material, "PLA")
        self.assertEqual(self._active().color, "FF0000FF")

    async def test_unchanged_file_is_not_reread(self):
        self._write_ext(*TPU_SKY)
        await self._update(ext_spool=1, filament_present=0)
        self.status_updates.clear()

        with mock.patch.object(BYPASS.json, "load", side_effect=AssertionError("re-read")):
            await self._update(tracker_filament_present=1)

        self.assertEqual(self.status_updates, [])

    async def test_unusable_file_leaves_the_bypass_blank(self):
        cases = {
            "not json": "{not json",
            "not an object": "[1, 2]",
            "colour out of range": json.dumps({"type": "", "color": [300, 0, 0]}),
            "colour not numbers": json.dumps({"type": "", "color": [True, False, False]}),
        }
        for label, content in cases.items():
            with self.subTest(label):
                self._new_controller()
                with open(self.ext_path, "w") as f:
                    f.write(content)

                await self._update(ext_spool=1, filament_present=0)

                active = self._active()
                self.assertEqual(active.filament_name, "")
                self.assertEqual(active.color, "")
                self.assertEqual(active.spool_id, -1)

    async def test_spoolman_active_spool_wins_over_the_printer_setting(self):
        self._write_ext(*TPU_SKY)
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23
        self.spools[23] = _spool(23)

        await self._update(ext_spool=1, filament_present=1)
        # Printer setting until Spoolman answers.
        self.assertEqual(self._active().material, "TPU")
        await self._run_spawned()

        active = self._active()
        self.assertEqual(active.filament_name, "Jayo PLA Red")
        self.assertEqual(active.vendor, "Jayo")
        self.assertEqual(active.manufacturer, "Jayo")
        self.assertEqual(active.material, "PLA")
        self.assertEqual(active.color, "FF0000FF")
        self.assertEqual(active.spool_id, 23)
        self.assertEqual(active.temperature, 210)
        self.assertIn({"force": True}, self.status_updates)

    async def test_picking_a_spool_updates_the_bypass(self):
        self.spoolman = self.server.add_spoolman()
        await self._update(ext_spool=1, filament_present=1)
        self.spools[7] = _spool(7, vendor="", name="Galaxy Black", color_hex="111111")

        await self._pick(7)

        self.assertEqual(self._active().filament_name, "Galaxy Black")
        self.assertEqual(self._active().spool_id, 7)

    async def test_clearing_the_pick_falls_back_to_the_printer_setting(self):
        self._write_ext(*TPU_SKY)
        self.spoolman = self.server.add_spoolman()
        self.spoolman.spool_id = 23
        self.spools[23] = _spool(23)
        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()
        self.status_updates.clear()

        await self._pick(None)

        self.assertEqual(self._active().material, "TPU")
        self.assertEqual(self.status_updates, [{"force": True}])

    async def test_an_ace_roll_is_not_shown_as_the_bypass(self):
        # Loading a gate makes its spool Spoolman's active spool, so with the
        # ACE off the active spool is often the last ACE roll. Live assignments
        # and the ones remembered across a Moonraker restart both count.
        def live(controller):
            controller._manual_spool_overrides[0] = 25

        def remembered(controller):
            controller._spool_store.entries[0] = {"spool_id": 25, "sku": "OS-25"}

        for assign in (live, remembered):
            with self.subTest(assign.__name__):
                self._new_controller()
                self._write_ext(*TPU_SKY)
                spoolman = self.server.add_spoolman()
                spoolman.spool_id = 25
                self.spools[25] = _spool(25)
                assign(self.controller)

                await self._update(ext_spool=1, filament_present=1)

                self.assertEqual(self.spawned, [])
                self.assertEqual(self._active().material, "TPU")
                self.assertEqual(self._active().spool_id, -1)

    async def test_failed_fetch_keeps_the_printer_setting_and_is_retried(self):
        self._write_ext(*TPU_SKY)
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23
        calls = []

        async def flaky(spool_id):
            calls.append(spool_id)
            if len(calls) == 1:
                raise MODULE.SpoolmanUnavailable("down")
            return _spool(23)
        self.controller.spoolman.get_spool = flaky

        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()
        self.assertEqual(self._active().material, "TPU")
        self.assertEqual(self._active().spool_id, -1)

        # Within the retry window nothing is asked; after it, the next update retries.
        await self._update(filament_present=0)
        self.assertEqual(self.spawned, [])
        self.controller.bypass._spool_failed_at -= self.controller.SPOOL_INFO_RETRY_S
        await self._update(filament_present=1)
        await self._run_spawned()

        self.assertEqual(calls, [23, 23])
        self.assertEqual(self._active().spool_id, 23)

    async def test_while_spoolman_is_down_the_retry_window_waits_for_the_client(self):
        # The client probes once per retry period for everyone; the external
        # spool asking on its own window too would be a second request.
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23
        client = self.controller.spoolman
        calls = []

        async def down_then_up(spool_id):
            calls.append(spool_id)
            if len(calls) == 1:
                client.reachable = False
                raise MODULE.SpoolmanUnavailable("down")
            return _spool(23)
        client.get_spool = down_then_up
        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()

        self.controller.bypass._spool_failed_at -= self.controller.SPOOL_INFO_RETRY_S
        await self._update(filament_present=0)
        await self._update(filament_present=1)
        await self._run_spawned()
        self.assertEqual(calls, [23], "asked again while Spoolman was down")

        client.on_spoolman_status_changed(True)
        await self._run_spawned()

        self.assertEqual(calls, [23, 23])
        self.assertEqual(self._active().spool_id, 23)

    async def test_spoolman_reconnecting_fetches_the_bypass_spool_again(self):
        # Spoolman booting after the printer: nothing else changes while idle,
        # so the reconnect is what brings the pick back.
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23
        calls = []

        async def down_then_up(spool_id):
            calls.append(spool_id)
            if len(calls) == 1:
                raise MODULE.SpoolmanUnavailable("down")
            return _spool(23)
        self.controller.spoolman.get_spool = down_then_up
        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()

        client = self.controller.spoolman
        if not hasattr(client, "when_back"):
            self.skipTest("SpoolmanClient does not tell waiters when Spoolman is back yet")
        client.on_spoolman_status_changed(False)
        await self._run_spawned()
        self.assertEqual(calls, [23])
        # Sooner than the retry window: the reconnect is not held back by it.
        client.on_spoolman_status_changed(True)
        await self._run_spawned()

        self.assertEqual(calls, [23, 23])
        self.assertEqual(self._active().spool_id, 23)

    async def test_spoolman_reconnecting_fetches_nothing_after_the_mode_ends(self):
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23
        calls = []

        async def down(spool_id):
            calls.append(spool_id)
            raise MODULE.SpoolmanUnavailable("down")
        self.controller.spoolman.get_spool = down
        client = self.controller.spoolman
        if not hasattr(client, "when_back"):
            self.skipTest("SpoolmanClient does not tell waiters when Spoolman is back yet")
        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()
        await self._update(ext_spool=0)

        client.on_spoolman_status_changed(True)
        await self._run_spawned()

        self.assertEqual(calls, [23])

    async def test_spoolman_edit_shows_after_the_mode_turns_on_again(self):
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23
        self.spools[23] = _spool(23)
        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()

        self.spools[23] = _spool(23, color_hex="00ff00")
        await self._update(ext_spool=0)
        await self._update(ext_spool=1)
        await self._run_spawned()

        self.assertEqual(self._active().color, "00FF00FF")

    async def test_pick_while_the_ace_is_connected_changes_nothing(self):
        self.controller.ace.enabled = True
        self.spoolman = self.server.add_spoolman()
        self.spools[23] = _spool(23)

        await self._pick(23)

        self.assertEqual(self.status_updates, [])
        self.assertEqual(self._active().spool_id, -1)


class MmuAceAceRollPickTests(ExternalSpoolControllerCase):
    """A spool assigned to an ACE gate, picked in Spoolman while the external
    spool is in use: the roll moved to the external holder, so it moves off its
    gate and becomes the bypass spool, the way a gate-to-gate assignment moves."""

    def setUp(self):
        super().setUp()
        self._write_ext(*TPU_SKY)

    def _new_controller(self):
        super()._new_controller()
        self.spoolman = self.server.add_spoolman()

    async def test_an_ace_roll_picked_moves_off_its_gate(self):
        # Live and remembered assignments alike.
        def live(controller):
            controller._manual_spool_overrides[0] = 23
            controller._spool_store.entries[0] = {"spool_id": 23, "sku": "OS-23"}

        def remembered(controller):
            controller._spool_store.entries[0] = {"spool_id": 23, "sku": "OS-23"}

        for assign in (live, remembered):
            with self.subTest(assign.__name__):
                self._new_controller()
                assign(self.controller)
                await self._update(ext_spool=1, filament_present=1)
                self.spools[23] = _spool(23, material="PETG")

                with self.assertLogs(level="WARNING") as logs:
                    await self._pick(23)
                # A later hub update keeps it.
                await self._update(filament_present=0)

                self.assertIn("Spool 23 moved from gate 0 to the external spool",
                              "\n".join(logs.output))
                self.assertEqual(self._active().spool_id, 23)
                self.assertEqual(self._active().material, "PETG")
                self.assertFalse(self.controller._spool_in_ace(23))
                self.assertNotIn(0, self.controller._manual_spool_overrides)
                self.assertNotIn(0, self.controller._spool_store.entries)
                # The pick stays active: moving it off the gate deactivates nothing.
                self.assertEqual(self.spoolman.spool_id, 23)

    async def test_non_hex_colour_leaves_the_bypass_colour_blank(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = _spool(23, material="PETG", color_hex="GGGGGG")

        await self._pick(23)

        self.assertEqual(self._active().spool_id, 23)
        self.assertEqual(self._active().color, "")


class MmuAceActiveSpoolOnAceSwitchTests(ExternalSpoolControllerCase):
    """The ACE going off or coming back clears Spoolman's active spool: what was
    active belonged to the other feed, and nothing should be debited for it."""

    def _new_controller(self):
        super()._new_controller()
        self.spoolman = self.server.add_spoolman()

    async def test_ace_going_off_clears_the_active_spool(self):
        self.controller._set_ace_status(_external_hub())
        self.spoolman.spool_id = 23  # the last ACE roll loaded

        await self._update(filament_hubs=None, ext_spool=1, filament_present=1)

        self.assertTrue(self.controller.bypass.in_use)
        self.assertEqual(self.spoolman.activated, [None])
        self.assertEqual(self._active().spool_id, -1)

    async def test_ace_going_off_before_ext_spool_is_reported_clears_the_active_spool(self):
        # Seen on a KS1: the ACE disconnect arrives first, ext_spool 1 two
        # seconds later in its own update.
        self.controller._set_ace_status(_external_hub())
        self.spoolman.spool_id = 23  # the last ACE roll loaded

        await self._update(filament_hubs=None, ext_spool=0)
        await self._update(ext_spool=1)

        self.assertTrue(self.controller.bypass.in_use)
        self.assertEqual(self.spoolman.activated, [None])

    async def test_ace_coming_back_clears_the_bypass_pick(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[7] = _spool(7)
        await self._pick(7)

        self.controller._set_ace_status(_external_hub(ext_spool=1))

        self.assertFalse(self.controller.bypass.in_use)
        self.assertEqual(self.spoolman.activated, [None])
        self.assertIsNone(self.spoolman.spool_id)

    async def test_starting_in_external_mode(self):
        # No ACE seen yet: Spoolman's active spool is kept unless it is an ACE roll.
        cases = [
            ("ACE roll active", True, [None]),
            ("other spool active", False, []),
        ]
        for label, in_ace, activated in cases:
            with self.subTest(label):
                self._new_controller()
                self.spoolman.spool_id = 23
                self.spools[23] = _spool(23)
                if in_ace:
                    self.controller._manual_spool_overrides[0] = 23

                await self._update(ext_spool=1, filament_present=1)

                self.assertEqual(self.spoolman.activated, activated)

    async def test_ext_spool_flicker_without_an_ace_keeps_the_pick(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[7] = _spool(7)
        await self._pick(7)

        await self._update(ext_spool=0)
        await self._update(ext_spool=1)
        await self._run_spawned()

        self.assertEqual(self.spoolman.activated, [])
        self.assertEqual(self._active().spool_id, 7)


class MmuAceExternalSpoolPrintDataTests(unittest.TestCase):
    """External spool mode must not undo the issue 433/448 fix: with no ACE the
    print still gets T0 commented out and no ACE gate mapping."""

    def test_t0_is_still_disabled_and_no_ace_mapping_is_added(self):
        patcher = MODULE.MmuAcePatcher.__new__(MODULE.MmuAcePatcher)
        patcher.ace = MODULE.MmuAce()
        patcher.ace.enabled = False
        patcher.ace_controller = types.SimpleNamespace(bypass=types.SimpleNamespace(in_use=True))

        with tempfile.TemporaryDirectory() as tmp:
            gcode = os.path.join(tmp, "job.gcode")
            with open(gcode, "w") as f:
                f.write("G28\nT0\nG1 X1\n")

            real_join = os.path.join

            def join(base, *rest):
                if base == "/userdata/app/gk/printer_data/gcodes":
                    return real_join(tmp, *rest)
                return real_join(base, *rest)

            with mock.patch("os.path.join", side_effect=join):
                data = MODULE.MmuAcePatcher.patch_print_data(patcher, {"filename": "job.gcode"})

            with open(gcode) as f:
                self.assertEqual(f.read(), "G28\n;T\nG1 X1\n")
        self.assertNotIn("ams_settings", data)
