"""Which gate each tool prints from, and which gates back each other up.

Split out of mmu_ace.py: the tool-to-gate map (TTG) and the endless-spool
groups, with the rules MMU_TTG_MAP, MMU_REMAP_TTG and MMU_ENDLESS_SPOOL apply.
The handlers keep the console prefix, the reset cooldown and the status pushes;
a refusal here is a ValueError whose text is the rest of the console line.
"""

import json
import logging
import time

from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

GcodeArgs = Dict[str, Optional[str]]
Delegate = Callable[[], Awaitable[Any]]


def gcode_int_arg(args: GcodeArgs, name: str, default: Optional[int] = None) -> int:
    """An integer G-code argument. A missing or unparsable value gives the
    default; without one it raises ValueError with the console wording."""
    if name in args and args[name] is not None:
        try:
            return int(args[name])
        except ValueError:
            if default is not None:
                return default
            raise ValueError(f"Invalid integer for {name}: {args[name]}")
    if default is not None:
        return default
    raise ValueError(f"Required parameter {name} not found")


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

    def apply_map(self, map_str: Optional[str], num_gates: int) -> List[int]:
        """The map MMU_TTG_MAP MAP=map_str asks for; the current one is untouched.

        A partial MAP sets the first tools and keeps the rest. Storing it as-is
        left the map shorter than the tool list: a print started before the
        next ACE poll failed indexing it, and the poll itself then threw the map
        away because its length no longer matched (#131, where MAP=0,2 was used
        on a four-gate ACE).

        A MAP with no value (None, or "") sets nothing and keeps the map.
        """
        current_map = list(self.ttg_map)
        map_str = map_str or ""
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


class MmuAceToolMapCommands:
    """MMU_TTG_MAP, MMU_REMAP_TTG and MMU_ENDLESS_SPOOL: the console side of
    MmuAceToolMap. Each answer keeps its command's console prefix.

    Everything it needs is a callback, looked up on each command:
    tool_map() the map to change; num_gates() how many gates the ACE has;
    refuse(command) answers and returns True when external spool mode leaves
    nothing to map; respond(message) answers on the console; map_changed(map)
    stores a new map and pushes status; groups_changed() pushes status after
    an endless-spool edit; query_objects(objects) asks GoKlipper.
    """

    # Fluidd re-sends its old MAP right after a RESET; ignore MAP this long.
    RESET_COOLDOWN_S = 2.0

    def __init__(self,
                 tool_map: Callable[[], MmuAceToolMap],
                 num_gates: Callable[[], int],
                 refuse: Callable[[str], Awaitable[bool]],
                 respond: Callable[[str], Awaitable[None]],
                 map_changed: Callable[[List[int]], None],
                 groups_changed: Callable[[], None],
                 query_objects: Callable[[dict], Awaitable[Any]],
                 clock: Callable[[], float] = time.time) -> None:
        self._tool_map = tool_map
        self._num_gates = num_gates
        self._refuse = refuse
        self._respond = respond
        self._map_changed = map_changed
        self._groups_changed = groups_changed
        self._query_objects = query_objects
        self._clock = clock
        # When MMU_TTG_MAP RESET=1 last ran; 0 means never.
        self.last_reset_time = 0.0

    # Wiring

    def gcode_handlers(self) -> Dict[str, Callable[[GcodeArgs, Delegate], Awaitable[Any]]]:
        return {
            "MMU_TTG_MAP": self.on_gcode_mmu_ttg_map,
            "MMU_REMAP_TTG": self.on_gcode_mmu_remap_ttg,
            "MMU_ENDLESS_SPOOL": self.on_gcode_mmu_endless_spool,
        }

    # G-code commands

    async def on_gcode_mmu_ttg_map(self, args: GcodeArgs, delegate: Optional[Delegate]) -> None:
        """MMU_TTG_MAP [RESET=1] [MAP=g0,g1,...]; with neither, shows the map."""
        logging.debug(f"handle mmu_ttg_map: {json.dumps(args)}")
        if await self._refuse("MMU_TTG_MAP"):
            return None

        if gcode_int_arg(args, "RESET", default=0) == 1:
            # Reset to default: Tool 0 -> Gate 0, Tool 1 -> Gate 1, etc.
            ttg_map = MmuAceToolMap.default_map(self._num_gates())
            logging.info(f"MMU_TTG_MAP: Reset to default {ttg_map}")
            self._map_changed(ttg_map)
            self.last_reset_time = self._clock()
            await self._note_map_applies_next_print()
            return None

        # No MAP: show the current map, as Happy Hare does, instead of failing
        # on the missing argument.
        if "MAP" not in args:
            mapping = self._tool_map().describe()
            await self._respond(f"MMU_TTG_MAP: {mapping or 'tool map not known yet'}")
            return None

        since_reset = self._clock() - self.last_reset_time
        if since_reset < self.RESET_COOLDOWN_S:
            logging.info(f"MMU_TTG_MAP: Ignoring MAP update within {self.RESET_COOLDOWN_S}s "
                         f"cooldown after RESET (elapsed: {since_reset:.2f}s)")
            return None

        try:
            ttg_map = self._tool_map().apply_map(args["MAP"], self._num_gates())
        except ValueError as e:
            await self._respond(f"MMU_TTG_MAP: {e}")
            return None
        self._map_changed(ttg_map)
        await self._note_map_applies_next_print()
        return None

    # Triggered when a gate is picked in Mainsail's Tool Mapping dialog (#239)
    async def on_gcode_mmu_remap_ttg(self, args: GcodeArgs, delegate: Optional[Delegate]) -> None:
        """MMU_REMAP_TTG TOOL=<t> GATE=<g> maps one tool. In Happy Hare,
        MMU_TTG_MAP is an alias of this command, so without TOOL/GATE it takes
        RESET and MAP the same way."""
        if await self._refuse("MMU_REMAP_TTG"):
            return None
        if "TOOL" not in args and "GATE" not in args:
            return await self.on_gcode_mmu_ttg_map(args, delegate)

        try:
            tool = gcode_int_arg(args, "TOOL")
            gate = gcode_int_arg(args, "GATE")
        except ValueError as e:
            await self._respond(f"MMU_REMAP_TTG: {e}. The tool map was not changed.")
            return None

        # No reset cooldown here: it guards against Fluidd re-sending its old
        # MAP after a RESET, not against a gate the user just picked.
        try:
            ttg_map = self._tool_map().remap(tool, gate, self._num_gates())
        except ValueError as e:
            await self._respond(f"MMU_REMAP_TTG: {e}")
            return None
        logging.info(f"MMU_REMAP_TTG: tool {tool} -> gate {gate}, map {ttg_map}")
        self._map_changed(ttg_map)
        await self._note_map_applies_next_print()
        return None

    # Triggered on ToolToGate edit in ui
    async def on_gcode_mmu_endless_spool(self, args: GcodeArgs, delegate: Optional[Delegate]) -> None:
        """MMU_ENDLESS_SPOOL GROUPS="g0,g1,..." | RESET=1 (Happy Hare compatible)."""
        if await self._refuse("MMU_ENDLESS_SPOOL"):
            return None
        logging.debug(f"handle _on_gcode_mmu_endless_spool: {json.dumps(args)}")
        tool_map = self._tool_map()
        num_gates = self._num_gates()

        # Mainsail's Tool Mapping Reset sends this alongside MMU_TTG_MAP RESET=1
        # (#239). Every gate in one group is what Rinkhals reports by default.
        if gcode_int_arg(args, "RESET", default=0) == 1:
            tool_map.reset_endless_groups(num_gates)
            self._groups_changed()
            logging.info(f"Endless spool groups reset: {tool_map.endless_spool_groups}")
            return None

        if "GROUPS" not in args:
            await self._respond(
                'MMU_ENDLESS_SPOOL: give GROUPS="g0,g1,..." (one group per gate) or RESET=1.'
            )
            return None

        groups_str = args["GROUPS"] or ""
        logging.debug(f"handle _on_gcode_mmu_endless_spool groups_str: {groups_str}")

        try:
            tool_map.set_endless_groups(groups_str, num_gates)
        except ValueError as e:
            await self._respond(f"MMU_ENDLESS_SPOOL: {e}")
            return None
        self._groups_changed()  # Debounced
        logging.info(f"Endless spool groups updated: {tool_map.endless_spool_groups}")
        return None

    async def _note_map_applies_next_print(self) -> None:
        """The tool-to-gate map reaches GoKlipper once, at print start (see
        patch_print_data). Changing it while a print is running only changes
        Rinkhals' own state, which the API then reports as if it had applied.
        Say so in the console instead of letting it look applied (#131)."""
        try:
            result = await self._query_objects({"print_stats": ["state"]})
            state = str(((result or {}).get("print_stats") or {}).get("state", "") or "").lower()
        except Exception as e:
            logging.debug(f"MMU_TTG_MAP: could not read print state: {e}")
            return
        if state in ("printing", "paused"):
            await self._respond(
                "MMU_TTG_MAP: the new tool map applies from the next print. "
                "The print that is running keeps the gate mapping it started with."
            )
