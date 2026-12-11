"""MmuAceToolMap: which gate each tool prints from, and the endless-spool groups.

The rules the TTG and endless-spool handlers apply today, tested on their own.
The handlers keep the console prefix ("MMU_TTG_MAP: ..."), the reset cooldown
and the status pushes. Their exact responses are pinned in test_mmu_ace.py.

Written before the module exists (plan step A1): until mmu_ace_tool_map.py
lands, every test here is skipped with the import error as the reason.
"""

import importlib
import logging
import unittest
from typing import Any

from mmu_ace_fakes import load_mmu_ace_module

MMU_ACE = load_mmu_ace_module()
PACKAGE = "testsupport.moonraker.components"

try:
    TOOL_MAP: Any = importlib.import_module(f"{PACKAGE}.mmu_ace_tool_map")
    MISSING_REASON = ""
except ModuleNotFoundError as missing:
    TOOL_MAP = None
    MISSING_REASON = f"mmu_ace_tool_map not written yet (plan A2): {missing}"


@unittest.skipIf(TOOL_MAP is None, MISSING_REASON)
class _ToolMapTestBase(unittest.TestCase):
    def _map(self, ttg_map=(0, 1, 2, 3), groups=(0, 0, 0, 0)):
        tool_map = TOOL_MAP.MmuAceToolMap()
        tool_map.ttg_map = list(ttg_map)
        tool_map.endless_spool_groups = list(groups)
        return tool_map


class MmuAceToolMapShapeTests(_ToolMapTestBase):
    def test_starts_empty(self):
        tool_map = TOOL_MAP.MmuAceToolMap()
        self.assertEqual((tool_map.ttg_map, tool_map.endless_spool_groups), ([], []))

    def test_instances_own_their_lists(self):
        first, second = TOOL_MAP.MmuAceToolMap(), TOOL_MAP.MmuAceToolMap()
        self.assertIsNot(first.ttg_map, second.ttg_map)
        self.assertIsNot(first.endless_spool_groups, second.endless_spool_groups)

    def test_mmu_ace_keeps_the_tool_map_constants(self):
        owner = TOOL_MAP.MmuAceToolMap
        self.assertEqual((owner.TOOL_GATE_UNKNOWN, owner.TOOL_GATE_BYPASS), (-1, -2))
        self.assertEqual(MMU_ACE.TOOL_GATE_UNKNOWN, owner.TOOL_GATE_UNKNOWN)
        self.assertEqual(MMU_ACE.TOOL_GATE_BYPASS, owner.TOOL_GATE_BYPASS)

    def test_mmu_ace_keeps_a_live_list(self):
        """_set_ace_status appends to ace.ttg_map in place."""
        ace = MMU_ACE.MmuAce()
        ace.ttg_map = []
        ace.ttg_map.append(2)
        self.assertEqual(ace.tool_map.ttg_map, [2])

    def test_mmu_ace_assignments_reach_the_tool_map(self):
        ace = MMU_ACE.MmuAce()
        groups = [0, 1]
        ace.endless_spool_groups = groups
        self.assertIs(ace.tool_map.endless_spool_groups, groups)


class MmuAceToolMapKeepTests(_ToolMapTestBase):
    """The keep-or-fall-back half of _set_ace_status (issue #49)."""

    def test_a_previous_map_that_fits_is_kept(self):
        tool_map = self._map()
        self.assertTrue(tool_map.keep_if_fits([3, 2, 1, 0], 4))
        self.assertEqual(tool_map.ttg_map, [3, 2, 1, 0])

    def test_a_different_length_falls_back(self):
        tool_map = self._map(ttg_map=range(8))
        self.assertFalse(tool_map.keep_if_fits([3, 2, 1, 0], 8))
        self.assertEqual(tool_map.ttg_map, list(range(8)))

    def test_a_missing_gate_falls_back(self):
        tool_map = self._map()
        for previous in ([0, 1, 2, 4], [0, 1, 2, -1]):
            with self.subTest(previous):
                self.assertFalse(tool_map.keep_if_fits(previous, 4))
                self.assertEqual(tool_map.ttg_map, [0, 1, 2, 3])


class MmuAceToolMapLookupTests(_ToolMapTestBase):
    def test_default_is_one_to_one(self):
        self.assertEqual(TOOL_MAP.MmuAceToolMap.default_map(3), [0, 1, 2])

    def test_gate_for_tool(self):
        tool_map = self._map(ttg_map=(3, 2, 1, 0))
        self.assertEqual([tool_map.gate_for_tool(t) for t in range(4)], [3, 2, 1, 0])

    def test_gate_for_a_tool_outside_the_map_is_none(self):
        tool_map = self._map()
        self.assertIsNone(tool_map.gate_for_tool(4))
        self.assertIsNone(TOOL_MAP.MmuAceToolMap().gate_for_tool(0))

    def test_tool_for_gate_is_the_first_tool_using_it(self):
        tool_map = self._map(ttg_map=(0, 2, 2, 3))
        self.assertEqual(tool_map.tool_for_gate(2), 1)

    def test_tool_for_an_unused_gate_is_unknown(self):
        tool_map = self._map(ttg_map=(0, 2, 2, 3))
        self.assertEqual(tool_map.tool_for_gate(1), TOOL_MAP.MmuAceToolMap.TOOL_GATE_UNKNOWN)

    def test_describe_and_map_arg(self):
        tool_map = self._map(ttg_map=(0, 3, 2, 1))
        self.assertEqual(tool_map.describe(), "T0>G0, T1>G3, T2>G2, T3>G1")
        self.assertEqual(tool_map.map_arg(), "0,3,2,1")

    def test_an_empty_map_describes_as_nothing(self):
        tool_map = TOOL_MAP.MmuAceToolMap()
        self.assertEqual((tool_map.describe(), tool_map.map_arg()), ("", ""))


class MmuAceToolMapApplyMapTests(_ToolMapTestBase):
    """MMU_TTG_MAP MAP=...: a new map is returned, the current one untouched."""

    def test_a_full_map(self):
        tool_map = self._map()
        self.assertEqual(tool_map.apply_map("3,2,1,0", 4), [3, 2, 1, 0])
        self.assertEqual(tool_map.ttg_map, [0, 1, 2, 3])

    def test_a_partial_map_keeps_the_rest(self):
        self.assertEqual(self._map().apply_map("0,2", 4), [0, 2, 2, 3])

    def test_blank_entries_are_skipped(self):
        self.assertEqual(self._map().apply_map("1,,0", 4), [1, 0, 2, 3])

    def test_a_map_with_no_value_changes_nothing(self):
        for map_str in ("", None):
            with self.subTest(map_str):
                self.assertEqual(self._map(ttg_map=(3, 2, 1, 0)).apply_map(map_str, 4), [3, 2, 1, 0])

    def test_an_unknown_map_takes_any_length(self):
        self.assertEqual(TOOL_MAP.MmuAceToolMap().apply_map("1,0", 4), [1, 0])

    def test_refusals_in_the_handlers_order(self):
        cases = [
            ("0,x", "MAP=0,x is not a list of gate numbers"),
            ("0,7,9", "gate 7, 9 does not exist (gates are 0 to 3). The tool map was not changed."),
            ("0,1,2,3,0", "MAP has 5 entries but there are only 4 tools. The tool map was not changed."),
            ("9,x", "MAP=9,x is not a list of gate numbers"),
            ("0,1,2,3,9", "gate 9 does not exist (gates are 0 to 3). The tool map was not changed."),
        ]
        for map_str, message in cases:
            with self.subTest(map_str), self.assertRaises(ValueError) as raised:
                self._map().apply_map(map_str, 4)
            self.assertEqual(str(raised.exception), message)


class MmuAceToolMapRemapTests(_ToolMapTestBase):
    """MMU_REMAP_TTG TOOL= GATE=: one tool, a new map returned."""

    def test_maps_only_that_tool(self):
        tool_map = self._map()
        self.assertEqual(tool_map.remap(1, 3, 4), [0, 3, 2, 3])
        self.assertEqual(tool_map.ttg_map, [0, 1, 2, 3])

    def test_refusals_in_the_handlers_order(self):
        cases = [
            ((), 0, 1, "the tool map is not known yet (waiting for the ACE). The tool map was not changed."),
            ((0, 1, 2, 3), 4, 0, "tool 4 does not exist (tools are 0 to 3). The tool map was not changed."),
            ((0, 1, 2, 3), -1, 0, "tool -1 does not exist (tools are 0 to 3). The tool map was not changed."),
            ((0, 1, 2, 3), 9, 9, "tool 9 does not exist (tools are 0 to 3). The tool map was not changed."),
            ((0, 1, 2, 3), 1, 7, "gate 7 does not exist (gates are 0 to 3). The tool map was not changed."),
        ]
        for ttg_map, tool, gate, message in cases:
            with self.subTest(tool=tool, gate=gate), self.assertRaises(ValueError) as raised:
                self._map(ttg_map=ttg_map).remap(tool, gate, 4)
            self.assertEqual(str(raised.exception), message)


class MmuAceToolMapEndlessGroupTests(_ToolMapTestBase):
    def test_set_groups(self):
        tool_map = self._map()
        tool_map.set_endless_groups("0,0,2,2", 4)
        self.assertEqual(tool_map.endless_spool_groups, [0, 0, 2, 2])

    def test_blank_entries_are_group_zero(self):
        tool_map = self._map(groups=(1, 1, 1, 1))
        tool_map.set_endless_groups(",,2,", 4)
        self.assertEqual(tool_map.endless_spool_groups, [0, 0, 2, 0])

    def test_reset_puts_every_gate_in_group_zero(self):
        tool_map = self._map(groups=(0, 1, 0, 1))
        tool_map.reset_endless_groups(4)
        self.assertEqual(tool_map.endless_spool_groups, [0, 0, 0, 0])

    def test_refusals_leave_the_groups_alone(self):
        cases = [
            ("a,0,0,0", "GROUPS=a,0,0,0 is not a list of group numbers. The groups were not changed."),
            ("1,1", "GROUPS needs 4 entries, one per gate, got 2. The groups were not changed."),
            ("", "GROUPS needs 4 entries, one per gate, got 1. The groups were not changed."),
        ]
        for groups_str, message in cases:
            tool_map = self._map(groups=(0, 1, 0, 1))
            with self.subTest(groups_str), self.assertRaises(ValueError) as raised:
                tool_map.set_endless_groups(groups_str, 4)
            self.assertEqual(str(raised.exception), message)
            self.assertEqual(tool_map.endless_spool_groups, [0, 1, 0, 1])

    def test_a_wrong_length_is_logged_as_an_error(self):
        with self.assertLogs(level=logging.ERROR) as logs:
            with self.assertRaises(ValueError):
                self._map().set_endless_groups("1,1", 4)
        self.assertIn("GROUPS length 2 != num_gates 4", "\n".join(logs.output))

    def test_status_groups_pad_a_wrong_length_with_zeros(self):
        self.assertEqual(self._map(groups=(1, 2)).status_groups(4), [0, 0, 0, 0])
        self.assertEqual(self._map(groups=(1, 2, 0, 1)).status_groups(4), [1, 2, 0, 1])

    def test_backup_gates_share_a_nonzero_group(self):
        tool_map = self._map(groups=(1, 0, 1, 1))
        self.assertEqual(tool_map.backup_gates(0), [2, 3])
        self.assertEqual(tool_map.backup_gates(3), [0, 2])

    def test_group_zero_has_no_backups(self):
        self.assertEqual(self._map(groups=(0, 0, 0, 0)).backup_gates(0), [])

    def test_a_gate_outside_the_groups_has_no_backups(self):
        self.assertEqual(self._map(groups=(1, 1)).backup_gates(5), [])


if __name__ == "__main__":
    unittest.main()
