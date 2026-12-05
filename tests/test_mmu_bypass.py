"""The external spool shown as the Happy Hare bypass gate (mmu_bypass.py).

mmu_bypass is driven through mmu_ace's controller and patcher, the way it runs
in Moonraker, so these tests load mmu_ace with the helpers in test_mmu_ace.py.
"""

import asyncio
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
load_mmu_ace_module()
# The sibling modules mmu_ace was loaded with (see SIBLING_MODULES there).
BYPASS = sys.modules[f"{COMPONENTS}.mmu_bypass"]
GKAPI = sys.modules[f"{COMPONENTS}.mmu_ace_gkapi"]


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


class MmuAceExternalSpoolStatusTests(unittest.IsolatedAsyncioTestCase):
    """With no ACE connected, GoKlipper reports filament_hub.ext_spool=1 and the
    toolhead sensor as filament_present (decoded from gklib, checked on a KS1).
    mmu_ace reports that as the bypass gate so both web UIs show an enabled
    panel with Bypass selected instead of a greyed-out ACE."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def setUp(self):
        self.original_create_task = self.module.asyncio.create_task
        self.module.asyncio.create_task = lambda coro: DummyTask(coro)
        self.server = DummyServer()
        self.controller = self.module.MmuAceController(self.server, host=None)
        self.controller.ace = self.module.MmuAce()
        self.controller.ace.enabled = False
        self.status_updates = []
        self.controller._handle_status_update = lambda *args, **kwargs: self.status_updates.append(kwargs)
        self.cache_resets = []
        self.controller._on_ace_disabled = lambda: self.cache_resets.append(True)

    def tearDown(self):
        self.module.asyncio.create_task = self.original_create_task

    async def _update(self, **filament_hub):
        await self.controller._handle_mmu_ace_status_update({"filament_hub": filament_hub}, 0.0)

    def _mmu(self):
        return self.controller.get_status().mmu

    async def test_ext_spool_partial_update_reports_the_bypass_gate(self):
        await self._update(ext_spool=1, filament_present=0)

        self.assertTrue(self.controller.ace.external_spool)
        self.assertEqual(self.status_updates, [{"force": True}])
        mmu = self._mmu()
        self.assertTrue(mmu.enabled)
        self.assertEqual(mmu.gate, self.module.TOOL_GATE_BYPASS)
        self.assertEqual(mmu.tool, self.module.TOOL_GATE_BYPASS)
        self.assertTrue(mmu.has_bypass)
        self.assertTrue(self.controller.get_status().mmu_machine.unit_0.has_bypass)
        self.assertEqual(mmu.filament_pos, self.module.FILAMENT_POS_UNLOADED)
        self.assertEqual(mmu.filament, "Unloaded")
        self.assertTrue(mmu.active_filament.empty)

    async def test_filament_present_change_alone_is_pushed(self):
        await self._update(ext_spool=1, filament_present=0)
        self.status_updates.clear()

        # Moonraker sends only the key that changed.
        await self._update(filament_present=1)

        self.assertEqual(self.status_updates, [{"force": True}])
        mmu = self._mmu()
        self.assertEqual(mmu.filament_pos, self.module.FILAMENT_POS_LOADED)
        self.assertEqual(mmu.filament, "Loaded")
        self.assertFalse(mmu.active_filament.empty)

    async def test_ext_spool_is_ignored_while_the_ace_is_connected(self):
        self.controller.ace.enabled = True

        await self._update(ext_spool=1, filament_present=1)

        self.assertFalse(self.controller.ace.external_spool)
        self.assertEqual(self.status_updates, [])
        self.assertFalse(self._mmu().has_bypass)

    async def test_ext_spool_zero_leaves_the_panel_disabled(self):
        # ext_spool stays 0 when an ACE print lost its ACE: not an external print.
        await self._update(ext_spool=0, filament_present=1)

        self.assertFalse(self.controller.ace.external_spool)
        self.assertFalse(self._mmu().enabled)
        self.assertEqual(self.status_updates, [])

    async def test_cable_pull_reads_ext_spool_from_the_same_update(self):
        self.controller.ace.enabled = True

        await self._update(filament_hubs=None, ext_spool=1, filament_present=1)

        self.assertFalse(self.controller.ace.enabled)
        self.assertTrue(self.controller.ace.external_spool)
        self.assertIn({"force": True}, self.status_updates)
        self.assertEqual(self._mmu().filament_pos, self.module.FILAMENT_POS_LOADED)

    async def test_reconnect_ends_external_mode(self):
        await self._update(ext_spool=1, filament_present=1)
        self.cache_resets.clear()
        self.status_updates.clear()

        # Even a stale ext_spool=1 in the reconnect report: a connected ACE wins.
        self.controller._set_ace_status(_external_hub(ext_spool=1))

        self.assertTrue(self.controller.ace.enabled)
        self.assertFalse(self.controller.ace.external_spool)
        self.assertTrue(self.cache_resets)
        self.assertIn({"force": True}, self.status_updates)
        mmu = self._mmu()
        self.assertNotEqual(mmu.gate, self.module.TOOL_GATE_BYPASS)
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
        self.assertFalse(self.controller.bypass.update(None))
        self.assertFalse(self.controller.ace.external_spool)


class MmuAceExternalSpoolCommandTests(unittest.IsolatedAsyncioTestCase):
    """In external spool mode no MMU command may heat the nozzle or send ACE
    commands to GoKlipper: Fluidd's Unload Ext sends MMU_UNLOAD without GATE,
    which would otherwise heat up and send UNWIND_ALL_FILAMENT."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def setUp(self):
        m = self.module
        self.patcher = m.MmuAcePatcher.__new__(m.MmuAcePatcher)
        self.patcher.ace = m.MmuAce()
        self.patcher.ace.enabled = False
        self.patcher.ace.external_spool = True
        self.responses, self.gcodes, self.requests, self.heated = [], [], [], []

        async def send_response(message):
            self.responses.append(message)

        async def ensure_temp(*args, **kwargs):
            self.heated.append(args)
            return True

        async def send_gcode(gcode):
            self.gcodes.append(gcode)

        async def send_request(method, params):
            self.requests.append(method)

        self.patcher._send_gcode_response = send_response
        self.patcher._ensure_extruder_temp = ensure_temp
        self.patcher.ace_controller = types.SimpleNamespace(
            printer=types.SimpleNamespace(send_gcode=send_gcode, send_request=send_request),
            _handle_status_update=lambda *a, **k: None,
        )

    def _assert_answered_without_touching_hardware(self):
        self.assertEqual(self.gcodes, [])
        self.assertEqual(self.requests, [])
        self.assertEqual(self.heated, [])
        self.assertTrue(any("external spool" in r for r in self.responses), self.responses)

    async def test_commands_are_answered_without_heating_or_ace_calls(self):
        p = self.patcher
        cases = [
            (p._on_gcode_mmu_unload, {}),
            (p._on_gcode_mmu_unload, {"GATE": "0"}),
            (p._on_gcode_mmu_load, {}),
            (p._on_gcode_mmu_load, {"GATE": "1"}),
            (p._on_gcode_mmu_eject, {"GATE": "0"}),
            (p._on_gcode_mmu_check_gate, {"GATE": "0"}),
            (p._on_gcode_mmu_check_gates, {}),
            (p._on_gcode_mmu_recover, {}),
            (p._on_gcode_dryer_start, {"DURATION": "60"}),
            (p._on_gcode_dryer_stop, {}),
            (p._on_gcode_dryer_fan_speed, {"SPEED": "4000"}),
            (p._on_gcode_mmu_select, {"GATE": "2"}),
            (p.bypass_commands.on_gcode_mmu_preload, {}),
            (p.bypass_commands.on_gcode_mmu_unlock, {}),
        ]
        for handler, args in cases:
            with self.subTest(handler=handler.__name__, args=args):
                self.responses.clear()

                async def delegate():
                    raise AssertionError("forwarded to GoKlipper")

                self.assertIsNone(await handler(args, delegate))
                self._assert_answered_without_touching_hardware()

    async def test_gate_and_tool_map_edits_are_refused(self):
        # The shown gates are placeholders; a spool assigned to one would be
        # remembered and could bind to another roll when the ACE returns.
        p = self.patcher
        writes = []
        p.ace_controller.set_manual_spool_id = lambda *a: writes.append(("set", a))
        p.ace_controller.clear_manual_spool_id = lambda *a: writes.append(("clear", a))
        p.ace_controller.update_ttg_map = lambda *a: writes.append(("ttg", a))

        async def update_gate(**kwargs):
            writes.append(("gate", kwargs))

        p.ace_controller.update_gate = update_gate
        cases = [
            (p._on_gcode_mmu_gate_map, {"GATE": "0", "SPOOLID": "5"}),
            (p._on_gcode_mmu_gate_map, {"MAP": "{0: {'spool_id': 5}}"}),
            (p._on_gcode_mmu_set_spool, {"GATE": "0", "SPOOLID": "5"}),
            (p._on_gcode_mmu_ttg_map, {"MAP": "1,0,2,3"}),
            (p._on_gcode_mmu_remap_ttg, {"TOOL": "0", "GATE": "1"}),
            (p._on_gcode_mmu_endless_spool, {"GROUPS": "0,0,1,1"}),
        ]
        for handler, args in cases:
            with self.subTest(handler=handler.__name__, args=args):
                self.responses.clear()
                self.assertIsNone(await handler(args, None))
                self.assertEqual(writes, [])
                self.assertTrue(any("external spool" in r for r in self.responses), self.responses)

    async def test_gate_map_reset_is_still_allowed(self):
        cleared = []
        self.patcher.ace_controller.clear_all_manual_spool_ids = lambda: cleared.append(True)

        await self.patcher._on_gcode_mmu_gate_map({"RESET": "1"}, None)

        self.assertEqual(cleared, [True])

    async def test_select_gate_keeps_bypass(self):
        await self.patcher._on_gcode_mmu_select({"GATE": "2"}, None)
        self.assertEqual(self.patcher.ace.gate, self.module.TOOL_GATE_UNKNOWN)

    async def test_select_bypass_is_accepted(self):
        await self.patcher._on_gcode_mmu_select({"BYPASS": "1"}, None)
        self.assertTrue(any("bypass) is selected" in r for r in self.responses))

    async def test_preload_and_unlock_still_go_to_goklipper_with_an_ace(self):
        self.patcher.ace.external_spool = False
        self.patcher.ace.enabled = True
        commands = self.patcher.bypass_commands
        for handler in (commands.on_gcode_mmu_preload, commands.on_gcode_mmu_unlock):
            forwarded = []

            async def delegate():
                forwarded.append(True)
                return "ok"

            self.assertEqual(await handler({}, delegate), "ok")
            self.assertEqual(forwarded, [True])

    def test_preload_and_unlock_are_registered(self):
        handlers = self.patcher._gcode_handlers()
        self.assertIs(handlers["MMU_PRELOAD"].__func__, BYPASS.MmuBypassCommands.on_gcode_mmu_preload)
        self.assertIs(handlers["MMU_UNLOCK"].__func__, BYPASS.MmuBypassCommands.on_gcode_mmu_unlock)


class MmuAceBypassFilamentTests(unittest.IsolatedAsyncioTestCase):
    """Happy Hare 4.2 publishes the bypass filament in active_filament (frontends
    read it when gate == -2). With the external spool in use it comes from
    Spoolman's active spool, else from the printer's own ext_filament setting."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def setUp(self):
        self.original_create_task = self.module.asyncio.create_task
        self.module.asyncio.create_task = lambda coro: DummyTask(coro)
        self.tmp = tempfile.TemporaryDirectory()
        self.ext_path = os.path.join(self.tmp.name, "ext_filament")
        self.original_ext_path = BYPASS.EXT_FILAMENT_PATH
        BYPASS.EXT_FILAMENT_PATH = self.ext_path

        self.server = DummyServer()
        self.controller = self.module.MmuAceController(self.server, host=None)
        self.controller.ace = self.module.MmuAce()
        self.controller.ace.enabled = False
        self.status_updates = []
        self.controller._handle_status_update = lambda *a, **kw: self.status_updates.append(kw)
        self.controller._on_ace_disabled = lambda: None
        self.spawned = []
        self.controller._spawn = lambda coro: self.spawned.append(coro)
        self.spools = {}

        async def get_spool(spool_id):
            return self.spools.get(spool_id)
        self.controller._matcher.get_spool = get_spool

    def tearDown(self):
        self.module.asyncio.create_task = self.original_create_task
        BYPASS.EXT_FILAMENT_PATH = self.original_ext_path
        for coro in self.spawned:
            coro.close()
        self.tmp.cleanup()

    def _write_ext(self, material, rgb, mtime):
        with open(self.ext_path, "w") as f:
            json.dump({"type": material, "color": rgb}, f)
        os.utime(self.ext_path, (mtime, mtime))

    async def _update(self, **filament_hub):
        await self.controller._handle_mmu_ace_status_update({"filament_hub": filament_hub}, 0.0)

    async def _run_spawned(self):
        while self.spawned:
            await self.spawned.pop(0)

    def _active(self):
        return self.controller.get_status().mmu.active_filament

    @staticmethod
    def _spool(spool_id, vendor="Jayo", name="PLA Red", material="PLA",
               color_hex="ff0000", temp=210):
        return {"id": spool_id, "filament": {
            "vendor": {"name": vendor}, "name": name, "material": material,
            "color_hex": color_hex, "settings_extruder_temp": temp}}

    async def test_printer_setting_fills_the_bypass_without_spoolman(self):
        self._write_ext("TPU", [135, 206, 235], 1000)

        await self._update(ext_spool=1, filament_present=1)

        active = self._active()
        self.assertEqual(active.filament_name, "TPU")
        self.assertEqual(active.material, "TPU")
        self.assertEqual(active.color, "87CEEBFF")
        self.assertEqual(active.spool_id, -1)
        self.assertFalse(active.empty)

    async def test_screen_change_is_picked_up_and_pushed(self):
        self._write_ext("TPU", [135, 206, 235], 1000)
        await self._update(ext_spool=1, filament_present=0)
        self.status_updates.clear()

        self._write_ext("PLA", [255, 0, 0], 2000)
        await self._update(filament_present=0, tracker_filament_present=1)

        self.assertEqual(self.status_updates, [{"force": True}])
        self.assertEqual(self._active().material, "PLA")
        self.assertEqual(self._active().color, "FF0000FF")

    async def test_unchanged_file_is_not_reread(self):
        self._write_ext("TPU", [135, 206, 235], 1000)
        await self._update(ext_spool=1, filament_present=0)
        self.status_updates.clear()

        await self._update(tracker_filament_present=1)

        self.assertEqual(self.status_updates, [])

    async def test_garbage_file_leaves_the_bypass_blank(self):
        with open(self.ext_path, "w") as f:
            f.write("{not json")

        await self._update(ext_spool=1, filament_present=0)

        active = self._active()
        self.assertEqual(active.filament_name, "")
        self.assertEqual(active.color, "")
        self.assertEqual(active.spool_id, -1)

    async def test_spoolman_active_spool_wins_over_the_printer_setting(self):
        self._write_ext("TPU", [135, 206, 235], 1000)
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23
        self.spools[23] = self._spool(23)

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
        spoolman = self.server.add_spoolman()
        await self._update(ext_spool=1, filament_present=1)
        self.spools[7] = self._spool(7, vendor="", name="Galaxy Black", color_hex="111111")

        spoolman.spool_id = 7
        self.controller.bypass.on_active_spool_set(7)
        await self._run_spawned()

        self.assertEqual(self._active().filament_name, "Galaxy Black")
        self.assertEqual(self._active().spool_id, 7)

    async def test_clearing_the_pick_falls_back_to_the_printer_setting(self):
        self._write_ext("TPU", [135, 206, 235], 1000)
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23
        self.spools[23] = self._spool(23)
        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()
        self.status_updates.clear()

        spoolman.spool_id = None
        self.controller.bypass.on_active_spool_set(None)

        self.assertEqual(self._active().material, "TPU")
        self.assertEqual(self.status_updates, [{"force": True}])

    async def test_last_ace_roll_is_not_shown_as_the_bypass(self):
        self._write_ext("TPU", [135, 206, 235], 1000)
        spoolman = self.server.add_spoolman()
        self.controller._manual_spool_overrides[0] = 25
        self.spools[25] = self._spool(25)
        await self.controller._activate_spoolman_for_gate(0)
        spoolman.spool_id = 25
        self.controller.bypass.on_active_spool_set(25)

        await self._update(ext_spool=1, filament_present=1)

        self.assertEqual(self.spawned, [])
        self.assertEqual(self._active().material, "TPU")
        self.assertEqual(self._active().spool_id, -1)

    async def test_remembered_ace_roll_is_not_the_bypass_after_a_restart(self):
        # Only the persisted assignment is left after a Moonraker restart.
        self._write_ext("TPU", [135, 206, 235], 1000)
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 25
        self.controller._spool_store.entries[0] = {"spool_id": 25, "sku": "OS-25"}

        await self._update(ext_spool=1, filament_present=1)

        self.assertEqual(self.spawned, [])
        self.assertEqual(self._active().material, "TPU")

    async def test_failed_fetch_is_retried(self):
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23
        calls = []

        async def flaky(spool_id):
            calls.append(spool_id)
            if len(calls) == 1:
                raise self.module.SpoolmanUnavailable("down")
            return self._spool(23)
        self.controller._matcher.get_spool = flaky

        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()
        self.assertEqual(self._active().spool_id, -1)

        # Within the retry window nothing is asked; after it, the next update retries.
        await self._update(filament_present=0)
        self.assertEqual(self.spawned, [])
        self.controller.bypass._spool_failed_at -= self.controller.SPOOL_INFO_RETRY_S
        await self._update(filament_present=1)
        await self._run_spawned()

        self.assertEqual(calls, [23, 23])
        self.assertEqual(self._active().spool_id, 23)

    async def test_spoolman_edit_shows_after_the_mode_turns_on_again(self):
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23
        self.spools[23] = self._spool(23)
        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()

        self.spools[23] = self._spool(23, color_hex="00ff00")
        await self._update(ext_spool=0)
        await self._update(ext_spool=1)
        await self._run_spawned()

        self.assertEqual(self._active().color, "00FF00FF")

    async def test_spoolman_outage_keeps_the_printer_setting(self):
        self._write_ext("TPU", [135, 206, 235], 1000)
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23

        async def unavailable(spool_id):
            raise self.module.SpoolmanUnavailable("down")
        self.controller._matcher.get_spool = unavailable

        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()

        self.assertEqual(self._active().material, "TPU")

    async def test_pick_while_the_ace_is_connected_changes_nothing(self):
        self.controller.ace.enabled = True
        spoolman = self.server.add_spoolman()
        spoolman.spool_id = 23

        self.controller.bypass.on_active_spool_set(23)

        self.assertEqual(self.spawned, [])
        self.assertEqual(self.status_updates, [])

    async def test_active_filament_keeps_its_keys_in_ace_mode(self):
        self.controller.ace.enabled = True

        active = asdict(self._active())

        for key in ("filament_name", "material", "vendor", "color",
                    "spool_id", "temperature", "td", "empty"):
            self.assertIn(key, active)


class _RecordingGkapi:
    def __init__(self, module, fail=False):
        self.module = module
        self.sent = []
        self.fail = fail

    async def set_ext_spool(self, info):
        if self.fail:
            raise self.module.GkapiRpcError("refused")
        self.sent.append(info.to_params())


class MmuAceExternalSpoolSyncTests(MmuAceBypassFilamentTests):
    """A Spoolman pick for the bypass is sent on to the printer's own external
    spool setting through gkapi's Filament/SetInfo; nothing else is."""

    def setUp(self):
        super().setUp()
        self.gkapi = _RecordingGkapi(GKAPI)
        self.controller.bypass.gkapi = self.gkapi
        self.spoolman = self.server.add_spoolman()
        self._write_ext("TPU", [135, 206, 235], 1000)

    async def _pick(self, spool_id):
        self.spoolman.spool_id = spool_id
        self.controller.bypass.on_active_spool_set(spool_id)
        await self._run_spawned()

    async def test_a_pick_sets_the_printer_external_spool(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = self._spool(23, material="PETG", color_hex="ff8800")

        await self._pick(23)

        self.assertEqual(self.gkapi.sent, [{"type": "PETG", "color": [255, 136, 0]}])

    async def test_material_is_matched_to_the_screen_list(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = self._spool(23, material="pla  silk", color_hex="ffffff")

        await self._pick(23)

        self.assertEqual(self.gkapi.sent, [{"type": "PLA Silk", "color": [255, 255, 255]}])

    async def test_a_material_the_screen_lacks_is_not_sent(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = self._spool(23, material="Nylon-X")

        await self._pick(23)

        self.assertEqual(self.gkapi.sent, [])

    async def test_a_pick_matching_the_setting_is_not_resent(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = self._spool(23, material="TPU", color_hex="87ceeb")

        await self._pick(23)

        self.assertEqual(self.gkapi.sent, [])

    async def test_the_active_spool_at_start_is_not_sent(self):
        # A screen change made since the pick must survive a Moonraker restart.
        self.spoolman.spool_id = 23
        self.spools[23] = self._spool(23, material="PETG")

        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()

        self.assertEqual(self._active().spool_id, 23)
        self.assertEqual(self.gkapi.sent, [])

    async def test_an_ace_roll_is_not_sent(self):
        await self._update(ext_spool=1, filament_present=1)
        self.controller._manual_spool_overrides[0] = 25
        self.spools[25] = self._spool(25, material="PETG")

        await self._pick(25)

        self.assertEqual(self.gkapi.sent, [])

    async def test_no_sync_while_the_ace_is_connected(self):
        self.controller.ace.enabled = True
        self.spools[23] = self._spool(23, material="PETG")

        await self._pick(23)

        self.assertEqual(self.gkapi.sent, [])

    async def test_gkapi_failure_is_logged_not_raised(self):
        self.gkapi.fail = True
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = self._spool(23, material="PETG")

        with self.assertLogs(level="ERROR"):
            await self._pick(23)

        self.assertEqual(self._active().spool_id, 23)

    async def test_a_screen_change_since_the_last_update_is_seen(self):
        self.spools[23] = self._spool(23, material="TPU", color_hex="87ceeb")
        await self._update(ext_spool=1, filament_present=1)
        # Set on the screen, no hub update since.
        self._write_ext("PLA", [255, 0, 0], 2000)

        await self._pick(23)

        self.assertEqual(self.gkapi.sent, [{"type": "TPU", "color": [135, 206, 235]}])

    async def test_a_non_hex_colour_is_not_sent_and_does_not_raise(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = self._spool(23, material="PETG", color_hex="GGGGGG")

        await self._pick(23)

        self.assertEqual(self.gkapi.sent, [])
        self.assertEqual(self._active().color, "")

    async def test_quick_picks_reach_gkapi_in_order(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = self._spool(23, material="PETG", color_hex="ff0000")
        self.spools[24] = self._spool(24, material="ABS", color_hex="00ff00")

        release = asyncio.Event()
        sent = self.gkapi.sent

        async def slow_first(info):
            if not sent:
                await release.wait()
            sent.append(info.to_params())
        self.gkapi.set_ext_spool = slow_first

        self.spoolman.spool_id = 23
        self.controller.bypass.on_active_spool_set(23)
        await self.spawned.pop(0)            # fetch 23 -> starts the sender
        sender = asyncio.ensure_future(self.spawned.pop(0))
        await asyncio.sleep(0)
        self.spoolman.spool_id = 24
        self.controller.bypass.on_active_spool_set(24)
        await self._run_spawned()            # fetch 24 -> queued, no 2nd sender
        release.set()
        await sender

        self.assertEqual([p["type"] for p in sent], ["PETG", "ABS"])

    async def test_sync_off_sends_nothing(self):
        self.controller.bypass.gkapi = None
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = self._spool(23, material="PETG")

        await self._pick(23)

        self.assertEqual(self._active().material, "PETG")


class MmuAceExternalSpoolPrintDataTests(unittest.TestCase):
    """External spool mode must not undo the issue 433/448 fix: with no ACE the
    print still gets T0 commented out and no ACE gate mapping."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_mmu_ace_module()

    def test_t0_is_still_disabled_and_no_ace_mapping_is_added(self):
        import os
        import tempfile

        m = self.module
        patcher = m.MmuAcePatcher.__new__(m.MmuAcePatcher)
        patcher.ace = m.MmuAce()
        patcher.ace.enabled = False
        patcher.ace.external_spool = True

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
                data = m.MmuAcePatcher.patch_print_data(patcher, {"filename": "job.gcode"})

            with open(gcode) as f:
                self.assertEqual(f.read(), "G28\n;T\nG1 X1\n")
        self.assertNotIn("ams_settings", data)
