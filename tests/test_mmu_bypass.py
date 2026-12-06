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
MODULE = load_mmu_ace_module()
# The sibling modules mmu_ace was loaded with (see SIBLING_MODULES there).
BYPASS = sys.modules[f"{COMPONENTS}.mmu_bypass"]
GKAPI = sys.modules[f"{COMPONENTS}.mmu_ace_gkapi"]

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


class _RecordingGkapi:
    """Stands in for GkapiRpcClient: records what would be sent."""

    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def set_ext_spool(self, info):
        if self.fail:
            raise GKAPI.GkapiRpcError("refused")
        self.sent.append(info.to_params())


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
        self.controller._matcher.get_spool = get_spool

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
        self.assertTrue(self.controller.get_status().mmu_machine.unit_0.has_bypass)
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
            (p._on_gcode_dryer_start, {"DURATION": "60"}),
            (p._on_gcode_dryer_stop, {}),
            (p._on_gcode_dryer_fan_speed, {"SPEED": "4000"}),
            (p._on_gcode_mmu_select, {"GATE": "2"}),
            (p.bypass_commands.on_gcode_mmu_preload, {}),
            (p.bypass_commands.on_gcode_mmu_unlock, {}),
            # Gate and tool-map edits: the shown gates are placeholders; a spool
            # assigned to one would be remembered and could bind to another
            # roll when the ACE returns.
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

                self.assertIsNone(await handler(args, self._forbidden_delegate))

                self._assert_answered_without_touching_anything()
                self.assertEqual(self.patcher.ace.gate, MODULE.TOOL_GATE_UNKNOWN)

    async def test_only_load_and_edit_answers_carry_a_hint(self):
        p = self.patcher
        cases = [
            (p._on_gcode_mmu_load, {}, BYPASS.EXTRUDER_HINT),
            (p._on_gcode_mmu_set_spool, {"GATE": "0", "SPOOLID": "5"}, BYPASS.GATE_EDIT_HINT),
            (p._on_gcode_dryer_start, {"DURATION": "60"}, None),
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
        self.controller._matcher.get_spool = flaky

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


class MmuAceExternalSpoolSyncTests(ExternalSpoolControllerCase):
    """A Spoolman pick for the bypass is sent on to the printer's own external
    spool setting through gkapi's Filament/SetInfo; nothing else is."""

    def setUp(self):
        super().setUp()
        self._write_ext(*TPU_SKY)

    def _new_controller(self):
        super()._new_controller()
        self.gkapi = _RecordingGkapi()
        self.controller.bypass.gkapi = self.gkapi
        self.spoolman = self.server.add_spoolman()

    def test_sync_setting_picks_the_gkapi_client(self):
        # [mmu_ace] external_spool_sync, and only for this printer's own gkapi.
        cases = [
            ("on, local", {"host": None, "external_spool_sync": True}, True),
            ("off", {"host": None, "external_spool_sync": False}, False),
            ("not set", {"host": None}, False),
            ("on, remote host", {"host": "192.0.2.1", "external_spool_sync": True}, False),
        ]
        for label, kwargs, expected in cases:
            with self.subTest(label):
                server = DummyServer()
                # A remote host is reached through Moonraker's http_client.
                server._components["http_client"] = types.SimpleNamespace()
                controller = MODULE.MmuAceController(server, **kwargs)
                self.assertEqual(isinstance(controller.bypass.gkapi, GKAPI.GkapiRpcClient), expected)

    async def test_a_pick_is_sent_with_the_material_the_screen_knows(self):
        cases = [
            ("as is", "PETG", "ff8800", {"type": "PETG", "color": [255, 136, 0]}),
            ("case and spacing", "pla  silk", "ffffff", {"type": "PLA Silk", "color": [255, 255, 255]}),
        ]
        for label, material, color_hex, sent in cases:
            with self.subTest(label):
                self._new_controller()
                await self._update(ext_spool=1, filament_present=1)
                self.spools[23] = _spool(23, material=material, color_hex=color_hex)

                await self._pick(23)

                self.assertEqual(self.gkapi.sent, [sent])

    async def test_picks_that_are_not_sent(self):
        def ace_connected(controller):
            controller.ace.enabled = True

        cases = [
            # (label, spool, prepare)
            ("material the screen lacks", _spool(23, material="Nylon-X"), None),
            ("same as the screen setting", _spool(23, material="TPU", color_hex="87ceeb"), None),
            ("non-hex colour", _spool(23, material="PETG", color_hex="GGGGGG"), None),
            ("ACE connected", _spool(23, material="PETG"), ace_connected),
        ]
        for label, spool, prepare in cases:
            with self.subTest(label):
                self._new_controller()
                if prepare is not None:
                    prepare(self.controller)
                await self._update(ext_spool=1, filament_present=1)
                self.spools[23] = spool

                await self._pick(23)

                self.assertEqual(self.gkapi.sent, [])

    async def test_an_ace_roll_picked_is_the_bypass_with_a_warning(self):
        # Picked in Spoolman with no ACE connected: the roll moved to the
        # external holder. Live and remembered assignments alike; both kept.
        def live(controller):
            controller._manual_spool_overrides[0] = 23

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

                self.assertIn("Spool 23 is assigned to an ACE gate", "\n".join(logs.output))
                self.assertEqual(self.gkapi.sent, [{"type": "PETG", "color": [255, 0, 0]}])
                self.assertEqual(self._active().spool_id, 23)
                self.assertTrue(self.controller._spool_in_ace(23))

    async def test_an_ace_roll_pick_ends_with_the_mode(self):
        self.controller._manual_spool_overrides[0] = 23
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = _spool(23, material="PETG")
        await self._pick(23)

        # ACE back and off again: the active spool is the ACE roll again.
        await self._update(ext_spool=0)
        await self._update(ext_spool=1)
        await self._run_spawned()

        self.assertEqual(self._active().spool_id, -1)

    async def test_an_ace_roll_pick_ends_when_another_spool_is_picked(self):
        self.controller._manual_spool_overrides[0] = 23
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = _spool(23, material="PETG")
        self.spools[24] = _spool(24, material="ABS")
        await self._pick(23)
        await self._pick(24)

        # Set back to the ACE roll without a pick (say, an ACE load elsewhere
        # in Spoolman): not taken as the bypass.
        self.spoolman.spool_id = 23
        await self._update(filament_present=0)

        self.assertEqual(self._active().spool_id, -1)

    async def test_a_sent_setting_is_shown_without_a_hub_update(self):
        # An idle printer sends no hub update, and gkapi may not have written
        # the file yet: clearing the pick shows what was sent, not the old file.
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = _spool(23, material="PETG", color_hex="bc2726")
        await self._pick(23)
        self.status_updates.clear()

        await self._pick(None)

        self.assertEqual(self._active().material, "PETG")
        self.assertEqual(self._active().color, "BC2726FF")
        self.assertEqual(self._active().spool_id, -1)
        self.assertEqual(self.status_updates, [{"force": True}])

    async def test_a_failed_send_keeps_the_old_setting(self):
        self.gkapi.fail = True
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = _spool(23, material="PETG")
        with self.assertLogs(level="ERROR"):
            await self._pick(23)

        await self._pick(None)

        self.assertEqual(self._active().material, "TPU")

    async def test_non_hex_colour_leaves_the_bypass_colour_blank(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = _spool(23, material="PETG", color_hex="GGGGGG")

        await self._pick(23)

        self.assertEqual(self._active().spool_id, 23)
        self.assertEqual(self._active().color, "")

    async def test_the_active_spool_at_start_is_not_sent(self):
        # A screen change made since the pick must survive a Moonraker restart.
        self.spoolman.spool_id = 23
        self.spools[23] = _spool(23, material="PETG")

        await self._update(ext_spool=1, filament_present=1)
        await self._run_spawned()

        self.assertEqual(self._active().spool_id, 23)
        self.assertEqual(self.gkapi.sent, [])

    async def test_gkapi_failure_is_logged_not_raised(self):
        self.gkapi.fail = True
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = _spool(23, material="PETG")

        with self.assertLogs(level="ERROR"):
            await self._pick(23)

        self.assertEqual(self._active().spool_id, 23)

    async def test_a_screen_change_since_the_last_update_is_seen(self):
        self.spools[23] = _spool(23, material="TPU", color_hex="87ceeb")
        await self._update(ext_spool=1, filament_present=1)
        # Set on the screen, no hub update since.
        self._write_ext("PLA", [255, 0, 0], mtime=2000)

        await self._pick(23)

        self.assertEqual(self.gkapi.sent, [{"type": "TPU", "color": [135, 206, 235]}])

    async def test_quick_picks_reach_gkapi_in_order(self):
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = _spool(23, material="PETG", color_hex="ff0000")
        self.spools[24] = _spool(24, material="ABS", color_hex="00ff00")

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
        # Bounded: a second sender would wait on release here for ever.
        await asyncio.wait_for(self._run_spawned(), 1)  # fetch 24 -> queued, no 2nd sender
        release.set()
        await asyncio.wait_for(sender, 1)

        self.assertEqual([p["type"] for p in sent], ["PETG", "ABS"])

    async def test_a_pick_back_to_the_screen_value_still_lands_last(self):
        # Screen says TPU sky blue. Two picks go out while the first send is
        # still in flight; the third matches what the screen still says, but
        # must not be skipped, or the queued second pick would land last.
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = _spool(23, material="PETG", color_hex="ff0000")
        self.spools[24] = _spool(24, material="ABS", color_hex="00ff00")
        self.spools[25] = _spool(25, material="TPU", color_hex="87ceeb")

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
        for spool_id in (24, 25):
            self.spoolman.spool_id = spool_id
            self.controller.bypass.on_active_spool_set(spool_id)
            await asyncio.wait_for(self._run_spawned(), 1)
        release.set()
        await asyncio.wait_for(sender, 1)

        self.assertEqual([p["type"] for p in sent], ["PETG", "TPU"])

    async def test_sync_off_sends_nothing(self):
        self.controller.bypass.gkapi = None
        await self._update(ext_spool=1, filament_present=1)
        self.spools[23] = _spool(23, material="PETG")

        await self._pick(23)

        self.assertEqual(self.gkapi.sent, [])
        self.assertNotIn("_send_ext_spool", self.started)
        self.assertEqual(self._active().material, "PETG")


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
