"""Which gate each tool prints from, and which gates back each other up.

Split out of mmu_ace.py: the tool-to-gate map (TTG) and the endless-spool
groups, with the rules MMU_TTG_MAP, MMU_REMAP_TTG and MMU_ENDLESS_SPOOL apply.
The handlers keep the console prefix, the reset cooldown and the status pushes;
a refusal here is a ValueError whose text is the rest of the console line.
"""

import logging

from typing import List, Optional, Sequence


class MmuAceToolMap:
    """The TTG map and endless-spool groups of one ACE setup.

    Both lists are kept as given, never copied: the ACE status rebuild appends
    to ttg_map in place.
    """

    # A tool or gate that is not known (nothing selected, no tool uses a gate).
    TOOL_GATE_UNKNOWN = -1
    # The bypass: filament fed past the ACE, from the external spool.
    TOOL_GATE_BYPASS = -2

    def __init__(self):
        # ttg_map[tool] is the gate that tool prints from.
        self.ttg_map: List[int] = []
        # endless_spool_groups[gate]: gates sharing a group above 0 back each
        # other up; group 0 is no group.
        self.endless_spool_groups: List[int] = []

    # --- the map -----------------------------------------------------------

    @staticmethod
    def default_map(num_gates: int) -> List[int]:
        """Tool 0 -> gate 0, tool 1 -> gate 1, and so on."""
        return list(range(num_gates))

    def keep_if_fits(self, previous: Sequence[int], num_gates: int) -> bool:
        """Put back a map from before a status rebuild if it still fits.

        The rebuild runs on every ACE Hub status update (roughly every 20s) and
        starts from the 1:1 default, which silently discarded a custom mapping a
        few seconds after it was set (issue #49). A map with the same tool count
        whose every gate still exists survives; a change in the number of gates
        (a unit added or removed) keeps the default just built.
        """
        if (len(previous) == len(self.ttg_map)
                and all(0 <= gate_index < num_gates for gate_index in previous)):
            self.ttg_map = list(previous)
            return True
        return False

    def gate_for_tool(self, tool: int) -> Optional[int]:
        """The gate a tool prints from, or None for a tool outside the map."""
        if 0 <= tool < len(self.ttg_map):
            return self.ttg_map[tool]
        return None

    def tool_for_gate(self, gate: int) -> int:
        """The first tool printing from a gate, or TOOL_GATE_UNKNOWN."""
        for tool, gate_index in enumerate(self.ttg_map):
            if gate_index == gate:
                return tool
        return self.TOOL_GATE_UNKNOWN

    def describe(self) -> str:
        """The map as MMU_TTG_MAP shows it: "T0>G0, T1>G3"; empty when unknown."""
        return ", ".join(f"T{tool}>G{gate}" for tool, gate in enumerate(self.ttg_map))

    def map_arg(self) -> str:
        """The map as an MMU_TTG_MAP MAP= value: "0,3,2,1"."""
        return ",".join(str(gate) for gate in self.ttg_map)

    def apply_map(self, map_str: str, num_gates: int) -> List[int]:
        """The map MMU_TTG_MAP MAP=map_str asks for; the current one is untouched.

        A partial MAP sets the first tools and keeps the rest. Storing it as-is
        left the map shorter than the tool list: a print started before the
        next ACE poll failed indexing it, and the poll itself then threw the map
        away because its length no longer matched (#131, where MAP=0,2 was used
        on a four-gate ACE).
        """
        current_map = list(self.ttg_map)
        try:
            values = [int(value) for value in map_str.split(",") if value.strip() != ""]
        except ValueError:
            raise ValueError(f"MAP={map_str} is not a list of gate numbers") from None
        invalid = [gate for gate in values if not 0 <= gate < num_gates]
        if invalid:
            raise ValueError(
                f"gate {', '.join(str(g) for g in invalid)} does not exist "
                f"(gates are 0 to {num_gates - 1}). The tool map was not changed."
            )
        if current_map and len(values) > len(current_map):
            raise ValueError(
                f"MAP has {len(values)} entries but there are only "
                f"{len(current_map)} tools. The tool map was not changed."
            )
        return values + current_map[len(values):]

    def remap(self, tool: int, gate: int, num_gates: int) -> List[int]:
        """The map with one tool moved to gate (MMU_REMAP_TTG); the current one is untouched."""
        ttg_map = list(self.ttg_map)
        if not ttg_map:
            raise ValueError(
                "the tool map is not known yet (waiting for the ACE). "
                "The tool map was not changed."
            )
        if not 0 <= tool < len(ttg_map):
            raise ValueError(
                f"tool {tool} does not exist (tools are 0 to {len(ttg_map) - 1}). "
                f"The tool map was not changed."
            )
        if not 0 <= gate < num_gates:
            raise ValueError(
                f"gate {gate} does not exist (gates are 0 to {num_gates - 1}). "
                f"The tool map was not changed."
            )
        ttg_map[tool] = gate
        return ttg_map

    # --- endless spool -----------------------------------------------------

    def reset_endless_groups(self, num_gates: int) -> None:
        """Every gate in group 0, which is what Rinkhals reports by default."""
        self.endless_spool_groups = [0] * num_gates

    def set_endless_groups(self, groups_str: str, num_gates: int) -> None:
        """Set the groups from MMU_ENDLESS_SPOOL GROUPS="g0,g1,...".

        "0,0,1,1" puts gates 0 and 1 in group 0 and gates 2 and 3 in group 1. A
        blank entry is group 0 (",,0" is [0, 0, 0]). One entry per gate.
        """
        try:
            groups = [int(g) if g.strip() else 0 for g in groups_str.split(",")]
        except ValueError:
            raise ValueError(
                f"GROUPS={groups_str} is not a list of group numbers. "
                f"The groups were not changed."
            ) from None
        if len(groups) != num_gates:
            logging.error(f"GROUPS length {len(groups)} != num_gates {num_gates}")
            raise ValueError(
                f"GROUPS needs {num_gates} entries, one per gate, "
                f"got {len(groups)}. The groups were not changed."
            )
        self.endless_spool_groups = groups

    def status_groups(self, num_gates: int) -> List[int]:
        """The groups as status reports them: Fluidd expects one per gate, so a
        wrong length (or none set yet) reads as all zeros."""
        if len(self.endless_spool_groups) != num_gates:
            return [0] * num_gates
        return self.endless_spool_groups

    def backup_gates(self, gate: int) -> List[int]:
        """The other gates in this gate's group, in gate order; none for group 0."""
        if gate >= len(self.endless_spool_groups):
            return []
        group = self.endless_spool_groups[gate]
        return [backup for backup, backup_group in enumerate(self.endless_spool_groups)
                if backup != gate and backup_group == group and group > 0]
